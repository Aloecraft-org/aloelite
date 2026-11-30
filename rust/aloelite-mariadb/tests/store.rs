//! Opening a MariaDB store: the era gate, the schema stamp, the write lock.
//!
//! Needs a server, like `conformance.rs`: without
//! `ALOELITE_TEST_STORE=mariadb://...` the tests pass having run nothing.

use aloelite_core::backend::Backend;
use aloelite_mariadb::MariadbBackend;
use mysql::prelude::Queryable;

mod server;

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

#[test]
fn a_store_from_a_newer_era_is_refused() {
    let Some(store) = Store::new("aloelite_t_newer_era") else {
        return;
    };
    drop(aloelite_mariadb::open(&store.url).expect("first open"));
    store.run("UPDATE aloelite_meta SET value = '99' WHERE `key` = 'schema_era'");
    let err = aloelite_mariadb::open(&store.url).err().expect("refused");
    assert_eq!(err.code(), Some("unsupported"), "got {err:?}");
    assert!(err.to_string().contains("schema era 99"), "got {err}");
}

#[test]
fn a_second_open_leaves_a_current_store_alone() {
    let Some(store) = Store::new("aloelite_t_second_open") else {
        return;
    };
    drop(aloelite_mariadb::open(&store.url).expect("first open"));
    // an object the script would put back if it ran again
    store.run("DROP VIEW detached_node");
    drop(aloelite_mariadb::open(&store.url).expect("second open"));
    assert_eq!(store.views("detached_node"), 0);
}

#[test]
fn a_changed_script_is_run_again_and_restamped() {
    let Some(store) = Store::new("aloelite_t_changed_script") else {
        return;
    };
    drop(aloelite_mariadb::open(&store.url).expect("first open"));
    let stamped = store.stamp();
    store.run("DROP VIEW detached_node");
    store.run("UPDATE aloelite_meta SET value = 'stale' WHERE `key` = 'schema_hash'");
    drop(aloelite_mariadb::open(&store.url).expect("second open"));
    assert_eq!(store.stamp(), stamped);
    assert_eq!(store.views("detached_node"), 1);
}

#[test]
fn a_refused_write_is_a_constraint_error() {
    let Some(store) = Store::new("aloelite_t_constraint") else {
        return;
    };
    let backend = MariadbBackend::connect(&store.url).expect("connect");
    let err = backend
        .execute(
            "INSERT INTO aloelite_meta (`key`, value) VALUES ('schema_era', 'again')",
            &[],
        )
        .expect_err("a duplicate key");
    assert!(err.is_constraint(), "got {err:?}");
    let err = backend
        .execute("SELECT * FROM no_such_table", &[])
        .expect_err("no such table");
    assert!(!err.is_constraint(), "got {err:?}");
}

#[test]
fn a_statement_reports_the_rows_it_matched() {
    let Some(store) = Store::new("aloelite_t_found_rows") else {
        return;
    };
    let backend = MariadbBackend::connect(&store.url).expect("connect");
    let era = "5";
    let changed = backend
        .execute(
            "UPDATE aloelite_meta SET value = value WHERE `key` <> :era",
            &[(":era", &era)],
        )
        .expect("update");
    assert_eq!(changed, 2, "rows matched, not rows changed");
}

#[test]
fn a_transaction_holds_the_stores_lock_until_it_ends() {
    let Some(store) = Store::new("aloelite_t_lock") else {
        return;
    };
    let first = MariadbBackend::connect(&store.url).expect("connect");
    first.begin().expect("begin");
    let held: Option<i64> = store
        .client()
        .query_first(format!(
            "SELECT IS_FREE_LOCK({})",
            aloelite_mariadb::LOCK_NAME
        ))
        .expect("ask");
    assert_eq!(held, Some(0), "the lock is held inside a transaction");
    first.commit().expect("commit");
    let free: Option<i64> = store
        .client()
        .query_first(format!(
            "SELECT IS_FREE_LOCK({})",
            aloelite_mariadb::LOCK_NAME
        ))
        .expect("ask");
    assert_eq!(free, Some(1), "and released by commit");
    first.begin().expect("begin again");
    first.rollback();
    assert!(!first.in_transaction());
}

// ---------------------------------------------------------------------------
// depth: a database per test, dropped at the end
// ---------------------------------------------------------------------------

struct Store {
    database: &'static str,
    url: String,
}

impl Store {
    fn new(database: &'static str) -> Option<Store> {
        if server::url().is_none() {
            eprintln!("skipped: ALOELITE_TEST_STORE names no MariaDB server");
            return None;
        }
        server::create_database(database);
        Some(Store {
            database,
            url: server::reference(database),
        })
    }

    fn client(&self) -> mysql::Conn {
        server::admin(Some(self.database))
    }

    fn run(&self, sql: &str) {
        self.client().query_drop(sql).expect(sql);
    }

    fn stamp(&self) -> String {
        self.client()
            .query_first("SELECT value FROM aloelite_meta WHERE `key` = 'schema_hash'")
            .expect("read meta")
            .expect("a stamp")
    }

    fn views(&self, name: &str) -> i64 {
        self.client()
            .exec_first(
                "SELECT count(*) FROM information_schema.views \
                 WHERE table_schema = DATABASE() AND table_name = ?",
                (name,),
            )
            .expect("count")
            .expect("a row")
    }
}

impl Drop for Store {
    fn drop(&mut self) {
        server::drop_database(self.database);
    }
}
