#!/usr/bin/env python3
# ./aloelite/fuse.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
aloelite-fuse — mount an Aloelite volume as a FUSE filesystem (Linux/pyfuse3).

    sudo apt install fuse3 libfuse3-dev
    pip install pyfuse3

    # plain volume
    python3 fuse.py photos.sqlite photos /mnt/photos

    # encrypted volume (new or existing); three ways to supply the PIN:
    python3 fuse.py vault.sqlite vault /mnt/vault --pin-env VAULT_PIN
    python3 fuse.py vault.sqlite vault /mnt/vault --pin-file ~/.vaultpin
    python3 fuse.py vault.sqlite vault /mnt/vault --pin "my secret"

    # unmount
    fusermount3 -u /mnt/photos

Streaming model (minimal): a sequentially-written file is held open as a
streaming Descriptor and bytes pass straight through to the engine, which
flushes one chunk at a time — memory stays bounded regardless of file size, so
a 15 GB copy no longer buffers the whole file. A read-only file is served by a
ranged-read Descriptor (only the chunks covering each read are fetched).

Caching: the kernel page cache and attr/entry caches are enabled (direct_io
dropped). Attr/entry TTL is 1s, bounding staleness for out-of-process changes
to the backing file. Cached pages SURVIVE a fresh open -- open() returns a
bare handle, so pyfuse3 supplies its FileInfo defaults, and keep_cache there
is True; repeat reads of an unchanged file are served by the kernel and never
reach this daemon. (An earlier version of this note claimed keep_cache=False
was the pyfuse3 default and that a fresh open dropped the cache. Both were
wrong -- measured, a re-read goes about 20x faster than the first read, which
it could not if the pages had been dropped.) Within one mount, sizes reported
by getattr are overlaid with any unflushed append/rw-handle state, keyed by
inode.

Directories: the visible listing is snapshotted at opendir and every readdir
instalment is served from it, because the kernel calls readdir repeatedly with
a rising offset and rebuilding the listing per call made a scan cost one
listing per call.

Writes buffer only the touched byte ranges, reads overlay them on ranged reads
of committed content, and flush/fsync/release commit every coalesced extent together
as one atomic engine write_ranges (unchanged chunks carried by reference). Memory
is bounded by dirty bytes, never file size. A non-sequential write on a
*streaming* handle (O_WRONLY|O_TRUNC path) still returns ENOTSUP; open the file
O_RDWR for random access instead.
"""

from __future__ import annotations

import argparse
import errno
import os
import stat as st_mod
import sys
from bisect import bisect_right

import pyfuse3
import trio

import aloelite.errors as aloe_errors
from aloelite.aloelite import Aloelite
from aloelite.backends import is_file
from aloelite.holder import identity, retire_dead
from aloelite.types import NodeType, Whence, WriteMode


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("aloelite")
    except PackageNotFoundError:
        return "unknown (not installed)"


ROOT = pyfuse3.ROOT_INODE  # == 1
_APPEND_BATCH = 1 << 20  # commit a buffered append once it reaches this many bytes
_DIRTY_FLUSH = 32 << 20  # flush a rw handle once dirty bytes reach this
# renameat2(2) flags, from <linux/fs.h>: NOREPLACE fails EEXIST on a taken
# name; EXCHANGE (swap two names) is not supported and answers EINVAL.
_RENAME_NOREPLACE = 1
_RENAME_EXCHANGE = 2


class _OpenFile:
    """Random-access state backed by write_ranges: buffers only DIRTY byte
    extents (sorted, non-overlapping), overlays them on ranged reads of the
    committed content, and flushes all of them as one atomic write_ranges
    (one version). Memory is bounded by dirty bytes, never file size.

    Keyed BY INODE and shared by every rw file handle open on that inode
    (refcounted; AloeFuse._files owns the registry). Per-fh instances lost
    writes between concurrent handles and hid unflushed data from readers on
    a second fd -- the short-read-despite-correct-st_size failure that broke
    `git push` (index-pack reads the pack back mid-write). One shared overlay
    per inode makes every handle see one truth.

    Held by NODE, not by path: the path is looked up at each use, so the
    overlay follows its file through a rename while open. One that kept the
    path it was opened by wrote into whatever later took that name, or
    answered ENOENT once nothing had (issue #96: PostgreSQL renames a WAL
    segment it still has open, and an fsync error is a PANIC to it)."""

    def __init__(self, mount, node) -> None:
        self.m = mount
        self.node = node
        self.refs = 0  # open fh count; registry entry dies at zero
        self.size = self.m.stat_by_id(node).size  # committed + pending extents
        # Dirty extents as two parallel lists sorted by offset: _starts[k] is
        # where _bufs[k] begins. Non-overlapping and non-adjacent (a gap of at
        # least one byte separates neighbours), so bisect finds a write's
        # neighbours without walking the list.
        self._starts: list[int] = []
        self._bufs: list[bytearray] = []
        self.dirty = 0

    @property
    def path(self) -> str:
        return self.m.path_of(self.node)

    @property
    def extents(self) -> list[tuple[int, bytearray]]:
        return list(zip(self._starts, self._bufs))

    # depth: extent bookkeeping (merge adjacent/overlapping on insert)
    #
    # Cost per write is a bisect plus the bytes it touches, never the number
    # of extents or the size of the extent it lands in. The first version
    # rebuilt and re-sorted the whole list on every write and copied the
    # extent a write extended, so a database's page writes cost
    # O(extents) and a sequential load cost O(extent size) each: quadratic
    # up to _DIRTY_FLUSH. Under pgbench that stalled every FUSE request for
    # minutes (issue #96).
    def write(self, off: int, data: bytes) -> int:
        if not data:
            return 0
        starts, bufs = self._starts, self._bufs
        new_lo, new_hi = off, off + len(data)
        # i: first extent that touches [new_lo, new_hi] (ends at or past new_lo)
        i = bisect_right(starts, new_lo) - 1
        if i < 0 or starts[i] + len(bufs[i]) < new_lo:
            i += 1
        # j: one past the last extent that touches (starts at or before new_hi)
        j = bisect_right(starts, new_hi, lo=i)
        if i == j:
            starts.insert(i, new_lo)
            bufs.insert(i, bytearray(data))
            self.dirty += len(data)
        else:
            self.dirty -= sum(len(bufs[k]) for k in range(i, j))
            if starts[i] <= new_lo:
                # Grow the first touching extent in place: an append to it
                # costs the appended bytes, not a copy of what it holds.
                lo, buf = starts[i], bufs[i]
                buf[new_lo - lo : new_hi - lo] = data
                rest = range(i + 1, j)
            else:
                lo, buf = new_lo, bytearray(data)
                rest = range(i, j)
            for k in rest:
                # Only the last of these can reach past new_hi.
                s, b = starts[k], bufs[k]
                if s + len(b) > new_hi:
                    buf += memoryview(b)[new_hi - s :]
            starts[i:j] = [lo]
            bufs[i:j] = [buf]
            self.dirty += len(buf)
        self.size = max(self.size, new_hi)
        if self.dirty >= _DIRTY_FLUSH:
            self.flush()
        return len(data)

    def read(self, off: int, n: int) -> bytes:
        end = min(off + n, self.size)
        if end <= off:
            return b""
        committed = self.m.stat_by_id(self.node).size
        base = bytearray(end - off)
        lo = min(off, committed)
        if lo < committed:
            with self.m.open_read(self.path) as r:
                r.seek(off, Whence.SET)
                got = r.read(max(0, min(end, committed) - off))
            base[: len(got)] = got
        starts, bufs = self._starts, self._bufs
        k = max(0, bisect_right(starts, off) - 1)
        while k < len(starts) and starts[k] < end:  # overlay dirty extents
            elo, b = starts[k], bufs[k]
            k += 1
            ehi = elo + len(b)
            if ehi <= off:
                continue
            s, e = max(elo, off), min(ehi, end)
            base[s - off : e - off] = b[s - elo : e - elo]
        return bytes(base)

    def truncate(self, new_size: int) -> None:
        self.flush()  # simple + always correct
        self.m.truncate(self.path, new_size)
        self.size = new_size

    def flush(self) -> None:
        # Every dirty extent lands in ONE write_ranges: one transaction and
        # one new content version per flush/fsync, however scattered the
        # writes were. One write_range per extent made a version (and a
        # durable SQLite commit, and a rebuilt chunk) per extent, which is
        # what made a database's checkpoint cost thousands of commits.
        if self._starts:
            self.m.write_ranges(
                self.path, [(lo, bytes(b)) for lo, b in zip(self._starts, self._bufs)]
            )
        self._starts = []
        self._bufs = []
        self.dirty = 0
        # an extension past committed EOF is realized by write_ranges; a pure
        # ftruncate-style grow with no bytes is handled in truncate()
        # Idempotent: a second flush (another fh's RELEASE) is a no-op.


def _mode_bits(info, default: int) -> int:
    """Permission bits for a node: the era-2 mode column when set, else the
    era-1 octal-string metadata convention, else `default`. Masked to 0o7777
    so a malformed value can never smuggle in file-type bits."""
    if info.mode is not None:
        return info.mode & 0o7777
    raw = info.metadata.get("mode")
    if raw:
        try:
            return int(raw, 8) & 0o7777
        except ValueError:
            pass
    return default


# --- uuid7 -> 64-bit inode (FNV-1a), root pinned to ROOT -------------------
def _ino(node_id: str) -> int:
    h = 14695981039346656037
    for b in node_id.encode():
        h = ((h ^ b) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return h if h > 1 else h + 2  # avoid 0 (invalid) / 1 (reserved)


# --- map FsError -> errno --------------------------------------------------
_ERRNO = {
    "NotFound": errno.ENOENT,
    "NotAContainer": errno.ENOTDIR,
    "NotAnEntry": errno.EISDIR,
    "NotEmpty": errno.ENOTEMPTY,
    "AlreadyExists": errno.EEXIST,
    "ContainerExists": errno.EEXIST,
    "Nameless": errno.EINVAL,
    "LockHeld": errno.EAGAIN,
    "ReadOnlyMount": errno.EROFS,
    "MountConflict": errno.EBUSY,
    "WouldCycle": errno.EINVAL,
    "VolumeMismatch": errno.EXDEV,
    "MountInvalid": errno.EIO,
    "Unsupported": errno.ENOTSUP,
    # Encryption errors should not appear at FUSE op time (the volume is
    # already mounted), but map them defensively so _wrap never swallows them.
    "BadKey": errno.EACCES,
    "EncryptionRequired": errno.EACCES,
}


# What a handler was asked about, by the names its arguments go by: what an
# EIO line says besides the error.
_EIO_SUBJECTS = (
    "inode",
    "parent_inode",
    "name",
    "p_old",
    "name_old",
    "p_new",
    "name_new",
    "new_parent_inode",
    "new_name",
    "fh",
)


def _wrap(e: Exception) -> pyfuse3.FUSEError:
    """The errno a caller gets for an engine error. EIO is the one errno that
    names no cause, so every answer of it is logged with the operation, what
    it was asked about, and the error behind it (issue #87)."""
    code = _ERRNO.get(type(e).__name__, errno.EIO)
    if code == errno.EIO:
        import logging

        logging.getLogger("aloelite.fuse").error(_eio_line(e))
    return pyfuse3.FUSEError(code)


def _eio_line(e: Exception) -> str:
    # depth: the handler is the frame that caught the error, which is where
    # its traceback starts; no call site has to say its own name
    tb = e.__traceback__
    op, subject = "?", ""
    if tb is not None:
        op = tb.tb_frame.f_code.co_name
        seen = tb.tb_frame.f_locals
        subject = "".join(
            f" {k}={seen[k]!r}" for k in _EIO_SUBJECTS if seen.get(k) is not None
        )
    return f"EIO {op}{subject}: {type(e).__name__}: {e}"


def _never_die(fn):
    """Last-resort guard on every FUSE handler: an unhandled exception must
    surface to the caller as an errno, never escape and kill the event loop
    (which detaches the mount for every consumer). FUSEError passes through;
    anything else is logged with traceback and returned as EIO."""
    import functools
    import logging
    import traceback

    log = logging.getLogger("aloelite.fuse")

    @functools.wraps(fn)
    async def guarded(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except pyfuse3.FUSEError:
            raise
        except Exception:
            log.error("unhandled in %s:\n%s", fn.__name__, traceback.format_exc())
            raise pyfuse3.FUSEError(errno.EIO)

    return guarded


class AloeFuse(pyfuse3.Operations):
    def __init__(self, mount):
        super().__init__()
        self.m = mount
        root = self.m.stat("/")
        self._n = {ROOT: root.id}  # inode -> NodeId
        self._nlookup: dict[int, int] = {}  # kernel lookup-count per inode
        # fh -> handle state, keyed by "mode":
        #   "w"   sequential stream write
        #         {"mode":"w",  "w": Descriptor, "pos", "inode"}
        #   "r"   ranged stream read
        #         {"mode":"r",  "r": Descriptor, "inode"}
        #   "a"   append batcher
        #         {"mode":"a",  "buf": bytearray, "inode"}
        #   "rw"  dirty-extent random access (shared per-inode state)
        #         {"mode":"rw", "of": _OpenFile, "inode"}
        # No handle keeps a path: a file can be renamed while open, so each use
        # asks the inode for where its file is now (issue #96).
        self._open = {}
        # inode -> _OpenFile: ONE dirty-extent overlay per inode, shared by
        # every rw fh on it and consulted/flushed by cross-handle reads.
        self._files: dict[int, _OpenFile] = {}
        # fh -> the directory listing snapshotted at opendir. Deliberately NOT
        # in _open: nothing that walks file handles (flush, settle, the getattr
        # size overlay) should have to know directories exist.
        self._dirs: dict[int, list] = {}
        self._fh = 0

    # -- inode bookkeeping --------------------------------------------------
    def _register(self, node_id) -> int:
        ino = _ino(node_id.value if hasattr(node_id, "value") else str(node_id))
        self._n[ino] = node_id
        return ino

    def _remember(self, node_id) -> int:
        """_register plus a kernel lookup-count bump. Use for every reply that
        the kernel counts (lookup, create, mkdir, symlink); forget() undoes
        these and finally drops the inode->NodeId mapping, so the map no
        longer grows without bound over a long-lived mount."""
        ino = self._register(node_id)
        self._nlookup[ino] = self._nlookup.get(ino, 0) + 1
        return ino

    async def forget(self, inode_list):
        for ino, n in inode_list:
            if ino == ROOT:
                continue
            left = self._nlookup.get(ino, 0) - n
            if left > 0:
                self._nlookup[ino] = left
            else:
                self._nlookup.pop(ino, None)
                self._n.pop(ino, None)

    # -- shared dirty state -------------------------------------------------
    def _openfile(self, inode: int) -> _OpenFile:
        """The inode's shared _OpenFile, created on first rw open. Caller owns
        one reference (drop it in release)."""
        of = self._files.get(inode)
        if of is None:
            of = self._files[inode] = _OpenFile(self.m, self._n[inode])
        of.refs += 1
        return of

    def _drop_openfile(self, inode: int) -> None:
        of = self._files.get(inode)
        if of is None:
            return
        of.refs -= 1
        if of.refs <= 0:
            del self._files[inode]

    def _settle(self, inode: int) -> None:
        """Make everything pending on this inode durable so a coherent read
        can be served from committed content: commit append batches, then
        flush dirty extents. The read path calls this for handles that read
        the store directly (mode 'r'); rw reads overlay in memory instead."""
        for h in self._open.values():
            if h.get("inode") == inode and h.get("mode") == "a" and h["buf"]:
                self._append_commit(h)
        of = self._files.get(inode)
        if of is not None and of.dirty:
            of.flush()

    def _path(self, inode: int) -> str:
        if inode == ROOT:
            return "/"
        return self.m.path_of(self._n[inode])

    def _next_fh(self) -> int:
        self._fh += 1
        return self._fh

    def _live_attr(self, inode: int, info) -> pyfuse3.EntryAttributes:
        """_attr with the size open handles have not yet committed laid over
        it. Every reply that carries attributes goes through here: the kernel
        takes the size in a LOOKUP (or readdir) reply as authoritative just as
        it does a GETATTR one, so a lookup that reported only committed bytes
        shrank the kernel's i_size under an open writer, and a reader opened
        after the 1s entry timeout was cut short."""
        a = self._attr(inode, info)
        for h in self._open.values():
            if h.get("inode") == inode and h.get("mode") == "a":
                a.st_size += len(h["buf"])
        for h in self._open.values():
            if h.get("inode") == inode and h.get("mode") == "w":
                a.st_size = max(a.st_size, h["pos"])
        of = self._files.get(inode)
        if of is not None:
            a.st_size = max(a.st_size, of.size)
        a.st_blocks = (a.st_size + 511) // 512
        return a

    def _attr(self, inode: int, info) -> pyfuse3.EntryAttributes:
        a = pyfuse3.EntryAttributes()
        a.st_ino = inode
        kind = info.type.value
        is_dir = kind == "container"
        if is_dir:
            a.st_mode = st_mod.S_IFDIR | _mode_bits(info, 0o777)
        elif kind == "symlink" or info.metadata.get("symlink"):
            # era-2 first-class type; the metadata flag is the era-1 legacy
            a.st_mode = st_mod.S_IFLNK | 0o777
        elif kind == "fifo":
            a.st_mode = st_mod.S_IFIFO | _mode_bits(info, 0o666)
        elif kind == "socket":
            a.st_mode = st_mod.S_IFSOCK | _mode_bits(info, 0o666)
        else:
            a.st_mode = st_mod.S_IFREG | _mode_bits(info, 0o666)
        a.st_nlink = 2 if is_dir else max(info.nlink, 1)
        a.st_size = 0 if is_dir else info.size
        a.st_uid = info.uid if info.uid is not None else os.getuid()
        a.st_gid = info.gid if info.gid is not None else os.getgid()
        # era 2: timestamps are stored in ns — no scaling, no precision loss
        a.st_mtime_ns = info.modified_at
        a.st_ctime_ns = info.ctime if info.ctime is not None else info.modified_at
        a.st_atime_ns = info.atime if info.atime is not None else a.st_mtime_ns
        a.st_blksize = 512
        a.st_blocks = (a.st_size + 511) // 512
        # Stone 2: kernel caching on. 1s TTL bounds staleness from writers
        # outside this process; our own writes flow through the kernel.
        a.entry_timeout = 1.0
        a.attr_timeout = 1.0
        return a

    # -- lookups ------------------------------------------------------------
    async def getattr(self, inode, ctx=None):
        try:
            return self._live_attr(inode, self.m.stat_by_id(self._n[inode]))
        except KeyError:
            raise pyfuse3.FUSEError(errno.ENOENT)
        except Exception as e:
            raise _wrap(e)

    async def lookup(self, parent_inode, name, ctx=None):
        nm = os.fsdecode(name)
        if nm in (".", ".."):  # let the kernel/root handle these
            return await self.getattr(parent_inode if nm == "." else ROOT)
        try:
            base = self._path(parent_inode).rstrip("/")
            info = self.m.stat(f"{base}/{nm}")
        except Exception as e:
            raise _wrap(e)
        return self._live_attr(self._remember(info.id), info)

    async def access(self, inode, mode, ctx):
        # Single-user mount, world-rw modes in getattr: everything present is
        # accessible. Existence check is the only meaningful part.
        return inode == ROOT or inode in self._n

    # -- directories --------------------------------------------------------
    async def opendir(self, inode, ctx):
        """Snapshot the listing once, for the life of the handle.

        The kernel reads a directory in buffer-sized instalments: readdir is
        called again and again with a rising `start` until the directory is
        exhausted. Rebuilding the listing inside readdir therefore cost one
        full listing PER CALL -- O(calls x entries) on top of whatever a
        single listing costs, which is the difference between listing a
        10,000-entry directory in seconds and in minutes.

        Snapshotting also fixes the cookies. A readdir offset has to mean the
        same entry on the next call; against a freshly built listing, an entry
        created or removed mid-scan shifted every cookie after it and the
        kernel could skip or repeat entries. A snapshot cannot shift. POSIX
        leaves concurrent modification during a scan unspecified, which is
        what lets us take the stable reading rather than the live one.
        """
        try:
            entries = [e for e in self.m.list(self._path(inode)) if e.visible]
        except Exception as e:
            raise _wrap(e)
        fh = self._next_fh()
        self._dirs[fh] = entries
        return fh

    async def readdir(self, fh, start, token):
        entries = self._dirs.get(fh)
        if entries is None:
            raise pyfuse3.FUSEError(errno.EBADF)
        for i in range(start, len(entries)):
            e = entries[i]
            try:
                info = self.m.stat_by_id(e.node)
            except Exception:
                # Unlinked since the snapshot. POSIX lets a scan omit an entry
                # removed while it runs, and omitting it is far better than
                # failing the whole readdir over one racing unlink.
                continue
            ino = self._register(e.node)
            if not pyfuse3.readdir_reply(
                token, os.fsencode(e.name), self._live_attr(ino, info), i + 1
            ):
                break

    async def releasedir(self, fh):
        self._dirs.pop(fh, None)

    # -- create / delete ----------------------------------------------------
    def _ownership(self, parent_inode: int, ctx, mode: int, is_dir: bool) -> dict:
        """What a new node under the parent is owned by: the caller's uid, and
        the caller's gid unless the parent is setgid, in which case the
        parent's gid (and a new directory inherits the setgid bit) -- the rule
        the kernel applies on a local filesystem and leaves to a FUSE one.
        The umask is applied here too; doing it twice is harmless if the
        kernel already did. The mode is always recorded, so the bits the
        caller asked for are the bits it gets back. The kernel enforces them
        (pyfuse3's default_permissions), which is why a node owned by the
        daemon's uid instead locked a non-root caller out of its own tree.
        The Rust daemon's Inner::ownership is the same rule."""
        perms = mode & 0o7777 & ~ctx.umask
        gid = ctx.gid
        parent = self.m.stat_by_id(self._n[parent_inode])
        if _mode_bits(parent, 0o777) & st_mod.S_ISGID:
            gid = parent.gid if parent.gid is not None else os.getgid()
            if is_dir:
                perms |= st_mod.S_ISGID
        return {"uid": ctx.uid, "gid": gid, "mode": perms}

    async def mkdir(self, parent_inode, name, mode, ctx):
        base = self._path(parent_inode).rstrip("/")
        path = f"{base}/{os.fsdecode(name)}"
        try:
            owner = self._ownership(parent_inode, ctx, mode, is_dir=True)
            node = self.m.create_container(path, **owner)
            return self._live_attr(self._remember(node), self.m.stat_by_id(node))
        except Exception as e:
            raise _wrap(e)

    async def create(self, parent_inode, name, mode, flags, ctx):
        base = self._path(parent_inode).rstrip("/")
        path = f"{base}/{os.fsdecode(name)}"
        try:
            owner = self._ownership(parent_inode, ctx, mode, is_dir=False)
            node = self.m.create_entry(path, b"", **owner)
            ino = self._remember(node)
            fh = self._next_fh()
            acc = flags & os.O_ACCMODE
            if flags & os.O_APPEND:
                self._open[fh] = {
                    "mode": "a",
                    "buf": bytearray(),
                    "inode": ino,
                }
            elif acc == os.O_RDWR:
                # editors (vim swap files) create O_RDWR and write randomly
                self._open[fh] = {
                    "mode": "rw",
                    "inode": ino,
                    "of": self._openfile(ino),
                }
            else:
                writer = self.m.open_write(path, WriteMode.TRUNCATE)
                self._open[fh] = {
                    "mode": "w",
                    "w": writer,
                    "pos": 0,
                    "inode": ino,
                }
        except Exception as e:
            raise _wrap(e)
        fi = pyfuse3.FileInfo(fh=fh)
        return (fi, self._live_attr(ino, self.m.stat_by_id(node)))

    async def symlink(self, parent_inode, name, target, ctx):
        base = self._path(parent_inode).rstrip("/")
        path = f"{base}/{os.fsdecode(name)}"
        try:
            # era 2: first-class symlink type; the content is the target.
            # (Era-1 files used an entry + NODE-6 'symlink' metadata flag,
            # which _attr still honors on read.)
            # a symlink's permission bits are never consulted; record none
            owner = self._ownership(parent_inode, ctx, 0, is_dir=False)
            owner["mode"] = None
            node = self.m.create_special(
                path, NodeType.SYMLINK, os.fsencode(os.fsdecode(target)), **owner
            )
            return self._live_attr(self._remember(node), self.m.stat_by_id(node))
        except Exception as e:
            raise _wrap(e)

    async def link(self, inode, new_parent_inode, new_name, ctx):
        """Hardlink (era 2 / D-5): a second active placement of the node."""
        base = self._path(new_parent_inode).rstrip("/")
        try:
            self.m.hardlink(self._path(inode), f"{base}/{os.fsdecode(new_name)}")
            return self._live_attr(inode, self.m.stat_by_id(self._n[inode]))
        except Exception as e:
            raise _wrap(e)

    async def mknod(self, parent_inode, name, mode, rdev, ctx):
        """FIFOs and sockets only. Device nodes are refused by decision (D-3):
        a data filesystem storing device nodes is a security surface with no
        identified use case."""
        if st_mod.S_ISBLK(mode) or st_mod.S_ISCHR(mode):
            raise pyfuse3.FUSEError(errno.EPERM)
        base = self._path(parent_inode).rstrip("/")
        path = f"{base}/{os.fsdecode(name)}"
        try:
            owner = self._ownership(parent_inode, ctx, mode, is_dir=False)
            if st_mod.S_ISFIFO(mode):
                node = self.m.create_special(path, NodeType.FIFO, **owner)
            elif st_mod.S_ISSOCK(mode):
                node = self.m.create_special(path, NodeType.SOCKET, **owner)
            else:  # S_IFREG (or unspecified): mknod can make regular files
                node = self.m.create_entry(path, b"", **owner)
            return self._live_attr(self._remember(node), self.m.stat_by_id(node))
        except Exception as e:
            raise _wrap(e)

    # -- xattrs (era 2). user.* only: security./trusted./system. namespaces
    # carry kernel-enforced semantics this filesystem does not implement, so
    # storing them would be a lie the kernel acts on. ENOTSUP per convention.
    def _xattr_name(self, name) -> str:
        decoded = os.fsdecode(name)
        if not decoded.startswith("user."):
            raise pyfuse3.FUSEError(errno.ENOTSUP)
        return decoded

    async def setxattr(self, inode, name, value, ctx):
        try:
            self.m.set_xattr(self._path(inode), self._xattr_name(name), bytes(value))
        except pyfuse3.FUSEError:
            raise
        except Exception as e:
            raise _wrap(e)

    async def getxattr(self, inode, name, ctx):
        decoded = self._xattr_name(name)
        try:
            value = self.m.get_xattr(self._path(inode), decoded)
        except pyfuse3.FUSEError:
            raise
        except Exception as e:
            raise _wrap(e)
        if value is None:
            raise pyfuse3.FUSEError(errno.ENODATA)
        return value

    async def listxattr(self, inode, ctx):
        try:
            names = self.m.list_xattrs(self._path(inode))
        except Exception as e:
            raise _wrap(e)
        return [os.fsencode(n) for n in names]

    async def removexattr(self, inode, name, ctx):
        decoded = self._xattr_name(name)
        try:
            removed = self.m.remove_xattr(self._path(inode), decoded)
        except pyfuse3.FUSEError:
            raise
        except Exception as e:
            raise _wrap(e)
        if not removed:
            raise pyfuse3.FUSEError(errno.ENODATA)

    async def readlink(self, inode, ctx):
        try:
            return self.m.read_all(self._path(inode))
        except Exception as e:
            raise _wrap(e)

    async def unlink(self, parent_inode, name, ctx):
        base = self._path(parent_inode).rstrip("/")
        try:
            self.m.remove(f"{base}/{os.fsdecode(name)}")
        except Exception as e:
            raise _wrap(e)

    async def rmdir(self, parent_inode, name, ctx):
        base = self._path(parent_inode).rstrip("/")
        try:
            self.m.remove(f"{base}/{os.fsdecode(name)}")
        except Exception as e:
            raise _wrap(e)

    async def rename(self, p_old, name_old, p_new, name_new, flags, ctx):
        ob = self._path(p_old).rstrip("/")
        nb = self._path(p_new).rstrip("/")
        src = f"{ob}/{os.fsdecode(name_old)}"
        dst = f"{nb}/{os.fsdecode(name_new)}"
        if flags & _RENAME_EXCHANGE:
            raise pyfuse3.FUSEError(errno.EINVAL)
        # rename(2) replaces the target (issue #98); the engine's default
        # would keep both under one name (NODE-5)
        replace = not flags & _RENAME_NOREPLACE
        try:
            if not replace:
                try:
                    self.m.stat(dst)
                except aloe_errors.NotFound:
                    pass
                else:
                    raise pyfuse3.FUSEError(errno.EEXIST)
            if p_old == p_new:
                self.m.rename(src, os.fsdecode(name_new), replace=replace)
            else:
                self.m.move(src, dst, replace=replace)
        except pyfuse3.FUSEError:
            raise
        except Exception as e:
            raise _wrap(e)

    # -- file io ------------------------------------------------------------
    def _open_buffered(self, path: str, fh: int, *, truncate: bool) -> None:
        # DEPRECATED: unreachable since the dirty-extent handle took over the
        # O_RDWR / partial-overwrite path. Kept for one release; then remove
        # along with the "buf" branches in read/write/setattr/flush/release.
        import warnings

        warnings.warn(
            "_open_buffered is deprecated (rw-handle path)", DeprecationWarning
        )
        data = b"" if truncate else self.m.read_all(path)
        self._open[fh] = {
            "mode": "buf",
            "path": path,
            "buf": bytearray(data),
            "dirty": truncate,
        }

    def _append_commit(self, h) -> None:
        if h["buf"]:
            self.m.append(self._path(h["inode"]), bytes(h["buf"]))
            h["buf"].clear()

    async def open(self, inode, flags, ctx):
        path = self._path(inode)
        acc = flags & os.O_ACCMODE
        try:
            if acc == os.O_RDONLY:
                # ranged streaming reader (only fetches the chunks each read needs)
                reader = self.m.open_read(path)
                fh = self._next_fh()
                self._open[fh] = {
                    "mode": "r",
                    "r": reader,
                    "inode": inode,
                }
            elif acc == os.O_WRONLY and (flags & os.O_TRUNC):
                writer = self.m.open_write(path, WriteMode.TRUNCATE)
                fh = self._next_fh()
                self._open[fh] = {
                    "mode": "w",
                    "w": writer,
                    "pos": 0,
                    "inode": inode,
                }
            elif acc == os.O_WRONLY and (flags & os.O_APPEND):
                fh = self._next_fh()
                self._open[fh] = {
                    "mode": "a",
                    "buf": bytearray(),
                    "inode": inode,
                }
            else:
                # O_RDWR, or plain O_WRONLY (partial overwrite): dirty-extent
                # state over write_range (bounded memory; no whole-file
                # buffer), shared per-inode so every handle sees one truth
                fh = self._next_fh()
                of = self._openfile(inode)
                if flags & os.O_TRUNC:
                    of.truncate(0)
                self._open[fh] = {
                    "mode": "rw",
                    "inode": inode,
                    "of": of,
                }
        except Exception as e:
            raise _wrap(e)
        return pyfuse3.FileInfo(fh=fh)

    async def read(self, fh, off, size):
        h = self._open[fh]
        try:
            if h["mode"] == "r":
                # settle pending state from OTHER handles on this inode first
                # (append batches, rw dirty extents); the descriptor re-reads
                # the committed pointer per call, so it then serves them.
                self._settle(h["inode"])
                h["r"].seek(off, Whence.SET)
                return h["r"].read(size)
            if h["mode"] == "rw":
                return h["of"].read(off, size)
            # write-only streaming handle
            raise pyfuse3.FUSEError(errno.ENOTSUP)
        except pyfuse3.FUSEError:
            raise
        except Exception as e:
            raise _wrap(e)

    async def write(self, fh, off, data):
        h = self._open[fh]
        try:
            if h["mode"] == "a":
                # O_APPEND: the kernel's offset is advisory; EOF is authoritative,
                # so ignore `off` and append at the true end. Buffer, commit in
                # batches (and on flush/fsync/release).
                h["buf"].extend(data)
                if len(h["buf"]) >= _APPEND_BATCH:
                    self._append_commit(h)
                return len(data)
            if h["mode"] == "w":
                if off == h["pos"]:
                    n = h["w"].write(data)  # straight through -> engine flushes chunks
                    h["pos"] += n
                    return n
                # non-sequential write into a streaming handle: a seek back into
                # already-flushed, immutable bytes can't be rewritten cheaply.
                raise pyfuse3.FUSEError(errno.ENOTSUP)
            if h["mode"] == "rw":
                return h["of"].write(off, data)
            raise pyfuse3.FUSEError(errno.ENOTSUP)  # read handle
        except pyfuse3.FUSEError:
            raise
        except Exception as e:
            raise _wrap(e)

    async def setattr(self, inode, attr, fields, fh, ctx):
        # era 2: size, mode, uid, gid, mtime, atime all land in real columns
        if fields.update_mode or fields.update_uid or fields.update_gid:
            try:
                self.m.set_owner(
                    self._path(inode),
                    mode=(attr.st_mode & 0o7777) if fields.update_mode else None,
                    uid=attr.st_uid if fields.update_uid else None,
                    gid=attr.st_gid if fields.update_gid else None,
                )
            except Exception as e:
                raise _wrap(e)
        if fields.update_mtime:
            try:
                self.m.set_mtime(self._n[inode], attr.st_mtime_ns)
            except Exception as e:
                raise _wrap(e)
        if fields.update_atime:
            try:
                self.m.set_atime(self._n[inode], attr.st_atime_ns)
            except Exception as e:
                raise _wrap(e)
        if fields.update_size:
            new = attr.st_size
            h = self._open.get(fh) if fh is not None else None
            if h is not None and h["mode"] == "w":
                # tolerate preallocation (ftruncate to >= current position before
                # writing); reject a real mid-stream shrink into flushed bytes.
                if new < h["pos"]:
                    raise pyfuse3.FUSEError(errno.ENOTSUP)
                # new >= pos: no-op hint; the sequential writes define real size
            elif h is not None and h["mode"] == "rw":
                h["of"].truncate(new)
            elif h is not None and h["mode"] == "r":
                raise pyfuse3.FUSEError(errno.ENOTSUP)
            else:
                # no open handle: atomic engine-side truncate (ref-carried, no RAM copy)
                path = self._path(inode)
                try:
                    self.m.truncate(path, new)
                except Exception as e:
                    raise _wrap(e)
        return await self.getattr(inode)

    # -- commit / close -----------------------------------------------------
    # Streaming "w" handles commit at FLUSH: the kernel delivers FLUSH
    # synchronously inside the app's close(), while RELEASE arrives async
    # AFTER close() returns. Committing only at release leaves a window where
    # an app has closed a file (and e.g. renamed it into place — git's ref
    # update) while the bytes are still uncommitted; a daemon death in that
    # window silently reverts the file. Descriptor.close() is idempotent, so
    # the later RELEASE is a no-op. Tradeoff: a write on the same fd after
    # a flush (dup'd-fd patterns) now fails — acceptable for sequential
    # streaming semantics.
    async def flush(self, fh):
        h = self._open.get(fh)
        try:
            if h and h["mode"] == "rw":
                h["of"].flush()
            elif h and h["mode"] == "a":
                self._append_commit(h)
            elif h and h["mode"] == "w":
                # Commit now (synchronous with the app's close()) — the
                # durability contract. But FLUSH fires once per fd close,
                # and a dup'd fd can keep writing after an earlier close
                # (sh redirects: open, dup2 to stdout, close the original).
                # So the handle must survive: convert to a random-access
                # rw handle over the just-committed state; later writes
                # buffer as extents, and each flush lands them as one write_ranges.
                h["w"].close()
                h["of"] = self._openfile(h["inode"])
                h["mode"] = "rw"
                del h["w"], h["pos"]
        except Exception as e:
            raise _wrap(e)

    async def fsync(self, fh, datasync):
        await self.flush(fh)

    async def release(self, fh):
        h = self._open.pop(fh, None)
        if not h:
            return
        try:
            if h["mode"] == "w":
                h["w"].close()  # final chunk + pointer swap + unlock
            elif h["mode"] == "r":
                h["r"].close()
            elif h["mode"] == "rw":
                h["of"].flush()  # idempotent if a sibling fh already flushed
                self._drop_openfile(h["inode"])
            elif h["mode"] == "a":
                self._append_commit(h)
        except Exception as e:
            raise _wrap(e)

    async def statfs(self, ctx):
        s = pyfuse3.StatvfsData()
        s.f_bsize = s.f_frsize = 512
        s.f_blocks = s.f_bfree = s.f_bavail = 0
        s.f_files = s.f_ffree = s.f_favail = 0
        s.f_namemax = 255
        return s


# Wrap every async FUSE handler in the never-die guard. Done here (not as
# per-method decorators) so a newly added handler can't be forgotten.
for _name in dir(AloeFuse):
    _fn = getattr(AloeFuse, _name)
    if (
        not _name.startswith("_")
        and callable(_fn)
        and hasattr(_fn, "__code__")
        and _fn.__code__.co_flags & 0x80
    ):  # CO_COROUTINE
        setattr(AloeFuse, _name, _never_die(_fn))
del _name, _fn


class ChunkSizeFixed(Exception):
    """--chunk-size named a size the existing volume does not have (CV-1)."""


def _find_or_create_volume(fs, name, pin=None, create=False, chunk_size=None):
    """The volume's id, creating it when asked. `chunk_size` (CV-1) applies
    only to a volume this call creates: it is immutable afterwards, so asking
    for a size an existing volume does not have is refused, not ignored."""
    for v in fs.list_volumes():
        if v.name == name:
            have = fs.db.chunk_size_of(v.id)
            if chunk_size is not None and chunk_size != have:
                raise ChunkSizeFixed(
                    f"volume {name!r} already exists with chunk size {have}; "
                    "chunk size is fixed when a volume is created"
                )
            return v.id
    if not create:
        raise aloe_errors.NotFound(
            f"no volume named {name!r} — run 'aloelite -f FILE' to see "
            "volumes, or pass --create to bootstrap one"
        )
    if chunk_size is None:
        return fs.create_volume(name, pin=pin).id
    return fs.create_volume(name, chunk_size, pin=pin).id


def _read_pin(args) -> bytes | None:
    """Resolve PIN via the shared module (aloelite.pin); same flags and
    precedence as the CLI. Exits with the error on a bad source."""
    from aloelite.pin import PinError, read_pin

    try:
        return read_pin(args.pin, args.pin_file, args.pin_env)
    except PinError as e:
        print(f"aloefuse: {e}", file=sys.stderr)
        sys.exit(1)


async def _watch_stop(stop_event, interval: float = 0.2) -> None:
    """Poll a threading.Event; when set, ask pyfuse3.main to return. Used by the
    manager's supervisor to stop a mount thread cleanly (alongside the external
    `fusermount3 -uz`, which on its own also causes pyfuse3.main to return)."""
    while not stop_event.is_set():
        await trio.sleep(interval)
    pyfuse3.terminate()


# The daemon's engine mount carries a ttl and renews it while alive (ACC-3),
# so a crashed daemon's mount row EXPIRES instead of blocking the volume's
# rw-per-subtree admission (D-4) forever. A crash on this same host is caught
# sooner, by the holder check in fuse_main (aloelite/holder.py); the lease is
# what ends a holder that check cannot judge. Same trio loop as the handlers, so
# the shared connection is never used concurrently.
_MOUNT_TTL_MS = 300_000
_RENEW_EVERY_S = 60.0


def _apply_retention(fs, vol_id, retention, retention_on_delete) -> None:
    """Set the volume's retention settings a mount asked for. Each is a
    count, -1 for "all", or None to leave the setting as it is."""
    if retention is not None:
        fs.set_default_retention(vol_id, None if retention == -1 else retention)
    if retention_on_delete is not None:
        fs.set_retention_on_delete(vol_id, retention_on_delete)


def _prune_once(fs, vol_id) -> None:
    """One retention sweep of the mounted volume: nodes, then content. An
    entry being written is skipped by the engine (its lock), and so is a
    deleted one somebody still holds a lock on."""
    fs.prune(vol_id)
    fs.prune_content(vol_id)


async def _prune_periodically(fs, vol_id, interval: float) -> None:
    while True:
        await trio.sleep(interval)
        try:
            _prune_once(fs, vol_id)
        except Exception:
            import logging

            logging.getLogger("aloelite.fuse").exception(
                "periodic prune failed; the next tick retries"
            )


async def _renew_mount(mount, interval: float = _RENEW_EVERY_S) -> None:
    while True:
        await trio.sleep(interval)
        try:
            mount.renew(_MOUNT_TTL_MS)
        except Exception:
            pass  # transient (db busy, teardown race); next tick retries


async def fuse_main(
    sqlite_path: str,
    volume_name: str,
    mountpoint: str,
    pin: bytes | None = None,
    *,
    stop_event=None,
    allow_other: bool = True,
    debug: bool = False,
    create: bool = False,
    access: str = "rw",
    chunk_size: int | None = None,
    retention: int | None = None,
    retention_on_delete: int | None = None,
    prune_every: float = 0,
) -> None:
    """Mount one Aloelite volume at `mountpoint` and serve FUSE until the mount
    is torn down (external `fusermount3 -uz`, or `stop_event` being set).

    Owns its own Aloelite connection and mount session, but pyfuse3 keeps ONE
    FUSE session per process (module globals): run each mount in a process of
    its own, as the manager does (manager/engine/mount_child.py). A second
    call in the same process takes over the first one's session.
    Mount/PIN errors (aloe_errors.BadKey / EncryptionRequired) propagate to the
    caller instead of exiting, so the supervisor can translate and report them.

    The spec's `trio.run(fuse_main, sqlite_path, volume_name, mountpoint, pin)`
    works directly; pass stop_event/allow_other/debug via functools.partial.

    `retention` and `retention_on_delete` set the volume's two retention
    settings before mounting (a count, -1 for "all", None to leave it), and
    `prune_every` > 0 enforces them every that many seconds while mounted.
    Nothing prunes otherwise: retention acts only at a prune.
    """
    fs = Aloelite(sqlite_path)
    try:
        vol_id = _find_or_create_volume(
            fs, volume_name, pin=pin, create=create, chunk_size=chunk_size
        )
        _apply_retention(fs, vol_id, retention, retention_on_delete)
        # A daemon that died without unmounting (SIGKILL, OOM) leaves its row
        # admitted until the lease runs out; retire the ones whose holder is
        # provably gone, then record this process as the new holder (#15).
        retire_dead(fs, vol_id)
        mount = fs.mount(
            vol_id, pin=pin, access=access, ttl_ms=_MOUNT_TTL_MS, holder=identity()
        ).__enter__()
        try:
            ops = AloeFuse(mount)
            opts = set(pyfuse3.default_options)
            opts.add("fsname=aloefuse")
            if access == "ro":
                # both belts: the kernel refuses writes at the VFS, and the
                # engine's D-4 gate refuses anything that slips past (EROFS)
                opts.add("ro")
            if allow_other:
                # consumer containers run as other UIDs; without this they can't
                # read the mount (the single most common silent failure here).
                opts.add("allow_other")
            if debug:
                opts.add("debug")
            pyfuse3.init(ops, mountpoint, opts)
            try:
                async with trio.open_nursery() as nursery:
                    nursery.start_soon(_renew_mount, mount)
                    if prune_every > 0:
                        nursery.start_soon(_prune_periodically, fs, vol_id, prune_every)
                    if stop_event is not None:
                        nursery.start_soon(_watch_stop, stop_event)
                    await pyfuse3.main()
                    nursery.cancel_scope.cancel()  # main returned: stop helpers
            finally:
                pyfuse3.close(unmount=True)
        finally:
            mount.__exit__(None, None, None)
    finally:
        fs.close()


def main():
    ap = argparse.ArgumentParser(
        description="Mount an Aloelite volume via FUSE.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Encryption
----------
Supply a PIN to mount an encrypted volume (or to create a new encrypted one):

  --pin SECRET            PIN on the command line (avoid on shared hosts)
  --pin-file ~/.aloepin   read PIN from a file (newline stripped)
  --pin-env ALOE_PIN      read PIN from an environment variable

If the volume already exists and is encrypted, a PIN is required.
If it already exists and is plain, a PIN must NOT be given.

Examples
--------
  # plain (single-volume file: -v optional)
  aloelite-fuse -f photos.fs /mnt/photos

  # encrypted (new or existing)
  aloelite-fuse -f vault.fs -v vault /mnt/vault --pin-env VAULT_PIN

A bare --pin (no SECRET) prompts on your terminal; place it last.
""",
    )
    ap.add_argument("--version", action="version", version=f"%(prog)s {_version()}")
    ap.add_argument(
        "-f",
        "--file",
        dest="db",
        default=os.environ.get("ALOELITE_FILE"),
        help="path to the .sqlite/.fs file (default: $ALOELITE_FILE)",
    )
    ap.add_argument(
        "-v",
        "--volume",
        metavar="NAME",
        help="volume name (optional if the file has exactly one; "
        "required with --create)",
    )
    ap.add_argument("mountpoint", help="empty directory to mount at")
    ap.add_argument(
        "--create",
        action="store_true",
        help="create the volume if it does not exist (off by default)",
    )
    ap.add_argument(
        "--chunk-size",
        metavar="SIZE",
        help="chunk size of the volume --create makes: bytes, or with a K or "
        "M suffix (64K). Default 1M. Fixed for the life of the volume; "
        "smaller suits files rewritten in place, such as databases",
    )
    ap.add_argument(
        "--retention",
        metavar="KEEP",
        help="set the volume's default content retention before mounting: "
        "the last KEEP versions of each file, or 'all'. Enforced by a prune",
    )
    ap.add_argument(
        "--retention-on-delete",
        metavar="KEEP",
        help="set what a prune keeps of a deleted file before mounting: its "
        "last KEEP versions, 0 for nothing, or 'all'",
    )
    ap.add_argument(
        "--prune-every",
        metavar="SECONDS",
        type=int,
        default=0,
        help="prune the volume every SECONDS while mounted, which is what "
        "enforces retention. Default 0: never",
    )
    ap.add_argument("--debug", action="store_true")
    ap.add_argument(
        "--ro",
        action="store_true",
        help="mount read-only (a D-4 'ro' engine mount; kernel ro option too)",
    )
    ap.add_argument(
        "--allow-other",
        action="store_true",
        help="allow other UIDs to access the mount "
        "(requires user_allow_other in /etc/fuse.conf)",
    )

    from aloelite.pin import add_pin_arguments

    add_pin_arguments(ap)

    args = ap.parse_args()
    if not args.db:
        print("aloefuse: no file given: pass -f or set ALOELITE_FILE", file=sys.stderr)
        sys.exit(1)
    if is_file(args.db) and not os.path.exists(args.db) and not args.create:
        print(
            f"aloefuse: {args.db}: no such file (pass --create with -v "
            "NAME to bootstrap one)",
            file=sys.stderr,
        )
        sys.exit(1)
    chunk_size = None
    if args.chunk_size is not None:
        from aloelite.sizes import parse_size

        if not args.create:
            print("aloefuse: --chunk-size only applies with --create", file=sys.stderr)
            sys.exit(1)
        try:
            chunk_size = parse_size(args.chunk_size)
        except ValueError as e:
            print(f"aloefuse: --chunk-size: {e}", file=sys.stderr)
            sys.exit(1)
    retention = retention_on_delete = None
    for flag, text, least in [
        ("--retention", args.retention, 1),
        ("--retention-on-delete", args.retention_on_delete, 0),
    ]:
        if text is None:
            continue
        from aloelite.sizes import parse_keep

        try:
            keep = parse_keep(text)
        except ValueError as e:
            print(f"aloefuse: {flag}: {e}", file=sys.stderr)
            sys.exit(1)
        if -1 < keep < least:
            print(
                f"aloefuse: {flag}: must be at least {least}, or 'all'", file=sys.stderr
            )
            sys.exit(1)
        if flag == "--retention":
            retention = keep
        else:
            retention_on_delete = keep
    if args.prune_every < 0:
        print("aloefuse: --prune-every: must not be negative", file=sys.stderr)
        sys.exit(1)
    if args.ro and (
        retention is not None or retention_on_delete is not None or args.prune_every
    ):
        print(
            "aloefuse: --retention, --retention-on-delete and --prune-every "
            "change the volume and cannot be used with --ro",
            file=sys.stderr,
        )
        sys.exit(1)
    if args.volume is None:
        if args.create:
            print("aloefuse: --create requires an explicit -v NAME", file=sys.stderr)
            sys.exit(1)
        from aloelite.aloelite import Aloelite as _Aloe

        with _Aloe(args.db) as _fs:
            _vols = _fs.list_volumes()
        if len(_vols) == 1:
            args.volume = _vols[0].name or str(_vols[0].id)
        elif not _vols:
            print(
                f"aloefuse: {args.db} contains no volumes (pass --create with -v NAME)",
                file=sys.stderr,
            )
            sys.exit(1)
        else:
            names = ", ".join(v.name or str(v.id) for v in _vols)
            print(
                f"aloefuse: multiple volumes; pick one with -v: {names}",
                file=sys.stderr,
            )
            sys.exit(1)
    import logging

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    pin = _read_pin(args)

    import functools

    runner = functools.partial(
        fuse_main,
        args.db,
        args.volume,
        args.mountpoint,
        pin,
        allow_other=args.allow_other,
        debug=args.debug,
        create=args.create,
        access="ro" if args.ro else "rw",
        chunk_size=chunk_size,
        retention=retention,
        retention_on_delete=retention_on_delete,
        prune_every=args.prune_every,
    )
    try:
        trio.run(runner)
    except (KeyboardInterrupt, BaseExceptionGroup) as e:
        # SIGINT cancels the trio nursery; by the time we're here the
        # finally chain (pyfuse3.close(unmount=True), engine unmount,
        # fs.close) has already run. Anything in the group that is NOT
        # a KeyboardInterrupt is a real error and must not be hidden.
        if isinstance(e, BaseExceptionGroup):
            _ki, rest = e.split(KeyboardInterrupt)
            if rest is not None:
                raise rest
        print("\naloefuse: interrupted; unmounted cleanly", file=sys.stderr)
        sys.exit(130)
    except (aloe_errors.NotFound, aloe_errors.MountConflict, ChunkSizeFixed) as e:
        print(f"aloefuse: {e}", file=sys.stderr)
        sys.exit(1)
    except aloe_errors.BadKey:
        from aloelite.pin import EMPTY_PIN

        print(
            f"aloefuse: wrong PIN for volume '{args.volume}' in {args.db!r}.\n"
            + (
                f"  {EMPTY_PIN}"
                if pin == b""
                else "  Check your --pin / --pin-file / --pin-env value."
            ),
            file=sys.stderr,
        )
        sys.exit(1)
    except aloe_errors.Corrupt as e:
        # a damaged key record above all: not a wrong PIN, and not a traceback
        print(f"aloefuse: {e.code}: {e}", file=sys.stderr)
        sys.exit(1)
    except ValueError as e:  # an empty PIN for a volume this call creates
        print(f"aloefuse: {e}", file=sys.stderr)
        sys.exit(1)
    except aloe_errors.EncryptionRequired:
        if pin is None:
            print(
                f"aloefuse: volume '{args.volume}' is encrypted but no PIN was given.\n"
                "  Use --pin, --pin-file, or --pin-env.",
                file=sys.stderr,
            )
        else:
            print(
                f"aloefuse: volume '{args.volume}' is not encrypted "
                "but a PIN was given.\n"
                "  Drop --pin / --pin-file / --pin-env to mount a plain volume.",
                file=sys.stderr,
            )
        sys.exit(1)


if __name__ == "__main__":
    sys.exit(main())
# Copyright Michael Godfrey 2026 | aloecraft.org <michael@aloecraft.org>
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
