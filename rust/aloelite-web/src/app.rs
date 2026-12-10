//! What every route shares: the server's state, who is asking, the
//! host's policy, the history, and the shapes of an answer.
//!
//! Entry points:
//!   App                         the server's state, one per process
//!   App::may / refused          policy.* for the caller
//!   App::note(..)               one event in the history
//!   App::volume_item / drive_*  a volume and a drive as the lists give them
//!   Req                         the parts of a request a route reads
//!   json / error / empty        answers
//!   blocking(f)                 engine work, off the async threads
//!
//! Configurable values:
//!   POLICY_WHO        each who-may setting and the words its refusal ends in
//!   DAV_PREFIX        where WebDAV is served
//!   HOST_MNT_PREFIX   where the host sees a FUSE mount (container layout)
//!   MOUNTS_OFF        why this build makes no host mount
//!
//! Fan-out: none here; routes.rs is the route table.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;

use axum::body::Body;
use axum::http::{HeaderMap, HeaderValue, Method, StatusCode, header};
use axum::response::{IntoResponse, Response};
use serde_json::{Value, json};

use crate::config::{self, Config};
use crate::registry::{self, Registry};
use crate::state::{Event, State};
use crate::store::{self, FilesystemRecord, Store, VolumeRecord};

pub const POLICY_WHO: &[(&str, &str)] = &[
    ("policy.create_drive", "create a drive"),
    ("policy.import_drive", "import a drive"),
    ("policy.download_drive", "download a drive"),
    ("policy.volume_settings", "change a volume's settings"),
    ("policy.webdav", "change WebDAV settings"),
];
pub const DAV_PREFIX: &str = "/dav";
pub const HOST_MNT_PREFIX: &str = "/mnt/aloelite";
pub const MOUNTS_OFF: &str = "FUSE mounts are off: start with --fuse";

pub const FRONTEND_DIRECT: &str = "direct";
pub const FRONTEND_FUSE: &str = "fuse";

/// Where the server listens, for GET /health/status and /health/detail.
#[derive(Clone)]
pub struct Listen {
    pub host: String,
    pub port: u16,
    pub tls: Option<String>,
    /// when the certificate it serves expires, in Unix seconds
    pub not_after: Option<f64>,
}

pub struct App {
    pub root: PathBuf,
    pub store: Store,
    pub registry: Registry,
    pub state: State,
    pub config: Config,
    pub started: f64,
    pub listen: Option<Listen>,
    /// auth_mode=cookie: an encrypted volume is per client.
    pub cookie_auth: bool,
    /// The host's switch for the WebDAV frontend.
    pub webdav: bool,
    /// WebDAV's PIN cache and locks.
    pub dav: crate::dav::Dav,
    /// the S3 frontend, when ALOELITE_S3 turns it on
    pub s3: Option<crate::s3::S3>,
    pub preflight: Vec<Value>,
    /// Sign-in: off until the host configures an admin.
    pub users: crate::users::Users,
    /// FUSE mounts on the host (--mount-dir), or none.
    pub mounts: crate::mounts::Supervisor,
    /// The probes' last picture and the request counts (health.rs).
    pub health: crate::health::Health,
}

pub type Shared = Arc<App>;

/// The parts of a request a route reads.
pub struct Req {
    pub method: Method,
    pub headers: HeaderMap,
    pub query: HashMap<String, String>,
    /// Whoever is signed in, as the gate in routes.rs found them.
    pub user: Option<crate::users::User>,
}

impl Req {
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers.get(name).and_then(|v| v.to_str().ok())
    }

    pub fn arg(&self, name: &str) -> Option<&str> {
        self.query.get(name).map(String::as_str)
    }

    pub fn cookie(&self, name: &str) -> Option<String> {
        for raw in self.headers.get_all(header::COOKIE) {
            for pair in raw.to_str().unwrap_or("").split(';') {
                let (k, v) = pair.split_once('=').unwrap_or((pair, ""));
                if k.trim() == name {
                    return Some(v.trim().trim_matches('"').to_owned());
                }
            }
        }
        None
    }

    pub fn content_length(&self) -> Option<u64> {
        self.header("content-length").and_then(|v| v.parse().ok())
    }

    /// Bearer header first, the cookie second.
    pub fn client_token(&self, vid: &str) -> Option<String> {
        self.header("x-aloelite-token")
            .filter(|t| !t.is_empty())
            .map(str::to_owned)
            .or_else(|| self.cookie(&cookie_name(vid)))
    }

    /// The header a cross-site form cannot set.
    pub fn has_custom_header(&self) -> bool {
        self.header("x-aloelite") == Some("1")
            || self
                .header("x-aloelite-token")
                .is_some_and(|t| !t.is_empty())
    }

    /// A state change carried by a cookie alone must bring X-Aloelite: 1.
    pub fn csrf_ok(&self) -> bool {
        if self
            .header("x-aloelite-token")
            .is_some_and(|t| !t.is_empty())
        {
            return true;
        }
        matches!(self.method, Method::GET | Method::HEAD | Method::OPTIONS)
            || self.header("x-aloelite") == Some("1")
    }
}

pub fn cookie_name(vid: &str) -> String {
    format!("aloe_m_{vid}")
}

// ---------------------------------------------------------------------------
// depth: answers
// ---------------------------------------------------------------------------

pub fn json(status: u16, body: Value) -> Response {
    let mut text = serde_json::to_vec(&body).unwrap_or_default();
    text.push(b'\n');
    let mut r = Response::new(Body::from(text));
    *r.status_mut() = StatusCode::from_u16(status).unwrap_or(StatusCode::OK);
    r.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/json"),
    );
    r
}

pub fn error(status: u16, msg: impl Into<String>) -> Response {
    json(status, json!({ "error": msg.into() }))
}

pub fn empty(status: u16) -> Response {
    let mut r = Response::new(Body::empty());
    *r.status_mut() = StatusCode::from_u16(status).unwrap_or(StatusCode::NO_CONTENT);
    r.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/html; charset=utf-8"),
    );
    r
}

pub fn set_cookie(r: &mut Response, value: String) {
    if let Ok(v) = HeaderValue::from_str(&value) {
        r.headers_mut().append(header::SET_COOKIE, v);
    }
}

pub fn session_cookie(vid: &str, token: &str, secure: bool) -> String {
    format!(
        "{}={token}; {}HttpOnly; Path=/volumes; SameSite=Lax",
        cookie_name(vid),
        if secure { "Secure; " } else { "" }
    )
}

pub fn expired_cookie(name: &str, path: &str) -> String {
    format!("{name}=; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Max-Age=0; Path={path}")
}

/// A request body as JSON, or Null where it is not JSON (Flask's
/// get_json(silent=True)).
pub fn body_json(bytes: &[u8]) -> Value {
    serde_json::from_slice(bytes).unwrap_or(Value::Null)
}

/// `body.get(key)` for a body that may not be an object.
pub fn field<'a>(body: &'a Value, key: &str) -> &'a Value {
    body.get(key).unwrap_or(&Value::Null)
}

/// Python's truthiness of a JSON value.
pub fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().is_some_and(|f| f != 0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// Engine work, on tokio's blocking pool, as Flask's threads ran it.
pub async fn blocking<T: Send + 'static>(f: impl FnOnce() -> T + Send + 'static) -> T {
    tokio::task::spawn_blocking(f)
        .await
        .unwrap_or_else(|e| std::panic::resume_unwind(e.into_panic()))
}

impl IntoResponse for crate::registry::RegErr {
    fn into_response(self) -> Response {
        error(500, format!("{self:?}"))
    }
}

// ---------------------------------------------------------------------------
// depth: policy, history, and the shapes the lists give
// ---------------------------------------------------------------------------

impl App {
    pub fn sqlite_path(&self, fs_id: &str) -> String {
        self.root
            .join(format!("{fs_id}.sqlite"))
            .to_string_lossy()
            .into_owned()
    }

    /// The signed-in user's name. Sign-in arrives with the users' slice.
    /// The signed-in user's name, which the engine records on a mount.
    pub fn principal(&self, req: &Req) -> Option<String> {
        req.user.as_ref().map(|u| u.name.clone())
    }

    /// Whether the caller may do what an admin may: everyone while
    /// sign-in is off, as the reference has it for what status shows.
    pub fn is_admin(&self, req: &Req) -> bool {
        req.user.as_ref().is_some_and(|u| u.admin)
    }

    pub fn may(&self, req: &Req, name: &str) -> bool {
        match self.config.str(name).as_deref() {
            Some("everyone") => true,
            Some("admins") => self.is_admin(req),
            _ => false,
        }
    }

    /// The 403 for what the host does not let this caller do.
    pub fn refused(&self, req: &Req, name: &str) -> Option<Response> {
        if self.may(req, name) {
            return None;
        }
        let only = if self.config.str(name).as_deref() == Some("admins") {
            "lets only admins"
        } else {
            "lets nobody"
        };
        let what = POLICY_WHO.iter().find(|p| p.0 == name).map_or("", |p| p.1);
        Some(error(403, format!("this host {only} {what}")))
    }

    pub fn drive_full(&self) -> Response {
        let limit = self.config.int("policy.max_drive_size");
        let why = if limit > 0 {
            format!("this host limits a drive to {}", config::human_size(limit))
        } else {
            "the host's disk is full".to_owned()
        };
        error(507, format!("the drive is full: {why}"))
    }

    pub fn drive_too_large(&self, size: Option<u64>) -> Option<Response> {
        let limit = self.config.int("policy.max_drive_size");
        let size = size?;
        if limit <= 0 || size as i64 <= limit {
            return None;
        }
        Some(error(
            413,
            format!(
                "larger than a drive may be on this host ({})",
                config::human_size(limit)
            ),
        ))
    }

    pub fn upload_too_large(&self, req: &Req) -> Option<Response> {
        let limit = self.config.int("policy.max_upload_size");
        if limit <= 0 {
            return None;
        }
        match req.content_length() {
            None => Some(error(
                411,
                "this host limits uploads, so a request has to say how large it is \
                 (Content-Length)",
            )),
            Some(n) if n as i64 > limit => Some(error(
                413,
                format!(
                    "larger than this host takes in one upload ({})",
                    config::human_size(limit)
                ),
            )),
            _ => None,
        }
    }

    /// One event. `rec` brings its drive along unless `fsr` is given.
    /// An event whose user is named rather than signed in (a sign-in, a
    /// pause on someone's name).
    pub fn note_user(
        &self,
        user: Option<String>,
        kind: &'static str,
        subject: Option<String>,
        detail: Option<Value>,
    ) {
        self.state.note(Event {
            kind,
            user,
            subject,
            detail,
            ..Default::default()
        });
    }

    pub fn note(
        &self,
        req: Option<&Req>,
        kind: &'static str,
        rec: Option<&VolumeRecord>,
        fsr: Option<&FilesystemRecord>,
        subject: Option<String>,
        detail: Option<Value>,
    ) {
        let owned;
        let fsr = match (fsr, rec) {
            (Some(f), _) => Some(f),
            (None, Some(r)) => {
                owned = self.store.get_fs(&r.fs_id);
                owned.as_ref()
            }
            _ => None,
        };
        self.state.note(Event {
            kind,
            user: req.and_then(|r| self.principal(r)),
            volume: rec.map(|r| r.id.clone()),
            volume_name: rec.map(|r| r.name.clone()),
            drive: fsr.map(|f| f.id.clone()),
            drive_name: fsr.map(|f| f.display_name.clone()),
            subject,
            detail,
        });
    }

    pub fn gated(&self, rec: &VolumeRecord) -> bool {
        self.cookie_auth && rec.encrypted
    }

    /// Whether this request's client may use the volume as it is.
    pub fn attached(&self, req: &Req, rec: &VolumeRecord) -> bool {
        if !rec.mounted {
            return false;
        }
        if !self.gated(rec) {
            return true;
        }
        let token = req.client_token(&rec.id);
        self.registry
            .client(&rec.id, registry::Auth::Token(token.as_deref()))
            .is_ok()
    }

    /// Gated volumes only: the request must hold a client session.
    pub fn client_guard(&self, req: &Req, rec: &VolumeRecord) -> Option<Response> {
        if !self.gated(rec) || self.attached(req, rec) {
            return None;
        }
        Some(error(401, "attach required (no session for this client)"))
    }

    /// For a route that changes a volume itself: a gated volume must be
    /// attached by this client, and a cookie alone needs the CSRF header.
    pub fn change_guard(&self, req: &Req, rec: &VolumeRecord) -> Option<Response> {
        if !self.gated(rec) {
            return None;
        }
        if !req.csrf_ok() {
            return Some(error(403, "missing X-Aloelite header"));
        }
        self.client_guard(req, rec)
    }

    /// Where the host sees a mount: under the mount directory when the
    /// server mounts on the host itself, else under HOST_MNT_PREFIX (the
    /// container's /mnt as the host sees it).
    pub fn host_path(&self, leaf: &str) -> String {
        let prefix = match &self.mounts.shown {
            Some(dir) => dir.to_string_lossy().into_owned(),
            None => HOST_MNT_PREFIX.to_owned(),
        };
        format!("{}/{leaf}", prefix.trim_end_matches('/'))
    }

    fn under_drive(&self, rec: &VolumeRecord, fsr: Option<&FilesystemRecord>) -> bool {
        match (
            fsr.and_then(|f| f.mountpoint.as_deref()),
            rec.mountpoint.as_deref(),
        ) {
            (Some(d), Some(v)) => v.starts_with(&format!("{}/", d.trim_end_matches('/'))),
            _ => false,
        }
    }

    pub fn volume_host_path(&self, rec: &VolumeRecord) -> Option<String> {
        if !rec.mounted || rec.frontend.as_deref() == Some(FRONTEND_DIRECT) {
            return None;
        }
        let mp = rec.mountpoint.as_deref()?;
        let leaf = mp.trim_end_matches('/').rsplit('/').next().unwrap_or("");
        let fsr = self.store.get_fs(&rec.fs_id);
        if self.under_drive(rec, fsr.as_ref()) {
            let name = fsr.and_then(|f| f.mount_name).unwrap_or_default();
            return Some(self.host_path(&format!("{name}/{leaf}")));
        }
        Some(self.host_path(leaf))
    }

    pub fn drive_mount(&self, fsr: &FilesystemRecord) -> Value {
        match (&fsr.mountpoint, &fsr.mount_name) {
            (Some(mp), Some(name)) => json!({
                "name": name,
                "mountpoint": mp,
                "host_path": self.host_path(name),
            }),
            _ => Value::Null,
        }
    }

    pub fn drive_webdav(&self, fsr: &FilesystemRecord) -> Value {
        if !self.webdav {
            return Value::Null;
        }
        json!({"setting": fsr.webdav, "on": store::drive_webdav_on(Some(fsr))})
    }

    pub fn volume_webdav(&self, rec: &VolumeRecord) -> Value {
        if !self.webdav {
            return Value::Null;
        }
        let on = store::webdav_on(rec, self.store.get_fs(&rec.fs_id).as_ref());
        json!({
            "setting": rec.webdav,
            "on": on,
            "served": on && self.volume_host_path(rec).is_none(),
            "path": format!("{DAV_PREFIX}/{}/", rec.id),
        })
    }

    /// volume name -> mounts somebody else holds, for one drive.
    pub fn others(&self, fsr: Option<&FilesystemRecord>) -> HashMap<String, i64> {
        match fsr {
            Some(f) => registry::mounts_of_others(&f.sqlite_path, &self.registry.mount_ids()),
            None => HashMap::new(),
        }
    }

    pub fn volume_item(
        &self,
        req: &Req,
        rec: &VolumeRecord,
        others: Option<&HashMap<String, i64>>,
    ) -> Value {
        let owned;
        let others = match others {
            Some(o) => o,
            None => {
                owned = self.others(self.store.get_fs(&rec.fs_id).as_ref());
                &owned
            }
        };
        let fuse = rec.mounted && rec.frontend.as_deref() == Some(FRONTEND_FUSE);
        let mut item = json!({
            "id": rec.id,
            "name": rec.name,
            "fs_id": rec.fs_id,
            "encrypted": rec.encrypted,
            "mounted": rec.mounted,
            "frontend": rec.frontend,
            "attached": self.attached(req, rec),
            "other_mounts": if fuse { 0 } else { *others.get(&rec.name).unwrap_or(&0) },
        });
        if rec.mounted {
            item["mountpoint"] = json!(rec.mountpoint);
            if let Some(hp) = self.volume_host_path(rec) {
                item["host_path"] = json!(hp);
            }
        }
        item["auto_mount"] = json!(rec.auto_mount);
        item["webdav"] = self.volume_webdav(rec);
        item
    }
}

impl std::fmt::Display for crate::registry::RegErr {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        use crate::registry::RegErr::*;
        match self {
            AlreadyMounted => f.write_str("already mounted"),
            NotMounted => f.write_str("volume is not attached"),
            NotAuthorized => f.write_str("no session for this client"),
            BadPin => f.write_str("wrong PIN for encrypted volume"),
            EncryptionMismatch(m) => f.write_str(if m.is_empty() {
                "PIN/encryption mismatch"
            } else {
                m
            }),
            MountFailed(m) => f.write_str(m),
        }
    }
}
