//! One connection to the server, and the runtime its driver runs on.
//!
//! The driver is asynchronous and the engine is not: each call here runs
//! the driver to the end of one statement on a single-threaded runtime the
//! connection owns, and returns.

use std::cell::RefCell;

use aloelite_core::{FsError, Result};
use rusqlite::types::Value;
use tiberius::{Client, Query};
use tokio::net::TcpStream;
use tokio::runtime::{Builder, Runtime};
use tokio_util::compat::{Compat, TokioAsyncWriteCompatExt};

use crate::{reference, values};

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// The server's errors that are an integrity violation: the schema's own
/// (THROW 51000 in a guard trigger), a NULL in a NOT NULL column, a foreign
/// key or CHECK, and a duplicate key (two numbers).
pub const INTEGRITY_ERRNOS: &[u32] = &[51000, 515, 547, 2601, 2627];

/// A result set: its column names, and its rows.
pub type Rows = (Vec<String>, Vec<Vec<Value>>);

/// A connection to the database a `mssql://` reference names. Nothing of
/// aloelite's is assumed of that database: this is also how a test makes
/// and drops one.
pub struct Session {
    // before the runtime, so that it is dropped first
    client: RefCell<Client<Compat<TcpStream>>>,
    runtime: Runtime,
}

impl Session {
    pub fn connect(url: &str) -> Result<Session> {
        let reference = reference::parse(url)?;
        let runtime = Builder::new_current_thread()
            .enable_io()
            .build()
            .map_err(|e| FsError::internal(format!("starting the driver's runtime: {e}")))?;
        let client = runtime
            .block_on(async {
                let tcp = TcpStream::connect((reference.host(), reference.port())).await?;
                tcp.set_nodelay(true)?;
                Client::connect(reference.config(), tcp.compat_write()).await
            })
            .map_err(store_error)?;
        Ok(Session {
            client: RefCell::new(client),
            runtime,
        })
    }

    /// Run `sql` as one batch, as written: no binds, and what it selects is
    /// read and dropped. A session setting made here lasts.
    pub fn batch(&self, sql: &str) -> Result<()> {
        self.select(sql).map(drop)
    }

    /// Run `sql` as one batch, as written, for the first result set it
    /// gives.
    pub fn select(&self, sql: &str) -> Result<Rows> {
        let mut client = self.client.borrow_mut();
        let sets = self
            .runtime
            .block_on(async { client.simple_query(sql).await?.into_results().await })
            .map_err(store_error)?;
        first(sets)
    }

    /// Run `sql`, whose `@P1`... are `values` in order, for the number of
    /// rows it changed.
    pub fn execute(&self, sql: &str, values: &[Value]) -> Result<usize> {
        let query = bound(sql, values);
        let mut client = self.client.borrow_mut();
        let done = self
            .runtime
            .block_on(query.execute(&mut client))
            .map_err(store_error)?;
        Ok(done.total() as usize)
    }

    /// Run `sql`, whose `@P1`... are `values` in order, for the first
    /// result set it gives. The whole reply is read first: an error a later
    /// statement of a batch raised is only at its end.
    pub fn query(&self, sql: &str, values: &[Value]) -> Result<Rows> {
        let query = bound(sql, values);
        let mut client = self.client.borrow_mut();
        let sets = self
            .runtime
            .block_on(async { query.query(&mut client).await?.into_results().await })
            .map_err(store_error)?;
        first(sets)
    }

    pub fn close(self) -> Result<()> {
        let Session { client, runtime } = self;
        runtime
            .block_on(client.into_inner().close())
            .map_err(store_error)
    }
}

// ---------------------------------------------------------------------------
// depth
// ---------------------------------------------------------------------------

fn bound<'a>(sql: &'a str, values: &'a [Value]) -> Query<'a> {
    let mut query = Query::new(sql);
    for value in values {
        values::bind(&mut query, value);
    }
    query
}

fn first(sets: Vec<Vec<tiberius::Row>>) -> Result<Rows> {
    let Some(set) = sets.into_iter().next() else {
        return Ok((Vec::new(), Vec::new()));
    };
    let mut names: Vec<String> = Vec::new();
    let mut rows = Vec::with_capacity(set.len());
    for row in set {
        let kinds: Vec<_> = row.columns().iter().map(|c| c.column_type()).collect();
        if names.is_empty() {
            names = row.columns().iter().map(|c| c.name().to_owned()).collect();
        }
        rows.push(
            row.into_iter()
                .zip(kinds)
                .map(|(value, kind)| values::reading(value, kind))
                .collect::<Result<Vec<Value>>>()?,
        );
    }
    Ok((names, rows))
}

/// The server's own message, and whether its number is an integrity
/// violation's.
fn store_error(e: tiberius::error::Error) -> FsError {
    let (message, constraint) = match &e {
        tiberius::error::Error::Server(token) => (
            token.message().to_owned(),
            INTEGRITY_ERRNOS.contains(&token.code()),
        ),
        other => (other.to_string(), false),
    };
    FsError::Store {
        backend: "mssql",
        message,
        constraint,
    }
}
