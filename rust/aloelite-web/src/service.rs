//! The page and what is not about one drive: health, the running state,
//! the host's policy, sign-in's state, S3's status, the history, and each
//! person's Pinned and Recent lists.
//!
//! Entry points (routes.rs maps the paths):
//!   index, admin, asset          GET /, GET /admin, GET /static/<path>
//!   health, status               GET /health, GET /health/status
//!   policy                       GET /policy
//!   session_state, sign_in, sign_out   /session
//!   list_users, add_user, change_user, remove_user   /users
//!   s3_status                    GET /s3
//!   events                       GET /events
//!   shortcuts, pin, unpin, recent   /shortcuts and below
//!
//! Configurable values:
//!   PAGE        the page, rendered at build time (build.rs)
//!   STATIC      the page's assets, embedded at build time
//!   VERSION     what GET /health/status reports
//!   LOOPBACK    the addresses status calls local
//!
//! Fan-out: none.

use axum::body::{Body, Bytes};
use axum::extract::{Path, State};
use axum::http::{HeaderValue, header};
use axum::response::Response;
use serde_json::{Map, Value, json};

use crate::app::{
    App, Req, Shared, blocking, body_json, error, expired_cookie, field, json, set_cookie,
};
use crate::config::chunk_size_range;
use crate::state::{self, KINDS, PAGE_DEFAULT, norm_path};
use crate::users::{COOKIE, User, UserError};

pub const PAGE: &str = include_str!(concat!(env!("OUT_DIR"), "/admin.html"));
include!(concat!(env!("OUT_DIR"), "/static_files.rs"));
pub const VERSION: &str = env!("CARGO_PKG_VERSION");
pub const LOOPBACK: &[&str] = &["127.0.0.1", "localhost", "::1"];

// ---------------------------------------------------------------------------
// depth: the page
// ---------------------------------------------------------------------------

pub async fn index() -> Response {
    let mut r = Response::new(Body::from(PAGE));
    r.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/html; charset=utf-8"),
    );
    r
}

pub async fn admin() -> Response {
    let mut r = Response::new(Body::empty());
    *r.status_mut() = axum::http::StatusCode::FOUND;
    r.headers_mut()
        .insert(header::LOCATION, HeaderValue::from_static("/"));
    r
}

pub async fn asset(Path(path): Path<String>) -> Response {
    let Some((_, bytes)) = STATIC.iter().find(|(name, _)| *name == path) else {
        return error(404, "not found");
    };
    let mime = mime_guess::from_path(&path).first_or_octet_stream();
    let mut kind = mime.essence_str().to_owned();
    if kind.starts_with("text/") || kind == "application/javascript" {
        kind.push_str("; charset=utf-8");
    }
    let mut r = Response::new(Body::from(*bytes));
    if let Ok(v) = HeaderValue::from_str(&kind) {
        r.headers_mut().insert(header::CONTENT_TYPE, v);
    }
    r.headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-cache"));
    r
}

// ---------------------------------------------------------------------------
// depth: the service's state
// ---------------------------------------------------------------------------

pub async fn health(State(app): State<Shared>) -> Response {
    let store = app.store.readable();
    let fatal = app
        .preflight
        .iter()
        .any(|r| r["ok"] == false && r["fatal"] == true);
    let warnings: Vec<Value> = app
        .preflight
        .iter()
        .filter(|r| r["ok"] == false && r["fatal"] == false)
        .cloned()
        .collect();
    let ok = store && !fatal;
    json(
        if ok { 200 } else { 503 },
        json!({
            "ok": ok,
            "checks": {"templates": true, "store": store},
            "preflight": app.preflight,
            "warnings": warnings,
        }),
    )
}

pub async fn status(State(app): State<Shared>, req: Req) -> Response {
    // where things are on the host is for an admin once sign-in is on
    let admin = !app.users.enabled() || app.is_admin(&req);
    let missing = app.mounts.missing();
    let address = app.listen.as_ref().map(|l| {
        json!({
            "host": l.host,
            "port": l.port,
            "tls": l.tls,
            "local": LOOPBACK.contains(&l.host.as_str()),
        })
    });
    let overall = crate::health::overall(&app).await;
    json(
        200,
        json!({
            "version": VERSION,
            "overall": overall,
            "checkout": Value::Null,
            "started": app.started,
            "mounts": {
                "on": missing.is_none(),
                "missing": missing,
                "dir": if missing.is_none() && admin {
                    json!(app.mounts.shown.as_ref().map(|d| d.to_string_lossy()))
                } else {
                    Value::Null
                },
            },
            "webdav": {"on": app.webdav},
            "s3": {"on": app.s3.is_some()},
            "sign_in": {"on": app.users.enabled()},
            "address": if admin { address.unwrap_or(Value::Null) } else { Value::Null },
            "data_dir": if admin { json!(app.root.to_string_lossy()) } else { Value::Null },
        }),
    )
}

pub async fn policy(State(app): State<Shared>, req: Req) -> Response {
    let mut out = Map::new();
    for (name, _) in crate::app::POLICY_WHO {
        out.insert(
            name.split_once('.').unwrap().1.to_owned(),
            json!({"who": app.config.str(name), "allowed": app.may(&req, name)}),
        );
    }
    let nonzero = |n: i64| if n > 0 { json!(n) } else { Value::Null };
    out.insert(
        "max_upload_size".into(),
        nonzero(app.config.int("policy.max_upload_size")),
    );
    out.insert(
        "max_drive_size".into(),
        nonzero(app.config.int("policy.max_drive_size")),
    );
    let (low, high, default) = chunk_size_range(&app.config);
    out.insert(
        "chunk_size".into(),
        json!({"min": low, "max": high, "default": default}),
    );
    out.insert("host_mount".into(), {
        let missing = app.mounts.missing();
        json!({"allowed": missing.is_none(), "missing": missing})
    });
    json(200, Value::Object(out))
}

pub async fn session_state(State(app): State<Shared>, req: Req) -> Response {
    json(
        200,
        json!({
            "users": app.users.enabled(),
            "user": req.user.as_ref().map(User::to_json),
        }),
    )
}

pub async fn sign_in(State(app): State<Shared>, req: Req, body: Bytes) -> Response {
    if !app.users.enabled() {
        return users_off();
    }
    if !req.has_custom_header() {
        return error(403, "missing X-Aloelite header");
    }
    let body = body_json(&body);
    let name = field(&body, "username").as_str().unwrap_or("").to_owned();
    let password = field(&body, "password").as_str().unwrap_or("").to_owned();
    let app2 = app.clone();
    let signed = blocking(move || app2.users.sign_in(&app2.state, &name, &password)).await;
    match signed {
        Ok((token, user)) => {
            app.note_user(Some(user.name.clone()), "user.signed_in", None, None);
            let mut r = json(200, json!({"users": true, "user": user.to_json()}));
            set_cookie(&mut r, user_cookie(&app, &token));
            r
        }
        Err(e) => {
            if let UserError::BadCredentials { paused: Some(name) } = &e {
                app.note_user(None, "user.sign_in_paused", Some(name.clone()), None);
            }
            user_error(e)
        }
    }
}

pub async fn sign_out(State(app): State<Shared>, req: Req) -> Response {
    if !req.has_custom_header() {
        return error(403, "missing X-Aloelite header");
    }
    app.users
        .sign_out(&app.state, req.cookie(COOKIE).as_deref());
    if req.user.is_some() {
        app.note(Some(&req), "user.signed_out", None, None, None, None);
    }
    let mut r = json(200, json!({"users": app.users.enabled(), "user": null}));
    set_cookie(&mut r, expired_cookie(COOKIE, "/"));
    r
}

// ---------------------------------------------------------------------------
// depth: users
// ---------------------------------------------------------------------------

fn users_off() -> Response {
    error(409, "sign-in is not enabled on this drive manager")
}

fn user_error(e: UserError) -> Response {
    let mut r = error(e.status(), e.to_string());
    if let UserError::Throttled(Some(s)) = e
        && let Ok(v) = HeaderValue::from_str(&s.to_string())
    {
        r.headers_mut().insert(header::RETRY_AFTER, v);
    }
    r
}

fn user_cookie(app: &App, token: &str) -> String {
    format!(
        "{COOKIE}={token}; HttpOnly; Max-Age={}; Path=/; SameSite=Lax",
        app.users.session_seconds()
    )
}

/// The refusal unless the caller is a signed-in admin.
fn admin_only(app: &App, req: &Req) -> Option<Response> {
    if !app.users.enabled() {
        return Some(users_off());
    }
    if !req.user.as_ref().is_some_and(|u| u.admin) {
        return Some(error(403, "admins only"));
    }
    None
}

pub async fn list_users(State(app): State<Shared>, req: Req) -> Response {
    if let Some(e) = admin_only(&app, &req) {
        return e;
    }
    let users: Vec<Value> = app
        .users
        .list(&app.state)
        .iter()
        .map(User::to_json)
        .collect();
    json(200, Value::Array(users))
}

pub async fn add_user(State(app): State<Shared>, req: Req, body: Bytes) -> Response {
    if let Some(e) = admin_only(&app, &req) {
        return e;
    }
    let body = body_json(&body);
    let by = app.principal(&req);
    let app2 = app.clone();
    let added = blocking(move || {
        app2.users.add(
            &app2.state,
            field(&body, "username").as_str().unwrap_or(""),
            field(&body, "password").as_str(),
            crate::app::truthy(field(&body, "admin")),
            by.as_deref(),
        )
    })
    .await;
    match added {
        Ok(user) => {
            app.note(
                Some(&req),
                "user.added",
                None,
                None,
                Some(user.name.clone()),
                Some(json!({"admin": user.admin})),
            );
            json(201, user.to_json())
        }
        Err(e) => user_error(e),
    }
}

/// What PATCH /users/<name> did: the user as it is now, a new session for
/// a caller who changed their own password, and the events to note.
struct Changed {
    user: User,
    token: Option<String>,
    noted: Vec<(&'static str, String)>,
}

pub async fn change_user(
    State(app): State<Shared>,
    req: Req,
    Path(name): Path<String>,
    body: Bytes,
) -> Response {
    if !app.users.enabled() {
        return users_off();
    }
    let Some(me) = req.user.clone() else {
        return error(401, "sign in required");
    };
    let body = body_json(&body);
    let app2 = app.clone();
    let changed = blocking(move || -> Result<Result<Changed, Response>, UserError> {
        let users = &app2.users;
        let db = &app2.state;
        let mut target = users.get(db, &name)?;
        let own = target.name == me.name;
        let mut noted = Vec::new();
        if !me.admin && !own {
            return Ok(Err(error(403, "admins only")));
        }
        if let Some(admin) = body.get("admin") {
            if !me.admin {
                return Ok(Err(error(403, "admins only")));
            }
            if own {
                return Ok(Err(error(
                    409,
                    "another admin has to change your own admin role",
                )));
            }
            let was = target.admin;
            target = users.set_admin(db, &target.name, crate::app::truthy(admin))?;
            if target.admin != was {
                let kind = if target.admin {
                    "user.admin_granted"
                } else {
                    "user.admin_revoked"
                };
                noted.push((kind, target.name.clone()));
            }
        }
        let mut token = None;
        if let Some(password) = body.get("password") {
            if own
                && !users.check_password(
                    db,
                    &target.name,
                    field(&body, "current_password").as_str(),
                )
            {
                return Ok(Err(error(403, "the current password is wrong")));
            }
            users.set_password(db, &target.name, password.as_str())?;
            noted.push(("user.password_changed", target.name.clone()));
            if own {
                // the change ended every sign-in made with the old password,
                // this one included: start a new one
                token = Some(
                    users
                        .sign_in(db, &target.name, password.as_str().unwrap_or(""))?
                        .0,
                );
            }
        }
        Ok(Ok(Changed {
            user: target,
            token,
            noted,
        }))
    })
    .await;
    match changed {
        Err(e) => user_error(e),
        Ok(Err(r)) => r,
        Ok(Ok(Changed {
            user: target,
            token,
            noted,
        })) => {
            for (kind, subject) in noted {
                app.note(Some(&req), kind, None, None, Some(subject), None);
            }
            let mut r = json(200, target.to_json());
            if let Some(t) = token {
                set_cookie(&mut r, user_cookie(&app, &t));
            }
            r
        }
    }
}

pub async fn remove_user(
    State(app): State<Shared>,
    req: Req,
    Path(name): Path<String>,
) -> Response {
    if let Some(e) = admin_only(&app, &req) {
        return e;
    }
    let me = app.principal(&req).unwrap_or_default();
    let app2 = app.clone();
    let removed = blocking(move || -> Result<Result<User, Response>, UserError> {
        let target = app2.users.get(&app2.state, &name)?;
        if target.name == me {
            return Ok(Err(error(409, "you cannot remove yourself")));
        }
        app2.users.remove(&app2.state, &target.name).map(Ok)
    })
    .await;
    match removed {
        Err(e) => user_error(e),
        Ok(Err(r)) => r,
        Ok(Ok(target)) => {
            app.note(
                Some(&req),
                "user.removed",
                None,
                None,
                Some(target.name.clone()),
                None,
            );
            json(200, json!({"removed": target.name}))
        }
    }
}

pub async fn s3_status(State(app): State<Shared>) -> Response {
    match &app.s3 {
        Some(s3) => json(200, s3.status(&app)),
        None => json(200, json!({"enabled": false})),
    }
}

// ---------------------------------------------------------------------------
// depth: the history
// ---------------------------------------------------------------------------

pub async fn events(State(app): State<Shared>, req: Req) -> Response {
    let whole = |key: &str| -> Result<Option<i64>, ()> {
        match req.arg(key).filter(|v| !v.is_empty()) {
            None => Ok(None),
            Some(v) => v.trim().parse::<i64>().map(Some).map_err(|_| ()),
        }
    };
    let (Ok(before), Ok(limit)) = (whole("before"), whole("limit")) else {
        return error(400, "before and limit must be whole numbers");
    };
    let kind = req.arg("kind").filter(|k| !k.is_empty()).map(str::to_owned);
    if let Some(k) = &kind
        && !KINDS.iter().any(|x| x.0 == k)
    {
        return error(400, format!("unknown kind '{k}'"));
    }
    let filters = [
        ("kind", kind),
        ("volume", req.arg("volume").map(str::to_owned)),
        ("drive", req.arg("drive").map(str::to_owned)),
        ("user", req.arg("user").map(str::to_owned)),
    ];
    let limit = limit.unwrap_or(PAGE_DEFAULT);
    let page = crate::app::blocking(move || app.state.events_page(before, limit, &filters)).await;
    let Ok((rows, next)) = page else {
        return error(500, "the history could not be read");
    };
    let kinds: Map<String, Value> = KINDS
        .iter()
        .map(|(k, label, _)| ((*k).to_owned(), json!(label)))
        .collect();
    json(200, json!({"events": rows, "next": next, "kinds": kinds}))
}

// ---------------------------------------------------------------------------
// depth: Pinned and Recent
// ---------------------------------------------------------------------------

fn shortcut_user(app: &Shared, req: &Req) -> String {
    app.principal(req).unwrap_or_default()
}

fn shortcuts_body(app: &Shared, req: &Req) -> Value {
    let mut out = Map::new();
    out.insert("pinned".into(), json!([]));
    out.insert("recent".into(), json!([]));
    for (kind, row) in app
        .state
        .listing(&shortcut_user(app, req))
        .unwrap_or_default()
    {
        let Some(rec) = app.store.get(row["volume"].as_str().unwrap_or("")) else {
            continue;
        };
        if app.gated(&rec) && !app.attached(req, &rec) {
            continue;
        }
        let fsr = app.store.get_fs(&rec.fs_id);
        let path = row["path"].as_str().unwrap_or("");
        let leaf = path.trim_end_matches('/').rsplit('/').next().unwrap_or("");
        let mut item = row.clone();
        item["name"] = json!(if leaf.is_empty() {
            rec.name.as_str()
        } else {
            leaf
        });
        item["volume_name"] = json!(rec.name);
        item["drive"] = json!(rec.fs_id);
        item["drive_name"] = json!(fsr.map(|f| f.display_name));
        if let Some(Value::Array(list)) = out.get_mut(&kind) {
            list.push(item);
        }
    }
    Value::Object(out)
}

/// The volume and path a request names, or the refusal.
fn shortcut_wanted(
    app: &Shared,
    req: &Req,
    body: &Value,
) -> Result<(crate::store::VolumeRecord, String), Response> {
    let vid = field(body, "volume").as_str().unwrap_or("");
    let rec = app
        .store
        .get(vid)
        .ok_or_else(|| error(404, "no such volume"))?;
    let path = norm_path(field(body, "path").as_str())
        .ok_or_else(|| error(400, "path is a path in the volume"))?;
    if app.gated(&rec) && !app.attached(req, &rec) {
        return Err(error(401, "attach required (no session for this client)"));
    }
    Ok((rec, path))
}

pub async fn shortcuts(State(app): State<Shared>, req: Req) -> Response {
    json(200, shortcuts_body(&app, &req))
}

pub async fn pin(State(app): State<Shared>, req: Req, body: Bytes) -> Response {
    let body = crate::app::body_json(&body);
    let (rec, path) = match shortcut_wanted(&app, &req, &body) {
        Ok(w) => w,
        Err(e) => return e,
    };
    let is_dir = field(&body, "type").as_str() == Some("dir");
    if app
        .state
        .pin(&shortcut_user(&app, &req), &rec.id, &path, is_dir)
        .is_err()
    {
        return error(409, format!("{} pins at most", state::PINNED_MAX));
    }
    json(200, shortcuts_body(&app, &req))
}

pub async fn unpin(State(app): State<Shared>, req: Req) -> Response {
    let Some(path) = norm_path(req.arg("path")) else {
        return error(400, "path is a path in the volume");
    };
    app.state.unpin(
        &shortcut_user(&app, &req),
        req.arg("volume").unwrap_or(""),
        &path,
    );
    json(200, shortcuts_body(&app, &req))
}

pub async fn recent(State(app): State<Shared>, req: Req, body: Bytes) -> Response {
    let body = crate::app::body_json(&body);
    let (rec, path) = match shortcut_wanted(&app, &req, &body) {
        Ok(w) => w,
        Err(e) => return e,
    };
    let is_dir = field(&body, "type").as_str() == Some("dir");
    app.state
        .opened(&shortcut_user(&app, &req), &rec.id, &path, is_dir);
    json(200, shortcuts_body(&app, &req))
}
