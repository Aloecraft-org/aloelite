//! An S3-compatible frontend, scoped to what a replication client calls:
//! the port of `manager/s3.py`. A bucket is a volume's name (the first
//! volume of that name), addressed path-style at the server's root, or by
//! host name under ALOELITE_S3_VHOST_SUFFIX.
//!
//!   ListObjects (V1)   GET    /<bucket>?prefix=&delimiter=&marker=
//!   GetObject          GET    /<bucket>/<key>       (HEAD too)
//!   PutObject          PUT    /<bucket>/<key>
//!   CreateMultipart    POST   /<bucket>/<key>?uploads
//!   UploadPart         PUT    /<bucket>/<key>?partNumber=&uploadId=
//!   CompleteMultipart  POST   /<bucket>/<key>?uploadId=
//!   AbortMultipart     DELETE /<bucket>/<key>?uploadId=
//!   DeleteObject       DELETE /<bucket>/<key>
//!   DeleteObjects      POST   /<bucket>?delete
//!
//! Requests are signed with SigV4 (sigv4.rs) under an access key from the
//! environment, never the volume PIN, so an encrypted volume is served only
//! while something else has it unlocked. A volume mounted on the host is
//! not served while it is (409 InvalidBucketState). GET /s3 (`status`)
//! says what is served and what was done for each volume.
//!
//! Entry points:
//!   S3::from_env()          the frontend ALOELITE_S3 asks for, or why not
//!   serve(app, request)     every request the manager's own routes leave
//!   S3::status(app)         GET /s3
//!   S3::serves(..), S3::last_write(vid)   what the probes ask (health.rs)
//!   is_bucket_path(path)    whether a path is the frontend's (the gate)
//!
//! Configurable values:
//!   RESERVED_BUCKETS          first path segments the manager serves itself
//!   DEFAULT_MAX_KEYS, MAX_MAX_KEYS   a list page
//!   MAX_BODY_BYTES            one request body, read whole to be signed
//!   MULTIPART_STAGING_BODIES  bodies one multipart upload may stage
//!   NOT_SERVED                why a volume is not served, in the order asked
//!
//! Fan-out: `dispatch`, the one match from method and query to a call.

use std::collections::{BTreeMap, HashMap};
use std::sync::{Arc, Mutex, MutexGuard};

use axum::body::Body;
use axum::extract::{Request, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode};
use axum::response::Response;
use percent_encoding::{AsciiSet, CONTROLS, percent_decode_str, utf8_percent_encode};
use serde_json::{Value, json};

use aloelite_core::records::NodeInfo;
use aloelite_core::types::{NodeType, WriteMode};
use aloelite_core::{FsError, ops};

use crate::app::{App, FRONTEND_DIRECT, FRONTEND_FUSE, Shared, blocking};
use crate::registry::{self, Auth, Client, RegErr, lock_client};
use crate::sigv4::{self, Credentials};
use crate::state::now;
use crate::store::VolumeRecord;

pub const RESERVED_BUCKETS: &[&str] = &[
    "admin",
    "dav",
    "events",
    "filesystems",
    "health",
    "policy",
    "s3",
    "session",
    "shortcuts",
    "static",
    "users",
    "volumes",
];
pub const DEFAULT_MAX_KEYS: i64 = 1000;
pub const MAX_MAX_KEYS: i64 = 1000;
pub const MAX_BODY_BYTES: usize = 64 * 1024 * 1024;
pub const MULTIPART_STAGING_BODIES: usize = 16;
pub const NOT_SERVED: &[&str] = &["reserved", "shadowed", "scope", "host_mount", "locked"];

const STREAM_CHUNK: usize = 1024 * 1024;
const XMLNS: &str = "http://s3.amazonaws.com/doc/2006-03-01/";
/// What a Location keeps unescaped: Python's `quote(s)` (safe "/").
const LOCATION: &AsciiSet = &CONTROLS
    .add(b' ')
    .add(b'"')
    .add(b'#')
    .add(b'%')
    .add(b'<')
    .add(b'>')
    .add(b'?')
    .add(b'`')
    .add(b'{')
    .add(b'}')
    .add(b'|')
    .add(b'\\')
    .add(b'^')
    .add(b'[')
    .add(b']')
    .add(b'!')
    .add(b'$')
    .add(b'&')
    .add(b'\'')
    .add(b'(')
    .add(b')')
    .add(b'*')
    .add(b'+')
    .add(b',')
    .add(b':')
    .add(b';')
    .add(b'=')
    .add(b'@');

/// An S3 error, as S3 renders one.
pub struct S3Error {
    code: &'static str,
    message: String,
    status: u16,
    full: bool,
}

fn s3err(code: &'static str, message: impl Into<String>, status: u16) -> S3Error {
    S3Error {
        code,
        message: message.into(),
        status,
        full: false,
    }
}

type Done<T> = Result<T, S3Error>;

impl From<FsError> for S3Error {
    fn from(e: FsError) -> Self {
        translate(e)
    }
}

fn translate(e: FsError) -> S3Error {
    if registry::is_full(&e) {
        let mut f = s3err(
            "QuotaExceeded",
            "the drive is full: the host limits a drive's size (policy.max_drive_size), or its \
             disk is full",
            403,
        );
        f.full = true;
        return f;
    }
    match e {
        FsError::NotFound { .. } => s3err("NoSuchKey", "the specified key does not exist", 404),
        FsError::NotAnEntry { .. } | FsError::NotAContainer { .. } => s3err(
            "InvalidRequest",
            "a key on this path already exists as the other kind of node; the aloelite \
             backing store is a tree, so a key cannot be both an object and a prefix of other \
             objects",
            409,
        ),
        FsError::LockHeld { .. } => s3err(
            "OperationAborted",
            "another write to this key is in progress",
            409,
        ),
        e => s3err("InternalError", format!("{e}"), 500),
    }
}

// ---------------------------------------------------------------------------
// depth: what the frontend holds
// ---------------------------------------------------------------------------

#[derive(Clone, Default)]
struct Row {
    requests: i64,
    writes: i64,
    bytes_in: i64,
    reads: i64,
    bytes_out: i64,
    errors: i64,
    last_write: Option<f64>,
    last_read: Option<f64>,
    last_error: Option<(String, f64)>,
}

impl Row {
    fn json(&self) -> Value {
        json!({
            "requests": self.requests,
            "writes": self.writes,
            "bytes_in": self.bytes_in,
            "reads": self.reads,
            "bytes_out": self.bytes_out,
            "errors": self.errors,
            "last_write": self.last_write,
            "last_read": self.last_read,
            "last_error": self.last_error.as_ref().map(|(c, at)| json!({"code": c, "at": at})),
        })
    }
}

struct Upload {
    vid: String,
    key: String,
    metadata: BTreeMap<String, String>,
    parts: BTreeMap<u32, Vec<u8>>,
    bytes: usize,
}

pub struct S3 {
    credentials: HashMap<String, Credentials>,
    vhost_suffix: Option<String>,
    max_body: usize,
    since: f64,
    /// volume id (None: a request that named none) -> what was done
    activity: Mutex<HashMap<Option<String>, Row>>,
    uploads: Mutex<HashMap<String, Upload>>,
}

impl S3 {
    /// The frontend ALOELITE_S3 asks for, keyed from the environment; Ok(None)
    /// when it is not asked for, Err when it is and no key is set.
    pub fn from_env() -> Result<Option<S3>, String> {
        let on = std::env::var("ALOELITE_S3").is_ok_and(|v| !v.is_empty() && v != "0");
        if !on {
            return Ok(None);
        }
        let var = |n: &str| std::env::var(n).unwrap_or_default();
        let key = var("ALOELITE_S3_ACCESS_KEY").trim().to_owned();
        let mut secret = var("ALOELITE_S3_SECRET_KEY");
        let file = var("ALOELITE_S3_SECRET_FILE").trim().to_owned();
        if !file.is_empty() && secret.is_empty() {
            secret = std::fs::read_to_string(&file)
                .map_err(|e| format!("ALOELITE_S3_SECRET_FILE '{file}' could not be read: {e}"))?
                .trim()
                .to_owned();
        }
        if key.is_empty() || secret.is_empty() {
            return Err("S3 is enabled but no credentials are configured. Set \
                        ALOELITE_S3_ACCESS_KEY and ALOELITE_S3_SECRET_KEY (optionally \
                        ALOELITE_S3_BUCKETS as a comma-separated scope)."
                .into());
        }
        let scope: std::collections::HashSet<String> = var("ALOELITE_S3_BUCKETS")
            .split(',')
            .map(|b| b.trim().to_owned())
            .filter(|b| !b.is_empty())
            .collect();
        let buckets = (!scope.is_empty()).then_some(scope);
        let suffix = var("ALOELITE_S3_VHOST_SUFFIX")
            .trim_start_matches('.')
            .to_owned();
        Ok(Some(S3 {
            credentials: HashMap::from([(key, Credentials { secret, buckets })]),
            vhost_suffix: (!suffix.is_empty()).then_some(suffix),
            max_body: MAX_BODY_BYTES,
            since: now(),
            activity: Mutex::new(HashMap::new()),
            uploads: Mutex::new(HashMap::new()),
        }))
    }

    fn rows(&self) -> MutexGuard<'_, HashMap<Option<String>, Row>> {
        self.activity.lock().unwrap_or_else(|p| p.into_inner())
    }

    fn staged(&self) -> MutexGuard<'_, HashMap<String, Upload>> {
        self.uploads.lock().unwrap_or_else(|p| p.into_inner())
    }

    fn count(&self, vid: Option<&str>, f: impl FnOnce(&mut Row)) {
        f(self.rows().entry(vid.map(str::to_owned)).or_default());
    }

    fn row(&self, vid: Option<&str>) -> Value {
        self.rows()
            .get(&vid.map(str::to_owned))
            .cloned()
            .unwrap_or_default()
            .json()
    }

    /// GET /s3: how the frontend is addressed, what it stages, and for
    /// each volume its bucket, whether it is served and what was done.
    pub fn status(&self, app: &App) -> Value {
        let records = app.store.list();
        let (uploads, staged) = {
            let held = self.staged();
            (held.len(), held.values().map(|u| u.bytes).sum::<usize>())
        };
        let mut volumes = serde_json::Map::new();
        for rec in &records {
            let reason = self.bucket_state(app, rec, &records);
            let mut row = json!({
                "bucket": rec.name,
                "served": reason.is_none(),
                "reason": reason,
            });
            if let (Value::Object(o), Value::Object(counts)) = (&mut row, self.row(Some(&rec.id))) {
                o.extend(counts);
            }
            volumes.insert(rec.id.clone(), row);
        }
        json!({
            "enabled": true,
            "virtual_host_suffix": self.vhost_suffix,
            "max_body_bytes": self.max_body,
            "multipart": {
                "limit_bytes": self.max_body * MULTIPART_STAGING_BODIES,
                "uploads": uploads,
                "staged_bytes": staged,
            },
            "since": self.since,
            "unresolved": self.row(None),
            "volumes": volumes,
        })
    }

    /// Whether the volume is served as a bucket now.
    pub fn serves(&self, app: &App, rec: &VolumeRecord, records: &[VolumeRecord]) -> bool {
        self.bucket_state(app, rec, records).is_none()
    }

    /// When the volume was last written to through S3, since the start.
    pub fn last_write(&self, vid: &str) -> Option<f64> {
        self.rows().get(&Some(vid.to_owned()))?.last_write
    }

    /// Why a volume is not served, one of NOT_SERVED, or None: it is.
    fn bucket_state(
        &self,
        app: &App,
        rec: &VolumeRecord,
        records: &[VolumeRecord],
    ) -> Option<&'static str> {
        if RESERVED_BUCKETS.contains(&rec.name.as_str()) {
            return Some(NOT_SERVED[0]); // reserved
        }
        if bucket_volume(records, &rec.name).is_some_and(|first| first.id != rec.id) {
            return Some(NOT_SERVED[1]); // shadowed
        }
        if !self.credentials.values().any(|c| c.may_access(&rec.name)) {
            return Some(NOT_SERVED[2]); // scope
        }
        if host_mounted(rec) {
            return Some(NOT_SERVED[3]); // host_mount
        }
        if rec.encrypted && !app.registry.is_unlocked(&rec.id) {
            return Some(NOT_SERVED[4]); // locked
        }
        None
    }
}

fn bucket_volume<'a>(records: &'a [VolumeRecord], bucket: &str) -> Option<&'a VolumeRecord> {
    records.iter().find(|r| r.name == bucket)
}

fn host_mounted(rec: &VolumeRecord) -> bool {
    rec.mounted && rec.frontend.as_deref() == Some(FRONTEND_FUSE)
}

/// Whether a path is the frontend's: its first segment is not one the
/// manager serves itself.
pub fn is_bucket_path(path: &str) -> bool {
    let first = path.trim_start_matches('/').split('/').next().unwrap_or("");
    !first.is_empty() && !RESERVED_BUCKETS.contains(&first)
}

// ---------------------------------------------------------------------------
// depth: the request
// ---------------------------------------------------------------------------

struct Ctx {
    method: String,
    path: String,
    query: HashMap<String, String>,
    headers: HeaderMap,
    bucket: String,
    key: String,
}

fn decode(s: &str) -> String {
    percent_decode_str(s).decode_utf8_lossy().into_owned()
}

fn query_map(raw: &str) -> HashMap<String, String> {
    raw.split('&')
        .filter(|p| !p.is_empty())
        .map(|p| {
            let (k, v) = p.split_once('=').unwrap_or((p, ""));
            (decode(&k.replace('+', " ")), decode(&v.replace('+', " ")))
        })
        .collect()
}

/// (bucket, key), by host name under the suffix, else from the path.
fn split_target(s3: &S3, headers: &HeaderMap, path: &str) -> Done<(String, String)> {
    let trimmed = path.trim_start_matches('/');
    let (first, rest) = trimmed.split_once('/').unwrap_or((trimmed, ""));
    let host = headers
        .get("host")
        .and_then(|h| h.to_str().ok())
        .unwrap_or("")
        .split(':')
        .next()
        .unwrap_or("");
    if let Some(suffix) = &s3.vhost_suffix
        && let Some(bucket) = host.strip_suffix(&format!(".{suffix}"))
    {
        return Ok((bucket.to_owned(), trimmed.trim_matches('/').to_owned()));
    }
    if first.is_empty() {
        return Err(s3err("InvalidBucketName", "no bucket in the request", 400));
    }
    Ok((first.to_owned(), rest.trim_matches('/').to_owned()))
}

fn norm_key(raw: &str) -> String {
    let parts: Vec<&str> = raw
        .split('/')
        .filter(|p| !p.is_empty() && *p != "." && *p != "..")
        .collect();
    format!("/{}", parts.join("/"))
}

fn esc(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
}

fn s3_etag(info: &NodeInfo) -> String {
    match info.version {
        Some(v) => format!("\"{}-{v}\"", info.id.0),
        None => format!("\"{}\"", info.id.0),
    }
}

/// `YYYY-MM-DDTHH:MM:SS.mmmZ` of an engine time (nanoseconds).
fn iso8601(ns: i64) -> String {
    let ms = ns.div_euclid(1_000_000);
    let secs = ms.div_euclid(1000);
    let days = secs.div_euclid(86400);
    let rem = secs.rem_euclid(86400);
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
        "{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}.{:03}Z",
        rem / 3600,
        rem % 3600 / 60,
        rem % 60,
        ms.rem_euclid(1000)
    )
}

fn modified(info: &NodeInfo) -> String {
    iso8601(if info.modified_at != 0 {
        info.modified_at
    } else {
        info.created_at
    })
}

fn respond(status: u16, headers: Vec<(String, String)>, body: Vec<u8>) -> Response {
    let mut r = Response::new(Body::from(body));
    *r.status_mut() = StatusCode::from_u16(status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
    for (k, v) in headers {
        if let (Ok(k), Ok(v)) = (
            axum::http::HeaderName::from_bytes(k.as_bytes()),
            HeaderValue::from_str(&v),
        ) {
            r.headers_mut().insert(k, v);
        }
    }
    r
}

fn xml(body: String) -> Response {
    respond(
        200,
        vec![("Content-Type".into(), "application/xml".into())],
        format!("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n{body}").into_bytes(),
    )
}

fn request_id() -> String {
    let mut b = [0u8; 16];
    getrandom::getrandom(&mut b).expect("the system's random source");
    hex::encode(b)
}

fn error_response(e: &S3Error, resource: &str) -> Response {
    let body = format!(
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<Error><Code>{}</Code><Message>{}</Message>\
         <Resource>{}</Resource><RequestId>{}</RequestId></Error>",
        esc(e.code),
        esc(&e.message),
        esc(resource),
        request_id()
    );
    respond(
        e.status,
        vec![("Content-Type".into(), "application/xml".into())],
        body.into_bytes(),
    )
}

/// What a PUT or a multipart start asks to keep: its Content-Type and
/// x-amz-meta-* headers.
fn request_metadata(headers: &HeaderMap) -> BTreeMap<String, String> {
    let mut meta = BTreeMap::new();
    for (name, value) in headers {
        let Ok(v) = value.to_str() else { continue };
        let low = name.as_str();
        if low == "content-type" {
            meta.insert("s3:content-type".into(), v.to_owned());
        } else if let Some(m) = low.strip_prefix("x-amz-meta-") {
            meta.insert(format!("s3:meta:{m}"), v.to_owned());
        }
    }
    meta
}

// ---------------------------------------------------------------------------
// depth: the entry point and the dispatch
// ---------------------------------------------------------------------------

pub async fn serve(State(app): State<Shared>, request: Request) -> Response {
    let Some(s3) = app.s3.as_ref() else {
        return crate::app::error(404, "not found");
    };
    let (parts, body) = request.into_parts();
    let raw_path = parts.uri.path().to_owned();
    let path = decode(&raw_path);
    let raw_query = parts.uri.query().unwrap_or("").to_owned();
    let method = parts.method.as_str().to_owned();
    let headers = parts.headers;
    let mut rec: Option<VolumeRecord> = None;
    let out = run(
        &app, s3, &method, &path, &raw_query, headers, body, &mut rec,
    )
    .await;
    match out {
        Ok(r) => r,
        Err(e) => {
            if e.full
                && let Some(r) = &rec
            {
                reclaim(&app, r);
            }
            let vid = rec.as_ref().map(|r| r.id.clone());
            let vid = match vid {
                Some(v) => Some(v),
                None => {
                    // a request refused before its bucket resolved is the
                    // volume's it named, or nobody's
                    let named = bucket_volume(&app.store.list(), &first_segment(&path))
                        .map(|r| r.id.clone());
                    s3.count(named.as_deref(), |r| r.requests += 1);
                    named
                }
            };
            s3.count(vid.as_deref(), |r| {
                r.errors += 1;
                r.last_error = Some((e.code.to_owned(), now()));
            });
            error_response(&e, &path)
        }
    }
}

fn first_segment(path: &str) -> String {
    path.trim_start_matches('/')
        .split('/')
        .next()
        .unwrap_or("")
        .to_owned()
}

#[allow(clippy::too_many_arguments)]
async fn run(
    app: &Shared,
    s3: &S3,
    method: &str,
    path: &str,
    raw_query: &str,
    headers: HeaderMap,
    body: Body,
    rec_out: &mut Option<VolumeRecord>,
) -> Done<Response> {
    let data = if matches!(method, "PUT" | "POST") {
        match axum::body::to_bytes(body, s3.max_body + 1).await {
            Ok(b) if b.len() <= s3.max_body => b.to_vec(),
            _ => {
                return Err(s3err(
                    "EntityTooLarge",
                    format!(
                        "request body exceeds this endpoint's limit of {} bytes",
                        s3.max_body
                    ),
                    400,
                ));
            }
        }
    } else {
        Vec::new()
    };
    let creds = sigv4::verify(
        method,
        path,
        raw_query,
        &headers,
        &sigv4::sha256_hex(&data),
        |k| s3.credentials.get(k).cloned(),
        now() as i64,
    )
    .map_err(|e| s3err(e.code, e.message, e.status))?;
    let (bucket, key) = split_target(s3, &headers, path)?;
    if RESERVED_BUCKETS.contains(&bucket.as_str()) {
        return Err(s3err(
            "InvalidBucketName",
            format!(
                "'{bucket}' is reserved by the manager's own API and cannot be served as a \
                 bucket"
            ),
            400,
        ));
    }
    let records = app.store.list();
    let rec = bucket_volume(&records, &bucket).cloned().ok_or_else(|| {
        s3err(
            "NoSuchBucket",
            format!("no volume is named '{bucket}'"),
            404,
        )
    })?;
    *rec_out = Some(rec.clone());
    s3.count(Some(&rec.id), |r| r.requests += 1);
    let client = {
        let a = app.clone();
        let (rec, creds) = (rec.clone(), creds.clone());
        blocking(move || session(&a, &rec, &creds)).await?
    };
    let ctx = Ctx {
        method: method.to_owned(),
        path: path.to_owned(),
        query: query_map(raw_query),
        headers,
        bucket,
        key,
    };
    let a = app.clone();
    on_client(client, move |c| dispatch(&a, c, &rec, &ctx, data)).await
}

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

/// The volume's shared session, opened for a plain volume if need be. An
/// encrypted one must be unlocked already: there is no PIN to ask for.
fn session(app: &App, rec: &VolumeRecord, creds: &Credentials) -> Done<Arc<Mutex<Client>>> {
    if !creds.may_access(&rec.name) {
        return Err(s3err(
            "AccessDenied",
            format!("this access key may not address '{}'", rec.name),
            403,
        ));
    }
    if host_mounted(rec) {
        return Err(s3err(
            "InvalidBucketState",
            format!(
                "volume '{}' is mounted on the host and is not served here while it is; \
                 unmount it to replicate to it",
                rec.name
            ),
            409,
        ));
    }
    if !app.registry.is_unlocked(&rec.id) {
        if rec.encrypted {
            return Err(s3err(
                "AccessDenied",
                format!(
                    "volume '{}' is encrypted and locked; unlock it through the manager API \
                     before replicating to it",
                    rec.name
                ),
                403,
            ));
        }
        let path = app.store.sqlite_path_of(rec).unwrap_or_default();
        match app.registry.unlock(rec, None, &path, None) {
            Ok(_) | Err(RegErr::AlreadyMounted) => {}
            Err(_) => {
                return Err(s3err(
                    "InternalError",
                    "the volume could not be opened",
                    500,
                ));
            }
        }
    }
    mark_mounted(app, rec);
    app.registry
        .client(&rec.id, Auth::Shared)
        .map_err(|_| s3err("InternalError", "the volume could not be opened", 500))
}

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

fn reclaim(app: &App, rec: &VolumeRecord) {
    if let Ok(c) = app.registry.client(&rec.id, Auth::Shared) {
        let mut c = lock_client(&c);
        let Client { db, volume, .. } = &mut *c;
        let _ = ops::prune_content(db, Some(volume));
    }
}

fn dispatch(
    app: &App,
    c: &mut Client,
    rec: &VolumeRecord,
    ctx: &Ctx,
    data: Vec<u8>,
) -> Done<Response> {
    let s3 = app.s3.as_ref().expect("serve checked");
    let has = |k: &str| ctx.query.contains_key(k);
    let key = ctx.key.as_str();
    match ctx.method.as_str() {
        "GET" if key.is_empty() => list(c, rec, ctx),
        "GET" => get(s3, c, rec, key, true),
        "HEAD" if key.is_empty() => Ok(respond(200, Vec::new(), Vec::new())),
        "HEAD" => get(s3, c, rec, key, false),
        "PUT" if has("uploadId") && has("partNumber") => upload_part(s3, rec, ctx, &data),
        "PUT" => {
            let path = norm_key(key);
            let size = data.len();
            write(c, &path, &data, request_metadata(&ctx.headers))?;
            s3.count(Some(&rec.id), |r| {
                r.writes += 1;
                r.bytes_in += size as i64;
                r.last_write = Some(now());
            });
            let info = ops::stat(&mut c.db, &c.mount, &path)?;
            Ok(respond(
                200,
                vec![("ETag".into(), s3_etag(&info))],
                Vec::new(),
            ))
        }
        "POST" if has("delete") && key.is_empty() => delete_batch(c, &data),
        "POST" if has("uploads") => {
            let id = request_id();
            s3.staged().insert(
                id.clone(),
                Upload {
                    vid: rec.id.clone(),
                    key: key.to_owned(),
                    metadata: request_metadata(&ctx.headers),
                    parts: BTreeMap::new(),
                    bytes: 0,
                },
            );
            Ok(xml(format!(
                "<InitiateMultipartUploadResult xmlns=\"{XMLNS}\"><Bucket>{}</Bucket>\
                 <Key>{}</Key><UploadId>{id}</UploadId></InitiateMultipartUploadResult>",
                esc(&rec.name),
                esc(key)
            )))
        }
        "POST" if has("uploadId") => complete(s3, c, rec, ctx, &data),
        "POST" => Err(s3err("InvalidRequest", "unsupported POST", 400)),
        "DELETE" if has("uploadId") => {
            let mut staged = s3.staged();
            upload_of(&staged, &ctx.query["uploadId"], &rec.id, key)?;
            staged.remove(&ctx.query["uploadId"]);
            Ok(respond(204, Vec::new(), Vec::new()))
        }
        "DELETE" => {
            match ops::remove(&mut c.db, &c.mount, &norm_key(key)) {
                Ok(()) => {}
                Err(e) => {
                    let e = translate(e);
                    if e.code != "NoSuchKey" {
                        return Err(e);
                    }
                }
            }
            Ok(respond(204, Vec::new(), Vec::new()))
        }
        _ => Err(s3err("MethodNotAllowed", "unsupported method", 405)),
    }
}

// ---------------------------------------------------------------------------
// depth: the calls
// ---------------------------------------------------------------------------

/// Every entry at or under `path`, as (key, path). Containers are not
/// objects.
fn walk(c: &mut Client, path: &str, out: &mut Vec<(String, String)>) {
    let Ok(entries) = ops::list(&mut c.db, &c.mount, path) else {
        return;
    };
    for e in entries {
        if !e.visible {
            continue;
        }
        let child = format!("{}/{}", path.trim_end_matches('/'), e.name);
        if e.kind == NodeType::Container {
            walk(c, &child, out);
        } else {
            out.push((child.trim_start_matches('/').to_owned(), child));
        }
    }
}

fn list(c: &mut Client, rec: &VolumeRecord, ctx: &Ctx) -> Done<Response> {
    let arg = |k: &str| ctx.query.get(k).cloned().unwrap_or_default();
    let (prefix, delimiter, marker) = (arg("prefix"), arg("delimiter"), arg("marker"));
    let max_keys = match ctx.query.get("max-keys") {
        None => DEFAULT_MAX_KEYS,
        Some(v) => v
            .parse::<i64>()
            .map_err(|_| s3err("InvalidArgument", "max-keys must be an integer", 400))?,
    };
    if max_keys < 0 {
        return Err(s3err(
            "InvalidArgument",
            "max-keys must not be negative",
            400,
        ));
    }
    let max_keys = max_keys.min(MAX_MAX_KEYS);
    let root = match prefix.rsplit_once('/') {
        Some((dir, _)) => norm_key(dir),
        None => "/".into(),
    };
    let mut found = Vec::new();
    walk(c, &root, &mut found);
    let mut keys: Vec<String> = found
        .into_iter()
        .map(|(k, _)| k)
        .filter(|k| k.starts_with(&prefix))
        .collect();
    keys.sort();
    let mut contents = String::new();
    let mut common = String::new();
    let mut seen = std::collections::HashSet::new();
    let (mut truncated, mut next_marker, mut emitted) = (false, String::new(), 0i64);
    for key in keys {
        if !marker.is_empty() && key <= marker {
            continue;
        }
        if !delimiter.is_empty() {
            let rest = &key[prefix.len()..];
            if let Some(idx) = rest.find(&delimiter) {
                let group = format!("{prefix}{}", &rest[..idx + delimiter.len()]);
                if seen.contains(&group) {
                    continue;
                }
                if emitted >= max_keys {
                    truncated = true;
                    next_marker = key;
                    break;
                }
                common += &format!(
                    "<CommonPrefixes><Prefix>{}</Prefix></CommonPrefixes>",
                    esc(&group)
                );
                seen.insert(group);
                emitted += 1;
                next_marker = key;
                continue;
            }
        }
        if emitted >= max_keys {
            truncated = true;
            break;
        }
        let info = ops::stat(&mut c.db, &c.mount, &norm_key(&key))?;
        contents += &format!(
            "<Contents><Key>{}</Key><LastModified>{}</LastModified><ETag>{}</ETag>\
             <Size>{}</Size><StorageClass>STANDARD</StorageClass></Contents>",
            esc(&key),
            modified(&info),
            esc(&s3_etag(&info)),
            info.size.unwrap_or(0)
        );
        emitted += 1;
        next_marker = key;
    }
    let next = if truncated && !delimiter.is_empty() {
        format!("<NextMarker>{}</NextMarker>", esc(&next_marker))
    } else {
        String::new()
    };
    Ok(xml(format!(
        "<ListBucketResult xmlns=\"{XMLNS}\"><Name>{}</Name><Prefix>{}</Prefix>\
         <Marker>{}</Marker><MaxKeys>{max_keys}</MaxKeys><Delimiter>{}</Delimiter>\
         <IsTruncated>{truncated}</IsTruncated>{next}{contents}{common}</ListBucketResult>",
        esc(&rec.name),
        esc(&prefix),
        esc(&marker),
        esc(&delimiter),
    )))
}

fn get(s3: &S3, c: &mut Client, rec: &VolumeRecord, key: &str, body: bool) -> Done<Response> {
    let path = norm_key(key);
    let info = ops::stat(&mut c.db, &c.mount, &path)?;
    if info.kind == NodeType::Container {
        return Err(s3err("NoSuchKey", "the specified key does not exist", 404));
    }
    let size = info.size.unwrap_or(0);
    let mut headers: Vec<(String, String)> = vec![
        ("ETag".into(), s3_etag(&info)),
        ("Last-Modified".into(), modified(&info)),
        ("Content-Length".into(), size.to_string()),
        ("Accept-Ranges".into(), "bytes".into()),
        ("x-amz-request-id".into(), request_id()),
        (
            "Content-Type".into(),
            info.metadata
                .get("s3:content-type")
                .cloned()
                .unwrap_or_else(|| "application/octet-stream".into()),
        ),
    ];
    for (k, v) in &info.metadata {
        if let Some(m) = k.strip_prefix("s3:meta:") {
            headers.push((format!("x-amz-meta-{m}"), v.clone()));
        }
    }
    if !body {
        return Ok(respond(200, headers, Vec::new()));
    }
    let data = ops::read_all(&mut c.db, &c.mount, &path)?;
    let n = data.len() as i64;
    s3.count(Some(&rec.id), |r| {
        r.reads += 1;
        r.bytes_out += n;
        r.last_read = Some(now());
    });
    Ok(respond(200, headers, data))
}

/// Write an object whole: its parents made, the bytes, then its metadata.
/// A write that fails leaves the key as it was.
fn write(c: &mut Client, path: &str, data: &[u8], meta: BTreeMap<String, String>) -> Done<()> {
    let segs: Vec<&str> = path.split('/').filter(|s| !s.is_empty()).collect();
    for i in 1..segs.len() {
        let parent = format!("/{}", segs[..i].join("/"));
        if !ops::exists(&mut c.db, &c.mount, &parent)? {
            ops::create_container(&mut c.db, &c.mount, &parent, Default::default())?;
        }
    }
    let is_new = !ops::exists(&mut c.db, &c.mount, path)?;
    let mut d = ops::open_write(&mut c.db, &c.mount, path, WriteMode::Truncate, None)?;
    let wrote = (|| -> Result<(), FsError> {
        for chunk in data.chunks(STREAM_CHUNK) {
            d.write(&mut c.db, chunk)?;
        }
        d.close(&mut c.db)
    })();
    if let Err(e) = wrote {
        let _ = d.abort(&mut c.db);
        if is_new {
            let _ = ops::purge(&mut c.db, &c.mount, path);
        }
        return Err(e.into());
    }
    if !meta.is_empty() {
        ops::set_metadata(&mut c.db, &c.mount, path, &meta)?;
    }
    Ok(())
}

fn child_text(n: roxmltree::Node<'_, '_>, name: &str) -> Option<String> {
    n.children()
        .find(|c| c.is_element() && c.tag_name().name() == name)
        .map(|c| {
            c.descendants()
                .filter(|d| d.is_text())
                .filter_map(|d| d.text())
                .collect()
        })
}

fn parse(data: &[u8], what: &str) -> Done<String> {
    if data
        .windows(9)
        .any(|w| w.eq_ignore_ascii_case(b"<!DOCTYPE"))
    {
        return Err(s3err(
            "MalformedXML",
            format!("the {what} request is not valid XML"),
            400,
        ));
    }
    String::from_utf8(data.to_vec()).map_err(|_| {
        s3err(
            "MalformedXML",
            format!("the {what} request is not valid XML"),
            400,
        )
    })
}

fn delete_batch(c: &mut Client, data: &[u8]) -> Done<Response> {
    let text = parse(data, "delete")?;
    let doc = roxmltree::Document::parse(&text)
        .map_err(|_| s3err("MalformedXML", "the delete request is not valid XML", 400))?;
    let root = doc.root_element();
    let quiet = child_text(root, "Quiet").is_some_and(|q| q.eq_ignore_ascii_case("true"));
    let mut parts = String::new();
    let mut errors = String::new();
    for obj in root
        .descendants()
        .filter(|n| n.is_element() && n.tag_name().name().ends_with("Object"))
    {
        let Some(key) = child_text(obj, "Key").filter(|k| !k.is_empty()) else {
            continue;
        };
        let gone = match ops::remove(&mut c.db, &c.mount, &norm_key(&key)) {
            Ok(()) => Ok(()),
            Err(e) => {
                // deleting a missing key is a success in S3
                let e = translate(e);
                if e.code == "NoSuchKey" {
                    Ok(())
                } else {
                    Err(e)
                }
            }
        };
        match gone {
            Ok(()) if !quiet => parts += &format!("<Deleted><Key>{}</Key></Deleted>", esc(&key)),
            Ok(()) => {}
            Err(e) => {
                errors += &format!(
                    "<Error><Key>{}</Key><Code>{}</Code><Message>{}</Message></Error>",
                    esc(&key),
                    esc(e.code),
                    esc(&e.message)
                )
            }
        }
    }
    Ok(xml(format!(
        "<DeleteResult xmlns=\"{XMLNS}\">{parts}{errors}</DeleteResult>"
    )))
}

fn upload_of<'a>(
    staged: &'a HashMap<String, Upload>,
    id: &str,
    vid: &str,
    key: &str,
) -> Done<&'a Upload> {
    staged
        .get(id)
        .filter(|u| u.vid == vid && u.key == key)
        .ok_or_else(|| {
            s3err(
                "NoSuchUpload",
                "the specified upload does not exist, or does not belong to this key",
                404,
            )
        })
}

fn part_etag(data: &[u8]) -> String {
    format!("\"{}\"", &sigv4::sha256_hex(data)[..32])
}

fn upload_part(s3: &S3, rec: &VolumeRecord, ctx: &Ctx, data: &[u8]) -> Done<Response> {
    let number: u32 = ctx.query["partNumber"]
        .parse()
        .map_err(|_| s3err("InvalidArgument", "partNumber must be an integer", 400))?;
    if !(1..=10000).contains(&number) {
        return Err(s3err("InvalidArgument", "partNumber must be 1..10000", 400));
    }
    let limit = s3.max_body * MULTIPART_STAGING_BODIES;
    let mut staged = s3.staged();
    let id = &ctx.query["uploadId"];
    upload_of(&staged, id, &rec.id, &ctx.key)?;
    let up = staged.get_mut(id).expect("checked above");
    let previous = up.parts.get(&number).map_or(0, Vec::len);
    let grown = up.bytes - previous + data.len();
    if grown > limit {
        return Err(s3err(
            "EntityTooLarge",
            format!("the multipart upload exceeds this endpoint's staging limit of {limit} bytes"),
            400,
        ));
    }
    up.parts.insert(number, data.to_vec());
    up.bytes = grown;
    Ok(respond(
        200,
        vec![("ETag".into(), part_etag(data))],
        Vec::new(),
    ))
}

fn complete(s3: &S3, c: &mut Client, rec: &VolumeRecord, ctx: &Ctx, data: &[u8]) -> Done<Response> {
    let mut wanted: Vec<(u32, String)> = Vec::new();
    if !data.is_empty() {
        let text = parse(data, "complete")?;
        let doc = roxmltree::Document::parse(&text)
            .map_err(|_| s3err("MalformedXML", "the complete request is not valid XML", 400))?;
        for part in doc
            .descendants()
            .filter(|n| n.is_element() && n.tag_name().name().ends_with("Part"))
        {
            if let Some(num) = child_text(part, "PartNumber").filter(|n| !n.is_empty()) {
                let num = num
                    .trim()
                    .parse()
                    .map_err(|_| s3err("InvalidArgument", "PartNumber must be an integer", 400))?;
                wanted.push((num, child_text(part, "ETag").unwrap_or_default()));
            }
        }
    }
    let id = ctx.query["uploadId"].clone();
    let (body, metadata) = {
        let mut staged = s3.staged();
        let up = upload_of(&staged, &id, &rec.id, &ctx.key)?;
        if wanted.is_empty() {
            return Err(s3err("InvalidRequest", "no parts were listed", 400));
        }
        if wanted.windows(2).any(|w| w[0].0 > w[1].0) {
            return Err(s3err(
                "InvalidPartOrder",
                "parts must be listed in ascending order",
                400,
            ));
        }
        let mut body = Vec::new();
        for (number, tag) in &wanted {
            let Some(part) = up.parts.get(number) else {
                return Err(s3err(
                    "InvalidPart",
                    format!("part {number} was never uploaded"),
                    400,
                ));
            };
            if !tag.is_empty() && tag.trim_matches('"') != part_etag(part).trim_matches('"') {
                return Err(s3err(
                    "InvalidPart",
                    format!("the etag for part {number} does not match the staged bytes"),
                    400,
                ));
            }
            body.extend_from_slice(part);
        }
        let metadata = up.metadata.clone();
        staged.remove(&id);
        (body, metadata)
    };
    let path = norm_key(&ctx.key);
    let size = body.len();
    write(c, &path, &body, metadata)?;
    s3.count(Some(&rec.id), |r| {
        r.writes += 1;
        r.bytes_in += size as i64;
        r.last_write = Some(now());
    });
    let info = ops::stat(&mut c.db, &c.mount, &path)?;
    let location = utf8_percent_encode(&format!("/{}/{}", rec.name, ctx.key), LOCATION).to_string();
    let _ = (&ctx.bucket, &ctx.path);
    Ok(xml(format!(
        "<CompleteMultipartUploadResult xmlns=\"{XMLNS}\"><Location>{}</Location>\
         <Bucket>{}</Bucket><Key>{}</Key><ETag>{}</ETag></CompleteMultipartUploadResult>",
        esc(&location),
        esc(&rec.name),
        esc(&ctx.key),
        esc(&s3_etag(&info))
    )))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keys_and_paths() {
        assert_eq!(norm_key("a//b/./../c"), "/a/b/c");
        assert!(is_bucket_path("/backups/x") && !is_bucket_path("/volumes/x"));
        assert!(!is_bucket_path("/"));
    }

    #[test]
    fn times_carry_milliseconds() {
        assert_eq!(iso8601(1_500_000_000), "1970-01-01T00:00:01.500Z");
    }
}
