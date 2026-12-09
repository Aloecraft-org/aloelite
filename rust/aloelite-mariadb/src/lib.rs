//! The MariaDB backend: a volume store in a MariaDB database.
//!
//! ```no_run
//! let db = aloelite_mariadb::open("mariadb://user:password@host/database")?;
//! # Ok::<(), aloelite_core::FsError>(())
//! ```
//!
//! The twin of `aloelite/backends/mariadb.py`, and it keeps the same store:
//! the tables of `aloelite/sql/schema.mariadb.sql` in that database (one
//! store per database), the same era stamp and script hash in
//! `aloelite_meta`, the same named lock. A store one engine made, the other
//! opens. A server on a unix socket is named in the query:
//! `mariadb://user@/database?unix_socket=/run/mysqld/mysqld.sock`.
//!
//! Writers take turns. A transaction holds one named lock for the whole
//! store, which is what SQLite's single writer gives the engine and what
//! every operation was written against. Readers never wait for it.
//!
//! MySQL is not MariaDB: the schema relies on statements MySQL does not
//! have, and a MySQL server is refused.
//!
//! The connection is not encrypted: this crate links no TLS library yet, so
//! a reference that asks for one (`?ssl_ca=`) is refused.
//!
//! Native only. Nothing that builds for a wasm target depends on this crate.

use std::cell::{Cell, RefCell};
use std::collections::HashMap;

use aloelite_core::backend::{Backend, FetchedRow, Params, Row, Template};
use aloelite_core::db::SCHEMA_ERA;
use aloelite_core::platform::{Clock, CryptoRngCore};
use aloelite_core::{Db, FsError, Result};
use mysql::consts::{CapabilityFlags, ColumnType};
use mysql::prelude::Queryable;
use mysql::{Conn, OptsBuilder};
use rusqlite::types::{ToSqlOutput, Value, ValueRef};
use sha2::{Digest, Sha256};

mod binds;
mod reference;
mod schema;

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// The oldest long-term release the test suite is run against.
pub const MIN_MARIADB: (u32, u32) = (10, 6);

/// How long a writer waits for another connection's write, in seconds. The
/// same wait as the SQLite backend's busy_timeout.
pub const LOCK_TIMEOUT_S: u32 = 5;

/// The store's write lock, a server-wide name: one per database, so two
/// stores on one server do not wait on each other. The Python engine uses
/// the same name, and must.
pub const LOCK_NAME: &str = "CONCAT('aloelite:', MD5(DATABASE()))";

/// Where the schema era and the schema script's hash are kept (SQLite keeps
/// its era in `PRAGMA user_version`).
pub const META_TABLE: &str = "aloelite_meta";

/// What the engine's statements assume of a session. PIPES_AS_CONCAT: `||`
/// joins strings. NO_BACKSLASH_ESCAPES: a backslash in a string is a
/// backslash. STRICT_ALL_TABLES: a value that does not fit is an error, not
/// a value cut short.
pub const SQL_MODE: &str =
    "STRICT_ALL_TABLES,PIPES_AS_CONCAT,NO_BACKSLASH_ESCAPES,NO_ENGINE_SUBSTITUTION";

/// Byte order, case matters, a trailing space matters: SQLite's BINARY. Set
/// for the connection as well as the columns, so that two bound values
/// compare the way a value and a column do.
pub const COLLATION: &str = "utf8mb4_nopad_bin";

/// Server errors that are an integrity violation without saying so in
/// their SQLSTATE: a SIGNAL from a guard trigger, and a failed CHECK.
pub const INTEGRITY_ERRNOS: &[u16] = &[1644, 4025];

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
    "`lock`",
    "xattr",
    "volume_key",
    "key_event",
];

/// How many prepared statements the driver keeps: more than the engine has
/// templates.
pub const STATEMENT_CACHE: usize = 256;

/// What every connection asks of the server. CLIENT_FOUND_ROWS: a statement
/// reports the rows it matched, as SQLite and PostgreSQL count, not only
/// the rows whose values changed.
pub const CAPABILITIES: CapabilityFlags = CapabilityFlags::CLIENT_FOUND_ROWS;

/// The character set number of a column that holds bytes, not text.
pub const BINARY_CHARSET: u16 = 63;

/// The schema script, shared with the Python engine byte for byte: the hash
/// both stamp is over this text.
pub const SCHEMA_SQL: &str = include_str!("../../../aloelite/sql/schema.mariadb.sql");

/// The scheme of a database reference that names this backend.
pub const SCHEMES: &[&str] = &["mariadb://"];

/// Whether `db_ref` names a MariaDB store rather than a file.
pub fn is_reference(db_ref: &str) -> bool {
    SCHEMES.iter().any(|scheme| db_ref.starts_with(scheme))
}

/// The driver's connection options for `url`, for a caller that wants a
/// connection of its own to the same server (a test making a database).
pub fn options(url: &str) -> Result<OptsBuilder> {
    reference::options(url)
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
        Box::new(MariadbBackend::connect(url)?),
        clock,
        rng,
    ))
}

/// A volume store in a MariaDB database.
pub struct MariadbBackend {
    conn: RefCell<Conn>,
    /// A statement's text as the server takes it, and the name bound to
    /// each of its `?`.
    rewritten: RefCell<HashMap<String, (String, Vec<String>)>>,
    in_transaction: Cell<bool>,
    /// This connection holds the store's write lock.
    locked: Cell<bool>,
}

impl MariadbBackend {
    /// Connect, refuse a server that is not a recent enough MariaDB, set the
    /// session, gate on the schema era, install the schema, stamp.
    pub fn connect(url: &str) -> Result<MariadbBackend> {
        let conn = Conn::new(reference::options(url)?).map_err(store_error)?;
        let backend = MariadbBackend {
            conn: RefCell::new(conn),
            rewritten: RefCell::new(HashMap::new()),
            in_transaction: Cell::new(false),
            locked: Cell::new(false),
        };
        backend.check_capabilities()?;
        backend.configure()?;
        backend.install_schema()?;
        Ok(backend)
    }
}

impl Backend for MariadbBackend {
    fn name(&self) -> &'static str {
        "mariadb"
    }

    fn sql(&self, template: &Template) -> &'static str {
        override_for(template.name).unwrap_or(template.sql)
    }

    fn execute(&self, sql: &str, params: Params<'_>) -> Result<usize> {
        let (text, values) = self.bound(sql, params)?;
        let mut conn = self.conn.borrow_mut();
        let result = conn.exec_iter(text, values).map_err(store_error)?;
        Ok(result.affected_rows() as usize)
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
        let (columns, rows) = {
            let mut conn = self.conn.borrow_mut();
            let mut result = conn.exec_iter(text, values).map_err(store_error)?;
            let kinds: Vec<Kind> = result.columns().as_ref().iter().map(Kind::of).collect();
            let names: Vec<String> = result
                .columns()
                .as_ref()
                .iter()
                .map(|column| column.name_str().into_owned())
                .collect();
            let mut rows: Vec<Vec<Value>> = Vec::new();
            if let Some(set) = result.iter() {
                for row in set {
                    let row = row.map_err(store_error)?;
                    rows.push(
                        row.unwrap()
                            .into_iter()
                            .zip(&kinds)
                            .map(|(value, kind)| reading(value, *kind))
                            .collect::<Result<_>>()?,
                    );
                }
            }
            (names, rows)
        };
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
        self.lock()?;
        if let Err(e) = self.batch("START TRANSACTION") {
            self.unlock();
            return Err(e);
        }
        self.in_transaction.set(true);
        Ok(())
    }

    fn commit(&self) -> Result<()> {
        let done = self.batch("COMMIT");
        if done.is_ok() {
            self.in_transaction.set(false);
            self.unlock();
        }
        done
    }

    fn rollback(&self) {
        if self.in_transaction.replace(false) {
            let _ = self.batch("ROLLBACK");
        }
        self.unlock();
    }

    fn in_transaction(&self) -> bool {
        self.in_transaction.get()
    }

    fn compact(&self) -> Result<()> {
        self.batch(&format!("OPTIMIZE TABLE {}", TABLES.join(", ")))
    }

    fn close(self: Box<Self>) -> Result<()> {
        // the server releases a session's named locks with the session
        drop(self.conn.into_inner());
        Ok(())
    }
}

// ---------------------------------------------------------------------------
// depth: this backend's text of a template
// ---------------------------------------------------------------------------

include!(concat!(env!("OUT_DIR"), "/overrides.rs"));

// ---------------------------------------------------------------------------
// depth: running a statement with named binds
// ---------------------------------------------------------------------------

impl MariadbBackend {
    /// `sql` as the server takes it, and the values of its `?` in order.
    /// The statement is prepared by the driver, which keeps the ones it has
    /// seen (`STATEMENT_CACHE`).
    fn bound(&self, sql: &str, params: Params<'_>) -> Result<(String, mysql::Params)> {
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
                    ToSqlOutput::Borrowed(value) => sending(value)?,
                    ToSqlOutput::Owned(value) => sending(ValueRef::from(&value))?,
                    _ => {
                        return Err(FsError::internal(
                            "a bound value has no storage class this backend can send",
                        ));
                    }
                })
            })
            .collect::<Result<Vec<mysql::Value>>>()?;
        let values = if values.is_empty() {
            mysql::Params::Empty
        } else {
            mysql::Params::Positional(values)
        };
        Ok((text.clone(), values))
    }

    /// Statements with no binds and no rows the caller wants.
    fn batch(&self, sql: &str) -> Result<()> {
        self.conn.borrow_mut().query_drop(sql).map_err(store_error)
    }

    fn scalar<T: mysql::prelude::FromValue>(&self, sql: &str) -> Result<Option<T>> {
        self.conn.borrow_mut().query_first(sql).map_err(store_error)
    }
}

fn sending(value: ValueRef<'_>) -> Result<mysql::Value> {
    Ok(match value {
        ValueRef::Null => mysql::Value::NULL,
        ValueRef::Integer(v) => mysql::Value::Int(v),
        ValueRef::Real(v) => mysql::Value::Double(v),
        ValueRef::Text(v) => mysql::Value::Bytes(v.to_vec()),
        ValueRef::Blob(v) => mysql::Value::Bytes(v.to_vec()),
    })
}

// ---------------------------------------------------------------------------
// depth: a result value, as one of SQLite's five storage classes
// ---------------------------------------------------------------------------

/// What a column's byte strings are.
#[derive(Clone, Copy)]
enum Kind {
    Text,
    Blob,
    /// sum() over bigint is a DECIMAL here; the engine expects the integer
    /// SQLite and PostgreSQL give.
    Decimal,
}

impl Kind {
    fn of(column: &mysql::Column) -> Kind {
        match column.column_type() {
            ColumnType::MYSQL_TYPE_DECIMAL | ColumnType::MYSQL_TYPE_NEWDECIMAL => Kind::Decimal,
            _ if column.character_set() == BINARY_CHARSET => Kind::Blob,
            _ => Kind::Text,
        }
    }
}

fn reading(value: mysql::Value, kind: Kind) -> Result<Value> {
    Ok(match (value, kind) {
        (mysql::Value::NULL, _) => Value::Null,
        (mysql::Value::Int(v), _) => Value::Integer(v),
        (mysql::Value::UInt(v), _) => Value::Integer(
            i64::try_from(v)
                .map_err(|_| FsError::internal("an unsigned value too large for the engine"))?,
        ),
        (mysql::Value::Float(v), _) => Value::Real(f64::from(v)),
        (mysql::Value::Double(v), _) => Value::Real(v),
        (mysql::Value::Bytes(v), Kind::Blob) => Value::Blob(v),
        (mysql::Value::Bytes(v), Kind::Text) => Value::Text(
            String::from_utf8(v)
                .map_err(|e| FsError::internal(format!("a text column is not UTF-8: {e}")))?,
        ),
        (mysql::Value::Bytes(v), Kind::Decimal) => decimal(&v)?,
        (other, _) => {
            return Err(FsError::internal(format!(
                "a column value has no reading here: {other:?}"
            )));
        }
    })
}

fn decimal(text: &[u8]) -> Result<Value> {
    let text =
        std::str::from_utf8(text).map_err(|_| FsError::internal("a decimal that is not text"))?;
    let bad = || FsError::internal(format!("a decimal the engine cannot read: {text}"));
    Ok(if text.contains('.') {
        Value::Real(text.parse().map_err(|_| bad())?)
    } else {
        Value::Integer(text.parse().map_err(|_| bad())?)
    })
}

// ---------------------------------------------------------------------------
// depth: the store's write lock. A named lock belongs to the session, not to
// the transaction, so it is released by hand; the server releases it when a
// connection is lost.
// ---------------------------------------------------------------------------

impl MariadbBackend {
    fn lock(&self) -> Result<()> {
        let got: Option<Option<i64>> =
            self.scalar(&format!("SELECT GET_LOCK({LOCK_NAME}, {LOCK_TIMEOUT_S})"))?;
        if got.flatten() != Some(1) {
            return Err(FsError::Store {
                backend: "mariadb",
                message: "another writer held the store's lock too long".to_owned(),
                constraint: false,
            });
        }
        self.locked.set(true);
        Ok(())
    }

    fn unlock(&self) {
        if self.locked.replace(false) {
            // on an error the connection is gone, and its locks with it
            let _ = self.batch(&format!("DO RELEASE_LOCK({LOCK_NAME})"));
        }
    }
}

// ---------------------------------------------------------------------------
// depth: open-time checks, and installing the schema under the era gate
// ---------------------------------------------------------------------------

impl MariadbBackend {
    fn check_capabilities(&self) -> Result<()> {
        let version: String = self
            .scalar("SELECT VERSION()")?
            .ok_or_else(|| FsError::internal("the server reported no version"))?;
        let Some((major, minor)) = schema::mariadb_version(&version) else {
            return Err(FsError::unsupported(format!(
                "{version:?} is not a MariaDB server; aloelite's mariadb:// store needs MariaDB >= {}.{} (MySQL is not supported).",
                MIN_MARIADB.0, MIN_MARIADB.1
            )));
        };
        if (major, minor) < MIN_MARIADB {
            return Err(FsError::unsupported(format!(
                "MariaDB {major}.{minor} is too old for aloelite (needs MariaDB >= {}.{}).",
                MIN_MARIADB.0, MIN_MARIADB.1
            )));
        }
        Ok(())
    }

    fn configure(&self) -> Result<()> {
        self.batch(&format!("SET NAMES utf8mb4 COLLATE {COLLATION}"))?;
        self.batch(&format!("SET SESSION sql_mode = '{SQL_MODE}'"))?;
        // What PostgreSQL does by default: a statement sees what was
        // committed before it. The store's write lock orders the writers.
        self.batch("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
    }

    /// Gate on the store's schema era, install the schema, stamp.
    ///
    /// A store stamped with the current era and this script's hash is left
    /// untouched: an open then reads one row pair and takes no lock.
    /// Otherwise the script runs under the store's write lock, so two first
    /// opens of a new store install it in turn. MariaDB commits at each DDL
    /// statement, so this is not one transaction: the stamp is written
    /// last, and an install that stopped half way is run again, whole, by
    /// the next open.
    ///
    /// MariaDB stores begin at era 5, so there is no table-shape migration
    /// yet; a new era that changes a table adds its step here, as it does
    /// in the Python backend.
    fn install_schema(&self) -> Result<()> {
        let digest = hex::encode(Sha256::digest(SCHEMA_SQL.as_bytes()));
        if self.is_current(&digest)? {
            return Ok(());
        }
        self.lock()?;
        let installed = self.install_schema_locked(&digest);
        self.unlock();
        installed
    }

    fn install_schema_locked(&self, digest: &str) -> Result<()> {
        // another opener may have installed it meanwhile
        if self.is_current(digest)? {
            return Ok(());
        }
        for statement in schema::statements(SCHEMA_SQL) {
            self.batch(&statement)?;
        }
        self.batch(&format!(
            "CREATE TABLE IF NOT EXISTS {META_TABLE} \
             (`key` varchar(64) PRIMARY KEY, value text NOT NULL) \
             ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = {COLLATION}"
        ))?;
        let mut conn = self.conn.borrow_mut();
        for (key, value) in [
            ("schema_era", SCHEMA_ERA.to_string()),
            ("schema_hash", digest.to_owned()),
        ] {
            conn.exec_drop(
                format!(
                    "INSERT INTO {META_TABLE} (`key`, value) VALUES (?, ?) \
                     ON DUPLICATE KEY UPDATE value = VALUES(value)"
                ),
                (key, value),
            )
            .map_err(store_error)?;
        }
        Ok(())
    }

    /// Whether the store carries this build's era and this script's hash;
    /// an error for a store from a newer era.
    fn is_current(&self, digest: &str) -> Result<bool> {
        let rows: Vec<(String, String)> = match self
            .conn
            .borrow_mut()
            .query(format!("SELECT `key`, value FROM {META_TABLE}"))
        {
            Ok(rows) => rows,
            // no such table: a new store
            Err(mysql::Error::MySqlError(e)) if e.code == schema::NO_SUCH_TABLE => Vec::new(),
            Err(e) => return Err(store_error(e)),
        };
        let meta: HashMap<String, String> = rows.into_iter().collect();
        let era: i64 = meta
            .get("schema_era")
            .and_then(|era| era.parse().ok())
            .unwrap_or(0);
        if era > SCHEMA_ERA {
            return Err(FsError::unsupported(format!(
                "store was written by a newer aloelite (schema era {era}; this build understands {SCHEMA_ERA}). Upgrade aloelite to open it."
            )));
        }
        Ok(era == SCHEMA_ERA && meta.get("schema_hash").map(String::as_str) == Some(digest))
    }
}

// ---------------------------------------------------------------------------
// depth: errors
// ---------------------------------------------------------------------------

/// The server's own message, and whether it is an integrity violation:
/// SQLSTATE class 23, or one of the two the server files elsewhere.
fn store_error(e: mysql::Error) -> FsError {
    let (message, constraint) = match &e {
        mysql::Error::MySqlError(my) => (
            my.message.clone(),
            my.state.starts_with("23") || INTEGRITY_ERRNOS.contains(&my.code),
        ),
        other => (other.to_string(), false),
    };
    FsError::Store {
        backend: "mariadb",
        message,
        constraint,
    }
}
