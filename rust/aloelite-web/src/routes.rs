//! The route table: every path the server answers, and which function
//! answers it. `manager/api-spec.yaml` describes each one; the HTTP suite in
//! `conformance/manager/` holds this server to it.
//!
//! Entry points:
//!   router(app)   the whole server as one axum Router
//!   open_path     what answers without a signed-in user (the gate)
//!
//! Configurable values:
//!   OPEN_PATHS    the paths the gate lets anyone reach
//!
//! Fan-out: the table below. A route is one line here and one function in
//! the module that owns its part of the API:
//!   service   the page, its assets, health, status, policy, session, S3
//!             status, the history, Pinned and Recent
//!   health    the probes under /health: live, ready, detail, metrics
//!   drives    drives and volumes: make, list, rename, delete, export,
//!             import, attach and mount, a volume's own settings
//!   files     the files inside an attached volume
//!   dav       WebDAV at /dav/{*rest}, every method, with --webdav only
//!   s3        S3, path-style at the root: the fallback, with ALOELITE_S3 only

use axum::Router;
use axum::extract::{DefaultBodyLimit, FromRequestParts, Query};
use axum::http::request::Parts;
use axum::routing::{any, delete, get, patch, post, put};

use crate::app::{Req, Shared};
use crate::{dav, drives, files, health, s3, service};

pub const OPEN_PATHS: &[&str] = &[
    "/",
    "/admin",
    "/health",
    "/health/live",
    "/health/ready",
    "/health/detail",
    "/health/metrics",
    "/session",
];

pub fn router(app: Shared) -> Router {
    let mut routes = Router::new();
    let s3_on = app.s3.is_some();
    if app.webdav {
        routes = routes.route("/dav/{*rest}", any(dav::serve));
    }
    routes = routes
        // the page and the service
        .route("/", get(service::index))
        .route("/admin", get(service::admin))
        .route("/static/{*path}", get(service::asset))
        .route("/health", get(service::health))
        .route("/health/status", get(service::status))
        .route("/health/live", get(health::live))
        .route("/health/ready", get(health::ready))
        .route("/health/detail", get(health::detail))
        .route("/health/metrics", get(health::metrics))
        .route("/policy", get(service::policy))
        .route(
            "/session",
            get(service::session_state)
                .post(service::sign_in)
                .delete(service::sign_out),
        )
        .route("/s3", get(service::s3_status))
        .route("/events", get(service::events))
        .route("/shortcuts", get(service::shortcuts))
        .route(
            "/shortcuts/pinned",
            put(service::pin).delete(service::unpin),
        )
        .route("/shortcuts/recent", post(service::recent))
        .route("/users", get(service::list_users).post(service::add_user))
        .route(
            "/users/{name}",
            patch(service::change_user).delete(service::remove_user),
        )
        // drives
        .route(
            "/filesystems",
            get(drives::list_filesystems).post(drives::create_filesystem),
        )
        .route("/filesystems/import", post(drives::import_filesystem))
        .route(
            "/filesystems/{fid}",
            delete(drives::delete_filesystem).patch(drives::rename_filesystem),
        )
        .route(
            "/filesystems/{fid}/mount",
            post(drives::mount_filesystem).delete(drives::unmount_filesystem),
        )
        .route("/filesystems/{fid}/webdav", put(drives::set_drive_webdav))
        .route("/filesystems/{fid}/export", get(drives::export_filesystem))
        // volumes
        .route(
            "/volumes",
            get(drives::list_volumes).post(drives::create_volume),
        )
        .route("/volumes/{vid}", delete(drives::delete_volume))
        .route(
            "/volumes/{vid}/mount",
            post(drives::mount_volume)
                .delete(drives::unmount_volume)
                .get(drives::mount_status),
        )
        .route("/volumes/{vid}/mounts", get(drives::list_engine_mounts))
        .route(
            "/volumes/{vid}/info",
            get(drives::volume_info).patch(drives::change_volume_info),
        )
        .route("/volumes/{vid}/prune", post(drives::prune_volume))
        .route("/volumes/{vid}/pin", post(drives::change_volume_pin))
        .route("/volumes/{vid}/webdav", put(drives::set_volume_webdav))
        .route("/volumes/{vid}/stat", get(drives::stat_volume))
        .route("/volumes/{vid}/checkpoint", post(drives::checkpoint_volume))
        .route("/volumes/{vid}/export", get(drives::export_volume))
        // files
        .route(
            "/volumes/{vid}/files",
            get(files::list).delete(files::remove),
        )
        .route("/volumes/{vid}/files/download", get(files::download))
        .route("/volumes/{vid}/files/upload", post(files::upload))
        .route("/volumes/{vid}/files/mkdir", post(files::mkdir))
        .route("/volumes/{vid}/files/transfer", post(files::transfer));
    if s3_on {
        // S3 is path-style at the root: every path no route above claims
        routes = routes.fallback(s3::serve);
    }
    routes
        .layer(DefaultBodyLimit::disable())
        .layer(axum::middleware::from_fn_with_state(app.clone(), gate))
        .layer(axum::middleware::from_fn_with_state(
            app.clone(),
            health::count,
        ))
        .with_state(app)
}

// depth: the gate every request passes

/// What answers without a signed-in user: the page and its assets, health
/// and the probes, and signing in and out. Of the probes, detail and
/// metrics decide for themselves who may read them: an admin, or a
/// monitoring service with health.token (health.rs).
pub fn open_path(path: &str) -> bool {
    OPEN_PATHS.contains(&path) || path.starts_with("/static/")
}

/// With sign-in on: who is asking (put where `Req` finds it), a 401 for
/// nobody outside the open paths, and a 403 for a change that does not
/// carry a header a cross-site form cannot set.
async fn gate(
    axum::extract::State(app): axum::extract::State<Shared>,
    mut request: axum::extract::Request,
    next: axum::middleware::Next,
) -> axum::response::Response {
    // WebDAV and S3 take credentials of their own, never the cookie
    let path = request.uri().path();
    if !app.users.enabled()
        || (app.webdav && path.starts_with("/dav/"))
        || (app.s3.is_some() && s3::is_bucket_path(path))
    {
        return next.run(request).await;
    }
    let token = cookie(request.headers(), crate::users::COOKIE);
    let user = app.users.user_for(&app.state, token.as_deref());
    if let Some(u) = &user {
        request.extensions_mut().insert(u.clone());
    }
    if open_path(request.uri().path()) {
        return next.run(request).await;
    }
    if user.is_none() {
        return crate::app::error(401, "sign in required");
    }
    let safe = matches!(request.method().as_str(), "GET" | "HEAD" | "OPTIONS");
    let headers = request.headers();
    let custom = headers.get("x-aloelite").is_some_and(|v| v == "1")
        || headers
            .get("x-aloelite-token")
            .is_some_and(|v| !v.is_empty());
    if !safe && !custom {
        return crate::app::error(403, "missing X-Aloelite header");
    }
    next.run(request).await
}

fn cookie(headers: &axum::http::HeaderMap, name: &str) -> Option<String> {
    headers
        .get_all(axum::http::header::COOKIE)
        .iter()
        .flat_map(|raw| raw.to_str().unwrap_or("").split(';'))
        .find_map(|pair| {
            let (k, v) = pair.split_once('=')?;
            (k.trim() == name).then(|| v.trim().trim_matches('"').to_owned())
        })
}

// depth: the request extractor every route takes

impl<S: Send + Sync> FromRequestParts<S> for Req {
    type Rejection = std::convert::Infallible;

    async fn from_request_parts(parts: &mut Parts, state: &S) -> Result<Self, Self::Rejection> {
        let query =
            Query::<std::collections::HashMap<String, String>>::from_request_parts(parts, state)
                .await
                .map(|q| q.0)
                .unwrap_or_default();
        Ok(Req {
            method: parts.method.clone(),
            headers: parts.headers.clone(),
            query,
            user: parts.extensions.get::<crate::users::User>().cloned(),
        })
    }
}
