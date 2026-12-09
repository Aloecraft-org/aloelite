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
//!   users     sign-in: the config's admin, users, sessions, password hashes
//!   mounts    FUSE mounts on the host, one aloelite-fuse child each
//!   host_mounts   a drive's directory and its volumes' mounts in it
//!   app       what every route shares
//!   routes    the route table
//!   service, drives, files   the routes
//!   health    the probes: live, ready, detail, metrics
//!   mounted_files   the files routes through a host mount

// A refusal is an axum Response all the way up; it is the cold path, so its
// size does not matter.
#![allow(clippy::result_large_err)]

mod app;
mod config;
mod dav;
mod davlock;
mod drives;
mod files;
mod health;
mod host_mounts;
mod mounted_files;
mod mounts;
mod registry;
mod routes;
mod s3;
mod service;
mod sigv4;
mod state;
mod store;
mod tls;
mod users;

use std::path::PathBuf;
use std::sync::Arc;

use serde_json::json;

pub const DEFAULT_PORT: u16 = 8080;
pub const DEFAULT_HOST: &str = "127.0.0.1";
pub const DEFAULT_ROOT: &str = ".aloelite";
pub const USAGE: &str = "\
usage: aloelite-web [-h] [-v] [-p PORT] [--host HOST] [--root ROOT] [--config PATH]
                    [--auth {cookie,off}] [--mount-dir PATH | --fuse] [--insecure]
                    [--webdav] [--tls-cert CERT --tls-key KEY | --tls-self-signed]
                    [--hash-password]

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
  --insecure        permit sign-in on a non-loopback address without TLS. Only
                    for when something in front of this terminates TLS
  --webdav          serve WebDAV at /dav/<volume>. Off loopback it needs TLS,
                    because a volume's password is its PIN
  --tls-cert CERT   PEM certificate to serve HTTPS with (requires --tls-key)
  --tls-key KEY     PEM private key matching --tls-cert
  --tls-self-signed serve HTTPS with a self-signed certificate made under
                    <root>/tls and reused. Encrypts, but every client must
                    be told to trust it
  --hash-password   read a password (twice from a terminal, or one line of
                    stdin), print its hash for admin.password_hash, and exit
  --mount-dir PATH  mount drives on this host under PATH, made if it is not
                    there; needs fuse3 and aloelite-fuse beside this program,
                    and no root. A drive is mounted at PATH/<name>
  --fuse            mount drives. On a host: under 'mounts' in the data
                    directory, as --mount-dir would with that folder. In the
                    container (a shared /mnt and CAP_SYS_ADMIN): under /mnt,
                    seen by the host under /mnt/aloelite, with data in
                    /aloelite-root and bind 0.0.0.0 unless given

Environment variables ALOELITE_API_PORT, ALOELITE_API_HOST, ALOELITE_ROOT,
ALOELITE_CONFIG, ALOELITE_AUTH, ALOELITE_MNT, ALOELITE_WEBDAV,
ALOELITE_TLS_CERT, ALOELITE_TLS_KEY, ALOELITE_TLS_SELF_SIGNED and
ALOELITE_INSECURE are honored when the corresponding flag is absent;
ALOELITE_DIRECT_ONLY=0 is --fuse.
";

/// (flag, its environment variable).
pub const FLAGS: &[(&str, &str)] = &[
    ("--port", "ALOELITE_API_PORT"),
    ("--host", "ALOELITE_API_HOST"),
    ("--root", "ALOELITE_ROOT"),
    ("--config", "ALOELITE_CONFIG"),
    ("--auth", "ALOELITE_AUTH"),
    ("--mount-dir", "ALOELITE_MNT"),
    ("--tls-cert", "ALOELITE_TLS_CERT"),
    ("--tls-key", "ALOELITE_TLS_KEY"),
];

/// The container's layout (--fuse): its data folder and bind address,
/// when none is given.
pub const CONTAINER_ROOT: &str = "/aloelite-root";
pub const CONTAINER_HOST: &str = "0.0.0.0";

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
    let mut insecure = std::env::var("ALOELITE_INSECURE").is_ok_and(|v| !v.is_empty() && v != "0");
    let mut webdav = std::env::var("ALOELITE_WEBDAV").is_ok_and(|v| !v.is_empty() && v != "0");
    // ALOELITE_DIRECT_ONLY=0 is how the Python drive manager is told to mount
    let mut fuse = std::env::var("ALOELITE_DIRECT_ONLY").is_ok_and(|v| v == "0");
    let mut self_signed =
        std::env::var("ALOELITE_TLS_SELF_SIGNED").is_ok_and(|v| !v.is_empty() && v != "0");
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
            "--hash-password" => return hash_password(),
            "--insecure" => {
                insecure = true;
            }
            "--webdav" => {
                webdav = true;
            }
            "--fuse" => {
                fuse = true;
            }
            "--tls-self-signed" => {
                self_signed = true;
            }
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
            f => return Err(format!("unrecognized argument: {f}\n\n{USAGE}")),
        }
    }
    let s3 = s3::S3::from_env()?;
    let setting = |flag: &str| -> Option<String> {
        given.get(flag).cloned().or_else(|| {
            let var = FLAGS.iter().find(|x| x.0 == flag)?.1;
            std::env::var(var).ok().filter(|v| !v.is_empty())
        })
    };
    // --mount-dir names the host's folder and wins over --fuse; --fuse
    // keeps the container's layout where it stands in one, and mounts in
    // the data folder anywhere else
    let container = fuse && setting("--mount-dir").is_none() && mounts::in_container_layout();
    let root = match setting("--root") {
        Some(r) => PathBuf::from(r),
        None if container => PathBuf::from(CONTAINER_ROOT),
        None => std::env::var_os("HOME")
            .map(PathBuf::from)
            .unwrap_or_default()
            .join(DEFAULT_ROOT),
    };
    std::fs::create_dir_all(&root).map_err(|e| format!("{}: {e}", root.display()))?;
    let root = std::fs::canonicalize(&root).unwrap_or(root);
    let host = setting("--host").unwrap_or_else(|| {
        if container {
            CONTAINER_HOST.into()
        } else {
            DEFAULT_HOST.into()
        }
    });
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
    let admin = cfg.admin(users::hash_password).map_err(|e| e.to_string())?;
    if let Some((name, _)) = &admin {
        users::normalise_username(name).map_err(|e| format!("admin.username: {e}"))?;
    }
    config::check(&cfg, admin.is_some()).map_err(|e| e.to_string())?;
    let tls = tls::resolve(
        &root,
        &host,
        setting("--tls-cert"),
        setting("--tls-key"),
        self_signed,
    )?;
    let fixes = "  Fix by one of:\n    --tls-self-signed          (encrypts; must be trusted per \
                 client)\n    --tls-cert C --tls-key K   (a certificate clients already \
                 trust)\n    --host 127.0.0.1           (keep it on loopback)\n    \
                 --insecure                 (you terminate TLS in front of this)";
    let open_wire = tls.is_none() && !service::LOOPBACK.contains(&host.as_str()) && !insecure;
    if webdav && open_wire {
        return Err(format!(
            "refusing to serve WebDAV on {host} without TLS.\n  WebDAV authenticates with \
             HTTP Basic and the password is the volume PIN, so this would put the PIN on the \
             wire in cleartext on every request.\n{fixes}"
        ));
    }
    if admin.is_some() && open_wire {
        return Err(format!(
            "refusing to serve sign-in on {host} without TLS.\n  Passwords and session \
             cookies would cross the network in cleartext.\n{fixes}"
        ));
    }
    let tls_config = tls.as_ref().map(tls::server_config).transpose()?;
    let users = users::Users::new(admin.clone(), cfg.int("session.days"), {
        let (attempts, seconds) = (
            cfg.int("signin.lockout_attempts"),
            cfg.int("signin.lockout_seconds"),
        );
        Box::new(move || (attempts, seconds))
    });

    let store = store::Store::open(&root.join("volumes.json")).map_err(|e| e.to_string())?;
    let state = state::State::open(
        &root.join(state::STATE_NAME).to_string_lossy(),
        cfg.int("events.keep"),
    )
    .map_err(|e| format!("{}: {e}", state::STATE_NAME))?;
    let mount_dir = match setting("--mount-dir") {
        Some(d) => {
            let d = match d.strip_prefix("~/") {
                Some(rest) => std::env::var_os("HOME")
                    .map(PathBuf::from)
                    .unwrap_or_default()
                    .join(rest),
                None => PathBuf::from(d),
            };
            let d = std::path::absolute(&d).unwrap_or(d);
            std::fs::create_dir_all(&d).map_err(|e| format!("--mount-dir {}: {e}", d.display()))?;
            Some(d)
        }
        None if fuse && !container => {
            let d = root.join(mounts::HOST_MNT_NAME);
            std::fs::create_dir_all(&d).map_err(|e| format!("{}: {e}", d.display()))?;
            Some(d)
        }
        None => None,
    };
    let mounts = if container {
        mounts::Supervisor::container()
    } else {
        mounts::Supervisor::new(mount_dir)
    };
    let preflight = preflight(&root, &store, &mounts);
    if mounts.container {
        let failed = preflight
            .iter()
            .filter(|c| c["fatal"] == json!(true) && c["ok"] == json!(false))
            .count();
        if failed > 0 {
            return Err(format!(
                "[preflight] {failed} fatal check(s) failed; exiting."
            ));
        }
    }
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
            tls: tls.as_ref().map(|m| m.kind.to_owned()),
            not_after: tls.as_ref().and_then(|m| tls::expires(&m.cert)),
        }),
        cookie_auth: auth == "cookie",
        webdav,
        dav: dav::Dav::new(),
        s3,
        preflight,
        users,
        mounts,
        health: health::Health::default(),
    });
    for mounted in host_mounts::auto_mount_all(&app) {
        match mounted {
            Ok(mp) => println!("  auto-mounted {mp}"),
            Err(why) => eprintln!("warning: auto-mount {why}"),
        }
    }
    app.state.note(state::Event {
        kind: "manager.started",
        ..Default::default()
    });

    let shown = if host == "127.0.0.1" || host == "::1" {
        "localhost"
    } else {
        &host
    };
    let scheme = if tls.is_some() { "https" } else { "http" };
    println!("aloelite drive manager: {scheme}://{shown}:{port}/");
    println!("  data root: {}", root.display());
    if !source.is_empty() {
        println!("  config: {source}");
    }
    match &admin {
        Some((name, _)) => println!("  sign-in: on (admin: {name})"),
        None => println!("  sign-in: off (configure an admin to turn it on)"),
    }
    match (&app.mounts.dir, app.mounts.missing()) {
        (Some(dir), None) => println!("  mounts: {}", dir.display()),
        (Some(_), Some(why)) => println!("  mounts: off ({why})"),
        (None, _) => {
            println!("  mode: direct only (browser access; --fuse to also mount drives here)")
        }
    }
    if admin.is_none() && !service::LOOPBACK.contains(&host.as_str()) {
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
        match tls_config {
            Some(config) => serve_tls(listener, router, config).await,
            None => axum::serve(listener, router)
                .with_graceful_shutdown(shutdown())
                .await
                .map_err(|e| e.to_string()),
        }
    })?;
    // direct sessions end with the process: unmount what is held
    for rec in app.store.list() {
        if rec.mounted && rec.frontend.as_deref() == Some(app::FRONTEND_DIRECT) {
            let _ = app.registry.lock(&rec);
        }
    }
    // and so do the host's mounts
    end_host_mounts(&app.store, &app.mounts);
    app.mounts.shutdown();
    Ok(())
}

// depth: serving

/// Ctrl-C or SIGTERM.
async fn shutdown() {
    let term = async {
        #[cfg(unix)]
        {
            let mut s = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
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
}

/// What axum::serve does, over a TLS handshake: each connection is
/// handshaken and served on a task of its own, so a slow or failed
/// handshake holds up nobody else, until shutdown.
async fn serve_tls(
    listener: tokio::net::TcpListener,
    router: axum::Router,
    config: std::sync::Arc<rustls::ServerConfig>,
) -> Result<(), String> {
    let acceptor = tokio_rustls::TlsAcceptor::from(config);
    let stop = shutdown();
    tokio::pin!(stop);
    loop {
        let (tcp, _) = tokio::select! {
            accepted = listener.accept() => match accepted {
                Ok(pair) => pair,
                Err(_) => continue,
            },
            _ = &mut stop => return Ok(()),
        };
        let acceptor = acceptor.clone();
        let service = hyper_util::service::TowerToHyperService::new(router.clone());
        tokio::spawn(async move {
            let Ok(stream) = acceptor.accept(tcp).await else {
                return;
            };
            let _ = hyper::server::conn::http1::Builder::new()
                .serve_connection(hyper_util::rt::TokioIo::new(stream), service)
                .with_upgrades()
                .await;
        });
    }
}

/// The start's checks, as GET /health reports them. Direct sessions die
/// with the process, so a record still marked attached is cleared.
/// Every mount on the host a record says this server holds, ended, and
/// the records cleared: at the end of a run, and at the start of the next
/// for whatever an unclean stop left.
fn end_host_mounts(store: &store::Store, mounts: &mounts::Supervisor) -> usize {
    let mut ended = 0;
    for mut rec in store.list() {
        if rec.mounted && rec.frontend.as_deref() == Some(app::FRONTEND_FUSE) {
            if let Some(mp) = rec.mountpoint.as_deref() {
                mounts.unmount(std::path::Path::new(mp));
            }
            rec.mounted = false;
            rec.mountpoint = None;
            rec.frontend = None;
            store.put(&rec);
            ended += 1;
        }
    }
    for mut fsr in store.list_fs() {
        if let Some(mp) = fsr.mountpoint.take() {
            mounts.unmount_drive(std::path::Path::new(&mp));
            fsr.mount_name = None;
            store.put_fs(&fsr);
            ended += 1;
        }
    }
    ended
}

/// `--hash-password`: a password from the terminal (asked twice) or from
/// one line of stdin, printed as the hash admin.password_hash takes.
fn hash_password() -> Result<(), String> {
    use std::io::{BufRead, IsTerminal};
    let stdin = std::io::stdin();
    let secret = if stdin.is_terminal() {
        let first = ask_quietly("Password: ")?;
        if first != ask_quietly("Again: ")? {
            return Err("the two entries differ".into());
        }
        first
    } else {
        let mut line = String::new();
        stdin
            .lock()
            .read_line(&mut line)
            .map_err(|e| e.to_string())?;
        line.trim_end_matches(['\r', '\n']).to_owned()
    };
    if secret.chars().count() < users::PASSWORD_MIN {
        return Err(format!(
            "a password is at least {} characters",
            users::PASSWORD_MIN
        ));
    }
    println!("{}", users::hash_password(&secret));
    Ok(())
}

/// One line from the terminal with echo off.
fn ask_quietly(prompt: &str) -> Result<String, String> {
    use std::io::{BufRead, Write};
    eprint!("{prompt}");
    let _ = std::io::stderr().flush();
    #[cfg(unix)]
    let saved = {
        // SAFETY: tcgetattr/tcsetattr on stdin with a zeroed termios we own
        unsafe {
            let mut t: libc::termios = std::mem::zeroed();
            if libc::tcgetattr(0, &mut t) == 0 {
                let saved = t;
                t.c_lflag &= !libc::ECHO;
                libc::tcsetattr(0, libc::TCSANOW, &t);
                Some(saved)
            } else {
                None
            }
        }
    };
    let mut line = String::new();
    let read = std::io::stdin().lock().read_line(&mut line);
    #[cfg(unix)]
    if let Some(saved) = saved {
        // SAFETY: restoring the settings read above
        unsafe {
            libc::tcsetattr(0, libc::TCSANOW, &saved);
        }
    }
    eprintln!();
    read.map_err(|e| e.to_string())?;
    Ok(line.trim_end_matches(['\r', '\n']).to_owned())
}

/// The container's checks (mounts::container_checks), printed as the
/// Python drive manager prints them, for GET /health.
fn container_preflight() -> Vec<serde_json::Value> {
    mounts::container_checks()
        .into_iter()
        .map(|(name, ok, fatal, detail)| {
            let tag = match (ok, fatal) {
                (true, _) => "OK  ",
                (false, true) => "FAIL",
                (false, false) => "WARN",
            };
            let tail = if detail.is_empty() {
                String::new()
            } else {
                format!(" — {detail}")
            };
            println!("[preflight] {tag} {name}{tail}");
            json!({"name": name, "ok": ok, "fatal": fatal, "detail": detail})
        })
        .collect()
}

fn preflight(
    root: &std::path::Path,
    store: &store::Store,
    mounts: &mounts::Supervisor,
) -> Vec<serde_json::Value> {
    let mut out = if mounts.container {
        container_preflight()
    } else {
        Vec::new()
    };
    if !mounts.container {
        out.push(match (&mounts.dir, mounts.missing()) {
            (None, _) => json!({
                "name": "direct-only mode",
                "ok": true,
                "fatal": false,
                "detail": "FUSE checks skipped (start with --mount-dir PATH to mount)",
            }),
            (Some(dir), missing) => json!({
                "name": format!("FUSE mounts under {}", dir.display()),
                "ok": missing.is_none(),
                "fatal": false,
                "detail": missing.unwrap_or_default(),
            }),
        });
    }
    let stale = end_host_mounts(store, mounts);
    if stale > 0 {
        out.push(json!({
            "name": "stale host mounts",
            "ok": true,
            "fatal": false,
            "detail": format!("{stale} cleared (mounts end with the manager process)"),
        }));
    }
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
