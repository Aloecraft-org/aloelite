//! The SQLite backend: a volume store in a SQLite database, which is a file,
//! an OPFS handle or a memory image, as `aloelite-store` decided (D-7).
//!
//! The connection arrives opened. This module probes what the linked SQLite
//! can do, sets the connection pragmas, gates on the schema era stamped in
//! `PRAGMA user_version`, migrates, installs `schema.sql` and stamps; then
//! it runs the templates as written, since they are written in SQLite's
//! dialect.

use std::time::Duration;

use rusqlite::{Connection, OptionalExtension, params};

use crate::backend::{Backend, Params, Row};
use crate::db::SCHEMA_ERA;
use crate::errors::{FsError, Result};
use crate::templates::SCHEMA_SQL;

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// The newest SQLite feature the schema relies on is `jsonb()` (3.45);
/// `unixepoch('subsec')` (3.42) has the nastier failure mode — an unknown
/// modifier returns NULL instead of raising. Both are PROBED at open, not
/// parsed from the version string: version parsing lies (vendor backports),
/// capabilities do not.
pub const MIN_SQLITE: (u32, u32) = (3, 45);

/// Second writers wait this long before failing (multi-connection model:
/// a mount is a row, not a connection).
pub const BUSY_TIMEOUT_MS: u64 = 5000;

/// ms epochs stay below 1e15 until the year 33658; ns epochs passed 1e18 in
/// 2001. A stored value under this bound is an unmigrated millisecond value,
/// which is what makes the ×1e6 rewrite safe to rerun after a crash.
const NS_BOUND: i64 = 1_000_000_000_000_000;

/// Table-shape migrations, keyed by the era they upgrade a file TO. Each runs
/// before the derived-object rebuild and must be crash-idempotent: a failure
/// between migration and stamp reruns it.
const MIGRATIONS: &[(i64, Migration)] = &[
    (2, migrate_to_era2),
    (3, migrate_to_era3),
    (4, migrate_to_era4),
    (5, migrate_to_era5),
];

/// The era-5 migration fills this table before the schema script runs, so it
/// has to create it. Must stay the same shape as `content_commit` in
/// `schema.sql`.
const CONTENT_COMMIT_DDL: &str = "CREATE TABLE IF NOT EXISTS content_commit (
  content_id TEXT    NOT NULL REFERENCES node (node_id) ON DELETE CASCADE,
  version    INTEGER NOT NULL,
  size       INTEGER NOT NULL,
  chunks     INTEGER NOT NULL,
  PRIMARY KEY (content_id, version)
) STRICT";

/// One table-shape upgrade step, run against the raw connection.
type Migration = fn(&Connection) -> rusqlite::Result<()>;
/// A volume store in a SQLite database.
pub struct SqliteBackend {
    conn: Connection,
}

impl SqliteBackend {
    /// Take ownership of an opened connection: probe capabilities, set the
    /// connection pragmas, gate on the schema era, migrate, install the
    /// schema, stamp.
    pub fn open(conn: Connection) -> Result<SqliteBackend> {
        check_sqlite_capabilities(&conn)?;
        configure_connection(&conn)?;
        install_schema(&conn)?;
        Ok(SqliteBackend { conn })
    }
}

impl Backend for SqliteBackend {
    fn name(&self) -> &'static str {
        "sqlite"
    }

    fn execute(&self, sql: &str, params: Params<'_>) -> Result<usize> {
        let mut st = self.conn.prepare_cached(sql)?;
        Ok(st.execute(params)?)
    }

    fn query(
        &self,
        sql: &str,
        params: Params<'_>,
        each: &mut dyn FnMut(&Row<'_>) -> Result<bool>,
    ) -> Result<()> {
        let mut st = self.conn.prepare_cached(sql)?;
        let mut rows = st.query(params)?;
        while let Some(row) = rows.next()? {
            if !each(&Row::Sqlite(row))? {
                break;
            }
        }
        Ok(())
    }

    /// IMMEDIATE: every operation writes, so it takes the write lock as it
    /// begins, where `busy_timeout` lets it wait for another connection's
    /// write. A deferred BEGIN reads first and upgrades later, and SQLite
    /// refuses that upgrade at once (SQLITE_BUSY) when another connection
    /// committed in between: two daemons on one file then failed writes.
    fn begin(&self) -> Result<()> {
        Ok(self.conn.execute_batch("BEGIN IMMEDIATE")?)
    }

    fn commit(&self) -> Result<()> {
        Ok(self.conn.execute_batch("COMMIT")?)
    }

    fn rollback(&self) {
        if !self.conn.is_autocommit() {
            let _ = self.conn.execute_batch("ROLLBACK");
        }
    }

    fn in_transaction(&self) -> bool {
        !self.conn.is_autocommit()
    }

    fn compact(&self) -> Result<()> {
        Ok(self.conn.execute_batch("VACUUM")?)
    }

    fn close(self: Box<Self>) -> Result<()> {
        self.conn.close().map_err(|(_, e)| e.into())
    }

    fn sqlite(&self) -> Option<&Connection> {
        Some(&self.conn)
    }
}

// ---------------------------------------------------------------------------
// depth: open-time checks, pragmas, era gate and migration
// ---------------------------------------------------------------------------

/// Refuse a too-old SQLite AT OPEN with an actionable message, instead of
/// letting it surface later as a NOT NULL violation or a wrong-answer NULL
/// timestamp. Only a missing function or a NULL answer means "too old";
/// any other failure (the file cannot be read at all, say) is passed on as
/// itself rather than blamed on the SQLite version.
fn check_sqlite_capabilities(conn: &Connection) -> Result<()> {
    let probe = conn.query_row(
        "SELECT jsonb(1) IS NOT NULL AND unixepoch('subsec') IS NOT NULL",
        [],
        |r| r.get::<_, bool>(0),
    );
    match probe {
        Ok(true) => Ok(()),
        Ok(false) => Err(sqlite_too_old()),
        Err(rusqlite::Error::SqliteFailure(_, Some(msg))) if msg.contains("no such function") => {
            Err(sqlite_too_old())
        }
        Err(e) => Err(e.into()),
    }
}

fn sqlite_too_old() -> FsError {
    let (major, minor) = MIN_SQLITE;
    FsError::unsupported(format!(
        "host sqlite {} is too old for aloelite (needs jsonb + unixepoch subsec, sqlite >= {major}.{minor})",
        rusqlite::version()
    ))
}

/// `image` with a WAL-mode header (file format write/read versions 18-19
/// both 2) rewritten to rollback-journal mode (both 1), copying only when
/// there is something to rewrite.
pub(crate) fn without_wal_header(image: &[u8]) -> std::borrow::Cow<'_, [u8]> {
    const WAL: u8 = 2;
    const LEGACY: u8 = 1;
    if image.len() > 19 && image[18] == WAL && image[19] == WAL {
        let mut owned = image.to_vec();
        owned[18] = LEGACY;
        owned[19] = LEGACY;
        std::borrow::Cow::Owned(owned)
    } else {
        std::borrow::Cow::Borrowed(image)
    }
}

fn configure_connection(conn: &Connection) -> Result<()> {
    conn.execute_batch("PRAGMA foreign_keys = ON")?;
    // PROBE THE RESULT, do not trust an error: `PRAGMA journal_mode` RETURNS
    // the resulting mode, and a request it cannot honor comes back as the
    // unchanged mode with no error (':memory:' answers 'memory'). WAL needs
    // shared memory, which network filesystems (and some VFSes) refuse; the
    // fallback is PERSIST, which avoids journal unlink churn.
    let mode: String = conn
        .query_row("PRAGMA journal_mode = WAL", [], |r| r.get(0))
        .unwrap_or_else(|_| "refused".to_owned());
    if !matches!(mode.to_ascii_lowercase().as_str(), "wal" | "memory") {
        conn.execute_batch("PRAGMA journal_mode = PERSIST")?;
    }
    conn.busy_timeout(Duration::from_millis(BUSY_TIMEOUT_MS))?;
    Ok(())
}

/// Gate on the file's schema era, migrate it, install the schema, stamp.
///
/// All of it under one write lock (BEGIN IMMEDIATE), with the era read again
/// once the lock is held: two first opens of a new file (two daemons started
/// together) then install the schema once, in turn. Without the lock the
/// second open saw some tables of the first's half-run script and migrated a
/// file that had none of the rest ("no such table: edge"). The stamp is
/// written last, inside the same transaction, so a file stamped at
/// [`SCHEMA_ERA`] is a complete one.
pub(crate) fn install_schema(conn: &Connection) -> Result<()> {
    check_era(conn)?;
    conn.execute_batch("BEGIN IMMEDIATE")?;
    match check_era(conn).and_then(|era| install_schema_locked(conn, era)) {
        Ok(()) => Ok(conn.execute_batch("COMMIT")?),
        Err(e) => {
            if !conn.is_autocommit() {
                let _ = conn.execute_batch("ROLLBACK");
            }
            Err(e)
        }
    }
}

fn check_era(conn: &Connection) -> Result<i64> {
    let era: i64 = conn.query_row("PRAGMA user_version", [], |r| r.get(0))?;
    if era > SCHEMA_ERA {
        return Err(FsError::unsupported(format!(
            "file was written by a newer aloelite (schema era {era}; this build understands {SCHEMA_ERA}). Upgrade aloelite to open it."
        )));
    }
    Ok(era)
}

fn install_schema_locked(conn: &Connection, era: i64) -> Result<()> {
    let fresh = conn
        .query_row(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' LIMIT 1",
            [],
            |_| Ok(()),
        )
        .optional()?
        .is_none();
    if era < SCHEMA_ERA {
        // Table-shape migrations first, oldest era to newest, so the derived
        // objects rebuilt below can reference the new columns. A fresh file
        // has no tables to migrate — the schema script creates them
        // era-current.
        if !fresh {
            for (target, step) in MIGRATIONS {
                if *target > era {
                    step(conn)?;
                }
            }
        }
        // Derived objects belong to the installed version, not to the file's
        // creation era: drop every trigger and view so the schema script
        // re-creates them from the CURRENT definitions. They hold no data;
        // tables keep IF NOT EXISTS and are never dropped here.
        let derived: Vec<(String, String)> = {
            let mut st = conn.prepare(
                "SELECT type, name FROM sqlite_master WHERE type IN ('trigger', 'view')",
            )?;
            let rows = st.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?;
            rows.collect::<rusqlite::Result<_>>()?
        };
        for (kind, name) in derived.iter().filter(|(k, _)| k == "trigger") {
            debug_assert_eq!(kind, "trigger");
            conn.execute_batch(&format!("DROP TRIGGER IF EXISTS \"{name}\""))?;
        }
        for (_, name) in derived.iter().filter(|(k, _)| k == "view") {
            conn.execute_batch(&format!("DROP VIEW IF EXISTS \"{name}\""))?;
        }
    }
    conn.execute_batch(SCHEMA_SQL)?;
    conn.execute_batch(&format!("PRAGMA user_version = {SCHEMA_ERA}"))?;
    Ok(())
}

pub(crate) fn column_exists(
    conn: &Connection,
    table: &str,
    column: &str,
) -> rusqlite::Result<bool> {
    Ok(conn
        .query_row(
            "SELECT 1 FROM pragma_table_info(?1) WHERE name = ?2",
            params![table, column],
            |_| Ok(()),
        )
        .optional()?
        .is_some())
}

/// Era 1 → 2. Additive columns (guarded per column so a crashed run can
/// rerun), the ms→ns value rewrite (guarded by `NS_BOUND`), and the drop of
/// the era-1 PI-1 partial unique index (its narrowed replacement is the
/// `edge_guard_single_parent` trigger pair, rebuilt with the derived objects).
fn migrate_to_era2(conn: &Connection) -> rusqlite::Result<()> {
    for (table, column, decl) in [
        ("node", "uid", "INTEGER"),
        ("node", "gid", "INTEGER"),
        ("node", "mode", "INTEGER"),
        ("node", "atime", "INTEGER"),
        ("node", "ctime", "INTEGER"),
        ("edge", "name", "TEXT"),
        ("mount", "access", "TEXT NOT NULL DEFAULT 'rw'"),
        ("mount", "principal", "TEXT"),
    ] {
        if !column_exists(conn, table, column)? {
            conn.execute_batch(&format!(
                "ALTER TABLE \"{table}\" ADD COLUMN \"{column}\" {decl}"
            ))?;
        }
    }
    for (table, column) in [
        ("node", "created_at"),
        ("node", "modified_at"),
        ("volume", "created_at"),
        ("mount", "created_at"),
        ("mount", "expires_at"),
        ("lock", "created_at"),
        ("lock", "expires_at"),
    ] {
        conn.execute_batch(&format!(
            "UPDATE \"{table}\" SET \"{column}\" = \"{column}\" * 1000000 \
             WHERE \"{column}\" IS NOT NULL AND \"{column}\" < {NS_BOUND} AND \"{column}\" > 0"
        ))?;
    }
    conn.execute_batch("DROP INDEX IF EXISTS edge_active_placement")?;
    Ok(())
}

/// Era 3 → 4. Additive columns, each guarded so a crashed run reruns.
/// Existing volumes take the column defaults: no default retention (as
/// before), and `retention_on_delete = 1`, so the next prune keeps a
/// deleted entry's latest version and drops the history beneath it.
/// Existing mounts have no recorded holder, so only their lease can end
/// them, as before.
fn migrate_to_era4(conn: &Connection) -> rusqlite::Result<()> {
    for (table, column, decl) in [
        (
            "volume",
            "retention_keep",
            "INTEGER CHECK (retention_keep IS NULL OR retention_keep >= 1)",
        ),
        (
            "volume",
            "retention_on_delete",
            "INTEGER NOT NULL DEFAULT 1 CHECK (retention_on_delete >= -1)",
        ),
        ("mount", "holder", "TEXT"),
    ] {
        if !column_exists(conn, table, column)? {
            conn.execute_batch(&format!(
                "ALTER TABLE \"{table}\" ADD COLUMN \"{column}\" {decl}"
            ))?;
        }
    }
    Ok(())
}

/// Era 4 → 5. Earlier eras wrote a full manifest per version, which a delta
/// reader resolves unchanged, so no manifest row is rewritten. What is
/// missing is the record of which versions exist and how long each is:
///
/// 1. Rows above the committed pointer go. They are abandoned writes that
///    only a prune would have collected, and they sit at the very numbers
///    the next commits will take.
/// 2. `content_commit` is created and filled: one row per version that has
///    manifest rows (its chunk count, and the sum of its chunk lengths as
///    its size), then the committed version of every entry from the content
///    row itself, which also covers a committed version with no chunks.
///
/// Reruns harmlessly after a crash: the delete is idempotent and the fill is
/// `INSERT OR IGNORE` over manifests that are still full.
fn migrate_to_era5(conn: &Connection) -> rusqlite::Result<()> {
    let chunked = conn
        .query_row(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'content_version'",
            [],
            |_| Ok(()),
        )
        .optional()?
        .is_some();
    if !chunked {
        return Ok(()); // a file from before chunked content: nothing to record
    }
    conn.execute_batch(
        "DELETE FROM content_version WHERE version > coalesce(
           (SELECT c.version FROM content c
            WHERE c.node_id = content_version.content_id), 0)",
    )?;
    conn.execute_batch(CONTENT_COMMIT_DDL)?;
    conn.execute_batch(
        "INSERT OR IGNORE INTO content_commit (content_id, version, size, chunks)
         SELECT cv.content_id, cv.version, coalesce(sum(cc.length), 0), count(*)
         FROM content_version cv
         LEFT JOIN content_chunk cc ON cc.chunk_hash = cv.chunk_hash
         GROUP BY cv.content_id, cv.version;
         INSERT OR REPLACE INTO content_commit (content_id, version, size, chunks)
         SELECT c.node_id, c.version, c.size,
           (SELECT count(*) FROM content_version cv
            WHERE cv.content_id = c.node_id AND cv.version = c.version)
         FROM content c WHERE c.version > 0;",
    )?;
    Ok(())
}

/// Era 2 → 3. Materialise `edge.name` for every placement that inherited it.
///
/// In era 2 a null `edge.name` meant "use the node's name", so every lookup
/// had to match on `coalesce(edge.name, node.name)` — a predicate across two
/// tables, which no index can serve. Era 3 makes the column always hold the
/// placement's name, which is what lets `edge_from_name` turn a child lookup
/// into a seek.
///
/// Idempotent by its own WHERE: a crashed run reruns harmlessly, and rows
/// that already carry an override are not touched. A row whose node has
/// vanished would be unreachable by path either way; the coalesce keeps it
/// non-null so the era-3 guard holds.
fn migrate_to_era3(conn: &Connection) -> rusqlite::Result<()> {
    conn.execute_batch(
        "UPDATE edge SET name = coalesce(\
           (SELECT n.name FROM node n WHERE n.node_id = edge.to_id), edge.to_id\
         ) WHERE name IS NULL",
    )?;
    Ok(())
}
