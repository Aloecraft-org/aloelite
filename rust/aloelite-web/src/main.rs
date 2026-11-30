//! `aloelite-web`: the drive manager's server, the Rust port of
//! `manager/web.py` and `manager/__main__.py`. `aloelite web` starts it.
//!
//! Entry points:
//!   main            parse the command line, start, serve until a signal
//!
//! Configurable values:
//!   DEFAULT_PORT, DEFAULT_HOST   where it listens unless told
//!   DEFAULT_ROOT                 the data folder under $HOME
//!   USAGE                        the help text
//!   FLAGS / ENV                  each flag and the variable it falls back to
//!
//! Fan-out: the modules, one per part of the server:
//!   config    the host's settings (drive-manager.yaml and ALOELITE_*)
//!   store     volumes.json, the volume registry
//!   state     drive-manager.db: the history and Pinned and Recent
//!   registry  held engine sessions, one connection per attached client
//!   mounts    FUSE mounts on the host, one aloelite-fuse child each
//!   app       what every route shares
//!   routes    the route table
//!   service, drives, files   the routes

// A refusal is an axum Response all the way up; it is the cold path, so its
// size does not matter.
#![allow(clippy::result_large_err)]

mod app;
mod config;
mod drives;
mod files;
mod mounts;
mod registry;
mod routes;
mod service;
mod state;
mod store;

use std::path::PathBuf;
use std::sync::Arc;

use serde_json::json;

pub const DEFAULT_PORT: u16 = 8080;
pub const DEFAULT_HOST: &str = "127.0.0.1";
pub const DEFAULT_ROOT: &str = ".aloelite";
pub const USAGE: &str = "\
usage: aloelite-web [-h] [-v] [-p PORT] [--host HOST] [--root ROOT] [--config PATH]
                    [--auth {cookie,off}]

Aloelite web manager: browse, upload, and download files in aloelite
filesystems from a browser.

options:
  -h, --help        show this help message and exit
  -v, --version     show the version and exit
  -p, --port PORT   listen port (default 8080)
  --host HOST       bind address (default 127.0.0.1; without a configured admin
                    the API has no authentication, so binding wider exposes
                    every volume)
  --root ROOT       data directory (default ~/.aloelite)
  --config PATH     the host's settings file (default: drive-manager.yaml in
                    the data directory, if it exists)
  --auth {cookie,off}
                    client auth for encrypted volume content (default cookie)

Environment variables ALOELITE_API_PORT, ALOELITE_API_HOST, ALOELITE_ROOT,
ALOELITE_CONFIG and ALOELITE_AUTH are honored when the corresponding flag is
absent.

Not in this build yet: FUSE mounts (--fuse, --mount-dir), sign-in, WebDAV
(--webdav), S3 and TLS. Each one is refused at start rather than ignored.
";

/// (flag, its environment variable).
pub const FLAGS: &[(&str, &str)] = &[
    ("--port", "ALOELITE_API_PORT"),
    ("--host", "ALOELITE_API_HOST"),
    ("--root", "ALOELITE_ROOT"),
    ("--config", "ALOELITE_CONFIG"),
    ("--auth", "ALOELITE_AUTH"),
];

/// Settings of the reference this build does not serve yet, and what
/// asking for one says.
pub const NOT_YET: &[(&str, &str)] = &[
    ("--fuse", "FUSE mounts"),
    ("--mount-dir", "FUSE mounts"),
    ("--webdav", "WebDAV"),
    ("--tls-cert", "TLS"),
    ("--tls-key", "TLS"),
    ("--tls-self-signed", "TLS"),
    ("--hash-password", "sign-in"),
];
pub const NOT_YET_ENV: &[(&str, &str)] = &[
    ("ALOELITE_MNT", "FUSE mounts"),
    ("ALOELITE_WEBDAV", "WebDAV"),
    ("ALOELITE_S3", "S3"),
    ("ALOELITE_TLS_CERT", "TLS"),
    ("ALOELITE_TLS_SELF_SIGNED", "TLS"),
];

fn main() {
    std::process::exit(match run() {
        Ok(()) => 0,
        Err(msg) => {
            eprintln!("error: {msg}");
            2
        }
    });
}

// depth: start-up

fn run() -> Result<(), String> {
    let mut given: std::collections::HashMap<&str, String> = Default::default();
    let mut args = std::env::args().skip(1);
    while let Some(a) = args.next() {
        let (flag, inline) = match a.split_once('=') {
            Some((f, v)) if f.starts_with("--") => (f.to_owned(), Some(v.to_owned())),
            _ => (a.clone(), None),
        };
        let flag = match flag.as_str() {
            "-p" => "--port".to_owned(),
            other => other.to_owned(),
        };
        match flag.as_str() {
            "-h" | "--help" => {
                print!("{USAGE}");
                return Ok(());
            }
            "-v" | "--version" => {
                println!("aloelite-web {}", service::VERSION);
                return Ok(());
            }
            f if FLAGS.iter().any(|x| x.0 == f) => {
                let v = inline
                    .or_else(|| args.next())
                    .ok_or_else(|| format!("{f} needs a value"))?;
                given.insert(FLAGS.iter().find(|x| x.0 == f).unwrap().0, v);
            }
            f if NOT_YET.iter().any(|x| x.0 == f) => {
                let what = NOT_YET.iter().find(|x| x.0 == f).unwrap().1;
                return Err(format!(
                    "{f}: {what} are not in this build of aloelite-web yet; the Python drive \
                     manager (pip install aloelite) serves them"
                ));
            }
            f => return Err(format!("unrecognized argument: {f}\n\n{USAGE}")),
        }
    }
    for (var, what) in NOT_YET_ENV {
        if std::env::var(var).is_ok_and(|v| !v.is_empty() && v != "0") {
            return Err(format!(
                "{var}: {what} are not in this build of aloelite-web yet; the Python drive \
                 manager (pip install aloelite) serves them"
            ));
        }
    }
    let setting = |flag: &str| -> Option<String> {
        given.get(flag).cloned().or_else(|| {
            let var = FLAGS.iter().find(|x| x.0 == flag)?.1;
            std::env::var(var).ok().filter(|v| !v.is_empty())
        })
    };
    let root = match setting("--root") {
        Some(r) => PathBuf::from(r),
        None => std::env::var_os("HOME")
            .map(PathBuf::from)
            .unwrap_or_default()
            .join(DEFAULT_ROOT),
    };
    std::fs::create_dir_all(&root).map_err(|e| format!("{}: {e}", root.display()))?;
    let root = std::fs::canonicalize(&root).unwrap_or(root);
    let host = setting("--host").unwrap_or_else(|| DEFAULT_HOST.into());
    let port: u16 = match setting("--port") {
        Some(p) => p.parse().map_err(|_| format!("--port: not a port: {p}"))?,
        None => DEFAULT_PORT,
    };
    let auth = setting("--auth").unwrap_or_else(|| "cookie".into());
    if auth != "cookie" && auth != "off" {
        return Err(format!(
            "ALOELITE_AUTH must be 'off' or 'cookie', not '{auth}'"
        ));
    }

    // the host's settings: --config / $ALOELITE_CONFIG, else the data
    // folder's drive-manager.yaml if there is one, then the environment
    let mut path = given.get("--config").cloned();
    if path.is_none() && std::env::var(config::CONFIG_ENV).is_err() {
        let default = config::default_path(&root);
        if default.exists() {
            path = Some(default.to_string_lossy().into_owned());
        }
    }
    let env = |k: &str| std::env::var(k).ok();
    let cfg = config::load(path.as_deref(), &env).map_err(|e| e.to_string())?;
    let admin = cfg
        .admin(|_| String::new())
        .map_err(|e| e.to_string())?
        .is_some();
    if admin {
        return Err(
            "admin.username: sign-in is not in this build of aloelite-web yet; the Python \
             drive manager (pip install aloelite) serves it"
                .into(),
        );
    }
    config::check(&cfg, admin).map_err(|e| e.to_string())?;

    let store = store::Store::open(&root.join("volumes.json")).map_err(|e| e.to_string())?;
    let state = state::State::open(
        &root.join(state::STATE_NAME).to_string_lossy(),
        cfg.int("events.keep"),
    )
    .map_err(|e| format!("{}: {e}", state::STATE_NAME))?;
    let preflight = preflight(&root, &store);
    let registry = registry::Registry::default();
    registry.drive_limit.store(
        cfg.int("policy.max_drive_size"),
        std::sync::atomic::Ordering::Relaxed,
    );
    let source = cfg.source.clone();
    let app = Arc::new(app::App {
        root: root.clone(),
        store,
        registry,
        state,
        config: cfg,
        started: state::now(),
        listen: Some(app::Listen {
            host: host.clone(),
            port,
            tls: None,
        }),
        cookie_auth: auth == "cookie",
        webdav: false,
        preflight,
    });
    app.state.note(state::Event {
        kind: "manager.started",
        ..Default::default()
    });

    let shown = if host == "127.0.0.1" || host == "::1" {
        "localhost"
    } else {
        &host
    };
    println!("aloelite drive manager: http://{shown}:{port}/");
    println!("  data root: {}", root.display());
    if !source.is_empty() {
        println!("  config: {source}");
    }
    println!("  sign-in: off (configure an admin to turn it on)");
    println!("  mode: direct only (browser access)");
    if !service::LOOPBACK.contains(&host.as_str()) {
        eprintln!(
            "warning: binding {host}: the manager API has no authentication — anyone who can \
             reach this address can read and write every volume"
        );
    }

    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .max_blocking_threads(32)
        .enable_all()
        .build()
        .map_err(|e| e.to_string())?;
    let served = app.clone();
    rt.block_on(async move {
        let listener = tokio::net::TcpListener::bind((host.as_str(), port))
            .await
            .map_err(|e| format!("cannot listen on {host}:{port}: {e}"))?;
        let router = routes::router(served);
        axum::serve(listener, router)
            .with_graceful_shutdown(async {
                let term = async {
                    #[cfg(unix)]
                    {
                        let mut s = tokio::signal::unix::signal(
                            tokio::signal::unix::SignalKind::terminate(),
                        )
                        .expect("a SIGTERM handler");
                        s.recv().await;
                    }
                    #[cfg(not(unix))]
                    std::future::pending::<()>().await;
                };
                tokio::select! {
                    _ = tokio::signal::ctrl_c() => {}
                    _ = term => {}
                }
            })
            .await
            .map_err(|e| e.to_string())
    })?;
    // direct sessions end with the process: unmount what is held
    for rec in app.store.list() {
        if rec.mounted && rec.frontend.as_deref() == Some(app::FRONTEND_DIRECT) {
            let _ = app.registry.lock(&rec);
        }
    }
    Ok(())
}

/// The start's checks, as GET /health reports them. Direct sessions die
/// with the process, so a record still marked attached is cleared.
fn preflight(root: &std::path::Path, store: &store::Store) -> Vec<serde_json::Value> {
    let mut out = vec![json!({
        "name": "direct-only mode",
        "ok": true,
        "fatal": false,
        "detail": "FUSE checks skipped (this build makes no FUSE mounts)",
    })];
    let probe = root.join(format!(".write-probe-{}", store::new_id()));
    let writable = std::fs::write(&probe, b"").is_ok();
    let _ = std::fs::remove_file(&probe);
    out.push(json!({
        "name": format!("{} writable", root.display()),
        "ok": writable,
        "fatal": true,
        "detail": "",
    }));
    out.push(json!({
        "name": "VolumeStore readable/writable",
        "ok": store.readable(),
        "fatal": true,
        "detail": "",
    }));
    for mut rec in store.list() {
        if rec.mounted && rec.frontend.as_deref() == Some(app::FRONTEND_DIRECT) {
            rec.mounted = false;
            rec.mountpoint = None;
            rec.frontend = None;
            store.put(&rec);
            out.push(json!({
                "name": format!("stale direct session {}", rec.id),
                "ok": true,
                "fatal": false,
                "detail": "cleared (direct sessions end with the manager process)",
            }));
        }
    }
    out
}
