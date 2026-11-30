//! The PostgreSQL backend: a volume store in a PostgreSQL schema.
//!
//! ```no_run
//! let db = aloelite_postgres::open("postgresql://user@host/database")?;
//! # Ok::<(), aloelite_core::FsError>(())
//! ```
//!
//! The twin of `aloelite/backends/postgres.py`, and it keeps the same store:
//! the tables of `aloelite/sql/schema.postgres.sql` in the connection's
//! search_path (one database can hold several stores, one per schema:
//! `...?options=-csearch_path%3Dname`), the same era stamp and script hash in
//! `aloelite_meta`, the same advisory lock. A store one engine made, the
//! other opens.
//!
//! Writers take turns. A transaction holds one advisory lock for the whole
//! store, which is what SQLite's single writer gives the engine and what
//! every operation was written against. Readers never wait for it.
//!
//! The connection is not encrypted: this crate links no TLS library yet, so
//! a server that requires TLS refuses it.
//!
//! Native only. Nothing that builds for a wasm target depends on this crate.

use std::cell::{Cell, RefCell};
use std::collections::HashMap;
use std::error::Error as StdError;

use aloelite_core::backend::{Backend, FetchedRow, Params, Row, Template};
use aloelite_core::db::SCHEMA_ERA;
use aloelite_core::platform::{Clock, CryptoRngCore};
use aloelite_core::{Db, FsError, Result};
use postgres::types::{FromSql, ToSql, Type};
use postgres::{Client, NoTls};
use rusqlite::types::{ToSqlOutput, Value, ValueRef};
use sha2::{Digest, Sha256};

mod binds;

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// `CREATE OR REPLACE TRIGGER`, which the schema script relies on, arrived
/// in 14.
pub const MIN_POSTGRES: i64 = 14;

/// How long a writer waits for another connection's write, in milliseconds.
/// The same wait as the SQLite backend's busy_timeout.
pub const LOCK_TIMEOUT_MS: u64 = 5000;

/// First key of the store's advisory lock; the second is a hash of the
/// schema name, so two stores in one database do not wait on each other.
/// The Python engine uses the same number, and must.
pub const LOCK_CLASS: i32 = 0x0A10_E117;

/// Where the schema era and the schema script's hash are kept (SQLite keeps
/// its era in `PRAGMA user_version`).
pub const META_TABLE: &str = "aloelite_meta";

/// The schema script, shared with the Python engine byte for byte: the hash
/// both stamp is over this text.
pub const SCHEMA_SQL: &str = include_str!("../../../aloelite/sql/schema.postgres.sql");

/// The schemes of a database reference that name this backend.
pub const SCHEMES: &[&str] = &["postgresql://", "postgres://"];

/// Whether `db_ref` names a PostgreSQL store rather than a file.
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
        Box::new(PostgresBackend::connect(url)?),
        clock,
        rng,
    ))
}

/// A volume store in a PostgreSQL schema.
pub struct PostgresBackend {
    client: RefCell<Client>,
    prepared: RefCell<HashMap<(String, String), Prepared>>,
    in_transaction: Cell<bool>,
}

impl PostgresBackend {
    /// Connect, refuse a server too old to run the schema, set the lock
    /// wait, gate on the schema era, install the schema, stamp.
    pub fn connect(url: &str) -> Result<PostgresBackend> {
        let client = Client::connect(url, NoTls).map_err(store_error)?;
        let backend = PostgresBackend {
            client: RefCell::new(client),
            prepared: RefCell::new(HashMap::new()),
            in_transaction: Cell::new(false),
        };
        backend.check_capabilities()?;
        backend.batch(&format!("SET lock_timeout = {LOCK_TIMEOUT_MS}"))?;
        backend.install_schema()?;
        Ok(backend)
    }
}

impl Backend for PostgresBackend {
    fn name(&self) -> &'static str {
        "postgres"
    }

    fn sql(&self, template: &Template) -> &'static str {
        override_for(template.name).unwrap_or(template.sql)
    }

    fn execute(&self, sql: &str, params: Params<'_>) -> Result<usize> {
        self.bound(sql, params, |client, prepared, values| {
            let changed = client
                .execute(&prepared.statement, values)
                .map_err(store_error)?;
            Ok(changed as usize)
        })
    }

    fn query(
        &self,
        sql: &str,
        params: Params<'_>,
        each: &mut dyn FnMut(&Row<'_>) -> Result<bool>,
    ) -> Result<()> {
        // Fetched whole before the first row is handed over: `each` may run
        // another statement on this connection.
        let (columns, rows) = self.bound(sql, params, |client, prepared, values| {
            let rows = client
                .query(&prepared.statement, values)
                .map_err(store_error)?;
            Ok((prepared.columns.clone(), rows))
        })?;
        for row in rows {
            let values = (0..columns.len())
                .map(|i| row.try_get::<_, Reading>(i).map(|cell| cell.0))
                .collect::<std::result::Result<Vec<Value>, _>>()
                .map_err(store_error)?;
            let fetched = FetchedRow {
                columns: &columns,
                values: &values,
            };
            if !each(&Row::Fetched(&fetched))? {
                break;
            }
        }
        Ok(())
    }

    fn begin(&self) -> Result<()> {
        self.batch("BEGIN")?;
        self.in_transaction.set(true);
        let locked = self.batch(&format!(
            "SELECT pg_advisory_xact_lock({LOCK_CLASS}, hashtext(current_schema()))"
        ));
        if locked.is_err() {
            self.rollback();
        }
        locked
    }

    fn commit(&self) -> Result<()> {
        self.batch("COMMIT")?;
        self.in_transaction.set(false);
        Ok(())
    }

    fn rollback(&self) {
        if self.in_transaction.replace(false) {
            let _ = self.batch("ROLLBACK");
        }
    }

    fn in_transaction(&self) -> bool {
        self.in_transaction.get()
    }

    fn compact(&self) -> Result<()> {
        self.batch("VACUUM")
    }

    fn close(self: Box<Self>) -> Result<()> {
        self.client.into_inner().close().map_err(store_error)
    }
}

// ---------------------------------------------------------------------------
// depth: this backend's text of a template
// ---------------------------------------------------------------------------

include!(concat!(env!("OUT_DIR"), "/overrides.rs"));

// ---------------------------------------------------------------------------
// depth: running a statement with named binds
// ---------------------------------------------------------------------------

/// A statement the server has prepared, for one shape of its binds.
struct Prepared {
    statement: postgres::Statement,
    /// For `$1..`, which of the caller's values each one is.
    order: Vec<usize>,
    columns: Vec<String>,
}

/// One bound value, borrowed from the caller's.
enum Bound<'a> {
    Integer(i64),
    Real(f64),
    Text(&'a str),
    Blob(&'a [u8]),
}

impl Bound<'_> {
    fn as_sql(&self) -> &(dyn ToSql + Sync) {
        match self {
            Bound::Integer(v) => v,
            Bound::Real(v) => v,
            Bound::Text(v) => v,
            Bound::Blob(v) => v,
        }
    }
}

impl PostgresBackend {
    /// Prepare `sql` for these values (once per shape) and hand the
    /// statement and the values, in `$n` order, to `run`.
    ///
    /// The shape is the storage class of each value. It decides two things
    /// the server cannot work out from a bare `$n`: a NULL is written into
    /// the statement as the literal (a NULL parameter has no type, and
    /// "$1 IS NULL" then cannot be planned), and every other bind is
    /// declared with the type of its value.
    fn bound<T>(
        &self,
        sql: &str,
        params: Params<'_>,
        run: impl FnOnce(&mut Client, &Prepared, &[&(dyn ToSql + Sync)]) -> Result<T>,
    ) -> Result<T> {
        let outputs = params
            .iter()
            .map(|(_, value)| value.to_sql())
            .collect::<rusqlite::Result<Vec<ToSqlOutput<'_>>>>()?;
        let values = outputs
            .iter()
            .map(|output| match output {
                ToSqlOutput::Borrowed(value) => Ok(*value),
                ToSqlOutput::Owned(value) => Ok(ValueRef::from(value)),
                _ => Err(FsError::internal(
                    "a bound value has no storage class this backend can send",
                )),
            })
            .collect::<Result<Vec<ValueRef<'_>>>>()?;
        // The names are part of the shape: a prepared statement's binds are
        // kept by position, and two callers of one statement need not give
        // its values in the same order.
        let shape: String = params
            .iter()
            .zip(&values)
            .flat_map(|((name, _), value)| name.chars().chain([class_of(value).0]))
            .collect();

        let mut client = self.client.borrow_mut();
        let mut prepared = self.prepared.borrow_mut();
        let key = (sql.to_owned(), shape);
        if !prepared.contains_key(&key) {
            let names: Vec<&str> = params.iter().map(|(name, _)| *name).collect();
            let nulls: Vec<bool> = values
                .iter()
                .map(|value| matches!(value, ValueRef::Null))
                .collect();
            let (text, order) = binds::rewrite(sql, &names, &nulls)?;
            let types: Vec<Type> = order.iter().map(|&i| class_of(&values[i]).1).collect();
            let statement = client.prepare_typed(&text, &types).map_err(store_error)?;
            let columns = statement
                .columns()
                .iter()
                .map(|column| column.name().to_owned())
                .collect();
            prepared.insert(
                key.clone(),
                Prepared {
                    statement,
                    order,
                    columns,
                },
            );
        }
        let prepared = &prepared[&key];
        let bound: Vec<Bound<'_>> = prepared
            .order
            .iter()
            .map(|&i| match values[i] {
                ValueRef::Integer(v) => Ok(Bound::Integer(v)),
                ValueRef::Real(v) => Ok(Bound::Real(v)),
                ValueRef::Text(v) => std::str::from_utf8(v)
                    .map(Bound::Text)
                    .map_err(|e| FsError::usage(format!("a bound text is not UTF-8: {e}"))),
                ValueRef::Blob(v) => Ok(Bound::Blob(v)),
                ValueRef::Null => Err(FsError::internal("a NULL bind was not written out")),
            })
            .collect::<Result<_>>()?;
        let args: Vec<&(dyn ToSql + Sync)> = bound.iter().map(Bound::as_sql).collect();
        run(&mut client, prepared, &args)
    }

    fn batch(&self, sql: &str) -> Result<()> {
        self.client
            .borrow_mut()
            .batch_execute(sql)
            .map_err(store_error)
    }
}

/// A value's storage class as one letter of a statement's shape, and the
/// type its bind is declared with. A text is declared text: every one the
/// engine binds meets a text column or an explicit CAST.
fn class_of(value: &ValueRef<'_>) -> (char, Type) {
    match value {
        ValueRef::Null => ('n', Type::UNKNOWN),
        ValueRef::Integer(_) => ('i', Type::INT8),
        ValueRef::Real(_) => ('r', Type::FLOAT8),
        ValueRef::Text(_) => ('t', Type::TEXT),
        ValueRef::Blob(_) => ('b', Type::BYTEA),
    }
}

// ---------------------------------------------------------------------------
// depth: a result value, as one of SQLite's five storage classes
// ---------------------------------------------------------------------------

/// Any column the schema or a template can produce, read into the value the
/// engine expects from SQLite: a boolean is 0 or 1, jsonb is its text.
struct Reading(Value);

impl<'a> FromSql<'a> for Reading {
    fn from_sql(
        ty: &Type,
        raw: &'a [u8],
    ) -> std::result::Result<Self, Box<dyn StdError + Sync + Send>> {
        let value = match *ty {
            Type::BOOL => Value::Integer(i64::from(bool::from_sql(ty, raw)?)),
            Type::INT2 => Value::Integer(i64::from(i16::from_sql(ty, raw)?)),
            Type::INT4 => Value::Integer(i64::from(i32::from_sql(ty, raw)?)),
            Type::INT8 => Value::Integer(i64::from_sql(ty, raw)?),
            Type::OID => Value::Integer(i64::from(u32::from_sql(ty, raw)?)),
            Type::FLOAT4 => Value::Real(f64::from(f32::from_sql(ty, raw)?)),
            Type::FLOAT8 => Value::Real(f64::from_sql(ty, raw)?),
            Type::NUMERIC => numeric(raw)?,
            Type::BYTEA => Value::Blob(raw.to_vec()),
            // one version byte, then the document as text
            Type::JSONB => Value::Text(String::from_utf8(raw.get(1..).unwrap_or(&[]).to_vec())?),
            Type::TEXT | Type::VARCHAR | Type::BPCHAR | Type::NAME | Type::UNKNOWN | Type::JSON => {
                Value::Text(String::from_utf8(raw.to_vec())?)
            }
            _ => return Err(format!("a column of type {ty} has no reading here").into()),
        };
        Ok(Reading(value))
    }

    fn from_sql_null(_: &Type) -> std::result::Result<Self, Box<dyn StdError + Sync + Send>> {
        Ok(Reading(Value::Null))
    }

    fn accepts(_: &Type) -> bool {
        true
    }
}

/// A numeric, which is what sum() over bigint is here. The engine expects
/// the integer SQLite gives; a value with a fraction is read as a real.
///
/// Wire form: digit count, weight of the first digit, sign, display scale
/// (four 16-bit fields), then the digits in base 10000.
fn numeric(raw: &[u8]) -> std::result::Result<Value, Box<dyn StdError + Sync + Send>> {
    const NEGATIVE: u16 = 0x4000;
    const POSITIVE: u16 = 0x0000;
    let field = |i: usize| -> std::result::Result<i16, Box<dyn StdError + Sync + Send>> {
        let bytes = raw.get(i * 2..i * 2 + 2).ok_or("a numeric cut short")?;
        Ok(i16::from_be_bytes([bytes[0], bytes[1]]))
    };
    let (count, weight, sign) = (field(0)?, field(1)?, field(2)? as u16);
    if sign != POSITIVE && sign != NEGATIVE {
        return Err("a numeric that is not a number (NaN or infinity)".into());
    }
    let mut whole: i128 = 0;
    let mut real: f64 = 0.0;
    let mut fractional = false;
    for i in 0..count {
        let digit = field(4 + i as usize)?;
        let power = i32::from(weight) - i32::from(i);
        real += f64::from(digit) * 10000f64.powi(power);
        if power >= 0 {
            whole = whole * 10000 + i128::from(digit);
        } else if digit != 0 {
            fractional = true;
        }
    }
    // digits the wire form leaves out are zeros
    for _ in i32::from(count)..=i32::from(weight) {
        whole *= 10000;
    }
    let negative = sign == NEGATIVE;
    if fractional {
        return Ok(Value::Real(if negative { -real } else { real }));
    }
    let whole = if negative { -whole } else { whole };
    Ok(Value::Integer(
        i64::try_from(whole).map_err(|_| "a numeric too large for a 64-bit integer")?,
    ))
}

// ---------------------------------------------------------------------------
// depth: open-time checks, and installing the schema under the era gate
// ---------------------------------------------------------------------------

impl PostgresBackend {
    fn check_capabilities(&self) -> Result<()> {
        let version = self.setting("SELECT current_setting('server_version_num')")?;
        let major = version.parse::<i64>().unwrap_or(0) / 10000;
        if major < MIN_POSTGRES {
            return Err(FsError::unsupported(format!(
                "PostgreSQL {major} is too old for aloelite (needs PostgreSQL >= {MIN_POSTGRES})."
            )));
        }
        Ok(())
    }

    fn setting(&self, sql: &str) -> Result<String> {
        let row = self
            .client
            .borrow_mut()
            .query_one(sql, &[])
            .map_err(store_error)?;
        row.try_get(0).map_err(store_error)
    }

    /// Gate on the store's schema era, install the schema, stamp.
    ///
    /// One transaction under the store's write lock, so two first opens of a
    /// new store install it once, in turn. A store stamped with the current
    /// era and this script's hash is left untouched, and an open then writes
    /// nothing. A script that changed within an era (a view rewritten) has
    /// another hash and is run again.
    ///
    /// PostgreSQL stores begin at era 5, so there is no table-shape
    /// migration yet; a new era that changes a table adds its step here, as
    /// it does in the Python backend.
    fn install_schema(&self) -> Result<()> {
        self.begin()?;
        match self.install_schema_locked() {
            Ok(()) => self.commit(),
            Err(e) => {
                self.rollback();
                Err(e)
            }
        }
    }

    fn install_schema_locked(&self) -> Result<()> {
        let digest = hex::encode(Sha256::digest(SCHEMA_SQL.as_bytes()));
        self.batch(&format!(
            "CREATE TABLE IF NOT EXISTS {META_TABLE} \
             (key text COLLATE \"C\" PRIMARY KEY, value text NOT NULL)"
        ))?;
        let meta: HashMap<String, String> = {
            let rows = self
                .client
                .borrow_mut()
                .query(&format!("SELECT key, value FROM {META_TABLE}"), &[])
                .map_err(store_error)?;
            rows.iter().map(|row| (row.get(0), row.get(1))).collect()
        };
        let era: i64 = meta
            .get("schema_era")
            .and_then(|era| era.parse().ok())
            .unwrap_or(0);
        if era > SCHEMA_ERA {
            return Err(FsError::unsupported(format!(
                "store was written by a newer aloelite (schema era {era}; this build understands {SCHEMA_ERA}). Upgrade aloelite to open it."
            )));
        }
        let current = era == SCHEMA_ERA && meta.get("schema_hash") == Some(&digest);
        if current {
            return Ok(());
        }
        self.batch(SCHEMA_SQL)?;
        let mut client = self.client.borrow_mut();
        for (key, value) in [
            ("schema_era", SCHEMA_ERA.to_string()),
            ("schema_hash", digest),
        ] {
            client
                .execute(
                    &format!(
                        "INSERT INTO {META_TABLE} (key, value) VALUES ($1, $2) \
                         ON CONFLICT (key) DO UPDATE SET value = excluded.value"
                    ),
                    &[&key, &value],
                )
                .map_err(store_error)?;
        }
        Ok(())
    }
}

// ---------------------------------------------------------------------------
// depth: errors
// ---------------------------------------------------------------------------

/// The server's own message, and whether it is an integrity violation
/// (SQLSTATE class 23, which is also what the schema's guards raise).
fn store_error(e: postgres::Error) -> FsError {
    let (message, constraint) = match e.as_db_error() {
        Some(db) => (db.message().to_owned(), db.code().code().starts_with("23")),
        None => (e.to_string(), false),
    };
    FsError::Store {
        backend: "postgres",
        message,
        constraint,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn wire(fields: &[u16]) -> Vec<u8> {
        fields.iter().flat_map(|f| f.to_be_bytes()).collect()
    }

    #[test]
    fn a_whole_numeric_reads_as_an_integer() {
        // digit count, weight, sign, display scale, digits in base 10000
        assert_eq!(numeric(&wire(&[0, 0, 0, 0])).unwrap(), Value::Integer(0));
        assert_eq!(
            numeric(&wire(&[2, 1, 0, 0, 1, 2345])).unwrap(),
            Value::Integer(12345)
        );
        // trailing zero digits are left off the wire
        assert_eq!(
            numeric(&wire(&[1, 2, 0, 0, 7])).unwrap(),
            Value::Integer(700_000_000)
        );
        assert_eq!(
            numeric(&wire(&[1, 0, 0x4000, 0, 42])).unwrap(),
            Value::Integer(-42)
        );
    }

    #[test]
    fn a_numeric_with_a_fraction_reads_as_a_real() {
        assert_eq!(
            numeric(&wire(&[2, 0, 0x4000, 1, 1, 5000])).unwrap(),
            Value::Real(-1.5)
        );
    }

    #[test]
    fn a_numeric_that_is_not_a_number_is_refused() {
        assert!(numeric(&wire(&[0, 0, 0xC000, 0])).is_err());
        assert!(numeric(&wire(&[1, 0, 0])).is_err());
    }
}
