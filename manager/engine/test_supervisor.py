# ./manager/engine/test_supervisor.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
Lifecycle tests for manager.supervisor.MountSupervisor using a fake FUSE
backend (no root, no FUSE, no aloelite package).

Run standalone:  python3 -m manager.test_supervisor
Or under pytest: the test_* functions create their own temp dirs.
"""

from __future__ import annotations

import os
import stat
import tempfile
import threading
import time

from manager import errors as merr
from manager.engine.store import FilesystemRecord, JsonVolumeStore, VolumeRecord
from manager.engine.supervisor import MountSupervisor


class FakeBackend:
    """Simulates a per-mount FUSE thread + readiness probe + unmount command.

    behavior:
      ok           become ready, run until stop_event, exit cleanly
      never_ready  run until stop_event but never report ready (-> timeout)
      exit_early   exit immediately, no error, never ready (-> MountFailed)
      badkey       raise an exc named BadKey (-> BadPin)
      encreq       raise an exc named EncryptionRequired (-> EncryptionMismatch)
      ignore_stop  become ready, then sleep ignoring stop (-> won't join)
    """

    def __init__(self, behavior: str = "ok") -> None:
        self.behavior = behavior
        self._live: set[str] = set()
        self._lock = threading.Lock()
        self.unmount_calls: list[str] = []

    def runner(self, record, pin, mountpoint, stop_event, sqlite_path=None):
        b = self.behavior
        if b == "badkey":
            raise type("BadKey", (Exception,), {})("wrong pin")
        if b == "encreq":
            raise type("EncryptionRequired", (Exception,), {})("enc mismatch")
        if b == "exit_early":
            return
        if b != "never_ready":
            with self._lock:
                self._live.add(mountpoint)
        if b == "ignore_stop":
            time.sleep(1.0)  # deliberately ignore stop_event
        else:
            while not stop_event.is_set():
                time.sleep(0.01)
        with self._lock:
            self._live.discard(mountpoint)

    def ready(self, mountpoint):
        with self._lock:
            return mountpoint in self._live

    def unmount_cmd(self, mountpoint):
        self.unmount_calls.append(mountpoint)


def _mk(tmp, behavior="ok", **kw):
    store = JsonVolumeStore(f"{tmp}/volumes.json")
    fb = FakeBackend(behavior)
    sup = MountSupervisor(
        store,
        aloelite_root=tmp,
        mnt_dir=tmp,
        fuse_runner=fb.runner,
        ready_probe=fb.ready,
        unmount_cmd=fb.unmount_cmd,
        ready_timeout=0.5,
        join_timeout=0.3,
        poll_interval=0.02,
        **kw,
    )
    store.put_fs(
        FilesystemRecord(
            id="fs1",
            display_name="vol1",
            sqlite_path=f"{tmp}/v1.sqlite",
            created_at=time.time(),
        )
    )
    rec = VolumeRecord(
        id="v1",
        name="vol1",
        fs_id="fs1",
        encrypted=False,
        created_at=time.time(),
        mounted=False,
        mountpoint=None,
    )
    return store, fb, sup, rec


def test_mount_success(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "ok")
    mp = sup.mount(rec, None)
    assert mp == f"{tmp_path}/v1"
    assert sup.is_active(mp) is True
    sup.unmount(rec)
    assert sup.is_active(mp) is False
    print("  ok: mount becomes ready, unmount tears down")


def test_already_mounted(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "ok")
    sup.mount(rec, None)
    try:
        sup.mount(rec, None)
        assert False, "expected AlreadyMounted"
    except merr.AlreadyMounted:
        pass
    sup.unmount(rec)
    print("  ok: double mount raises AlreadyMounted")


def test_bad_pin(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "badkey")
    try:
        sup.mount(rec, b"nope")
        assert False, "expected BadPin"
    except merr.BadPin:
        pass
    assert sup._threads == {}, "reservation must be rolled back"
    print("  ok: BadKey -> BadPin, reservation rolled back")


def test_encryption_mismatch(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "encreq")
    try:
        sup.mount(rec, None)
        assert False, "expected EncryptionMismatch"
    except merr.EncryptionMismatch:
        pass
    print("  ok: EncryptionRequired -> EncryptionMismatch")


def test_exit_before_ready(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "exit_early")
    try:
        sup.mount(rec, None)
        assert False, "expected MountFailed"
    except merr.MountFailed:
        pass
    assert sup._threads == {}
    print("  ok: early clean exit -> MountFailed")


def test_mount_timeout(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "never_ready")
    t0 = time.monotonic()
    try:
        sup.mount(rec, None)
        assert False, "expected MountTimeout"
    except merr.MountTimeout:
        pass
    assert time.monotonic() - t0 >= 0.5, "should wait the full ready_timeout"
    assert sup._threads == {}, "reservation cleaned up after timeout"
    assert fb.unmount_calls, "unmount command issued during rollback"
    print("  ok: never-ready -> MountTimeout, cleaned up")


def test_unmount_not_mounted(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "ok")
    try:
        sup.unmount(rec)
        assert False, "expected NotMounted"
    except merr.NotMounted:
        pass
    print("  ok: unmount when not mounted raises NotMounted")


def test_pending_unmount_on_join_failure(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "ignore_stop")
    mp = sup.mount(rec, None)  # becomes ready, then ignores stop
    sup.unmount(rec)  # join times out (0.3s < 1.0s sleep)
    assert mp in store.list_pending_unmounts(), "should record a pending unmount"
    assert sup._threads == {}, "thread entry cleared even when join fails"
    print("  ok: non-joining thread -> pending unmount recorded")


def test_auto_mount_all(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "ok")
    rec.auto_mount = True
    store.put(rec)
    mounted = sup.auto_mount_all(log=lambda *a: None)
    assert mounted == [f"{tmp_path}/v1"]
    assert store.get("v1").mounted is True
    sup.unmount(store.get("v1"))
    print("  ok: auto_mount_all mounts flagged volumes")


def test_auto_mount_missing_pin_env_skips(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "ok")
    rec.auto_mount = True
    rec.encrypted = True
    rec.pin_env = "ALOE_TEST_PIN_DOES_NOT_EXIST"
    store.put(rec)
    logged = []
    mounted = sup.auto_mount_all(log=lambda msg, *a: logged.append(msg % a))
    assert mounted == [] and logged, "failure logged, startup not aborted"
    assert store.get("v1").mounted is False
    print("  ok: auto-mount failure is logged and skipped")


def test_recover_stale_direct(tmp_path):
    from manager.engine.preflight import recover_stale_mounts

    store, fb, sup, rec = _mk(tmp_path, "ok")
    rec.mounted = True
    rec.frontend = "direct"
    store.put(rec)
    results = recover_stale_mounts(store)
    assert any("stale direct" in r.name for r in results)
    got = store.get("v1")
    assert got.mounted is False and got.frontend is None
    assert fb.unmount_calls == []  # no fusermount for a direct record
    print("  ok: stale direct session cleared at startup")


def test_shutdown_stops_all(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "ok")
    sup.mount(rec, None)
    rec.mounted = True
    rec.mountpoint = sup.mountpoint_for(rec)
    store.put(rec)
    sup.shutdown()
    assert sup._threads == {}
    assert store.get("v1").mounted is False, "shutdown clears mounted flag"
    print("  ok: shutdown stops mounts and clears flags")


# -- a drive's mount: a directory, and the volumes mounted under it ----------
def _drive_mounted(store, sup, name="drive"):
    """What the API does: make the directory, and say so on the drive."""
    path = sup.mount_drive(name)
    fsr = store.get_fs("fs1")
    fsr.mount_name, fsr.mountpoint = name, path
    store.put_fs(fsr)
    return path


def test_drive_mount_is_a_directory_volumes_are_mounted_under(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "ok")
    path = _drive_mounted(store, sup)
    assert path == f"{tmp_path}/drive"
    assert os.path.isdir(path) and not fb.ready(path), "a directory, no session"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o755

    mp = sup.mount(rec, None, mp_path="vol", under="drive")

    assert mp == f"{tmp_path}/drive/vol"
    assert sup.is_active(mp) is True
    rec.mounted, rec.mountpoint = True, mp
    sup.unmount(rec)
    assert os.listdir(path) == [], "the volume's directory goes with its mount"
    sup.unmount_drive(path)
    assert not os.path.exists(path)
    print("  ok: a volume mounts under its drive's directory")


def test_drive_mount_bad_names(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "ok")
    before = sorted(os.listdir(tmp_path))
    attempts = [
        (sup.mount_drive, (name,), {})
        for name in ("../out", "a/b", ".hidden", "", None)
    ]
    # under=None is "no drive", so it is not among the bad names here
    attempts += [
        (sup.mount, (rec, None), {"mp_path": "vol", "under": name})
        for name in ("../out", "a/b", ".hidden", "")
    ]
    for call, args, kwargs in attempts:
        try:
            call(*args, **kwargs)
        except merr.BadMountName:
            continue
        raise AssertionError(f"{args} {kwargs} was taken as a drive's name")
    assert sorted(os.listdir(tmp_path)) == before, "nothing made, in or out"
    print("  ok: a drive's name is one directory name")


def test_no_volume_is_mounted_over_a_drives_directory(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "ok")
    path = _drive_mounted(store, sup)
    try:
        sup.mount(rec, None, mp_path="drive")
    except merr.AlreadyMounted:
        pass
    else:
        raise AssertionError("mounted a volume over a drive's directory")
    assert not fb.ready(path)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o755, "left as it was"
    print("  ok: a drive's directory is never mounted over")


def test_drive_mount_does_not_take_a_directory_in_use(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "ok")
    # where a volume is mounted
    sup.mount(rec, None, mp_path="taken")
    # and one that holds something nobody here put there
    os.mkdir(f"{tmp_path}/theirs")
    open(f"{tmp_path}/theirs/file", "w").close()
    for name in ("taken", "theirs"):
        try:
            sup.mount_drive(name)
        except merr.AlreadyMounted:
            continue
        raise AssertionError(f"took over {name}")
    assert os.listdir(f"{tmp_path}/theirs") == ["file"]
    # an empty one, left by a run that did not shut down, is taken over
    os.mkdir(f"{tmp_path}/left", 0o700)
    assert sup.mount_drive("left") == f"{tmp_path}/left"
    assert stat.S_IMODE(os.stat(f"{tmp_path}/left").st_mode) == 0o755
    sup.shutdown()
    print("  ok: a directory in use is not a drive's mount")


def test_unmount_drive_keeps_a_directory_that_still_holds_a_volume(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "ok")
    path = _drive_mounted(store, sup)
    mp = sup.mount(rec, None, mp_path="vol", under="drive")
    sup.unmount_drive(path)
    assert sup.is_active(mp) is True, "the volume is still served"
    sup.shutdown()
    print("  ok: unmount_drive never pulls a directory from under a volume")


def test_shutdown_ends_a_drives_mount(tmp_path):
    store, fb, sup, rec = _mk(tmp_path, "ok")
    path = _drive_mounted(store, sup)
    rec.mountpoint = sup.mount(rec, None, mp_path="vol", under="drive")
    rec.mounted = True
    store.put(rec)
    sup.shutdown()
    fsr = store.get_fs("fs1")
    assert (fsr.mount_name, fsr.mountpoint) == (None, None)
    assert store.get("v1").mounted is False
    assert not os.path.exists(path)
    print("  ok: shutdown removes a drive's directory and clears its record")


def test_recover_stale_drive_mount(tmp_path):
    """A drive manager that was killed leaves the record and the directories.
    The next start clears both, and keeps a directory that holds data."""
    from manager.engine import preflight
    from manager.engine.preflight import recover_stale_mounts

    store, fb, sup, rec = _mk(tmp_path, "ok")
    path = _drive_mounted(store, sup)
    os.mkdir(f"{path}/vol")  # where a volume was mounted
    rec.mounted, rec.mountpoint, rec.frontend = True, f"{path}/vol", "fuse"
    store.put(rec)

    real, preflight._lazy_unmount = preflight._lazy_unmount, fb.unmount_cmd
    try:  # no fusermount3 here: the dead volume's unmount is recorded instead
        results = recover_stale_mounts(store)
    finally:
        preflight._lazy_unmount = real

    assert fb.unmount_calls == [f"{path}/vol"]
    assert any(r.name == "stale drive mount fs1" for r in results)
    fsr = store.get_fs("fs1")
    assert (fsr.mount_name, fsr.mountpoint) == (None, None)
    assert store.get("v1").mounted is False
    assert not os.path.exists(path)

    # the same, with a file somebody put in the directory meanwhile
    path = _drive_mounted(store, sup, "kept")
    open(f"{path}/theirs", "w").close()
    recover_stale_mounts(store)
    assert store.get_fs("fs1").mountpoint is None
    assert os.listdir(path) == ["theirs"], "data is never removed"
    print("  ok: a stale drive mount is cleared at startup")


def main():
    tests = [
        v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)
    ]
    print(f"running {len(tests)} supervisor tests\n")
    for fn in tests:
        with tempfile.TemporaryDirectory() as tmp:
            print(f"{fn.__name__}:")
            fn(tmp)
    print("\nall supervisor tests passed ✓")


if __name__ == "__main__":
    main()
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
