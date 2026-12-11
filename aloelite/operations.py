# ./aloelite/operations.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
The flat Mount API function layer — the FFI surface.

Every operation is a module-level function over a Db (the current, transient
connection), a MountId (the durable identity that brokers access), and plain
values; it returns a Pydantic model or raises an FsError. No object state, no
ergonomic sugar — that lives in aloelite.py on top of this. One transaction per
action (Db.txn); each mutating op is atomic on its own.

The other three implementations mirror this file function-for-function, and the
conformance suite drives it. The two pieces with genuine host logic — path
resolution (resolve.py) and the copy/pack/unpack subtree walk (here) — are the
parts most worth pinning in conformance.

MsgPack pack format is a CROSS-IMPLEMENTATION CONTRACT (see pack.py): all four
implementations must read and write it identically or a subtree packed on one
platform won't unpack on another.
"""

from __future__ import annotations

import json
import os
import socket
import time
from collections.abc import Mapping
from typing import Any

from . import crypto, keyrecord
from . import pack as packfmt
from .db import Db, split_chunks
from .descriptor import Descriptor
from .errors import (
    AlreadyExists,
    BadKey,
    Corrupt,
    EncryptionRequired,
    LockHeld,
    LockInvalid,
    MountConflict,
    MountInvalid,
    NotAContainer,
    NotAnEntry,
    NotEmpty,
    NotFound,
    ReadOnlyMount,
    Unsupported,
    VolumeMismatch,
    WouldCycle,
)
from .models import (
    Anomaly,
    ContentPruneReport,
    DirEntry,
    KeyEvent,
    LockInfo,
    MountInfo,
    NodeInfo,
    PruneReport,
    VerifyReport,
    VolumeInfo,
)
from .resolve import resolve, resolve_parent, split_path
from .types import (
    FdId,
    LockId,
    MountId,
    NodeId,
    NodeType,
    VolumeId,
    WriteMode,
)


def _now_ns() -> int:
    return time.time_ns()


# ---------------------------------------------------------------------------
# depth: the key record (schema.sql, volume_key and key_event)
# ---------------------------------------------------------------------------
def _actor() -> str:
    """Who is writing a key record, for key_event: engine, host, process."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        release = version("aloelite")
    except PackageNotFoundError:
        release = "unknown"
    host = socket.gethostname().replace(" ", "_") or "-"
    return f"python/{release} host={host} pid={os.getpid()}"


def _blob(value: Any) -> bytes | None:
    return None if value is None else bytes(value)


def _volume_crypto(db: Db, volume: VolumeId) -> Mapping[str, Any]:
    crow = db.one("resolution.get_volume_crypto", {"volume": volume})
    if crow is None or crow["root_node_id"] is None:
        raise NotFound("volume or its root not found", volume=volume)
    return crow


def _key_records(
    crow: Mapping[str, Any],
) -> tuple[keyrecord.KeyRecord, keyrecord.KeyRecord | None, bytes | None]:
    """(the volume row's record, its volume_key copy, the copy's checksum)."""
    primary = keyrecord.KeyRecord(
        volume_id=str(crow["volume_id"]),
        root_node_id=str(crow["root_node_id"]),
        enc_mode=crow["enc_mode"],
        wrapped_key=_blob(crow["wrapped_key"]),
        wrap_nonce=_blob(crow["wrap_nonce"]),
    )
    digest = _blob(crow["copy_digest"])
    if digest is None:
        return primary, None, None
    copy = keyrecord.KeyRecord(
        volume_id=str(crow["volume_id"]),
        root_node_id=str(crow["copy_root_node_id"]),
        enc_mode=crow["copy_enc_mode"],
        wrapped_key=_blob(crow["copy_wrapped_key"]),
        wrap_nonce=_blob(crow["copy_wrap_nonce"]),
    )
    return primary, copy, digest


def _trusted_key_record(
    crow: Mapping[str, Any], volume: VolumeId
) -> tuple[keyrecord.KeyRecord | None, bool]:
    """The volume's key record, once the file agrees with itself about it:
    (record, has_copy), with record None for a plain volume. Corrupt when it
    does not, which is a different thing from a wrong PIN (bad_key) and must
    never be reported as one."""
    primary, copy, digest = _key_records(crow)
    reason = keyrecord.damage(primary, copy, digest)
    if reason is not None:
        raise Corrupt(f"key record damaged: {reason}", volume=volume)
    if primary.enc_mode == "none":
        return None, False
    return primary, copy is not None


def _unwrap(record: keyrecord.KeyRecord, pin: bytes) -> bytes | None:
    """K_v if `pin` opens `record`, else None."""
    h_v = crypto.volume_hash(record.volume_id, record.root_node_id)
    k_u = crypto.derive_unlock_key(pin, h_v)
    try:
        return crypto.unwrap_volume_key(k_u, record.wrapped_key, record.wrap_nonce)
    except Exception:
        return None


def _write_key_copy(db: Db, record: keyrecord.KeyRecord, op: str) -> None:
    """Write the record's copy and its key_event row. The caller writes the
    volume row AFTER this: volume_guard_key refuses any other order."""
    digest = record.digest
    db.rowcount("mutation.delete_volume_key", {"volume": record.volume_id})
    db.run(
        "mutation.insert_volume_key",
        {
            "volume": record.volume_id,
            "root": record.root_node_id,
            "enc_mode": record.enc_mode,
            "wrapped_key": record.wrapped_key,
            "wrap_nonce": record.wrap_nonce,
            "digest": digest,
        },
    )
    db.run(
        "mutation.insert_key_event",
        {
            "id": db.gen_id(),
            "volume": record.volume_id,
            "created_at": _now_ns(),
            "op": op,
            "actor": _actor(),
            "digest": digest,
        },
    )


def _require_pin(pin: bytes, what: str) -> None:
    """An empty PIN is what a spent pipe or an empty --pin-file reads as, and
    a volume sealed under it looks encrypted while anyone can open it."""
    if len(pin) == 0:
        raise ValueError(f"{what} is empty")


# ---------------------------------------------------------------------------
# Mount precondition — every operation starts here
# ---------------------------------------------------------------------------
class _Mount:
    __slots__ = ("id", "mount_point", "volume", "enc_mode")

    def __init__(
        self,
        id: MountId,
        mount_point: NodeId,
        volume: VolumeId,
        enc_mode: str = "none",
    ) -> None:
        self.id = id
        self.mount_point = mount_point
        self.volume = volume
        self.enc_mode = enc_mode


def _require_mount(db: Db, mount: MountId, *, write: bool = False) -> _Mount:
    """Resolve a mount to its anchor + volume, or raise MountInvalid.

    A mount is untrusted-until-validated (or revalidated-per-access): it may
    have been unmounted or expired (possibly from another connection), so this
    runs as the first step of every operation. (ACC-1/4/5.)

    It is also where the cipher is checked against the volume (ENC-3). The
    cipher lives on the CONNECTION while volumes live in the FILE, so the two
    can disagree: attaching to a mount installs no cipher, and mounting a
    second volume replaces the one already installed. Either way the mismatch
    used to pass silently — reads returned ciphertext as plaintext, and writes
    put plaintext into an encrypted volume. Refusing here makes that a closed
    error instead of a quiet loss of confidentiality, in both directions.
    """
    row = db.one("resolution.get_valid_mount", {"mount": mount})
    if row is None:
        raise MountInvalid(mount=mount)
    enc_mode = row["enc_mode"]
    encrypted = enc_mode != "none"
    if encrypted != db.cipher.encrypts:
        raise EncryptionRequired(
            f"volume is {enc_mode!r} but this connection has "
            f"{'no' if encrypted else 'an'} encryption key installed; "
            "mount the volume (with a PIN if it is encrypted) before operating "
            "on it",
            mount=mount,
            volume=row["volume_id"],
            enc_mode=enc_mode,
        )
    if write and row["access"] == "ro":
        raise ReadOnlyMount(mount=mount)
    return _Mount(
        mount, NodeId(row["mount_point"]), VolumeId(row["volume_id"]), enc_mode
    )


def _meta_to_json(metadata: dict[str, str] | None) -> str | None:
    """Host->SQL: a shallow {string:string} map serializes to a JSON string for
    jsonb() storage; None/empty stays NULL (NODE-6: NULL == empty map)."""
    if not metadata:
        return None
    return json.dumps(metadata, separators=(",", ":"), sort_keys=True)


def _new_node(
    db: Db,
    m: _Mount,
    *,
    type: NodeType,
    name: str,
    created_at: int | None = None,
    modified_at: int | None = None,
    metadata: dict[str, str] | None = None,
) -> NodeId:
    nid = db.create_monotonic(
        "mutation.create_node",
        {
            "type": type.value,
            "name": name,
            # host-supplied, never SQL-side now (see create_mount template
            # note); None only arrives from callers preserving a source value
            "created_at": created_at if created_at is not None else _now_ns(),
            "modified_at": modified_at,
            "volume": m.volume,
            "metadata": _meta_to_json(metadata),
        },
    )
    return NodeId(nid)


def _link(
    db: Db, m: _Mount, parent: NodeId, child: NodeId, name: str | None = None
) -> str:
    """Place `child` under `parent`. `name` is the D-5 placement-name
    override — non-None only for hardlinks minted under a different name;
    ordinary placements resolve through the node's own name."""
    return db.create_monotonic(
        "mutation.create_edge",
        {"from_id": parent, "to_id": child, "volume": m.volume, "name": name},
    )


def _put_initial_content(db: Db, m: _Mount, node: NodeId, data: bytes) -> None:
    """Establish an entry's content at birth via INSERTs (create_content +
    staged chunks). Used by create/pack/unpack — never bumps modified_at. Empty
    data => committed version 0 with zero chunks; non-empty => version 1 staged.
    """
    version = 1 if data else 0
    db.run(
        "mutation.create_content",
        {"node": node, "version": version, "size": len(data), "hash": None},
    )
    if data:
        db.stage_chunks(node, version, m.volume, data)


def _require_name(name: str) -> str:
    from .errors import Nameless

    if not name:
        raise Nameless()
    return name


# ===========================================================================
# Session / lifecycle
# ===========================================================================
def create_volume(
    db: Db,
    name: str | None = None,
    chunk_size: int = 1048576,
    pin: bytes | None = None,
    *,
    enc_mode: str = "convergent",
) -> VolumeInfo:
    """Create a volume and its root container, linked, in one transaction.

    chunk_size (CV-1) is fixed here and immutable thereafter; it defaults to
    1 MiB and is stored on the volume row, read back on every content write.

    If `pin` is given the volume is encrypted: a random volume key K_v is
    generated and sealed under K_u = Argon2id(pin, H_v) where
    H_v = SHA256(volume_id || root_node_id). The wrapped key + nonce land on the
    volume row; the PIN itself is never stored. `enc_mode` selects 'convergent'
    (default; dedup preserved) or 'random' (dedup sacrificed, zero equality
    leakage). Without a pin the volume is 'none' (unencrypted) and behaves
    exactly as before.
    """
    mode = enc_mode if pin is not None else "none"
    if pin is not None:
        _require_pin(pin, "the PIN")
    with db.txn():
        vid = db.gen_id()
        db.run(
            "mutation.create_volume",
            {
                "id": vid,
                "name": name,
                "created_at": _now_ns(),
                "chunk_size": chunk_size,
                "enc_mode": mode,
            },
        )
        # the root container is created with the volume so monotonic ids work
        root = db.create_monotonic(
            "mutation.create_node",
            {
                "type": "container",
                "name": "/",
                "created_at": _now_ns(),
                "modified_at": None,
                "volume": vid,
                "metadata": None,
            },
        )
        db.rowcount("mutation.link_root", {"volume": vid, "root": root})
        if pin is not None:
            # H_v needs the root id, so seal after link_root, still in this txn.
            h_v = crypto.volume_hash(vid, root)
            k_u = crypto.derive_unlock_key(pin, h_v)
            k_v = crypto.new_volume_key()
            wrapped, wrap_nonce = crypto.wrap_volume_key(k_u, k_v)
            _write_key_copy(
                db,
                keyrecord.KeyRecord(str(vid), str(root), mode, wrapped, wrap_nonce),
                "create",
            )
            db.rowcount(
                "mutation.update_volume_crypto",
                {
                    "volume": vid,
                    "enc_mode": mode,
                    "wrapped_key": wrapped,
                    "wrap_nonce": wrap_nonce,
                },
            )
    return VolumeInfo.from_row(db.one("resolution.get_volume", {"volume": vid}))


def change_pin(db: Db, volume: VolumeId, old_pin: bytes, new_pin: bytes) -> None:
    """Rotate an encrypted volume's PIN.

    Unwraps K_v with the old PIN's K_u, re-wraps it under the new PIN's K_u
    (fresh wrap nonce), and updates the volume row and its copy. The volume
    key, and therefore every chunk, address, and dedup relationship, is
    unchanged. Raises EncryptionRequired for an unencrypted volume, BadKey
    for a wrong old PIN, Corrupt for a damaged key record, ValueError for an
    empty new PIN. Live mounts are unaffected (they hold K_v, not K_u).
    """
    _require_pin(new_pin, "the new PIN")
    with db.txn():
        record, _ = _trusted_key_record(_volume_crypto(db, volume), volume)
        if record is None:
            raise EncryptionRequired("volume is not encrypted; no PIN to change")
        k_v = _unwrap(record, old_pin)
        if k_v is None:
            raise BadKey("old pin did not unlock the volume", volume=volume)
        h_v = crypto.volume_hash(record.volume_id, record.root_node_id)
        k_u_new = crypto.derive_unlock_key(new_pin, h_v)
        wrapped, wrap_nonce = crypto.wrap_volume_key(k_u_new, k_v)
        _write_key_copy(
            db,
            record._replace(wrapped_key=wrapped, wrap_nonce=wrap_nonce),
            "change_pin",
        )
        db.rowcount(
            "mutation.update_volume_crypto",
            {
                "volume": volume,
                "enc_mode": record.enc_mode,
                "wrapped_key": wrapped,
                "wrap_nonce": wrap_nonce,
            },
        )


def export_key_record(db: Db, volume: VolumeId) -> bytes:
    """An encrypted volume's key record as a small document to keep away
    from the file (keyrecord.encode). It is useless without the PIN, and
    with the PIN it puts a lost or damaged key record back
    (restore_key_record). EncryptionRequired for a plain volume, Corrupt
    when the record in the file is already damaged: a backup of that would
    restore nothing."""
    with db.txn():
        record, _ = _trusted_key_record(_volume_crypto(db, volume), volume)
    if record is None:
        raise EncryptionRequired("volume is not encrypted; it has no key record")
    return keyrecord.encode(record)


def restore_key_record(
    db: Db, volume: VolumeId, pin: bytes, record: bytes | None = None
) -> None:
    """Put a volume's key record back, on the volume row and its copy.

    With `record` (an export_key_record document) that record is the
    candidate; without, the candidates are the two the file holds, the
    copy's and the volume row's, whichever matches the stored checksum
    first. The PIN is the judge: the first candidate it opens is written to
    both places, and nothing is written when it opens none (BadKey). So a
    wrong file, a wrong PIN or an export of another volume can never replace
    a record that works.

    Restoring an export made before a change_pin brings that older PIN
    back; the volume key is the same either way. ValueError for a document
    that is not a whole export of this volume, Corrupt when the file holds
    nothing to restore from or the record names a root that is not there.
    """
    with db.txn():
        crow = _volume_crypto(db, volume)
        if record is not None:
            given = keyrecord.decode(record)
            if given.volume_id != str(crow["volume_id"]):
                raise ValueError(
                    f"this key export is of volume {given.volume_id}, not {volume}"
                )
            candidates = [given]
        else:
            # The PIN does not vouch for enc_mode (it is not part of the
            # seal), so the checksum goes first: a candidate it matches is
            # tried before one it does not, and the copy before the row.
            primary, copy, digest = _key_records(crow)
            candidates = sorted(
                (c for c in (copy, primary) if c and c.well_formed),
                key=lambda c: c.digest != digest,
            )
            if not candidates:
                raise Corrupt(
                    "the file holds no whole key record to restore from; "
                    "pass a key export",
                    volume=volume,
                )
        chosen = next((c for c in candidates if _unwrap(c, pin) is not None), None)
        if chosen is None:
            raise BadKey("pin did not unlock the key record", volume=volume)
        try:
            _write_key_copy(db, chosen, "restore")
            db.rowcount(
                "mutation.restore_volume_crypto",
                {
                    "volume": volume,
                    "root": chosen.root_node_id,
                    "enc_mode": chosen.enc_mode,
                    "wrapped_key": chosen.wrapped_key,
                    "wrap_nonce": chosen.wrap_nonce,
                },
            )
        except db.backend.IntegrityError as exc:
            raise Corrupt(
                "the key record names a root this file does not hold",
                volume=volume,
            ) from exc


def list_key_events(db: Db, volume: VolumeId) -> list[KeyEvent]:
    """Every write of the volume's key record, oldest first: its creation,
    each change_pin, its adoption (the first mount of a volume encrypted
    before the file kept copies) and each restore. Empty for a plain volume
    and for one that does not exist."""
    return [
        KeyEvent.from_row(r)
        for r in db.all("resolution.list_key_events", {"volume": volume})
    ]


def list_volumes(db: Db) -> list[VolumeInfo]:
    return [VolumeInfo.from_row(r) for r in db.all("resolution.list_volumes")]


def set_default_retention(db: Db, volume: VolumeId, keep: int | None) -> None:
    """Set the volume's default content-retention policy (CV-6r1): keep the
    last `keep` versions of every entry that has no policy of its own, the
    committed one counted first. None clears the default, and such entries
    keep every version again. An entry's own set_retention always wins.
    Like every retention setting it changes nothing until the next
    prune_content."""
    if keep is not None and keep < 1:
        raise ValueError("keep must be at least 1, or None for no default")
    with db.txn():
        if not db.rowcount(
            "mutation.set_volume_retention_keep", {"volume": volume, "keep": keep}
        ):
            raise NotFound("no such volume", volume=volume)


def set_retention_on_delete(db: Db, volume: VolumeId, keep: int) -> None:
    """Set what a prune keeps of a DELETED entry (one with no active
    placement left): -1 everything, 0 nothing, N its last N versions. The
    default, 1, keeps the bytes it had when it was deleted. With 0 the next
    prune removes the node itself, so nothing of it is recoverable; remove
    still destroys nothing by itself, and purge is the immediate form."""
    if keep < -1:
        raise ValueError("keep must be -1 (everything), 0 (nothing) or a count")
    with db.txn():
        if not db.rowcount(
            "mutation.set_volume_retention_on_delete", {"volume": volume, "keep": keep}
        ):
            raise NotFound("no such volume", volume=volume)


def delete_volume(db: Db, volume: VolumeId, *, force: bool = False) -> None:
    """Destroy a volume and everything in it, in one transaction: its nodes,
    placements, content, mounts and locks, then the volume row with its
    wrapped key, then the pool chunks nothing else references. Other volumes
    of the file are untouched, and a chunk one of them also holds stays.

    A valid mount on the volume refuses with MountConflict, because something
    may still be using it; `force` deletes anyway, and such a mount is then
    MountInvalid at its next operation. No PIN is asked for (the volume
    settings ask for none either). There is no undo.

    Corrupt means a foreign key refused, which only a damaged file does: a
    placement or a mount of ANOTHER volume naming one of this volume's nodes.
    Nothing is changed then; health_check names the rows.
    """
    try:
        with db.txn():
            if db.one("resolution.get_volume", {"volume": volume}) is None:
                raise NotFound("no such volume", volume=volume)
            if not force:
                live = db.one("validation.check_volume_mounted", {"volume": volume})
                if live is not None:
                    raise MountConflict(
                        "the volume is mounted (unmount it, or pass force=True "
                        "to end its mounts with it)",
                        volume=volume,
                        conflicting_mount=live["mount_id"],
                    )
            ended = {
                row["mount_id"]
                for row in db.all(
                    "resolution.list_mounts", {"volume": volume, "include_unmounted": 1}
                )
            }
            db.rowcount("mutation.delete_volume_locks", {"volume": volume})
            db.rowcount("mutation.delete_volume_mounts", {"volume": volume})
            db.rowcount("mutation.delete_volume_edges", {"volume": volume})
            db.rowcount("mutation.unlink_root", {"volume": volume})
            db.rowcount("mutation.delete_volume_nodes", {"volume": volume})
            db.rowcount("mutation.delete_volume", {"volume": volume})
            db.rowcount("mutation.delete_volume_key", {"volume": volume})
            db.rowcount("mutation.delete_key_events", {"volume": volume})
            db.rowcount("maintenance.prune_content_chunks")
    except db.backend.IntegrityError as exc:
        raise Corrupt(
            "something outside the volume still references it; "
            "nothing was deleted (see health_check)",
            volume=volume,
        ) from exc
    db.forget_volume(volume)
    # the connection's cipher belonged to one of the mounts that just ended
    if db.active_session is not None and db.active_session.get("mount_id") in ended:
        db.active_session = None
        db.cipher = crypto.IdentityCipher()


def mount(
    db: Db,
    volume: VolumeId,
    at: str = "/",
    ttl_ms: int | None = None,
    pin: bytes | None = None,
    *,
    access: str = "rw",
    principal: str | None = None,
    allow_overlap: bool = False,
    holder: str | None = None,
) -> MountId:
    """Open a mount on a volume, anchored at `at` (relative to the
    volume root). Returns the durable MountId.

    For an encrypted volume a `pin` is required: it derives K_u, unwraps the
    volume key K_v, installs the chunk cipher on this connection for the life of
    the mount, and mints a per-mount token T plus a memory-only sealed mount
    secret (so subsequent re-attach within the process needs only T + N_m, not
    the PIN). The token is exposed via db.active_session['token'] (the wrapper
    surfaces it as Mount.token). A wrong PIN raises BadKey; a PIN on an
    unencrypted volume (or none on an encrypted one) raises EncryptionRequired;
    a key record the file itself contradicts raises Corrupt (keyrecord.damage).
    """
    with db.txn():
        crow = _volume_crypto(db, volume)
        # before anything is resolved through it: a damaged record is not a
        # wrong PIN, and a volume marked plain by damage must not be served
        record, has_copy = _trusted_key_record(crow, volume)
        root = NodeId(crow["root_node_id"])
        anchor = resolve(db, root, at).node  # mount point within the volume
        # D-4 admission policy: at most one rw mount per subtree by default.
        # This is authorization, not correctness -- ids are safe under
        # arbitrary overlap (D-1/D-2) and entry write locks arbitrate write
        # conflicts -- so overlap (admin over tenant subtrees, per-client
        # manager sessions) is a deliberate opt-in, not a workaround.
        if access == "rw" and not allow_overlap:
            clash = db.one(
                "validation.check_rw_overlap", {"volume": volume, "anchor": anchor}
            )
            if clash is not None:
                raise MountConflict(
                    "an rw mount already covers this subtree "
                    "(pass allow_overlap=True to mount anyway)",
                    volume=volume,
                    conflicting_mount=clash["mount_id"],
                )
        expires = _now_ns() + ttl_ms * 1_000_000 if ttl_ms is not None else None
        mid = db.gen_id()
        n_m = crypto.new_mount_nonce()
        db.run(
            "mutation.create_mount",
            {
                "id": mid,
                "volume": volume,
                "mount_point": anchor,
                "expires_at": expires,
                "created_at": _now_ns(),
                "n_m": n_m,
                "access": access,
                "principal": principal,
                "holder": holder,
            },
        )

        enc_mode = crow["enc_mode"]
        if record is None:
            if pin is not None:
                raise EncryptionRequired("volume is not encrypted but a pin was given")
            db.cipher = crypto.IdentityCipher()
            db.active_session = None
        else:
            if pin is None:
                raise EncryptionRequired("volume is encrypted; a pin is required")
            k_v = _unwrap(record, pin)
            if k_v is None:
                raise BadKey("pin did not unlock the volume", volume=volume)
            if not has_copy:
                # encrypted before the file kept copies: the PIN has just
                # shown this record is the good one
                _write_key_copy(db, record, "adopt")
            db.cipher = crypto.ChunkCipher(
                k_v, str(volume), convergent=(enc_mode == "convergent")
            )
            token = crypto.new_token()
            mount_secret, sess_nonce = crypto.seal_mount_secret(token, n_m, k_v)
            db.active_session = {
                "mount_id": mid,
                "token": token,
                "n_m": n_m,
                "mount_secret": mount_secret,
                "sess_nonce": sess_nonce,
                "enc_mode": enc_mode,
                "volume": str(volume),
            }
        # ACC-4: the row was 'new' while the mount was being built (anchor,
        # admission, unlock); it is 'active' once mount returns. Same
        # transaction, so a failed mount leaves no row in either state.
        db.rowcount("mutation.set_mount_state", {"mount": mid, "state": "active"})
    return MountId(mid)


def unmount(db: Db, mount: MountId) -> None:
    """Mark the mount invalid. Lock reclamation is deferred to prune (ACC-10).
    Tears down the session cipher: K_v and the sealed mount secret leave memory,
    so post-unmount operations fall back to the identity (unencrypted) cipher.
    """
    with db.txn():
        db.rowcount("mutation.set_mount_state", {"mount": mount, "state": "unmounted"})
    if db.active_session is not None and db.active_session.get("mount_id") == mount:
        db.active_session = None
        db.cipher = crypto.IdentityCipher()


def renew_mount(db: Db, mount: MountId, ttl_ms: int | None = None) -> MountInfo:
    with db.txn():
        _require_mount(db, mount)  # existence guard; raises NotFound
        expires = _now_ns() + ttl_ms * 1_000_000 if ttl_ms is not None else None
        db.rowcount("mutation.renew_mount", {"mount": mount, "expires_at": expires})
    return mount_info(db, mount)


def mount_info(db: Db, mount: MountId) -> MountInfo:
    row = db.one("resolution.get_mount", {"mount": mount})
    if row is None:
        raise NotFound(mount=mount)
    mount_path = _abs_path(db, NodeId(row["mount_point"]))
    return MountInfo.from_row(row, mount_path=mount_path)


def list_mounts(
    db: Db,
    volume: VolumeId | None = None,
    *,
    include_unmounted: bool = False,
) -> "builtins.list[MountInfo]":
    """List durable mounts (ACC-1a), optionally scoped to one volume.

    Connection-scoped like list_volumes — takes no MountId, because its whole
    purpose is to surface mounts before you hold a valid one. Reads the raw
    mount table (not valid_mount), so expired mounts appear; retired
    ('unmounted') rows are excluded unless include_unmounted. A mount whose
    mount point no longer resolves (removed/archived anchor, ACC-5) is
    returned with mount_path=None rather than aborting the listing.
    """
    out = []
    rows = db.all(
        "resolution.list_mounts",
        {"volume": volume, "include_unmounted": 1 if include_unmounted else 0},
    )
    for r in rows:
        try:
            mount_path = _abs_path(db, NodeId(r["mount_point"]))
        except (NotFound, Corrupt):
            mount_path = None
        out.append(MountInfo.from_row(r, mount_path=mount_path))
    return out


# ===========================================================================
# Path / ancestor helpers (host-side, over the path_of template)
# ===========================================================================
def _abs_path(db: Db, node: NodeId) -> str:
    """Volume-absolute path of a node (root = '/'). Used for mount_path."""
    return _build_path(db, node, stop_at=None)


def _build_path(db: Db, node: NodeId, stop_at: NodeId | None) -> str:
    rows = db.all("resolution.path_of", {"node": node})
    if not rows:
        raise NotFound(node=node)
    if not rows[-1]["is_root"]:
        if rows[-1]["parent_id"] is None:
            # the walk ran out of placements: the node, or an ancestor, was
            # removed. A node can outlive its last placement (an open file
            # after unlink), so this is not_found, as the spec says.
            raise NotFound("node has no active placement", node=node)
        # a parent that is not there, or the depth bound
        raise Corrupt("ancestor chain does not reach a volume root", node=node)
    names: list[str] = []
    reached = stop_at is None
    for r in rows:
        if stop_at is not None and r["node_id"] == stop_at:
            reached = True
            break
        if stop_at is None and r["is_root"]:
            break  # root is '/', don't include its name
        names.append(r["name"])
    if not reached:
        raise NotFound("node is not under the given anchor", node=node)
    names.reverse()
    return "/" + "/".join(names)


# ===========================================================================
# Read / resolution
# ===========================================================================
def stat(db: Db, mount: MountId, path: str) -> NodeInfo:
    m = _require_mount(db, mount)
    node = resolve(db, m.mount_point, path).node
    return stat_by_id(db, mount, node)


def stat_by_id(db: Db, mount: MountId, node: NodeId) -> NodeInfo:
    _require_mount(db, mount)
    row = db.one("resolution.get_node", {"node": node})
    if row is None:
        raise NotFound(node=node)
    return NodeInfo.from_row(row)


def exists(db: Db, mount: MountId, path: str) -> bool:
    m = _require_mount(db, mount)
    try:
        resolve(db, m.mount_point, path)
        return True
    except (NotFound, NotAContainer):
        # a missing segment, or descending through a non-container, both mean
        # the path does not resolve to anything.
        return False


def list(db: Db, mount: MountId, path: str = "/") -> "builtins.list[DirEntry]":
    m = _require_mount(db, mount)
    found = resolve(db, m.mount_point, path)
    if found.type is not NodeType.CONTAINER:
        raise NotAContainer(node=found.node)
    # Stamp the normalized listing path as each entry's fetch context.
    cwd = "/" + "/".join(split_path(path))
    return [
        DirEntry.from_row(r, current_directory=cwd)
        for r in db.all("resolution.list_children", {"container": found.node})
    ]


def read_all(db: Db, mount: MountId, path: str) -> bytes:
    m = _require_mount(db, mount)
    found = resolve(db, m.mount_point, path)
    if found.type is NodeType.CONTAINER:
        raise NotAnEntry(node=found.node)
    return db.read_content_bytes(found.node)


def path_of(db: Db, mount: MountId, node: NodeId) -> str:
    """Mount-relative path of a node ('/' = the mount point)."""
    m = _require_mount(db, mount)
    return _build_path(db, node, stop_at=m.mount_point)


# ===========================================================================
# Structural
# ===========================================================================
def create_container(
    db: Db,
    mount: MountId,
    path: str,
    *,
    uid: int | None = None,
    gid: int | None = None,
    mode: int | None = None,
) -> NodeId:
    """uid/gid/mode, when given, are recorded in the create's own transaction
    (NODE-4), so the node is never visible without its owner; None leaves the
    column NULL. The same three keywords on create_entry/create_special."""
    with db.txn():
        m = _require_mount(db, mount, write=True)
        parent, name = resolve_parent(db, m.mount_point, path)
        _require_name(name)
        node = _new_node(db, m, type=NodeType.CONTAINER, name=name)
        _stamp_owner(db, node, uid, gid, mode)
        _link(db, m, parent, node)
    return node


def _stamp_owner(
    db: Db, node: NodeId, uid: int | None, gid: int | None, mode: int | None
) -> None:
    """A create's ownership on the node it just made; nothing to write when
    no field is given."""
    if uid is None and gid is None and mode is None:
        return
    db.rowcount(
        "mutation.set_owner",
        {
            "node": node,
            "uid": uid,
            "gid": gid,
            "mode": mode & 0o7777 if mode is not None else None,
        },
    )


def _create_entry_internal(
    db: Db,
    mount: MountId,
    path: str,
    data: bytes | None = None,
    *,
    uid: int | None = None,
    gid: int | None = None,
    mode: int | None = None,
) -> NodeId:
    m = _require_mount(db, mount, write=True)
    parent, name = resolve_parent(db, m.mount_point, path)
    _require_name(name)
    node = _new_node(db, m, type=NodeType.ENTRY, name=name)
    _stamp_owner(db, node, uid, gid, mode)
    # Establish content at creation. Uniform chunking: empty => version 0 / zero
    # chunks; with data => version 1 staged. create_content + stage_chunks are
    # INSERTs, so they do NOT bump modified_at (a fresh file keeps
    # modified_at == created_at).
    _put_initial_content(db, m, node, data or b"")
    _link(db, m, parent, node)
    return node


def create_entry(
    db: Db,
    mount: MountId,
    path: str,
    data: bytes | None = None,
    *,
    uid: int | None = None,
    gid: int | None = None,
    mode: int | None = None,
) -> NodeId:
    with db.txn():
        return _create_entry_internal(
            db, mount, path, data, uid=uid, gid=gid, mode=mode
        )


def write_all(db: Db, mount: MountId, path: str, data: bytes) -> None:
    with db.txn():
        m = _require_mount(db, mount, write=True)
        found = resolve(db, m.mount_point, path)
        if found.type is NodeType.CONTAINER:
            raise NotAnEntry(node=found.node)
        if db.scalar(
            "validation.check_lock_held", {"node": found.node, "mount": mount}
        ):
            raise LockHeld(node=found.node)
        # Allocate the next version, stage its chunks, and swap the committed
        # pointer — all inside this single op transaction, so the whole replace
        # is atomic (IO-2r1). A new write produces NEW chunks/hashes and never
        # mutates a pooled chunk in place (CV-2).
        version = db.alloc_version(found.node)
        size = db.stage_chunks(found.node, version, m.volume, data)
        db.rowcount(
            "mutation.update_content",
            {"node": found.node, "version": version, "size": size, "hash": None},
        )


def append(db: Db, mount: MountId, path: str, data: bytes) -> int:
    """Atomically append `data` to an entry and return the new size.

    Bounded-memory and bounded-cost: the new version records only the chunks
    it changes (CV-4r1) -- the old partial final chunk and the new bytes, which
    are re-chunked and staged. Every full leading chunk is taken from the prior
    version with no row written for it. Each
    call is its own atomic commit (one new version, committed-pointer swap), which
    is what makes it safe to call repeatedly for append-mostly files (logs, mbox):
    every commit is immediately visible to readers and to /export, and a crash
    loses only the uncommitted in-flight batch, never prior commits.

    Cost per call is O(len(partial_tail) + len(data)) staging, whatever the
    size of the entry. Each call creates a new version; run prune_content (or
    set_retention keep=N) periodically on hot append files so the superseded
    tail chunks are reclaimed.
    """
    if not data:
        m = _require_mount(db, mount, write=True)
        found = resolve(db, m.mount_point, path)
        if found.type is NodeType.CONTAINER:
            raise NotAnEntry(node=found.node)
        meta = db.read_content_meta(found.node)
        return meta[1] if meta is not None else 0
    with db.txn():
        m = _require_mount(db, mount, write=True)
        found = resolve(db, m.mount_point, path)
        if found.type is NodeType.CONTAINER:
            raise NotAnEntry(node=found.node)
        if db.scalar(
            "validation.check_lock_held", {"node": found.node, "mount": mount}
        ):
            raise LockHeld(node=found.node)
        cs = db.chunk_size_of(m.volume)
        meta = db.read_content_meta(found.node)
        src_version, size = meta if meta is not None else (0, 0)
        new_version = db.alloc_version(found.node)
        full = size // cs
        partial = size % cs
        # rebuild from the old partial tail + new data, re-chunked from index `full`
        tail = b""
        if partial > 0:
            rows = db.read_chunk_range(found.node, src_version, full, full)
            tail = rows[0][1] if rows else b""
        index = full
        for chunk in split_chunks(tail + data, cs):
            db.stage_chunk(found.node, new_version, index, chunk)
            index += 1
        new_size = size + len(data)
        db.rowcount(
            "mutation.update_content",
            {
                "node": found.node,
                "version": new_version,
                "size": new_size,
                "hash": None,
            },
        )
    return new_size


def write_range(db: Db, mount: MountId, path: str, offset: int, data: bytes) -> int:
    """Atomically overwrite bytes [offset, offset+len(data)) of an entry,
    extending it (zero-filling any gap) when the range passes EOF. Returns
    the new size. The one-range case of write_ranges, which documents the
    chunk accounting.

    Each call is one atomic commit = one new content version. A caller with
    several ranges to land together (a FUSE flush) should pass them to
    write_ranges, which commits them as ONE version.
    """
    return write_ranges(db, mount, path, [(offset, data)])


def write_ranges(db: Db, mount: MountId, path: str, ranges) -> int:
    """Atomically overwrite several byte ranges of an entry as ONE new
    content version, as if write_range had been applied to each in order.
    Returns the new size.

    `ranges` is a sequence of (offset, data) pairs, or of {offset, data}
    mappings (the spec's shape). Later ranges win where they overlap. Empty
    data contributes nothing; with nothing to write the entry is untouched
    and its size is returned.

    Bounded cost: a chunk is rebuilt only if a range touches it, or if it
    lies between the prior EOF chunk and the new end (a short final chunk
    is rebuilt and a gap zero-fills). Every other chunk is left to the
    prior version: the new one writes no row for it (CV-4r1), so the cost
    does not depend on the size of the entry. Rebuilt chunks are read,
    patched and staged one at a time, so memory is one chunk plus the
    ranges themselves, however far apart they are. Chunk alignment is
    preserved (an overwrite never shifts bytes), which keeps the
    uniform-chunks-except-last invariant the ranged reader depends on.

    Hot random-write entries should still carry set_retention(keep=N) and
    see periodic prune_content (CV-6/CV-7) so superseded chunks are reclaimed.
    """
    pairs = _ranges(ranges)
    if not pairs:
        m = _require_mount(db, mount, write=True)
        found = resolve(db, m.mount_point, path)
        if found.type is NodeType.CONTAINER:
            raise NotAnEntry(node=found.node)
        meta = db.read_content_meta(found.node)
        return meta[1] if meta is not None else 0
    with db.txn():
        m = _require_mount(db, mount, write=True)
        found = resolve(db, m.mount_point, path)
        if found.type is NodeType.CONTAINER:
            raise NotAnEntry(node=found.node)
        if db.scalar(
            "validation.check_lock_held", {"node": found.node, "mount": mount}
        ):
            raise LockHeld(node=found.node)
        cs = db.chunk_size_of(m.volume)
        meta = db.read_content_meta(found.node)
        src_version, size = meta if meta is not None else (0, 0)
        new_size = max(size, max(off + len(d) for off, d in pairs))
        new_version = db.alloc_version(found.node)
        src_last = (size - 1) // cs if size > 0 else -1

        # depth: which chunks are rebuilt, as merged [lo, hi] index runs
        spans = [(off // cs, (off + len(d) - 1) // cs) for off, d in pairs]
        if new_size > size:
            # rebuild from the chunk holding the prior EOF to the new end
            spans.append((size // cs, (new_size - 1) // cs))
        rebuild = _merge_spans(spans)

        # depth: rebuild touched chunks one at a time
        for lo, hi in rebuild:
            for index in range(lo, hi + 1):
                start = index * cs
                length = min(cs, new_size - start)
                buf = bytearray(length)
                if index <= src_last:
                    rows = db.read_chunk_range(found.node, src_version, index, index)
                    if rows:
                        old = rows[0][1][:length]
                        buf[: len(old)] = old
                stop = start + length
                for off, d in pairs:
                    s, e = max(off, start), min(off + len(d), stop)
                    if s < e:
                        buf[s - start : e - start] = d[s - off : e - off]
                db.stage_chunk(found.node, new_version, index, bytes(buf))
        db.rowcount(
            "mutation.update_content",
            {
                "node": found.node,
                "version": new_version,
                "size": new_size,
                "hash": None,
            },
        )
    return new_size


def _ranges(ranges) -> list[tuple[int, bytes]]:
    """Normalise write_ranges input to non-empty (offset, bytes) pairs."""
    out = []
    for r in ranges:
        if isinstance(r, Mapping):
            off, data = r["offset"], r["data"]
        else:
            off, data = r
        if off < 0:
            raise ValueError("negative offset")
        if data:
            out.append((int(off), bytes(data)))
    return out


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sorted, merged chunk-index runs; touching runs fold into one."""
    out: list[tuple[int, int]] = []
    for lo, hi in sorted(spans):
        if out and lo <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], hi))
        else:
            out.append((lo, hi))
    return out


def truncate(db: Db, mount: MountId, path: str, size: int) -> None:
    """Atomically set an entry's size. Shrink trims the boundary chunk and
    writes nothing else (the new version's chunk count hides the rest); grow
    zero-fills, rebuilding only the prior short final chunk. One new version
    per call; no-op when the size is unchanged."""
    if size < 0:
        raise ValueError("negative size")
    with db.txn():
        m = _require_mount(db, mount, write=True)
        found = resolve(db, m.mount_point, path)
        if found.type is NodeType.CONTAINER:
            raise NotAnEntry(node=found.node)
        if db.scalar(
            "validation.check_lock_held", {"node": found.node, "mount": mount}
        ):
            raise LockHeld(node=found.node)
        cs = db.chunk_size_of(m.volume)
        meta = db.read_content_meta(found.node)
        src_version, cur = meta if meta is not None else (0, 0)
        if size == cur:
            return
        new_version = db.alloc_version(found.node)
        if size < cur:
            full = size // cs
            rem = size % cs
            if rem:
                rows = db.read_chunk_range(found.node, src_version, full, full)
                db.stage_chunk(found.node, new_version, full, rows[0][1][:rem])
        else:
            full = cur // cs
            tail = b""
            if cur % cs:
                rows = db.read_chunk_range(found.node, src_version, full, full)
                tail = rows[0][1] if rows else b""
            pad = tail + b"\x00" * (size - full * cs - len(tail))
            index = full
            for chunk in split_chunks(pad, cs):
                db.stage_chunk(found.node, new_version, index, chunk)
                index += 1
        db.rowcount(
            "mutation.update_content",
            {
                "node": found.node,
                "version": new_version,
                "size": size,
                "hash": None,
            },
        )


def set_mtime(db: Db, mount: MountId, node: NodeId, ts_ns: int) -> None:
    """Explicitly set a node's modified_at in ns (utimens; archive/rsync
    timestamp restoration). Id-addressed like stat_by_id."""
    with db.txn():
        _require_mount(db, mount, write=True)
        db.rowcount("mutation.set_modified_at", {"node": node, "ts": ts_ns})


def rename(
    db: Db, mount: MountId, path: str, name: str, *, replace: bool = False
) -> None:
    """Rename the placement the path walked (D-5). For a hardlinked node this
    renames only that directory entry; the node's own name follows along only
    while it has a single placement (the era-1-identical common case).

    replace=False keeps NODE-5: a name already taken gains a sibling, and the
    renamed node, being newer, is the visible one. replace=True is rename(2):
    whatever holds the name is detached in the same transaction (see
    _clear_target)."""
    with db.txn():
        m = _require_mount(db, mount, write=True)
        _require_name(name)
        parent, old_name = resolve_parent(db, m.mount_point, path)
        found = resolve(db, m.mount_point, path)
        node = found.node
        # ACC-11: renaming edits the directory entry, which IS a placement
        # change. Without this a same-directory rename walked past a lock that
        # move() honours -- and FUSE routes `mv a b` here and `mv a sub/b` to
        # move(), so one gesture was guarded and the other was not.
        if db.scalar("validation.check_lock_held", {"node": node, "mount": mount}):
            raise LockHeld(node=node)
        if replace and not _clear_target(db, mount, parent, name, node, found.type):
            return
        db.rowcount(
            "mutation.rename_placement",
            {"parent": parent, "node": node, "old_name": old_name, "name": name},
        )
        db.rowcount("mutation.rename_node_if_sole", {"node": node, "name": name})


def link(db: Db, mount: MountId, src: str, dst: str) -> None:
    """Hardlink (era 2 / D-5): place the node src resolves to under dst's
    parent as an additional active placement, named by dst's final segment.
    Containers are refused (PI-1 keeps the container graph a tree; POSIX
    forbids directory hardlinks for the same reason); an existing dst is
    refused with AlreadyExists (EEXIST)."""
    with db.txn():
        m = _require_mount(db, mount, write=True)
        found = resolve(db, m.mount_point, src)
        if found.type is NodeType.CONTAINER:
            raise NotAnEntry(node=found.node)
        # ACC-11: a hardlink adds a placement to the locked node and changes
        # its nlink. Milder than rename -- remove() is guarded, so a link can
        # never be used to carry the node away -- but it is the same class.
        if db.scalar(
            "validation.check_lock_held", {"node": found.node, "mount": mount}
        ):
            raise LockHeld(node=found.node)
        parent, name = resolve_parent(db, m.mount_point, dst)
        _require_name(name)
        if db.one("resolution.resolve_segment", {"container": parent, "name": name}):
            raise AlreadyExists(f"{name!r} already exists at the link target")
        cur = db.one("resolution.get_node", {"node": found.node})
        override = name if cur is None or cur["name"] != name else None
        _link(db, m, parent, found.node, name=override)


def create_special(
    db: Db,
    mount: MountId,
    path: str,
    type: NodeType,
    data: bytes = b"",
    *,
    uid: int | None = None,
    gid: int | None = None,
    mode: int | None = None,
) -> NodeId:
    """Create a symlink/fifo/socket leaf (era 2 / D-3). `data` is the symlink
    target; fifo/socket carry an empty content row (the kernel owns their
    rendezvous semantics — the schema just records that they exist)."""
    if type in (NodeType.CONTAINER, NodeType.ENTRY):
        raise Unsupported(f"create_special is for special types, not {type.value}")
    with db.txn():
        m = _require_mount(db, mount, write=True)
        parent, name = resolve_parent(db, m.mount_point, path)
        _require_name(name)
        node = _new_node(db, m, type=type, name=name)
        _stamp_owner(db, node, uid, gid, mode)
        _put_initial_content(db, m, node, data)
        _link(db, m, parent, node)
    return node


def set_owner(
    db: Db,
    mount: MountId,
    path: str,
    *,
    uid: int | None = None,
    gid: int | None = None,
    mode: int | None = None,
) -> None:
    """chown/chmod (era 2): set any of uid/gid/mode; None leaves a field
    unchanged. Bumps ctime (via trigger), never modified_at."""
    with db.txn():
        m = _require_mount(db, mount, write=True)
        node = resolve(db, m.mount_point, path).node
        db.rowcount(
            "mutation.set_owner",
            {
                "node": node,
                "uid": uid,
                "gid": gid,
                "mode": mode & 0o7777 if mode is not None else None,
            },
        )


def set_atime(db: Db, mount: MountId, node: NodeId, ts_ns: int) -> None:
    """utimens' atime half; the only atime writer (noatime semantics)."""
    with db.txn():
        _require_mount(db, mount, write=True)
        db.rowcount("mutation.set_atime", {"node": node, "ts": ts_ns})


def set_xattr(db: Db, mount: MountId, path: str, name: str, value: bytes) -> None:
    with db.txn():
        m = _require_mount(db, mount, write=True)
        node = resolve(db, m.mount_point, path).node
        db.rowcount("mutation.xattr_set", {"node": node, "name": name, "value": value})


def get_xattr(db: Db, mount: MountId, path: str, name: str) -> bytes | None:
    """The attribute's bytes, or None if unset (host maps to ENODATA)."""
    m = _require_mount(db, mount)
    node = resolve(db, m.mount_point, path).node
    row = db.one("mutation.xattr_get", {"node": node, "name": name})
    return row["value"] if row is not None else None


def list_xattrs(db: Db, mount: MountId, path: str) -> "builtins.list[str]":
    m = _require_mount(db, mount)
    node = resolve(db, m.mount_point, path).node
    return [r["name"] for r in db.all("mutation.xattr_list", {"node": node})]


def remove_xattr(db: Db, mount: MountId, path: str, name: str) -> bool:
    """True if removed; False if the attribute did not exist (ENODATA)."""
    with db.txn():
        m = _require_mount(db, mount, write=True)
        node = resolve(db, m.mount_point, path).node
        return bool(db.rowcount("mutation.xattr_remove", {"node": node, "name": name}))


def set_metadata(db: Db, mount: MountId, path: str, metadata: dict[str, str]) -> None:
    """Replace a node's metadata map wholesale (NODE-6). Applies to containers
    and entries alike. Does NOT bump modified_at (metadata is annotation, not
    content). Pass {} to clear.
    """
    with db.txn():
        m = _require_mount(db, mount, write=True)
        node = resolve(db, m.mount_point, path).node
        if db.scalar("validation.check_lock_held", {"node": node, "mount": mount}):
            raise LockHeld(node=node)
        db.rowcount(
            "mutation.set_metadata",
            {"node": node, "metadata": _meta_to_json(metadata)},
        )


def move(db: Db, mount: MountId, src: str, dst: str, *, replace: bool = False) -> None:
    """Move src to dst. dst is the full destination path (its final segment is
    the new name); move = archive old edge + create new edge (+ rename if the
    final name differs).

    replace=False keeps NODE-5: an occupied dst gains a sibling. replace=True
    is rename(2): whatever holds dst is detached in the same transaction (see
    _clear_target).
    """
    with db.txn():
        m = _require_mount(db, mount, write=True)
        found = resolve(db, m.mount_point, src)
        node, ntype = found.node, found.type
        if db.scalar("validation.check_lock_held", {"node": node, "mount": mount}):
            raise LockHeld(node=node)
        src_parent, src_name = resolve_parent(db, m.mount_point, src)
        parent, new_name = resolve_parent(db, m.mount_point, dst)
        _require_name(new_name)
        if ntype is NodeType.CONTAINER:
            if db.scalar(
                "validation.check_cycle", {"moving": node, "new_parent": parent}
            ):
                raise WouldCycle(moving=node, new_parent=parent)
        if replace and not _clear_target(db, mount, parent, new_name, node, ntype):
            return
        # archive THE placement the src path walked (D-5): with hardlinks a
        # node can hold several, and rename(2) moves one directory entry
        moved = db.rowcount(
            "mutation.archive_placement",
            {"parent": src_parent, "node": node, "name": src_name},
        )
        if not moved:
            raise NotFound("node has no active placement to move", node=node)
        cur = db.one("resolution.get_node", {"node": node})
        renamed = cur is not None and cur["name"] != new_name
        _link(db, m, parent, node, name=new_name if renamed else None)
        if renamed:
            # keep the common (sole-placement) case era-1-identical: the
            # node's own name follows the move; hardlinked nodes keep theirs
            db.rowcount(
                "mutation.rename_node_if_sole", {"node": node, "name": new_name}
            )


# depth: replace for rename and move
def _clear_target(
    db: Db,
    mount: MountId,
    parent: NodeId,
    name: str,
    node: NodeId,
    ntype: NodeType,
) -> bool:
    """Detach every active placement named `name` under `parent`, so the node
    being renamed or moved there is the only one (rename(2) replace). Runs
    inside the caller's transaction. Returns False when the name already
    leads to `node` itself: rename(2) then does nothing, and so does the
    caller.

    The visible holder (NODE-5's winner) is held to rename(2)'s rules: a
    container replaces only an empty container (not_a_container over an
    entry, not_empty over a full one), and an entry replaces only an entry
    (not_an_entry over a container). Hidden siblings under the name were not
    reachable by path before and are detached with it, so the name ends with
    one placement. Each is refused if another mount holds a lock on it
    (ACC-11, as remove). A detached placement is retained like any other
    removal (PI-7); retention_on_delete decides what the next prune keeps."""
    visible = True
    while True:
        row = db.one("resolution.resolve_segment", {"container": parent, "name": name})
        if row is None:
            return True
        target = NodeId(row["node_id"])
        if target == node:
            return False
        if db.scalar("validation.check_lock_held", {"node": target, "mount": mount}):
            raise LockHeld(node=target)
        if visible:
            ttype = NodeType(row["type"])
            moving_container = ntype is NodeType.CONTAINER
            target_container = ttype is NodeType.CONTAINER
            if moving_container and not target_container:
                raise NotAContainer(node=target)
            if target_container and not moving_container:
                raise NotAnEntry(node=target)
            if target_container and db.scalar(
                "validation.check_empty", {"container": target}
            ):
                raise NotEmpty(node=target)
            visible = False
        db.rowcount(
            "mutation.archive_placement",
            {"parent": parent, "node": target, "name": name},
        )


def remove(db: Db, mount: MountId, path: str) -> None:
    """Detach a leaf or empty container (archive its active edge). Refuses a
    non-empty container with NotEmpty (use remove_recursive)."""
    with db.txn():
        m = _require_mount(db, mount, write=True)
        found = resolve(db, m.mount_point, path)
        if db.scalar(
            "validation.check_lock_held", {"node": found.node, "mount": mount}
        ):
            raise LockHeld(node=found.node)
        if found.type is NodeType.CONTAINER:
            if db.scalar("validation.check_empty", {"container": found.node}):
                raise NotEmpty(node=found.node)
        # archive THE placement the path walked (D-5): unlink(2) on a
        # hardlinked node removes one directory entry; the node survives,
        # reachable through its other placements, until none remain
        parent, name = resolve_parent(db, m.mount_point, path)
        removed = db.rowcount(
            "mutation.archive_placement",
            {"parent": parent, "node": found.node, "name": name},
        )
        if not removed:
            raise NotFound("node has no active placement", node=found.node)


def purge(db: Db, mount: MountId, path: str) -> None:
    """remove, then destroy: the node and all of its content are gone when
    this returns, whatever retention_on_delete says. Takes what remove takes
    and refuses what it refuses (a lock held elsewhere, a non-empty
    container). A node still reachable through another placement (a
    hardlink) only loses this one, exactly as with remove: there is still a
    file. Pool chunks are reclaimed by the next prune_content (CV-7)."""
    with db.txn():
        m = _require_mount(db, mount, write=True)
        found = resolve(db, m.mount_point, path)
        if db.scalar(
            "validation.check_lock_held", {"node": found.node, "mount": mount}
        ):
            raise LockHeld(node=found.node)
        _refuse_occupied(db, found.node, found.type)
        parent, name = resolve_parent(db, m.mount_point, path)
        removed = db.rowcount(
            "mutation.archive_placement",
            {"parent": parent, "node": found.node, "name": name},
        )
        if not removed:
            raise NotFound("node has no active placement", node=found.node)
        if not db.scalar("validation.has_active_placement", {"node": found.node}):
            _destroy(db, found.node)


def purge_by_id(db: Db, mount: MountId, node: NodeId) -> None:
    """purge, naming the node itself: the way to destroy an entry that is
    already deleted and so has no path. On a node that is still placed it
    detaches every placement first. The node must belong to the mount's
    volume, and a volume root is refused."""
    with db.txn():
        m = _require_mount(db, mount, write=True)
        row = db.one("resolution.get_node", {"node": node})
        if row is None:
            raise NotFound(node=node)
        if row["volume_id"] != m.volume:
            raise VolumeMismatch(node=node)
        if any(v.root == node for v in list_volumes(db)):
            raise Unsupported("a volume root cannot be purged", node=node)
        if db.scalar("validation.check_lock_held", {"node": node, "mount": mount}):
            raise LockHeld(node=node)
        _refuse_occupied(db, node, NodeType(row["type"]))
        db.rowcount("mutation.archive_placements_of", {"node": node})
        _destroy(db, node)


def _refuse_occupied(db: Db, node: NodeId, type_: NodeType) -> None:
    if type_ is NodeType.CONTAINER:
        if db.scalar("validation.check_empty", {"container": node}):
            raise NotEmpty(node=node)


def _destroy(db: Db, node: NodeId) -> None:
    """Hard removal of a node with no active placement (inside the caller's
    transaction): its placement records, then the row; content cascades."""
    db.rowcount("mutation.purge_edges_of", {"node": node})
    db.rowcount("mutation.purge_node", {"node": node})


def remove_recursive(db: Db, mount: MountId, path: str) -> None:
    """Archive a whole active subtree in one statement (set-based)."""
    with db.txn():
        m = _require_mount(db, mount, write=True)
        node = resolve(db, m.mount_point, path).node
        # Checked over the WHOLE subtree, not just the root: this destroys
        # every member, so a lock anywhere below is a lock on something this
        # statement would archive. Naming the offender matters -- "something
        # in this tree is locked" is not actionable on a deep tree.
        locked = db.one(
            "validation.check_lock_held_subtree", {"root": node, "mount": mount}
        )
        if locked is not None:
            raise LockHeld(node=NodeId(locked["node_id"]))
        db.rowcount("recursive.archive_subtree", {"root": node})


# ---------------------------------------------------------------------------
# The shared copy/pack/unpack subtree walk
#
# enumerate_subtree gives rows TOP-DOWN in canonical order (depth, edge_id,
# node_id) over ACTIVE edges only. A parent always precedes its children, so a
# single forward pass threading an old->new id map suffices: a child attaches to
# the new id its parent already received. This walk order is a CONFORMANCE
# REQUIREMENT — all four implementations must walk it identically so new-id
# sequences (and future merkle hashes) match.
# ---------------------------------------------------------------------------
def copy(db: Db, mount: MountId, src: str, dst: str) -> NodeId:
    with db.txn():
        m = _require_mount(db, mount, write=True)
        src_node = resolve(db, m.mount_point, src).node
        dst_parent, dst_name = resolve_parent(db, m.mount_point, dst)
        _require_name(dst_name)
        rows = db.all("recursive.enumerate_subtree", {"root": src_node})
        idmap: dict[str, NodeId] = {}
        new_root: NodeId | None = None
        for r in rows:
            info = db.one("resolution.get_node", {"node": r["node_id"]})
            is_root = r["parent_id"] is None
            # The EFFECTIVE name at this placement (D-5). A hardlinked node is
            # enumerated once per placement and each may be named differently;
            # info["name"] is only the node's own default, so using it gave
            # every placement the same name and collapsed them under NODE-5.
            name = dst_name if is_root else r["name"]
            parent = dst_parent if is_root else idmap[r["parent_id"]]
            ntype = NodeType(info["type"])
            # get_node returns metadata as a JSON string; _new_node re-serializes
            # from a dict, so parse here (NULL => {}). OP-4r1: metadata preserved.
            src_meta = (
                json.loads(info["metadata"]) if info["metadata"] is not None else {}
            )
            new_id = _new_node(
                db,
                m,
                type=ntype,
                name=name,
                created_at=info["created_at"],  # OP-4: preserve
                modified_at=info["modified_at"],
                metadata=src_meta,
            )
            idmap[r["node_id"]] = new_id
            if ntype is not NodeType.CONTAINER:
                # Dedup-preserving copy: re-reference the source's committed
                # version's chunks (immutable, shared) rather than re-hashing.
                src_meta = db.one("resolution.get_content_meta", {"node": r["node_id"]})
                sv = src_meta["version"] if src_meta else 0
                ssize = src_meta["size"] if src_meta else 0
                db.run(
                    "mutation.create_content",
                    {"node": new_id, "version": sv, "size": ssize, "hash": None},
                )
                if sv > 0:
                    db.run(
                        "mutation.copy_chunk_refs",
                        {
                            "dst": new_id,
                            "dst_version": sv,
                            "src": r["node_id"],
                            "src_version": sv,
                        },
                    )
            _link(db, m, parent, new_id)
            if is_root:
                new_root = new_id
        if new_root is None:
            raise Corrupt("empty subtree enumeration", node=src_node)
    return new_root


# --- MsgPack pack format (CROSS-IMPLEMENTATION CONTRACT) --------------------
# The blob layout, its version gate and its byte rules live in pack.py next to
# the codec, pinned by conformance/vectors/pack-v1.json. What lives HERE is the
# walk that feeds the codec: enumerate_subtree in canonical order, one entry
# per placement, and the id remapping on the way back in.


def pack(db: Db, mount: MountId, path: str) -> NodeId:
    """Consolidate a container's subtree into a single packed entry that
    supersedes the original placement (OP-6)."""
    with db.txn():
        m = _require_mount(db, mount, write=True)
        found = resolve(db, m.mount_point, path)
        if found.type is not NodeType.CONTAINER:
            raise NotAContainer(node=found.node)
        node = found.node
        # ACC-11, transitively: pack archives the WHOLE subtree, which is what
        # remove_recursive does, so it takes remove_recursive's check. A lock
        # anywhere below is a lock on something this operation would archive.
        locked = db.one(
            "validation.check_lock_held_subtree", {"root": node, "mount": mount}
        )
        if locked is not None:
            raise LockHeld(node=NodeId(locked["node_id"]))
        placement = db.one("resolution.get_active_parent", {"node": node})
        if placement is None:
            raise NotFound("cannot pack a node with no active placement", node=node)
        parent = NodeId(placement["parent_id"])
        cont = db.one("resolution.get_node", {"node": node})
        pack_name = cont["name"]

        rows = db.all("recursive.enumerate_subtree", {"root": node})
        index: dict[str, int] = {}
        packed_nodes: list[dict[str, Any]] = []
        for r in rows:
            info = db.one("resolution.get_node", {"node": r["node_id"]})
            i = len(packed_nodes)
            index[r["node_id"]] = i
            entry: dict[str, Any] = {
                "p": -1 if r["parent_id"] is None else index[r["parent_id"]],
                "t": info["type"],
                # effective name at this placement, as for copy above
                "n": r["name"],
                "c": info["created_at"],
                "m": info["modified_at"],
            }
            # v2 (D-8): ownership and mode, only when set. FUSE stamps a mode
            # on every file it creates, so dropping these was the visible
            # loss of a pack/unpack cycle.
            for key, col in (("u", "uid"), ("g", "gid"), ("o", "mode")):
                if info[col] is not None:
                    entry[key] = info[col]
            # NODE-6: carry metadata when present (key "x"); omit for the common
            # empty case to keep the blob small. Stored in the pack as a map.
            meta = json.loads(info["metadata"]) if info["metadata"] is not None else {}
            if meta:
                entry["x"] = meta
            # v2: xattrs, in the template's name order (bytewise) so the blob
            # is canonical across implementations
            names = [
                x["name"] for x in db.all("mutation.xattr_list", {"node": r["node_id"]})
            ]
            if names:
                entry["xa"] = {
                    name: db.one(
                        "mutation.xattr_get", {"node": r["node_id"], "name": name}
                    )["value"]
                    for name in names
                }
            if info["type"] != NodeType.CONTAINER.value:
                cmeta = db.one("resolution.get_content_meta", {"node": r["node_id"]})
                if cmeta is not None and cmeta["retention_keep"] is not None:
                    entry["rk"] = cmeta["retention_keep"]  # v2
                entry["d"] = db.read_content_bytes(r["node_id"])
            packed_nodes.append(entry)

        blob = packfmt.encode(packed_nodes)
        # supersede: archive the original subtree, then place the packed entry.
        # The blob flows through the chunker like any payload (Option A), so the
        # blob-size ceiling disappears for free.
        db.rowcount("recursive.archive_subtree", {"root": node})
        packed = _new_node(db, m, type=NodeType.ENTRY, name=pack_name)
        _put_initial_content(db, m, packed, blob)
        _link(db, m, parent, packed)
    return packed


def unpack(db: Db, mount: MountId, path: str) -> None:
    """Restore a packed entry's subtree, superseding the packed entry (OP-7)."""
    with db.txn():
        m = _require_mount(db, mount, write=True)
        found = resolve(db, m.mount_point, path)
        if found.type is NodeType.CONTAINER:
            raise NotAnEntry(node=found.node)
        node = found.node
        # ACC-11: unpack archives the packed entry's placement, so the entry
        # stops existing at this path — the same change remove() makes, and
        # non-transitive because a packed entry is a single leaf.
        if db.scalar("validation.check_lock_held", {"node": node, "mount": mount}):
            raise LockHeld(node=node)
        blob = db.read_content_bytes(node)
        # The version gate lives in the codec (pack.decode): a newer blob is
        # unsupported, a malformed one corrupt, before a single node is read.
        nodes = packfmt.decode(blob, node=node)

        placement = db.one("resolution.get_active_parent", {"node": node})
        if placement is None:
            raise NotFound("packed entry has no active placement", node=node)
        parent = NodeId(placement["parent_id"])

        db.rowcount("mutation.archive_edge", {"edge": placement["edge_id"]})
        idmap: dict[int, NodeId] = {}
        for i, pn in enumerate(nodes):
            ntype = NodeType(pn["t"])
            target_parent = parent if pn["p"] == -1 else idmap[pn["p"]]
            # NODE-6: tolerant read — a blob written before metadata existed has
            # no "x" key, which restores as an empty map.
            new_id = _new_node(
                db,
                m,
                type=ntype,
                name=pn["n"],
                created_at=pn.get("c"),
                modified_at=pn.get("m"),
                metadata=pn.get("x"),
            )
            idmap[i] = new_id
            if ntype is not NodeType.CONTAINER:
                _put_initial_content(db, m, new_id, pn.get("d") or b"")
            _link(db, m, target_parent, new_id)
            # v2 fields (D-8), absent in a v1 blob: restore through the same
            # templates the live operations use, so the touch triggers behave
            # as they would for chown/setxattr on a fresh node
            if any(pn.get(k) is not None for k in ("u", "g", "o")):
                mode = pn.get("o")
                db.rowcount(
                    "mutation.set_owner",
                    {
                        "node": new_id,
                        "uid": pn.get("u"),
                        "gid": pn.get("g"),
                        "mode": mode & 0o7777 if mode is not None else None,
                    },
                )
            for name, value in (pn.get("xa") or {}).items():
                db.rowcount(
                    "mutation.xattr_set", {"node": new_id, "name": name, "value": value}
                )
            if pn.get("rk") is not None and ntype is not NodeType.CONTAINER:
                db.rowcount(
                    "mutation.set_retention_keep", {"node": new_id, "keep": pn["rk"]}
                )


# ===========================================================================
# Locking
#
# A lock taken here is a FIRST-CLASS OBJECT: it exists with no open descriptor
# and outlives any single operation. open_write still mints its own lock when
# none is supplied -- that is what a POSIX write wants, where the lock's whole
# life is the open file -- but a protocol whose LOCK and PUT arrive as separate
# requests (WebDAV class 2) needs the lock to be the durable thing and the
# descriptor the transient one, which is the inversion these three provide.
#
# Nothing here actively invalidates a lock: validity is derived from the
# mount's validity and the ttl (ACC-9/10), so renewal is just moving
# expires_at, and reclamation stays prune's job.
# ===========================================================================
def _require_own_lock(db: Db, mount: MountId, lock: LockId) -> Any:
    """Fetch a lock the caller is entitled to act on, or raise.

    Ownership is checked, not just validity: a lock is mount-scoped (ACC-6), so
    a mount releasing or renewing another mount's lock would defeat the whole
    point. LockHeld (not LockInvalid) is the honest answer for a live lock
    belonging to someone else -- it IS held, by another mount -- while a lock
    that has expired, been released, or lost its mount is LockInvalid.
    """
    row = db.one("resolution.get_lock", {"lock": lock})
    if row is None or not row["valid"]:
        raise LockInvalid(lock=lock)
    if row["mount_id"] != mount:
        raise LockHeld(node=NodeId(row["node_id"]), lock=lock)
    return row


def lock(db: Db, mount: MountId, path: str, ttl_ms: int | None = None) -> LockInfo:
    """Take a standalone exclusive lock on an entry or container.

    Refused if ANY valid lock exists on the node -- including one this mount
    already holds. Self-exclusion is deliberate here and deliberately absent
    from the write paths: a second row for the same (mount, node) would make
    unlock ambiguous about which lock it released, whereas a mount writing a
    file it already has open is ordinary.

    ttl_ms=None means no expiry, and such a lock is reclaimed only when its
    mount ends (ACC-9). A network protocol should pass a ttl and renew.
    """
    with db.txn():
        m = _require_mount(db, mount)
        node = resolve(db, m.mount_point, path).node
        if db.scalar("validation.check_any_lock", {"node": node}):
            raise LockHeld(node=node)
        lock_id = db.gen_id()
        expires = _now_ns() + ttl_ms * 1_000_000 if ttl_ms is not None else None
        db.run(
            "mutation.create_lock",
            {
                "id": lock_id,
                "mount": mount,
                "node": node,
                "expires_at": expires,
                "created_at": _now_ns(),
            },
        )
        return LockInfo(id=LockId(lock_id), mount=mount, node=node, expires_at=expires)


def unlock(db: Db, mount: MountId, lock: LockId) -> None:
    """Release a lock this mount holds. Not idempotent: releasing a lock that
    is already gone raises LockInvalid, because silently succeeding would hide
    a client that thinks it still holds something it does not."""
    with db.txn():
        _require_mount(db, mount)
        _require_own_lock(db, mount, lock)
        db.rowcount("mutation.release_lock", {"lock": lock})


def renew_lock(
    db: Db, mount: MountId, lock: LockId, ttl_ms: int | None = None
) -> LockInfo:
    """Extend (or clear) a lock's ttl, keeping its id.

    Keeping the id is the point: it is what lets a client hold one token across
    many requests, which is exactly how a WebDAV lock token behaves.
    """
    with db.txn():
        _require_mount(db, mount)
        row = _require_own_lock(db, mount, lock)
        expires = _now_ns() + ttl_ms * 1_000_000 if ttl_ms is not None else None
        db.rowcount("mutation.renew_lock", {"lock": lock, "expires_at": expires})
        return LockInfo(
            id=LockId(lock),
            mount=mount,
            node=NodeId(row["node_id"]),
            expires_at=expires,
        )


# ===========================================================================
# Streaming
# ===========================================================================
def open_read(db: Db, mount: MountId, path: str) -> Descriptor:
    m = _require_mount(db, mount)
    found = resolve(db, m.mount_point, path)
    if found.type is NodeType.CONTAINER:
        raise NotAnEntry(node=found.node)
    meta = db.read_content_meta(found.node)
    version, size = meta if meta is not None else (0, 0)
    return Descriptor(
        db,
        found.node,
        FdId(db.gen_id()),
        writable=False,
        volume=m.volume,
        chunk_size=db.chunk_size_of(m.volume),
        version=version,
        size=size,
    )


def open_write(
    db: Db,
    mount: MountId,
    path: str,
    mode: WriteMode = WriteMode.TRUNCATE,
    lock: LockId | None = None,
) -> Descriptor:
    """Open an entry for streaming writes under an exclusive lock.

    `lock` supplies an EXISTING lock from ops.lock() instead of minting one.
    The difference is lifetime, and it is the whole reason the parameter
    exists: a minted lock is owned by the descriptor and released on
    close()/abort(), while a supplied one outlives the descriptor and is
    released only by unlock(). That is what a protocol needs when LOCK, PUT
    and UNLOCK are three separate requests -- releasing on close would drop
    the lock between them, which is precisely the bug class 2 clients hit.
    """
    with db.txn():
        m = _require_mount(db, mount, write=True)
        try:
            # Atomic resolution check inside the isolated transaction boundary
            found = resolve(db, m.mount_point, path)
            if found.type is NodeType.CONTAINER:
                raise NotAnEntry(node=found.node)
            node_id = found.node
        except NotFound:
            if mode is WriteMode.APPEND:
                raise
            # Safe creation within the isolated block (pass the MountId, not
            # the resolved _Mount — _create_entry_internal re-validates it)
            node_id = _create_entry_internal(db, mount, path)
        owns_lock = lock is None
        if lock is not None:
            row = _require_own_lock(db, mount, lock)
            if row["node_id"] != node_id:
                # Guards the copy-paste error of reusing a token from another
                # path; a lock authorises writes to ONE node.
                raise LockInvalid(lock=lock, node=node_id)
        else:
            if db.scalar(
                "validation.check_lock_held", {"node": node_id, "mount": mount}
            ):
                raise LockHeld(node=node_id)
            lock = db.gen_id()
            db.run(
                "mutation.create_lock",
                {
                    "id": lock,
                    "mount": mount,
                    "node": node_id,
                    "expires_at": None,
                    "created_at": _now_ns(),
                },
            )
        cs = db.chunk_size_of(m.volume)
        # Append carries the prior version's FULL leading chunks forward
        # unchanged and rebuilds only from the partial final chunk; truncate
        # starts empty. Both stream chunk-by-chunk with bounded memory.
        carry_src = carry_full = 0
        pending = b""
        position = 0
        if mode is WriteMode.APPEND:
            meta = db.read_content_meta(node_id)
            src_version, size = meta if meta is not None else (0, 0)
            carry_src = src_version
            if size > 0 and size % cs != 0:
                carry_full = size // cs  # full leading chunks
                tail = db.read_chunk_range(node_id, src_version, carry_full, carry_full)
                pending = tail[0][1] if tail else b""  # partial last chunk -> rebuild
            else:
                carry_full = size // cs  # all chunks full (or empty)
            position = size
    return Descriptor(
        db,
        node_id,
        FdId(db.gen_id()),
        writable=True,
        lock=LockId(lock),
        owns_lock=owns_lock,
        volume=m.volume,
        chunk_size=cs,
        carry_src=carry_src,
        carry_full=carry_full,
        pending=pending,
        position=position,
    )


# ===========================================================================
# Maintenance
# ===========================================================================
def prune(db: Db, volume: VolumeId | None = None) -> PruneReport:
    with db.txn():
        locks = db.rowcount("maintenance.prune_locks")
        # retention_on_delete = 0: deleted nodes lose their placement records
        # here, which makes them volatile for the sweep on the next line
        db.rowcount("maintenance.prune_deleted_edges", {"volume": volume})
        nodes = db.rowcount("maintenance.prune_nodes", {"volume": volume})
    return PruneReport(nodes_pruned=nodes, locks_pruned=locks)


def set_retention(db: Db, mount: MountId, path: str, keep: int | None) -> None:
    """Set an entry's single content-retention policy (CV-6). `keep` = keep the
    last N versions (committed always retained); None = keep all superseded
    versions. Enforced only by prune_content, never by the write path.
    """
    with db.txn():
        m = _require_mount(db, mount, write=True)
        found = resolve(db, m.mount_point, path)
        if found.type is NodeType.CONTAINER:
            raise NotAnEntry(node=found.node)
        db.rowcount("mutation.set_retention_keep", {"node": found.node, "keep": keep})


def prune_content(db: Db, volume: VolumeId | None = None) -> ContentPruneReport:
    """Reclaim unreferenced content (CV-7), distinct from `prune`. Runs after any
    node prune: drops manifest rows beyond each entry's retention policy (and
    aborted writes above the committed pointer), then sweeps pool chunks no
    retained version references. Retained versions are resolved BEFORE any chunk
    is collected (the retained_version view), and the committed version always
    survives.
    """
    with db.txn():
        versions = db.rowcount("maintenance.prune_content_versions", {"volume": volume})
        db.rowcount("maintenance.prune_content_commits", {"volume": volume})
        chunks = db.rowcount("maintenance.prune_content_chunks")
    return ContentPruneReport(versions_pruned=versions, chunks_pruned=chunks)


def verify(db: Db, mount: MountId, *, deep: bool = False) -> VerifyReport:
    """Check every entry's COMMITTED version in the mount's volume.

    Shallow (always): manifest refs resolve to pool rows, chunk indexes are
    contiguous from 0, and per-entry chunk lengths sum to the manifest size.
    Deep (--deep): additionally fetch each referenced chunk once, recompute
    its content address over the stored bytes (bitrot), and decrypt it under
    the mount's cipher (AEAD tag => authenticity; identity cipher for plain
    volumes makes decrypt a no-op but the address recompute still bites).
    Superseded/staged versions are out of scope — prune owns those.
    """
    from .db import chunk_hash as _addr

    m = _require_mount(db, mount)
    problems: "builtins.list[str]" = []
    rows = db.all("resolution.verify_manifest", {"volume": m.volume})

    per_node: dict[tuple[str, int], list[Any]] = {}
    for r in rows:
        per_node.setdefault((r["node_id"], r["version"]), []).append(r)

    seen_chunks: set[str] = set()
    for (node, version), all_refs in per_node.items():
        # one row with a NULL chunk_index = a committed version with no
        # manifest row at all (legitimate only when it has zero chunks)
        refs = [r for r in all_refs if r["chunk_index"] is not None]
        idxs = [r["chunk_index"] for r in refs]
        chunks = all_refs[0]["chunks"]
        if chunks is None:
            problems.append(f"no-commit-record node={node} v={version}")
        elif idxs != [*range(chunks)]:
            problems.append(f"gap node={node} v={version} indexes={idxs}")
        total = 0
        for r in refs:
            if not r["present"]:
                problems.append(f"missing-chunk node={node} hash={r['chunk_hash']}")
                continue
            total += r["chunk_length"]
            seen_chunks.add(r["chunk_hash"])
        if total != all_refs[0]["size"]:
            problems.append(
                f"size-mismatch node={node} manifest={all_refs[0]['size']} "
                f"chunks={total}"
            )

    if deep:
        for h in seen_chunks:
            c = db.one("resolution.get_chunk", {"hash": h})
            if c is None:
                continue  # already reported as missing
            if _addr(c["data"]) != h:
                problems.append(f"address-mismatch hash={h}")
                continue
            try:
                pt = db.cipher.decrypt_chunk(c["data"], c["N_c"], c["enc_tag"])
            except Exception:
                problems.append(f"decrypt-failed hash={h}")
                continue
            if len(pt) != c["length"]:
                problems.append(f"length-mismatch hash={h}")

    return VerifyReport(
        entries_checked=len(per_node),
        chunks_checked=len(seen_chunks) if deep else 0,
        problems=problems,
    )


def health_check(db: Db) -> "builtins.list[Anomaly]":
    return [Anomaly.from_row(r) for r in db.all("maintenance.health_check")]


import builtins  # noqa: E402  (used only in return annotations above)

__all__ = [
    "create_volume",
    "change_pin",
    "export_key_record",
    "restore_key_record",
    "list_key_events",
    "list_volumes",
    "set_default_retention",
    "set_retention_on_delete",
    "delete_volume",
    "mount",
    "unmount",
    "renew_mount",
    "mount_info",
    "list_mounts",
    "stat",
    "stat_by_id",
    "exists",
    "list",
    "read_all",
    "path_of",
    "create_container",
    "create_entry",
    "write_all",
    "write_range",
    "write_ranges",
    "truncate",
    "rename",
    "set_metadata",
    "set_mtime",
    "move",
    "remove",
    "purge",
    "purge_by_id",
    "remove_recursive",
    "copy",
    "pack",
    "unpack",
    "open_read",
    "open_write",
    "lock",
    "unlock",
    "renew_lock",
    "prune",
    "set_retention",
    "prune_content",
    "health_check",
    "verify",
]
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
