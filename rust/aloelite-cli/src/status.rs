//! `aloelite status`: the state of one volume store, for a monitoring
//! service on a host that runs no drive manager (aloelite-fuse alone, a
//! cron job). The port of `aloelite/status.py`.
//!
//! It reads the store's own mount table: every session on a volume, who
//! holds it and how long its lease has left. A session whose holder is
//! provably gone, or whose lease has run out, is dead, and the store is
//! `degraded`. A store that cannot be opened is `down`. The format of
//! `--json` and `--prom` is fixed by `aloelite/config/cli.yaml` (`status`).

use std::fmt::Write as _;
use std::path::Path;
use std::time::Instant;

use aloelite_core::ops;

use crate::fail::Result;
use crate::store;
use crate::volume::is_encrypted;

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------
//
// Entry points: take(db_ref) -> Picture; Picture::{exit_code, text, json,
// prometheus}. Configurable: OK, DEGRADED, DOWN, EXIT_*, PREFIX.

pub const OK: &str = "ok";
pub const DEGRADED: &str = "degraded";
pub const DOWN: &str = "down";
pub const EXIT_OK: i32 = 0;
pub const EXIT_DEGRADED: i32 = 3;
pub const EXIT_DOWN: i32 = 1;
/// What every metric's name starts with.
pub const PREFIX: &str = "aloelite_";

pub struct Reason {
    pub kind: &'static str,
    pub detail: String,
    pub volume: Option<String>,
}

pub struct Session {
    pub id: String,
    pub path: Option<String>,
    pub host: Option<String>,
    pub pid: Option<u32>,
    pub lease_left_s: Option<i64>,
    pub dead: bool,
}

pub struct Volume {
    pub id: String,
    pub name: Option<String>,
    pub encrypted: bool,
    pub sessions: Vec<Session>,
}

pub struct Picture {
    pub reasons: Vec<Reason>,
    pub checked_at: f64,
    /// the store as given, a URL without its password
    pub store: String,
    pub file: bool,
    pub file_bytes: Option<u64>,
    pub wal_bytes: Option<u64>,
    pub roundtrip_ms: Option<f64>,
    pub volumes: Vec<Volume>,
}

/// The store's picture. A store that is missing or does not answer is not
/// an error here: it is `down`, with the reason.
pub fn take(db_ref: &str) -> Picture {
    let file = !store::is_server(db_ref);
    let size = |path: &str| std::fs::metadata(path).map(|m| m.len()).ok();
    let mut picture = Picture {
        reasons: Vec::new(),
        checked_at: std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_or(0.0, |d| d.as_secs_f64()),
        store: store::printable(db_ref),
        file,
        file_bytes: if file { size(db_ref) } else { None },
        wal_bytes: file.then(|| size(&format!("{db_ref}-wal")).unwrap_or(0)),
        roundtrip_ms: None,
        volumes: Vec::new(),
    };
    if file && !Path::new(db_ref).exists() {
        picture.reasons.push(Reason {
            kind: "store.missing",
            detail: "no such file".to_owned(),
            volume: None,
        });
        return picture;
    }
    let began = Instant::now();
    match volumes(db_ref) {
        Ok(found) => {
            let spent = began.elapsed().as_secs_f64() * 1000.0;
            picture.roundtrip_ms = Some((spent * 1000.0).round() / 1000.0);
            picture.volumes = found;
        }
        Err(e) => {
            picture.reasons.push(Reason {
                kind: "store.unreachable",
                detail: e.message(),
                volume: None,
            });
            return picture;
        }
    }
    for v in &picture.volumes {
        let dead = v.sessions.iter().filter(|s| s.dead).count();
        if dead > 0 {
            picture.reasons.push(Reason {
                kind: "session.dead",
                detail: format!(
                    "{dead} session(s) on the volume are held by a process that is gone"
                ),
                volume: Some(v.id.clone()),
            });
        }
    }
    picture
}

impl Picture {
    pub fn overall(&self) -> &'static str {
        if self.reasons.iter().any(|r| r.kind.starts_with("store.")) {
            DOWN
        } else if self.reasons.is_empty() {
            OK
        } else {
            DEGRADED
        }
    }

    pub fn exit_code(&self) -> i32 {
        match self.overall() {
            OK => EXIT_OK,
            DEGRADED => EXIT_DEGRADED,
            _ => EXIT_DOWN,
        }
    }

    /// Lines for a person.
    pub fn text(&self) -> String {
        let mut out = format!("{}: {}", self.store, self.overall());
        for r in self.reasons.iter().filter(|r| r.volume.is_none()) {
            let _ = write!(out, "\n  {}", r.detail);
        }
        for v in &self.volumes {
            let _ = write!(
                out,
                "\n  {}  sessions={} dead={}",
                v.name.as_deref().unwrap_or("(unnamed)"),
                v.sessions.len(),
                v.sessions.iter().filter(|s| s.dead).count()
            );
        }
        out
    }

    /// One line of JSON, as cli.yaml `status.json` has it.
    pub fn json(&self) -> String {
        let reasons: Vec<String> = self
            .reasons
            .iter()
            .map(|r| {
                let volume = r
                    .volume
                    .as_ref()
                    .map(|v| format!(", \"volume\": {}", quoted(v)))
                    .unwrap_or_default();
                format!(
                    "{{\"kind\": {}, \"detail\": {}{volume}}}",
                    quoted(r.kind),
                    quoted(&r.detail)
                )
            })
            .collect();
        let volumes: Vec<String> = self
            .volumes
            .iter()
            .map(|v| {
                let sessions: Vec<String> = v
                    .sessions
                    .iter()
                    .map(|s| {
                        format!(
                            "{{\"id\": {}, \"path\": {}, \"host\": {}, \"pid\": {}, \
                             \"lease_left_s\": {}, \"state\": {}}}",
                            quoted(&s.id),
                            nullable(s.path.as_deref().map(quoted)),
                            nullable(s.host.as_deref().map(quoted)),
                            nullable(s.pid.map(|p| p.to_string())),
                            nullable(s.lease_left_s.map(|l| l.to_string())),
                            quoted(if s.dead { "dead" } else { OK })
                        )
                    })
                    .collect();
                format!(
                    "{{\"id\": {}, \"name\": {}, \"encrypted\": {}, \"sessions\": [{}]}}",
                    quoted(&v.id),
                    nullable(v.name.as_deref().map(quoted)),
                    v.encrypted,
                    sessions.join(", ")
                )
            })
            .collect();
        format!(
            "{{\"overall\": {}, \"reasons\": [{}], \"checked_at\": {}, \"store\": {{\"ref\": {}, \
             \"kind\": {}, \"file_bytes\": {}, \"wal_bytes\": {}, \"roundtrip_ms\": {}}}, \
             \"volumes\": [{}]}}",
            quoted(self.overall()),
            reasons.join(", "),
            self.checked_at,
            quoted(&self.store),
            quoted(if self.file { "file" } else { "server" }),
            nullable(self.file_bytes.map(|n| n.to_string())),
            nullable(self.wal_bytes.map(|n| n.to_string())),
            nullable(self.roundtrip_ms.map(|n| n.to_string())),
            volumes.join(", ")
        )
    }

    /// The textfile collector's format, as cli.yaml `status.prom` has it.
    pub fn prometheus(&self) -> String {
        let store = label("store", &self.store);
        let mut out = String::new();
        let mut family = |name: &str, help: &str, rows: &[(String, String)]| {
            let _ = writeln!(out, "# HELP {PREFIX}{name} {help}");
            let _ = writeln!(out, "# TYPE {PREFIX}{name} gauge");
            for (labels, value) in rows {
                let _ = writeln!(out, "{PREFIX}{name}{{{labels}}} {value}");
            }
        };
        let down = self.overall() == DOWN;
        let flag = |on: bool| if on { "1" } else { "0" }.to_owned();
        family(
            "store_up",
            "1 when the volume store opens and answers.",
            &[(store.clone(), flag(!down))],
        );
        if down {
            return out;
        }
        family(
            "store_degraded",
            "1 when a session on the store is held by a process that is gone.",
            &[(store.clone(), flag(self.overall() == DEGRADED))],
        );
        family(
            "store_roundtrip_seconds",
            "How long the store took to list its volumes and sessions.",
            &[(
                store.clone(),
                (self.roundtrip_ms.unwrap_or(0.0) / 1000.0).to_string(),
            )],
        );
        if self.file {
            family(
                "store_file_bytes",
                "Size of the store's file.",
                &[(store.clone(), self.file_bytes.unwrap_or(0).to_string())],
            );
            family(
                "store_wal_bytes",
                "Size of the store's write-ahead log.",
                &[(store.clone(), self.wal_bytes.unwrap_or(0).to_string())],
            );
        }
        family(
            "store_volumes",
            "Volumes in the store.",
            &[(store.clone(), self.volumes.len().to_string())],
        );
        let mut sessions = Vec::new();
        for v in &self.volumes {
            let name = label("volume", v.name.as_deref().unwrap_or(&v.id));
            let dead = v.sessions.iter().filter(|s| s.dead).count();
            for (state, n) in [(OK, v.sessions.len() - dead), ("dead", dead)] {
                sessions.push((
                    format!("{store},{name},{}", label("state", state)),
                    n.to_string(),
                ));
            }
        }
        if !sessions.is_empty() {
            family(
                "store_sessions",
                "Sessions on a volume, by state.",
                &sessions,
            );
        }
        out
    }
}

// ---------------------------------------------------------------------------
// depth
// ---------------------------------------------------------------------------

fn volumes(db_ref: &str) -> Result<Vec<Volume>> {
    let mut db = store::open(db_ref)?;
    let found = (|| -> Result<Vec<Volume>> {
        let listed = ops::list_volumes(&mut db)?;
        let mounts = ops::list_mounts(&mut db, None, false)?;
        let now = db.now_ns();
        let mut out = Vec::new();
        for v in listed {
            let sessions = mounts
                .iter()
                .filter(|m| m.volume == v.id)
                .map(|m| {
                    let field = |name: &str| {
                        m.holder
                            .as_deref()
                            .unwrap_or("")
                            .split(' ')
                            .filter_map(|tok| tok.split_once('='))
                            .find(|(k, _)| *k == name)
                            .map(|(_, v)| v.to_owned())
                    };
                    Session {
                        id: m.id.0.clone(),
                        path: m.mount_path.clone(),
                        host: field("host"),
                        pid: field("pid").and_then(|p| p.parse().ok()),
                        lease_left_s: m.expires_at.map(|e| (e - now).div_euclid(1_000_000_000)),
                        dead: holder_gone(m.holder.as_deref())
                            || m.expires_at.is_some_and(|e| e <= now),
                    }
                })
                .collect();
            out.push(Volume {
                encrypted: is_encrypted(&db, &v.id)?,
                id: v.id.0,
                name: v.name,
                sessions,
            });
        }
        Ok(out)
    })();
    let closed = db.close();
    match (found, closed) {
        (Err(e), _) => Err(e),
        (Ok(_), Err(e)) => Err(e.into()),
        (Ok(v), Ok(())) => Ok(v),
    }
}

/// Whether a session's holder is a process of this host that is gone.
/// Only Linux can say (aloelite-fuse's holder check); elsewhere a dead
/// session is found by its lease alone.
#[cfg(target_os = "linux")]
fn holder_gone(holder: Option<&str>) -> bool {
    aloelite_fuse::holder::is_gone(holder)
}

#[cfg(not(target_os = "linux"))]
fn holder_gone(_holder: Option<&str>) -> bool {
    false
}

fn nullable(value: Option<String>) -> String {
    value.unwrap_or_else(|| "null".to_owned())
}

/// A JSON string.
fn quoted(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

/// `name="value"`, escaped as the Prometheus text format asks.
fn label(name: &str, value: &str) -> String {
    let escaped = value
        .replace('\\', "\\\\")
        .replace('"', "\\\"")
        .replace('\n', "\\n");
    format!("{name}=\"{escaped}\"")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strings_are_escaped_for_json_and_for_labels() {
        assert_eq!(quoted("a\"b\\c\n\u{1}"), "\"a\\\"b\\\\c\\n\\u0001\"");
        assert_eq!(label("store", "a\"b"), "store=\"a\\\"b\"");
    }

    #[test]
    fn a_missing_file_is_down_and_is_not_made() {
        let path = std::env::temp_dir().join(format!("aloelite-none-{}", std::process::id()));
        let picture = take(&path.to_string_lossy());
        assert_eq!(picture.overall(), DOWN);
        assert_eq!(picture.exit_code(), EXIT_DOWN);
        assert_eq!(picture.reasons[0].kind, "store.missing");
        assert!(!path.exists());
        assert!(picture.json().contains("\"roundtrip_ms\": null"));
    }
}
