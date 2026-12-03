//! Opening a PostgreSQL store: the era gate and the schema stamp.
//!
//! Needs a server, like `conformance.rs`: without
//! `ALOELITE_TEST_STORE=postgresql://...` the tests pass having run nothing.

use postgres::{Client, NoTls};

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

#[test]
fn a_store_from_a_newer_era_is_refused() {
    let Some(store) = Store::new("s_newer_era") else {
        return;
    };
    drop(aloelite_postgres::open(&store.url).expect("first open"));
    store.set("schema_era", "99");
    let err = aloelite_postgres::open(&store.url).err().expect("refused");
    assert_eq!(err.code(), Some("unsupported"), "got {err:?}");
    assert!(err.to_string().contains("schema era 99"), "got {err}");
}

#[test]
fn a_second_open_leaves_a_current_store_alone() {
    let Some(store) = Store::new("s_second_open") else {
        return;
    };
    drop(aloelite_postgres::open(&store.url).expect("first open"));
    // an object the script would put back if it ran again
    store.run("DROP VIEW detached_node CASCADE");
    drop(aloelite_postgres::open(&store.url).expect("second open"));
    assert_eq!(store.count("pg_views WHERE viewname = 'detached_node'"), 0);
}

#[test]
fn a_changed_script_is_run_again_and_restamped() {
    let Some(store) = Store::new("s_changed_script") else {
        return;
    };
    drop(aloelite_postgres::open(&store.url).expect("first open"));
    let stamped = store.get("schema_hash");
    store.run("DROP VIEW detached_node CASCADE");
    store.set("schema_hash", "stale");
    drop(aloelite_postgres::open(&store.url).expect("second open"));
    assert_eq!(store.get("schema_hash"), stamped);
    assert_eq!(store.count("pg_views WHERE viewname = 'detached_node'"), 1);
}

#[test]
fn a_refused_write_is_a_constraint_error() {
    let Some(store) = Store::new("s_constraint") else {
        return;
    };
    drop(aloelite_postgres::open(&store.url).expect("first open"));
    let backend = aloelite_postgres::PostgresBackend::connect(&store.url).expect("connect");
    use aloelite_core::backend::Backend;
    let err = backend
        .execute(
            "INSERT INTO aloelite_meta (key, value) VALUES ('schema_era', 'again')",
            &[],
        )
        .expect_err("a duplicate key");
    assert!(err.is_constraint(), "got {err:?}");
    let err = backend
        .execute("SELECT * FROM no_such_table", &[])
        .expect_err("no such table");
    assert!(!err.is_constraint(), "got {err:?}");
}

// ---------------------------------------------------------------------------
// depth: a schema per test, dropped at the end
// ---------------------------------------------------------------------------

struct Store {
    server: String,
    schema: &'static str,
    url: String,
}

impl Store {
    fn new(schema: &'static str) -> Option<Store> {
        let Some(server) = std::env::var("ALOELITE_TEST_STORE")
            .ok()
            .filter(|url| aloelite_postgres::is_reference(url))
        else {
            eprintln!("skipped: ALOELITE_TEST_STORE names no PostgreSQL server");
            return None;
        };
        let joiner = if server.contains('?') { '&' } else { '?' };
        let url = format!("{server}{joiner}options=-csearch_path%3D{schema}");
        let store = Store {
            server,
            schema,
            url,
        };
        store.admin(&format!(
            "DROP SCHEMA IF EXISTS {schema} CASCADE; CREATE SCHEMA {schema}"
        ));
        Some(store)
    }

    fn admin(&self, sql: &str) {
        Client::connect(&self.server, NoTls)
            .expect("connect")
            .batch_execute(sql)
            .expect(sql);
    }

    fn client(&self) -> Client {
        Client::connect(&self.url, NoTls).expect("connect")
    }

    fn run(&self, sql: &str) {
        self.client().batch_execute(sql).expect(sql);
    }

    fn set(&self, key: &str, value: &str) {
        self.client()
            .execute(
                "UPDATE aloelite_meta SET value = $2 WHERE key = $1",
                &[&key, &value],
            )
            .expect("update meta");
    }

    fn get(&self, key: &str) -> String {
        self.client()
            .query_one("SELECT value FROM aloelite_meta WHERE key = $1", &[&key])
            .expect("read meta")
            .get(0)
    }

    fn count(&self, from: &str) -> i64 {
        let schema = self.schema;
        let scoped = if from.starts_with("pg_views") {
            format!("{from} AND schemaname = '{schema}'")
        } else {
            from.to_owned()
        };
        self.client()
            .query_one(&format!("SELECT count(*) FROM {scoped}"), &[])
            .expect("count")
            .get(0)
    }
}

impl Drop for Store {
    fn drop(&mut self) {
        let schema = self.schema;
        if let Ok(mut client) = Client::connect(&self.server, NoTls) {
            let _ = client.batch_execute(&format!("DROP SCHEMA IF EXISTS {schema} CASCADE"));
        }
    }
}
