//! `conformance/scenarios/*.yaml` against a PostgreSQL store: the same
//! scenarios, runner and harnesses that hold the SQLite engine to the spec.
//!
//! Needs a server, named as the Python suite names it:
//!
//! ```text
//! ALOELITE_TEST_STORE=postgresql://user@host/db cargo test -p aloelite-postgres
//! ```
//!
//! Without the variable the tests pass having run nothing, and say so. Each
//! scenario's store is a schema of its own on that server, dropped at the
//! end.

use std::collections::BTreeSet;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::Mutex;

use aloelite_conformance::{harness, runner, scenarios};
use aloelite_core::Db;
use postgres::{Client, NoTls};
use sha2::{Digest, Sha256};

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// The server under test, when there is one.
fn server() -> Option<String> {
    std::env::var("ALOELITE_TEST_STORE")
        .ok()
        .filter(|url| aloelite_postgres::is_reference(url))
}

#[test]
fn every_scenario_passes_on_postgresql() {
    let Some(_) = server() else {
        eprintln!("skipped: ALOELITE_TEST_STORE names no PostgreSQL server");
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
    drop_schemas();
    assert!(ran > 50, "only {ran} scenarios were found");
    assert!(
        failed.is_empty(),
        "{} of {ran} scenarios failed on PostgreSQL:\n  {}",
        failed.len(),
        failed.join("\n  ")
    );
}

// ---------------------------------------------------------------------------
// depth: a schema per scenario store
// ---------------------------------------------------------------------------

static SCHEMAS: Mutex<BTreeSet<String>> = Mutex::new(BTreeSet::new());

fn admin() -> Client {
    Client::connect(&server().expect("checked by the test"), NoTls).expect("connect")
}

/// The store a scenario asked for by `path`: the schema named after it,
/// made on first use.
fn open(path: &str) -> Db {
    let url = server().expect("checked by the test");
    let schema = format!("c_{}", &hex::encode(Sha256::digest(path.as_bytes()))[..16]);
    let first = SCHEMAS
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .insert(schema.clone());
    if first {
        admin()
            .batch_execute(&format!("CREATE SCHEMA IF NOT EXISTS \"{schema}\""))
            .expect("create schema");
    }
    let joiner = if url.contains('?') { '&' } else { '?' };
    aloelite_postgres::open(&format!("{url}{joiner}options=-csearch_path%3D{schema}"))
        .unwrap_or_else(|e| panic!("open {schema}: {e}"))
}

fn drop_schemas() {
    let mut admin = admin();
    for schema in SCHEMAS.lock().unwrap_or_else(|e| e.into_inner()).iter() {
        let _ = admin.batch_execute(&format!("DROP SCHEMA IF EXISTS \"{schema}\" CASCADE"));
    }
}
