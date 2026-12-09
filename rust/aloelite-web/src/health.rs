//! Probes for a monitoring service: whether the server lives, whether it
//! is ready, and what state its drives, volumes, mounts, frontends and
//! replication are in. The port of `manager/health.py`; both answer to
//! `conformance/manager/test_health.py`.
//!
//! One rule decides the three states. `down`: this process cannot do its
//! job at all, and /health/ready is 503. `degraded`: it serves, but
//! something a person set up is not working; /health/ready stays 200 and
//! `reasons` says what. Whatever a person chose (a detached volume, mounts
//! off) is neither.
//!
//! Entry points (routes.rs maps the paths):
//!   live      GET /health/live      no lock, no I/O
//!   ready     GET /health/ready     200 or 503, names only
//!   detail    GET /health/detail    the whole picture, for an admin
//!   metrics   GET /health/metrics   the same as Prometheus text, opt-in
//!   overall(app)                    "ok" | "degraded" | "down", for status
//!   count                           the layer that counts every request
//!   Health                          the picture last taken, and the counts
//!
//! Configurable values:
//!   OK, DEGRADED, DOWN      the three states
//!   DOWN_KINDS              the reasons that mean down; any other: degraded
//!   FRONTENDS, CLASSES      what a request is counted under
//!   SCRAPE_SECONDS          how long litestream has to answer
//!   SCRAPE_BYTES            the most of its answer that is read
//!   LITESTREAM_GAUGES       the litestream series reported for a drive
//!   PREFIX                  what every metric's name starts with
//! The thresholds are settings (config.rs): health.cache_seconds,
//! health.disk_free_min, health.tls_days, health.token, metrics.enabled,
//! metrics.per_volume, replication.watch, replication.litestream_metrics.
//!
//! Fan-out: `take`, which asks each part in turn (service, serving, disk,
//! drives, volumes, replication) and collects the reasons; `render`, one
//! block of metric lines per part.

use std::collections::{HashMap, HashSet};
use std::fmt::Write as _;
use std::io::{Read, Write};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use axum::body::Body;
use axum::extract::State;
use axum::http::{HeaderValue, header};
use axum::response::Response;
use serde_json::{Value, json};

use aloelite_core::ops;

use crate::app::{App, FRONTEND_FUSE, Req, Shared, blocking, error, json};
use crate::config;
use crate::state::now;
use crate::store::{FilesystemRecord, VolumeRecord};

pub const OK: &str = "ok";
pub const DEGRADED: &str = "degraded";
pub const DOWN: &str = "down";
pub const DOWN_KINDS: &[&str] = &[
    "page.missing",
    "store.unreadable",
    "state.unreadable",
    "preflight.fatal",
];
pub const FRONTENDS: &[&str] = &["page", "api", "webdav", "s3"];
pub const CLASSES: &[&str] = &["1xx", "2xx", "3xx", "4xx", "5xx"];
pub const SCRAPE_SECONDS: u64 = 2;
pub const SCRAPE_BYTES: u64 = 1 << 20;
pub const LITESTREAM_GAUGES: &[(&str, &str)] = &[
    ("litestream_db_size", "db_bytes"),
    ("litestream_wal_size", "wal_bytes"),
    ("litestream_sync_count", "syncs"),
    ("litestream_sync_error_count", "sync_errors"),
];
pub const PREFIX: &str = "aloelite_";

/// The picture last taken and what has been counted since the start.
#[derive(Default)]
pub struct Health {
    taken: Mutex<Option<(Instant, Arc<Value>)>>,
    /// requests by FRONTENDS x CLASSES
    requests: [[AtomicU64; 5]; 4],
    /// microseconds spent answering, by FRONTENDS
    micros: [AtomicU64; 4],
    /// litestream's sync errors per database when last looked at
    sync_errors: Mutex<HashMap<String, f64>>,
}

// ---------------------------------------------------------------------------
// depth: the routes
// ---------------------------------------------------------------------------

pub async fn live() -> Response {
    json(200, json!({"live": true}))
}

pub async fn ready(State(app): State<Shared>) -> Response {
    let checks = checks(&app);
    let ready = checks.iter().all(|(_, ok)| *ok);
    let overall = if ready { overall(&app).await } else { DOWN };
    json(
        if ready { 200 } else { 503 },
        json!({
            "ready": ready,
            "overall": overall,
            "checks": checks
                .iter()
                .map(|(name, ok)| json!({"name": name, "ok": ok}))
                .collect::<Vec<_>>(),
        }),
    )
}

pub async fn detail(State(app): State<Shared>, req: Req) -> Response {
    if let Some(refused) = refused(&app, &req) {
        return refused;
    }
    json(200, picture(&app).await.as_ref().clone())
}

pub async fn metrics(State(app): State<Shared>, req: Req) -> Response {
    if let Some(refused) = refused(&app, &req) {
        return refused;
    }
    if !app.config.on("metrics.enabled") {
        return error(404, "metrics are off: set metrics.enabled");
    }
    let taken = picture(&app).await;
    let text = render(&app, &taken);
    let mut r = Response::new(Body::from(text));
    r.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/plain; version=0.0.4; charset=utf-8"),
    );
    r
}

/// The state alone, for /health/status and /health/ready.
pub async fn overall(app: &Shared) -> &'static str {
    match picture(app).await["overall"].as_str() {
        Some(DOWN) => DOWN,
        Some(DEGRADED) => DEGRADED,
        _ => OK,
    }
}

/// Counts every request under its frontend and the class of its answer.
pub async fn count(
    State(app): State<Shared>,
    request: axum::extract::Request,
    next: axum::middleware::Next,
) -> Response {
    let frontend = frontend(&app, request.uri().path());
    let began = Instant::now();
    let response = next.run(request).await;
    let class = (response.status().as_u16() / 100).clamp(1, 5) as usize - 1;
    app.health.requests[frontend][class].fetch_add(1, Ordering::Relaxed);
    app.health.micros[frontend].fetch_add(began.elapsed().as_micros() as u64, Ordering::Relaxed);
    response
}

// ---------------------------------------------------------------------------
// depth: who may read the picture, and what a request is counted under
// ---------------------------------------------------------------------------

/// With sign-in on: an admin, or whoever sends health.token as a Bearer
/// token (a monitoring service holds no session).
fn refused(app: &App, req: &Req) -> Option<Response> {
    if !app.users.enabled() {
        return None;
    }
    let token = app.config.str("health.token").unwrap_or_default();
    let sent = req
        .header("authorization")
        .and_then(|v| v.strip_prefix("Bearer "))
        .unwrap_or("");
    if !token.is_empty() && same(token.as_bytes(), sent.as_bytes()) {
        return None;
    }
    match &req.user {
        Some(u) if u.admin => None,
        Some(_) => Some(error(403, "admins only")),
        None => Some(error(401, "sign in required")),
    }
}

/// Equality that takes as long whatever differs.
fn same(a: &[u8], b: &[u8]) -> bool {
    a.len() == b.len() && a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

fn frontend(app: &App, path: &str) -> usize {
    if path == "/" || path == "/admin" || path.starts_with("/static/") {
        0
    } else if app.webdav && path.starts_with("/dav/") {
        2
    } else if app.s3.is_some() && crate::s3::is_bucket_path(path) {
        3
    } else {
        1
    }
}

// ---------------------------------------------------------------------------
// depth: the picture
// ---------------------------------------------------------------------------

/// What makes the server down, by name: cheap enough for every probe.
fn checks(app: &App) -> Vec<(&'static str, bool)> {
    let fatal = app
        .preflight
        .iter()
        .any(|r| r["ok"] == false && r["fatal"] == true);
    vec![
        ("page", !crate::service::PAGE.is_empty()),
        ("store", app.store.readable()),
        ("state", app.state.answers()),
        ("preflight", !fatal),
    ]
}

/// The picture, taken again once it is older than health.cache_seconds,
/// so that a probe in a loop does not open every drive each time.
async fn picture(app: &Shared) -> Arc<Value> {
    let keep = Duration::from_secs(app.config.int("health.cache_seconds").max(0) as u64);
    if let Some((at, held)) = app.health.held().as_ref()
        && at.elapsed() < keep
    {
        return held.clone();
    }
    let a = app.clone();
    let fresh = Arc::new(blocking(move || take(&a)).await);
    *app.health.held() = Some((Instant::now(), fresh.clone()));
    fresh
}

impl Health {
    fn held(&self) -> std::sync::MutexGuard<'_, Option<(Instant, Arc<Value>)>> {
        self.taken.lock().unwrap_or_else(|p| p.into_inner())
    }
}

struct Reasons(Vec<Value>);

impl Reasons {
    fn add(&mut self, kind: &str, detail: impl Into<String>, about: Value) {
        let mut reason = json!({"kind": kind, "detail": detail.into()});
        if let (Value::Object(r), Value::Object(a)) = (&mut reason, about) {
            r.extend(a);
        }
        self.0.push(reason);
    }

    fn overall(&self) -> &'static str {
        let kinds = || self.0.iter().filter_map(|r| r["kind"].as_str());
        if kinds().any(|k| DOWN_KINDS.contains(&k)) {
            DOWN
        } else if kinds().next().is_some() {
            DEGRADED
        } else {
            OK
        }
    }
}

fn take(app: &App) -> Value {
    let mut why = Reasons(Vec::new());
    for (name, ok) in checks(app) {
        if !ok {
            let (kind, detail) = match name {
                "page" => ("page.missing", "the page is not in this build"),
                "store" => ("store.unreadable", "volumes.json cannot be read"),
                "state" => ("state.unreadable", "drive-manager.db does not answer"),
                _ => (
                    "preflight.fatal",
                    "a start-up check failed: see GET /health",
                ),
            };
            why.add(kind, detail, Value::Null);
        }
    }
    let serving = serving(app, &mut why);
    let disk = disk(app, &mut why);
    let drives = app.store.list_fs();
    let records = app.store.list();
    let mut sessions = HashMap::new();
    let drive_items: Vec<Value> = drives
        .iter()
        .map(|fsr| drive(app, fsr, &records, &mut sessions, &mut why))
        .collect();
    let volume_items: Vec<Value> = records
        .iter()
        .map(|rec| volume(app, rec, &records, &mut sessions, &mut why))
        .collect();
    let replication = replication(app, &drives, &records, &mut why);
    json!({
        "overall": why.overall(),
        "reasons": why.0,
        "checked_at": now(),
        "service": {
            "version": crate::service::VERSION,
            "started": app.started,
            "pid": std::process::id(),
            "rss_bytes": rss_bytes(),
        },
        "serving": serving,
        "disk": disk,
        "drives": drive_items,
        "volumes": volume_items,
        "replication": replication,
    })
}

fn serving(app: &App, why: &mut Reasons) -> Value {
    let missing = app.mounts.missing();
    let records = app.store.list();
    let dav = records
        .iter()
        .filter(|r| app.volume_webdav(r)["served"] == true)
        .count();
    let buckets = app.s3.as_ref().map_or(0, |s3| {
        records
            .iter()
            .filter(|r| s3.serves(app, r, &records))
            .count()
    });
    let listen = app.listen.as_ref();
    let not_after = listen.and_then(|l| l.not_after);
    let days = app.config.int("health.tls_days");
    if let Some(at) = not_after
        && days > 0
        && at - now() < (days * 86400) as f64
    {
        let left = ((at - now()) / 86400.0).floor() as i64;
        let detail = if left < 0 {
            "the TLS certificate has expired".to_owned()
        } else {
            format!("the TLS certificate expires in {left} days")
        };
        why.add("tls.expiring", detail, Value::Null);
    }
    json!({
        "address": listen.map(|l| json!({
            "host": l.host,
            "port": l.port,
            "tls": l.tls,
            "local": crate::service::LOOPBACK.contains(&l.host.as_str()),
        })),
        "tls": {"on": listen.is_some_and(|l| l.tls.is_some()), "not_after": not_after},
        "webdav": {"on": app.webdav, "volumes": dav},
        "s3": {"on": app.s3.is_some(), "buckets": buckets},
        "sign_in": {"on": app.users.enabled()},
        "mounts": {
            "on": missing.is_none(),
            "missing": missing,
            "dir": if missing.is_none() {
                json!(app.mounts.shown.as_ref().map(|d| d.to_string_lossy()))
            } else {
                Value::Null
            },
        },
    })
}

fn disk(app: &App, why: &mut Reasons) -> Value {
    let Some((total, free)) = disk_space(&app.root) else {
        return Value::Null;
    };
    let ratio = if total > 0 {
        free as f64 / total as f64
    } else {
        1.0
    };
    let least = app.config.int("health.disk_free_min");
    if least > 0 && ratio * 100.0 < least as f64 {
        why.add(
            "disk.low",
            format!(
                "{} free under the data folder, less than {least}%",
                config::human_size(free as i64)
            ),
            Value::Null,
        );
    }
    json!({
        "path": app.root.to_string_lossy(),
        "total_bytes": total,
        "free_bytes": free,
        "free_ratio": (ratio * 10000.0).round() / 10000.0,
    })
}

/// One session on a volume as the drive's own mount table has it.
struct Session {
    volume: String,
    item: Value,
}

fn drive(
    app: &App,
    fsr: &FilesystemRecord,
    records: &[VolumeRecord],
    sessions: &mut HashMap<String, Vec<Value>>,
    why: &mut Reasons,
) -> Value {
    let about = json!({"drive": fsr.id});
    let state = match drive_state(&fsr.sqlite_path) {
        Ok(()) => OK,
        Err((state, detail)) => {
            why.add(&format!("drive.{state}"), detail, about.clone());
            state
        }
    };
    let size = |path: &str| std::fs::metadata(path).map(|m| m.len()).ok();
    if state == OK {
        match drive_sessions(app, &fsr.sqlite_path) {
            Ok(found) => {
                for s in found {
                    sessions
                        .entry(format!("{}\n{}", fsr.id, s.volume))
                        .or_default()
                        .push(s.item);
                }
            }
            Err(e) => why.add("drive.unreadable", e, about.clone()),
        }
    }
    json!({
        "id": fsr.id,
        "name": fsr.display_name,
        "state": state,
        "file_bytes": size(&fsr.sqlite_path),
        "wal_bytes": size(&format!("{}-wal", fsr.sqlite_path)).unwrap_or(0),
        "volumes": records.iter().filter(|r| r.fs_id == fsr.id).count(),
        "mount": app.drive_mount(fsr),
    })
}

/// Whether a drive's file is there and is SQLite, without opening it.
fn drive_state(path: &str) -> Result<(), (&'static str, String)> {
    let mut head = [0u8; 16];
    match std::fs::File::open(path) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            Err(("missing", "the drive's file is not there".into()))
        }
        Err(e) => Err((
            "unreadable",
            format!("the drive's file cannot be opened: {e}"),
        )),
        Ok(mut f) => match f.read_exact(&mut head) {
            Ok(()) if &head == crate::drives::SQLITE_MAGIC => Ok(()),
            _ => Err(("unreadable", "the drive's file is not SQLite".into())),
        },
    }
}

/// The sessions the drive's mount table lists. A drive nothing has open
/// (no -shm) is not opened and has none.
fn drive_sessions(app: &App, path: &str) -> Result<Vec<Session>, String> {
    if !std::path::Path::new(&format!("{path}-shm")).exists() {
        return Ok(Vec::new());
    }
    let mut db = aloelite_store::file::open_existing(path).map_err(|e| e.to_string())?;
    let found = (|| -> aloelite_core::Result<Vec<Session>> {
        let names: HashMap<_, _> = ops::list_volumes(&mut db)?
            .into_iter()
            .map(|v| (v.id, v.name))
            .collect();
        let mine = app.registry.mount_ids();
        let children = app.mounts.child_pids();
        let now_ns = db.now_ns();
        let mut out = Vec::new();
        for m in ops::list_mounts(&mut db, None, false)? {
            let Some(Some(name)) = names.get(&m.volume) else {
                continue;
            };
            let holder = holder_fields(m.holder.as_deref());
            let pid = holder.get("pid").and_then(|p| p.parse::<u32>().ok());
            let source = if mine.contains(&m.id.0) || pid == Some(std::process::id()) {
                "manager"
            } else if pid.is_some_and(|p| children.contains(&p)) {
                "mount"
            } else {
                "external"
            };
            let left = m.expires_at.map(|e| (e - now_ns) / 1_000_000_000);
            let dead = source != "manager"
                && (aloelite_fuse::holder::is_gone(m.holder.as_deref())
                    || m.expires_at.is_some_and(|e| e <= now_ns));
            out.push(Session {
                volume: name.clone(),
                item: json!({
                    "source": source,
                    "host": holder.get("host"),
                    "pid": pid,
                    "lease_left_s": left,
                    "state": if dead { "dead" } else { OK },
                }),
            });
        }
        Ok(out)
    })();
    let _ = db.close();
    found.map_err(|e| e.to_string())
}

/// `linux boot=.. pidns=.. pid=.. start=.. host=..` as its fields.
fn holder_fields(holder: Option<&str>) -> HashMap<&str, &str> {
    holder
        .unwrap_or("")
        .split(' ')
        .filter_map(|tok| tok.split_once('='))
        .collect()
}

fn volume(
    app: &App,
    rec: &VolumeRecord,
    records: &[VolumeRecord],
    sessions: &mut HashMap<String, Vec<Value>>,
    why: &mut Reasons,
) -> Value {
    let about = json!({"drive": rec.fs_id, "volume": rec.id});
    let fuse = rec.mounted && rec.frontend.as_deref() == Some(FRONTEND_FUSE);
    let mount = match (&rec.mountpoint, fuse) {
        (Some(mp), true) => {
            let alive = app.mounts.is_active(std::path::Path::new(mp));
            if !alive {
                why.add(
                    "mount.dead",
                    format!("the mount at {mp} is no longer served"),
                    about.clone(),
                );
            }
            json!({
                "mountpoint": mp,
                "host_path": app.volume_host_path(rec),
                "state": if alive { OK } else { "dead" },
            })
        }
        _ => Value::Null,
    };
    let held = sessions
        .remove(&format!("{}\n{}", rec.fs_id, rec.name))
        .unwrap_or_default();
    let dead = held.iter().filter(|s| s["state"] == "dead").count();
    if dead > 0 {
        why.add(
            "session.dead",
            format!("{dead} session(s) on the volume are held by a process that is gone"),
            about,
        );
    }
    let attached = app.registry.is_unlocked(&rec.id);
    json!({
        "id": rec.id,
        "name": rec.name,
        "drive": rec.fs_id,
        "encrypted": rec.encrypted,
        "attached": attached,
        "frontend": if rec.mounted { json!(rec.frontend) } else { Value::Null },
        "auto_mount": rec.auto_mount,
        "webdav": app.volume_webdav(rec)["served"] == true,
        "s3": app.s3.as_ref().is_some_and(|s3| s3.serves(app, rec, records)),
        "mount": mount,
        "sessions": held,
    })
}

// ---------------------------------------------------------------------------
// depth: replication
// ---------------------------------------------------------------------------

/// Buckets a replica writes to (replication.watch, and any other bucket
/// written to since the start), then what litestream says of each drive
/// it replicates out (replication.litestream_metrics).
fn replication(
    app: &App,
    drives: &[FilesystemRecord],
    records: &[VolumeRecord],
    why: &mut Reasons,
) -> Vec<Value> {
    let mut out = Vec::new();
    let watched =
        config::watch(&app.config.str("replication.watch").unwrap_or_default()).unwrap_or_default();
    let last_write = |bucket: &str| {
        let rec = records.iter().find(|r| r.name == bucket)?;
        app.s3.as_ref()?.last_write(&rec.id)
    };
    for (bucket, max_age) in &watched {
        let last = last_write(bucket);
        // nothing seen since the start: the start is when the wait began
        let age = now() - last.unwrap_or(app.started);
        let state = if app.s3.is_none() {
            why.add(
                "replication.stale",
                format!("bucket '{bucket}' is watched and the S3 frontend is off"),
                json!({"bucket": bucket}),
            );
            "stale"
        } else if age > *max_age as f64 {
            why.add(
                "replication.stale",
                format!(
                    "bucket '{bucket}' has had no write for {}s, longer than {max_age}s",
                    age as i64
                ),
                json!({"bucket": bucket}),
            );
            "stale"
        } else if last.is_none() {
            "waiting"
        } else {
            OK
        };
        out.push(json!({
            "kind": "s3_target",
            "bucket": bucket,
            "last_write": last,
            "age_s": age as i64,
            "max_age_s": max_age,
            "state": state,
        }));
    }
    let mut seen: HashSet<&str> = watched.iter().map(|(b, _)| b.as_str()).collect();
    for rec in records {
        if seen.insert(&rec.name)
            && let Some(last) = last_write(&rec.name)
        {
            out.push(json!({
                "kind": "s3_target",
                "bucket": rec.name,
                "last_write": last,
                "age_s": (now() - last) as i64,
                "max_age_s": Value::Null,
                "state": OK,
            }));
        }
    }
    let scrape = app
        .config
        .str("replication.litestream_metrics")
        .unwrap_or_default();
    if !scrape.is_empty() {
        out.extend(litestream(app, &scrape, drives, why));
    }
    out
}

/// What litestream's own metrics say of each drive file it replicates. It
/// has no measure of lag: a drive is `errors` when its sync error count
/// rose since the last look, and the endpoint is `unreachable` when it
/// does not answer.
fn litestream(app: &App, url: &str, drives: &[FilesystemRecord], why: &mut Reasons) -> Vec<Value> {
    let text = match http_get(url) {
        Ok(t) => t,
        Err(e) => {
            why.add(
                "replication.unreachable",
                format!("litestream's metrics at {url} do not answer: {e}"),
                Value::Null,
            );
            return vec![json!({"kind": "litestream", "url": url, "state": "unreachable"})];
        }
    };
    let series = prometheus_by_db(&text);
    let mut before = app
        .health
        .sync_errors
        .lock()
        .unwrap_or_else(|p| p.into_inner());
    let mut out = Vec::new();
    for fsr in drives {
        let path = std::fs::canonicalize(&fsr.sqlite_path)
            .map(|p| p.to_string_lossy().into_owned())
            .unwrap_or_else(|_| fsr.sqlite_path.clone());
        let Some(values) = series.get(&path).or_else(|| series.get(&fsr.sqlite_path)) else {
            continue;
        };
        let mut item = json!({"kind": "litestream", "drive": fsr.id, "db": path});
        for (metric, field) in LITESTREAM_GAUGES {
            item[*field] = json!(values.get(*metric));
        }
        let errors = values
            .get("litestream_sync_error_count")
            .copied()
            .unwrap_or(0.0);
        let rose = before
            .insert(path.clone(), errors)
            .is_some_and(|b| errors > b);
        if rose {
            why.add(
                "replication.errors",
                "litestream reports new sync errors for the drive",
                json!({"drive": fsr.id}),
            );
        }
        item["state"] = json!(if rose { "errors" } else { OK });
        out.push(item);
    }
    out
}

/// `name{db="/path",...} value` lines as db -> name -> value.
fn prometheus_by_db(text: &str) -> HashMap<String, HashMap<String, f64>> {
    let mut out: HashMap<String, HashMap<String, f64>> = HashMap::new();
    for line in text.lines().filter(|l| !l.starts_with('#')) {
        let Some((name, rest)) = line.split_once('{') else {
            continue;
        };
        let Some((labels, value)) = rest.rsplit_once('}') else {
            continue;
        };
        let Some(db) = labels
            .split("db=\"")
            .nth(1)
            .and_then(|l| l.split('"').next())
        else {
            continue;
        };
        if let Ok(v) = value.trim().parse::<f64>() {
            out.entry(db.to_owned())
                .or_default()
                .insert(name.to_owned(), v);
        }
    }
    out
}

/// One GET of an http:// address, read whole. No client crate: it is one
/// request to a neighbour on this host.
fn http_get(url: &str) -> Result<String, String> {
    let rest = url
        .strip_prefix("http://")
        .ok_or("not an http:// address")?;
    let (authority, path) = match rest.split_once('/') {
        Some((a, p)) => (a, format!("/{p}")),
        None => (rest, "/".to_owned()),
    };
    let with_port = if authority.contains(':') {
        authority.to_owned()
    } else {
        format!("{authority}:80")
    };
    let wait = Duration::from_secs(SCRAPE_SECONDS);
    let addr = std::net::ToSocketAddrs::to_socket_addrs(&with_port)
        .map_err(|e| e.to_string())?
        .next()
        .ok_or("no address")?;
    let mut stream =
        std::net::TcpStream::connect_timeout(&addr, wait).map_err(|e| e.to_string())?;
    let _ = stream.set_read_timeout(Some(wait));
    let _ = stream.set_write_timeout(Some(wait));
    write!(
        stream,
        "GET {path} HTTP/1.0\r\nHost: {authority}\r\nAccept: text/plain\r\n\r\n"
    )
    .map_err(|e| e.to_string())?;
    let mut raw = Vec::new();
    stream
        .take(SCRAPE_BYTES)
        .read_to_end(&mut raw)
        .map_err(|e| e.to_string())?;
    let text = String::from_utf8_lossy(&raw);
    let (head, body) = text.split_once("\r\n\r\n").ok_or("not an HTTP answer")?;
    let status = head.split(' ').nth(1).unwrap_or("");
    if status != "200" {
        return Err(format!("it answered {status}"));
    }
    Ok(body.to_owned())
}

// ---------------------------------------------------------------------------
// depth: the host
// ---------------------------------------------------------------------------

/// (total, free to this user) bytes of the filesystem `path` is on.
fn disk_space(path: &std::path::Path) -> Option<(u64, u64)> {
    use std::os::unix::ffi::OsStrExt;
    let c = std::ffi::CString::new(path.as_os_str().as_bytes()).ok()?;
    // SAFETY: a zeroed statvfs we own, filled by the call
    let stat = unsafe {
        let mut s: libc::statvfs = std::mem::zeroed();
        if libc::statvfs(c.as_ptr(), &mut s) != 0 {
            return None;
        }
        s
    };
    let block = stat.f_frsize as u64;
    Some((stat.f_blocks as u64 * block, stat.f_bavail as u64 * block))
}

/// This process's resident memory, or None where /proc does not say.
fn rss_bytes() -> Option<u64> {
    let statm = std::fs::read_to_string("/proc/self/statm").ok()?;
    let pages: u64 = statm.split(' ').nth(1)?.parse().ok()?;
    // SAFETY: sysconf reads a constant
    let page = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
    Some(pages * page.max(0) as u64)
}

// ---------------------------------------------------------------------------
// depth: the picture as Prometheus text
// ---------------------------------------------------------------------------

struct Text(String);

impl Text {
    /// One family: its HELP and TYPE, then a line per (labels, value).
    fn family(&mut self, name: &str, kind: &str, help: &str, rows: &[(String, f64)]) {
        if rows.is_empty() {
            return;
        }
        let _ = writeln!(self.0, "# HELP {PREFIX}{name} {help}");
        let _ = writeln!(self.0, "# TYPE {PREFIX}{name} {kind}");
        for (labels, value) in rows {
            let _ = writeln!(self.0, "{PREFIX}{name}{labels} {}", number(*value));
        }
    }

    fn one(&mut self, name: &str, kind: &str, help: &str, value: f64) {
        self.family(name, kind, help, &[(String::new(), value)]);
    }
}

fn number(v: f64) -> String {
    if v.fract() == 0.0 && v.abs() < 1e15 {
        format!("{}", v as i64)
    } else {
        format!("{v}")
    }
}

/// `{a="x",b="y"}`, escaped as the text format asks.
fn labels(pairs: &[(&str, &str)]) -> String {
    let body: Vec<String> = pairs
        .iter()
        .map(|(k, v)| {
            let v = v
                .replace('\\', "\\\\")
                .replace('"', "\\\"")
                .replace('\n', "\\n");
            format!("{k}=\"{v}\"")
        })
        .collect();
    format!("{{{}}}", body.join(","))
}

/// How many of `items` have each value of `key`, as rows of one family.
fn tally(items: &[Value], label: &str, value_of: impl Fn(&Value) -> String) -> Vec<(String, f64)> {
    let mut counts: std::collections::BTreeMap<String, f64> = Default::default();
    for item in items {
        *counts.entry(value_of(item)).or_default() += 1.0;
    }
    counts
        .into_iter()
        .map(|(v, n)| (labels(&[(label, &v)]), n))
        .collect()
}

fn render(app: &App, picture: &Value) -> String {
    let mut t = Text(String::new());
    let empty = Vec::new();
    let list = |key: &str| picture[key].as_array().unwrap_or(&empty);
    let num = |v: &Value| v.as_f64().unwrap_or(0.0);
    let overall = picture["overall"].as_str().unwrap_or(OK);

    // the service
    t.one("up", "gauge", "1 while the server answers.", 1.0);
    t.one(
        "ready",
        "gauge",
        "1 when the server can do its job (GET /health/ready is 200).",
        (overall != DOWN) as i64 as f64,
    );
    t.one(
        "degraded",
        "gauge",
        "1 when something a person set up is not working.",
        (overall == DEGRADED) as i64 as f64,
    );
    t.family(
        "build_info",
        "gauge",
        "The version that runs.",
        &[(labels(&[("version", crate::service::VERSION)]), 1.0)],
    );
    t.one(
        "start_time_seconds",
        "gauge",
        "When this process started, in Unix seconds.",
        app.started,
    );
    if let Some(rss) = picture["service"]["rss_bytes"].as_f64() {
        t.one(
            "process_resident_bytes",
            "gauge",
            "Resident memory of this process.",
            rss,
        );
    }

    // drives, volumes, mounts, sessions
    t.family(
        "drives",
        "gauge",
        "Drives by state.",
        &tally(list("drives"), "state", |d| {
            d["state"].as_str().unwrap_or("").to_owned()
        }),
    );
    let per_drive = |field: &str| -> Vec<(String, f64)> {
        list("drives")
            .iter()
            .filter(|d| !d[field].is_null())
            .map(|d| {
                (
                    labels(&[
                        ("drive", d["id"].as_str().unwrap_or("")),
                        ("name", d["name"].as_str().unwrap_or("")),
                    ]),
                    num(&d[field]),
                )
            })
            .collect()
    };
    t.family(
        "drive_file_bytes",
        "gauge",
        "Size of a drive's file.",
        &per_drive("file_bytes"),
    );
    t.family(
        "drive_wal_bytes",
        "gauge",
        "Size of a drive's write-ahead log.",
        &per_drive("wal_bytes"),
    );
    t.family(
        "volumes",
        "gauge",
        "Volumes by state: attached, detached, or locked (encrypted and detached).",
        &tally(list("volumes"), "state", |v| {
            if v["attached"] == true || !v["mount"].is_null() {
                "attached"
            } else if v["encrypted"] == true {
                "locked"
            } else {
                "detached"
            }
            .to_owned()
        }),
    );
    let mounts: Vec<Value> = list("volumes")
        .iter()
        .filter(|v| !v["mount"].is_null())
        .map(|v| v["mount"].clone())
        .collect();
    t.family(
        "mounts",
        "gauge",
        "FUSE mounts this server started, by state.",
        &tally(&mounts, "state", |m| {
            m["state"].as_str().unwrap_or("").to_owned()
        }),
    );
    let mut sessions: std::collections::BTreeMap<(String, String), f64> = Default::default();
    for v in list("volumes") {
        for s in v["sessions"].as_array().unwrap_or(&empty) {
            let key = (
                s["source"].as_str().unwrap_or("").to_owned(),
                s["state"].as_str().unwrap_or("").to_owned(),
            );
            *sessions.entry(key).or_default() += 1.0;
        }
    }
    t.family(
        "sessions",
        "gauge",
        "Sessions in the drives' mount tables, by who holds them and state.",
        &sessions
            .into_iter()
            .map(|((source, state), n)| (labels(&[("source", &source), ("state", &state)]), n))
            .collect::<Vec<_>>(),
    );
    if app.config.on("metrics.per_volume") {
        let per_volume = |value: &dyn Fn(&Value) -> f64| -> Vec<(String, f64)> {
            list("volumes")
                .iter()
                .map(|v| {
                    (
                        labels(&[
                            ("drive", v["drive"].as_str().unwrap_or("")),
                            ("volume", v["id"].as_str().unwrap_or("")),
                            ("name", v["name"].as_str().unwrap_or("")),
                        ]),
                        value(v),
                    )
                })
                .collect()
        };
        t.family(
            "volume_attached",
            "gauge",
            "1 while a volume is attached or mounted.",
            &per_volume(&|v| (v["attached"] == true || !v["mount"].is_null()) as i64 as f64),
        );
        t.family(
            "volume_sessions",
            "gauge",
            "Sessions on a volume in its drive's mount table.",
            &per_volume(&|v| v["sessions"].as_array().map_or(0, Vec::len) as f64),
        );
    }

    // the host
    if !picture["disk"].is_null() {
        t.one(
            "disk_free_bytes",
            "gauge",
            "Free space under the data folder.",
            num(&picture["disk"]["free_bytes"]),
        );
        t.one(
            "disk_total_bytes",
            "gauge",
            "Size of the filesystem the data folder is on.",
            num(&picture["disk"]["total_bytes"]),
        );
    }
    if let Some(at) = picture["serving"]["tls"]["not_after"].as_f64() {
        t.one(
            "tls_not_after_timestamp_seconds",
            "gauge",
            "When the TLS certificate expires, in Unix seconds.",
            at,
        );
    }

    // requests
    let mut requests = Vec::new();
    let mut seconds = Vec::new();
    let mut totals = Vec::new();
    for (f, frontend) in FRONTENDS.iter().enumerate() {
        let mut total = 0;
        for (c, class) in CLASSES.iter().enumerate() {
            let n = app.health.requests[f][c].load(Ordering::Relaxed);
            total += n;
            if n > 0 {
                requests.push((
                    labels(&[("frontend", frontend), ("class", class)]),
                    n as f64,
                ));
            }
        }
        let label = labels(&[("frontend", frontend)]);
        seconds.push((
            label.clone(),
            app.health.micros[f].load(Ordering::Relaxed) as f64 / 1e6,
        ));
        totals.push((label, total as f64));
    }
    t.family(
        "http_requests_total",
        "counter",
        "Requests answered, by frontend and status class.",
        &requests,
    );
    t.family(
        "http_request_seconds_sum",
        "counter",
        "Seconds spent answering, by frontend.",
        &seconds,
    );
    t.family(
        "http_request_seconds_count",
        "counter",
        "Requests answered, by frontend.",
        &totals,
    );

    // replication
    let buckets: Vec<&Value> = list("replication")
        .iter()
        .filter(|r| r["kind"] == "s3_target")
        .collect();
    t.family(
        "replication_last_write_timestamp_seconds",
        "gauge",
        "When a bucket was last written to, in Unix seconds.",
        &buckets
            .iter()
            .filter(|r| !r["last_write"].is_null())
            .map(|r| {
                (
                    labels(&[("bucket", r["bucket"].as_str().unwrap_or(""))]),
                    num(&r["last_write"]),
                )
            })
            .collect::<Vec<_>>(),
    );
    t.family(
        "replication_stale",
        "gauge",
        "1 when a watched bucket has gone longer without a write than it may.",
        &buckets
            .iter()
            .filter(|r| !r["max_age_s"].is_null())
            .map(|r| {
                (
                    labels(&[("bucket", r["bucket"].as_str().unwrap_or(""))]),
                    (r["state"] == "stale") as i64 as f64,
                )
            })
            .collect::<Vec<_>>(),
    );
    t.0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn litestream_series_are_read_by_database() {
        let text = "# HELP litestream_db_size x\n\
                    litestream_db_size{db=\"/data/a.sqlite\"} 4096\n\
                    litestream_sync_error_count{db=\"/data/a.sqlite\"} 2\n\
                    litestream_checkpoint_count{db=\"/data/b.sqlite\",mode=\"PASSIVE\"} 7\n\
                    go_goroutines 12\n";
        let by = prometheus_by_db(text);
        assert_eq!(by["/data/a.sqlite"]["litestream_db_size"], 4096.0);
        assert_eq!(by["/data/a.sqlite"]["litestream_sync_error_count"], 2.0);
        assert_eq!(by["/data/b.sqlite"]["litestream_checkpoint_count"], 7.0);
        assert_eq!(by.len(), 2);
    }

    #[test]
    fn labels_are_escaped_and_numbers_are_plain() {
        assert_eq!(labels(&[("name", "a\"b\\c")]), "{name=\"a\\\"b\\\\c\"}");
        assert_eq!(number(3.0), "3");
        assert_eq!(number(0.25), "0.25");
    }

    #[test]
    fn a_reason_decides_the_state() {
        let mut why = Reasons(Vec::new());
        assert_eq!(why.overall(), OK);
        why.add("disk.low", "x", Value::Null);
        assert_eq!(why.overall(), DEGRADED);
        why.add("store.unreadable", "x", json!({"drive": "d"}));
        assert_eq!(why.overall(), DOWN);
        assert_eq!(why.0[1]["drive"], "d");
    }

    #[test]
    fn tokens_compare_whole() {
        assert!(same(b"abc", b"abc"));
        assert!(!same(b"abc", b"abd"));
        assert!(!same(b"abc", b"ab"));
    }
}
