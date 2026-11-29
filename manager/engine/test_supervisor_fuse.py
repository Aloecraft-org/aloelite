# ./manager/engine/test_supervisor_fuse.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
The supervisor's real path: several volumes mounted through FUSE at once,
each in its own child process.

Self-skipping: needs /dev/fuse, fusermount3, and pyfuse3. The lifecycle
itself, without FUSE, is test_supervisor.py.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.fuse

if not os.path.exists("/dev/fuse"):
    pytest.skip("/dev/fuse not available", allow_module_level=True)
if shutil.which("fusermount3") is None:
    pytest.skip("fusermount3 not installed", allow_module_level=True)
pytest.importorskip("pyfuse3", reason="pyfuse3 not installed (aloelite[fuse])")

from manager import errors as merr  # noqa: E402
from manager.engine.store import (  # noqa: E402
    FilesystemRecord,
    JsonVolumeStore,
    VolumeRecord,
)
from manager.engine.supervisor import MountSupervisor  # noqa: E402

_TIMEOUT_S = 5.0
_REPO = Path(__file__).resolve().parents[2]


def _run(cmd: str) -> str:
    """A shell command against a mount, bounded: a hung mount is a failure,
    not a hung test run."""
    out = subprocess.run(
        cmd, shell=True, capture_output=True, text=True, timeout=_TIMEOUT_S
    )
    return (out.stdout + out.stderr).strip()


@pytest.fixture
def sup(tmp_path):
    store = JsonVolumeStore(str(tmp_path / "volumes.json"))
    s = MountSupervisor(
        store,
        aloelite_root=str(tmp_path),
        mnt_dir=str(tmp_path / "mnt"),
        allow_other=False,
        ready_timeout=10.0,
    )
    yield s, store, tmp_path
    s.shutdown()


def _volume(store, tmp_path, name, *, fs_id=None):
    fs_id = fs_id or f"fs-{name}"
    if store.get_fs(fs_id) is None:
        store.put_fs(
            FilesystemRecord(
                id=fs_id,
                display_name=fs_id,
                sqlite_path=str(tmp_path / f"{fs_id}.sqlite"),
                created_at=time.time(),
            )
        )
    rec = VolumeRecord(
        id=f"vol-{name}",
        name=name,
        fs_id=fs_id,
        encrypted=False,
        created_at=time.time(),
        mounted=False,
        mountpoint=None,
    )
    store.put(rec)
    return rec


def _children_holding(sqlite_path):
    """The mount children that have this volume's file open."""
    out = subprocess.run(
        ["pgrep", "-f", "manager.engine.mount_child"], capture_output=True, text=True
    )
    pids = []
    for pid in map(int, out.stdout.split()):
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
            if any(os.readlink(f"/proc/{pid}/fd/{fd}") == sqlite_path for fd in fds):
                pids.append(pid)
        except OSError:
            pass
    return pids


def test_two_mounts_serve_side_by_side_and_unmount_independently(sup):
    s, store, tmp = sup
    a = s.mount(_volume(store, tmp, "a"), None)
    b = s.mount(_volume(store, tmp, "b"), None)
    assert _run(f"echo A > {a}/f && cat {a}/f") == "A"
    assert _run(f"echo B > {b}/f && cat {b}/f") == "B"
    # the first mount still answers once the second is up (it froze before)
    assert _run(f"cat {a}/f") == "A"
    s.unmount(store.get("vol-a"))
    assert _run(f"cat {b}/f") == "B"
    assert not os.path.ismount(a)


def test_two_volumes_of_one_file_write_at_once(sup):
    s, store, tmp = sup
    a = s.mount(_volume(store, tmp, "a", fs_id="shared"), None)
    b = s.mount(_volume(store, tmp, "b", fs_id="shared"), None)
    out = _run(
        f"(dd if=/dev/zero of={a}/big bs=64k count=160 2>&1 &"
        f" dd if=/dev/zero of={b}/big bs=64k count=160 2>&1; wait)"
    )
    assert "error" not in out.lower(), out
    assert os.path.getsize(f"{a}/big") == os.path.getsize(f"{b}/big") == 160 * 65536


def test_a_killed_mount_leaves_the_others_serving(sup):
    s, store, tmp = sup
    a = s.mount(_volume(store, tmp, "a"), None)
    b = s.mount(_volume(store, tmp, "b"), None)
    _run(f"echo B > {b}/f")
    (victim,) = _children_holding(str(tmp / "fs-a.sqlite"))
    os.kill(victim, signal.SIGKILL)
    time.sleep(0.5)
    assert _run(f"cat {b}/f") == "B"
    assert not s.is_active(a)
    s.unmount(store.get("vol-a"))
    # and a can come straight back (its dead holder is retired, #15)
    a = s.mount(store.get("vol-a"), None)
    assert _run(f"ls {a}") == ""


_MANAGER_THAT_DIES = """
import os, signal, sys
from manager.engine.store import FilesystemRecord, JsonVolumeStore, VolumeRecord
from manager.engine.supervisor import MountSupervisor
w = sys.argv[1]
st = JsonVolumeStore(w + "/volumes.json")
st.put_fs(FilesystemRecord("f", "f", w + "/f.sqlite", 0.0))
for n in "ab":
    st.put(VolumeRecord(n, n, "f", False, 0.0, False, None))
s = MountSupervisor(st, aloelite_root=w, mnt_dir=w + "/mnt", allow_other=False)
for n in "ab":
    s.mount(st.get(n), None)
os.kill(os.getpid(), signal.SIGKILL)
"""


def test_no_mount_outlives_a_killed_manager(tmp_path):
    """The children read their stdin to EOF, which the kernel delivers when
    the manager dies however it dies: each then unmounts and exits."""
    subprocess.run(
        [sys.executable, "-c", _MANAGER_THAT_DIES, str(tmp_path)],
        timeout=30,
        cwd=_REPO,
    )
    deadline = time.monotonic() + _TIMEOUT_S
    while time.monotonic() < deadline:
        with open("/proc/mounts") as fh:
            if str(tmp_path) not in fh.read():
                break
        time.sleep(0.1)
    for name in "ab":
        assert not os.path.ismount(tmp_path / "mnt" / name)


def test_a_wrong_pin_is_reported_from_the_child(sup):
    s, store, tmp = sup
    rec = _volume(store, tmp, "enc")
    mp = s.mount(rec, b"right-pin")
    s.unmount(store.get("vol-enc"))
    assert not os.path.ismount(mp)
    with pytest.raises(merr.BadPin):
        s.mount(store.get("vol-enc"), b"wrong-pin")


def test_a_drives_volumes_are_subdirectories_of_its_directory(sup):
    """A drive's mount is a directory. Each volume under it is a FUSE mount
    and a process of its own, so one going leaves the other serving."""
    s, store, tmp = sup
    a = _volume(store, tmp, "a", fs_id="drive")
    b = _volume(store, tmp, "b", fs_id="drive")
    drive = s.mount_drive("photos")
    a.mountpoint = s.mount(a, None, mp_path="a", under="photos")
    b.mountpoint = s.mount(b, None, mp_path="b", under="photos")
    assert (a.mountpoint, b.mountpoint) == (f"{drive}/a", f"{drive}/b")
    assert os.path.ismount(a.mountpoint) and os.path.ismount(b.mountpoint)
    assert not os.path.ismount(drive)

    assert _run(f"echo A > {drive}/a/f && echo B > {drive}/b/f") == ""
    assert _run(f"cd {drive} && ls && cat a/f b/f") == "a\nb\nA\nB"
    assert len(_children_holding(str(tmp / "drive.sqlite"))) == 2

    s.unmount(a)
    assert not os.path.exists(a.mountpoint)
    assert _run(f"cat {drive}/b/f") == "B"
    # the drive's directory stays while a volume is still under it
    s.unmount_drive(drive)
    assert _run(f"cat {drive}/b/f") == "B"
    s.unmount(b)
    s.unmount_drive(drive)
    assert not os.path.exists(drive)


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
