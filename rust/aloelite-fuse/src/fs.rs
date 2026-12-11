//! The `fuser::Filesystem` implementation: every handler `aloelite/fuse.py`
//! implements, and no more, so a volume behaves identically whichever daemon
//! serves it.
//!
//! The engine holds one SQLite connection and is single-writer, so all state
//! lives behind one [`std::sync::Mutex`] and every FUSE request serializes
//! through it — the same single-connection model as the reference daemon's
//! trio loop, and what lets the lease-renewal thread share the connection
//! safely. `fuser` calls handlers through `&self`; the mutex is the interior
//! mutability that bridges that to the engine's `&mut Db`.
//!
//! Handlers deliberately left to their trait defaults, matching the
//! reference so `doc/COMPATIBILITY.md` reads the same for both:
//! `fallocate` (glibc emulates via zero-writes), `lseek`
//! (`SEEK_HOLE`/`SEEK_DATA` degrade to whole-file-is-data), and
//! `getlk`/`setlk` (POSIX locks stay kernel-arbitrated per mount; claiming
//! them would move intra-mount arbitration here too — the cross-mount D-4
//! upgrade is a recorded follow-up).

use std::collections::HashMap;
use std::ffi::OsStr;
use std::sync::Mutex;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use aloelite_core::records::{DirEntry, NodeInfo};
use aloelite_core::types::{MountId, NodeId, NodeType, Ownership, WriteMode};
use aloelite_core::{Db, Descriptor, FsError, Result};
use fuser::{
    Errno, FileAttr, FileHandle, FileType, Filesystem, Generation, INodeNo, LockOwner, OpenFlags,
    Owner, ReplyAttr, ReplyCreate, ReplyData, ReplyDirectory, ReplyEmpty, ReplyEntry, ReplyOpen,
    ReplyStatfs, ReplyWrite, ReplyXattr, Request, TimeOrNow, WriteFlags,
};

use crate::errno::report;
use crate::inode::{ROOT, ino, mode_bits};
use crate::overlay::Overlay;

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------
//
// Entry point: AloeFuse::new, then handed to fuser as the Filesystem.
// Configurable: TTL (kernel attr/entry cache lifetime), APPEND_BATCH.
// Fan-out: the Filesystem trait methods below, each locking `inner` and
// dispatching to an Inner method of the same name; Handle is the per-fd
// state, with one variant per open mode.

/// Attr/entry cache lifetime handed to the kernel. 1s bounds staleness from
/// writers outside this process; our own writes flow through the kernel.
pub const TTL: Duration = Duration::from_secs(1);

/// Commit an `O_APPEND` handle's buffer once it reaches this many bytes.
pub const APPEND_BATCH: usize = 1 << 20;

/// The daemon: engine state behind one lock.
pub struct AloeFuse {
    pub(crate) inner: std::sync::Arc<Mutex<Inner>>,
    /// Set once the FUSE session has ended, however it ended: fuser calls
    /// `destroy` when the kernel connection goes away, so an external
    /// `fusermount3 -u` is seen here rather than by scanning a mount table.
    pub(crate) ended: std::sync::Arc<std::sync::atomic::AtomicBool>,
}

impl AloeFuse {
    /// Wrap an opened engine mounted at `mount`. The root node is resolved
    /// once and pinned to inode 1.
    pub fn new(mut db: Db, mount: MountId) -> Result<AloeFuse> {
        let root = aloelite_core::ops::stat(&mut db, &mount, "/")?.id;
        let mut n = HashMap::new();
        n.insert(ROOT, root);
        Ok(AloeFuse {
            inner: std::sync::Arc::new(Mutex::new(Inner {
                db,
                mount,
                n,
                nlookup: HashMap::new(),
                open: HashMap::new(),
                overlays: HashMap::new(),
                dirs: HashMap::new(),
                next_fh: 0,
            })),
            ended: std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false)),
        })
    }
}

// ---------------------------------------------------------------------------
// depth: per-fd handle state
// ---------------------------------------------------------------------------

/// One open file handle. The overlay behind a `Rw` handle is shared per
/// inode and lives in [`Inner::overlays`], keyed by inode; the handle only
/// names it. No handle keeps a path: a file can be renamed while open, so
/// each use asks the inode where its file is now (issue #96).
enum Handle {
    /// `O_RDONLY`: a ranged stream reader.
    Read { desc: Descriptor, inode: u64 },
    /// `O_WRONLY | O_TRUNC`: a sequential stream writer.
    Write {
        desc: Descriptor,
        pos: u64,
        inode: u64,
    },
    /// `O_WRONLY | O_APPEND`: a buffered append batcher.
    Append { buf: Vec<u8>, inode: u64 },
    /// `O_RDWR` or a partial `O_WRONLY`: random access over the shared
    /// per-inode [`Overlay`].
    Rw { inode: u64 },
}

// ---------------------------------------------------------------------------
// depth: the engine state and its operations
// ---------------------------------------------------------------------------

pub struct Inner {
    pub(crate) db: Db,
    pub(crate) mount: MountId,
    n: HashMap<u64, NodeId>,
    nlookup: HashMap<u64, u64>,
    open: HashMap<u64, Handle>,
    overlays: HashMap<u64, Overlay>,
    /// fh -> the directory listing snapshotted at `opendir`. Deliberately
    /// separate from `open`: nothing that walks file handles (flush, release,
    /// the getattr size overlay) should have to know directories exist.
    dirs: HashMap<u64, Vec<DirEntry>>,
    next_fh: u64,
}

impl Inner {
    // -- inode bookkeeping --------------------------------------------------
    fn register(&mut self, node: NodeId) -> u64 {
        let i = ino(node.as_str());
        self.n.insert(i, node);
        i
    }

    fn remember(&mut self, node: NodeId) -> u64 {
        let i = self.register(node);
        *self.nlookup.entry(i).or_insert(0) += 1;
        i
    }

    fn forget(&mut self, i: u64, n: u64) {
        if i == ROOT {
            return;
        }
        let left = self.nlookup.get(&i).copied().unwrap_or(0).saturating_sub(n);
        if left > 0 {
            self.nlookup.insert(i, left);
        } else {
            self.nlookup.remove(&i);
            self.n.remove(&i);
        }
    }

    fn node(&self, i: u64) -> Result<NodeId> {
        self.n
            .get(&i)
            .cloned()
            .ok_or_else(|| FsError::not_found(format!("inode {i}")))
    }

    fn path(&mut self, i: u64) -> Result<String> {
        if i == ROOT {
            return Ok("/".to_owned());
        }
        let node = self.node(i)?;
        aloelite_core::ops::path_of(&mut self.db, &self.mount, &node)
    }

    fn child_path(&mut self, parent: u64, name: &OsStr) -> Result<String> {
        let base = self.path(parent)?;
        let base = base.trim_end_matches('/');
        Ok(format!("{base}/{}", name_str(name)?))
    }

    fn next_fh(&mut self) -> u64 {
        self.next_fh += 1;
        self.next_fh
    }

    // -- shared overlay -----------------------------------------------------
    fn open_overlay(&mut self, inode: u64) -> Result<()> {
        if !self.overlays.contains_key(&inode) {
            let node = self.node(inode)?;
            let ov = Overlay::new(&mut self.db, &self.mount, node)?;
            self.overlays.insert(inode, ov);
        }
        self.overlays.get_mut(&inode).unwrap().refs += 1;
        Ok(())
    }

    fn drop_overlay(&mut self, inode: u64) {
        if let Some(ov) = self.overlays.get_mut(&inode) {
            ov.refs = ov.refs.saturating_sub(1);
            if ov.refs == 0 {
                self.overlays.remove(&inode);
            }
        }
    }

    /// Make everything pending on this inode durable so a reader that goes
    /// straight to committed content sees it: commit append batches, flush
    /// dirty extents. (`Rw` reads overlay in memory and skip this.)
    fn settle(&mut self, inode: u64) -> Result<()> {
        let append_fhs: Vec<u64> = self
            .open
            .iter()
            .filter(|(_, h)| matches!(h, Handle::Append { inode: i, buf, .. } if *i == inode && !buf.is_empty()))
            .map(|(fh, _)| *fh)
            .collect();
        for fh in append_fhs {
            self.commit_append(fh)?;
        }
        if let Some(ov) = self.overlays.get_mut(&inode)
            && ov.is_dirty()
        {
            let mut ov = self.overlays.remove(&inode).unwrap();
            let r = ov.flush(&mut self.db, &self.mount);
            self.overlays.insert(inode, ov);
            r?;
        }
        Ok(())
    }

    fn commit_append(&mut self, fh: u64) -> Result<()> {
        if let Some(Handle::Append { buf, inode }) = self.open.get_mut(&fh)
            && !buf.is_empty()
        {
            let inode = *inode;
            // Resolve before taking the bytes, so a failed lookup leaves
            // them buffered.
            let path = self.path(inode)?;
            let Some(Handle::Append { buf, .. }) = self.open.get_mut(&fh) else {
                unreachable!("handle kind is stable for a fh");
            };
            let data = std::mem::take(buf);
            aloelite_core::ops::append(&mut self.db, &self.mount, &path, &data)?;
        }
        Ok(())
    }

    // -- attributes ---------------------------------------------------------
    fn attr(&self, inode: u64, info: &NodeInfo) -> FileAttr {
        let is_dir = info.kind == NodeType::Container;
        let legacy_symlink = info.metadata.contains_key("symlink");
        let (kind, default_mode) = match info.kind {
            NodeType::Container => (FileType::Directory, 0o777),
            NodeType::Symlink => (FileType::Symlink, 0o777),
            NodeType::Fifo => (FileType::NamedPipe, 0o666),
            NodeType::Socket => (FileType::Socket, 0o666),
            NodeType::Entry if legacy_symlink => (FileType::Symlink, 0o777),
            NodeType::Entry => (FileType::RegularFile, 0o666),
        };
        let size = if is_dir {
            0
        } else {
            info.size.unwrap_or(0).max(0) as u64
        };
        let mtime = info.modified_at;
        FileAttr {
            ino: INodeNo(inode),
            size,
            blocks: size.div_ceil(512),
            atime: to_systime(info.atime.unwrap_or(mtime)),
            mtime: to_systime(mtime),
            ctime: to_systime(info.ctime.unwrap_or(mtime)),
            crtime: to_systime(info.created_at),
            kind,
            perm: mode_bits(info, default_mode) as u16,
            nlink: if is_dir { 2 } else { info.nlink.max(1) as u32 },
            uid: info.uid.map_or_else(current_uid, |u| u as u32),
            gid: info.gid.map_or_else(current_gid, |g| g as u32),
            rdev: 0,
            blksize: 512,
            flags: 0,
        }
    }

    /// The attr for `inode`, with any unflushed size from open handles
    /// overlaid so `fstat` agrees with what a second fd can read.
    fn getattr(&mut self, inode: u64) -> Result<FileAttr> {
        let node = self.node(inode)?;
        let info = aloelite_core::ops::stat_by_id(&mut self.db, &self.mount, &node)?;
        Ok(self.live_attr(inode, &info))
    }

    /// [`Self::attr`] with the size every open handle on `inode` has not yet
    /// committed laid over it. Every reply that carries attributes goes
    /// through here: the kernel takes the size in a LOOKUP reply as
    /// authoritative just as it does a GETATTR one, so a lookup that reported
    /// only committed bytes shrank the kernel's i_size under an open writer,
    /// and a reader opened after the 1 s entry TTL was cut short.
    fn live_attr(&self, inode: u64, info: &NodeInfo) -> FileAttr {
        let mut a = self.attr(inode, info);
        let mut size = a.size;
        for h in self.open.values() {
            match h {
                Handle::Append { buf, inode: i, .. } if *i == inode => {
                    size += buf.len() as u64;
                }
                Handle::Write { pos, inode: i, .. } if *i == inode => {
                    size = size.max(*pos);
                }
                _ => {}
            }
        }
        if let Some(ov) = self.overlays.get(&inode) {
            size = size.max(ov.size());
        }
        a.size = size;
        a.blocks = size.div_ceil(512);
        a
    }

    fn lookup(&mut self, parent: u64, name: &OsStr) -> Result<FileAttr> {
        let nm = name_str(name)?;
        if nm == "." {
            return self.getattr(parent);
        }
        if nm == ".." {
            return self.getattr(ROOT);
        }
        let path = self.child_path(parent, name)?;
        let info = aloelite_core::ops::stat(&mut self.db, &self.mount, &path)?;
        let inode = self.remember(info.id.clone());
        Ok(self.live_attr(inode, &info))
    }

    // -- directories --------------------------------------------------------
    /// Snapshot the listing once, for the life of the handle.
    ///
    /// The kernel reads a directory in buffer-sized instalments: `readdir` is
    /// called again and again with a rising `offset` until the directory is
    /// exhausted. Rebuilding the listing inside `readdir` therefore cost one
    /// full listing PER CALL — O(calls x entries) on top of whatever a single
    /// listing costs, which is the difference between listing a 10,000-entry
    /// directory in seconds and in minutes.
    ///
    /// Snapshotting also fixes the cookies. A readdir offset has to mean the
    /// same entry on the next call; against a freshly built listing, an entry
    /// created or removed mid-scan shifted every cookie after it and the
    /// kernel could skip or repeat entries. A snapshot cannot shift. POSIX
    /// leaves concurrent modification during a scan unspecified, which is what
    /// lets us take the stable reading rather than the live one.
    fn opendir(&mut self, inode: u64) -> Result<u64> {
        let path = self.path(inode)?;
        let entries: Vec<DirEntry> = aloelite_core::ops::list(&mut self.db, &self.mount, &path)?
            .into_iter()
            .filter(|e| e.visible)
            .collect();
        let fh = self.next_fh();
        self.dirs.insert(fh, entries);
        Ok(fh)
    }

    fn readdir(&mut self, fh: u64, offset: u64, reply: &mut ReplyDirectory) -> Result<()> {
        // Taken OUT of the map for the walk so the snapshot and `self.db` are
        // disjoint borrows, then put back. Cloning it per call instead would
        // reintroduce a per-call cost proportional to the directory, which is
        // the whole thing this is removing.
        let Some(entries) = self.dirs.remove(&fh) else {
            return Err(FsError::not_found(format!("directory handle {fh}")));
        };
        self.emit_dir(&entries, offset, reply);
        self.dirs.insert(fh, entries);
        Ok(())
    }

    fn emit_dir(&mut self, entries: &[DirEntry], offset: u64, reply: &mut ReplyDirectory) {
        for (i, e) in entries.iter().enumerate().skip(offset as usize) {
            let Ok(info) = aloelite_core::ops::stat_by_id(&mut self.db, &self.mount, &e.node)
            else {
                // Unlinked since the snapshot. POSIX lets a scan omit an entry
                // removed while it runs, and omitting it is far better than
                // failing the whole readdir over one racing unlink.
                continue;
            };
            let child = self.register(e.node.clone());
            if reply.add(
                INodeNo(child),
                i as u64 + 1,
                self.attr(child, &info).kind,
                &e.name,
            ) {
                break;
            }
        }
    }

    fn releasedir(&mut self, fh: u64) {
        self.dirs.remove(&fh);
    }

    // -- create / delete ----------------------------------------------------
    fn mkdir(
        &mut self,
        parent: u64,
        name: &OsStr,
        mode: u32,
        umask: u32,
        owner: Owner,
    ) -> Result<FileAttr> {
        let path = self.child_path(parent, name)?;
        let owner = self.ownership(parent, owner, mode, umask, true)?;
        let node = aloelite_core::ops::create_container(&mut self.db, &self.mount, &path, owner)?;
        let inode = self.remember(node.clone());
        let info = aloelite_core::ops::stat_by_id(&mut self.db, &self.mount, &node)?;
        Ok(self.live_attr(inode, &info))
    }

    fn symlink(
        &mut self,
        parent: u64,
        name: &OsStr,
        target: &[u8],
        owner: Owner,
    ) -> Result<FileAttr> {
        let path = self.child_path(parent, name)?;
        // a symlink's permission bits are never consulted; record none
        let mut owner = self.ownership(parent, owner, 0, 0, false)?;
        owner.mode = None;
        let node = aloelite_core::ops::create_special(
            &mut self.db,
            &self.mount,
            &path,
            NodeType::Symlink,
            target,
            owner,
        )?;
        let inode = self.remember(node.clone());
        let info = aloelite_core::ops::stat_by_id(&mut self.db, &self.mount, &node)?;
        Ok(self.live_attr(inode, &info))
    }

    fn link(&mut self, inode: u64, new_parent: u64, new_name: &OsStr) -> Result<FileAttr> {
        let src = self.path(inode)?;
        let dst = self.child_path(new_parent, new_name)?;
        aloelite_core::ops::link(&mut self.db, &self.mount, &src, &dst)?;
        let node = self.node(inode)?;
        let info = aloelite_core::ops::stat_by_id(&mut self.db, &self.mount, &node)?;
        Ok(self.live_attr(inode, &info))
    }

    /// FIFOs and sockets only; a regular file for `S_IFREG`. Device nodes are
    /// refused by the caller (D-3).
    fn mknod(
        &mut self,
        parent: u64,
        name: &OsStr,
        mode: u32,
        umask: u32,
        owner: Owner,
    ) -> Result<FileAttr> {
        let path = self.child_path(parent, name)?;
        let owner = self.ownership(parent, owner, mode, umask, false)?;
        let fmt = mode & libc::S_IFMT;
        let node = if fmt == libc::S_IFIFO {
            aloelite_core::ops::create_special(
                &mut self.db,
                &self.mount,
                &path,
                NodeType::Fifo,
                &[],
                owner,
            )?
        } else if fmt == libc::S_IFSOCK {
            aloelite_core::ops::create_special(
                &mut self.db,
                &self.mount,
                &path,
                NodeType::Socket,
                &[],
                owner,
            )?
        } else {
            aloelite_core::ops::create_entry(&mut self.db, &self.mount, &path, Some(&[]), owner)?
        };
        let inode = self.remember(node.clone());
        let info = aloelite_core::ops::stat_by_id(&mut self.db, &self.mount, &node)?;
        Ok(self.live_attr(inode, &info))
    }

    /// What a new node under `parent` is owned by: the caller's uid, and
    /// the caller's gid unless `parent` is setgid, in which case the parent's
    /// gid (and a new directory inherits the setgid bit) -- the rule the
    /// kernel applies on a local filesystem and leaves to a FUSE one. `mode`
    /// arrives with the umask already applied (no FUSE_DONT_MASK), and is
    /// always recorded, so the bits the caller asked for are the bits it
    /// gets back whatever the defaults. The umask is applied here too;
    /// twice is harmless if the kernel already did. The reference daemon's
    /// `AloeFuse._ownership` is the same rule.
    fn ownership(
        &mut self,
        parent: u64,
        owner: Owner,
        mode: u32,
        umask: u32,
        is_dir: bool,
    ) -> Result<Ownership> {
        let node = self.node(parent)?;
        let p = aloelite_core::ops::stat_by_id(&mut self.db, &self.mount, &node)?;
        let mut perms = i64::from(mode & 0o7777 & !umask);
        let mut gid = i64::from(owner.gid);
        if mode_bits(&p, 0o777) & libc::S_ISGID != 0 {
            gid = p.gid.unwrap_or_else(|| i64::from(current_gid()));
            if is_dir {
                perms |= i64::from(libc::S_ISGID);
            }
        }
        Ok(Ownership {
            uid: Some(i64::from(owner.uid)),
            gid: Some(gid),
            mode: Some(perms),
        })
    }

    fn unlink(&mut self, parent: u64, name: &OsStr) -> Result<()> {
        let path = self.child_path(parent, name)?;
        aloelite_core::ops::remove(&mut self.db, &self.mount, &path)
    }

    /// rename(2) replaces the target (issue #98); the engine's default would
    /// keep both under one name (NODE-5). `noreplace` is RENAME_NOREPLACE:
    /// a taken name is EEXIST and nothing moves.
    fn rename(
        &mut self,
        parent: u64,
        name: &OsStr,
        newparent: u64,
        newname: &OsStr,
        noreplace: bool,
    ) -> Result<()> {
        let src = self.child_path(parent, name)?;
        let dst = self.child_path(newparent, newname)?;
        if noreplace && aloelite_core::ops::exists(&mut self.db, &self.mount, &dst)? {
            return Err(FsError::AlreadyExists {
                msg: format!("{dst:?} exists and the rename said RENAME_NOREPLACE"),
            });
        }
        let replace = !noreplace;
        if parent == newparent {
            aloelite_core::ops::rename(
                &mut self.db,
                &self.mount,
                &src,
                &name_str(newname)?,
                replace,
            )
        } else {
            aloelite_core::ops::move_(&mut self.db, &self.mount, &src, &dst, replace)
        }
    }

    // -- xattrs (user.* only) ----------------------------------------------
    fn setxattr(&mut self, inode: u64, name: &OsStr, value: &[u8]) -> Result<()> {
        let name = user_xattr(name)?;
        let path = self.path(inode)?;
        aloelite_core::ops::set_xattr(&mut self.db, &self.mount, &path, &name, value)
    }

    fn getxattr(&mut self, inode: u64, name: &OsStr) -> Result<Vec<u8>> {
        let name = user_xattr(name)?;
        let path = self.path(inode)?;
        aloelite_core::ops::get_xattr(&mut self.db, &self.mount, &path, &name)?
            .ok_or_else(|| FsError::Usage("no such xattr".to_owned()))
    }

    fn listxattr(&mut self, inode: u64) -> Result<Vec<u8>> {
        let path = self.path(inode)?;
        let names = aloelite_core::ops::list_xattrs(&mut self.db, &self.mount, &path)?;
        let mut buf = Vec::new();
        for n in names {
            buf.extend_from_slice(n.as_bytes());
            buf.push(0);
        }
        Ok(buf)
    }

    fn removexattr(&mut self, inode: u64, name: &OsStr) -> Result<bool> {
        let name = user_xattr(name)?;
        let path = self.path(inode)?;
        aloelite_core::ops::remove_xattr(&mut self.db, &self.mount, &path, &name)
    }

    fn readlink(&mut self, inode: u64) -> Result<Vec<u8>> {
        let path = self.path(inode)?;
        aloelite_core::ops::read_all(&mut self.db, &self.mount, &path)
    }

    // -- open / io ----------------------------------------------------------
    fn create(
        &mut self,
        parent: u64,
        name: &OsStr,
        mode: u32,
        umask: u32,
        flags: i32,
        owner: Owner,
    ) -> Result<(u64, FileAttr)> {
        let path = self.child_path(parent, name)?;
        let owner = self.ownership(parent, owner, mode, umask, false)?;
        let node =
            aloelite_core::ops::create_entry(&mut self.db, &self.mount, &path, Some(&[]), owner)?;
        let inode = self.remember(node.clone());
        let fh = self.open_handle(inode, &path, flags)?;
        let info = aloelite_core::ops::stat_by_id(&mut self.db, &self.mount, &node)?;
        Ok((fh, self.live_attr(inode, &info)))
    }

    fn open(&mut self, inode: u64, flags: i32) -> Result<u64> {
        let path = self.path(inode)?;
        self.open_handle(inode, &path, flags)
    }

    /// Pick the handle kind from the open flags — the four-way split the
    /// module table documents.
    fn open_handle(&mut self, inode: u64, path: &str, flags: i32) -> Result<u64> {
        let acc = flags & libc::O_ACCMODE;
        let fh = self.next_fh();
        let handle = if acc == libc::O_RDONLY {
            let desc = aloelite_core::ops::open_read(&mut self.db, &self.mount, path)?;
            Handle::Read { desc, inode }
        } else if acc == libc::O_WRONLY && (flags & libc::O_TRUNC) != 0 {
            let desc = aloelite_core::ops::open_write(
                &mut self.db,
                &self.mount,
                path,
                WriteMode::Truncate,
                None,
            )?;
            Handle::Write {
                desc,
                pos: 0,
                inode,
            }
        } else if acc == libc::O_WRONLY && (flags & libc::O_APPEND) != 0 {
            Handle::Append {
                buf: Vec::new(),
                inode,
            }
        } else {
            // O_RDWR, or a plain O_WRONLY partial overwrite: shared overlay
            self.open_overlay(inode)?;
            if (flags & libc::O_TRUNC) != 0 {
                let mut ov = self.overlays.remove(&inode).unwrap();
                let r = ov.truncate(&mut self.db, &self.mount, 0);
                self.overlays.insert(inode, ov);
                r?;
            }
            Handle::Rw { inode }
        };
        self.open.insert(fh, handle);
        Ok(fh)
    }

    fn read(&mut self, fh: u64, off: u64, size: u32) -> Result<Vec<u8>> {
        match self.open.get(&fh) {
            Some(Handle::Read { inode, .. }) => {
                let inode = *inode;
                self.settle(inode)?;
                // move the handle out so the descriptor and the engine can be
                // borrowed at once, then put it back — the descriptor carries
                // its own position
                let Some(Handle::Read { mut desc, inode }) = self.open.remove(&fh) else {
                    unreachable!("handle kind is stable for a fh");
                };
                let r = (|| {
                    desc.seek(&mut self.db, off as i64, aloelite_core::types::Whence::Set)?;
                    desc.read(&mut self.db, Some(size as usize))
                })();
                self.open.insert(fh, Handle::Read { desc, inode });
                r
            }
            Some(Handle::Rw { inode, .. }) => {
                let inode = *inode;
                let ov = self
                    .overlays
                    .remove(&inode)
                    .ok_or_else(|| FsError::internal("rw handle without an overlay"))?;
                let r = ov.read(&mut self.db, &self.mount, off, size as usize);
                self.overlays.insert(inode, ov);
                r
            }
            Some(_) => Err(FsError::Unsupported {
                msg: "read on a write-only handle".to_owned(),
            }),
            None => Err(FsError::Usage(format!("no open fd {fh}"))),
        }
    }

    fn write(&mut self, fh: u64, off: u64, data: &[u8]) -> Result<u32> {
        match self.open.get_mut(&fh) {
            Some(Handle::Append { buf, .. }) => {
                buf.extend_from_slice(data);
                let full = buf.len() >= APPEND_BATCH;
                if full {
                    self.commit_append(fh)?;
                }
                Ok(data.len() as u32)
            }
            Some(Handle::Write { pos, .. }) => {
                if off != *pos {
                    return Err(FsError::Unsupported {
                        msg: "non-sequential write on a streaming handle".to_owned(),
                    });
                }
                let Some(Handle::Write {
                    mut desc,
                    mut pos,
                    inode,
                }) = self.open.remove(&fh)
                else {
                    unreachable!("handle kind is stable for a fh");
                };
                let r = desc.write(&mut self.db, data);
                if let Ok(n) = &r {
                    pos += *n as u64;
                }
                self.open.insert(fh, Handle::Write { desc, pos, inode });
                Ok(r? as u32)
            }
            Some(Handle::Rw { inode, .. }) => {
                let inode = *inode;
                let mut ov = self
                    .overlays
                    .remove(&inode)
                    .ok_or_else(|| FsError::internal("rw handle without an overlay"))?;
                let r = ov.write(&mut self.db, &self.mount, off, data);
                self.overlays.insert(inode, ov);
                Ok(r? as u32)
            }
            Some(Handle::Read { .. }) => Err(FsError::Unsupported {
                msg: "write on a read-only handle".to_owned(),
            }),
            None => Err(FsError::Usage(format!("no open fd {fh}"))),
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn setattr(
        &mut self,
        inode: u64,
        mode: Option<u32>,
        uid: Option<u32>,
        gid: Option<u32>,
        size: Option<u64>,
        atime: Option<TimeOrNow>,
        mtime: Option<TimeOrNow>,
        fh: Option<u64>,
    ) -> Result<FileAttr> {
        if mode.is_some() || uid.is_some() || gid.is_some() {
            let path = self.path(inode)?;
            aloelite_core::ops::set_owner(
                &mut self.db,
                &self.mount,
                &path,
                uid.map(i64::from),
                gid.map(i64::from),
                mode.map(|m| (m & 0o7777) as i64),
            )?;
        }
        if let Some(t) = mtime {
            let node = self.node(inode)?;
            let ns = time_or_now_ns(t, self.db.now_ns());
            aloelite_core::ops::set_mtime(&mut self.db, &self.mount, &node, ns)?;
        }
        if let Some(t) = atime {
            let node = self.node(inode)?;
            let ns = time_or_now_ns(t, self.db.now_ns());
            aloelite_core::ops::set_atime(&mut self.db, &self.mount, &node, ns)?;
        }
        if let Some(new) = size {
            self.set_size(inode, new, fh)?;
        }
        self.getattr(inode)
    }

    fn set_size(&mut self, inode: u64, new: u64, fh: Option<u64>) -> Result<()> {
        match fh.and_then(|fh| self.open.get(&fh)) {
            Some(Handle::Write { pos, .. }) => {
                // tolerate preallocation past the write position; refuse a
                // real shrink into already-flushed bytes
                if new < *pos {
                    return Err(FsError::Unsupported {
                        msg: "truncate below a streaming write position".to_owned(),
                    });
                }
                Ok(())
            }
            Some(Handle::Rw { .. }) => {
                let mut ov = self
                    .overlays
                    .remove(&inode)
                    .ok_or_else(|| FsError::internal("rw handle without an overlay"))?;
                let r = ov.truncate(&mut self.db, &self.mount, new);
                self.overlays.insert(inode, ov);
                r
            }
            Some(Handle::Read { .. }) => Err(FsError::Unsupported {
                msg: "truncate on a read handle".to_owned(),
            }),
            _ => {
                let path = self.path(inode)?;
                aloelite_core::ops::truncate(&mut self.db, &self.mount, &path, new)
            }
        }
    }

    // -- commit / close -----------------------------------------------------
    fn flush(&mut self, fh: u64) -> Result<()> {
        match self.open.get(&fh) {
            Some(Handle::Rw { inode, .. }) => {
                let inode = *inode;
                if let Some(mut ov) = self.overlays.remove(&inode) {
                    let r = ov.flush(&mut self.db, &self.mount);
                    self.overlays.insert(inode, ov);
                    r?;
                }
                Ok(())
            }
            Some(Handle::Append { .. }) => self.commit_append(fh),
            Some(Handle::Write { .. }) => {
                // commit now, synchronous with the app's close(); but a dup'd
                // fd can keep writing after this FLUSH, so the handle must
                // survive — convert it to random access over the committed
                // state. Descriptor.close() is idempotent, so RELEASE is fine.
                let Some(Handle::Write { desc, inode, .. }) = self.open.remove(&fh) else {
                    unreachable!();
                };
                let mut desc = desc;
                desc.close(&mut self.db)?;
                self.open_overlay(inode)?;
                self.open.insert(fh, Handle::Rw { inode });
                Ok(())
            }
            _ => Ok(()),
        }
    }

    fn release(&mut self, fh: u64) -> Result<()> {
        match self.open.remove(&fh) {
            Some(Handle::Write { mut desc, .. }) => desc.close(&mut self.db),
            Some(Handle::Read { mut desc, .. }) => desc.close(&mut self.db),
            Some(Handle::Append { buf, inode }) if !buf.is_empty() => {
                let path = self.path(inode)?;
                aloelite_core::ops::append(&mut self.db, &self.mount, &path, &buf).map(|_| ())
            }
            Some(Handle::Rw { inode, .. }) => {
                if let Some(mut ov) = self.overlays.remove(&inode) {
                    let r = ov.flush(&mut self.db, &self.mount);
                    self.overlays.insert(inode, ov);
                    r?;
                }
                self.drop_overlay(inode);
                Ok(())
            }
            _ => Ok(()),
        }
    }

    /// Abort open handles, unmount the engine session, and close the engine
    /// (flushing the id-mint high-water mark, D-2). The daemon's clean
    /// teardown, run once on exit; consumes the state.
    pub fn finish(mut self) -> Result<()> {
        for (_, h) in std::mem::take(&mut self.open) {
            match h {
                Handle::Write { mut desc, .. } | Handle::Read { mut desc, .. } => {
                    let _ = desc.abort(&mut self.db);
                }
                _ => {}
            }
        }
        self.overlays.clear();
        aloelite_core::ops::unmount(&mut self.db, &self.mount)?;
        self.db.close()
    }

    /// Best-effort unmount without owning the state, for the teardown path
    /// where an unexpected extra reference still holds the lock.
    pub fn unmount_only(&mut self) {
        let _ = aloelite_core::ops::unmount(&mut self.db, &self.mount);
    }

    /// Renew the mount lease (ACC-3), so a crashed daemon's mount expires
    /// rather than blocking the volume's admission forever.
    pub fn renew(&mut self, ttl_ms: i64) -> Result<()> {
        aloelite_core::ops::renew_mount(&mut self.db, &self.mount, Some(ttl_ms)).map(|_| ())
    }

    /// One retention sweep of the mounted volume: nodes, then content. The
    /// engine skips an entry that is being written (its lock), and a
    /// deleted one somebody still holds a lock on.
    pub fn prune(&mut self) -> Result<()> {
        let volume = aloelite_core::ops::mount_info(&mut self.db, &self.mount)?.volume;
        aloelite_core::ops::prune(&mut self.db, Some(&volume))?;
        aloelite_core::ops::prune_content(&mut self.db, Some(&volume))?;
        Ok(())
    }
}

// ---------------------------------------------------------------------------
// depth: the Filesystem trait — lock, dispatch, map errors to errno
// ---------------------------------------------------------------------------

macro_rules! guard {
    ($self:ident) => {
        $self.inner.lock().unwrap_or_else(|e| e.into_inner())
    };
}

impl Filesystem for AloeFuse {
    fn destroy(&mut self) {
        self.ended.store(true, std::sync::atomic::Ordering::Relaxed);
    }

    fn lookup(&self, _req: &Request, parent: INodeNo, name: &OsStr, reply: ReplyEntry) {
        match guard!(self).lookup(parent.0, name) {
            Ok(a) => reply.entry(&TTL, &a, Generation(0)),
            Err(e) => reply.error(err("lookup", parent.0, Some(name), &e)),
        }
    }

    fn forget(&self, _req: &Request, ino: INodeNo, nlookup: u64) {
        guard!(self).forget(ino.0, nlookup);
    }

    fn getattr(&self, _req: &Request, ino: INodeNo, _fh: Option<FileHandle>, reply: ReplyAttr) {
        match guard!(self).getattr(ino.0) {
            Ok(a) => reply.attr(&TTL, &a),
            Err(e) => reply.error(err("getattr", ino.0, None, &e)),
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn setattr(
        &self,
        _req: &Request,
        ino: INodeNo,
        mode: Option<u32>,
        uid: Option<u32>,
        gid: Option<u32>,
        size: Option<u64>,
        atime: Option<TimeOrNow>,
        mtime: Option<TimeOrNow>,
        _ctime: Option<SystemTime>,
        fh: Option<FileHandle>,
        _crtime: Option<SystemTime>,
        _chgtime: Option<SystemTime>,
        _bkuptime: Option<SystemTime>,
        _flags: Option<fuser::BsdFileFlags>,
        _kill_suid_gid: bool,
        reply: ReplyAttr,
    ) {
        match guard!(self).setattr(ino.0, mode, uid, gid, size, atime, mtime, fh.map(|f| f.0)) {
            Ok(a) => reply.attr(&TTL, &a),
            Err(e) => reply.error(err("setattr", ino.0, None, &e)),
        }
    }

    fn readlink(&self, _req: &Request, ino: INodeNo, reply: ReplyData) {
        match guard!(self).readlink(ino.0) {
            Ok(bytes) => reply.data(&bytes),
            Err(e) => reply.error(err("readlink", ino.0, None, &e)),
        }
    }

    fn mknod(
        &self,
        _req: &Request,
        parent: INodeNo,
        name: &OsStr,
        mode: u32,
        umask: u32,
        _rdev: u32,
        owner: Owner,
        reply: ReplyEntry,
    ) {
        // device nodes refused by decision (D-3), not omission
        let fmt = mode & libc::S_IFMT;
        if fmt == libc::S_IFBLK || fmt == libc::S_IFCHR {
            return reply.error(Errno::from_i32(libc::EPERM));
        }
        match guard!(self).mknod(parent.0, name, mode, umask, owner) {
            Ok(a) => reply.entry(&TTL, &a, Generation(0)),
            Err(e) => reply.error(err("mknod", parent.0, Some(name), &e)),
        }
    }

    fn mkdir(
        &self,
        _req: &Request,
        parent: INodeNo,
        name: &OsStr,
        mode: u32,
        umask: u32,
        owner: Owner,
        reply: ReplyEntry,
    ) {
        match guard!(self).mkdir(parent.0, name, mode, umask, owner) {
            Ok(a) => reply.entry(&TTL, &a, Generation(0)),
            Err(e) => reply.error(err("mkdir", parent.0, Some(name), &e)),
        }
    }

    fn unlink(&self, _req: &Request, parent: INodeNo, name: &OsStr, reply: ReplyEmpty) {
        match guard!(self).unlink(parent.0, name) {
            Ok(()) => reply.ok(),
            Err(e) => reply.error(err("unlink", parent.0, Some(name), &e)),
        }
    }

    fn rmdir(&self, _req: &Request, parent: INodeNo, name: &OsStr, reply: ReplyEmpty) {
        match guard!(self).unlink(parent.0, name) {
            Ok(()) => reply.ok(),
            Err(e) => reply.error(err("rmdir", parent.0, Some(name), &e)),
        }
    }

    fn symlink(
        &self,
        _req: &Request,
        parent: INodeNo,
        link_name: &OsStr,
        target: &std::path::Path,
        owner: Owner,
        reply: ReplyEntry,
    ) {
        let target = target.as_os_str().as_encoded_bytes().to_vec();
        match guard!(self).symlink(parent.0, link_name, &target, owner) {
            Ok(a) => reply.entry(&TTL, &a, Generation(0)),
            Err(e) => reply.error(err("symlink", parent.0, Some(link_name), &e)),
        }
    }

    fn rename(
        &self,
        _req: &Request,
        parent: INodeNo,
        name: &OsStr,
        newparent: INodeNo,
        newname: &OsStr,
        flags: fuser::RenameFlags,
        _owner: Option<Owner>,
        reply: ReplyEmpty,
    ) {
        // swapping two names is not supported: EINVAL, as a filesystem
        // without RENAME_EXCHANGE answers
        if flags.contains(fuser::RenameFlags::RENAME_EXCHANGE) {
            return reply.error(Errno::from_i32(libc::EINVAL));
        }
        let noreplace = flags.contains(fuser::RenameFlags::RENAME_NOREPLACE);
        match guard!(self).rename(parent.0, name, newparent.0, newname, noreplace) {
            Ok(()) => reply.ok(),
            Err(e) => reply.error(err("rename", parent.0, Some(name), &e)),
        }
    }

    fn link(
        &self,
        _req: &Request,
        ino: INodeNo,
        newparent: INodeNo,
        newname: &OsStr,
        reply: ReplyEntry,
    ) {
        match guard!(self).link(ino.0, newparent.0, newname) {
            Ok(a) => reply.entry(&TTL, &a, Generation(0)),
            Err(e) => reply.error(err("link", ino.0, None, &e)),
        }
    }

    fn open(
        &self,
        _req: &Request,
        ino: INodeNo,
        flags: OpenFlags,
        _kill_suid_gid: bool,
        reply: ReplyOpen,
    ) {
        match guard!(self).open(ino.0, flags.0) {
            Ok(fh) => reply.opened(FileHandle(fh), fuser::FopenFlags::empty()),
            Err(e) => reply.error(err("open", ino.0, None, &e)),
        }
    }

    fn create(
        &self,
        _req: &Request,
        parent: INodeNo,
        name: &OsStr,
        mode: u32,
        umask: u32,
        flags: i32,
        _kill_suid_gid: bool,
        owner: Owner,
        reply: ReplyCreate,
    ) {
        match guard!(self).create(parent.0, name, mode, umask, flags, owner) {
            Ok((fh, a)) => reply.created(
                &TTL,
                &a,
                Generation(0),
                FileHandle(fh),
                fuser::FopenFlags::empty(),
            ),
            Err(e) => reply.error(err("create", parent.0, Some(name), &e)),
        }
    }

    fn read(
        &self,
        _req: &Request,
        ino: INodeNo,
        fh: FileHandle,
        offset: u64,
        size: u32,
        _flags: OpenFlags,
        _lock_owner: Option<LockOwner>,
        reply: ReplyData,
    ) {
        match guard!(self).read(fh.0, offset, size) {
            Ok(bytes) => reply.data(&bytes),
            Err(e) => reply.error(err("read", ino.0, None, &e)),
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn write(
        &self,
        _req: &Request,
        ino: INodeNo,
        fh: FileHandle,
        offset: u64,
        data: &[u8],
        _write_flags: WriteFlags,
        _flags: OpenFlags,
        _lock_owner: Option<LockOwner>,
        reply: ReplyWrite,
    ) {
        match guard!(self).write(fh.0, offset, data) {
            Ok(n) => reply.written(n),
            Err(e) => reply.error(err("write", ino.0, None, &e)),
        }
    }

    fn flush(
        &self,
        _req: &Request,
        ino: INodeNo,
        fh: FileHandle,
        _lock_owner: LockOwner,
        reply: ReplyEmpty,
    ) {
        match guard!(self).flush(fh.0) {
            Ok(()) => reply.ok(),
            Err(e) => reply.error(err("flush", ino.0, None, &e)),
        }
    }

    fn fsync(
        &self,
        _req: &Request,
        ino: INodeNo,
        fh: FileHandle,
        _datasync: bool,
        reply: ReplyEmpty,
    ) {
        match guard!(self).flush(fh.0) {
            Ok(()) => reply.ok(),
            Err(e) => reply.error(err("fsync", ino.0, None, &e)),
        }
    }

    fn release(
        &self,
        _req: &Request,
        ino: INodeNo,
        fh: FileHandle,
        _flags: OpenFlags,
        _lock_owner: Option<LockOwner>,
        _flush: bool,
        reply: ReplyEmpty,
    ) {
        match guard!(self).release(fh.0) {
            Ok(()) => reply.ok(),
            Err(e) => reply.error(err("release", ino.0, None, &e)),
        }
    }

    fn opendir(&self, _req: &Request, ino: INodeNo, _flags: OpenFlags, reply: ReplyOpen) {
        match guard!(self).opendir(ino.0) {
            Ok(fh) => reply.opened(FileHandle(fh), fuser::FopenFlags::empty()),
            Err(e) => reply.error(err("opendir", ino.0, None, &e)),
        }
    }

    fn releasedir(
        &self,
        _req: &Request,
        _ino: INodeNo,
        fh: FileHandle,
        _flags: OpenFlags,
        reply: ReplyEmpty,
    ) {
        guard!(self).releasedir(fh.0);
        reply.ok();
    }

    fn readdir(
        &self,
        _req: &Request,
        ino: INodeNo,
        fh: FileHandle,
        offset: u64,
        mut reply: ReplyDirectory,
    ) {
        match guard!(self).readdir(fh.0, offset, &mut reply) {
            Ok(()) => reply.ok(),
            Err(e) => reply.error(err("readdir", ino.0, None, &e)),
        }
    }

    fn access(&self, _req: &Request, ino: INodeNo, _mask: fuser::AccessFlags, reply: ReplyEmpty) {
        // world-rw modes are reported in getattr; existence is the check
        let g = guard!(self);
        if ino.0 == ROOT || g.n.contains_key(&ino.0) {
            reply.ok();
        } else {
            reply.error(Errno::from_i32(libc::ENOENT));
        }
    }

    fn setxattr(
        &self,
        _req: &Request,
        ino: INodeNo,
        name: &OsStr,
        value: &[u8],
        _flags: i32,
        _position: u32,
        reply: ReplyEmpty,
    ) {
        match guard!(self).setxattr(ino.0, name, value) {
            Ok(()) => reply.ok(),
            Err(e) => reply.error(err("setxattr", ino.0, Some(name), &e)),
        }
    }

    fn getxattr(&self, _req: &Request, ino: INodeNo, name: &OsStr, size: u32, reply: ReplyXattr) {
        match guard!(self).getxattr(ino.0, name) {
            Ok(bytes) => xattr_reply(reply, &bytes, size),
            // a missing user.* xattr is ENODATA, not the generic map
            Err(FsError::Usage(_)) if user_xattr(name).is_ok() => {
                reply.error(Errno::from_i32(libc::ENODATA))
            }
            Err(e) => reply.error(err("getxattr", ino.0, Some(name), &e)),
        }
    }

    fn listxattr(&self, _req: &Request, ino: INodeNo, size: u32, reply: ReplyXattr) {
        match guard!(self).listxattr(ino.0) {
            Ok(bytes) => xattr_reply(reply, &bytes, size),
            Err(e) => reply.error(err("listxattr", ino.0, None, &e)),
        }
    }

    fn removexattr(&self, _req: &Request, ino: INodeNo, name: &OsStr, reply: ReplyEmpty) {
        match guard!(self).removexattr(ino.0, name) {
            Ok(true) => reply.ok(),
            Ok(false) => reply.error(Errno::from_i32(libc::ENODATA)),
            Err(e) => reply.error(err("removexattr", ino.0, Some(name), &e)),
        }
    }

    fn statfs(&self, _req: &Request, _ino: INodeNo, reply: ReplyStatfs) {
        // a single-file store reports no fixed capacity, like the reference
        reply.statfs(0, 0, 0, 0, 0, 512, 255, 512);
    }
}

// ---------------------------------------------------------------------------
// depth: small conversions
// ---------------------------------------------------------------------------

/// The errno answered for `op`; an `EIO` is logged with what was behind it.
fn err(op: &str, ino: u64, name: Option<&OsStr>, e: &FsError) -> Errno {
    Errno::from_i32(report(op, ino, name, e))
}

/// A FUSE name as an engine path segment. Non-UTF-8 names are `EINVAL`: the
/// engine's paths are UTF-8, so there is no faithful representation.
fn name_str(name: &OsStr) -> Result<String> {
    name.to_str()
        .map(str::to_owned)
        .ok_or_else(|| FsError::Usage("non-UTF-8 name".to_owned()))
}

/// A `user.*` xattr name, decoded; any other namespace is `ENOTSUP` (the
/// kernel-enforced namespaces this filesystem does not implement).
fn user_xattr(name: &OsStr) -> Result<String> {
    let decoded = name.to_str().ok_or_else(|| FsError::Unsupported {
        msg: "non-UTF-8 xattr".to_owned(),
    })?;
    if decoded.starts_with("user.") {
        Ok(decoded.to_owned())
    } else {
        Err(FsError::Unsupported {
            msg: format!("xattr namespace {decoded}"),
        })
    }
}

/// The getxattr/listxattr size protocol: a zero `size` asks for the length,
/// otherwise the bytes (or `ERANGE` if they do not fit).
fn xattr_reply(reply: ReplyXattr, bytes: &[u8], size: u32) {
    if size == 0 {
        reply.size(bytes.len() as u32);
    } else if (bytes.len() as u32) <= size {
        reply.data(bytes);
    } else {
        reply.error(Errno::from_i32(libc::ERANGE));
    }
}

fn to_systime(ns: i64) -> SystemTime {
    if ns >= 0 {
        UNIX_EPOCH + Duration::from_nanos(ns as u64)
    } else {
        UNIX_EPOCH
    }
}

fn time_or_now_ns(t: TimeOrNow, now_ns: i64) -> i64 {
    match t {
        TimeOrNow::SpecificTime(st) => st
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos().min(i64::MAX as u128) as i64)
            .unwrap_or(0),
        TimeOrNow::Now => now_ns,
    }
}

fn current_uid() -> u32 {
    // SAFETY: getuid is always safe and never fails.
    unsafe { libc::getuid() }
}

fn current_gid() -> u32 {
    // SAFETY: getgid is always safe and never fails.
    unsafe { libc::getgid() }
}
