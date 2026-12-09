//! The SQL Server backend: a volume store in a SQL Server database.
//!
//! ```no_run
//! let db = aloelite_mssql::open("mssql://user:password@host/database")?;
//! # Ok::<(), aloelite_core::FsError>(())
//! ```
//!
//! The twin of `aloelite/backends/mssql.py`, and it keeps the same store:
//! the tables of `aloelite/sql/schema.mssql.sql` in that database (one
//! store per database), the same era stamp and script hash in
//! `aloelite_meta`, the same application lock. A store one engine made, the
//! other opens. A port follows the host (`host:1433`).
//!
//! Writers take turns. A transaction holds one application lock for the
//! whole store, which is what SQLite's single writer gives the engine and
//! what every operation was written against. Readers do not wait for it;
//! they wait for a writer's rows only in a database whose
//! READ_COMMITTED_SNAPSHOT is off, which a new store's first open tries to
//! turn on.
//!
//! The connection is not encrypted: this crate links no TLS library yet, so
//! a reference that asks for one (`?ssl_ca=`) is refused. Azure SQL takes
//! only encrypted connections, so this build does not reach it; the Python
//! engine does.
//!
//! Native only. Nothing that builds for a wasm target depends on this crate.

use std::cell::{Cell, RefCell};
use std::collections::HashMap;

use aloelite_core::backend::{Backend, FetchedRow, Params, Row, Template};
use aloelite_core::db::SCHEMA_ERA;
use aloelite_core::platform::{Clock, CryptoRngCore};
use aloelite_core::{Db, FsError, Result};
use rusqlite::types::{ToSqlOutput, Value};
use sha2::{Digest, Sha256};

mod binds;
mod reference;
mod schema;
mod session;
mod values;

pub use session::{INTEGRITY_ERRNOS, Rows, Session};

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// SQL Server 2025: the first with `||`, which every statement that joins
/// strings uses. Azure SQL reports version 12 and is always current.
pub const MIN_MSSQL: i64 = 17;

/// The engine editions Azure SQL Database and Managed Instance report.
pub const AZURE_EDITIONS: &[i64] = &[5, 8];

/// How long a writer waits for another connection's write, in
/// milliseconds. The same wait as the SQLite backend's busy_timeout.
pub const LOCK_TIMEOUT_MS: u32 = 5000;

/// The store's write lock: an application lock, which is the database's
/// own. The Python engine uses the same name, and must.
pub const LOCK_NAME: &str = "aloelite";

/// The error a writer raises when the lock wait runs out.
pub const LOCK_TIMEOUT_ERRNO: u32 = 51222;

/// Where the schema era and the schema script's hash are kept (SQLite keeps
/// its era in `PRAGMA user_version`).
pub const META_TABLE: &str = "aloelite_meta";

/// What the schema's indexes and the engine's statements assume of a
/// session.
pub const SESSION: &[&str] = &[
    "SET ANSI_NULLS, QUOTED_IDENTIFIER, ANSI_PADDING, ANSI_WARNINGS, \
     CONCAT_NULL_YIELDS_NULL, ARITHABORT ON",
    "SET NUMERIC_ROUNDABORT OFF",
    "SET NOCOUNT OFF",
    "SET XACT_ABORT OFF",
    "SET TRANSACTION ISOLATION LEVEL READ COMMITTED",
];

/// Every table of the store, for `compact`.
pub const TABLES: &[&str] = &[
    "node",
    "content",
    "content_chunk",
    "content_version",
    "content_commit",
    "volume",
    "edge",
    "mount",
    "lock",
    "xattr",
    "volume_key",
    "key_event",
];

/// The schema script, shared with the Python engine byte for byte: the hash
/// both stamp is over this text.
pub const SCHEMA_SQL: &str = include_str!("../../../aloelite/sql/schema.mssql.sql");

/// The scheme of a database reference that names this backend.
pub const SCHEMES: &[&str] = &["mssql://"];

/// Whether `db_ref` names a SQL Server store rather than a file.
pub fn is_reference(db_ref: &str) -> bool {
    SCHEMES.iter().any(|scheme| db_ref.starts_with(scheme))
}

/// Open the store at `url` on the platform clock and entropy, installing the
/// schema if the store is new or the script has changed.
pub fn open(url: &str) -> Result<Db> {
    open_with(
        url,
        aloelite_store::clock::system_clock(),
        ego_platform::entropy::SystemEntropy,
    )
}

/// [`open`] with an injected clock and entropy source.
pub fn open_with(
    url: &str,
    clock: impl Clock + 'static,
    rng: impl CryptoRngCore + Send + 'static,
) -> Result<Db> {
    Ok(Db::with_backend(
        Box::new(MssqlBackend::connect(url)?),
        clock,
        rng,
    ))
}

/// A volume store in a SQL Server database.
pub struct MssqlBackend {
    session: Session,
    /// A statement's text as the server takes it, and the name bound to
    /// each of its `@Pn`, in order.
    rewritten: RefCell<HashMap<String, (String, Vec<String>)>>,
    in_transaction: Cell<bool>,
}

impl MssqlBackend {
    /// Connect, refuse a server that is too old, set the session, gate on
    /// the schema era, install the schema, stamp.
    pub fn connect(url: &str) -> Result<MssqlBackend> {
        let backend = MssqlBackend {
            session: Session::connect(url)?,
            rewritten: RefCell::new(HashMap::new()),
            in_transaction: Cell::new(false),
        };
        backend.check_capabilities()?;
        backend.configure()?;
        backend.install_schema()?;
        Ok(backend)
    }
}

impl Backend for MssqlBackend {
    fn name(&self) -> &'static str {
        "mssql"
    }

    fn sql(&self, template: &Template) -> &'static str {
        override_for(template.name).unwrap_or(template.sql)
    }

    fn execute(&self, sql: &str, params: Params<'_>) -> Result<usize> {
        let (text, values) = self.bound(sql, params)?;
        self.session.execute(&text, &values)
    }

    fn query(
        &self,
        sql: &str,
        params: Params<'_>,
        each: &mut dyn FnMut(&Row<'_>) -> Result<bool>,
    ) -> Result<()> {
        // Fetched whole before the first row is handed over: `each` may run
        // another statement on this connection.
        let (text, values) = self.bound(sql, params)?;
        let (columns, rows) = self.session.query(&text, &values)?;
        for values in &rows {
            let fetched = FetchedRow {
                columns: &columns,
                values,
            };
            if !each(&Row::Fetched(&fetched))? {
                break;
            }
        }
        Ok(())
    }

    fn begin(&self) -> Result<()> {
        self.session.batch("BEGIN TRANSACTION")?;
        self.in_transaction.set(true);
        let locked = self.session.batch(&format!(
            "DECLARE @got int; \
             EXEC @got = sp_getapplock @Resource = '{LOCK_NAME}', \
             @LockMode = 'Exclusive', @LockOwner = 'Transaction', \
             @LockTimeout = {LOCK_TIMEOUT_MS}; \
             IF @got < 0 THROW {LOCK_TIMEOUT_ERRNO}, \
             'aloelite: another writer held the store''s lock too long', 1"
        ));
        if locked.is_err() {
            self.rollback();
        }
        locked
    }

    fn commit(&self) -> Result<()> {
        self.session.batch("COMMIT TRANSACTION")?;
        self.in_transaction.set(false);
        Ok(())
    }

    fn rollback(&self) {
        // A guard's THROW has already undone the transaction; the lock went
        // with it.
        self.in_transaction.set(false);
        let _ = self
            .session
            .batch("IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION");
    }

    fn in_transaction(&self) -> bool {
        self.in_transaction.get()
    }

    fn compact(&self) -> Result<()> {
        for table in TABLES {
            self.session
                .batch(&format!("ALTER INDEX ALL ON {table} REBUILD"))?;
        }
        Ok(())
    }

    fn close(self: Box<Self>) -> Result<()> {
        // the server ends a session's transaction, and its lock, with it
        self.session.close()
    }
}

// ---------------------------------------------------------------------------
// depth: this backend's text of a template
// ---------------------------------------------------------------------------

include!(concat!(env!("OUT_DIR"), "/overrides.rs"));

// ---------------------------------------------------------------------------
// depth: a statement with named binds
// ---------------------------------------------------------------------------

impl MssqlBackend {
    /// `sql` as the server takes it, and the values of its `@Pn` in order.
    fn bound(&self, sql: &str, params: Params<'_>) -> Result<(String, Vec<Value>)> {
        let mut rewritten = self.rewritten.borrow_mut();
        if !rewritten.contains_key(sql) {
            let names: Vec<&str> = params.iter().map(|(name, _)| *name).collect();
            let (text, order) = binds::rewrite(sql, &names)?;
            let bound = order.iter().map(|&i| names[i].to_owned()).collect();
            rewritten.insert(sql.to_owned(), (text, bound));
        }
        let (text, bound) = &rewritten[sql];
        let values = bound
            .iter()
            .map(|name| {
                // by name each time: two callers of one statement need not
                // give its values in the same order
                let (_, value) =
                    params
                        .iter()
                        .find(|(given, _)| given == name)
                        .ok_or_else(|| {
                            FsError::internal(format!(
                                "the statement binds {name}, which was not given"
                            ))
                        })?;
                Ok(match value.to_sql()? {
                    ToSqlOutput::Borrowed(value) => Value::try_from(value)
                        .map_err(|e| FsError::internal(format!("a bound value: {e}")))?,
                    ToSqlOutput::Owned(value) => value,
                    _ => {
                        return Err(FsError::internal(
                            "a bound value has no storage class this backend can send",
                        ));
                    }
                })
            })
            .collect::<Result<Vec<Value>>>()?;
        Ok((text.clone(), values))
    }
}

// ---------------------------------------------------------------------------
// depth: open-time checks, and installing the schema under the era gate
// ---------------------------------------------------------------------------

impl MssqlBackend {
    fn check_capabilities(&self) -> Result<()> {
        let (_, rows) = self.session.select(
            "SELECT CAST(SERVERPROPERTY('ProductMajorVersion') AS int), \
             CAST(SERVERPROPERTY('EngineEdition') AS int)",
        )?;
        let (major, edition) = match rows.first().map(Vec::as_slice) {
            Some([major, Value::Integer(edition)]) => (
                match major {
                    Value::Integer(major) => *major,
                    _ => 0,
                },
                *edition,
            ),
            _ => return Err(FsError::internal("the server reported no version")),
        };
        if !AZURE_EDITIONS.contains(&edition) && major < MIN_MSSQL {
            return Err(FsError::unsupported(format!(
                "SQL Server version {major} is too old for aloelite (needs SQL Server 2025, version {MIN_MSSQL}, or Azure SQL)."
            )));
        }
        Ok(())
    }

    fn configure(&self) -> Result<()> {
        for setting in SESSION {
            self.session.batch(setting)?;
        }
        self.session
            .batch(&format!("SET LOCK_TIMEOUT {LOCK_TIMEOUT_MS}"))
    }

    /// Gate on the store's schema era, install the schema, stamp.
    ///
    /// A store stamped with the current era and this script's hash is left
    /// untouched: an open then reads one row pair and takes no lock.
    /// Otherwise the script runs in one transaction under the store's write
    /// lock, so two first opens of a new store install it once, in turn.
    ///
    /// SQL Server stores begin at era 5, so there is no table-shape
    /// migration yet; a new era that changes a table adds its step here, as
    /// it does in the Python backend.
    fn install_schema(&self) -> Result<()> {
        let digest = hex::encode(Sha256::digest(SCHEMA_SQL.as_bytes()));
        let (current, era) = self.stamp(&digest)?;
        if current {
            return Ok(());
        }
        if era == 0 {
            self.snapshot_reads()?;
        }
        self.begin()?;
        let installed = self.install_schema_locked(&digest);
        match installed {
            Ok(()) => self.commit(),
            Err(e) => {
                self.rollback();
                Err(e)
            }
        }
    }

    fn install_schema_locked(&self, digest: &str) -> Result<()> {
        // another opener may have installed it meanwhile
        if self.stamp(digest)?.0 {
            return Ok(());
        }
        for batch in schema::batches(SCHEMA_SQL) {
            self.session.batch(&batch)?;
        }
        self.session.batch(&format!(
            "IF OBJECT_ID('{META_TABLE}', 'U') IS NULL \
             CREATE TABLE {META_TABLE} (\
             [key] varchar(64) COLLATE Latin1_General_100_BIN2_UTF8 PRIMARY KEY, \
             value varchar(255) COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL)"
        ))?;
        for (key, value) in [
            ("schema_era", SCHEMA_ERA.to_string()),
            ("schema_hash", digest.to_owned()),
        ] {
            self.session.execute(
                &format!(
                    "UPDATE {META_TABLE} SET value = @P2 WHERE [key] = @P1; \
                     IF @@ROWCOUNT = 0 INSERT INTO {META_TABLE} ([key], value) \
                     VALUES (@P1, @P2)"
                ),
                &[Value::Text(key.to_owned()), Value::Text(value)],
            )?;
        }
        Ok(())
    }

    /// Whether the store carries this build's era and this script's hash,
    /// and the era it carries (0 for a new store); an error for a store
    /// from a newer era.
    fn stamp(&self, digest: &str) -> Result<(bool, i64)> {
        let (_, exists) = self
            .session
            .select(&format!("SELECT OBJECT_ID('{META_TABLE}', 'U')"))?;
        let mut meta: HashMap<String, String> = HashMap::new();
        if !matches!(
            exists.first().map(Vec::as_slice),
            Some([Value::Null]) | None
        ) {
            let (_, rows) = self
                .session
                .select(&format!("SELECT [key], value FROM {META_TABLE}"))?;
            for row in rows {
                if let [Value::Text(key), Value::Text(value)] = row.as_slice() {
                    meta.insert(key.clone(), value.clone());
                }
            }
        }
        let era: i64 = meta
            .get("schema_era")
            .and_then(|era| era.parse().ok())
            .unwrap_or(0);
        if era > SCHEMA_ERA {
            return Err(FsError::unsupported(format!(
                "store was written by a newer aloelite (schema era {era}; this build understands {SCHEMA_ERA}). Upgrade aloelite to open it."
            )));
        }
        let current =
            era == SCHEMA_ERA && meta.get("schema_hash").map(String::as_str) == Some(digest);
        Ok((current, era))
    }

    /// Let readers see the last committed rows instead of waiting for a
    /// writer's, as they do on every other backend. Azure SQL has it on. It
    /// can be changed only while no one else is in the database, and by its
    /// owner: a store where it cannot be is still a store, with readers
    /// that wait.
    fn snapshot_reads(&self) -> Result<()> {
        let (_, rows) = self.session.select(
            "SELECT CAST(is_read_committed_snapshot_on AS int) FROM sys.databases \
             WHERE database_id = DB_ID()",
        )?;
        if !matches!(rows.first().map(Vec::as_slice), Some([Value::Integer(1)])) {
            let _ = self
                .session
                .batch("ALTER DATABASE CURRENT SET READ_COMMITTED_SNAPSHOT ON WITH NO_WAIT");
        }
        Ok(())
    }
}
