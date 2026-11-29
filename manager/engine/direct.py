# ./manager/engine/direct.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
manager.engine.direct — held Mount sessions: the FUSE-less ("direct") frontend.

One DirectSession per unlocked volume: an Aloelite handle (owning the sqlite
connection, cipher installed at unlock) plus one engine Mount PER CLIENT —
a mount is a row, not a connection, so each attached browser/device holds
its own mount row with its own token, TTL, and lock attribution, all over
the single shared connection. The registry is the direct-mode counterpart
of MountSupervisor's thread table — same AlreadyMounted/NotMounted
semantics, same BadKey/EncryptionRequired translation — but with no thread,
no mountpoint, no readiness probe: the "mount" here is the engine session
itself.

Threading: Flask serves threaded, the engine owns ONE sqlite connection per
session and adds no thread safety, so every operation on a session must run
under that session's lock. Use `with registry.session(volume_id) as m:` —
it acquires the lock and yields the Mount. One connection serves exactly one
volume (registry invariant), so per-connection cipher/session state never
crosses volumes.

The unlock also snapshots db.active_session (the T / N_m / mount_secret
triple minted by ops.mount) into the entry. Nothing consumes it yet: it is
parked here in its designed role — the manager holds the token, not the PIN —
so the future resume_session/token path (JWT) reads it from the registry
instead of re-deriving anything. Discarded on lock().

The host's limit on a drive's size is held on that connection (limits.py):
`registry.drive_limit` says what it is each time a volume is unlocked, and
`registry.reclaim(volume_id)` prunes the volume after a write the drive had
no room for. `drop_unwritten(mount, path)` is for every frontend's whole-file
write: it removes the entry such a write made and then could not fill.

`registry.handle(volume_id)` is for work on a volume itself (its settings,
a prune) instead of on a path in it: the session's engine handle under the
session's lock, or None when the volume is not attached.

Each mount made here names this process as its holder (aloelite.holder), as
a FUSE daemon's does. A drive manager that is killed never unmounts and its
mounts have no lease to run out, so the next unlock of the volume, here or
by a FUSE daemon, retires the ones whose holder is provably gone.
`mounts_of_others(sqlite_path, mine)` counts, for each volume of a drive,
the valid mounts that somebody else holds: a FUSE daemon this drive manager
did not start, another program. `registry.mount_ids()` is `mine`.
"""

from __future__ import annotations

import hmac
import logging
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

from ..errors import (
    AlreadyMounted,
    BadPin,
    EncryptionMismatch,
    MountFailed,
    NotAuthorized,
    NotMounted,
)
from . import limits
from .store import VolumeRecord

FRONTEND_DIRECT = "direct"
FRONTEND_FUSE = "fuse"

_LOG = logging.getLogger("manager.engine.direct")

# Sentinel distinguishing "caller does no client auth" (session() without a
# token: AUTH off) from "client presented no token" (None: refuse). A missing
# cookie must never fall through to the shared primary mount.
_NO_AUTH: Any = object()


@dataclass
class DirectSession:
    fs: Any  # Aloelite (owns the connection; cipher installed at unlock)
    mount: Any  # primary Mount (the unlock's engine session; token-less access)
    session: dict | None  # snapshot of db.active_session (None for plain volumes)
    # token-mode clients: token hex -> Mount. One ENGINE MOUNT PER CLIENT --
    # a mount is a row, not a connection, so every attached browser/device
    # gets its own mount row (own token, own expires_at, own locks) over the
    # single shared sqlite connection. list_mounts is thereby the audit view
    # of who is attached. The primary mount above is clients[primary_token].
    clients: dict[str, Any] = field(default_factory=dict)
    primary_token: str = ""
    # engine mount id -> the signed-in user who attached it (None when the
    # drive manager runs without sign-in). The engine stores the same name as
    # the mount's principal; this copy is what the manager can list.
    principals: dict[str, str | None] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)


def _token_hex(mount: Any) -> str:
    """Cookie value for a client mount: the engine's mount token T when the
    volume is encrypted (its designed user-held role, ENCRYPTION.md), else a
    manager-minted random id (a plain volume has no crypto session)."""
    t = getattr(mount, "token", None)
    return (t or os.urandom(16)).hex()


def _mount_id(mount: Any) -> str:
    return str(getattr(mount, "id", "") or id(mount))


def drop_unwritten(mount: Any, path: str) -> None:
    """Remove the entry a whole-file write made and then could not fill.
    The engine undoes the bytes of a write that fails (the entry keeps what
    it had), and for a file that was not there before, what it had is the
    empty entry made to write into, which would read as a file that
    arrived. Never raises: it runs while the write's own failure is being
    reported."""
    try:
        mount.purge(path)
    except Exception:
        pass


def _named(principal: str | None) -> dict:
    """The mount keyword for a principal, omitted when there is none so an
    engine handle that predates the parameter is still callable."""
    return {"principal": principal} if principal else {}


def _held() -> dict:
    """The mount keyword that names this process as the mount's holder,
    omitted where there is no /proc to say who that is."""
    from aloelite.holder import identity  # lazy (mirrors api.py)

    holder = identity()
    return {"holder": holder} if holder else {}


def _retire_dead(fs: Any, name: str) -> None:
    """Retire the mounts on the volume `name` whose holder is provably gone,
    before this process becomes one of its holders. A drive that does not
    hold the volume yet has none. Never raises: what it could not retire
    stays as it was, and the attach goes on."""
    from aloelite.holder import retire_dead  # lazy

    try:
        volume = fs.resolve_volume_name(name)
        if volume is not None:
            retire_dead(fs, volume)
    except Exception as e:
        _LOG.warning("could not retire dead mounts on %r: %s", name, e)


def mounts_of_others(sqlite_path: str, mine) -> dict[str, int]:
    """volume name -> how many valid engine mounts on it somebody else
    holds, for the drive at `sqlite_path`. A mount counts when its id is not
    in `mine`, its lease has not run out, and its holder is not provably
    gone; a volume with none is absent. These are the mounts the engine
    refuses a host mount over.

    Asked with a connection of its own, so it never waits for a session's
    lock. A drive no process has open (no -shm beside it) is not opened and
    has none: nobody is using it, and opening it would leave a log there
    (limits.size_of). What cannot be read counts as none."""
    if not os.path.exists(sqlite_path + "-shm"):
        return {}
    from aloelite.aloelite import Aloelite  # lazy
    from aloelite.holder import is_gone

    try:
        with Aloelite(sqlite_path, ensure_schema=False) as fs:
            names = {v.id: v.name for v in fs.list_volumes()}
            mounts = fs.list_mounts()
    except Exception as e:
        _LOG.debug("could not list the mounts of %s: %s", sqlite_path, e)
        return {}
    now = time.time_ns()
    out: dict[str, int] = {}
    for m in mounts:
        if m.id in mine or is_gone(m.holder):
            continue
        if m.expires_at is not None and m.expires_at <= now:
            continue
        name = names.get(m.volume)
        if name is not None:
            out[name] = out.get(name, 0) + 1
    return out


class DirectSessionRegistry:
    """volume_id -> DirectSession. All access serialized per session."""

    def __init__(self, *, fs_factory=None) -> None:
        # fs_factory(sqlite_path) -> Aloelite-like; injectable for tests.
        self._fs_factory = fs_factory or self._default_factory
        # () -> bytes: the host's limit on a drive's size, asked each time a
        # volume's connection is opened; 0 is none. create_app points it at
        # policy.max_drive_size.
        self.drive_limit = lambda: 0
        self._lock = threading.RLock()
        self._sessions: dict[str, DirectSession] = {}

    @staticmethod
    def _default_factory(sqlite_path: str):
        from aloelite.aloelite import Aloelite  # lazy (mirrors api.py)

        # Ops run on whichever Flask worker thread holds the session lock.
        return Aloelite(sqlite_path, check_same_thread=False)

    # -- lifecycle -----------------------------------------------------------
    def unlock(
        self,
        record: VolumeRecord,
        pin: bytes | None,
        sqlite_path: str,
        principal: str | None = None,
    ) -> str:
        """Open the engine session for a volume; returns the first client's
        token (hex, cookie-ready). `sqlite_path` is resolved by the caller
        (store.sqlite_path_of) so the registry needs no store. BadKey ->
        BadPin and EncryptionRequired -> EncryptionMismatch, matching the
        supervisor. `principal` names who is attaching; the engine records
        it on the mount row."""
        with self._lock:
            if record.id in self._sessions:
                raise AlreadyMounted(f"volume {record.id} already unlocked")
        fs = self._fs_factory(sqlite_path)
        try:
            limits.cap(fs, self.drive_limit())
            _retire_dead(fs, record.name)
            mount = fs.mount(
                record.name,
                pin=pin,
                create=True,
                allow_overlap=True,
                **_named(principal),
                **_held(),
            )
        except BaseException as e:
            fs.close()
            name = type(e).__name__
            if name == "BadKey":
                raise BadPin("wrong PIN for encrypted volume") from e
            if name == "EncryptionRequired":
                raise EncryptionMismatch(str(e) or "PIN/encryption mismatch") from e
            raise MountFailed(f"{name}: {e}") from e
        snapshot = getattr(fs.db, "active_session", None)
        token = _token_hex(mount)
        entry = DirectSession(
            fs=fs,
            mount=mount,
            session=dict(snapshot) if snapshot else None,
            clients={token: mount},
            primary_token=token,
            principals={_mount_id(mount): principal},
        )
        with self._lock:
            if record.id in self._sessions:  # lost a race to another unlock
                mount.unmount()
                fs.close()
                raise AlreadyMounted(f"volume {record.id} already unlocked")
            self._sessions[record.id] = entry
        return token

    def attach(
        self, record: VolumeRecord, pin: bytes | None, principal: str | None = None
    ) -> str:
        """A NEW engine mount for an additional client on an already-unlocked
        volume; returns its token (hex). Encrypted volumes require the PIN
        again -- each device proves it may hold the key; a wrong PIN leaves
        the existing session untouched (ops.mount validates before touching
        connection state, and the failed txn rolls its mount row back)."""
        with self._lock:
            entry = self._sessions.get(record.id)
        if entry is None:
            raise NotMounted(f"volume {record.id} is not unlocked")
        with entry.lock:  # engine connection: serialize with in-flight ops
            with self._lock:
                if self._sessions.get(record.id) is not entry:
                    raise NotMounted(f"volume {record.id} is not unlocked")
            try:
                mount = entry.fs.mount(
                    record.name,
                    pin=pin,
                    allow_overlap=True,
                    **_named(principal),
                    **_held(),
                )
            except BaseException as e:
                name = type(e).__name__
                if name == "BadKey":
                    raise BadPin("wrong PIN for encrypted volume") from e
                if name == "EncryptionRequired":
                    raise EncryptionMismatch(str(e) or "PIN/encryption mismatch") from e
                raise MountFailed(f"{name}: {e}") from e
            token = _token_hex(mount)
            entry.clients[token] = mount
            entry.principals[_mount_id(mount)] = principal
        return token

    def principals(self, volume_id: str) -> dict[str, str | None]:
        """engine mount id -> who attached it, for the volume's live mounts."""
        with self._lock:
            entry = self._sessions.get(volume_id)
            return dict(entry.principals) if entry else {}

    def mount_ids(self) -> set[str]:
        """Every engine mount this registry holds, whatever its volume."""
        with self._lock:
            return {m for e in self._sessions.values() for m in e.principals}

    def detach(self, record: VolumeRecord, token: str) -> bool:
        """Unmount ONE client's engine mount. Returns True when it was the
        last client -- the caller should then treat the volume as locked
        (the underlying handle is closed here)."""
        with self._lock:
            entry = self._sessions.get(record.id)
        if entry is None:
            raise NotMounted(f"volume {record.id} is not unlocked")
        with entry.lock:
            match = self._client_key(entry, token)
            if match is None:
                raise NotAuthorized("no session for this client")
            mount = entry.clients.pop(match)
            entry.principals.pop(_mount_id(mount), None)
            # ops.unmount tears down the CONNECTION-wide cipher iff the mount
            # being closed is the connection's most recent (active_session)
            # one -- correct for the engine's single-session model, wrong for
            # ours: the surviving clients share this connection. Snapshot and
            # restore, so which client detaches first stops mattering.
            db = getattr(entry.fs, "db", None)
            cipher = getattr(db, "cipher", None)
            active = getattr(db, "active_session", None)
            try:
                mount.unmount()
            except Exception:
                pass  # already invalid/expired; the row is reapable by prune
            if entry.clients:
                if db is not None:
                    db.cipher = cipher
                    db.active_session = active
                return False
            with self._lock:
                if self._sessions.get(record.id) is entry:
                    del self._sessions[record.id]
            entry.fs.close()
            return True

    def lock(self, record: VolumeRecord) -> None:
        """Tear the WHOLE session down -- every client's mount. Order matters:
        drop the entry first so no new session() can win the lock, then
        unmount (clears cipher + triple), then close the connection. The
        snapshot dies with the entry (relock-without-PIN is a deliberate
        non-feature for now)."""
        with self._lock:
            entry = self._sessions.pop(record.id, None)
        if entry is None:
            raise NotMounted(f"volume {record.id} is not unlocked")
        with entry.lock:  # let any in-flight op finish
            try:
                for m in entry.clients.values():
                    try:
                        m.unmount()
                    except Exception:
                        pass  # expired/invalid rows are prune's problem
            finally:
                entry.fs.close()

    # -- access ---------------------------------------------------------------
    def is_unlocked(self, volume_id: str) -> bool:
        with self._lock:
            return volume_id in self._sessions

    @staticmethod
    def _client_key(entry: DirectSession, token: str | None) -> str | None:
        """Constant-time token lookup (a dict hit would leak timing)."""
        if not token:
            return None
        for key in entry.clients:
            if hmac.compare_digest(key, token):
                return key
        return None

    @contextmanager
    def session(self, volume_id: str, token: str | None = _NO_AUTH) -> Iterator[Any]:
        """Serialized access to a volume's Mount. With `token` OMITTED, yields
        the primary mount (AUTH off -- today's behavior). With `token` PASSED
        -- including None, an absent cookie -- yields that client's own mount
        or raises NotAuthorized, so locks and the mounts listing attribute to
        the client and a cookieless request can never fall through to the
        shared mount. Raises NotMounted if the volume is not unlocked (or was
        locked while waiting)."""
        with self._lock:
            entry = self._sessions.get(volume_id)
        if entry is None:
            raise NotMounted(f"volume {volume_id} is not unlocked")
        with entry.lock:
            # re-check: lock() may have torn it down while we waited
            with self._lock:
                if self._sessions.get(volume_id) is not entry:
                    raise NotMounted(f"volume {volume_id} is not unlocked")
            if token is _NO_AUTH:
                yield entry.mount
                return
            key = self._client_key(entry, token)
            if key is None:
                raise NotAuthorized("no session for this client")
            yield entry.clients[key]

    @contextmanager
    def handle(self, volume_id: str) -> Iterator[Any]:
        """Serialized access to an attached volume's engine handle (the
        Aloelite that owns the connection), for work on the volume itself
        and not on a path in it: its settings, a prune. Yields None when the
        volume is not attached, and the caller then opens the drive itself.
        Who may do the work is the caller's question; a client's own mount
        is checked with session(volume_id, token=...)."""
        with self._lock:
            entry = self._sessions.get(volume_id)
        if entry is None:
            yield None
            return
        with entry.lock:
            with self._lock:
                live = self._sessions.get(volume_id) is entry
            yield entry.fs if live else None

    def reclaim(self, volume_id: str) -> None:
        """Prune a volume after a write its drive had no room for
        (limits.is_full), so that what the write left behind does not keep
        the drive full. It takes the session's lock itself: call it once the
        session the write ran in has been left. Nothing to do for a volume
        that is no longer attached."""
        with self._lock:
            entry = self._sessions.get(volume_id)
        if entry is None:
            return
        with entry.lock:
            with self._lock:
                if self._sessions.get(volume_id) is not entry:
                    return
            # any client's mount names the volume; one is always live here
            mount = next(iter(entry.clients.values()), entry.mount)
            limits.reclaim(entry.fs, mount)

    def shutdown(self) -> None:
        with self._lock:
            entries = list(self._sessions.items())
            self._sessions.clear()
        for _vid, entry in entries:
            with entry.lock:
                try:
                    for m in entry.clients.values():
                        try:
                            m.unmount()
                        except Exception:
                            pass
                finally:
                    entry.fs.close()


__all__ = [
    "DirectSession",
    "DirectSessionRegistry",
    "FRONTEND_DIRECT",
    "FRONTEND_FUSE",
    "drop_unwritten",
    "mounts_of_others",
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
