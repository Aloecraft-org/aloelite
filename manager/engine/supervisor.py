# ./manager/engine/supervisor.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
manager.engine.supervisor — mount supervisor and per-mount FUSE process lifecycle.

Each active FUSE mount is a child process of its own
(manager/engine/mount_child.py), watched by one thread here. pyfuse3 keeps a
single session per process, so mounts cannot share one; and a process keeps a
crash (segfault, OOM kill) in one volume away from the others and from the
manager. The thread's threading.Event is the stop signal: the thread then
closes the child's stdin, which is the child's "unmount". Readiness is
detected by polling st_dev (a live FUSE mount differs from its parent dir).

Mount/PIN errors are surfaced synchronously to the API: the child performs its
Aloelite mount *before* the blocking pyfuse3.main loop, so a wrong PIN makes it
exit fast and report the error's class name; the readiness poll notices the
early exit and translates BadKey -> BadPin, EncryptionRequired ->
EncryptionMismatch. This avoids a second (Argon2id-costly) validation mount.

A child that dies after it was ready is logged, its dead session is detached,
and its thread ends; the volume's status then reads mounted but not ready, and
an unmount clears it. Nothing restarts it.

A drive's mount is a plain directory under mnt_dir (mount_drive,
unmount_drive). It holds no session of its own: each volume mounted to the
drive is a mount like any other, at <mnt_dir>/<drive>/<volume> (mount(...,
under=<drive>)), so the volumes of one drive stay in separate processes.

A host without FUSE (no /dev/fuse, fusermount3 or pyfuse3) is refused before
anything is made: mount and mount_drive raise FuseUnavailable. require_fuse
asks the same question without mounting, for a caller that gives something up
before it mounts, and fuse_missing answers it without raising, for a caller
that only reports it.

The FUSE runner, readiness probe, unmount command and FUSE check are
injectable (with real defaults) so the whole lifecycle is testable without
root, FUSE, or aloelite. A custom runner brings its own FUSE, so with one the
default check passes.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time

from ..errors import (
    AlreadyMounted,
    BadMountName,
    BadPin,
    EncryptionMismatch,
    FuseUnavailable,
    MountFailed,
    MountTimeout,
    NotMounted,
)
from .preflight import _is_fuse_active, _lazy_unmount, fuse_missing
from .store import VolumeRecord, VolumeStore

_LOG = logging.getLogger("manager.engine.supervisor")

# The child each mount runs in (see its docstring for the protocol).
CHILD_COMMAND = [sys.executable, "-m", "manager.engine.mount_child"]

# How long a child gets to exit after its stdin closes before SIGKILL.
CHILD_EXIT_TIMEOUT = 10.0

# A mount name is one directory under mnt_dir. Anything that could name a
# path outside it ("..", "a/b", "/x") is refused: the manager creates the
# directory, opens it to everyone and mounts over it, often as root.
MOUNT_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")

# A drive's directory: listed and entered by everyone, written by the drive
# manager only. What is inside each volume is the volume's own business.
DRIVE_DIR_MODE = 0o755


class ChildMountError(Exception):
    """The error that ended a mount's child process. `kind` is the class name
    the child reported (BadKey, EncryptionRequired, ...), or "Crashed" for a
    child that died without reporting one."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


# depth: the default runner — one child process per mount


def _default_fuse_runner(
    record: VolumeRecord,
    pin: bytes | None,
    mountpoint: str,
    stop_event: threading.Event,
    sqlite_path: str,
    *,
    allow_other: bool,
) -> None:
    """Run one mount's child process to completion (real path)."""
    job = {
        "sqlite_path": sqlite_path,
        "volume": record.name,
        "mountpoint": mountpoint,
        "pin_hex": pin.hex() if pin is not None else None,
        "allow_other": allow_other,
        "create": True,  # the manager created the volume row; tolerate races
    }
    child = subprocess.Popen(
        CHILD_COMMAND,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        # its own session: a Ctrl-C at the manager's terminal reaches the
        # manager, which then stops each mount in order
        start_new_session=True,
    )
    try:
        child.stdin.write(json.dumps(job) + "\n")
        child.stdin.flush()
        while child.poll() is None and not stop_event.wait(0.1):
            pass
        stopped = stop_event.is_set()
        child.stdin.close()
        try:
            child.wait(CHILD_EXIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            _LOG.warning("mount child for %s ignored stop; killing it", mountpoint)
            child.kill()
            child.wait()
        report = child.stdout.read().strip()
    except BaseException:
        child.kill()
        child.wait()
        raise
    finally:
        child.stdout.close()
    if report:
        err = json.loads(report)
        raise ChildMountError(err["error"], err["message"])
    if child.returncode != 0:
        if not stopped:
            _LOG.warning(
                "mount child for %s died (exit %s)", mountpoint, child.returncode
            )
        raise ChildMountError("Crashed", f"mount process exited {child.returncode}")
    if not stopped:
        _LOG.warning("mount %s ended without an unmount request", mountpoint)


class MountSupervisor:
    def __init__(
        self,
        store: VolumeStore,
        *,
        aloelite_root: str = "/aloelite-root",
        mnt_dir: str = "/mnt",
        allow_other: bool = True,
        ready_timeout: float = 2.0,
        join_timeout: float = 5.0,
        poll_interval: float = 0.1,
        fuse_runner=None,
        ready_probe=None,
        unmount_cmd=None,
        fuse_check=None,
    ) -> None:
        self.store = store
        self.aloelite_root = aloelite_root
        self.mnt_dir = mnt_dir
        self.allow_other = allow_other
        self.ready_timeout = ready_timeout
        self.join_timeout = join_timeout
        self.poll_interval = poll_interval
        self._ready_probe = ready_probe or _is_fuse_active
        self._unmount_cmd = unmount_cmd or _lazy_unmount
        # () -> what the host lacks for a FUSE mount, or None
        if fuse_check is not None:
            self._fuse_check = fuse_check
        elif fuse_runner is not None:
            self._fuse_check = lambda: None
        else:
            self._fuse_check = fuse_missing
        # Default runner binds allow_other; a custom runner takes the 4 core args.
        # Runner contract: (record, pin, mountpoint, stop_event, sqlite_path).
        if fuse_runner is not None:
            self._fuse_runner = fuse_runner
        else:
            self._fuse_runner = lambda rec, pin, mp, ev, sp: _default_fuse_runner(
                rec, pin, mp, ev, sp, allow_other=self.allow_other
            )
        self._lock = threading.RLock()
        # mountpoint -> {"thread", "stop", "done", "result"}
        self._threads: dict[str, dict] = {}

    # -- helpers ------------------------------------------------------------
    def mountpoint_for(self, record: VolumeRecord) -> str:
        return f"{str(self.mnt_dir).rstrip('/')}/{record.id}"

    def fuse_missing(self) -> str | None:
        """What this host lacks to make a FUSE mount, or None. Asked each
        time, not kept: FUSE can arrive on a running host. GET /policy reports
        it, so that a page does not offer a mount this host would refuse."""
        return self._fuse_check() or None

    def require_fuse(self) -> None:
        """Raise FuseUnavailable when this host cannot make a FUSE mount.
        mount and mount_drive ask it themselves. A caller asks first when it
        gives something up for the mount, as the API does before it ends a
        volume's sessions."""
        missing = self.fuse_missing()
        if missing:
            raise FuseUnavailable(missing)

    @staticmethod
    def _check_name(name: str) -> None:
        if not isinstance(name, str) or not MOUNT_NAME_RE.fullmatch(name):
            raise BadMountName(
                f"mount name {name!r} is not one directory name "
                "(letters, digits, '.', '_', '-'; not starting with '.' or '-')"
            )

    def drive_dir(self, name: str) -> str:
        """Where the drive mounted as `name` is: <mnt_dir>/<name>."""
        self._check_name(name)
        return f"{str(self.mnt_dir).rstrip('/')}/{name}"

    def _resolve_mountpoint(self, record: VolumeRecord) -> str:
        return record.mountpoint or self.mountpoint_for(record)

    @staticmethod
    def _rmdir_quiet(mountpoint: str) -> None:
        try:
            os.rmdir(mountpoint)
        except OSError:
            pass

    def _checkpoint_quiet(self, sqlite_path: str) -> None:
        """PRAGMA wal_checkpoint(TRUNCATE) on unmount (spec unmount step 4).
        Mirrors api._wal_checkpoint_truncate; kept inline to avoid a cross-import
        with the Flask layer."""
        try:
            from aloelite._sqlite import sqlite3

            con = sqlite3.connect(sqlite_path, timeout=5.0)
            try:
                con.execute("PRAGMA busy_timeout=5000")
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                con.close()
        except Exception as e:  # never let cleanup hygiene fail an unmount
            _LOG.warning("checkpoint on unmount failed for %s: %s", sqlite_path, e)

    @staticmethod
    def _translate(err: BaseException | None) -> Exception:
        if err is None:
            return MountFailed("FUSE thread exited before becoming ready")
        name = getattr(err, "kind", type(err).__name__)
        if name == "BadKey":
            return BadPin("wrong PIN for encrypted volume")
        if name == "EncryptionRequired":
            return EncryptionMismatch(str(err) or "PIN/encryption mismatch")
        return MountFailed(f"{name}: {err}")

    # -- thread body --------------------------------------------------------
    def _thread_main(
        self, record, pin, mountpoint, stop_event, result_box, done_event, sqlite_path
    ) -> None:
        try:
            self._fuse_runner(record, pin, mountpoint, stop_event, sqlite_path)
        except BaseException as e:  # noqa: BLE001 — capture to report to caller
            result_box["error"] = e
        finally:
            if not stop_event.is_set():
                # the mount ended on its own (its process died): detach the
                # dead session so the path stops answering ENOTCONN
                self._unmount_cmd(mountpoint)
            done_event.set()

    def _await_ready(self, mountpoint, done_event, result_box) -> None:
        deadline = time.monotonic() + self.ready_timeout
        while time.monotonic() < deadline:
            if done_event.is_set():
                # Thread exited before readiness => failure (bad pin, init error…)
                raise self._translate(result_box.get("error"))
            if self._ready_probe(mountpoint):
                return
            time.sleep(self.poll_interval)
        raise MountTimeout(f"mount {mountpoint} not ready within {self.ready_timeout}s")

    # -- public API ---------------------------------------------------------
    def mount(
        self, record: VolumeRecord, pin: bytes | None, mp_path=None, *, under=None
    ) -> str:
        """Mount a volume at <mnt_dir>/<mp_path>, or, with `under` (the name
        of a drive's mount), at <mnt_dir>/<under>/<mp_path>."""
        sqlite_path = self.store.sqlite_path_of(record)
        name = mp_path or record.id
        self._check_name(name)
        self.require_fuse()
        if under is None:
            mountpoint = f"{str(self.mnt_dir).rstrip('/')}/{name}"
        else:
            mountpoint = f"{self.drive_dir(under)}/{name}"
        with self._lock:
            if mountpoint in self._threads:
                raise AlreadyMounted(f"volume {record.id} already mounted")
            if any(fsr.mountpoint == mountpoint for fsr in self.store.list_fs()):
                # a drive's directory: mounting over it would hide its volumes
                raise AlreadyMounted(f"{mountpoint} is a drive's mount")
            os.makedirs(mountpoint, exist_ok=True)
            os.chmod(mountpoint, 0o777)
            stop_event = threading.Event()
            done_event = threading.Event()
            result_box: dict = {}
            t = threading.Thread(
                target=self._thread_main,
                args=(
                    record,
                    pin,
                    mountpoint,
                    stop_event,
                    result_box,
                    done_event,
                    sqlite_path,
                ),
                name=f"fuse-{record.id}",
                daemon=True,
            )
            self._threads[mountpoint] = {
                "thread": t,
                "stop": stop_event,
                "done": done_event,
                "result": result_box,
            }
            t.start()

        try:
            self._await_ready(mountpoint, done_event, result_box)
        except BaseException:
            # Roll back the reservation: stop, unmount, join, forget, rmdir.
            stop_event.set()
            self._unmount_cmd(mountpoint)
            t.join(self.join_timeout)
            with self._lock:
                self._threads.pop(mountpoint, None)
            self._rmdir_quiet(mountpoint)
            raise
        return mountpoint

    def mount_drive(self, name: str) -> str:
        """Make the directory a drive's volumes are mounted under and return
        it. No FUSE session: the directory is the drive's mount."""
        path = self.drive_dir(name)
        self.require_fuse()
        with self._lock:
            if path in self._threads:
                raise AlreadyMounted(f"a volume is mounted at {path}")
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                try:
                    os.mkdir(path)
                except FileExistsError:
                    # left by a drive manager that did not shut down; taken
                    # over only when nothing is in it, so a mount is never
                    # hidden
                    if self._ready_probe(path) or os.listdir(path):
                        raise AlreadyMounted(f"{path} is in use") from None
                os.chmod(path, DRIVE_DIR_MODE)
            except OSError as e:
                raise MountFailed(f"cannot make {path}: {e.strerror}") from e
        return path

    def unmount_drive(self, path: str) -> None:
        """Remove a drive's directory. Its volumes are unmounted first, by
        the caller; one that is still there keeps the directory."""
        with self._lock:
            self._rmdir_quiet(path)

    def unmount(self, record: VolumeRecord) -> None:
        mountpoint = self._resolve_mountpoint(record)
        with self._lock:
            entry = self._threads.get(mountpoint)
            if entry is None:
                raise NotMounted(f"volume {record.id} is not mounted")
        stop_event = entry["stop"]
        thread = entry["thread"]

        stop_event.set()
        self._unmount_cmd(mountpoint)  # fusermount3 -uz (lazy; safe if busy)
        thread.join(self.join_timeout)
        alive = thread.is_alive()
        with self._lock:
            self._threads.pop(mountpoint, None)

        if alive:
            # The session will finish detaching once consumers close their fds;
            # record it so the next preflight clears any kernel-side residue.
            self.store.add_pending_unmount(mountpoint)
            _LOG.warning(
                "unmount: thread for %s did not join in %.1fs; "
                "recorded pending unmount",
                mountpoint,
                self.join_timeout,
            )

        self._rmdir_quiet(mountpoint)
        self._checkpoint_quiet(self.store.sqlite_path_of(record))

    def _read_auto_pin(self, rec: VolumeRecord) -> bytes | None:
        if rec.pin_env:
            val = os.environ.get(rec.pin_env)
            if val is None:
                raise KeyError(f"env var {rec.pin_env!r} is not set")
            return val.encode()
        if rec.pin_file:
            with open(os.path.expanduser(rec.pin_file), "rb") as fh:
                return fh.read().rstrip(b"\n")
        return None

    def auto_mount_all(self, log=_LOG.warning) -> list[str]:
        """Mount every record flagged auto_mount. Failures are logged and
        skipped (one bad volume must not block the rest). Returns the
        mountpoints that came up."""
        mounted = []
        for rec in self.store.list():
            if not rec.auto_mount or rec.mounted:
                continue
            try:
                pin = self._read_auto_pin(rec)
                mp = self.mount(rec, pin, mp_path=rec.mount_name)
            except Exception as e:  # noqa: BLE001 — startup must not die
                log("auto-mount %s (%s) failed: %s", rec.id, rec.name, e)
                continue
            rec.mounted = True
            rec.mountpoint = mp
            self.store.put(rec)
            mounted.append(mp)
        return mounted

    def is_active(self, mountpoint: str | None) -> bool:
        if not mountpoint:
            return False
        with self._lock:
            entry = self._threads.get(mountpoint)
        if entry is not None and entry["done"].is_set():
            return False  # its process has ended, whatever the kernel says
        return bool(self._ready_probe(mountpoint))

    def shutdown(self) -> None:
        with self._lock:
            entries = list(self._threads.items())
        # Signal + unmount all first, then join, so teardown overlaps.
        for mountpoint, entry in entries:
            entry["stop"].set()
            self._unmount_cmd(mountpoint)
        for mountpoint, entry in entries:
            entry["thread"].join(self.join_timeout)
            if entry["thread"].is_alive():
                self.store.add_pending_unmount(mountpoint)
                _LOG.warning("shutdown: thread for %s did not join", mountpoint)
            self._rmdir_quiet(mountpoint)
        with self._lock:
            self._threads.clear()
        # Spec shutdown step 3: all records mounted=False.
        for rec in self.store.list():
            if rec.mounted:
                rec.mounted = False
                rec.mountpoint = None
                self.store.put(rec)
        # A drive's mount ends with the drive manager, like its volumes'.
        for fsr in self.store.list_fs():
            if fsr.mountpoint:
                self._rmdir_quiet(fsr.mountpoint)
                fsr.mount_name = None
                fsr.mountpoint = None
                self.store.put_fs(fsr)


__all__ = ["MountSupervisor"]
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
