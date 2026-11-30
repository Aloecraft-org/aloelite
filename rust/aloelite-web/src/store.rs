//! The volume registry: `volumes.json` in the data folder, byte for byte the
//! file `manager/engine/store.py` writes (schema v2), so the Python drive
//! manager and this one can take turns on one data folder.
//!
//! Entry points:
//!   Store::open(path)                        load, or make an empty file
//!   Store::{get, put, delete, list}           volume records
//!   Store::{get_fs, put_fs, delete_fs, list_fs, volumes_of}   drive records
//!   webdav_on(volume, drive), drive_webdav_on(drive)
//!   new_id()                                  a uuid4 as 32 hex digits
//!
//! Configurable values:
//!   SCHEMA_VERSION   the file's `version`
//!
//! Fan-out: none. Every write rewrites the whole file atomically (a temp
//! file beside it, fsync, rename) under one lock, as the reference does.

use std::path::{Path, PathBuf};
use std::sync::Mutex;

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

pub const SCHEMA_VERSION: i64 = 2;

/// One drive: one backing .sqlite file.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct FilesystemRecord {
    pub id: String,
    pub display_name: String,
    pub sqlite_path: String,
    pub created_at: f64,
    #[serde(default)]
    pub mount_name: Option<String>,
    #[serde(default)]
    pub mountpoint: Option<String>,
    #[serde(default)]
    pub webdav: Option<bool>,
}

/// One volume of a drive.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct VolumeRecord {
    pub id: String,
    pub name: String,
    pub fs_id: String,
    pub encrypted: bool,
    pub created_at: f64,
    pub mounted: bool,
    pub mountpoint: Option<String>,
    #[serde(default)]
    pub frontend: Option<String>,
    #[serde(default)]
    pub auto_mount: bool,
    #[serde(default)]
    pub mount_name: Option<String>,
    #[serde(default)]
    pub pin_env: Option<String>,
    #[serde(default)]
    pub pin_file: Option<String>,
    #[serde(default)]
    pub webdav: Option<bool>,
}

impl VolumeRecord {
    pub fn new(id: String, name: String, fs_id: String, encrypted: bool, created_at: f64) -> Self {
        VolumeRecord {
            id,
            name,
            fs_id,
            encrypted,
            created_at,
            mounted: false,
            mountpoint: None,
            frontend: None,
            auto_mount: false,
            mount_name: None,
            pin_env: None,
            pin_file: None,
            webdav: None,
        }
    }
}

/// What a drive gives the volumes that have no WebDAV setting of their own.
pub fn drive_webdav_on(drive: Option<&FilesystemRecord>) -> bool {
    drive.is_some_and(|d| d.webdav == Some(true))
}

/// Whether WebDAV serves `volume` on a host that serves WebDAV.
pub fn webdav_on(volume: &VolumeRecord, drive: Option<&FilesystemRecord>) -> bool {
    volume.webdav.unwrap_or_else(|| drive_webdav_on(drive))
}

/// A uuid4 as 32 lower-case hex digits, as Python's `uuid.uuid4().hex`.
pub fn new_id() -> String {
    let mut b = [0u8; 16];
    getrandom::getrandom(&mut b).expect("the OS has no randomness to give");
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    hex::encode(b)
}

// ---------------------------------------------------------------------------
// depth: the file
// ---------------------------------------------------------------------------

#[derive(Default)]
struct Inner {
    filesystems: Vec<FilesystemRecord>,
    volumes: Vec<VolumeRecord>,
    pending: Vec<String>,
}

pub struct Store {
    path: PathBuf,
    inner: Mutex<Inner>,
}

impl Store {
    pub fn open(path: &Path) -> std::io::Result<Store> {
        let store = Store {
            path: path.to_owned(),
            inner: Mutex::new(Inner::default()),
        };
        if !path.exists() {
            store.flush(&store.lock())?;
            return Ok(store);
        }
        let doc: Value = serde_json::from_slice(&std::fs::read(path)?)
            .map_err(|e| std::io::Error::other(format!("{}: {e}", path.display())))?;
        if doc.get("version").and_then(Value::as_i64).unwrap_or(1) < SCHEMA_VERSION {
            return Err(std::io::Error::other(format!(
                "{} is a version 1 registry; start the Python drive manager once to migrate it",
                path.display()
            )));
        }
        let mut inner = store.lock();
        let records = |key: &str| -> Vec<Value> {
            doc.get(key)
                .and_then(Value::as_object)
                .map(|m| m.values().cloned().collect())
                .unwrap_or_default()
        };
        inner.filesystems = records("filesystems")
            .into_iter()
            .filter_map(|v| serde_json::from_value(v).ok())
            .collect();
        inner.volumes = records("volumes")
            .into_iter()
            .filter_map(|v| serde_json::from_value(v).ok())
            .collect();
        inner.pending = doc
            .get("pending_unmounts")
            .and_then(|v| serde_json::from_value(v.clone()).ok())
            .unwrap_or_default();
        drop(inner);
        Ok(store)
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|p| p.into_inner())
    }

    fn flush(&self, inner: &Inner) -> std::io::Result<()> {
        let mut fs = Map::new();
        for r in &inner.filesystems {
            fs.insert(r.id.clone(), serde_json::to_value(r).unwrap());
        }
        let mut vs = Map::new();
        for r in &inner.volumes {
            vs.insert(r.id.clone(), serde_json::to_value(r).unwrap());
        }
        let doc = serde_json::json!({
            "version": SCHEMA_VERSION,
            "filesystems": fs,
            "volumes": vs,
            "pending_unmounts": inner.pending,
        });
        let dir = self.path.parent().unwrap_or(Path::new("."));
        let tmp = dir.join(format!(".volumes.{}.tmp", new_id()));
        let res = (|| {
            use std::io::Write;
            let mut f = std::fs::File::create(&tmp)?;
            f.write_all(&serde_json::to_vec_pretty(&doc)?)?;
            f.sync_all()?;
            std::fs::rename(&tmp, &self.path)
        })();
        if res.is_err() {
            let _ = std::fs::remove_file(&tmp);
        }
        res
    }

    fn write(&self, f: impl FnOnce(&mut Inner)) {
        let mut inner = self.lock();
        f(&mut inner);
        if let Err(e) = self.flush(&inner) {
            eprintln!("could not write {}: {e}", self.path.display());
        }
    }

    // -- volumes --------------------------------------------------------------

    pub fn get(&self, id: &str) -> Option<VolumeRecord> {
        self.lock().volumes.iter().find(|v| v.id == id).cloned()
    }

    pub fn put(&self, rec: &VolumeRecord) {
        self.write(|i| match i.volumes.iter_mut().find(|v| v.id == rec.id) {
            Some(v) => *v = rec.clone(),
            None => i.volumes.push(rec.clone()),
        });
    }

    pub fn delete(&self, id: &str) {
        self.write(|i| i.volumes.retain(|v| v.id != id));
    }

    pub fn list(&self) -> Vec<VolumeRecord> {
        self.lock().volumes.clone()
    }

    // -- drives ---------------------------------------------------------------

    pub fn get_fs(&self, id: &str) -> Option<FilesystemRecord> {
        self.lock().filesystems.iter().find(|f| f.id == id).cloned()
    }

    pub fn put_fs(&self, rec: &FilesystemRecord) {
        self.write(
            |i| match i.filesystems.iter_mut().find(|f| f.id == rec.id) {
                Some(f) => *f = rec.clone(),
                None => i.filesystems.push(rec.clone()),
            },
        );
    }

    /// Refused (false) while volumes still reference the drive.
    pub fn delete_fs(&self, id: &str) -> bool {
        let mut ok = true;
        self.write(|i| {
            if i.volumes.iter().any(|v| v.fs_id == id) {
                ok = false;
            } else {
                i.filesystems.retain(|f| f.id != id);
            }
        });
        ok
    }

    pub fn list_fs(&self) -> Vec<FilesystemRecord> {
        self.lock().filesystems.clone()
    }

    pub fn volumes_of(&self, fs_id: &str) -> Vec<VolumeRecord> {
        self.lock()
            .volumes
            .iter()
            .filter(|v| v.fs_id == fs_id)
            .cloned()
            .collect()
    }

    /// A volume's backing file, through its drive.
    pub fn sqlite_path_of(&self, rec: &VolumeRecord) -> Option<String> {
        self.get_fs(&rec.fs_id).map(|f| f.sqlite_path)
    }

    pub fn readable(&self) -> bool {
        self.path.exists()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn records_survive_a_reopen_and_ids_look_like_uuid4() {
        let dir = std::env::temp_dir().join(format!("aloelite-web-store-{}", new_id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("volumes.json");
        let s = Store::open(&path).unwrap();
        let fs = FilesystemRecord {
            id: new_id(),
            display_name: "d".into(),
            sqlite_path: "/x.sqlite".into(),
            created_at: 1.5,
            mount_name: None,
            mountpoint: None,
            webdav: None,
        };
        s.put_fs(&fs);
        s.put(&VolumeRecord::new(
            new_id(),
            "v".into(),
            fs.id.clone(),
            false,
            2.0,
        ));
        let again = Store::open(&path).unwrap();
        assert_eq!(again.list_fs().len(), 1);
        assert_eq!(again.volumes_of(&fs.id)[0].name, "v");
        assert!(!again.delete_fs(&fs.id));
        let id = new_id();
        assert_eq!(id.len(), 32);
        assert_eq!(&id[12..13], "4");
        std::fs::remove_dir_all(dir).unwrap();
    }
}
