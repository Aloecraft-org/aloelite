//! Storage backends: the one seam between the engine and a SQL database.
//!
//! [`crate::db::Db`] owns the templates, the id mints and the transaction
//! boundary, and asks a [`Backend`] for everything a particular database
//! does its own way: which text of a template it runs, running it, and
//! beginning and ending a transaction. The twin of `aloelite/backends/` in
//! the Python engine.
//!
//! The backend built into this crate is SQLite ([`crate::sqlite`]), on every
//! target. A backend that needs a network or a driver is another crate,
//! which implements [`Backend`] and hands it to [`crate::db::Db::with_backend`];
//! this crate never names one.
//!
//! Values cross the seam as rusqlite's own vocabulary ([`ToSql`] going in,
//! [`FromSql`] coming out): every id and record type already speaks it, and
//! its five storage classes are what any of these databases store.

use rusqlite::Connection;
use rusqlite::types::{FromSql, ToSql, Value, ValueRef};

use crate::errors::{FsError, Result};

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// Named binds, as `rusqlite::named_params!` builds them: `(":name", value)`.
pub type Params<'a> = &'a [(&'a str, &'a dyn ToSql)];

/// One statement of `aloelite/config/sql-templates.yaml`: its name
/// (`"mutation.create_edge"`) and the reference text. A backend that cannot
/// run the reference text finds its own by the name.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Template {
    pub name: &'static str,
    pub sql: &'static str,
}

/// What the engine may be asked to run: a [`Template`], or SQL written out
/// (the host-only statements and the tests).
pub trait Statement {
    fn text(&self, backend: &dyn Backend) -> &str;
}

/// What a storage backend provides. One instance serves one connection, on
/// which the schema is installed and current by the time the engine has it.
pub trait Backend {
    /// The backend's name, which is also the key of a template's `dialects:`
    /// override in sql-templates.yaml.
    fn name(&self) -> &'static str;

    /// The text of `template` this backend runs.
    fn sql(&self, template: &Template) -> &'static str {
        template.sql
    }

    /// Run a statement for effect; the number of rows it changed.
    fn execute(&self, sql: &str, params: Params<'_>) -> Result<usize>;

    /// Run a statement and hand each row to `each`, in statement order,
    /// until it answers `false`.
    fn query(
        &self,
        sql: &str,
        params: Params<'_>,
        each: &mut dyn FnMut(&Row<'_>) -> Result<bool>,
    ) -> Result<()>;

    /// Open a write transaction, waiting for another writer to finish.
    fn begin(&self) -> Result<()>;

    fn commit(&self) -> Result<()>;

    /// End the open transaction, if the database has not already.
    fn rollback(&self);

    fn in_transaction(&self) -> bool;

    /// Return space freed by a prune to the host.
    fn compact(&self) -> Result<()>;

    fn close(self: Box<Self>) -> Result<()>;

    /// The SQLite connection, when that is what this backend is: for what
    /// only a SQLite store has (an image, a snapshot, storage inspection).
    fn sqlite(&self) -> Option<&Connection> {
        None
    }
}

/// One result row. Columns are read by position or by name, into any type
/// that reads from a SQLite value.
pub enum Row<'a> {
    /// A row still inside SQLite: nothing is copied until a column is read.
    Sqlite(&'a rusqlite::Row<'a>),
    /// A row a driver has already fetched.
    Fetched(&'a FetchedRow<'a>),
}

/// The columns and values of a row from a backend other than SQLite.
pub struct FetchedRow<'a> {
    pub columns: &'a [String],
    pub values: &'a [Value],
}

/// A column of a [`Row`]: a position from 0, or a name. A name matches
/// without regard to case, as SQLite matches it: a server may fold the names
/// it reports.
pub trait Column: Copy {
    fn of_sqlite<T: FromSql>(self, row: &rusqlite::Row<'_>) -> rusqlite::Result<T>;
    fn of_fetched(self, row: &FetchedRow<'_>) -> rusqlite::Result<usize>;
}

impl Row<'_> {
    pub fn get<I: Column, T: FromSql>(&self, column: I) -> Result<T> {
        match self {
            Row::Sqlite(row) => Ok(column.of_sqlite(row)?),
            Row::Fetched(row) => {
                let index = column.of_fetched(row)?;
                let value = &row.values[index];
                T::column_result(ValueRef::from(value)).map_err(|e| {
                    FsError::Sqlite(rusqlite::Error::FromSqlConversionFailure(
                        index,
                        value.data_type(),
                        Box::new(e),
                    ))
                })
            }
        }
    }
}

// ---------------------------------------------------------------------------
// depth: the two kinds of statement and of column
// ---------------------------------------------------------------------------

impl Statement for Template {
    fn text(&self, backend: &dyn Backend) -> &str {
        backend.sql(self)
    }
}

impl Statement for &str {
    fn text(&self, _backend: &dyn Backend) -> &str {
        self
    }
}

impl Statement for &String {
    fn text(&self, _backend: &dyn Backend) -> &str {
        self
    }
}

impl Column for usize {
    fn of_sqlite<T: FromSql>(self, row: &rusqlite::Row<'_>) -> rusqlite::Result<T> {
        row.get(self)
    }

    fn of_fetched(self, row: &FetchedRow<'_>) -> rusqlite::Result<usize> {
        if self < row.values.len() {
            Ok(self)
        } else {
            Err(rusqlite::Error::InvalidColumnIndex(self))
        }
    }
}

impl Column for &str {
    fn of_sqlite<T: FromSql>(self, row: &rusqlite::Row<'_>) -> rusqlite::Result<T> {
        row.get(self)
    }

    fn of_fetched(self, row: &FetchedRow<'_>) -> rusqlite::Result<usize> {
        row.columns
            .iter()
            .position(|name| name.eq_ignore_ascii_case(self))
            .ok_or_else(|| rusqlite::Error::InvalidColumnName(self.to_owned()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_fetched_row_reads_by_position_and_by_name_in_any_case() {
        let columns = ["node_id".to_owned(), "n_c".to_owned(), "size".to_owned()];
        let values = [
            Value::Text("n1".to_owned()),
            Value::Blob(vec![1, 2]),
            Value::Null,
        ];
        let fetched = FetchedRow {
            columns: &columns,
            values: &values,
        };
        let row = Row::Fetched(&fetched);
        assert_eq!(row.get::<_, String>(0).unwrap(), "n1");
        assert_eq!(row.get::<_, Vec<u8>>("N_c").unwrap(), vec![1, 2]);
        assert_eq!(row.get::<_, Option<i64>>("size").unwrap(), None);
        assert!(row.get::<_, i64>("size").is_err()); // NULL is not an integer
        assert!(row.get::<_, i64>("absent").is_err());
        assert!(row.get::<_, i64>(3).is_err());
    }
}
