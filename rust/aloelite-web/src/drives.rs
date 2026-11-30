//! Drives and volumes: making, listing, renaming and deleting them,
//! attaching and mounting a volume, a volume's own settings, and moving a
//! drive between hosts as one file.
//!
//! Entry points (routes.rs maps the paths):
//!   list_filesystems, create_filesystem, rename_filesystem, delete_filesystem
//!   mount_filesystem, unmount_filesystem, set_drive_webdav
//!   export_filesystem, import_filesystem
//!   list_volumes, create_volume, delete_volume
//!   mount_volume, unmount_volume, mount_status, list_engine_mounts
//!   volume_info, change_volume_info, prune_volume, change_volume_pin
//!   set_volume_webdav, stat_volume, checkpoint_volume, export_volume
//!
//! Configurable values:
//!   STREAM_CHUNK     bytes read from a drive's file per piece of an export
//!   SQLITE_MAGIC     the first bytes of any SQLite file
//!
//! Fan-out: none. A mount on the host goes through host_mounts.rs (where
//! it goes, what it ends first) and mounts.rs (the aloelite-fuse child).

use axum::body::{Body, Bytes};
use axum::extract::{Multipart, Path, State};
use axum::http::{HeaderValue, header};
use axum::response::Response;
use serde_json::{Value, json};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use aloelite_core::crypto::EncMode;
use aloelite_core::templates::resolution::GET_VOLUME_CRYPTO;
use aloelite_core::types::VolumeId;
use aloelite_core::{Db, FsError, ops};

use crate::app::{
    App, FRONTEND_DIRECT, Req, Shared, blocking, body_json, empty, error, field, json, truthy,
};
use crate::config::{chunk_size_range, human_size};
use crate::host_mounts;
use crate::mounts::MountErr;
use crate::registry::{self, Auth, RegErr, lock_client};
use crate::store::{FilesystemRecord, VolumeRecord, new_id};

pub const STREAM_CHUNK: usize = 1 << 20;
pub const SQLITE_MAGIC: &[u8; 16] = b"SQLite format 3\x00";

// ---------------------------------------------------------------------------
// depth: what a request asks for
// ---------------------------------------------------------------------------

struct Wanted {
    name: String,
    encrypted: bool,
    pin: Option<String>,
}

fn volume_wanted(spec: &Value) -> Result<Wanted, Response> {
    if !spec.is_object() {
        return Err(error(400, "a volume is {name, encrypted, pin}"));
    }
    let name = match field(spec, "name") {
        Value::String(s) if !s.is_empty() => s.clone(),
        _ => return Err(error(400, "name is required")),
    };
    let encrypted = truthy(field(spec, "encrypted"));
    let pin = field(spec, "pin");
    if encrypted && !truthy(pin) {
        return Err(error(400, "pin is required when encrypted is true"));
    }
    if !encrypted && truthy(pin) {
        return Err(error(400, "pin must be omitted when encrypted is false"));
    }
    let pin = match pin {
        Value::String(s) if !s.is_empty() => Some(s.clone()),
        Value::Null => None,
        other if truthy(other) => Some(other.to_string()),
        _ => None,
    };
    Ok(Wanted {
        name,
        encrypted,
        pin,
    })
}

fn chunk_size_wanted(app: &App, body: &Value) -> Result<i64, Response> {
    let (low, high, default) = chunk_size_range(&app.config);
    match field(body, "chunk_size") {
        Value::Null => Ok(default),
        Value::Number(n) if n.is_i64() => {
            let c = n.as_i64().unwrap();
            if c < low || c > high {
                return Err(error(
                    400,
                    format!(
                        "chunk_size must be between {} and {} on this host",
                        human_size(low),
                        human_size(high)
                    ),
                ));
            }
            Ok(c)
        }
        _ => Err(error(400, "chunk_size must be a number of bytes")),
    }
}

fn unlink_drive(path: &str) {
    for p in [
        path.to_owned(),
        format!("{path}-wal"),
        format!("{path}-shm"),
    ] {
        let _ = std::fs::remove_file(p);
    }
}

fn record_volume(
    app: &App,
    req: &Req,
    fsr: &FilesystemRecord,
    name: &str,
    encrypted: bool,
) -> Value {
    let rec = VolumeRecord::new(
        new_id(),
        name.to_owned(),
        fsr.id.clone(),
        encrypted,
        crate::state::now(),
    );
    app.store.put(&rec);
    app.note(
        Some(req),
        "volume.created",
        Some(&rec),
        Some(fsr),
        None,
        Some(json!({"encrypted": encrypted})),
    );
    json!({"id": rec.id, "name": name, "encrypted": encrypted, "mounted": false})
}

/// A connection to a drive's file, held to the host's size limit.
fn open_drive(app: &App, path: &str) -> aloelite_core::Result<Db> {
    let db = aloelite_store::file::open(path).map_err(store_err)?;
    registry::cap(&db, app.config.int("policy.max_drive_size"));
    Ok(db)
}

pub fn store_err(e: aloelite_store::StoreError) -> FsError {
    match e {
        aloelite_store::StoreError::Engine(f) => f,
        other => FsError::Internal(other.to_string()),
    }
}

// ---------------------------------------------------------------------------
// depth: drives
// ---------------------------------------------------------------------------

pub async fn create_filesystem(State(app): State<Shared>, req: Req, body: Bytes) -> Response {
    if let Some(e) = app.refused(&req, "policy.create_drive") {
        return e;
    }
    let body = body_json(&body);
    let display = field(&body, "display_name")
        .as_str()
        .unwrap_or("")
        .trim()
        .to_owned();
    if display.is_empty() {
        return error(400, "display_name is required");
    }
    let specs = match field(&body, "volumes") {
        Value::Null => vec![],
        Value::Array(a) => a.clone(),
        v if !truthy(v) => vec![],
        _ => return error(400, "volumes is a list"),
    };
    let mut wanted: Vec<Wanted> = Vec::new();
    for spec in &specs {
        let w = match volume_wanted(spec) {
            Ok(w) => w,
            Err(e) => return e,
        };
        if wanted.iter().any(|o| o.name == w.name) {
            return error(400, format!("two volumes are named {}", w.name));
        }
        wanted.push(w);
    }
    let chunk = match chunk_size_wanted(&app, &body) {
        Ok(c) => c,
        Err(e) => return e,
    };
    let fs_id = new_id();
    let path = app.sqlite_path(&fs_id);
    let made = {
        let (app, path) = (app.clone(), path.clone());
        let specs: Vec<(String, Option<String>)> = wanted
            .iter()
            .map(|w| (w.name.clone(), w.pin.clone()))
            .collect();
        blocking(move || -> aloelite_core::Result<()> {
            let mut db = open_drive(&app, &path)?;
            for (name, pin) in &specs {
                ops::create_volume(
                    &mut db,
                    Some(name),
                    chunk as usize,
                    pin.as_deref().map(str::as_bytes),
                    EncMode::Convergent,
                )?;
            }
            db.close()
        })
        .await
    };
    if let Err(e) = made {
        unlink_drive(&path);
        if registry::is_full(&e) {
            return app.drive_full();
        }
        return error(500, e.to_string());
    }
    let fsr = FilesystemRecord {
        id: fs_id.clone(),
        display_name: display.clone(),
        sqlite_path: path,
        created_at: crate::state::now(),
        mount_name: None,
        mountpoint: None,
        webdav: None,
    };
    app.store.put_fs(&fsr);
    app.note(Some(&req), "drive.created", None, Some(&fsr), None, None);
    let volumes: Vec<Value> = wanted
        .iter()
        .map(|w| record_volume(&app, &req, &fsr, &w.name, w.encrypted))
        .collect();
    json(
        201,
        json!({"id": fs_id, "display_name": display, "volumes": volumes}),
    )
}

pub async fn list_filesystems(State(app): State<Shared>, req: Req) -> Response {
    let out = blocking(move || {
        app.store
            .list_fs()
            .iter()
            .map(|fsr| {
                let others = app.others(Some(fsr));
                json!({
                    "id": fsr.id,
                    "display_name": fsr.display_name,
                    "created_at": fsr.created_at,
                    "size_bytes": registry::size_of(&fsr.sqlite_path),
                    "mount": app.drive_mount(fsr),
                    "webdav": app.drive_webdav(fsr),
                    "volumes": app.store.volumes_of(&fsr.id).iter()
                        .map(|v| app.volume_item(&req, v, Some(&others)))
                        .collect::<Vec<_>>(),
                })
            })
            .collect::<Vec<_>>()
    })
    .await;
    json(200, Value::Array(out))
}

pub async fn rename_filesystem(
    State(app): State<Shared>,
    req: Req,
    Path(fid): Path<String>,
    body: Bytes,
) -> Response {
    let Some(mut fsr) = app.store.get_fs(&fid) else {
        return error(404, "no such filesystem");
    };
    let body = body_json(&body);
    let name = field(&body, "display_name")
        .as_str()
        .unwrap_or("")
        .trim()
        .to_owned();
    if name.is_empty() {
        return error(400, "display_name is required");
    }
    let was = std::mem::replace(&mut fsr.display_name, name.clone());
    app.store.put_fs(&fsr);
    if name != was {
        app.note(
            Some(&req),
            "drive.renamed",
            None,
            Some(&fsr),
            Some(was),
            None,
        );
    }
    json(200, json!({"id": fid, "display_name": name}))
}

/// End what this server holds of a volume about to go.
fn end_use(app: &App, rec: VolumeRecord) -> VolumeRecord {
    if !rec.mounted {
        return rec;
    }
    if rec.frontend.as_deref() == Some(FRONTEND_DIRECT) {
        let _ = app.registry.lock(&rec);
    } else {
        return host_mounts::unmount_volume(app, &rec);
    }
    app.store.get(&rec.id).unwrap_or(rec)
}

pub async fn delete_filesystem(
    State(app): State<Shared>,
    req: Req,
    Path(fid): Path<String>,
) -> Response {
    let Some(fsr) = app.store.get_fs(&fid) else {
        return error(404, "no such filesystem");
    };
    blocking(move || {
        for rec in app.store.volumes_of(&fid) {
            let rec = end_use(&app, rec);
            app.store.delete(&rec.id);
            app.state.forget_volume(&rec.id);
            app.note(
                Some(&req),
                "volume.deleted",
                Some(&rec),
                Some(&fsr),
                None,
                None,
            );
        }
        if let Some(mp) = fsr.mountpoint.as_deref() {
            app.mounts.unmount_drive(std::path::Path::new(mp));
        }
        app.store.delete_fs(&fid);
        unlink_drive(&fsr.sqlite_path);
        app.note(Some(&req), "drive.deleted", None, Some(&fsr), None, None);
    })
    .await;
    empty(204)
}

pub async fn mount_filesystem(
    State(app): State<Shared>,
    req: Req,
    Path(fid): Path<String>,
    body: Bytes,
) -> Response {
    let Some(fsr) = app.store.get_fs(&fid) else {
        return error(404, "no such filesystem");
    };
    if fsr.mountpoint.is_some() {
        return error(409, "already mounted");
    }
    let body = body_json(&body);
    let pins = match field(&body, "pins") {
        Value::Object(m) => m.clone(),
        v if !truthy(v) => Default::default(),
        _ => return error(400, "pins maps a volume's id to its PIN"),
    };
    let name = match field(&body, "name").as_str().filter(|n| !n.is_empty()) {
        Some(n) => n.to_owned(),
        None => host_mounts::dir_name(&fsr.display_name, &fsr.id),
    };
    if app
        .store
        .list_fs()
        .iter()
        .any(|o| o.mount_name.as_deref() == Some(name.as_str()))
    {
        return error(409, "mount name is taken");
    }
    if !host_mounts::valid_mount_name(&name) {
        return error(
            400,
            format!(
                "mount name '{name}' is not one directory name (letters, digits, '.', '_', '-'; \
                 not starting with '.' or '-')"
            ),
        );
    }
    if let Some(why) = app.mounts.missing() {
        return error(503, why);
    }
    blocking(move || {
        let mountpoint = match app.mounts.mount_drive(&name) {
            Ok(p) => p,
            Err(MountErr::AlreadyMounted) => return error(409, "mount name is taken"),
            Err(MountErr::Unavailable(why)) => return error(503, why),
            Err(e) => return error(500, e.to_string()),
        };
        let mut fsr = fsr;
        fsr.mount_name = Some(name.clone());
        fsr.mountpoint = Some(mountpoint.to_string_lossy().into_owned());
        app.store.put_fs(&fsr);
        app.note(
            Some(&req),
            "drive.mounted",
            None,
            Some(&fsr),
            fsr.mountpoint.clone(),
            Some(json!({"host_path": app.host_path(&name)})),
        );
        let volumes: Vec<Value> = app
            .store
            .volumes_of(&fid)
            .iter()
            .map(|rec| {
                let pin = pins
                    .get(&rec.id)
                    .and_then(Value::as_str)
                    .filter(|p| !p.is_empty());
                host_mounts::mount_to_drive(&app, Some(&req), rec, &fsr, pin)
            })
            .collect();
        let failed: Vec<&str> = volumes
            .iter()
            .filter(|v| v["mounted"] == false)
            .filter_map(|v| v["reason"].as_str())
            .filter(|r| !host_mounts::NOT_YET.contains(r))
            .collect();
        if !failed.is_empty() && !volumes.iter().any(|v| v["mounted"] == true) {
            // An empty directory that reads as a mounted drive would be a
            // lie: it goes again, and the request says what went wrong.
            let first = failed[0].to_owned();
            host_mounts::unmount_drive(&app, Some(&req), &fsr);
            app.note(Some(&req), "drive.unmounted", None, Some(&fsr), None, None);
            return error(500, first);
        }
        json(
            200,
            json!({"id": fid, "mount": app.drive_mount(&fsr), "volumes": volumes}),
        )
    })
    .await
}

pub async fn unmount_filesystem(
    State(app): State<Shared>,
    req: Req,
    Path(fid): Path<String>,
) -> Response {
    let fsr = match app.store.get_fs(&fid) {
        None => return error(404, "no such filesystem"),
        Some(f) if f.mountpoint.is_none() => return error(404, "not mounted"),
        Some(f) => f,
    };
    blocking(move || {
        host_mounts::unmount_drive(&app, Some(&req), &fsr);
        app.note(Some(&req), "drive.unmounted", None, Some(&fsr), None, None);
        empty(204)
    })
    .await
}

/// The request's `enabled`: true, false or null.
fn webdav_wanted(body: &Value) -> Result<Option<bool>, Response> {
    match body.get("enabled") {
        Some(Value::Null) => Ok(None),
        Some(Value::Bool(b)) => Ok(Some(*b)),
        _ => Err(error(400, "enabled must be true, false or null")),
    }
}

fn webdav_refused(app: &App, req: &Req) -> Option<Response> {
    if !app.webdav {
        return Some(error(409, "this host does not serve WebDAV"));
    }
    app.refused(req, "policy.webdav")
}

fn webdav_words(enabled: Option<bool>, drive: bool) -> String {
    match enabled {
        Some(true) => "on".into(),
        Some(false) => "off".into(),
        None if drive => "to the default".into(),
        None => "to its drive's setting".into(),
    }
}

pub async fn set_drive_webdav(
    State(app): State<Shared>,
    req: Req,
    Path(fid): Path<String>,
    body: Bytes,
) -> Response {
    let Some(mut fsr) = app.store.get_fs(&fid) else {
        return error(404, "no such filesystem");
    };
    if let Some(e) = webdav_refused(&app, &req) {
        return e;
    }
    let enabled = match webdav_wanted(&body_json(&body)) {
        Ok(e) => e,
        Err(e) => return e,
    };
    let was = std::mem::replace(&mut fsr.webdav, enabled);
    app.store.put_fs(&fsr);
    if was != enabled {
        app.note(
            Some(&req),
            "drive.webdav_changed",
            None,
            Some(&fsr),
            Some(webdav_words(enabled, true)),
            None,
        );
    }
    json(200, json!({"id": fid, "webdav": app.drive_webdav(&fsr)}))
}

fn export_name(display: &str) -> String {
    let base = display.replace('\\', "/");
    let mut name = base.rsplit('/').next().unwrap_or("").replace('"', "");
    if name.is_empty() {
        name = "aloelite".into();
    }
    if !name.contains('.') {
        name.push_str(".sqlite");
    }
    name
}

/// PRAGMA wal_checkpoint(TRUNCATE) on a drive's file, on a connection of
/// its own: (frames checkpointed, frames left).
fn checkpoint(path: &str) -> rusqlite::Result<(i64, i64)> {
    let con = rusqlite::Connection::open(path)?;
    con.busy_timeout(std::time::Duration::from_secs(5))?;
    let (busy, log, done): (i64, i64, i64) =
        con.query_row("PRAGMA wal_checkpoint(TRUNCATE)", [], |r| {
            Ok((r.get(0)?, r.get(1)?, r.get(2)?))
        })?;
    let left = if busy == 0 { (log - done).max(0) } else { log };
    Ok((done, left))
}

async fn export_response(path: String, filename: String) -> Response {
    let p = path.clone();
    if let Ok((_, left)) = blocking(move || checkpoint(&p)).await
        && left > 0
    {
        eprintln!("export {path}: the checkpoint left {left} frames in the log");
    }
    let Ok(file) = tokio::fs::File::open(&path).await else {
        return error(404, "the drive's file is missing");
    };
    let size = file.metadata().await.map(|m| m.len()).unwrap_or(0);
    let stream = futures::stream::unfold((file, size), |(mut f, left)| async move {
        if left == 0 {
            return None;
        }
        let mut buf = vec![0u8; STREAM_CHUNK.min(left as usize)];
        match f.read(&mut buf).await {
            Ok(0) | Err(_) => None,
            Ok(n) => {
                buf.truncate(n);
                Some((
                    Ok::<_, std::io::Error>(Bytes::from(buf)),
                    (f, left - n as u64),
                ))
            }
        }
    });
    let mut r = Response::new(Body::from_stream(stream));
    let h = r.headers_mut();
    h.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/octet-stream"),
    );
    h.insert(header::CONTENT_LENGTH, HeaderValue::from(size));
    if let Ok(v) = HeaderValue::from_str(&format!("attachment; filename=\"{filename}\"")) {
        h.insert(header::CONTENT_DISPOSITION, v);
    }
    r
}

pub async fn export_filesystem(
    State(app): State<Shared>,
    req: Req,
    Path(fid): Path<String>,
) -> Response {
    let Some(fsr) = app.store.get_fs(&fid) else {
        return error(404, "no such filesystem");
    };
    if let Some(e) = app.refused(&req, "policy.download_drive") {
        return e;
    }
    let r = export_response(fsr.sqlite_path.clone(), export_name(&fsr.display_name)).await;
    app.note(Some(&req), "drive.downloaded", None, Some(&fsr), None, None);
    r
}

pub async fn import_filesystem(
    State(app): State<Shared>,
    req: Req,
    mut parts: Multipart,
) -> Response {
    if let Some(e) = app.refused(&req, "policy.import_drive") {
        return e;
    }
    if let Some(e) = app.upload_too_large(&req) {
        return e;
    }
    if let Some(e) = app.drive_too_large(req.content_length()) {
        return e;
    }
    let fs_id = new_id();
    let path = app.sqlite_path(&fs_id);
    let mut filename = None;
    loop {
        let field = match parts.next_field().await {
            Ok(Some(f)) => f,
            _ => break,
        };
        if field.name() != Some("file") || field.file_name().is_none_or(str::is_empty) {
            continue;
        }
        filename = field.file_name().map(str::to_owned);
        if let Err(e) = save(field, &path).await {
            let _ = std::fs::remove_file(&path);
            return e;
        }
        break;
    }
    let Some(filename) = filename else {
        return error(400, "multipart field 'file' is required");
    };
    let mut head = [0u8; 16];
    let read = std::fs::File::open(&path).and_then(|mut f| {
        use std::io::Read;
        f.read_exact(&mut head)
    });
    if read.is_err() || &head != SQLITE_MAGIC {
        let _ = std::fs::remove_file(&path);
        return error(400, "not an SQLite file");
    }
    let size = std::fs::metadata(&path).map(|m| m.len()).ok();
    if let Some(e) = app.drive_too_large(size) {
        let _ = std::fs::remove_file(&path);
        return e;
    }
    let p = path.clone();
    // (volume_id, name, enc_mode, created_at) of each volume in the file
    type Row = (String, Option<String>, Option<String>, Option<i64>);
    let rows = blocking(move || -> rusqlite::Result<Vec<Row>> {
        let con = rusqlite::Connection::open(&p)?;
        con.busy_timeout(std::time::Duration::from_secs(5))?;
        let mut stmt = con.prepare(
            "SELECT volume_id, name, enc_mode, created_at FROM volume ORDER BY volume_id",
        )?;
        stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))?
            .collect()
    })
    .await;
    let rows = match rows {
        Ok(r) => r,
        Err(e) => {
            unlink_drive(&path);
            return error(400, format!("not an aloelite filesystem: {e}"));
        }
    };
    let display = {
        let b = filename.replace('\\', "/");
        let leaf = b.rsplit('/').next().unwrap_or("").to_owned();
        if leaf.is_empty() { fs_id.clone() } else { leaf }
    };
    let fsr = FilesystemRecord {
        id: fs_id.clone(),
        display_name: display.clone(),
        sqlite_path: path,
        created_at: crate::state::now(),
        mount_name: None,
        mountpoint: None,
        webdav: None,
    };
    app.store.put_fs(&fsr);
    let mut vols = Vec::new();
    for (volume_id, name, enc_mode, created_at) in rows {
        let name = name
            .filter(|n| !n.is_empty())
            .unwrap_or_else(|| volume_id.chars().take(8).collect());
        let rec = VolumeRecord::new(
            new_id(),
            name,
            fs_id.clone(),
            enc_mode.as_deref() != Some("none"),
            created_at.unwrap_or(0) as f64 / 1e9,
        );
        app.store.put(&rec);
        vols.push(app.volume_item(&req, &rec, None));
    }
    app.note(
        Some(&req),
        "drive.imported",
        None,
        Some(&fsr),
        None,
        Some(json!({"volumes": vols.len()})),
    );
    json(
        201,
        json!({"id": fs_id, "display_name": display, "volumes": vols}),
    )
}

async fn save(mut field: axum::extract::multipart::Field<'_>, path: &str) -> Result<(), Response> {
    let mut out = tokio::fs::File::create(path)
        .await
        .map_err(|e| error(500, format!("cannot write the drive's file: {e}")))?;
    loop {
        match field.chunk().await {
            Ok(Some(chunk)) => out
                .write_all(&chunk)
                .await
                .map_err(|e| error(500, format!("cannot write the drive's file: {e}")))?,
            Ok(None) => break,
            Err(_) => return Err(error(400, "the upload ended before its end")),
        }
    }
    out.flush().await.map_err(|e| error(500, e.to_string()))?;
    Ok(())
}

// ---------------------------------------------------------------------------
// depth: volumes
// ---------------------------------------------------------------------------

pub async fn list_volumes(State(app): State<Shared>, req: Req) -> Response {
    let out = blocking(move || {
        let others: std::collections::HashMap<_, _> = app
            .store
            .list_fs()
            .iter()
            .map(|f| (f.id.clone(), app.others(Some(f))))
            .collect();
        let none = Default::default();
        app.store
            .list()
            .iter()
            .map(|r| app.volume_item(&req, r, Some(others.get(&r.fs_id).unwrap_or(&none))))
            .collect::<Vec<_>>()
    })
    .await;
    json(200, Value::Array(out))
}

pub async fn create_volume(State(app): State<Shared>, req: Req, body: Bytes) -> Response {
    let body = body_json(&body);
    let fs_id = field(&body, "fs_id").as_str().map(str::to_owned);
    if field(&body, "fs_id").is_null()
        && let Some(e) = app.refused(&req, "policy.create_drive")
    {
        return e;
    }
    let w = match volume_wanted(if body.is_object() {
        &body
    } else {
        &Value::Null
    }) {
        Ok(w) => w,
        Err(e) => {
            return if body.is_object() {
                e
            } else {
                error(400, "name is required")
            };
        }
    };
    let chunk = match chunk_size_wanted(&app, &body) {
        Ok(c) => c,
        Err(e) => return e,
    };
    let (new_fs, fs_id, path) = match fs_id {
        None => {
            let id = new_id();
            let p = app.sqlite_path(&id);
            (true, id, p)
        }
        Some(id) => {
            let Some(fsr) = app.store.get_fs(&id) else {
                return error(404, "no such filesystem");
            };
            if app.store.volumes_of(&id).iter().any(|v| v.name == w.name) {
                return error(409, "a volume with that name exists here");
            }
            (false, id, fsr.sqlite_path)
        }
    };
    let made = {
        let (app, path, name, pin) = (app.clone(), path.clone(), w.name.clone(), w.pin.clone());
        blocking(move || -> aloelite_core::Result<bool> {
            let mut db = open_drive(&app, &path)?;
            if registry::resolve_volume_name(&mut db, &name)?.is_some() {
                return Ok(false);
            }
            ops::create_volume(
                &mut db,
                Some(&name),
                chunk as usize,
                pin.as_deref().map(str::as_bytes),
                EncMode::Convergent,
            )?;
            db.close()?;
            Ok(true)
        })
        .await
    };
    match made {
        Ok(true) => {}
        Ok(false) => return error(409, "the drive already holds a volume of that name"),
        Err(e) => {
            if new_fs {
                unlink_drive(&path);
            }
            if registry::is_full(&e) {
                return app.drive_full();
            }
            return error(500, e.to_string());
        }
    }
    let fsr = if new_fs {
        let fsr = FilesystemRecord {
            id: fs_id.clone(),
            display_name: w.name.clone(),
            sqlite_path: path,
            created_at: crate::state::now(),
            mount_name: None,
            mountpoint: None,
            webdav: None,
        };
        app.store.put_fs(&fsr);
        app.note(Some(&req), "drive.created", None, Some(&fsr), None, None);
        fsr
    } else {
        app.store.get_fs(&fs_id).expect("checked above")
    };
    json(201, record_volume(&app, &req, &fsr, &w.name, w.encrypted))
}

pub async fn delete_volume(
    State(app): State<Shared>,
    req: Req,
    Path(vid): Path<String>,
) -> Response {
    let Some(rec) = app.store.get(&vid) else {
        return error(404, "no such volume");
    };
    blocking(move || {
        let rec = end_use(&app, rec);
        let fsr = app.store.get_fs(&rec.fs_id);
        if let Some(path) = fsr.as_ref().map(|f| f.sqlite_path.clone()) {
            let gone = (|| -> aloelite_core::Result<()> {
                let mut db = aloelite_store::file::open(&path).map_err(store_err)?;
                if let Some(volume) = registry::resolve_volume_name(&mut db, &rec.name)? {
                    ops::delete_volume(&mut db, &volume, true)?;
                }
                db.close()
            })();
            if let Err(FsError::Corrupt { .. }) = gone {
                return error(500, "the drive is damaged; the volume was not deleted");
            }
        }
        app.store.delete(&vid);
        app.state.forget_volume(&vid);
        app.note(
            Some(&req),
            "volume.deleted",
            Some(&rec),
            fsr.as_ref(),
            None,
            None,
        );
        empty(204)
    })
    .await
}

pub async fn mount_volume(
    State(app): State<Shared>,
    req: Req,
    Path(vid): Path<String>,
    body: Bytes,
) -> Response {
    let Some(mut rec) = app.store.get(&vid) else {
        return error(404, "no such volume");
    };
    let body = body_json(&body);
    let pin = field(&body, "pin")
        .as_str()
        .filter(|p| !p.is_empty())
        .map(str::to_owned);
    if field(&body, "mode").as_str() != Some(FRONTEND_DIRECT) {
        return mount_on_host(app, req, rec, body, pin).await;
    }
    if truthy(field(&body, "persist")) {
        return error(
            400,
            "persist is not supported for direct sessions (they end with the manager process)",
        );
    }
    if rec.mounted && rec.frontend.as_deref() != Some(FRONTEND_DIRECT) {
        return error(409, "mounted on the host; unmount it first");
    }
    let Some(path) = app.store.sqlite_path_of(&rec) else {
        return error(404, "no such filesystem");
    };
    let principal = app.principal(&req);
    let gated = app.gated(&rec);
    let attached = {
        let (app, rec, principal) = (app.clone(), rec.clone(), principal.clone());
        blocking(move || {
            let pin = pin.as_deref().map(str::as_bytes);
            if gated && app.registry.is_unlocked(&rec.id) {
                app.registry.attach(&rec, pin, &path, principal.as_deref())
            } else {
                app.registry.unlock(&rec, pin, &path, principal.as_deref())
            }
        })
        .await
    };
    let token = match attached {
        Ok(t) => t,
        Err(RegErr::AlreadyMounted) => return error(409, "already mounted"),
        Err(RegErr::NotMounted) => return error(409, "volume is not attached"),
        Err(e @ (RegErr::BadPin | RegErr::EncryptionMismatch(_))) => {
            return error(400, e.to_string());
        }
        Err(e) => return error(500, e.to_string()),
    };
    rec.mounted = true;
    rec.mountpoint = None;
    rec.frontend = Some(FRONTEND_DIRECT.into());
    app.store.put(&rec);
    app.note(Some(&req), "volume.attached", Some(&rec), None, None, None);
    let mut out = json!({"id": vid, "frontend": FRONTEND_DIRECT});
    if gated {
        out["token"] = json!(token);
    }
    let mut r = json(200, out);
    if gated {
        crate::app::set_cookie(&mut r, crate::app::session_cookie(&vid, &token, false));
    }
    r
}

pub async fn unmount_volume(
    State(app): State<Shared>,
    req: Req,
    Path(vid): Path<String>,
) -> Response {
    let Some(mut rec) = app.store.get(&vid) else {
        return error(404, "no such volume");
    };
    let direct = rec.frontend.as_deref() == Some(FRONTEND_DIRECT);
    if !direct {
        if !rec.mounted {
            return error(404, "not mounted");
        }
        return blocking(move || {
            let rec = host_mounts::unmount_volume(&app, &rec);
            app.note(Some(&req), "volume.unmounted", Some(&rec), None, None, None);
            empty(204)
        })
        .await;
    }
    let token = if app.gated(&rec) {
        req.client_token(&vid)
    } else {
        None
    };
    let all = matches!(req.arg("all"), Some("1" | "true"));
    let outcome = {
        let (app, rec) = (app.clone(), rec.clone());
        let csrf_ok = req.csrf_ok();
        blocking(move || match token {
            Some(t) if !all => {
                if !csrf_ok {
                    return Err(error(403, "missing X-Aloelite header"));
                }
                match app.registry.detach(&rec, &t) {
                    Ok(last) => Ok(last),
                    Err(RegErr::NotAuthorized) => Err(error(401, "no session for this client")),
                    Err(_) => Err(error(404, "not mounted")),
                }
            }
            _ => app
                .registry
                .lock(&rec)
                .map(|_| true)
                .map_err(|_| error(404, "not mounted")),
        })
        .await
    };
    match outcome {
        Err(r) => r,
        Ok(false) => {
            app.note(Some(&req), "volume.detached", Some(&rec), None, None, None);
            let mut r = json(200, json!({"locked": false}));
            crate::app::set_cookie(
                &mut r,
                crate::app::expired_cookie(&crate::app::cookie_name(&vid), "/volumes"),
            );
            r
        }
        Ok(true) => {
            rec.mounted = false;
            rec.mountpoint = None;
            rec.frontend = None;
            rec.auto_mount = false;
            app.store.put(&rec);
            app.note(Some(&req), "volume.detached", Some(&rec), None, None, None);
            empty(204)
        }
    }
}

/// POST /volumes/<vid>/mount without mode=direct: the volume mounted on
/// the host, under its drive's directory when the drive is mounted, else
/// at a directory of its own.
async fn mount_on_host(
    app: Shared,
    req: Req,
    rec: VolumeRecord,
    body: Value,
    pin: Option<String>,
) -> Response {
    if rec.mounted && rec.frontend.as_deref() != Some(FRONTEND_DIRECT) {
        return error(409, "already mounted");
    }
    let fsr = app.store.get_fs(&rec.fs_id);
    let mount_name = field(&body, "mount_name")
        .as_str()
        .filter(|n| !n.is_empty())
        .map(str::to_owned);
    let persist = truthy(field(&body, "persist"));
    let (directory, under) = match fsr.as_ref().and_then(|f| f.mountpoint.as_ref().map(|_| f)) {
        Some(drive) => {
            if mount_name.is_some() {
                return error(
                    400,
                    "the drive is mounted; its volumes are mounted under it",
                );
            }
            if persist {
                return error(400, "persist is not supported under a drive's mount");
            }
            (
                host_mounts::volume_dir(&app, &rec),
                drive.mount_name.clone(),
            )
        }
        None => {
            let name = mount_name.clone().unwrap_or_else(|| rec.id.clone());
            if app
                .store
                .list_fs()
                .iter()
                .any(|o| o.mount_name.as_deref() == Some(name.as_str()))
            {
                return error(409, "mount name is taken");
            }
            (name, None)
        }
    };
    if !host_mounts::valid_mount_name(&directory) {
        return error(
            400,
            format!(
                "mount name '{directory}' is not one directory name (letters, digits, '.', '_', \
                 '-'; not starting with '.' or '-')"
            ),
        );
    }
    blocking(move || {
        let mountpoint = match host_mounts::fuse_mount(
            &app,
            Some(&req),
            &rec,
            pin.as_deref(),
            &directory,
            under.as_deref(),
        ) {
            Ok(mp) => mp,
            Err(host_mounts::Refused::BadPin(why)) => return error(400, why),
            Err(host_mounts::Refused::Mount(e)) => {
                return match e {
                    MountErr::AlreadyMounted => error(409, "already mounted"),
                    MountErr::Unavailable(why) => error(503, why),
                    MountErr::Timeout => error(503, "mount readiness check timed out"),
                    MountErr::BadPin => error(400, "wrong PIN"),
                    MountErr::Failed(why) => error(500, why),
                };
            }
        };
        let mp = mountpoint.to_string_lossy().into_owned();
        let mut rec = app.store.get(&rec.id).unwrap_or(rec);
        rec.mounted = true;
        rec.mountpoint = Some(mp.clone());
        rec.frontend = Some(crate::app::FRONTEND_FUSE.into());
        let text = |key: &str| {
            field(&body, key)
                .as_str()
                .filter(|v| !v.is_empty())
                .map(str::to_owned)
        };
        let (pin_env, pin_file) = (text("pin_env"), text("pin_file"));
        if persist {
            if rec.encrypted && pin_env.is_none() && pin_file.is_none() {
                // the mount stands; only the host's remembering it is refused
                app.store.put(&rec);
                return error(
                    400,
                    "persist on an encrypted volume needs pin_env or pin_file",
                );
            }
            rec.auto_mount = true;
            rec.mount_name = mount_name;
            rec.pin_env = pin_env;
            rec.pin_file = pin_file;
        }
        app.store.put(&rec);
        let leaf = match &under {
            Some(drive) => format!("{drive}/{directory}"),
            None => directory.clone(),
        };
        let host_path = app.host_path(&leaf);
        app.note(
            Some(&req),
            "volume.mounted",
            Some(&rec),
            None,
            Some(mp.clone()),
            Some(json!({"host_path": host_path})),
        );
        json(
            200,
            json!({"id": rec.id, "mountpoint": mp, "host_path": host_path}),
        )
    })
    .await
}

pub async fn mount_status(State(app): State<Shared>, Path(vid): Path<String>) -> Response {
    let Some(rec) = app.store.get(&vid) else {
        return error(404, "no such volume");
    };
    let ready = if rec.frontend.as_deref() == Some(FRONTEND_DIRECT) {
        app.registry.is_unlocked(&vid)
    } else {
        rec.mounted
            && rec
                .mountpoint
                .as_deref()
                .is_some_and(|m| app.mounts.is_active(std::path::Path::new(m)))
    };
    json(
        200,
        json!({
            "id": vid,
            "mounted": rec.mounted,
            "mountpoint": rec.mountpoint,
            "frontend": rec.frontend,
            "ready": ready,
        }),
    )
}

pub async fn list_engine_mounts(
    State(app): State<Shared>,
    req: Req,
    Path(vid): Path<String>,
) -> Response {
    let Some(rec) = app.store.get(&vid) else {
        return error(404, "no such volume");
    };
    let include = matches!(req.arg("all"), Some("1" | "true"));
    let Some(path) = app.store.sqlite_path_of(&rec) else {
        return error(404, "no such volume");
    };
    let who = app.registry.principals(&vid);
    let rows = blocking(move || -> aloelite_core::Result<Vec<Value>> {
        let mut db = aloelite_store::file::open(&path).map_err(store_err)?;
        let names: std::collections::HashMap<_, _> = ops::list_volumes(&mut db)?
            .into_iter()
            .map(|v| (v.id, v.name))
            .collect();
        let mounts = ops::list_mounts(&mut db, None, include)?;
        let _ = db.close();
        Ok(mounts
            .into_iter()
            .map(|m| {
                let vname = names
                    .get(&m.volume)
                    .cloned()
                    .flatten()
                    .filter(|n| !n.is_empty())
                    .unwrap_or_else(|| m.volume.0.chars().take(8).collect());
                json!({
                    "id": m.id.0,
                    "volume": m.volume.0,
                    "label": format!("{vname}:{}", m.mount_path.as_deref().filter(|p| !p.is_empty()).unwrap_or("?")),
                    "mount_path": m.mount_path,
                    "state": m.state,
                    "expires_at": m.expires_at,
                    "created_at": m.created_at,
                    "principal": who.get(&m.id.0).cloned().flatten(),
                })
            })
            .collect())
    })
    .await;
    match rows {
        Ok(r) => json(200, Value::Array(r)),
        Err(e) => error(500, e.to_string()),
    }
}

// ---------------------------------------------------------------------------
// depth: a volume itself
// ---------------------------------------------------------------------------

enum Call {
    Missing,
    BadKey,
    NotEncrypted,
    Full,
    Other(String),
}

impl From<FsError> for Call {
    fn from(e: FsError) -> Call {
        match e {
            FsError::NotFound { .. } => Call::Missing,
            FsError::BadKey => Call::BadKey,
            FsError::EncryptionRequired { .. } => Call::NotEncrypted,
            e if registry::is_full(&e) => Call::Full,
            e => Call::Other(e.to_string()),
        }
    }
}

/// fn(db, volume) on the volume itself: on the attached client's
/// connection when there is one, else on a short-lived one.
async fn volume_call<T: Send + 'static>(
    app: &Shared,
    rec: &VolumeRecord,
    f: impl FnOnce(&mut Db, &VolumeId) -> Result<T, Call> + Send + 'static,
) -> Result<T, Response> {
    let (app2, rec2) = (app.clone(), rec.clone());
    let out = blocking(move || -> Result<T, Call> {
        if let Ok(client) = app2.registry.client(&rec2.id, Auth::Shared) {
            let mut c = lock_client(&client);
            let volume = c.volume.clone();
            return f(&mut c.db, &volume);
        }
        let path = app2.store.sqlite_path_of(&rec2).ok_or(Call::Missing)?;
        let mut db = open_drive(&app2, &path).map_err(Call::from)?;
        let volume = registry::resolve_volume_name(&mut db, &rec2.name)?.ok_or(Call::Missing)?;
        let out = f(&mut db, &volume);
        let _ = db.close();
        out
    })
    .await;
    out.map_err(|e| match e {
        Call::Missing => error(404, "the drive holds no volume of this name"),
        Call::BadKey => error(400, "the current PIN is wrong"),
        Call::NotEncrypted => error(400, "this volume is not encrypted, so it has no PIN"),
        Call::Full => app.drive_full(),
        Call::Other(m) => error(500, m),
    })
}

fn info_of(
    app: &App,
    req: &Req,
    rec: &VolumeRecord,
    db: &mut Db,
    volume: &VolumeId,
) -> Result<Value, Call> {
    let info = ops::list_volumes(db)?
        .into_iter()
        .find(|v| &v.id == volume)
        .ok_or(Call::Missing)?;
    let enc: String = db
        .connection()
        .query_row(GET_VOLUME_CRYPTO.sql, &[(":volume", &volume.0)], |r| {
            r.get("enc_mode")
        })
        .map_err(|e| Call::from(FsError::Sqlite(e)))?;
    let fsr = app.store.get_fs(&rec.fs_id);
    Ok(json!({
        "id": rec.id,
        "name": rec.name,
        "drive": {"id": rec.fs_id, "name": fsr.map(|f| f.display_name)},
        "created_at": info.created_at as f64 / 1e9,
        "encryption": enc,
        "chunk_size": db.chunk_size_of(volume)?,
        "retention": info.retention,
        "retention_on_delete": info.retention_on_delete,
        "can_change": app.may(req, "policy.volume_settings"),
    }))
}

pub async fn volume_info(State(app): State<Shared>, req: Req, Path(vid): Path<String>) -> Response {
    let Some(rec) = app.store.get(&vid) else {
        return error(404, "no such volume");
    };
    let (a, r) = (app.clone(), rec.clone());
    match volume_call(&app, &rec, move |db, v| info_of(&a, &req, &r, db, v)).await {
        Ok(v) => json(200, v),
        Err(e) => e,
    }
}

fn whole(v: &Value) -> Option<i64> {
    match v {
        Value::Number(n) => n.as_i64(),
        _ => None,
    }
}

pub async fn change_volume_info(
    State(app): State<Shared>,
    req: Req,
    Path(vid): Path<String>,
    body: Bytes,
) -> Response {
    let Some(rec) = app.store.get(&vid) else {
        return error(404, "no such volume");
    };
    if let Some(e) = app.refused(&req, "policy.volume_settings") {
        return e;
    }
    if let Some(e) = app.change_guard(&req, &rec) {
        return e;
    }
    let body = body_json(&body);
    let Some(map) = body.as_object().filter(|m| !m.is_empty()) else {
        return error(400, "give retention, retention_on_delete or both");
    };
    if let Some(k) = map
        .keys()
        .filter(|k| *k != "retention" && *k != "retention_on_delete")
        .min()
    {
        return error(
            400,
            format!("{k} cannot be changed: only retention and retention_on_delete can"),
        );
    }
    let keep = map.get("retention").cloned();
    let keep = match keep {
        None | Some(Value::Null) => None,
        Some(v) => match whole(&v).filter(|n| *n >= 1) {
            Some(n) => Some(n),
            None => {
                return error(
                    400,
                    "retention must be a number of versions, 1 or more, or null to keep every version",
                );
            }
        },
    };
    let gone = match map.get("retention_on_delete") {
        None => None,
        Some(v) => match whole(v).filter(|n| *n >= -1) {
            Some(n) => Some(n),
            None => {
                return error(
                    400,
                    "retention_on_delete must be -1 (every version), 0 (nothing) or a number of versions",
                );
            }
        },
    };
    let set_keep = map.contains_key("retention");
    let (a, r) = (app.clone(), rec.clone());
    let out = volume_call(&app, &rec, move |db, v| {
        if set_keep {
            ops::set_default_retention(db, v, keep)?;
        }
        if let Some(g) = gone {
            ops::set_retention_on_delete(db, v, g)?;
        }
        info_of(&a, &req, &r, db, v).map(|i| (i, req))
    })
    .await;
    match out {
        Ok((v, req)) => {
            app.note(
                Some(&req),
                "volume.settings_changed",
                Some(&rec),
                None,
                None,
                Some(body.clone()),
            );
            json(200, v)
        }
        Err(e) => e,
    }
}

pub async fn set_volume_webdav(
    State(app): State<Shared>,
    req: Req,
    Path(vid): Path<String>,
    body: Bytes,
) -> Response {
    let Some(mut rec) = app.store.get(&vid) else {
        return error(404, "no such volume");
    };
    if let Some(e) = webdav_refused(&app, &req) {
        return e;
    }
    if let Some(e) = app.change_guard(&req, &rec) {
        return e;
    }
    let enabled = match webdav_wanted(&body_json(&body)) {
        Ok(e) => e,
        Err(e) => return e,
    };
    let was = std::mem::replace(&mut rec.webdav, enabled);
    app.store.put(&rec);
    if was != enabled {
        app.note(
            Some(&req),
            "volume.webdav_changed",
            Some(&rec),
            None,
            Some(webdav_words(enabled, false)),
            None,
        );
    }
    json(200, json!({"id": vid, "webdav": app.volume_webdav(&rec)}))
}

pub async fn prune_volume(
    State(app): State<Shared>,
    req: Req,
    Path(vid): Path<String>,
) -> Response {
    let Some(rec) = app.store.get(&vid) else {
        return error(404, "no such volume");
    };
    if let Some(e) = app.change_guard(&req, &rec) {
        return e;
    }
    let out = volume_call(&app, &rec, |db, v| {
        let before = registry::free_bytes(db);
        let nodes = ops::prune(db, Some(v))?;
        let content = ops::prune_content(db, Some(v))?;
        Ok(json!({
            "entries": nodes.nodes_pruned,
            "versions": content.versions_pruned,
            "chunks": content.chunks_pruned,
            "freed_bytes": (registry::free_bytes(db) - before).max(0),
        }))
    })
    .await;
    match out {
        Ok(v) => {
            app.note(
                Some(&req),
                "volume.pruned",
                Some(&rec),
                None,
                None,
                Some(v.clone()),
            );
            json(200, v)
        }
        Err(e) => e,
    }
}

pub async fn change_volume_pin(
    State(app): State<Shared>,
    req: Req,
    Path(vid): Path<String>,
    body: Bytes,
) -> Response {
    let Some(rec) = app.store.get(&vid) else {
        return error(404, "no such volume");
    };
    if let Some(e) = app.refused(&req, "policy.volume_settings") {
        return e;
    }
    if !rec.encrypted {
        return error(400, "this volume is not encrypted, so it has no PIN");
    }
    let body = body_json(&body);
    let (Some(pin), Some(new_pin)) = (
        field(&body, "pin")
            .as_str()
            .filter(|p| !p.is_empty())
            .map(str::to_owned),
        field(&body, "new_pin")
            .as_str()
            .filter(|p| !p.is_empty())
            .map(str::to_owned),
    ) else {
        return error(400, "pin (the current one) and new_pin are required");
    };
    if rec.auto_mount && (rec.pin_env.is_some() || rec.pin_file.is_some()) {
        return error(
            409,
            "the host mounts this volume at start with a PIN it holds (pin_env or pin_file): \
             unmount it first, then change the PIN and the host's copy",
        );
    }
    let out = volume_call(&app, &rec, move |db, v| {
        ops::change_pin(db, v, pin.as_bytes(), new_pin.as_bytes()).map_err(Call::from)
    })
    .await;
    match out {
        Ok(()) => {
            app.note(
                Some(&req),
                "volume.pin_changed",
                Some(&rec),
                None,
                None,
                None,
            );
            empty(204)
        }
        Err(e) => e,
    }
}

pub async fn stat_volume(State(app): State<Shared>, Path(vid): Path<String>) -> Response {
    let Some(rec) = app.store.get(&vid) else {
        return error(404, "no such volume");
    };
    let path = app.store.sqlite_path_of(&rec).unwrap_or_default();
    let meta = match std::fs::metadata(&path) {
        Ok(m) => m,
        Err(e) => return error(500, format!("cannot stat backing file: {e}")),
    };
    let mtime = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map_or(0.0, |d| d.as_secs_f64());
    json(
        200,
        json!({
            "id": vid,
            "name": rec.name,
            "size_bytes": meta.len(),
            "mtime": mtime,
            "mounted": rec.mounted,
        }),
    )
}

pub async fn checkpoint_volume(
    State(app): State<Shared>,
    req: Req,
    Path(vid): Path<String>,
) -> Response {
    let Some(rec) = app.store.get(&vid) else {
        return error(404, "no such volume");
    };
    if let Some(e) = app.client_guard(&req, &rec) {
        return e;
    }
    let path = app.store.sqlite_path_of(&rec).unwrap_or_default();
    match blocking(move || checkpoint(&path)).await {
        Ok((done, left)) => json(
            200,
            json!({"id": vid, "wal_frames_checkpointed": done, "wal_frames_remaining": left}),
        ),
        Err(e) => error(500, e.to_string()),
    }
}

pub async fn export_volume(
    State(app): State<Shared>,
    req: Req,
    Path(vid): Path<String>,
) -> Response {
    let Some(rec) = app.store.get(&vid) else {
        return error(404, "no such volume");
    };
    if let Some(e) = app.refused(&req, "policy.download_drive") {
        return e;
    }
    if let Some(e) = app.client_guard(&req, &rec) {
        return e;
    }
    let Some(fsr) = app.store.get_fs(&rec.fs_id) else {
        return error(404, "no such volume");
    };
    let r = export_response(fsr.sqlite_path.clone(), export_name(&fsr.display_name)).await;
    app.note(Some(&req), "drive.downloaded", None, Some(&fsr), None, None);
    r
}
