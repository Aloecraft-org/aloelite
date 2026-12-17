//! The files inside an attached volume: list a folder, download a file
//! (whole, one byte range, or inline for a preview), upload into a folder,
//! make a folder, move or copy, delete. Every call goes through the
//! client's own engine mount, so a path cannot leave the volume. A volume
//! mounted on the host is served through its mountpoint instead
//! (mounted_files.rs).
//!
//! Entry points (routes.rs maps the paths):
//!   list, download, upload, mkdir, remove, transfer
//!   etag(info), byte_range(header, size), if_range_holds(raw, tag)
//!
//! Configurable values:
//!   STREAM_CHUNK   bytes per piece of a download or an upload
//!   TEXT_EXTS      extensions an inline download serves as text/plain
//!
//! Fan-out: Failure, the closed set of ways a files call ends early, and
//! the one place each becomes an answer (`answer`).

use std::sync::{Arc, Mutex};

use axum::body::{Body, Bytes};
use axum::extract::{Multipart, Path, State};
use axum::http::{HeaderValue, StatusCode, header};
use axum::response::Response;
use serde_json::{Value, json};

use aloelite_core::records::NodeInfo;
use aloelite_core::types::{NodeType, WriteMode};
use aloelite_core::{FsError, ops};

use crate::app::{
    App, FRONTEND_DIRECT, Req, Shared, blocking, body_json, empty, error, field, json,
};
use crate::mounted_files;
use crate::registry::{self, Auth, Client, RegErr, lock_client};
use crate::state::norm_path;
use crate::store::VolumeRecord;

pub const STREAM_CHUNK: usize = 1 << 20;

pub const TEXT_EXTS: &[&str] = &[
    "txt",
    "text",
    "md",
    "markdown",
    "rst",
    "log",
    "out",
    "err",
    "json",
    "jsonl",
    "ndjson",
    "csv",
    "tsv",
    "yaml",
    "yml",
    "toml",
    "ini",
    "cfg",
    "conf",
    "config",
    "env",
    "properties",
    "xml",
    "plist",
    "py",
    "pyi",
    "js",
    "mjs",
    "cjs",
    "ts",
    "tsx",
    "jsx",
    "css",
    "scss",
    "sass",
    "less",
    "sh",
    "bash",
    "zsh",
    "fish",
    "ps1",
    "bat",
    "rs",
    "go",
    "c",
    "h",
    "cc",
    "cpp",
    "hpp",
    "cs",
    "java",
    "kt",
    "kts",
    "swift",
    "rb",
    "php",
    "pl",
    "pm",
    "lua",
    "r",
    "jl",
    "sql",
    "graphql",
    "proto",
    "tf",
    "hcl",
    "diff",
    "patch",
    "srt",
    "vtt",
    "sub",
    "gitignore",
    "gitattributes",
    "dockerignore",
    "editorconfig",
];

/// How a files call ends early.
pub enum Failure {
    Engine(FsError),
    Reg(RegErr),
    Csrf,
    Answer(Response),
}

impl From<FsError> for Failure {
    fn from(e: FsError) -> Self {
        Failure::Engine(e)
    }
}

// ---------------------------------------------------------------------------
// depth: reaching the client's mount
// ---------------------------------------------------------------------------

fn answer(app: &App, rec: &VolumeRecord, f: Failure) -> Response {
    match f {
        Failure::Answer(r) => r,
        Failure::Csrf => error(403, "missing X-Aloelite header"),
        Failure::Reg(RegErr::NotAuthorized) => {
            error(401, "attach required (no session for this client)")
        }
        Failure::Reg(_) => error(409, "volume is not attached"),
        Failure::Engine(e) => match e {
            FsError::MountInvalid { .. } => error(401, "session expired; attach again"),
            FsError::NotFound { .. } => error(404, "not found"),
            FsError::ContainerExists { .. } | FsError::AlreadyExists { .. } => {
                error(409, "already exists")
            }
            FsError::NotAContainer { .. } => error(404, "not a directory"),
            FsError::NotAnEntry { .. } => error(404, "not a file"),
            FsError::LockHeld { .. } => error(423, "file is locked by another writer"),
            e if registry::is_full(&e) => {
                reclaim(app, rec);
                app.drive_full()
            }
            e => error(500, format!("{}: {e}", e.code().unwrap_or("internal"))),
        },
    }
}

/// After a write the drive had no room for: prune what it stored.
fn reclaim(app: &App, rec: &VolumeRecord) {
    if let Ok(c) = app.registry.client(&rec.id, Auth::Shared) {
        let mut c = lock_client(&c);
        let Client { db, volume, .. } = &mut *c;
        let _ = ops::prune_content(db, Some(volume));
    }
}

/// The client this request may use.
fn client_for(app: &App, req: &Req, rec: &VolumeRecord) -> Result<Arc<Mutex<Client>>, Failure> {
    if !app.gated(rec) {
        return app
            .registry
            .client(&rec.id, Auth::Shared)
            .map_err(Failure::Reg);
    }
    if !req.csrf_ok() {
        return Err(Failure::Csrf);
    }
    let token = req.client_token(&rec.id);
    app.registry
        .client(&rec.id, Auth::Token(token.as_deref()))
        .map_err(Failure::Reg)
}

/// The record of an attached volume, or the answer for one that is not.
fn attached(app: &App, vid: &str) -> Result<VolumeRecord, Response> {
    let rec = app
        .store
        .get(vid)
        .ok_or_else(|| error(404, "no such volume"))?;
    if rec.frontend.as_deref() != Some(FRONTEND_DIRECT) {
        return Err(error(409, "volume is not mounted"));
    }
    Ok(rec)
}

/// Run `f` on the client's connection and mount, off the async threads.
async fn with_client<T: Send + 'static>(
    app: &Shared,
    req: &Req,
    rec: &VolumeRecord,
    f: impl FnOnce(&mut Client) -> Result<T, Failure> + Send + 'static,
) -> Result<T, Response> {
    let client = match client_for(app, req, rec) {
        Ok(c) => c,
        Err(e) => return Err(answer(app, rec, e)),
    };
    let out = blocking(move || {
        let mut c = lock_client(&client);
        f(&mut c)
    })
    .await;
    out.map_err(|e| answer(app, rec, e))
}

fn req_path(req: &Req) -> String {
    req.arg("path")
        .filter(|p| !p.is_empty())
        .unwrap_or("/")
        .to_owned()
}

// ---------------------------------------------------------------------------
// depth: the routes
// ---------------------------------------------------------------------------

pub async fn list(State(app): State<Shared>, req: Req, Path(vid): Path<String>) -> Response {
    if let Some(root) = mounted_files::root_of(&app, &vid) {
        return mounted_files::list(root, &req).await;
    }
    let rec = match attached(&app, &vid) {
        Ok(r) => r,
        Err(e) => return e,
    };
    let path = req_path(&req);
    let out = with_client(&app, &req, &rec, move |c| {
        let mut out = Vec::new();
        for e in ops::list(&mut c.db, &c.mount, &path)? {
            if !e.visible {
                continue;
            }
            let st = ops::stat_by_id(&mut c.db, &c.mount, &e.node)?;
            let dir = e.kind == NodeType::Container;
            out.push(json!({
                "name": e.name,
                "type": if dir { "dir" } else { "file" },
                "size": if dir { 0 } else { st.size.unwrap_or(0) },
                "mtime": st.modified_at as f64 / 1e9,
            }));
        }
        Ok(out)
    })
    .await;
    match out {
        Ok(v) => json(200, Value::Array(v)),
        Err(e) => e,
    }
}

/// The strong validator for an entry: its committed version.
pub fn etag(info: &NodeInfo) -> String {
    match info.version {
        Some(v) => format!("\"{}-{v}\"", info.id.0),
        None => format!("W/\"{}-{}\"", info.id.0, info.modified_at),
    }
}

/// One byte range as inclusive (first, last); None for the whole entity;
/// Err(()) for a range outside it (416).
pub fn byte_range(header: Option<&str>, size: u64) -> Result<Option<(u64, u64)>, ()> {
    let Some(h) = header else { return Ok(None) };
    let Some(spec) = h.trim().strip_prefix("bytes=") else {
        return Ok(None);
    };
    let Some((first, last)) = spec.split_once('-') else {
        return Ok(None);
    };
    let digits = |s: &str| s.bytes().all(|b| b.is_ascii_digit());
    if !digits(first) || !digits(last) || (first.is_empty() && last.is_empty()) {
        return Ok(None);
    }
    if first.is_empty() {
        let n: u64 = last.parse().map_err(|_| ())?;
        if n == 0 || size == 0 {
            return Err(());
        }
        return Ok(Some((size.saturating_sub(n), size - 1)));
    }
    let start: u64 = first.parse().map_err(|_| ())?;
    let end: u64 = if last.is_empty() {
        size.saturating_sub(1)
    } else {
        last.parse().map_err(|_| ())?
    };
    if start >= size || start > end {
        return Err(());
    }
    Ok(Some((start, end.min(size - 1))))
}

/// Whether a Range may still be honoured: If-Range must match the current
/// entity tag, strongly. The date form is never honoured.
pub fn if_range_holds(raw: Option<&str>, current: &str) -> bool {
    let Some(raw) = raw.filter(|r| !r.is_empty()) else {
        return true;
    };
    let raw = raw.trim();
    if raw == "*" || raw.starts_with("W/") || current.starts_with("W/") {
        return false;
    }
    raw.split(',').map(str::trim).any(|t| t == current)
}

/// The Content-Type of an inline (preview) download of `name`.
pub fn inline_type(name: &str) -> String {
    let base = name.to_lowercase();
    let has_ext = base.get(1..).is_some_and(|b| b.contains('.'));
    if !has_ext {
        return "text/plain; charset=utf-8".into();
    }
    let ext = base.rsplit('.').next().unwrap_or("");
    if TEXT_EXTS.contains(&ext) {
        return "text/plain; charset=utf-8".into();
    }
    let m = mime_guess::from_ext(ext)
        .first_raw()
        .unwrap_or("application/octet-stream")
        .to_owned();
    if m.starts_with("text/") {
        format!("{m}; charset=utf-8")
    } else {
        m
    }
}

struct Head {
    status: u16,
    headers: Vec<(header::HeaderName, String)>,
}

pub async fn download(State(app): State<Shared>, req: Req, Path(vid): Path<String>) -> Response {
    if let Some(root) = mounted_files::root_of(&app, &vid) {
        return mounted_files::download(root, &req).await;
    }
    let rec = match attached(&app, &vid) {
        Ok(r) => r,
        Err(e) => return e,
    };
    let client = match client_for(&app, &req, &rec) {
        Ok(c) => c,
        Err(e) => return answer(&app, &rec, e),
    };
    let path = req_path(&req);
    let range = req.header("range").map(str::to_owned);
    let if_range = req.header("if-range").map(str::to_owned);
    let inline = matches!(req.arg("inline"), Some("1" | "true"));
    let name = path
        .trim_end_matches('/')
        .rsplit('/')
        .next()
        .filter(|n| !n.is_empty())
        .unwrap_or(&vid)
        .to_owned();
    let (head_tx, head_rx) = tokio::sync::oneshot::channel::<Result<Head, Failure>>();
    let (tx, mut rx) = tokio::sync::mpsc::channel::<Bytes>(2);
    // The client's lock is held for the whole transfer: size, validator
    // and bytes are of one version.
    tokio::task::spawn_blocking(move || {
        let mut guard = lock_client(&client);
        let c = &mut *guard;
        let started = (|| -> Result<(Head, aloelite_core::Descriptor, u64), Failure> {
            let info = ops::stat(&mut c.db, &c.mount, &path)?;
            if info.kind == NodeType::Container {
                return Err(FsError::NotAnEntry { node: info.id.0 }.into());
            }
            let size = info.size.unwrap_or(0).max(0) as u64;
            let tag = etag(&info);
            let mut rng = match byte_range(range.as_deref(), size) {
                Ok(r) => r,
                Err(()) => {
                    let mut r = error(416, "unsatisfiable range");
                    if let Ok(v) = HeaderValue::from_str(&format!("bytes */{size}")) {
                        r.headers_mut().insert(header::CONTENT_RANGE, v);
                    }
                    return Err(Failure::Answer(r));
                }
            };
            if rng.is_some() && !if_range_holds(if_range.as_deref(), &tag) {
                rng = None;
            }
            let mut d = ops::open_read(&mut c.db, &c.mount, &path)?;
            let (start, end) = rng.unwrap_or((0, size.saturating_sub(1)));
            let length = if size == 0 { 0 } else { end - start + 1 };
            if start > 0 {
                d.seek(&mut c.db, start as i64, aloelite_core::types::Whence::Set)?;
            }
            let ctype = if inline {
                inline_type(&name)
            } else {
                "application/octet-stream".into()
            };
            let disp = if inline { "inline" } else { "attachment" };
            let mut headers = vec![
                (header::CONTENT_TYPE, ctype),
                (header::CONTENT_LENGTH, length.to_string()),
                (
                    header::CONTENT_DISPOSITION,
                    format!("{disp}; filename=\"{name}\""),
                ),
                (header::ACCEPT_RANGES, "bytes".into()),
                (header::ETAG, tag),
                (header::CACHE_CONTROL, "no-store".into()),
            ];
            if rng.is_some() {
                headers.push((header::CONTENT_RANGE, format!("bytes {start}-{end}/{size}")));
            }
            Ok((
                Head {
                    status: if rng.is_some() { 206 } else { 200 },
                    headers,
                },
                d,
                length,
            ))
        })();
        let (head, mut d, mut left) = match started {
            Ok(s) => s,
            Err(e) => {
                let _ = head_tx.send(Err(e));
                return;
            }
        };
        if head_tx.send(Ok(head)).is_err() {
            let _ = d.close(&mut c.db);
            return;
        }
        while left > 0 {
            let want = (left as usize).min(STREAM_CHUNK);
            match d.read(&mut c.db, Some(want)) {
                Ok(chunk) if !chunk.is_empty() => {
                    left -= chunk.len() as u64;
                    if tx.blocking_send(Bytes::from(chunk)).is_err() {
                        break;
                    }
                }
                _ => break,
            }
        }
        let _ = d.close(&mut c.db);
    });
    let head = match head_rx.await {
        Ok(Ok(h)) => h,
        Ok(Err(e)) => return answer(&app, &rec, e),
        Err(_) => return error(500, "the download stopped"),
    };
    let stream = futures::stream::poll_fn(move |cx| {
        rx.poll_recv(cx).map(|o| o.map(Ok::<_, std::io::Error>))
    });
    let mut r = Response::new(Body::from_stream(stream));
    *r.status_mut() = StatusCode::from_u16(head.status).unwrap_or(StatusCode::OK);
    for (k, v) in head.headers {
        if let Ok(v) = HeaderValue::from_str(&v) {
            r.headers_mut().insert(k, v);
        }
    }
    r
}

/// POST /volumes/<vid>/files/upload: every `file` field of the form is one
/// file, stored into `?path=` in the order sent. Each is committed when its
/// last byte arrives, so a request cut short keeps the files before the one
/// it was cut in. One event names how many were stored.
pub async fn upload(
    State(app): State<Shared>,
    req: Req,
    Path(vid): Path<String>,
    parts: Result<Multipart, axum::extract::multipart::MultipartRejection>,
) -> Response {
    if let Some(e) = app.upload_too_large(&req) {
        return e;
    }
    let fuse_root = mounted_files::root_of(&app, &vid);
    let rec = match fuse_root {
        Some(_) => None,
        None => match attached(&app, &vid) {
            Ok(r) => Some(r),
            Err(e) => return e,
        },
    };
    let Ok(mut parts) = parts else {
        return error(400, "multipart field 'file' is required");
    };
    let mut stored: Vec<String> = Vec::new();
    let stopped = loop {
        let file = match parts.next_field().await {
            Ok(Some(f)) => f,
            Ok(None) => break None,
            Err(_) => break Some(error(400, "the upload ended before its end")),
        };
        let raw = match file.file_name() {
            Some(n) if file.name() == Some("file") && !n.is_empty() => n.to_owned(),
            _ => continue,
        };
        let Some(name) = upload_name(&raw) else {
            break Some(error(400, "bad filename"));
        };
        let done = match (&rec, &fuse_root) {
            (Some(rec), _) => upload_one(&app, &req, rec, &name, file).await,
            (None, Some(root)) => mounted_files::upload(root.clone(), &req, &name, file).await,
            (None, None) => unreachable!("one of the two"),
        };
        if let Err(e) = done {
            break Some(e);
        }
        stored.push(name);
    };
    if !stored.is_empty() {
        let owned = rec.clone().or_else(|| app.store.get(&vid));
        let n = stored.len();
        app.note(
            Some(&req),
            "volume.files_uploaded",
            owned.as_ref(),
            None,
            Some(if n == 1 {
                "1 file".into()
            } else {
                format!("{n} files")
            }),
            Some(json!({"path": req_path(&req), "files": n})),
        );
    }
    match stopped {
        Some(e) => {
            // the page's toast is gone in seconds; the host keeps a line
            eprintln!(
                "upload into volume {vid} stopped ({}) after {} stored file(s)",
                e.status(),
                stored.len()
            );
            e
        }
        None if stored.is_empty() => error(400, "multipart field 'file' is required"),
        None => json(201, json!({"name": stored[0], "names": stored})),
    }
}

/// The name an uploaded file is stored under: the last part of the name the
/// client sent. None for a name that is not one.
fn upload_name(raw: &str) -> Option<String> {
    let raw = raw.replace('\\', "/");
    let name = raw.rsplit('/').next().unwrap_or("");
    (!name.is_empty() && name != "." && name != "..").then(|| name.to_owned())
}

/// One file of an upload, written through the client's mount. An upload cut
/// short commits nothing of the file, and what it staged is given back.
async fn upload_one(
    app: &App,
    req: &Req,
    rec: &VolumeRecord,
    name: &str,
    mut file: axum::extract::multipart::Field<'_>,
) -> Result<(), Response> {
    let dst = format!("{}/{name}", req_path(req).trim_end_matches('/'));
    let client = client_for(app, req, rec).map_err(|e| answer(app, rec, e))?;
    // Err(()) tells the writer the upload was cut short: nothing commits
    let (tx, mut rx) = tokio::sync::mpsc::channel::<Result<Bytes, ()>>(2);
    let writer = tokio::task::spawn_blocking(move || -> Result<(), Failure> {
        let mut guard = lock_client(&client);
        let c = &mut *guard;
        let is_new = !ops::exists(&mut c.db, &c.mount, &dst)?;
        let mut d = ops::open_write(&mut c.db, &c.mount, &dst, WriteMode::Truncate, None)?;
        let wrote = (|| -> Result<(), FsError> {
            while let Some(item) = rx.blocking_recv() {
                match item {
                    Ok(chunk) => d.write(&mut c.db, &chunk)?,
                    Err(()) => return Err(FsError::usage("the upload ended before its end")),
                };
            }
            d.close(&mut c.db)
        })();
        if let Err(e) = wrote {
            let _ = d.abort(&mut c.db);
            if is_new {
                let _ = ops::purge(&mut c.db, &c.mount, &dst);
            }
            return Err(e.into());
        }
        Ok(())
    });
    let mut cut = false;
    loop {
        match file.chunk().await {
            Ok(Some(chunk)) => {
                if tx.send(Ok(chunk)).await.is_err() {
                    break; // the writer stopped: its answer says why
                }
            }
            Ok(None) => break,
            Err(_) => {
                cut = true;
                break;
            }
        }
    }
    if cut {
        // an aborted upload must not commit what arrived of it, and the
        // chunks it staged would hold their space until the next prune
        let _ = tx.send(Err(())).await;
        drop(tx);
        let _ = writer.await;
        reclaim(app, rec);
        return Err(error(400, "the upload ended before its end"));
    }
    drop(tx);
    match writer.await {
        Ok(Ok(())) => Ok(()),
        Ok(Err(e)) => Err(answer(app, rec, e)),
        Err(_) => Err(error(500, "the upload stopped")),
    }
}

pub async fn mkdir(State(app): State<Shared>, req: Req, Path(vid): Path<String>) -> Response {
    if let Some(root) = mounted_files::root_of(&app, &vid) {
        return mounted_files::mkdir(root, &req).await;
    }
    let rec = match attached(&app, &vid) {
        Ok(r) => r,
        Err(e) => return e,
    };
    let path = req_path(&req);
    if path == "/" {
        return error(400, "path is required");
    }
    let p = path.clone();
    let out = with_client(&app, &req, &rec, move |c| {
        // a visible node at the path is refused; missing parents are made
        if ops::exists(&mut c.db, &c.mount, &p)? {
            return Err(FsError::ContainerExists { name: p }.into());
        }
        let segs: Vec<&str> = p.split('/').filter(|s| !s.is_empty()).collect();
        for i in 1..segs.len() {
            let parent = format!("/{}", segs[..i].join("/"));
            if !ops::exists(&mut c.db, &c.mount, &parent)? {
                ops::create_container(&mut c.db, &c.mount, &parent, Default::default())?;
            }
        }
        ops::create_container(&mut c.db, &c.mount, &p, Default::default())?;
        Ok(())
    })
    .await;
    match out {
        Ok(()) => json(201, json!({"path": path})),
        Err(e) => e,
    }
}

pub async fn remove(State(app): State<Shared>, req: Req, Path(vid): Path<String>) -> Response {
    if let Some(root) = mounted_files::root_of(&app, &vid) {
        return mounted_files::remove(root, &req).await;
    }
    let rec = match attached(&app, &vid) {
        Ok(r) => r,
        Err(e) => return e,
    };
    let path = req_path(&req);
    if path == "/" {
        return error(400, "refusing to delete the volume root");
    }
    let p = path.clone();
    let out = with_client(&app, &req, &rec, move |c| {
        if ops::stat(&mut c.db, &c.mount, &p)?.kind == NodeType::Container {
            ops::remove_recursive(&mut c.db, &c.mount, &p)?;
        } else {
            ops::remove(&mut c.db, &c.mount, &p)?;
        }
        Ok(())
    })
    .await;
    match out {
        Ok(()) => {
            if let Some(p) = norm_path(Some(&path)) {
                app.state.forget_path(&vid, &p);
            }
            empty(204)
        }
        Err(e) => e,
    }
}

pub async fn transfer(
    State(app): State<Shared>,
    req: Req,
    Path(vid): Path<String>,
    body: Bytes,
) -> Response {
    let body = body_json(&body);
    let (op, src, dst) = (
        field(&body, "op").as_str().unwrap_or("").to_owned(),
        field(&body, "src").as_str().unwrap_or("").to_owned(),
        field(&body, "dst").as_str().unwrap_or("").to_owned(),
    );
    if !matches!(op.as_str(), "move" | "copy") || src.is_empty() || dst.is_empty() || dst == "/" {
        return error(400, "op (move|copy), src, dst are required");
    }
    let Some(rec) = app.store.get(&vid) else {
        return error(404, "no such volume");
    };
    if let Some(root) = mounted_files::root_of(&app, &vid) {
        return mounted_files::transfer(root, op, src, dst).await;
    }
    if rec.frontend.as_deref() != Some(FRONTEND_DIRECT) {
        return error(409, "volume is not mounted");
    }
    let (s, d, o) = (src.clone(), dst.clone(), op.clone());
    let out = with_client(&app, &req, &rec, move |c| {
        ops::stat(&mut c.db, &c.mount, &s)?;
        if ops::exists(&mut c.db, &c.mount, &d)? {
            return Err(Failure::Answer(error(409, "destination exists")));
        }
        if o == "copy" {
            ops::copy(&mut c.db, &c.mount, &s, &d)?;
        } else {
            ops::move_(&mut c.db, &c.mount, &s, &d, false)?;
        }
        Ok(())
    })
    .await;
    match out {
        Ok(()) => {
            if op == "move"
                && let (Some(s), Some(d)) = (norm_path(Some(&src)), norm_path(Some(&dst)))
            {
                app.state.moved(&vid, &s, &d);
            }
            json(200, json!({"src": src, "dst": dst}))
        }
        Err(e) => e,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ranges_as_the_reference_reads_them() {
        assert_eq!(byte_range(Some("bytes=2-5"), 10), Ok(Some((2, 5))));
        assert_eq!(byte_range(Some("bytes=7-"), 10), Ok(Some((7, 9))));
        assert_eq!(byte_range(Some("bytes=-3"), 10), Ok(Some((7, 9))));
        assert_eq!(byte_range(Some("bytes=8-100"), 10), Ok(Some((8, 9))));
        assert_eq!(byte_range(Some("bytes=10-"), 10), Err(()));
        assert_eq!(byte_range(Some("bytes=0-1,3-4"), 10), Ok(None));
        assert_eq!(byte_range(Some("lines=1-2"), 10), Ok(None));
        assert_eq!(byte_range(Some("bytes=-0"), 10), Err(()));
    }

    #[test]
    fn inline_types_as_the_reference_gives_them() {
        assert!(inline_type("notes.md").starts_with("text/plain"));
        assert!(inline_type("Makefile").starts_with("text/plain"));
        assert!(inline_type(".bashrc").starts_with("text/plain"));
        assert_eq!(inline_type("a.png"), "image/png");
        assert_eq!(inline_type("x.unknownext"), "application/octet-stream");
    }
}
