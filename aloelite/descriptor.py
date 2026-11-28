# ./aloelite/descriptor.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
Streaming descriptor.

A Descriptor is runtime state — a cursor plus (for writers) a small pending
buffer and the application-level lock — with no SQL of its own except at its
boundaries. It is a *contract* object, not Python ergonomics: open_read /
open_write return it and the other three implementations must produce an
equivalent.

Bounded-memory streaming (the refinement that replaces whole-file buffering):

  READS are ranged. The reader holds only (committed version, total size, chunk
  size, cursor). read(n) fetches just the chunks covering [pos, pos+n) via
  read_chunks_range and trims the edge chunks — so reading one window of a 15 GB
  file touches a handful of chunks, never the whole file. A version's chunks are
  uniform chunk_size except the final one (true for every write path: write_all,
  streaming, copy carry, pack), so byte_offset // chunk_size is the chunk index.

  WRITES stream forward. The writer keeps a pending buffer under one chunk; each
  time a write pushes it past a chunk boundary, the complete chunk is staged +
  committed in its OWN short transaction (CV-5) and dropped from memory, and
  chunk_index advances. Those chunks are staged at a number far above any
  commit (allocated at the first flush), never at committed + 1: a version
  records only the positions it changes (CV-4r1), so rows left at a number a
  later commit takes would become part of it. At close() the final (short)
  chunk is staged, the staged rows are renumbered to committed + 1 and the
  committed-version pointer is swapped, all in one transaction, firing
  node_touch_content and releasing the lock. A crash mid-stream leaves staged
  chunks ABOVE the committed pointer; the prior committed version is intact,
  and prune_content reclaims the orphans once
  the write lock is no longer valid (the live-lock guard keeps an in-progress
  write safe from a concurrent prune).

  SEQUENTIAL CONTRACT. Streaming-flush is exact for sequential writes (offset 0
  forward — the large-copy / cp pattern, and append). A write that lands inside
  the current pending window (a small reorder, or an overwrite of not-yet-
  flushed bytes) is absorbed in memory. A write that targets an ALREADY-FLUSHED,
  immutable region cannot be cheaply rewritten and raises Unsupported rather
  than silently corrupting — random-access rewrites of huge files are out of
  scope for the oracle. A streaming writer is write-forward only; read() on a
  writer raises Unsupported.

Three independent context managers compose and none knows about the others: the
driver's file-IO handle (physical connection / WAL), the txn (atomicity), and
THIS descriptor (lock lifecycle). The descriptor owns the lock; the connection
owns the bytes; the txn owns atomicity.
"""

from __future__ import annotations

from .errors import LockInvalid, Unsupported
from .types import FdId, LockId, NodeId, VolumeId, Whence


class Descriptor:
    """An open read or write handle to an entry's content.

    Construct via operations.open_read / operations.open_write — not directly.
    """

    def __init__(
        self,
        db: "object",  # aloefs.db.Db (avoid import cycle)
        node: NodeId,
        fd: FdId,
        *,
        writable: bool,
        volume: VolumeId | None = None,
        chunk_size: int = 0,
        lock: LockId | None = None,
        owns_lock: bool = True,
        # read mode
        version: int = 0,
        size: int = 0,
        # write mode (append carry-forward of the prior version's full chunks)
        carry_src: int = 0,
        carry_full: int = 0,
        pending: bytes = b"",
        position: int = 0,
    ) -> None:
        self._db = db
        self.node = node
        self.fd = fd
        self.writable = writable
        self._volume = volume
        self._cs = chunk_size
        self._lock = lock
        # False when the lock was supplied by ops.lock() rather than minted by
        # open_write: the caller owns its lifetime, so this descriptor must
        # leave it standing on close/abort (see operations.open_write).
        self._owns_lock = owns_lock
        self._pos = max(0, position)
        self._closed = False

        if writable:
            # Chunks flushed before close are staged at a number far above
            # any commit (allocated at the first flush); close renumbers them
            # to the version it commits. The stream writes only positions from
            # carry_full on (CV-4r1): the leading full chunks of an append stay
            # with the version it was opened on.
            self._staging: int | None = None
            self._carry_src = carry_src  # version an append was opened on
            self._carry_full = carry_full  # full leading chunks left to it
            self._chunk_index = carry_full  # next chunk index to assign
            self._flushed = carry_full * chunk_size  # bytes already in committed chunks
            self._pending = bytearray(pending)  # bytes from self._flushed onward
        else:
            # Advisory initial snapshot only: read() re-reads the committed
            # (version, size) pointer on every call, so a reader tracks
            # commits made after it opened (CV-3: the committed pointer is
            # the sole definition of current bytes). A frozen handle would
            # serve superseded bytes forever -- the engine half of the
            # short-read-despite-correct-st_size FUSE failure.
            self._version = version
            self._size = size

    # -- guards --------------------------------------------------------------
    def _check_open(self) -> None:
        if self._closed:
            raise ValueError("descriptor is closed")

    def _check_writable(self) -> None:
        if not self.writable:
            raise ValueError("descriptor is read-only")

    # -- ranged reads over the committed version -----------------------------
    def _refresh(self) -> None:
        """Re-read the committed (version, size) pointer. Called per read (and
        per END-relative seek) so the handle is coherent with commits that
        landed after open. Within one call the pair is read atomically, so a
        single read() never mixes versions; across calls a racing writer may
        interleave -- the same contract POSIX read(2) gives."""
        meta = self._db.read_content_meta(self.node)
        self._version, self._size = meta if meta is not None else (0, 0)

    def read(self, n: int = -1) -> bytes:
        self._check_open()
        if self.writable:
            raise Unsupported("streaming write descriptor is write-forward only")
        self._refresh()
        start = self._pos
        end = self._size if (n is None or n < 0) else min(self._size, start + n)
        if end <= start:
            return b""
        data = self._fetch_range(start, end)
        self._pos = end
        return data

    def _fetch_range(self, start: int, end: int) -> bytes:
        """Bytes [start, end) of the committed version, pulling only the chunks
        that cover the range. Chunks are uniform chunk_size except the last, so
        the first covering chunk begins exactly at (start // cs) * cs."""
        cs = self._cs
        lo_idx = start // cs
        hi_idx = (end - 1) // cs
        rows = self._db.read_chunk_range(self.node, self._version, lo_idx, hi_idx)
        buf = b"".join(d for _, d in rows)
        base = lo_idx * cs
        return buf[start - base : end - base]

    # -- streaming writes ----------------------------------------------------
    def write(self, data: bytes) -> int:
        self._check_open()
        self._check_writable()
        if not data:
            return 0
        end = self._pos + len(data)
        if self._pos < self._flushed:
            # target overlaps an already-flushed, immutable chunk region
            raise Unsupported(
                "write into an already-flushed region is not supported "
                "(streaming writer is sequential)"
            )
        lo = self._pos - self._flushed
        hi = end - self._flushed
        if lo > len(self._pending):  # sparse gap -> zero-fill
            self._pending.extend(b"\x00" * (lo - len(self._pending)))
        self._pending[lo:hi] = data
        self._pos = end
        while len(self._pending) >= self._cs:
            self._flush_one_chunk()
        return len(data)

    def _flush_one_chunk(self) -> None:
        """Peel one full chunk off the pending buffer and stage+commit it in its
        own short transaction (bounded memory + bounded WAL)."""
        chunk = bytes(self._pending[: self._cs])
        with self._db.txn():
            if self._staging is None:
                self._staging = self._db.alloc_staging(self.node)
            self._db.stage_chunk(self.node, self._staging, self._chunk_index, chunk)
        self._chunk_index += 1
        self._flushed += self._cs
        del self._pending[: self._cs]

    def _commit_locked(self, size: int) -> None:
        """Commit the stream as the next version, inside the caller's txn:
        stage the final short chunk, renumber the chunks staged so far, and
        swap the committed pointer."""
        committed = self._db.read_content_meta(self.node)
        version = self._db.alloc_version(self.node)
        if (
            self._carry_full > 0
            and committed is not None
            and committed[0] != self._carry_src
        ):
            # Another commit landed on this entry since the append was opened
            # (the same mount may write through its own lock). The delta
            # would land on bytes this stream never saw, so write out the
            # prefix it was opened on.
            self._db.run(
                "mutation.copy_chunk_refs_range",
                {
                    "node": self.node,
                    "dst_version": version,
                    "src_version": self._carry_src,
                    "lo": 0,
                    "hi": self._carry_full - 1,
                },
            )
        if len(self._pending) > 0:
            self._db.stage_chunk(
                self.node, version, self._chunk_index, bytes(self._pending)
            )
        if self._staging is not None:
            self._db.rowcount(
                "mutation.promote_staged",
                {"node": self.node, "staging": self._staging, "version": version},
            )
        self._db.rowcount(
            "mutation.update_content",
            {"node": self.node, "version": version, "size": size, "hash": None},
        )

    # -- cursor --------------------------------------------------------------
    def seek(self, offset: int, whence: Whence = Whence.SET) -> int:
        self._check_open()
        if not self.writable and whence is Whence.END:
            self._refresh()  # END must be the current committed end, not open-time
        total = self._size if not self.writable else self._flushed + len(self._pending)
        if whence is Whence.SET:
            new = offset
        elif whence is Whence.CUR:
            new = self._pos + offset
        elif whence is Whence.END:
            new = total + offset
        else:  # pragma: no cover - closed enum
            raise ValueError(f"bad whence {whence!r}")
        if new < 0:
            raise ValueError("negative seek position")
        self._pos = new
        return self._pos

    def tell(self) -> int:
        self._check_open()
        return self._pos

    # -- lifecycle -----------------------------------------------------------
    def abort(self) -> None:
        """Discard this write and release the lock if this descriptor owns it.

        Idempotent.

        The counterpart to close(): the committed version pointer is left
        exactly where it was, so the entry keeps its previous bytes and the
        partial write is never visible. Read descriptors have nothing to
        discard and nothing to release, so abort is close without the commit.

        Staged chunks are NOT deleted eagerly. Sitting above the committed
        pointer they are already the modelled 'incomplete write' state of CV-3,
        and CV-7 makes prune_content responsible for reclaiming them -- the
        same treatment the LockInvalid path in close() has always relied on.
        Deleting them here would add a second reclamation mechanism for a state
        that already has one, and would make abort O(chunks) on a path that
        typically runs while an error is already propagating.
        """
        if self._closed:
            return
        try:
            if self.writable and self._lock is not None and self._owns_lock:
                with self._db.txn():
                    self._db.rowcount("mutation.release_lock", {"lock": self._lock})
        finally:
            self._closed = True

    def close(self) -> None:
        """Commit (writers) and release the lock if this descriptor owns it.

        A lock supplied to open_write by the caller (from ops.lock) is left
        standing: its lifetime belongs to whoever took it, and dropping it here
        would release a protocol-level lock the moment one request finished.
        Idempotent.

        Stage the final (short) chunk and swap the committed-version pointer in
        one transaction, after re-validating the lock. Full chunks were already
        staged + committed during the stream. A lock that went invalid mid-stream
        raises LockInvalid and the pointer is NOT advanced (the already-staged
        chunks become orphans above the committed pointer, reclaimable by
        prune_content once the lock is gone).
        """
        if self._closed:
            return
        try:
            if self.writable:
                size = self._flushed + len(self._pending)
                try:
                    with self._db.txn():
                        if self._lock is not None:
                            row = self._db.one(
                                "resolution.get_lock_valid", {"lock": self._lock}
                            )
                            if row is None or not row["valid"]:
                                raise LockInvalid(lock=self._lock, node=self.node)
                        self._commit_locked(size)
                        if self._lock is not None and self._owns_lock:
                            self._db.rowcount(
                                "mutation.release_lock", {"lock": self._lock}
                            )
                except BaseException:
                    # The commit was undone, and the release of the lock with
                    # it. A commit that failed is an aborted write (a full
                    # disk is the usual reason), and its lock goes the way
                    # abort's does: left standing it would keep the entry
                    # write-locked until its ttl lapsed, and unremovable,
                    # since the lock row refers to it.
                    self._release_own_lock()
                    raise
            else:
                # read descriptor holds no lock; nothing to commit
                pass
        finally:
            self._closed = True

    def _release_own_lock(self) -> None:
        """Drop the lock this descriptor took, for a write being given up.
        Never raises: the failure that led here is the one to report."""
        if self._lock is None or not self._owns_lock:
            return
        try:
            with self._db.txn():
                self._db.rowcount("mutation.release_lock", {"lock": self._lock})
        except Exception:
            pass

    @property
    def closed(self) -> bool:
        return self._closed

    # -- the descriptor's own context manager (lock lifecycle) ---------------
    def __enter__(self) -> "Descriptor":
        return self

    def __exit__(self, exc_type: object, *rest: object) -> None:
        """Commit on a clean exit, ABORT when the block is unwinding.

        The asymmetry is the point. A `with` block that raises did not finish
        producing the content, so committing whatever arrived publishes a
        truncated file as if it were the whole thing -- silently, since the
        exception is about the transfer, not about the data. Every `with` user
        of a write descriptor is a whole-file transfer (cli.py upload,
        manager/api.py upload, manager/dav.py PUT), and for all three a partial
        commit is data loss.

        This deliberately does NOT change POSIX behaviour: aloelite/fuse.py
        never uses `with` on a writer. It parks the descriptor in self._open
        and calls close() explicitly from flush()/release(), so a FUSE write
        still commits exactly what it wrote, partial or not -- which is what a
        local filesystem does and what applications expect. Routing the two
        frontends through one Descriptor works precisely because the commit
        decision lives at the call site, not inside the descriptor.
        """
        if exc_type is None:
            self.close()
        else:
            self.abort()


__all__ = ["Descriptor"]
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
