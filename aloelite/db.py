# ./aloelite/db.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
Connection + template scaffolding, and the transaction boundary.

This is the substrate the entire flat function layer is written in terms of.
Two responsibilities:

  1. Own ONE database connection per Fs handle (the connection-owning model;
     ACC-1 "access is never ambient"). No pool — a reference oracle wants the
     single-writer reality to be simply true, not worked around.

  2. Execute the named SQL templates from sql-templates.yaml with named binds,
     and provide the two primitives the templates can't express alone:
       * create_monotonic     — host-mints a monotonic id (D-1/D-2) and passes
         it into the create template as :id; tracks the volume high-water
         mark for flush at commit.
       * txn                  — the transaction context manager that makes the
         interface's `atomic` annotations real (autocommit off; commit on
         success, rollback on any exception).

Templates are loaded once and addressed as "group.name" (e.g.
"resolution.resolve_segment").
"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from pathlib import Path as _FsPath
from typing import Any, Iterator, Mapping

import yaml

from .backends import Backend, backend_for
from .crypto import Cipher, IdentityCipher
from .ids import MonotonicMint, stateless_uuid7

# Template groups that contain executable `sql` entries (host_only / meta are not).
_SQL_GROUPS = ("resolution", "mutation", "validation", "recursive", "maintenance")


# Schema era a backend stamps into the database (SQLite: PRAGMA
# user_version). Files stamped with an OLDER era
# (or 0, the pre-era default) get their derived objects -- views and triggers,
# which hold no data -- dropped and re-created from the current schema on open,
# so their definitions belong to the installed aloelite, not to whatever
# version happened to create the file (the `IF NOT EXISTS` fossilization that
# shipped 'subsec' triggers to hosts that couldn't run them). Files stamped
# with a NEWER era are refused with a clear error instead of being half-read.
# Bump this whenever schema.sql changes any view, trigger, or table.
#
# Era 2 (the 0.4 break-once migration): host-minted ids (D-1/D-2), ownership/
# time columns and per-placement names, PI-1 narrowed to containers, NODE-2
# widened, mount policy columns, xattrs, and TIMESTAMPS IN NANOSECONDS.
# Table-shape changes beyond the derived-object refresh live in _MIGRATIONS
# (aloelite/backends/sqlite.py): each entry upgrades a file FROM era-1 (one
# below its key) and runs before the executescript that rebuilds the derived
# objects. Steps must be
# crash-idempotent -- a failure between migration and stamp reruns them.
#
# Era 4: two volume columns (retention_keep, the CV-6r1 default policy, and
# retention_on_delete) and the views that read them (effective_retention,
# retained_version, purgeable_node).
#
# Era 5: delta manifests (CV-4r1). A version's content_version rows are only
# the positions it changed; content_commit records each committed version's
# size and chunk count; streams stage above STAGING_BASE. Manifests written by
# earlier eras are full and read correctly as they stand.
#
# Era 6: the key record's second copy and its guards (volume_key, key_event,
# volume_guard_id, volume_guard_key). No table changes shape, so there is no
# migration step; the bump is what keeps an older build, which would write a
# key record without its copy, from opening the file.
SCHEMA_ERA = 6


class Templates:
    """Parsed sql-templates.yaml: name -> SQL string, addressed as 'group.name'."""

    def __init__(self, by_name: dict[str, str], version: int) -> None:
        self._by_name = by_name
        self.version = version

    @classmethod
    def load(cls, path: str | _FsPath, dialect: str = "sqlite") -> "Templates":
        """`sql` is the statement every backend runs. A template that some
        backend cannot run as written carries that backend's own statement
        under `dialects: {<backend name>: ...}`, which wins for it."""
        spec = yaml.safe_load(_FsPath(path).read_text())
        by_name: dict[str, str] = {}
        for group in _SQL_GROUPS:
            for name, entry in (spec.get(group) or {}).items():
                own = (entry.get("dialects") or {}).get(dialect)
                by_name[f"{group}.{name}"] = entry["sql"] if own is None else own
        return cls(by_name, version=spec["meta"]["version"])

    def sql(self, name: str) -> str:
        try:
            return self._by_name[name]
        except KeyError:
            raise KeyError(f"no SQL template named {name!r}") from None

    def __contains__(self, name: str) -> bool:
        return name in self._by_name


class Db:
    """Owns one connection and runs templates against it."""

    def __init__(
        self, conn: Any, templates: Templates, backend: Backend | None = None
    ) -> None:
        self._conn = conn
        self._t = templates
        self._backend = backend if backend is not None else backend_for("")
        # The active at-rest cipher for the mounted session. Identity (no-op) by
        # default, so an unencrypted volume runs the same path and the whole
        # conformance suite is unaffected. mount() installs a ChunkCipher when a
        # PIN unlocks an encrypted volume; unmount() restores the identity.
        self.cipher: Cipher = IdentityCipher()
        # Per-mount session material (runtime-only): the token handed to the
        # user, the mount nonce, and the memory-only sealed mount secret. Never
        # persisted beyond N_m (which is on the mount row). None when no
        # encrypted session is active.
        self.active_session: dict[str, Any] | None = None
        # Per-volume monotonic id mints (D-2): in-memory only, fenced from the
        # volume's high-water mark on first use, flushed back per write txn.
        self._mints: dict[str, MonotonicMint] = {}
        self._pending_wm: dict[str, tuple[int, int]] = {}
        self._backend.configure(conn)

    # -- connection lifecycle ------------------------------------------------
    @classmethod
    def open(
        cls,
        db_ref: str | _FsPath,
        templates_path: str | _FsPath,
        *,
        schema_path: str | _FsPath | None = None,
        check_same_thread: bool = True,
    ) -> "Db":
        backend = backend_for(db_ref)
        conn = backend.connect(str(db_ref), check_same_thread=check_same_thread)
        try:
            backend.check_capabilities(conn)
            db = cls(conn, Templates.load(templates_path, backend.name), backend)
            if schema_path is not None:
                backend.install_schema(
                    conn, _FsPath(schema_path).read_text(), SCHEMA_ERA
                )
        except BaseException:
            conn.close()
            raise
        return db

    def close(self) -> None:
        if self._pending_wm and not self._backend.in_transaction(self._conn):
            try:
                self._flush_watermarks()
            except self._backend.Error:
                pass  # detach fence still bounds the next session (D-2)
        self._conn.close()

    # -- raw template execution ---------------------------------------------
    def run(self, template: str, params: Mapping[str, Any] | None = None) -> Any:
        """Execute a named template, returning the cursor (for SELECTs)."""
        return self._backend.execute(
            self._conn, self._t.sql(template), dict(params or {})
        )

    def one(self, template: str, params: Mapping[str, Any] | None = None) -> Any | None:
        return self.run(template, params).fetchone()

    def all(self, template: str, params: Mapping[str, Any] | None = None) -> list[Any]:
        return self.run(template, params).fetchall()

    def scalar(self, template: str, params: Mapping[str, Any] | None = None) -> Any:
        row = self.one(template, params)
        return None if row is None else row[0]

    def rowcount(self, template: str, params: Mapping[str, Any] | None = None) -> int:
        return self.run(template, params).rowcount

    # -- id generation -------------------------------------------------------
    #
    # Host-minted (doc/DECISIONS.md D-1/D-2). The caller always holds the id
    # before the INSERT, so there is no read-back and no single-owning-
    # connection requirement.
    #
    #   * node / edge ids come from a per-volume MonotonicMint, fenced at
    #     first use by the volume's stored (wm_ts, wm_seq) high-water mark so
    #     a new session can never mint at or below anything the volume has
    #     recorded — clock regression and failover skew included.
    #   * volume / mount / lock ids are stateless uuid7s (no ordering promise).
    #
    # The high-water mark is written back inside the same transaction as the
    # creates it covers (one monotonic UPDATE per write txn, not per id), so
    # a rollback loses the advance together with the rows and the stored mark
    # exactly covers committed ids. A shared-backend port may batch the
    # advance more loosely; D-2's contract only requires the attach fence.

    def gen_id(self) -> str:
        """A fresh stateless uuid7 (for volume/mount/lock ids)."""
        return stateless_uuid7()

    def _mint_for(self, volume: str) -> MonotonicMint:
        mint = self._mints.get(volume)
        if mint is None:
            mint = self._mints[volume] = MonotonicMint()
            row = self._backend.execute(
                self._conn,
                "SELECT wm_ts, wm_seq FROM volume WHERE volume_id = :volume",
                {"volume": volume},
            ).fetchone()
            if row is not None:
                mint.fence(row["wm_ts"], row["wm_seq"])
        return mint

    def forget_volume(self, volume: str) -> None:
        """Drop this connection's id mint for a volume that no longer exists
        (delete_volume). A mint is per volume and nothing else names it."""
        self._mints.pop(volume, None)
        self._pending_wm.pop(volume, None)

    def create_monotonic(self, insert_template: str, params: Mapping[str, Any]) -> str:
        """Create a node/edge with a host-minted monotonic id, passed to the
        template as :id. `params` must include 'volume' (which may be None on
        the import/recovery path — stateless mint, no watermark)."""
        volume = params.get("volume")
        if volume is None:
            new_id = stateless_uuid7()
        else:
            mint = self._mint_for(volume)
            new_id = mint.mint()
            self._pending_wm[volume] = (mint.ts, mint.seq)
        self.run(insert_template, {**params, "id": new_id})
        if not self._backend.in_transaction(self._conn):
            self._flush_watermarks()
        return new_id

    def _flush_watermarks(self) -> None:
        """Advance each touched volume's high-water mark to the mint's state.
        Monotonic guard in the WHERE: concurrent sessions can interleave
        flushes in any order without ever moving a mark backwards."""
        for volume, (ts, seq) in self._pending_wm.items():
            self._backend.execute(
                self._conn,
                "UPDATE volume SET wm_ts = :ts, wm_seq = :seq "
                "WHERE volume_id = :volume "
                "AND (wm_ts < :ts OR (wm_ts = :ts AND wm_seq < :seq))",
                {"ts": ts, "seq": seq, "volume": volume},
            )
        self._pending_wm.clear()

    # -- transaction boundary -----------------------------------------------
    @contextmanager
    def txn(self) -> Iterator["Db"]:
        """Atomic boundary for an operation. Commit on success, rollback on any
        exception. Nesting is not supported here (operations are flat); a single
        with-block wraps one whole Mount API operation.

        How a backend takes its write lock, and what it does when the
        database ended the transaction itself, is the backend's to say.
        """
        self._backend.begin(self._conn)
        try:
            yield self
        except BaseException:
            # discard the advance with the rows it covered
            self._pending_wm.clear()
            self._backend.rollback(self._conn)
            raise
        else:
            self._flush_watermarks()
            self._backend.commit(self._conn)

    # -- escape hatch for the few host-only walks that need direct SQL -------
    @property
    def connection(self) -> Any:
        return self._conn

    @property
    def backend(self) -> Backend:
        """The storage backend, for its exception classes."""
        return self._backend

    def compact(self) -> None:
        """Return space a prune freed to the host (SQLite: VACUUM)."""
        self._backend.compact(self._conn)

    # -- content chunking primitives ----------------------------------------
    #
    # Shared by the function layer (operations.py) and the streaming descriptor
    # so both chunk/reassemble identically. These run within whatever txn the
    # caller has open: the atomic whole-file ops call them inside the op's single
    # transaction; the streaming descriptor calls stage_chunks inside its own
    # independent staging commit and then swaps the pointer in a separate txn
    # (CV-5 — no long-lived write txn for the stream).

    def chunk_size_of(self, volume: str) -> int:
        """The volume's fixed chunk size (CV-1), read from the volume row."""
        return self.scalar("resolution.read_chunk_size", {"volume": volume})

    def alloc_version(self, node: str) -> int:
        """The next per-content version to commit (CV-3): the committed pointer
        plus one, read under the entry's write lock. A writer stages only the
        positions it changes at this number (CV-4r1) and commits in the same
        transaction."""
        return self.scalar("mutation.next_version", {"node": node})

    def alloc_staging(self, node: str) -> int:
        """Where a streaming writer keeps its chunks until close: a number far
        above any commit, so rows left by a writer that died are never
        mistaken for content. promote_staged renumbers them at commit."""
        return self.scalar("mutation.staging_version", {"node": node})

    def stage_chunks(self, node: str, version: int, volume: str, data: bytes) -> int:
        """Split `data`, upsert each chunk into the immutable pool (dedup), and
        record a manifest row for every position of (node, version) -- a full
        write, so the version takes nothing from the one beneath it. Returns the total
        byte size. Does NOT advance the committed pointer — that is the separate
        swap (update_content). Uniform chunking: even a tiny file is one short
        chunk; an empty payload stages zero chunks.
        """
        size = len(data)
        for index, chunk in enumerate(split_chunks(data, self.chunk_size_of(volume))):
            ct, n_c, tag = self.cipher.encrypt_chunk(chunk)
            # Address over the CIPHERTEXT actually stored, so "same address <=>
            # same stored bytes" holds even across volumes keyed differently.
            # Convergent ct is deterministic within a volume (dedup preserved);
            # random mode and foreign keys produce distinct ct, hence distinct
            # addresses, so no cross-volume aliasing.
            ch = chunk_hash(ct)
            self.run(
                "mutation.upsert_chunk",
                {"hash": ch, "data": ct, "length": len(chunk), "n_c": n_c, "tag": tag},
            )
            self.run(
                "mutation.insert_chunk_ref",
                {"node": node, "version": version, "index": index, "hash": ch},
            )
        return size

    def stage_chunk(self, node: str, version: int, index: int, data: bytes) -> None:
        """Stage ONE chunk + its single ordered manifest ref, in the caller's
        txn. The streaming writer commits each chunk in its own short
        transaction (upsert + ref together, so a committed chunk always has a
        committed reference — no window where a pool row exists unreferenced),
        keeping resident memory and the WAL bounded to ~one chunk regardless of
        file size.
        """
        ct, n_c, tag = self.cipher.encrypt_chunk(data)
        # Address over the ciphertext actually stored (see stage_chunks).
        ch = chunk_hash(ct)
        self.run(
            "mutation.upsert_chunk",
            {"hash": ch, "data": ct, "length": len(data), "n_c": n_c, "tag": tag},
        )
        self.run(
            "mutation.insert_chunk_ref",
            {"node": node, "version": version, "index": index, "hash": ch},
        )

    def read_content_meta(self, node: str) -> tuple[int, int] | None:
        """(committed version, materialized size) for an entry, or None if it
        has no content row. The streaming reader needs the size up front to do
        END-relative seeks and to bound ranged reads."""
        row = self.one("resolution.get_content_meta", {"node": node})
        if row is None:
            return None
        return row["version"], row["size"]

    def read_chunk_range(
        self, node: str, version: int, lo: int, hi: int
    ) -> list[tuple[int, bytes]]:
        """The chunks of `version` whose chunk_index is in [lo, hi], in order.
        The streaming reader fetches only the chunks covering a requested byte
        range instead of reassembling the whole file."""
        rows = self.all(
            "resolution.read_chunks_range",
            {"node": node, "version": version, "lo": lo, "hi": hi},
        )
        return [
            (
                r["chunk_index"],
                self.cipher.decrypt_chunk(r["data"], r["N_c"], r["enc_tag"]),
            )
            for r in rows
        ]

    def read_content_bytes(self, node: str) -> bytes:
        """Reassemble an entry's current bytes from its committed version's
        ordered chunk manifest. Empty (no content row or zero chunks) => b''."""
        meta = self.one("resolution.get_content_meta", {"node": node})
        if meta is None:
            return b""
        rows = self.all(
            "resolution.read_chunks", {"node": node, "version": meta["version"]}
        )
        return b"".join(
            self.cipher.decrypt_chunk(r["data"], r["N_c"], r["enc_tag"]) for r in rows
        )


# ---------------------------------------------------------------------------
# Pure chunking helpers (no connection): content addressing folds the byte
# length into the hash (CV-2) so a short final/small chunk can never collide
# with a full chunk sharing leading bytes. chunk_size is therefore effectively a
# MAX size; uniform chunking stores a small file as one short chunk.
# ---------------------------------------------------------------------------
def chunk_hash(data: bytes) -> str:
    h = hashlib.sha256()
    h.update(len(data).to_bytes(8, "big"))
    h.update(data)
    return h.hexdigest()


def split_chunks(data: bytes, chunk_size: int) -> list[bytes]:
    if not data:
        return []
    return [data[i : i + chunk_size] for i in range(0, len(data), chunk_size)]


__all__ = ["Templates", "Db", "chunk_hash", "split_chunks"]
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
