//! A drive's mount on the host: one directory under the mount directory,
//! each of the drive's volumes mounted in a subdirectory of it. And a
//! volume's own mount. The routes in drives.rs call these; mounts.rs
//! starts and stops the children.
//!
//! Entry points:
//!   dir_name(text, fallback)   text as one directory name
//!   volume_dir(app, rec)       the subdirectory a volume takes in its drive
//!   fuse_mount(...)            mount one volume, ending its sessions first
//!   mount_to_drive(...)        one volume under its drive, and how it went
//!   unmount_drive(app, req, fsr)   the drive's volumes, then its directory
//!   unmount_volume(app, rec)   one volume's mount, and its record cleared
//!   auto_mount_all(app)        at start, the volumes mounted with persist
//!
//! Configurable values:
//!   DIR_NAME_FILL   what stands in for characters a directory name drops
//!   NOT_YET         reasons a volume is not mounted that are not failures
//!
//! Fan-out: none.

use std::path::{Path, PathBuf};

use serde_json::{Value, json};

use crate::app::{App, FRONTEND_DIRECT, FRONTEND_FUSE, Req};
use crate::mounts::MountErr;
use crate::registry::RegErr;
use crate::store::{FilesystemRecord, VolumeRecord};

pub const DIR_NAME_FILL: char = '-';
pub const NOT_YET: &[&str] = &["PIN required", "mounted elsewhere"];

/// Whether `name` is one directory name the mount directory takes:
/// letters, digits, '.', '_', '-', not starting with '.' or '-', at most
/// 128 characters.
pub fn valid_mount_name(name: &str) -> bool {
    let mut chars = name.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    name.len() <= 128
        && (first.is_ascii_alphanumeric() || first == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
}

/// `text` as one directory name, or `fallback` when nothing of it is left
/// ("My photos" -> "My-photos", "..": the fallback).
pub fn dir_name(text: &str, fallback: &str) -> String {
    let mut out = String::new();
    let mut filling = false;
    for c in text.chars() {
        if c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-') {
            out.push(c);
            filling = false;
        } else if !filling {
            out.push(DIR_NAME_FILL);
            filling = true;
        }
    }
    let trimmed: String = out
        .trim_start_matches(['.', '-'])
        .chars()
        .take(128)
        .collect();
    let trimmed = trimmed.trim_end_matches(DIR_NAME_FILL);
    if valid_mount_name(trimmed) {
        trimmed.to_owned()
    } else {
        fallback.to_owned()
    }
}

/// The subdirectory a volume takes under its drive's mount: its name, or
/// its id when another volume of the drive would take the same one, or
/// holds it already (mounted under the name it had before a rename).
pub fn volume_dir(app: &App, rec: &VolumeRecord) -> String {
    let mine = dir_name(&rec.name, &rec.id);
    for other in app.store.volumes_of(&rec.fs_id) {
        if other.id == rec.id {
            continue;
        }
        let held = other
            .mountpoint
            .as_deref()
            .map(|m| {
                m.trim_end_matches('/')
                    .rsplit('/')
                    .next()
                    .unwrap_or("")
                    .to_owned()
            })
            .unwrap_or_default();
        if mine == dir_name(&other.name, &other.id) || mine == held {
            return rec.id.clone();
        }
    }
    mine
}

/// What a mount can end with, as the routes answer it.
pub enum Refused {
    BadPin(String),
    Mount(MountErr),
}

/// Mount a volume on the host at `under`/`directory` (or `directory`
/// alone). The sessions the volume has are ended first, because the
/// engine refuses a host mount of a volume a session still holds; what
/// can be known to fail is asked before that, so it costs nobody a
/// session: whether the host mounts, and an encrypted volume's PIN.
pub fn fuse_mount(
    app: &App,
    req: Option<&Req>,
    rec: &VolumeRecord,
    pin: Option<&str>,
    directory: &str,
    under: Option<&str>,
) -> Result<PathBuf, Refused> {
    let Some(dir) = app.mounts.dir.clone() else {
        return Err(Refused::Mount(MountErr::Unavailable(
            crate::app::MOUNTS_OFF.into(),
        )));
    };
    let attached = rec.mounted && rec.frontend.as_deref() == Some(FRONTEND_DIRECT);
    if attached && valid_mount_name(directory) {
        if let Some(why) = app.mounts.missing() {
            return Err(Refused::Mount(MountErr::Unavailable(why)));
        }
        if rec.encrypted && app.registry.is_unlocked(&rec.id) {
            let path = app.store.sqlite_path_of(rec).unwrap_or_default();
            match app
                .registry
                .attach(rec, pin.map(str::as_bytes), &path, None)
            {
                Ok(token) => {
                    let _ = app.registry.detach(rec, &token);
                }
                Err(e @ (RegErr::BadPin | RegErr::EncryptionMismatch(_))) => {
                    return Err(Refused::BadPin(e.to_string()));
                }
                Err(_) => {} // its last session ended meanwhile
            }
        }
        if app.registry.lock(rec).is_ok() {
            app.note(req, "volume.detached", Some(rec), None, None, None);
        }
        let mut cleared = app.store.get(&rec.id).unwrap_or_else(|| rec.clone());
        cleared.mounted = false;
        cleared.mountpoint = None;
        cleared.frontend = None;
        app.store.put(&cleared);
    }
    let mountpoint = match under {
        Some(drive) => dir.join(drive).join(directory),
        None => dir.join(directory),
    };
    let file = app.store.sqlite_path_of(rec).unwrap_or_default();
    match app
        .mounts
        .mount(Path::new(&file), &rec.name, pin, &mountpoint)
    {
        Ok(()) => Ok(mountpoint),
        Err(MountErr::BadPin) => Err(Refused::BadPin("wrong PIN".into())),
        Err(e) => Err(Refused::Mount(e)),
    }
}

/// Mount one volume under its drive's directory, and say how it went. One
/// volume's failure is reported, never raised: the others still mount.
pub fn mount_to_drive(
    app: &App,
    req: Option<&Req>,
    rec: &VolumeRecord,
    fsr: &FilesystemRecord,
    pin: Option<&str>,
) -> Value {
    let mut out = json!({"id": rec.id, "name": rec.name, "mounted": false});
    if rec.mounted && rec.frontend.as_deref() != Some(FRONTEND_DIRECT) {
        out["reason"] = json!("mounted elsewhere");
        return out;
    }
    if rec.encrypted && pin.is_none() {
        out["reason"] = json!("PIN required");
        return out;
    }
    let directory = volume_dir(app, rec);
    let drive = fsr.mount_name.clone().unwrap_or_default();
    let mountpoint = match fuse_mount(app, req, rec, pin, &directory, Some(&drive)) {
        Ok(mp) => mp,
        Err(Refused::BadPin(_)) => {
            out["reason"] = json!("wrong PIN");
            return out;
        }
        Err(Refused::Mount(MountErr::Timeout)) => {
            out["reason"] = json!("not ready in time");
            return out;
        }
        Err(Refused::Mount(e)) => {
            out["reason"] = json!(e.to_string());
            return out;
        }
    };
    let mp = mountpoint.to_string_lossy().into_owned();
    let mut rec = app.store.get(&rec.id).unwrap_or_else(|| rec.clone());
    rec.mounted = true;
    rec.mountpoint = Some(mp.clone());
    rec.frontend = Some(FRONTEND_FUSE.into());
    app.store.put(&rec);
    let host_path = app.host_path(&format!("{drive}/{directory}"));
    app.note(
        req,
        "volume.mounted",
        Some(&rec),
        None,
        Some(mp.clone()),
        Some(json!({"host_path": host_path})),
    );
    out["mounted"] = json!(true);
    out["mountpoint"] = json!(mp);
    out["host_path"] = json!(host_path);
    out
}

/// One volume's mount on the host ended, and its record cleared.
pub fn unmount_volume(app: &App, rec: &VolumeRecord) -> VolumeRecord {
    if let Some(mp) = rec.mountpoint.as_deref() {
        app.mounts.unmount(Path::new(mp));
    }
    let mut rec = app.store.get(&rec.id).unwrap_or_else(|| rec.clone());
    rec.mounted = false;
    rec.mountpoint = None;
    rec.frontend = None;
    rec.auto_mount = false;
    app.store.put(&rec);
    rec
}

/// Unmount the volumes under a drive's directory, then remove it.
pub fn unmount_drive(app: &App, req: Option<&Req>, fsr: &FilesystemRecord) {
    let Some(dir) = fsr.mountpoint.as_deref() else {
        return;
    };
    let prefix = format!("{}/", dir.trim_end_matches('/'));
    for rec in app.store.volumes_of(&fsr.id) {
        let under = rec.mounted
            && rec.frontend.as_deref() == Some(FRONTEND_FUSE)
            && rec
                .mountpoint
                .as_deref()
                .is_some_and(|m| m.starts_with(&prefix));
        if under {
            let rec = unmount_volume(app, &rec);
            app.note(req, "volume.unmounted", Some(&rec), None, None, None);
        }
    }
    app.mounts.unmount_drive(Path::new(dir));
    let mut fsr = app.store.get_fs(&fsr.id).unwrap_or_else(|| fsr.clone());
    fsr.mount_name = None;
    fsr.mountpoint = None;
    app.store.put_fs(&fsr);
}

/// At start: every volume mounted with `persist`, mounted again at its
/// own directory, its PIN read from the variable or file it named. One
/// that fails is reported and skipped; the rest still mount.
pub fn auto_mount_all(app: &App) -> Vec<Result<String, String>> {
    let mut out = Vec::new();
    for rec in app.store.list() {
        if !rec.auto_mount || rec.mounted {
            continue;
        }
        let failed = |why: String| Err(format!("{} ({}): {why}", rec.id, rec.name));
        let pin = match auto_pin(&rec) {
            Ok(p) => p,
            Err(why) => {
                out.push(failed(why));
                continue;
            }
        };
        let directory = rec.mount_name.clone().unwrap_or_else(|| rec.id.clone());
        match fuse_mount(app, None, &rec, pin.as_deref(), &directory, None) {
            Ok(mp) => {
                let mp = mp.to_string_lossy().into_owned();
                let mut rec = rec.clone();
                rec.mounted = true;
                rec.mountpoint = Some(mp.clone());
                rec.frontend = Some(FRONTEND_FUSE.into());
                app.store.put(&rec);
                out.push(Ok(mp));
            }
            Err(Refused::BadPin(why)) => out.push(failed(why)),
            Err(Refused::Mount(e)) => out.push(failed(e.to_string())),
        }
    }
    out
}

fn auto_pin(rec: &VolumeRecord) -> Result<Option<String>, String> {
    if let Some(var) = &rec.pin_env {
        return std::env::var(var)
            .map(Some)
            .map_err(|_| format!("env var '{var}' is not set"));
    }
    if let Some(file) = &rec.pin_file {
        let path = match file.strip_prefix("~/") {
            Some(rest) => std::env::var_os("HOME")
                .map(PathBuf::from)
                .unwrap_or_default()
                .join(rest),
            None => PathBuf::from(file),
        };
        let text = std::fs::read_to_string(&path).map_err(|e| format!("{file}: {e}"))?;
        return Ok(Some(text.trim_end_matches('\n').to_owned()));
    }
    Ok(None)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_become_one_directory_name() {
        assert_eq!(dir_name("Family photos", "id"), "Family-photos");
        assert_eq!(dir_name("raw files", "id"), "raw-files");
        assert_eq!(dir_name("a  /  b", "id"), "a-b");
        assert_eq!(dir_name("..", "id"), "id");
        assert_eq!(dir_name("-x-", "id"), "x");
        assert_eq!(dir_name("日本", "id"), "id");
        assert!(
            valid_mount_name("2024") && !valid_mount_name(".hidden") && !valid_mount_name("a/b")
        );
    }
}
