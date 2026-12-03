//! `conformance/scenarios/*.yaml` against a SQL Server store: the same
//! scenarios, runner and harnesses that hold the SQLite engine to the spec.
//!
//! Needs a server, named as the Python suite names it:
//!
//! ```text
//! ALOELITE_TEST_STORE=mssql://user:password@host/db cargo test -p aloelite-mssql
//! ```
//!
//! Without the variable the tests pass having run nothing, and say so. Each
//! scenario's store is a database of its own on that server, dropped at the
//! end, so the user must be allowed to create databases.

use std::collections::BTreeSet;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::Mutex;

use aloelite_conformance::{harness, runner, scenarios};
use aloelite_core::Db;
use sha2::{Digest, Sha256};

mod server;

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

#[test]
fn every_scenario_passes_on_sql_server() {
    let Some(_) = server::url() else {
        eprintln!("skipped: ALOELITE_TEST_STORE names no SQL Server server");
        return;
    };
    harness::open_stores_with(open);
    let mut failed = Vec::new();
    let all = scenarios::all();
    for (file, scenario) in &all {
        if catch_unwind(AssertUnwindSafe(|| runner::run(scenario))).is_err() {
            let name = scenario["scenario"].as_str().unwrap_or("?");
            failed.push(format!("{file}: {name}"));
        }
    }
    let ran = all.len();
    for database in DATABASES.lock().unwrap_or_else(|e| e.into_inner()).iter() {
        server::drop_database(database);
    }
    assert!(ran > 50, "only {ran} scenarios were found");
    assert!(
        failed.is_empty(),
        "{} of {ran} scenarios failed on SQL Server:\n  {}",
        failed.len(),
        failed.join("\n  ")
    );
}

// ---------------------------------------------------------------------------
// depth: a database per scenario store
// ---------------------------------------------------------------------------

static DATABASES: Mutex<BTreeSet<String>> = Mutex::new(BTreeSet::new());

/// The store a scenario asked for by `path`: the database named after it,
/// made on first use.
fn open(path: &str) -> Db {
    let database = format!("c_{}", &hex::encode(Sha256::digest(path.as_bytes()))[..16]);
    let first = DATABASES
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .insert(database.clone());
    if first {
        server::create_database(&database);
    }
    aloelite_mssql::open(&server::reference(&database))
        .unwrap_or_else(|e| panic!("open {database}: {e}"))
}
