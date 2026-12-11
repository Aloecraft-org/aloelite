//! The WebDAV frontend (RFC 4918, compliance class 2): the port of
//! `manager/dav.py`. It reaches a volume through the same held sessions
//! as the page, so a WebDAV mount needs no kernel mount and no root.
//!
//! URL space: /dav/<volume id or name>/<path>, one collection per volume.
//! The host's switch (--webdav) is the gate; under it a volume is served
//! when its own setting, else its drive's, turns WebDAV on. A volume not
//! served is not there (404). A volume mounted on the host is not served
//! while it is (409): the host mount is its frontend.
//!
//! Credentials are Basic, never a cookie, so the page's header check has
//! nothing to defend here. An encrypted volume's password is its PIN
//! (any username): proving it attaches the volume, and a salted hash of it
//! is kept against the session it opened, so the KDF runs once per PIN. A
//! plain volume needs a drive manager user's pair once sign-in is on.
//!
//! Locks: davlock.rs holds them; one on a file also takes an engine lock,
//! which keeps the host's other frontends out while it is held.
//!
//! Entry points:
//!   serve(app, request)   every method on /dav/{*rest}
//!   Dav::new()            the PIN cache and the locks, one per server
//!
//! Configurable values:
//!   COMPLIANCE       the DAV classes OPTIONS answers
//!   MAX_XML_BODY     the largest PROPFIND, PROPPATCH or LOCK body read
//!   MAX_DEAD_PROPS   bytes of dead properties one node may hold
//!   DEAD_PREFIX      the metadata keys dead properties take
//!   LIVE             the properties the server computes
//!
//! Fan-out: METHODS, and `dispatch`, the one match from a method to its
//! handler: OPTIONS, PROPFIND, PROPPATCH, GET, HEAD, PUT, MKCOL, DELETE,
//! COPY, MOVE, LOCK, UNLOCK.

use std::collections::{BTreeMap, HashMap};
use std::sync::{Arc, Mutex};
use std::time::{Duration, UNIX_EPOCH};

use axum::body::{Body, Bytes};
use axum::extract::{Request, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode};
use axum::response::Response;
use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use futures::StreamExt;
use percent_encoding::{AsciiSet, NON_ALPHANUMERIC, percent_decode_str, utf8_percent_encode};
use sha2::{Digest, Sha256};

use aloelite_core::records::NodeInfo;
use aloelite_core::types::{LockId, NodeType, WriteMode};
use aloelite_core::{FsError, ops};

use crate::app::{App, FRONTEND_DIRECT, FRONTEND_FUSE, Shared, blocking};
use crate::davlock::{DavLock, Locks, MAX_TIMEOUT, submitted_tokens};
use crate::files::{STREAM_CHUNK, byte_range, etag, if_range_holds};
use crate::registry::{self, Auth, Client, RegErr, lock_client};
use crate::store::{self, VolumeRecord};
use crate::users::UserError;

pub const COMPLIANCE: &str = "1, 2";
pub const METHODS: &[&str] = &[
    "OPTIONS",
    "LOCK",
    "UNLOCK",
    "HEAD",
    "GET",
    "PUT",
    "DELETE",
    "MKCOL",
    "COPY",
    "MOVE",
    "PROPFIND",
    "PROPPATCH",
];
pub const MAX_XML_BODY: usize = 1 << 20;
pub const MAX_DEAD_PROPS: usize = 64 << 10;
pub const DEAD_PREFIX: &str = "dav:";
pub const LIVE: &[&str] = &[
    "creationdate",
    "displayname",
    "getcontentlength",
    "getcontenttype",
    "getetag",
    "getlastmodified",
    "lockdiscovery",
    "resourcetype",
    "supportedlock",
];

const DAV_NS: &str = "DAV:";
const PREFIX: &str = "/dav";
/// What a path segment or a namespace keeps unescaped: Python's
/// `quote(s, safe="")`.
const SEGMENT: &AsciiSet = &NON_ALPHANUMERIC
    .remove(b'-')
    .remove(b'_')
    .remove(b'.')
    .remove(b'~');

/// A salted hash of a PIN, and the session token proving it opened.
type Remembered = ([u8; 32], String);

/// The PIN cache and the locks.
pub struct Dav {
    pub locks: Locks,
    salt: [u8; 32],
    /// volume id -> (salted hash of a PIN, the session token it opened)
    pins: Mutex<HashMap<String, Vec<Remembered>>>,
}

impl Dav {
    pub fn new() -> Dav {
        let mut salt = [0u8; 32];
        getrandom::getrandom(&mut salt).expect("the system's random source");
        Dav {
            locks: Locks::default(),
            salt,
            pins: Mutex::new(HashMap::new()),
        }
    }

    fn pin_hash(&self, pin: &[u8]) -> [u8; 32] {
        let mut h = Sha256::new();
        h.update(self.salt);
        h.update(pin);
        h.finalize().into()
    }

    fn pins(&self) -> std::sync::MutexGuard<'_, HashMap<String, Vec<Remembered>>> {
        self.pins.lock().unwrap_or_else(|p| p.into_inner())
    }

    fn cached(&self, vid: &str, pin: &[u8]) -> Option<String> {
        let want = self.pin_hash(pin);
        let pins = self.pins();
        let mut hit = None;
        for (digest, token) in pins.get(vid).into_iter().flatten() {
            if constant_eq(digest, &want) {
                hit = Some(token.clone());
            }
        }
        hit
    }

    fn remember(&self, vid: &str, pin: &[u8], token: String) {
        let digest = self.pin_hash(pin);
        let mut pins = self.pins();
        let entries = pins.entry(vid.to_owned()).or_default();
        entries.retain(|(d, _)| !constant_eq(d, &digest));
        entries.push((digest, token));
    }

    fn forget(&self, vid: &str) {
        self.pins().remove(vid);
    }
}

impl Default for Dav {
    fn default() -> Self {
        Dav::new()
    }
}

/// A WebDAV answer that is not a success: a status and a sentence, or a
/// DAV:error precondition element.
struct Fault {
    status: u16,
    message: String,
    precondition: Option<&'static str>,
    headers: Vec<(&'static str, String)>,
    /// the drive had no room: what the write stored is given back
    full: bool,
}

fn fault(status: u16, message: impl Into<String>) -> Fault {
    Fault {
        status,
        message: message.into(),
        precondition: None,
        headers: Vec::new(),
        full: false,
    }
}

impl From<FsError> for Fault {
    fn from(e: FsError) -> Self {
        translate(e)
    }
}

type Done<T> = Result<T, Fault>;

/// What a handler reads of the request.
struct Ctx {
    method: String,
    headers: HeaderMap,
    rec: VolumeRecord,
    path: String,
}

impl Ctx {
    fn header(&self, name: &str) -> Option<&str> {
        self.headers.get(name).and_then(|v| v.to_str().ok())
    }

    fn depth(&self, default: &'static str) -> &'static str {
        match self
            .header("depth")
            .map(|d| d.trim().to_lowercase())
            .as_deref()
        {
            Some("0") => "0",
            Some("1") => "1",
            Some("infinity") => "infinity",
            _ => default,
        }
    }

    fn overwrite(&self) -> bool {
        self.header("overwrite")
            .is_none_or(|v| v.trim().to_uppercase() != "F")
    }

    fn tokens(&self) -> std::collections::HashSet<String> {
        submitted_tokens(self.header("if").unwrap_or(""))
    }

    fn href(&self, path: &str, is_dir: bool) -> String {
        href(&self.rec.id, path, is_dir)
    }
}

// ---------------------------------------------------------------------------
// depth: the entry point and the dispatch
// ---------------------------------------------------------------------------

pub async fn serve(State(app): State<Shared>, request: Request) -> Response {
    let (parts, body) = request.into_parts();
    let raw = parts.uri.path();
    let after = raw.strip_prefix("/dav/").unwrap_or("");
    let (vid_raw, rest_raw) = after.split_once('/').unwrap_or((after, ""));
    let vid = percent_decode_str(vid_raw).decode_utf8_lossy().into_owned();
    let rest = percent_decode_str(rest_raw)
        .decode_utf8_lossy()
        .into_owned();
    let method = parts.method.as_str().to_owned();
    let headers = parts.headers;
    match dispatch(&app, method, headers, &vid, &rest, body).await {
        Ok(r) => r,
        Err(f) => {
            if f.full
                && let Some(rec) = app.store.get(&vid)
            {
                reclaim(&app, &rec);
            }
            fault_response(f)
        }
    }
}

async fn dispatch(
    app: &Shared,
    method: String,
    headers: HeaderMap,
    vid: &str,
    rest: &str,
    body: Body,
) -> Done<Response> {
    let rec = require_volume(app, vid)?;
    // A volume has one frontend: mounted on the host, it is read there.
    // With sign-in on, a plain volume says so to a user only.
    if host_mounted(&rec) {
        if !rec.encrypted {
            let a = app.clone();
            let h = headers.clone();
            blocking(move || signed_in(&a, &h)).await?;
        }
        return Err(fault(409, "mounted on the host"));
    }
    if !METHODS.contains(&method.as_str()) {
        return Ok(respond(
            405,
            &[("Allow", METHODS.join(", ")), ("DAV", COMPLIANCE.into())],
            Vec::new(),
        ));
    }
    let ctx = Ctx {
        method,
        headers,
        rec,
        path: norm_path(rest, false),
    };
    // OPTIONS answers before credentials: a client asks it first to learn
    // the classes and whether to send any.
    if ctx.method == "OPTIONS" {
        return Ok(options());
    }
    let client = {
        let a = app.clone();
        let rec = ctx.rec.clone();
        let h = ctx.headers.clone();
        blocking(move || session_client(&a, &rec, &h)).await?
    };
    match ctx.method.as_str() {
        "GET" => get(app, client, ctx, true).await,
        "HEAD" => get(app, client, ctx, false).await,
        "PUT" => put(app, client, ctx, body).await,
        _ => {
            let raw = read_body(body).await?;
            let a = app.clone();
            on_client(client, move |c| match ctx.method.as_str() {
                "PROPFIND" => propfind(&a, c, &ctx, &raw),
                "PROPPATCH" => proppatch(&a, c, &ctx, &raw),
                "MKCOL" => mkcol(&a, c, &ctx, &raw),
                "DELETE" => delete(&a, c, &ctx),
                "COPY" => copy_move(&a, c, &ctx, false),
                "MOVE" => copy_move(&a, c, &ctx, true),
                "LOCK" => lock(&a, c, &ctx, &raw),
                _ => unlock(&a, c, &ctx),
            })
            .await
        }
    }
}

/// Run `f` on the client's connection, off the async threads.
async fn on_client<T: Send + 'static>(
    client: Arc<Mutex<Client>>,
    f: impl FnOnce(&mut Client) -> Done<T> + Send + 'static,
) -> Done<T> {
    blocking(move || {
        let mut c = lock_client(&client);
        f(&mut c)
    })
    .await
}

async fn read_body(body: Body) -> Done<Vec<u8>> {
    match axum::body::to_bytes(body, MAX_XML_BODY + 1).await {
        Ok(b) if b.len() > MAX_XML_BODY => Err(fault(413, "request body too large")),
        Ok(b) => Ok(b.to_vec()),
        Err(_) => Err(fault(413, "request body too large")),
    }
}

// ---------------------------------------------------------------------------
// depth: which volume, and who may use it
// ---------------------------------------------------------------------------

fn served(app: &App, rec: &VolumeRecord) -> bool {
    store::webdav_on(rec, app.store.get_fs(&rec.fs_id).as_ref())
}

fn host_mounted(rec: &VolumeRecord) -> bool {
    rec.mounted && rec.frontend.as_deref() == Some(FRONTEND_FUSE)
}

/// A served volume by id, or else by name; an ambiguous name is refused
/// with the ids to choose between.
fn require_volume(app: &App, vid: &str) -> Done<VolumeRecord> {
    if let Some(rec) = app.store.get(vid) {
        return if served(app, &rec) {
            Ok(rec)
        } else {
            Err(fault(404, "no such volume"))
        };
    }
    let mut matches: Vec<VolumeRecord> = app
        .store
        .list()
        .into_iter()
        .filter(|r| r.name == vid && served(app, r))
        .collect();
    match matches.len() {
        0 => Err(fault(404, "no such volume")),
        1 => Ok(matches.remove(0)),
        n => {
            let mut ids: Vec<String> = matches.into_iter().map(|r| r.id).collect();
            ids.sort();
            Err(fault(
                409,
                format!(
                    "'{vid}' names {n} volumes (ids: {}); use the id",
                    ids.join(", ")
                ),
            ))
        }
    }
}

fn basic_pair(headers: &HeaderMap) -> Option<(String, String)> {
    let raw = headers.get("authorization")?.to_str().ok()?;
    let (scheme, b64) = raw.trim().split_once(' ')?;
    if !scheme.eq_ignore_ascii_case("basic") {
        return None;
    }
    let text = String::from_utf8(STANDARD.decode(b64.trim()).ok()?).ok()?;
    let (name, password) = text.split_once(':')?;
    Some((name.to_owned(), password.to_owned()))
}

/// While sign-in is on, the request's Basic pair is a drive manager
/// user's. Its failures count apart from the page's.
fn signed_in(app: &App, headers: &HeaderMap) -> Done<()> {
    if !app.users.enabled() {
        return Ok(());
    }
    let Some((name, password)) = basic_pair(headers) else {
        return Err(fault(401, "sign in required"));
    };
    match app.users.check_basic(&app.state, &name, &password) {
        Ok(_) => Ok(()),
        Err(e @ UserError::Throttled(_)) => {
            let mut f = fault(429, e.to_string());
            if let UserError::Throttled(Some(s)) = e {
                f.headers.push(("Retry-After", s.to_string()));
            }
            Err(f)
        }
        Err(e) => {
            if let UserError::BadCredentials { paused: Some(who) } = &e {
                app.note_user(None, "user.sign_in_paused", Some(who.clone()), None);
            }
            Err(fault(401, e.to_string()))
        }
    }
}

/// Prove the client may use the volume, and the session it uses: a plain
/// volume's shared one, opened if need be; an encrypted volume's for the
/// PIN given as the Basic password.
fn session_client(app: &App, rec: &VolumeRecord, headers: &HeaderMap) -> Done<Arc<Mutex<Client>>> {
    let path = app.store.sqlite_path_of(rec).unwrap_or_default();
    if !rec.encrypted {
        signed_in(app, headers)?;
        if !app.registry.is_unlocked(&rec.id) {
            match app.registry.unlock(rec, None, &path, None) {
                Ok(_) | Err(RegErr::AlreadyMounted) => {}
                Err(e) => return Err(fault(500, reg_words(e, "unlock failed"))),
            }
            mark_mounted(app, rec);
        }
        return app
            .registry
            .client(&rec.id, Auth::Shared)
            .map_err(|_| fault(503, "volume is not unlocked"));
    }
    let Some((_, pin)) = basic_pair(headers) else {
        return Err(fault(401, "PIN required"));
    };
    let pin = pin.into_bytes();
    if let Some(token) = app.dav.cached(&rec.id, &pin) {
        if let Ok(c) = app.registry.client(&rec.id, Auth::Token(Some(&token))) {
            return Ok(c);
        }
        // the volume was detached under the cache
        app.dav.forget(&rec.id);
    }
    let opened = if app.registry.is_unlocked(&rec.id) {
        app.registry.attach(rec, Some(&pin), &path, None)
    } else {
        match app.registry.unlock(rec, Some(&pin), &path, None) {
            Err(RegErr::AlreadyMounted) => app.registry.attach(rec, Some(&pin), &path, None),
            other => other,
        }
    };
    let token = match opened {
        Ok(t) => t,
        Err(RegErr::BadPin) => return Err(fault(401, "wrong PIN")),
        Err(RegErr::EncryptionMismatch(m)) => return Err(fault(401, m)),
        Err(e) => return Err(fault(500, reg_words(e, "unlock failed"))),
    };
    app.dav.remember(&rec.id, &pin, token.clone());
    mark_mounted(app, rec);
    app.registry
        .client(&rec.id, Auth::Token(Some(&token)))
        .map_err(|_| fault(503, "volume is not unlocked"))
}

fn reg_words(e: RegErr, fallback: &str) -> String {
    match e {
        RegErr::MountFailed(m) if !m.is_empty() => m,
        _ => fallback.to_owned(),
    }
}

/// The store says the volume is attached, as the attach route leaves it,
/// unless it was mounted on the host meanwhile.
fn mark_mounted(app: &App, rec: &VolumeRecord) {
    let mut now = app.store.get(&rec.id).unwrap_or_else(|| rec.clone());
    if host_mounted(&now) {
        return;
    }
    if !now.mounted || now.frontend.as_deref() != Some(FRONTEND_DIRECT) {
        now.mounted = true;
        now.mountpoint = None;
        now.frontend = Some(FRONTEND_DIRECT.into());
        app.store.put(&now);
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

/// An engine error as the status a WebDAV client acts on.
fn translate(e: FsError) -> Fault {
    if registry::is_full(&e) {
        let mut f = fault(507, "the drive is full");
        f.full = true;
        return f;
    }
    match e {
        FsError::MountInvalid { .. } => fault(401, "authentication required"),
        FsError::NotFound { .. } | FsError::NotAContainer { .. } | FsError::NotAnEntry { .. } => {
            fault(404, "not found")
        }
        FsError::ContainerExists { .. } | FsError::AlreadyExists { .. } => {
            fault(405, "already exists")
        }
        FsError::NotEmpty { .. } => fault(409, "collection is not empty"),
        FsError::LockHeld { .. } => fault(423, "resource is locked by another writer"),
        FsError::LockInvalid { .. } => fault(409, "write lock expired mid-transfer"),
        FsError::WouldCycle { .. } => fault(409, "destination is inside the source collection"),
        FsError::Nameless => fault(400, "empty name"),
        FsError::VolumeMismatch => fault(502, "destination is on another volume"),
        FsError::Unsupported { msg } => fault(501, msg),
        e => fault(500, format!("{}: {e}", e.code().unwrap_or("internal"))),
    }
}

fn missing(e: &FsError) -> bool {
    matches!(
        e,
        FsError::NotFound { .. } | FsError::NotAContainer { .. } | FsError::NotAnEntry { .. }
    )
}

/// The node at `path`, or None when nothing is there.
fn stat_opt(c: &mut Client, path: &str) -> Done<Option<NodeInfo>> {
    match ops::stat(&mut c.db, &c.mount, path) {
        Ok(i) => Ok(Some(i)),
        Err(e) if missing(&e) => Ok(None),
        Err(e) => Err(e.into()),
    }
}

// ---------------------------------------------------------------------------
// depth: answers
// ---------------------------------------------------------------------------

fn respond(status: u16, headers: &[(&str, String)], body: Vec<u8>) -> Response {
    let mut r = Response::new(Body::from(body));
    *r.status_mut() = StatusCode::from_u16(status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
    for (k, v) in headers {
        if let (Ok(k), Ok(v)) = (
            axum::http::HeaderName::from_bytes(k.as_bytes()),
            HeaderValue::from_str(v),
        ) {
            r.headers_mut().insert(k, v);
        }
    }
    r
}

fn fault_response(f: Fault) -> Response {
    if f.status == 401 {
        return respond(
            401,
            &[
                ("WWW-Authenticate", "Basic realm=\"aloelite\"".into()),
                ("Content-Type", "text/plain; charset=utf-8".into()),
            ],
            b"authentication required".to_vec(),
        );
    }
    if let Some(p) = f.precondition {
        let body = format!(
            "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<D:error xmlns:D=\"DAV:\"><D:{p}/></D:error>"
        );
        return respond(
            f.status,
            &[("Content-Type", "application/xml".into())],
            body.into_bytes(),
        );
    }
    let mut headers = vec![("Content-Type", "text/plain; charset=utf-8".to_owned())];
    headers.extend(f.headers.iter().map(|(k, v)| (*k, v.clone())));
    respond(f.status, &headers, f.message.into_bytes())
}

fn xml(body: &str) -> Vec<u8> {
    format!("<?xml version=\"1.0\" encoding=\"utf-8\"?>\n{body}").into_bytes()
}

fn multistatus(parts: &[String]) -> Response {
    let body = format!(
        "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<D:multistatus xmlns:D=\"DAV:\">{}</D:multistatus>",
        parts.concat()
    );
    respond(
        207,
        &[("Content-Type", "application/xml; charset=\"utf-8\"".into())],
        body.into_bytes(),
    )
}

// ---------------------------------------------------------------------------
// depth: paths, hrefs and XML text
// ---------------------------------------------------------------------------

/// A WebDAV path as a volume path. `..` is dropped, never resolved.
fn norm_path(raw: &str, decode: bool) -> String {
    let text = if decode {
        percent_decode_str(raw).decode_utf8_lossy().into_owned()
    } else {
        raw.to_owned()
    };
    let mut segs: Vec<&str> = Vec::new();
    for seg in text.split('/') {
        match seg {
            "" | "." => {}
            ".." => {
                segs.pop();
            }
            s => segs.push(s),
        }
    }
    format!("/{}", segs.join("/"))
}

/// A multistatus href: percent-encoded, and a collection's ends in '/'.
fn href(vid: &str, path: &str, is_dir: bool) -> String {
    let mut out = format!("{PREFIX}/{}", utf8_percent_encode(vid, SEGMENT));
    for seg in path.split('/').filter(|s| !s.is_empty()) {
        out.push('/');
        out.push_str(&utf8_percent_encode(seg, SEGMENT).to_string());
    }
    if is_dir && !out.ends_with('/') {
        out.push('/');
    }
    out
}

fn esc(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
}

fn esc_attr(s: &str) -> String {
    esc(s)
        .replace('"', "&quot;")
        .replace('\n', "&#10;")
        .replace('\r', "&#13;")
        .replace('\t', "&#9;")
}

fn dead_key(ns: &str, local: &str) -> String {
    format!("{DEAD_PREFIX}{}:{local}", utf8_percent_encode(ns, SEGMENT))
}

fn dead_split(key: &str) -> (String, String) {
    let body = &key[DEAD_PREFIX.len()..];
    let (encoded, local) = body.split_once(':').unwrap_or((body, ""));
    (
        percent_decode_str(encoded).decode_utf8_lossy().into_owned(),
        local.to_owned(),
    )
}

/// The element for one dead property, its namespace declared on it.
fn dead_open(ns: &str, local: &str) -> (String, String) {
    if ns.is_empty() {
        (format!("<{local}"), format!("</{local}>"))
    } else {
        (
            format!("<X:{local} xmlns:X=\"{}\"", esc_attr(ns)),
            format!("</X:{local}>"),
        )
    }
}

fn dead_tag(ns: &str, local: &str) -> String {
    format!("{}/>", dead_open(ns, local).0)
}

fn rfc1123(ns: i64) -> String {
    let secs = ns.max(0) as u64 / 1_000_000_000;
    httpdate::fmt_http_date(UNIX_EPOCH + Duration::from_secs(secs))
}

fn iso8601(ns: i64) -> String {
    let secs = ns.div_euclid(1_000_000_000);
    let days = secs.div_euclid(86400);
    let rem = secs.rem_euclid(86400);
    // civil from days (Howard Hinnant)
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = yoe + era * 400 + i64::from(m <= 2);
    format!(
        "{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}Z",
        rem / 3600,
        rem % 3600 / 60,
        rem % 60
    )
}

fn content_type(name: &str) -> String {
    mime_guess::from_path(name)
        .first_raw()
        .unwrap_or("application/octet-stream")
        .to_owned()
}

fn constant_eq(a: &[u8], b: &[u8]) -> bool {
    a.len() == b.len() && a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

// ---------------------------------------------------------------------------
// depth: XML request bodies
// ---------------------------------------------------------------------------

/// A request body as a document, refusing a DTD outright: every entity
/// attack needs one and no WebDAV body carries one.
fn parse(raw: &[u8]) -> Done<roxmltree::Document<'_>> {
    if raw.len() > MAX_XML_BODY {
        return Err(fault(413, "request body too large"));
    }
    if raw.windows(9).any(|w| w.eq_ignore_ascii_case(b"<!DOCTYPE")) {
        return Err(fault(400, "DTD is not allowed in a DAV request body"));
    }
    let text = std::str::from_utf8(raw).map_err(|_| fault(400, "malformed XML body"))?;
    roxmltree::Document::parse(text).map_err(|e| fault(400, format!("malformed XML body: {e}")))
}

fn qname(n: roxmltree::Node<'_, '_>) -> (String, String) {
    let t = n.tag_name();
    (t.namespace().unwrap_or("").to_owned(), t.name().to_owned())
}

fn elements<'a, 'i>(n: roxmltree::Node<'a, 'i>) -> impl Iterator<Item = roxmltree::Node<'a, 'i>> {
    n.children().filter(|c| c.is_element())
}

fn text_of(n: roxmltree::Node<'_, '_>) -> String {
    n.descendants()
        .filter(|d| d.is_text())
        .filter_map(|d| d.text())
        .collect()
}

/// An element as XML that stands on its own: each element declares its
/// own namespace.
fn serialise(n: roxmltree::Node<'_, '_>) -> String {
    if n.is_text() {
        return esc(n.text().unwrap_or(""));
    }
    if !n.is_element() {
        return String::new();
    }
    let (ns, local) = qname(n);
    let inner: String = n.children().map(serialise).collect();
    if ns.is_empty() {
        format!("<{local}>{inner}</{local}>")
    } else {
        format!(
            "<X:{local} xmlns:X=\"{}\">{inner}</X:{local}>",
            esc_attr(&ns)
        )
    }
}

// ---------------------------------------------------------------------------
// depth: conditional requests
// ---------------------------------------------------------------------------

/// An If-Match / If-None-Match value: None for "*", else (weak, opaque).
fn etag_list(raw: &str) -> Option<Vec<(bool, String)>> {
    if raw.trim() == "*" {
        return None;
    }
    let mut out = Vec::new();
    let mut rest = raw;
    while let Some(q) = rest.find('"') {
        let weak = rest[..q].ends_with("W/");
        let after = &rest[q + 1..];
        let Some(end) = after.find('"') else { break };
        out.push((weak, after[..end].to_owned()));
        rest = &after[end + 1..];
    }
    Some(out)
}

fn etag_matches(candidates: &[(bool, String)], current: Option<&str>, strong: bool) -> bool {
    let Some(cur) = current.map(str::trim) else {
        return false;
    };
    let (cur_weak, body) = match cur.strip_prefix("W/") {
        Some(b) => (true, b),
        None => (false, cur),
    };
    let Some(opaque) = body.strip_prefix('"').and_then(|b| b.strip_suffix('"')) else {
        return false;
    };
    candidates
        .iter()
        .any(|(weak, o)| o == opaque && !(strong && (*weak || cur_weak)))
}

/// If-Match and If-None-Match, in RFC 9110's order. Ok(true): answer 304.
fn preconditions(ctx: &Ctx, current: Option<&str>, exists: bool, is_read: bool) -> Done<bool> {
    if let Some(raw) = ctx.header("if-match") {
        let ok = match etag_list(raw) {
            None => exists,
            Some(list) => etag_matches(&list, current, true),
        };
        if !ok {
            return Err(fault(412, "If-Match precondition failed"));
        }
    }
    if let Some(raw) = ctx.header("if-none-match") {
        let matched = match etag_list(raw) {
            None => exists,
            Some(list) => etag_matches(&list, current, false),
        };
        if matched {
            if is_read {
                return Ok(true);
            }
            return Err(fault(412, "If-None-Match precondition failed"));
        }
    }
    Ok(false)
}

/// 423 unless the client showed the token of every lock it would disturb;
/// with `subtree`, every lock below the path too.
fn require_unlocked(app: &App, ctx: &Ctx, path: &str, subtree: bool) -> Done<()> {
    let shown = ctx.tokens();
    if let Some(held) = app.dav.locks.find(&ctx.rec.id, path)
        && !shown.contains(&held.token)
    {
        return Err(fault(423, format!("locked by {}", held.path)));
    }
    if subtree {
        for other in app.dav.locks.covered_by_subtree(&ctx.rec.id, path) {
            if !shown.contains(&other.token) {
                return Err(fault(423, format!("locked by {}", other.path)));
            }
        }
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// depth: the methods
// ---------------------------------------------------------------------------

fn options() -> Response {
    respond(
        200,
        &[
            ("DAV", COMPLIANCE.into()),
            ("MS-Author-Via", "DAV".into()),
            ("Allow", METHODS.join(", ")),
            ("Accept-Ranges", "bytes".into()),
        ],
        Vec::new(),
    )
}

/// Which properties a PROPFIND asks for: None is all of them.
struct Wanted {
    names: Option<Vec<(String, String)>>,
    names_only: bool,
}

fn propstat(info: &NodeInfo, wanted: &Wanted, lock: Option<&DavLock>, href: &str) -> String {
    let is_dir = info.kind == NodeType::Container;
    let mut found: Vec<String> = Vec::new();
    let mut missing: Vec<String> = Vec::new();
    let dead: BTreeMap<(String, String), &String> = info
        .metadata
        .iter()
        .filter(|(k, _)| k.starts_with(DEAD_PREFIX))
        .map(|(k, v)| (dead_split(k), v))
        .collect();
    let live: Vec<&str> = match &wanted.names {
        None => LIVE.to_vec(),
        Some(names) => {
            let mut v: Vec<&str> = names
                .iter()
                .filter(|(ns, _)| ns == DAV_NS)
                .map(|(_, n)| n.as_str())
                .collect();
            v.sort();
            v.dedup();
            v
        }
    };
    let emit = |found: &mut Vec<String>, name: &str, value: String| {
        found.push(format!("<D:{name}>{value}</D:{name}>"));
    };
    for name in live {
        if wanted.names_only {
            found.push(format!("<D:{name}/>"));
            continue;
        }
        match name {
            "resourcetype" => found.push(if is_dir {
                "<D:resourcetype><D:collection/></D:resourcetype>".into()
            } else {
                "<D:resourcetype/>".into()
            }),
            "getcontentlength" if is_dir => missing.push("<D:getcontentlength/>".into()),
            "getcontentlength" => emit(&mut found, name, info.size.unwrap_or(0).to_string()),
            "getlastmodified" => emit(&mut found, name, rfc1123(info.modified_at)),
            "creationdate" => emit(&mut found, name, iso8601(info.created_at)),
            "getetag" => emit(&mut found, name, esc(&etag(info))),
            "displayname" => emit(&mut found, name, esc(&info.name)),
            "getcontenttype" if is_dir => emit(&mut found, name, "httpd/unix-directory".into()),
            "getcontenttype" => emit(&mut found, name, esc(&content_type(&info.name))),
            "supportedlock" => found.push(
                "<D:supportedlock><D:lockentry>\
                 <D:lockscope><D:exclusive/></D:lockscope>\
                 <D:locktype><D:write/></D:locktype>\
                 </D:lockentry></D:supportedlock>"
                    .into(),
            ),
            "lockdiscovery" => found.push(match lock {
                Some(lk) => lockdiscovery(lk, href),
                None => "<D:lockdiscovery/>".into(),
            }),
            other => missing.push(format!("<D:{other}/>")),
        }
    }
    let dead_wanted: Vec<(String, String)> = match &wanted.names {
        None => dead.keys().cloned().collect(),
        Some(names) => {
            let mut v = names.clone();
            v.sort();
            v.dedup();
            v
        }
    };
    for (ns, local) in dead_wanted {
        if ns == DAV_NS && LIVE.contains(&local.as_str()) {
            continue;
        }
        match dead.get(&(ns.clone(), local.clone())) {
            Some(value) if !wanted.names_only => {
                let (open, close) = dead_open(&ns, &local);
                found.push(format!("{open}>{}{close}", esc(value)));
            }
            Some(_) => found.push(dead_tag(&ns, &local)),
            None if wanted.names.is_some() => missing.push(dead_tag(&ns, &local)),
            None => {}
        }
    }
    let mut out = String::new();
    if !found.is_empty() || missing.is_empty() {
        out += &format!(
            "<D:propstat><D:prop>{}</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat>",
            found.concat()
        );
    }
    if !missing.is_empty() {
        out += &format!(
            "<D:propstat><D:prop>{}</D:prop><D:status>HTTP/1.1 404 Not Found</D:status></D:propstat>",
            missing.concat()
        );
    }
    out
}

fn propfind(app: &App, c: &mut Client, ctx: &Ctx, raw: &[u8]) -> Done<Response> {
    let depth = ctx.depth("infinity");
    if depth == "infinity" {
        let mut f = fault(403, "Depth: infinity is not supported");
        f.precondition = Some("propfind-finite-depth");
        return Err(f);
    }
    let mut wanted = Wanted {
        names: None,
        names_only: false,
    };
    if !raw.iter().all(u8::is_ascii_whitespace) {
        let doc = parse(raw)?;
        let root = doc.root_element();
        if root.tag_name().name() != "propfind" {
            return Err(fault(400, "body must be a DAV:propfind"));
        }
        for child in elements(root) {
            match child.tag_name().name() {
                "allprop" => wanted.names = None,
                "propname" => {
                    wanted.names_only = true;
                    wanted.names = None;
                }
                "prop" => wanted.names = Some(elements(child).map(qname).collect()),
                _ => {}
            }
        }
    }
    let path = &ctx.path;
    let info = ops::stat(&mut c.db, &c.mount, path)?;
    let is_dir = info.kind == NodeType::Container;
    let one = |info: &NodeInfo, path: &str, dir: bool| {
        let h = ctx.href(path, dir);
        let lock = app.dav.locks.find(&ctx.rec.id, path);
        format!(
            "<D:response><D:href>{}</D:href>{}</D:response>",
            esc(&h),
            propstat(info, &wanted, lock.as_ref(), &h)
        )
    };
    let mut parts = vec![one(&info, path, is_dir)];
    if depth == "1" && is_dir {
        for entry in ops::list(&mut c.db, &c.mount, path)? {
            if !entry.visible {
                continue; // a same-name sibling another one hides
            }
            let child = ops::stat_by_id(&mut c.db, &c.mount, &entry.node)?;
            let child_path = format!("{}/{}", path.trim_end_matches('/'), entry.name);
            parts.push(one(&child, &child_path, entry.kind == NodeType::Container));
        }
    }
    Ok(multistatus(&parts))
}

fn proppatch(app: &App, c: &mut Client, ctx: &Ctx, raw: &[u8]) -> Done<Response> {
    if raw.iter().all(u8::is_ascii_whitespace) {
        return Err(fault(400, "PROPPATCH requires a body"));
    }
    let doc = parse(raw)?;
    let root = doc.root_element();
    if root.tag_name().name() != "propertyupdate" {
        return Err(fault(400, "body must be a DAV:propertyupdate"));
    }
    let path = &ctx.path;
    let info = ops::stat(&mut c.db, &c.mount, path)?;
    require_unlocked(app, ctx, path, false)?;
    preconditions(ctx, Some(&etag(&info)), true, false)?;
    // set_metadata replaces the whole map: keep every key that is not ours
    let mut meta = info.metadata.clone();
    let mut ok: Vec<String> = Vec::new();
    let mut forbidden: Vec<String> = Vec::new();
    for action in elements(root) {
        let verb = action.tag_name().name();
        if verb != "set" && verb != "remove" {
            continue;
        }
        for prop in elements(action).filter(|p| p.tag_name().name() == "prop") {
            for target in elements(prop) {
                let (ns, local) = qname(target);
                if ns == DAV_NS && LIVE.contains(&local.as_str()) {
                    forbidden.push(format!("<D:{local}/>"));
                    continue;
                }
                let key = dead_key(&ns, &local);
                if verb == "set" {
                    meta.insert(key, text_of(target));
                } else {
                    meta.remove(&key);
                }
                ok.push(dead_tag(&ns, &local));
            }
        }
    }
    let dead_bytes: usize = meta
        .iter()
        .filter(|(k, _)| k.starts_with(DEAD_PREFIX))
        .map(|(k, v)| k.len() + v.len())
        .sum();
    if dead_bytes > MAX_DEAD_PROPS {
        return Err(fault(507, "dead properties exceed the per-node budget"));
    }
    let parts = if !forbidden.is_empty() {
        // all or nothing: the rest fail by dependency
        let mut p = format!(
            "<D:propstat><D:prop>{}</D:prop><D:status>HTTP/1.1 403 Forbidden</D:status></D:propstat>",
            forbidden.concat()
        );
        if !ok.is_empty() {
            p += &format!(
                "<D:propstat><D:prop>{}</D:prop><D:status>HTTP/1.1 424 Failed Dependency</D:status></D:propstat>",
                ok.concat()
            );
        }
        p
    } else {
        ops::set_metadata(&mut c.db, &c.mount, path, &meta)?;
        format!(
            "<D:propstat><D:prop>{}</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat>",
            ok.concat()
        )
    };
    let h = ctx.href(path, info.kind == NodeType::Container);
    Ok(multistatus(&[format!(
        "<D:response><D:href>{}</D:href>{parts}</D:response>",
        esc(&h)
    )]))
}

struct Head {
    status: u16,
    headers: Vec<(&'static str, String)>,
}

async fn get(app: &Shared, client: Arc<Mutex<Client>>, ctx: Ctx, body: bool) -> Done<Response> {
    let _ = app;
    let (head_tx, head_rx) = tokio::sync::oneshot::channel::<Done<Option<Head>>>();
    let (tx, mut rx) = tokio::sync::mpsc::channel::<Bytes>(2);
    tokio::task::spawn_blocking(move || {
        let mut guard = lock_client(&client);
        let c = &mut *guard;
        let started = (|| -> Done<(Head, Option<aloelite_core::Descriptor>, u64)> {
            let info = ops::stat(&mut c.db, &c.mount, &ctx.path)?;
            if info.kind == NodeType::Container {
                return Err(fault(405, "cannot GET a collection"));
            }
            let size = info.size.unwrap_or(0).max(0) as u64;
            let tag = etag(&info);
            let modified = rfc1123(info.modified_at);
            if preconditions(&ctx, Some(&tag), true, true)? {
                return Ok((
                    Head {
                        status: 304,
                        headers: vec![("ETag", tag), ("Last-Modified", modified)],
                    },
                    None,
                    0,
                ));
            }
            let mut rng = match byte_range(ctx.header("range"), size) {
                Ok(r) => r,
                Err(()) => {
                    let mut f = fault(416, "unsatisfiable range");
                    f.headers.push(("Content-Range", format!("bytes */{size}")));
                    return Err(f);
                }
            };
            if rng.is_some() && !if_range_holds(ctx.header("if-range"), &tag) {
                rng = None;
            }
            let (start, end) = rng.unwrap_or((0, size.saturating_sub(1)));
            let length = if size == 0 { 0 } else { end - start + 1 };
            let mut headers = vec![
                ("Content-Type", content_type(&info.name)),
                ("ETag", tag),
                ("Last-Modified", modified),
                ("Accept-Ranges", "bytes".into()),
                ("Cache-Control", "no-store".into()),
                ("Content-Length", length.to_string()),
            ];
            if rng.is_some() {
                headers.push(("Content-Range", format!("bytes {start}-{end}/{size}")));
            }
            let head = Head {
                status: if rng.is_some() { 206 } else { 200 },
                headers,
            };
            if !body {
                return Ok((head, None, 0));
            }
            let mut d = ops::open_read(&mut c.db, &c.mount, &ctx.path)?;
            if start > 0 {
                d.seek(&mut c.db, start as i64, aloelite_core::types::Whence::Set)?;
            }
            Ok((head, Some(d), length))
        })();
        let (head, d, mut left) = match started {
            Ok(s) => s,
            Err(e) => {
                let _ = head_tx.send(Err(e));
                return;
            }
        };
        let Some(mut d) = d else {
            let _ = head_tx.send(Ok(Some(head)));
            return;
        };
        if head_tx.send(Ok(Some(head))).is_err() {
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
        Ok(Ok(Some(h))) => h,
        Ok(Ok(None)) | Err(_) => return Err(fault(500, "the download stopped")),
        Ok(Err(f)) => return Err(f),
    };
    let mut r = if body && head.status != 304 {
        let stream = futures::stream::poll_fn(move |cx| {
            rx.poll_recv(cx).map(|o| o.map(Ok::<_, std::io::Error>))
        });
        Response::new(Body::from_stream(stream))
    } else {
        Response::new(Body::empty())
    };
    *r.status_mut() = StatusCode::from_u16(head.status).unwrap_or(StatusCode::OK);
    for (k, v) in head.headers {
        if let Ok(v) = HeaderValue::from_str(&v) {
            r.headers_mut().insert(k, v);
        }
    }
    Ok(r)
}

async fn put(app: &Shared, client: Arc<Mutex<Client>>, ctx: Ctx, body: Body) -> Done<Response> {
    if ctx.path == "/" {
        return Err(fault(405, "cannot PUT the collection root"));
    }
    if ctx.header("content-range").is_some() {
        return Err(fault(400, "Content-Range is not allowed on PUT"));
    }
    // Err(()) tells the writer the body was cut short: nothing commits
    let (tx, mut rx) = tokio::sync::mpsc::channel::<Result<Bytes, ()>>(2);
    let a = app.clone();
    let writer = tokio::task::spawn_blocking(move || -> Done<Response> {
        let mut guard = lock_client(&client);
        let c = &mut *guard;
        let path = ctx.path.clone();
        let existing = stat_opt(c, &path)?;
        if existing
            .as_ref()
            .is_some_and(|i| i.kind == NodeType::Container)
        {
            return Err(fault(405, "cannot PUT over a collection"));
        }
        require_unlocked(&a, &ctx, &path, false)?;
        // before open_write, which would empty what the check protects
        let current = existing.as_ref().map(etag);
        preconditions(&ctx, current.as_deref(), existing.is_some(), false)?;
        let mut d = match ops::open_write(&mut c.db, &c.mount, &path, WriteMode::Truncate, None) {
            Ok(d) => d,
            Err(FsError::NotFound { .. }) => {
                return Err(fault(409, "parent collection does not exist"));
            }
            Err(e) => return Err(e.into()),
        };
        // a cut-off PUT leaves the content as it was; a new one, nothing
        let wrote = (|| -> Done<()> {
            while let Some(item) = rx.blocking_recv() {
                match item {
                    Ok(chunk) => {
                        d.write(&mut c.db, &chunk)?;
                    }
                    Err(()) => return Err(fault(400, "the body ended before its end")),
                }
            }
            d.close(&mut c.db)?;
            Ok(())
        })();
        if let Err(e) = wrote {
            let _ = d.abort(&mut c.db);
            if existing.is_none() {
                let _ = ops::purge(&mut c.db, &c.mount, &path);
            }
            return Err(e);
        }
        let info = ops::stat(&mut c.db, &c.mount, &path)?;
        Ok(respond(
            if existing.is_some() { 204 } else { 201 },
            &[("ETag", etag(&info))],
            Vec::new(),
        ))
    });
    let mut stream = body.into_data_stream();
    let mut cut = false;
    while let Some(item) = stream.next().await {
        match item {
            Ok(chunk) => {
                if tx.send(Ok(chunk)).await.is_err() {
                    break; // the writer stopped: its answer says why
                }
            }
            Err(_) => {
                cut = true;
                break;
            }
        }
    }
    if cut {
        let _ = tx.send(Err(())).await;
    }
    drop(tx);
    match writer.await {
        Ok(r) => r,
        Err(_) => Err(fault(500, "the upload stopped")),
    }
}

fn mkcol(app: &App, c: &mut Client, ctx: &Ctx, raw: &[u8]) -> Done<Response> {
    if !raw.iter().all(u8::is_ascii_whitespace) {
        return Err(fault(415, "MKCOL with a body is not supported"));
    }
    if ctx.path == "/" {
        return Err(fault(405, "the volume root already exists"));
    }
    if stat_opt(c, &ctx.path)?.is_some() {
        return Err(fault(405, "already exists"));
    }
    require_unlocked(app, ctx, &ctx.path, false)?;
    match ops::create_container(&mut c.db, &c.mount, &ctx.path, Default::default()) {
        Ok(_) => Ok(respond(201, &[], Vec::new())),
        Err(FsError::NotFound { .. }) => Err(fault(409, "parent collection does not exist")),
        Err(e) => Err(e.into()),
    }
}

fn delete(app: &App, c: &mut Client, ctx: &Ctx) -> Done<Response> {
    if ctx.path == "/" {
        return Err(fault(403, "cannot DELETE the volume root"));
    }
    let info = ops::stat(&mut c.db, &c.mount, &ctx.path)?;
    let dir = info.kind == NodeType::Container;
    require_unlocked(app, ctx, &ctx.path, dir)?;
    preconditions(ctx, Some(&etag(&info)), true, false)?;
    if dir {
        ops::remove_recursive(&mut c.db, &c.mount, &ctx.path)?;
    } else {
        ops::remove(&mut c.db, &c.mount, &ctx.path)?;
    }
    Ok(respond(204, &[], Vec::new()))
}

/// The Destination header as a path in this volume.
fn destination(ctx: &Ctx) -> Done<String> {
    let raw = ctx
        .header("destination")
        .filter(|d| !d.is_empty())
        .ok_or_else(|| fault(400, "Destination header is required"))?;
    let mut target = raw;
    for scheme in ["http://", "https://"] {
        if let Some(rest) = raw.strip_prefix(scheme) {
            let (netloc, path) = match rest.find('/') {
                Some(i) => (&rest[..i], &rest[i..]),
                None => (rest, ""),
            };
            if Some(netloc) != ctx.header("host") {
                return Err(fault(502, "destination is on another server"));
            }
            target = path;
        }
    }
    let target = target.split(['?', '#']).next().unwrap_or("");
    let prefix = format!("{PREFIX}/{}", utf8_percent_encode(&ctx.rec.id, SEGMENT));
    match target.strip_prefix(&prefix) {
        Some(rest) if rest.is_empty() || rest.starts_with('/') => Ok(norm_path(rest, true)),
        _ => Err(fault(502, "destination is outside this volume")),
    }
}

fn copy_move(app: &App, c: &mut Client, ctx: &Ctx, moving: bool) -> Done<Response> {
    let path = &ctx.path;
    if path == "/" {
        return Err(fault(403, "cannot move or copy the volume root"));
    }
    let dst = destination(ctx)?;
    if dst == "/" {
        return Err(fault(403, "cannot overwrite the volume root"));
    }
    if &dst == path {
        return Err(fault(403, "source and destination are the same"));
    }
    let src = ops::stat(&mut c.db, &c.mount, path)?;
    let src_dir = src.kind == NodeType::Container;
    // a copy is always deep; Depth 0 of a collection is refused
    if !moving && ctx.depth("infinity") == "0" && src_dir {
        return Err(fault(400, "Depth: 0 COPY of a collection is not supported"));
    }
    if moving {
        require_unlocked(app, ctx, path, src_dir)?;
    }
    require_unlocked(app, ctx, &dst, false)?;
    // before the destination is cleared: a 412 must leave it as it was
    preconditions(ctx, Some(&etag(&src)), true, false)?;
    let existing = stat_opt(c, &dst)?;
    if let Some(d) = &existing {
        if !ctx.overwrite() {
            return Err(fault(412, "destination exists and Overwrite is F"));
        }
        // the engine allows same-name siblings: replace means clear first
        if d.kind == NodeType::Container {
            ops::remove_recursive(&mut c.db, &c.mount, &dst)?;
        } else {
            ops::remove(&mut c.db, &c.mount, &dst)?;
        }
    }
    let done = if moving {
        ops::move_(&mut c.db, &c.mount, path, &dst, false)
    } else {
        ops::copy(&mut c.db, &c.mount, path, &dst).map(|_| ())
    };
    match done {
        Ok(()) => Ok(respond(
            if existing.is_some() { 204 } else { 201 },
            &[],
            Vec::new(),
        )),
        Err(FsError::NotFound { .. }) => Err(fault(409, "destination parent does not exist")),
        Err(e) => Err(e.into()),
    }
}

fn lockdiscovery(lock: &DavLock, href: &str) -> String {
    let owner = if lock.owner_xml.is_empty() {
        String::new()
    } else {
        format!("<D:owner>{}</D:owner>", lock.owner_xml)
    };
    format!(
        "<D:lockdiscovery><D:activelock>\
         <D:locktype><D:write/></D:locktype>\
         <D:lockscope><D:exclusive/></D:lockscope>\
         <D:depth>{}</D:depth>{owner}\
         <D:timeout>Second-{}</D:timeout>\
         <D:locktoken><D:href>{}</D:href></D:locktoken>\
         <D:lockroot><D:href>{}</D:href></D:lockroot>\
         </D:activelock></D:lockdiscovery>",
        lock.depth,
        lock.timeout,
        esc(&lock.token),
        esc(href)
    )
}

/// The Timeout header: "Second-n", or "Infinite" as the longest allowed.
fn lock_timeout(ctx: &Ctx) -> Option<u64> {
    for part in ctx.header("timeout").unwrap_or("").split(',') {
        let part = part.trim().to_lowercase();
        if let Some(n) = part.strip_prefix("second-") {
            if let Ok(n) = n.parse() {
                return Some(n);
            }
            continue;
        }
        if part == "infinite" {
            return Some(MAX_TIMEOUT);
        }
    }
    None
}

fn lock_answer(status: u16, lock: &DavLock, href: &str) -> Response {
    respond(
        status,
        &[
            ("Content-Type", "application/xml".into()),
            ("Lock-Token", format!("<{}>", lock.token)),
        ],
        xml(&format!(
            "<D:prop xmlns:D=\"DAV:\">{}</D:prop>",
            lockdiscovery(lock, href)
        )),
    )
}

fn lock(app: &App, c: &mut Client, ctx: &Ctx, raw: &[u8]) -> Done<Response> {
    let depth = if ctx.depth("infinity") == "0" {
        "0"
    } else {
        "infinity"
    };
    let timeout = lock_timeout(ctx);
    // no body: a refresh of the lock the If: header names
    if raw.iter().all(u8::is_ascii_whitespace) {
        for token in ctx.tokens() {
            let Some(held) = app.dav.locks.get(&token) else {
                continue;
            };
            if held.volume != ctx.rec.id {
                continue;
            }
            if let Some(lk) = app.dav.locks.refresh(&token, timeout) {
                return Ok(lock_answer(200, &lk, &ctx.href(&lk.path, false)));
            }
        }
        return Err(fault(412, "no lock token to refresh"));
    }
    let doc = parse(raw)?;
    let root = doc.root_element();
    if root.tag_name().name() != "lockinfo" {
        return Err(fault(400, "body must be a DAV:lockinfo"));
    }
    let child = |name: &str| {
        elements(root)
            .find(|n| n.tag_name().name() == name && n.tag_name().namespace() == Some(DAV_NS))
    };
    if let Some(scope) = child("lockscope")
        && elements(scope).any(|n| n.tag_name().name() == "shared")
    {
        return Err(fault(409, "only exclusive locks are supported"));
    }
    let owner_xml = match child("owner") {
        Some(owner) => {
            let inner: String = elements(owner).map(serialise).collect();
            if inner.is_empty() {
                esc(&text_of(owner))
            } else {
                inner
            }
        }
        None => String::new(),
    };
    // a lock on an unmapped URL makes an empty file (RFC 4918 7.3)
    let path = &ctx.path;
    let (created, is_dir) = match stat_opt(c, path)? {
        Some(info) => (false, info.kind == NodeType::Container),
        None if path == "/" => return Err(fault(404, "not found")),
        None => match ops::create_entry(&mut c.db, &c.mount, path, Some(b""), Default::default()) {
            Ok(_) => (true, false),
            Err(FsError::NotFound { .. }) => {
                return Err(fault(409, "parent collection does not exist"));
            }
            Err(e) => return Err(e.into()),
        },
    };
    let lock = app
        .dav
        .locks
        .acquire(&ctx.rec.id, path, depth, owner_xml, timeout)
        .map_err(|held| fault(423, format!("locked by an existing lock on {}", held.0)))?;
    // the engine lock keeps the other frontends out
    if !is_dir {
        match ops::lock(&mut c.db, &c.mount, path, Some(lock.timeout as i64 * 1000)) {
            Ok(info) => app.dav.locks.set_engine_lock(&lock.token, info.id.0),
            Err(e) => {
                app.dav.locks.release(&lock.token);
                return Err(match e {
                    FsError::LockHeld { .. } => fault(423, "locked by another frontend"),
                    e => e.into(),
                });
            }
        }
    }
    Ok(lock_answer(
        if created { 201 } else { 200 },
        &lock,
        &ctx.href(path, is_dir),
    ))
}

fn unlock(app: &App, c: &mut Client, ctx: &Ctx) -> Done<Response> {
    let raw = ctx.header("lock-token").unwrap_or("").trim();
    let token = raw
        .strip_prefix('<')
        .and_then(|t| t.strip_suffix('>'))
        .unwrap_or(raw);
    if token.is_empty() {
        return Err(fault(400, "UNLOCK requires a Lock-Token header"));
    }
    let held = match app.dav.locks.get(token) {
        Some(l) if l.volume == ctx.rec.id => l,
        // 409, not 404: the resource is there, the lock is not
        _ => return Err(fault(409, "no such lock on this resource")),
    };
    app.dav.locks.release(token);
    if let Some(engine) = held.engine_lock {
        // expired or reclaimed already: the lock is gone either way
        let _ = ops::unlock(&mut c.db, &c.mount, &LockId(engine));
    }
    Ok(respond(204, &[], Vec::new()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paths_and_hrefs() {
        assert_eq!(norm_path("a/../../b/./c/", false), "/b/c");
        assert_eq!(norm_path("a%2520b", true), "/a%20b");
        assert_eq!(href("v", "/a b/c", true), "/dav/v/a%20b/c/");
        assert_eq!(href("v", "/", true), "/dav/v/");
    }

    #[test]
    fn dates() {
        assert_eq!(iso8601(0), "1970-01-01T00:00:00Z");
        assert_eq!(iso8601(1_787_659_200_000_000_000), "2026-08-25T12:00:00Z");
        assert_eq!(rfc1123(0), "Thu, 01 Jan 1970 00:00:00 GMT");
    }

    #[test]
    fn dead_keys_round_trip() {
        let k = dead_key("urn:a}b:c", "p");
        assert_eq!(dead_split(&k), ("urn:a}b:c".into(), "p".into()));
    }

    #[test]
    fn etag_lists() {
        let l = etag_list("\"a,b\", W/\"c,d\"").unwrap();
        assert_eq!(l, vec![(false, "a,b".into()), (true, "c,d".into())]);
        assert!(etag_matches(&l, Some("\"a,b\""), true));
        assert!(!etag_matches(&l, Some("\"c,d\""), true));
        assert!(etag_matches(&l, Some("\"c,d\""), false));
        assert!(etag_list(" * ").is_none());
    }
}
