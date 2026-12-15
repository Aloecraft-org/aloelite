//! The drive manager's own database (`drive-manager.db`), never a drive,
//! and the two things kept in it that every slice needs: the history of
//! what was done (events) and each person's Pinned and Recent items
//! (shortcuts). The port of `manager/statedb.py`, `events.py` and
//! `shortcuts.py`; the file is the same file, so a host can switch servers
//! in place.
//!
//! Entry points:
//!   State::open(path)                 the database, its tables made
//!   State::note(event)                one event; a failure is logged only
//!   State::events_page(..)            the history, newest first, a page
//!   State::{listing, pin, unpin, opened, forget_path, moved, forget_volume}
//!   norm_path(text)                   a path as the shortcut rows hold it
//!
//! Configurable values:
//!   STATE_NAME                 the file's name under the data root
//!   SCHEMA                     every table, by owner
//!   KINDS                      every kind of event: (kind, label, text)
//!   PAGE_DEFAULT, PAGE_MAX     rows in one page of history
//!   PRUNE_EVERY                inserts between two trims to `keep` rows
//!   RECENT_KEPT, PINNED_MAX    how many recent items, and pins, a user has
//!
//! Fan-out: KINDS. A new kind is one line there and one note where it
//! happens.

use std::sync::Mutex;

use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};

pub const STATE_NAME: &str = "drive-manager.db";

pub const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS user (
  name          TEXT PRIMARY KEY,
  password_hash TEXT NOT NULL,
  admin         INTEGER NOT NULL DEFAULT 0,
  created_at    REAL NOT NULL,
  created_by    TEXT
) STRICT;
CREATE TABLE IF NOT EXISTS session (
  token_hash TEXT PRIMARY KEY,
  user       TEXT NOT NULL,
  builtin    INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  expires_at REAL NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS session_user ON session (user);
CREATE TABLE IF NOT EXISTS event (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  at          REAL NOT NULL,
  kind        TEXT NOT NULL,
  user        TEXT,
  volume      TEXT,
  volume_name TEXT,
  drive       TEXT,
  drive_name  TEXT,
  subject     TEXT,
  detail      TEXT
) STRICT;
CREATE INDEX IF NOT EXISTS event_volume ON event (volume, id);
CREATE INDEX IF NOT EXISTS event_kind ON event (kind, id);
CREATE TABLE IF NOT EXISTS shortcut (
  kind   TEXT NOT NULL,
  user   TEXT NOT NULL,
  volume TEXT NOT NULL,
  path   TEXT NOT NULL,
  is_dir INTEGER NOT NULL,
  at     REAL NOT NULL,
  PRIMARY KEY (kind, user, volume, path)
) STRICT;
CREATE INDEX IF NOT EXISTS shortcut_volume ON shortcut (volume);
";

/// (kind, the filter's label, the history line). `{volume}`, `{drive}` and
/// `{subject}` are filled in.
pub const KINDS: &[(&str, &str, &str)] = &[
    (
        "manager.started",
        "Drive Manager started",
        "the Drive Manager started",
    ),
    ("user.signed_in", "Signed in", "signed in"),
    ("user.signed_out", "Signed out", "signed out"),
    (
        "user.sign_in_paused",
        "Sign-in paused",
        "sign-in as {subject} was paused after repeated failures",
    ),
    ("user.added", "User added", "added user {subject}"),
    ("user.removed", "User removed", "removed user {subject}"),
    (
        "user.password_changed",
        "Password changed",
        "changed the password of {subject}",
    ),
    (
        "user.admin_granted",
        "Made admin",
        "made {subject} an admin",
    ),
    (
        "user.admin_revoked",
        "Admin role removed",
        "removed the admin role from {subject}",
    ),
    ("drive.created", "Drive created", "created drive {drive}"),
    ("drive.imported", "Drive imported", "imported drive {drive}"),
    (
        "drive.renamed",
        "Drive renamed",
        "renamed drive {subject} to {drive}",
    ),
    (
        "drive.downloaded",
        "Drive downloaded",
        "downloaded drive {drive}",
    ),
    ("drive.deleted", "Drive deleted", "deleted drive {drive}"),
    (
        "drive.mounted",
        "Drive mounted",
        "mounted drive {drive} at {subject}",
    ),
    (
        "drive.unmounted",
        "Drive unmounted",
        "unmounted drive {drive}",
    ),
    (
        "drive.webdav_changed",
        "Drive WebDAV changed",
        "set WebDAV {subject} for drive {drive}",
    ),
    (
        "volume.created",
        "Volume created",
        "created volume {volume} in drive {drive}",
    ),
    (
        "volume.deleted",
        "Volume deleted",
        "deleted volume {volume} from drive {drive}",
    ),
    (
        "volume.attached",
        "Volume attached",
        "attached volume {volume}",
    ),
    (
        "volume.detached",
        "Volume detached",
        "detached volume {volume}",
    ),
    (
        "volume.mounted",
        "Volume mounted",
        "mounted volume {volume} at {subject}",
    ),
    (
        "volume.unmounted",
        "Volume unmounted",
        "unmounted volume {volume}",
    ),
    (
        "volume.settings_changed",
        "Volume settings changed",
        "changed the retention of volume {volume}",
    ),
    (
        "volume.pin_changed",
        "Volume PIN changed",
        "changed the PIN of volume {volume}",
    ),
    (
        "volume.pruned",
        "Space freed",
        "freed up space in volume {volume}",
    ),
    (
        "volume.webdav_changed",
        "Volume WebDAV changed",
        "set WebDAV {subject} for volume {volume}",
    ),
    // one upload, however many files it held; {subject} is "N files"
    (
        "volume.files_uploaded",
        "Files uploaded",
        "uploaded {subject} to volume {volume}",
    ),
];

pub const PAGE_DEFAULT: i64 = 50;
pub const PAGE_MAX: i64 = 200;
pub const PRUNE_EVERY: u32 = 500;
pub const RECENT_KEPT: i64 = 12;
pub const PINNED_MAX: i64 = 100;

// ---------------------------------------------------------------------------
// depth: the connection
// ---------------------------------------------------------------------------

/// One connection behind one lock: every statement here is a single-row
/// read or write.
pub struct State {
    con: Mutex<Connection>,
    keep: i64,
    since_prune: Mutex<u32>,
}

/// One event, as a route records it.
#[derive(Default)]
pub struct Event {
    pub kind: &'static str,
    pub user: Option<String>,
    pub volume: Option<String>,
    pub volume_name: Option<String>,
    pub drive: Option<String>,
    pub drive_name: Option<String>,
    pub subject: Option<String>,
    pub detail: Option<Value>,
}

pub fn now() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

impl State {
    pub fn open(path: &str, keep: i64) -> rusqlite::Result<State> {
        let con = if path == ":memory:" {
            Connection::open_in_memory()?
        } else {
            Connection::open(path)?
        };
        con.busy_timeout(std::time::Duration::from_secs(5))?;
        if path != ":memory:" {
            con.query_row("PRAGMA journal_mode=WAL", [], |_| Ok(()))?;
        }
        con.execute_batch(SCHEMA)?;
        Ok(State {
            con: Mutex::new(con),
            keep: keep.max(1),
            since_prune: Mutex::new(0),
        })
    }

    /// Whether the database answers: what GET /health/ready asks.
    pub fn answers(&self) -> bool {
        self.con()
            .query_row("SELECT 1", [], |r| r.get::<_, i64>(0))
            .is_ok()
    }

    pub(crate) fn con(&self) -> std::sync::MutexGuard<'_, Connection> {
        self.con.lock().unwrap_or_else(|p| p.into_inner())
    }

    // -- events ---------------------------------------------------------------

    /// Add one event after the thing it names has happened. A history that
    /// cannot be written is logged and does not fail the request.
    pub fn note(&self, e: Event) {
        assert!(
            KINDS.iter().any(|k| k.0 == e.kind),
            "unknown event kind {}: declare it in KINDS",
            e.kind
        );
        let detail = e.detail.as_ref().filter(|d| !is_empty(d)).map(sorted_json);
        let res = self.con().execute(
            "INSERT INTO event (at, kind, user, volume, volume_name, drive, drive_name, \
             subject, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            params![
                now(),
                e.kind,
                e.user,
                e.volume,
                e.volume_name,
                e.drive,
                e.drive_name,
                e.subject,
                detail
            ],
        );
        if let Err(err) = res {
            eprintln!("event {} was not recorded: {err}", e.kind);
            return;
        }
        let due = {
            let mut n = self.since_prune.lock().unwrap_or_else(|p| p.into_inner());
            *n += 1;
            let due = *n >= PRUNE_EVERY;
            if due {
                *n = 0;
            }
            due
        };
        if due {
            let _ = self.con().execute(
                "DELETE FROM event WHERE id <= (SELECT MAX(id) FROM event) - ?",
                [self.keep],
            );
        }
    }

    /// Newest first: (events, the `before` of the next page or None).
    pub fn events_page(
        &self,
        before: Option<i64>,
        limit: i64,
        filters: &[(&str, Option<String>)],
    ) -> rusqlite::Result<(Vec<Value>, Option<i64>)> {
        let limit = limit.clamp(1, PAGE_MAX);
        let mut sql = String::from("SELECT * FROM event");
        let mut args: Vec<rusqlite::types::Value> = Vec::new();
        let mut wheres = Vec::new();
        for (column, value) in filters {
            if let Some(v) = value.as_ref().filter(|v| !v.is_empty()) {
                wheres.push(format!("{column} = ?"));
                args.push(v.clone().into());
            }
        }
        if let Some(b) = before {
            wheres.push("id < ?".into());
            args.push(b.into());
        }
        if !wheres.is_empty() {
            sql.push_str(" WHERE ");
            sql.push_str(&wheres.join(" AND "));
        }
        sql.push_str(" ORDER BY id DESC LIMIT ?");
        args.push((limit + 1).into());
        let con = self.con();
        let mut stmt = con.prepare(&sql)?;
        let mut rows: Vec<Value> = stmt
            .query_map(rusqlite::params_from_iter(args), public_event)?
            .collect::<rusqlite::Result<_>>()?;
        let more = rows.len() as i64 > limit;
        rows.truncate(limit as usize);
        let next = if more {
            rows.last().and_then(|r| r["id"].as_i64())
        } else {
            None
        };
        Ok((rows, next))
    }

    // -- shortcuts ------------------------------------------------------------

    /// {kind: [{volume, path, type, at}]}, newest first.
    pub fn listing(&self, user: &str) -> rusqlite::Result<Vec<(String, Value)>> {
        let con = self.con();
        let mut stmt = con.prepare(
            "SELECT kind, volume, path, is_dir, at FROM shortcut WHERE user = ? \
             ORDER BY at DESC, path",
        )?;
        stmt.query_map([user], |r| {
            Ok((
                r.get::<_, String>(0)?,
                json!({
                    "volume": r.get::<_, String>(1)?,
                    "path": r.get::<_, String>(2)?,
                    "type": if r.get::<_, i64>(3)? != 0 { "dir" } else { "file" },
                    "at": r.get::<_, f64>(4)?,
                }),
            ))
        })?
        .collect()
    }

    /// Err(()) when the user already holds PINNED_MAX pins.
    pub fn pin(&self, user: &str, volume: &str, path: &str, is_dir: bool) -> Result<(), ()> {
        let con = self.con();
        let held: i64 = con
            .query_row(
                "SELECT count(*) FROM shortcut WHERE kind = 'pinned' AND user = ?",
                [user],
                |r| r.get(0),
            )
            .unwrap_or(0);
        let has = con
            .query_row(
                "SELECT 1 FROM shortcut WHERE kind = 'pinned' AND user = ? AND volume = ? \
                 AND path = ?",
                params![user, volume, path],
                |_| Ok(()),
            )
            .optional()
            .unwrap_or(None)
            .is_some();
        if held >= PINNED_MAX && !has {
            return Err(());
        }
        put(&con, "pinned", user, volume, path, is_dir);
        Ok(())
    }

    pub fn unpin(&self, user: &str, volume: &str, path: &str) {
        let _ = self.con().execute(
            "DELETE FROM shortcut WHERE kind = 'pinned' AND user = ? AND volume = ? AND path = ?",
            params![user, volume, path],
        );
    }

    pub fn opened(&self, user: &str, volume: &str, path: &str, is_dir: bool) {
        let con = self.con();
        put(&con, "recent", user, volume, path, is_dir);
        let _ = con.execute(
            "DELETE FROM shortcut WHERE kind = 'recent' AND user = ?1 AND rowid NOT IN (\
             SELECT rowid FROM shortcut WHERE kind = 'recent' AND user = ?1 \
             ORDER BY at DESC, rowid DESC LIMIT ?2)",
            params![user, RECENT_KEPT],
        );
    }

    /// Every user's rows for `path` and for what is under it.
    pub fn forget_path(&self, volume: &str, path: &str) {
        let under = format!("{}/", path.trim_end_matches('/'));
        let _ = self.con().execute(
            "DELETE FROM shortcut WHERE volume = ? AND (path = ? OR substr(path, 1, ?) = ?)",
            params![volume, path, under.chars().count() as i64, under],
        );
    }

    /// Every user's rows for `src` and under it now name `dst`.
    pub fn moved(&self, volume: &str, src: &str, dst: &str) {
        let src_t = src.trim_end_matches('/');
        let under = format!("{src_t}/");
        let _ = self.con().execute(
            "UPDATE OR REPLACE shortcut SET path = ? || substr(path, ?) \
             WHERE volume = ? AND (path = ? OR substr(path, 1, ?) = ?)",
            params![
                dst.trim_end_matches('/'),
                src_t.chars().count() as i64 + 1,
                volume,
                src,
                under.chars().count() as i64,
                under
            ],
        );
    }

    pub fn forget_volume(&self, volume: &str) {
        let _ = self
            .con()
            .execute("DELETE FROM shortcut WHERE volume = ?", [volume]);
    }
}

fn put(con: &Connection, kind: &str, user: &str, volume: &str, path: &str, is_dir: bool) {
    let _ = con.execute(
        "INSERT INTO shortcut (kind, user, volume, path, is_dir, at) VALUES (?, ?, ?, ?, ?, ?) \
         ON CONFLICT (kind, user, volume, path) DO UPDATE SET is_dir = excluded.is_dir, \
         at = excluded.at",
        params![kind, user, volume, path, i64::from(is_dir), now()],
    );
}

/// `text` as an absolute path inside a volume ("/a/b"), or None.
pub fn norm_path(text: Option<&str>) -> Option<String> {
    let text = text?;
    if !text.starts_with('/') || text.contains('\0') {
        return None;
    }
    // posixpath.normpath
    let mut parts: Vec<&str> = Vec::new();
    for seg in text.split('/') {
        match seg {
            "" | "." => {}
            ".." => {
                parts.pop();
            }
            s => parts.push(s),
        }
    }
    Some(format!("/{}", parts.join("/")))
}

fn is_empty(v: &Value) -> bool {
    match v {
        Value::Null => true,
        Value::Object(m) => m.is_empty(),
        _ => false,
    }
}

/// json.dumps(detail, sort_keys=True): serde_json's map is sorted, and
/// Python's separators are ", " and ": ".
fn sorted_json(v: &Value) -> String {
    match v {
        Value::Object(m) => {
            let items: Vec<String> = m
                .iter()
                .map(|(k, v)| format!("{}: {}", Value::String(k.clone()), sorted_json(v)))
                .collect();
            format!("{{{}}}", items.join(", "))
        }
        Value::Array(a) => {
            let items: Vec<String> = a.iter().map(sorted_json).collect();
            format!("[{}]", items.join(", "))
        }
        other => other.to_string(),
    }
}

fn public_event(r: &rusqlite::Row<'_>) -> rusqlite::Result<Value> {
    let kind: String = r.get("kind")?;
    let volume: Option<String> = r.get("volume")?;
    let volume_name: Option<String> = r.get("volume_name")?;
    let drive: Option<String> = r.get("drive")?;
    let drive_name: Option<String> = r.get("drive_name")?;
    let subject: Option<String> = r.get("subject")?;
    let detail: Option<String> = r.get("detail")?;
    let pick = |a: &Option<String>, b: &Option<String>| {
        a.clone()
            .filter(|s| !s.is_empty())
            .or_else(|| b.clone().filter(|s| !s.is_empty()))
            .unwrap_or_else(|| "?".into())
    };
    let text = match KINDS.iter().find(|k| k.0 == kind) {
        Some((_, _, text)) => text
            .replace("{volume}", &pick(&volume_name, &volume))
            .replace("{drive}", &pick(&drive_name, &drive))
            .replace("{subject}", &pick(&subject, &None)),
        None => kind.clone(),
    };
    Ok(json!({
        "id": r.get::<_, i64>("id")?,
        "at": r.get::<_, f64>("at")?,
        "kind": kind,
        "text": text,
        "user": r.get::<_, Option<String>>("user")?,
        "volume": volume,
        "volume_name": volume_name,
        "drive": drive,
        "drive_name": drive_name,
        "subject": subject,
        "detail": detail.and_then(|d| serde_json::from_str::<Value>(&d).ok()),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paths_normalise_as_posixpath_does() {
        assert_eq!(norm_path(Some("/a/b/")).as_deref(), Some("/a/b"));
        assert_eq!(norm_path(Some("/")).as_deref(), Some("/"));
        assert_eq!(norm_path(Some("/a/../b")).as_deref(), Some("/b"));
        assert_eq!(norm_path(Some("a")), None);
        assert_eq!(norm_path(None), None);
    }

    #[test]
    fn detail_is_written_as_python_writes_it() {
        assert_eq!(
            sorted_json(&json!({"b": 1, "a": [true, null]})),
            r#"{"a": [true, null], "b": 1}"#
        );
    }

    #[test]
    fn moves_and_deletes_carry_shortcuts() {
        let s = State::open(":memory:", 10).unwrap();
        s.pin("", "v", "/d", true).unwrap();
        s.pin("", "v", "/d/x", false).unwrap();
        s.moved("v", "/d", "/e");
        let paths: Vec<_> = s
            .listing("")
            .unwrap()
            .into_iter()
            .map(|(_, v)| v["path"].as_str().unwrap().to_owned())
            .collect();
        assert!(paths.contains(&"/e".to_owned()) && paths.contains(&"/e/x".to_owned()));
        s.forget_path("v", "/e");
        assert!(s.listing("").unwrap().is_empty());
    }
}
