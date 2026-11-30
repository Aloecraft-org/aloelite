//! Held engine sessions: the FUSE-less ("direct") frontend. The port of
//! `manager/engine/direct.py`.
//!
//! An attached volume has one engine mount per client: each browser or
//! device that attaches gets its own mount row (its own token, its own lock
//! attribution), so the mounts listing reads as an audit of who is
//! attached. Unlike the reference, each client also has its own SQLite
//! connection. A cipher lives on a connection, and with one connection per
//! client nothing has to be saved and restored when one of several clients
//! detaches; SQLite's own locking keeps the connections of one file in step.
//!
//! Entry points:
//!   Registry::unlock(rec, pin, path, principal)   first client; its token
//!   Registry::attach(rec, pin, principal)         another client; its token
//!   Registry::detach(rec, token)                  one client; true if last
//!   Registry::lock(rec)                           every client
//!   Registry::client(vid, Auth)                   one client's connection
//!   Registry::{is_unlocked, principals, mount_ids, reclaim}
//!   mounts_of_others(path, mine)                  mounts held elsewhere
//!   cap(db, bytes), is_full(err), free_bytes(db), size_of(path)
//!
//! Configurable values:
//!   PLAIN_TOKEN_BYTES   the length of a plain volume's client token
//!
//! Fan-out: Auth, the two ways a request reaches a client: as the shared
//! first client (plain volumes, auth off) or by its own token.

use std::collections::HashMap;
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};

use aloelite_core::crypto::EncMode;
use aloelite_core::ops::{self, MountOptions};
use aloelite_core::types::{MountId, VolumeId};
use aloelite_core::{Db, FsError};

use crate::store::VolumeRecord;

pub const PLAIN_TOKEN_BYTES: usize = 16;

pub enum Auth<'a> {
    /// The first client's mount: what a plain volume, or auth off, uses.
    Shared,
    /// This token's own mount, or NotAuthorized (None: no token sent).
    Token(Option<&'a str>),
}

#[derive(Debug)]
pub enum RegErr {
    AlreadyMounted,
    NotMounted,
    NotAuthorized,
    BadPin,
    EncryptionMismatch(String),
    MountFailed(String),
}

/// One client's connection and its engine mount.
pub struct Client {
    pub db: Db,
    pub mount: MountId,
    pub volume: VolumeId,
}

struct Entry {
    token: String,
    principal: Option<String>,
    mount_id: String,
    client: Arc<Mutex<Client>>,
}

#[derive(Default)]
struct VolumeSession {
    /// In attach order; the first is the shared client.
    clients: Vec<Entry>,
}

#[derive(Default)]
pub struct Registry {
    sessions: Mutex<HashMap<String, Arc<Mutex<VolumeSession>>>>,
    /// The host's limit on a drive's size, set on each connection opened.
    pub drive_limit: AtomicI64,
}

// ---------------------------------------------------------------------------
// depth: sessions
// ---------------------------------------------------------------------------

pub fn lock_client(c: &Arc<Mutex<Client>>) -> MutexGuard<'_, Client> {
    c.lock().unwrap_or_else(|p| p.into_inner())
}

impl Registry {
    fn sessions(&self) -> MutexGuard<'_, HashMap<String, Arc<Mutex<VolumeSession>>>> {
        self.sessions.lock().unwrap_or_else(|p| p.into_inner())
    }

    fn session(&self, vid: &str) -> Option<Arc<Mutex<VolumeSession>>> {
        self.sessions().get(vid).cloned()
    }

    pub fn is_unlocked(&self, vid: &str) -> bool {
        self.sessions().contains_key(vid)
    }

    /// One new client: a connection of its own, mounted.
    fn open_client(
        &self,
        rec: &VolumeRecord,
        pin: Option<&[u8]>,
        path: &str,
        principal: Option<&str>,
        create: bool,
    ) -> Result<(Client, String), RegErr> {
        let mut db = aloelite_store::file::open(path)
            .map_err(|e| RegErr::MountFailed(format!("cannot open the drive: {e}")))?;
        cap(&db, self.drive_limit.load(Ordering::Relaxed));
        let fail = |e: FsError| match e {
            FsError::BadKey => RegErr::BadPin,
            FsError::EncryptionRequired { msg } => RegErr::EncryptionMismatch(msg),
            other => RegErr::MountFailed(format!("{}: {other}", code_name(&other))),
        };
        let volume = match resolve_volume_name(&mut db, &rec.name).map_err(fail)? {
            Some(v) => v,
            None if create => {
                ops::create_volume(
                    &mut db,
                    Some(&rec.name),
                    crate::config::DEFAULT_CHUNK_SIZE as usize,
                    pin,
                    EncMode::Convergent,
                )
                .map_err(fail)?
                .id
            }
            None => {
                return Err(RegErr::MountFailed(
                    "the drive holds no volume of this name".into(),
                ));
            }
        };
        if let Err(e) = aloelite_fuse::holder::retire_dead(&mut db, &volume) {
            eprintln!("could not retire dead mounts on {:?}: {e}", rec.name);
        }
        let holder = aloelite_fuse::holder::identity();
        let mount = ops::mount(
            &mut db,
            &volume,
            &MountOptions {
                pin,
                principal,
                allow_overlap: true,
                holder: holder.as_deref(),
                ..MountOptions::default()
            },
        )
        .map_err(fail)?;
        let token = match db.session() {
            Some(s) => hex::encode(&s.token[..]),
            None => {
                let mut b = [0u8; PLAIN_TOKEN_BYTES];
                getrandom::getrandom(&mut b).expect("the OS has no randomness to give");
                hex::encode(b)
            }
        };
        Ok((Client { db, mount, volume }, token))
    }

    fn entry(client: Client, token: String, principal: Option<&str>) -> Entry {
        Entry {
            token,
            principal: principal.map(str::to_owned),
            mount_id: client.mount.0.clone(),
            client: Arc::new(Mutex::new(client)),
        }
    }

    /// Open the volume for its first client; returns that client's token.
    pub fn unlock(
        &self,
        rec: &VolumeRecord,
        pin: Option<&[u8]>,
        path: &str,
        principal: Option<&str>,
    ) -> Result<String, RegErr> {
        if self.is_unlocked(&rec.id) {
            return Err(RegErr::AlreadyMounted);
        }
        let (client, token) = self.open_client(rec, pin, path, principal, true)?;
        let mut sessions = self.sessions();
        if sessions.contains_key(&rec.id) {
            let mut c = client;
            let _ = ops::unmount(&mut c.db, &c.mount);
            return Err(RegErr::AlreadyMounted);
        }
        let session = VolumeSession {
            clients: vec![Self::entry(client, token.clone(), principal)],
        };
        sessions.insert(rec.id.clone(), Arc::new(Mutex::new(session)));
        Ok(token)
    }

    /// Another client on an attached volume. An encrypted volume asks for
    /// the PIN again: each device proves it may hold the key.
    pub fn attach(
        &self,
        rec: &VolumeRecord,
        pin: Option<&[u8]>,
        path: &str,
        principal: Option<&str>,
    ) -> Result<String, RegErr> {
        let session = self.session(&rec.id).ok_or(RegErr::NotMounted)?;
        let (client, token) = self.open_client(rec, pin, path, principal, false)?;
        let mut s = session.lock().unwrap_or_else(|p| p.into_inner());
        if s.clients.is_empty() {
            return Err(RegErr::NotMounted);
        }
        s.clients
            .push(Self::entry(client, token.clone(), principal));
        Ok(token)
    }

    /// Unmount one client's mount. True when it was the last.
    pub fn detach(&self, rec: &VolumeRecord, token: &str) -> Result<bool, RegErr> {
        let session = self.session(&rec.id).ok_or(RegErr::NotMounted)?;
        let mut s = session.lock().unwrap_or_else(|p| p.into_inner());
        let at = find(&s.clients, Some(token)).ok_or(RegErr::NotAuthorized)?;
        let gone = s.clients.remove(at);
        close(&gone.client);
        if !s.clients.is_empty() {
            return Ok(false);
        }
        let mut sessions = self.sessions();
        if sessions
            .get(&rec.id)
            .is_some_and(|x| Arc::ptr_eq(x, &session))
        {
            sessions.remove(&rec.id);
        }
        Ok(true)
    }

    /// End every client's mount on the volume.
    pub fn lock(&self, rec: &VolumeRecord) -> Result<(), RegErr> {
        let session = self.sessions().remove(&rec.id).ok_or(RegErr::NotMounted)?;
        let mut s = session.lock().unwrap_or_else(|p| p.into_inner());
        for e in s.clients.drain(..) {
            close(&e.client);
        }
        Ok(())
    }

    /// The client a request may use.
    pub fn client(&self, vid: &str, auth: Auth<'_>) -> Result<Arc<Mutex<Client>>, RegErr> {
        let session = self.session(vid).ok_or(RegErr::NotMounted)?;
        let s = session.lock().unwrap_or_else(|p| p.into_inner());
        let at = match auth {
            Auth::Shared => (!s.clients.is_empty())
                .then_some(0)
                .ok_or(RegErr::NotMounted)?,
            Auth::Token(t) => find(&s.clients, t).ok_or(RegErr::NotAuthorized)?,
        };
        Ok(s.clients[at].client.clone())
    }

    /// engine mount id -> who attached it.
    pub fn principals(&self, vid: &str) -> HashMap<String, Option<String>> {
        let Some(session) = self.session(vid) else {
            return HashMap::new();
        };
        let s = session.lock().unwrap_or_else(|p| p.into_inner());
        s.clients
            .iter()
            .map(|e| (e.mount_id.clone(), e.principal.clone()))
            .collect()
    }

    /// Every engine mount this registry holds.
    pub fn mount_ids(&self) -> std::collections::HashSet<String> {
        let sessions: Vec<_> = self.sessions().values().cloned().collect();
        sessions
            .iter()
            .flat_map(|s| {
                let s = s.lock().unwrap_or_else(|p| p.into_inner());
                s.clients
                    .iter()
                    .map(|e| e.mount_id.clone())
                    .collect::<Vec<_>>()
            })
            .collect()
    }
}

fn find(clients: &[Entry], token: Option<&str>) -> Option<usize> {
    let token = token.filter(|t| !t.is_empty())?;
    // every entry is compared, so the time taken does not say which matched
    let mut hit = None;
    for (i, e) in clients.iter().enumerate() {
        if constant_eq(e.token.as_bytes(), token.as_bytes()) {
            hit = Some(i);
        }
    }
    hit
}

fn constant_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

fn close(client: &Arc<Mutex<Client>>) {
    let mut c = lock_client(client);
    let Client { db, mount, .. } = &mut *c;
    let _ = ops::unmount(db, mount);
}

/// The facade's rule for a name: the most recently created volume of that
/// name wins.
pub fn resolve_volume_name(db: &mut Db, name: &str) -> aloelite_core::Result<Option<VolumeId>> {
    Ok(ops::list_volumes(db)?
        .into_iter()
        .filter(|v| v.name.as_deref() == Some(name))
        .max_by(|x, y| (x.created_at, &x.id.0).cmp(&(y.created_at, &y.id.0)))
        .map(|v| v.id))
}

pub fn code_name(e: &FsError) -> String {
    match e.code() {
        Some(c) => camel(c),
        None => match e {
            FsError::Sqlite(_) => "OperationalError".into(),
            _ => "FsError".into(),
        },
    }
}

/// `not_found` -> `NotFound`: the reference's exception names.
fn camel(code: &str) -> String {
    code.split('_')
        .map(|w| {
            let mut c = w.chars();
            c.next()
                .map(|f| f.to_ascii_uppercase().to_string() + c.as_str())
                .unwrap_or_default()
        })
        .collect()
}

// ---------------------------------------------------------------------------
// depth: the size limit, held by SQLite (manager/engine/limits.py)
// ---------------------------------------------------------------------------

/// Hold a connection to a file of at most `max_bytes`; 0 is no limit.
pub fn cap(db: &Db, max_bytes: i64) {
    if max_bytes <= 0 {
        return;
    }
    let con = db.connection();
    let page: i64 = con
        .query_row("PRAGMA page_size", [], |r| r.get(0))
        .unwrap_or(4096);
    let _ = con.query_row(
        &format!("PRAGMA max_page_count={}", (max_bytes / page).max(1)),
        [],
        |_| Ok(()),
    );
}

/// SQLITE_FULL: the page limit, or the host's disk.
pub fn is_full(e: &FsError) -> bool {
    matches!(e, FsError::Sqlite(rusqlite::Error::SqliteFailure(f, _))
        if f.code == rusqlite::ErrorCode::DiskFull)
}

/// How much of a drive's file is free to be written again.
pub fn free_bytes(db: &Db) -> i64 {
    let con = db.connection();
    let pages: i64 = con
        .query_row("PRAGMA freelist_count", [], |r| r.get(0))
        .unwrap_or(0);
    let size: i64 = con
        .query_row("PRAGMA page_size", [], |r| r.get(0))
        .unwrap_or(0);
    pages * size
}

/// A drive's size as SQLite counts it: its pages, the ones still in the
/// write-ahead log included. None when there is no file.
pub fn size_of(path: &str) -> Option<i64> {
    let on_disk = std::fs::metadata(path).ok()?.len() as i64;
    match std::fs::metadata(format!("{path}-wal")) {
        Ok(m) if m.len() > 0 => {}
        _ => return Some(on_disk),
    }
    let con = rusqlite::Connection::open_with_flags(
        path,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY | rusqlite::OpenFlags::SQLITE_OPEN_NO_MUTEX,
    );
    let Ok(con) = con else {
        return Some(on_disk);
    };
    let _ = con.busy_timeout(std::time::Duration::from_secs(1));
    let count: rusqlite::Result<i64> = con.query_row("PRAGMA page_count", [], |r| r.get(0));
    let size: rusqlite::Result<i64> = con.query_row("PRAGMA page_size", [], |r| r.get(0));
    match (count, size) {
        (Ok(c), Ok(s)) => Some(c * s),
        _ => Some(on_disk),
    }
}

/// volume name -> valid engine mounts on it that somebody else holds, for
/// the drive at `path`. A drive no process has open (no -shm) is not
/// opened and has none.
pub fn mounts_of_others(
    path: &str,
    mine: &std::collections::HashSet<String>,
) -> HashMap<String, i64> {
    let mut out = HashMap::new();
    if !std::path::Path::new(&format!("{path}-shm")).exists() {
        return out;
    }
    let Ok(mut db) = aloelite_store::file::open_existing(path) else {
        return out;
    };
    let (Ok(vols), Ok(mounts)) = (
        ops::list_volumes(&mut db),
        ops::list_mounts(&mut db, None, false),
    ) else {
        return out;
    };
    let names: HashMap<_, _> = vols.into_iter().map(|v| (v.id, v.name)).collect();
    let now = db.now_ns();
    for m in mounts {
        if mine.contains(&m.id.0) || aloelite_fuse::holder::is_gone(m.holder.as_deref()) {
            continue;
        }
        if m.expires_at.is_some_and(|e| e <= now) {
            continue;
        }
        if let Some(Some(name)) = names.get(&m.volume) {
            *out.entry(name.clone()).or_insert(0) += 1;
        }
    }
    let _ = db.close();
    out
}
