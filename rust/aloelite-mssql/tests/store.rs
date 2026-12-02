//! Opening a SQL Server store: the era gate, the schema stamp, the write
//! lock, and text that is not ASCII.
//!
//! Needs a server, like `conformance.rs`: without
//! `ALOELITE_TEST_STORE=mssql://...` the tests pass having run nothing.

use aloelite_core::backend::Backend;
use aloelite_mssql::{MssqlBackend, Session};
use rusqlite::types::Value;

mod server;

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

#[test]
fn a_store_from_a_newer_era_is_refused() {
    let Some(store) = Store::new("aloelite_t_newer_era") else {
        return;
    };
    drop(aloelite_mssql::open(&store.url).expect("first open"));
    store.run("UPDATE aloelite_meta SET value = '99' WHERE [key] = 'schema_era'");
    let err = aloelite_mssql::open(&store.url).err().expect("refused");
    assert_eq!(err.code(), Some("unsupported"), "got {err:?}");
    assert!(err.to_string().contains("schema era 99"), "got {err}");
}

#[test]
fn a_second_open_leaves_a_current_store_alone() {
    let Some(store) = Store::new("aloelite_t_second_open") else {
        return;
    };
    drop(aloelite_mssql::open(&store.url).expect("first open"));
    // an object the script would put back if it ran again
    store.run("DROP VIEW detached_node");
    drop(aloelite_mssql::open(&store.url).expect("second open"));
    assert_eq!(store.views("detached_node"), 0);
}

#[test]
fn a_changed_script_is_run_again_and_restamped() {
    let Some(store) = Store::new("aloelite_t_changed_script") else {
        return;
    };
    drop(aloelite_mssql::open(&store.url).expect("first open"));
    let stamped = store.stamp();
    store.run("DROP VIEW detached_node");
    store.run("UPDATE aloelite_meta SET value = 'stale' WHERE [key] = 'schema_hash'");
    drop(aloelite_mssql::open(&store.url).expect("second open"));
    assert_eq!(store.stamp(), stamped);
    assert_eq!(store.views("detached_node"), 1);
}

#[test]
fn a_refused_write_is_a_constraint_error() {
    let Some(store) = Store::new("aloelite_t_constraint") else {
        return;
    };
    let backend = MssqlBackend::connect(&store.url).expect("connect");
    let err = backend
        .execute(
            "INSERT INTO aloelite_meta ([key], value) VALUES ('schema_era', 'again')",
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
fn a_transaction_holds_the_stores_lock_until_it_ends() {
    let Some(store) = Store::new("aloelite_t_lock") else {
        return;
    };
    let first = MssqlBackend::connect(&store.url).expect("connect");
    first.begin().expect("begin");
    assert_eq!(store.lock_is_free(), 0, "held inside a transaction");
    first.commit().expect("commit");
    assert_eq!(store.lock_is_free(), 1, "and released by commit");
    first.begin().expect("begin again");
    first.rollback();
    assert!(!first.in_transaction());
    assert_eq!(store.lock_is_free(), 1, "and by rollback");
}

#[test]
fn a_second_writer_waits_its_turn_and_then_gives_up() {
    let Some(store) = Store::new("aloelite_t_turns") else {
        return;
    };
    let first = MssqlBackend::connect(&store.url).expect("connect");
    let second = MssqlBackend::connect(&store.url).expect("connect");
    first.begin().expect("begin");
    let err = second.begin().expect_err("the lock is held");
    assert!(err.to_string().contains("lock too long"), "got {err}");
    assert!(!second.in_transaction());
    first.commit().expect("commit");
    second.begin().expect("the lock is free again");
    second.commit().expect("commit");
}

#[test]
fn text_that_is_not_ascii_comes_back_as_it_went() {
    let Some(store) = Store::new("aloelite_t_text") else {
        return;
    };
    let backend = MssqlBackend::connect(&store.url).expect("connect");
    let (key, value) = ("naïve-日本語", "café 🙂 Ωmega");
    backend
        .execute(
            "INSERT INTO aloelite_meta ([key], value) VALUES (:key, :value)",
            &[(":key", &key), (":value", &value)],
        )
        .expect("insert");
    let mut read = Vec::new();
    backend
        .query(
            "SELECT [key], value FROM aloelite_meta WHERE [key] = :key",
            &[(":key", &key)],
            &mut |row| {
                read.push((row.get::<_, String>("key")?, row.get::<_, String>("value")?));
                Ok(true)
            },
        )
        .expect("select");
    assert_eq!(read, vec![(key.to_owned(), value.to_owned())]);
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
            eprintln!("skipped: ALOELITE_TEST_STORE names no SQL Server");
            return None;
        }
        server::create_database(database);
        Some(Store {
            database,
            url: server::reference(database),
        })
    }

    fn client(&self) -> Session {
        server::admin(Some(self.database))
    }

    fn run(&self, sql: &str) {
        self.client().batch(sql).expect(sql);
    }

    fn one(&self, sql: &str) -> Value {
        let (_, rows) = self.client().select(sql).expect(sql);
        rows.into_iter().flatten().next().expect("a value")
    }

    fn stamp(&self) -> String {
        match self.one("SELECT value FROM aloelite_meta WHERE [key] = 'schema_hash'") {
            Value::Text(stamp) => stamp,
            other => panic!("the stamp is {other:?}"),
        }
    }

    fn views(&self, name: &str) -> i64 {
        match self.one(&format!(
            "SELECT count(*) FROM sys.views WHERE name = '{name}'"
        )) {
            Value::Integer(count) => count,
            other => panic!("the count is {other:?}"),
        }
    }

    /// 1 when the store's write lock could be taken now, 0 when it is held.
    fn lock_is_free(&self) -> i64 {
        match self.one(&format!(
            "BEGIN TRANSACTION; \
             SELECT APPLOCK_TEST('public', '{}', 'Exclusive', 'Transaction'); \
             COMMIT TRANSACTION",
            aloelite_mssql::LOCK_NAME
        )) {
            Value::Integer(free) => free,
            other => panic!("the lock test is {other:?}"),
        }
    }
}

impl Drop for Store {
    fn drop(&mut self) {
        server::drop_database(self.database);
    }
}
