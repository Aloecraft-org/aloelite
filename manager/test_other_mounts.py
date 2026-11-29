# ./manager/test_other_mounts.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
A mount the drive manager did not start: a FUSE daemon run beside it, another
program. The lists say so on the volume (`other_mounts`), so the page can
show it as in use; a mount whose holder is provably gone is not counted, and
the next attach retires it. The drive manager names itself as the holder of
its own mounts, so that a killed one does not hold a volume for ever.

The other holder is a real second process, because whether a holder is gone
is asked of the kernel (aloelite/holder.py).
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys

import pytest

from aloelite.aloelite import Aloelite
from aloelite.holder import identity
from manager.api import create_app
from manager.config import Config
from manager.engine.direct import (
    FRONTEND_FUSE,
    DirectSessionRegistry,
    mounts_of_others,
)
from manager.engine.store import JsonVolumeStore

_H = {"X-Aloelite": "1"}

# Mounts argv[2] in the drive argv[1] as a FUSE daemon would (holder and all),
# says so, and holds the mount until its stdin closes or it is killed.
_HOLD = """
import sys
from aloelite.aloelite import Aloelite
from aloelite.holder import identity

fs = Aloelite(sys.argv[1])
fs.mount(sys.argv[2], holder=identity())
print("held", flush=True)
sys.stdin.read()
"""


@pytest.fixture
def host(tmp_path):
    """(client, store, registry) for a drive manager with one drive of two
    plain volumes, `db` and `logs`, neither attached."""
    store = JsonVolumeStore(str(tmp_path / "store.json"))
    registry = DirectSessionRegistry()
    app = create_app(
        store,
        supervisor=None,
        registry=registry,
        aloelite_root=str(tmp_path),
        config=Config({}),
    )
    app.testing = True
    c = app.test_client()
    r = c.post("/volumes", json={"name": "db"}, headers=_H)
    assert r.status_code == 201, r.json
    fid = c.get("/filesystems").json[0]["id"]
    r = c.post("/volumes", json={"name": "logs", "fs_id": fid}, headers=_H)
    assert r.status_code == 201, r.json
    try:
        yield c, store, registry
    finally:
        registry.shutdown()
        store.close()


def _drive(store) -> str:
    return store.list_fs()[0].sqlite_path


def _others(c) -> dict[str, int]:
    """volume name -> other_mounts, which both lists must agree on."""
    flat = {v["name"]: v["other_mounts"] for v in c.get("/volumes").json}
    nested = {
        v["name"]: v["other_mounts"]
        for f in c.get("/filesystems").json
        for v in f["volumes"]
    }
    assert flat == nested
    return flat


def _attach(c, name: str) -> str:
    vid = next(v["id"] for v in c.get("/volumes").json if v["name"] == name)
    r = c.post(f"/volumes/{vid}/mount", json={"mode": "direct"}, headers=_H)
    assert r.status_code == 200, r.json
    return vid


@pytest.fixture
def other_process(host):
    """hold(name) -> a second process that has mounted the volume."""
    _c, store, _registry = host
    started = []

    def hold(name: str) -> subprocess.Popen:
        p = subprocess.Popen(
            [sys.executable, "-c", _HOLD, _drive(store), name],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        started.append(p)
        assert p.stdout.readline().strip() == "held"
        return p

    yield hold
    for p in started:
        if p.poll() is None:
            p.kill()
        p.wait(timeout=10)
        p.stdin.close()
        p.stdout.close()


def test_a_mount_another_process_holds_is_counted_on_its_volume(host, other_process):
    c, _store, _registry = host
    assert _others(c) == {"db": 0, "logs": 0}

    other_process("db")

    assert _others(c) == {"db": 1, "logs": 0}
    by_name = {v["name"]: v for v in c.get("/volumes").json}
    # the drive manager did not attach it, and does not claim to have
    assert by_name["db"]["mounted"] is False and by_name["db"]["attached"] is False


def test_a_killed_holder_is_not_counted_and_the_next_attach_retires_it(
    host, other_process
):
    c, store, _registry = host
    p = other_process("db")
    assert _others(c)["db"] == 1

    p.send_signal(signal.SIGKILL)  # it never unmounts, and its mount has no lease
    p.wait(timeout=10)

    with Aloelite(_drive(store), ensure_schema=False) as fs:
        assert len(fs.list_mounts()) == 1  # the row is still there, and valid
    assert _others(c)["db"] == 0

    _attach(c, "db")

    with Aloelite(_drive(store), ensure_schema=False) as fs:
        holders = [m.holder for m in fs.list_mounts()]
    assert holders == [identity()]  # the dead one is retired; this one is ours


def test_the_drive_manager_holds_its_own_mounts_and_does_not_count_them(host):
    c, store, registry = host

    _attach(c, "db")

    with Aloelite(_drive(store), ensure_schema=False) as fs:
        mounts = fs.list_mounts()
    assert [m.holder for m in mounts] == [identity()]
    assert {m.id for m in mounts} == registry.mount_ids()
    assert _others(c) == {"db": 0, "logs": 0}


def test_a_mount_whose_lease_ran_out_is_not_counted(host):
    c, store, registry = host
    with Aloelite(_drive(store)) as fs:  # this process, so the holder is alive
        fs.mount("db", ttl_ms=60_000, holder=identity())
        assert mounts_of_others(_drive(store), registry.mount_ids()) == {"db": 1}
        assert _others(c)["db"] == 1
        fs.mount("logs", ttl_ms=0, holder=identity())
        assert _others(c) == {"db": 1, "logs": 0}


def test_a_volume_this_drive_manager_mounted_on_the_host_counts_none(host):
    """Its mount child holds a mount of its own, which is not somebody
    else's: the page already shows that volume as mounted."""
    c, store, _registry = host
    with Aloelite(_drive(store)) as fs:
        fs.mount("db", ttl_ms=60_000, holder=identity())  # as the child's would be
        assert _others(c)["db"] == 1
        rec = next(r for r in store.list() if r.name == "db")
        rec.mounted, rec.frontend = True, FRONTEND_FUSE
        rec.mountpoint = "/mnt/aloelite/db"
        store.put(rec)

        assert _others(c)["db"] == 0


def test_a_drive_nobody_has_open_is_not_opened(host):
    """Asking must not leave a write-ahead log beside a drive at rest."""
    c, store, registry = host
    path = _drive(store)
    assert not os.path.exists(path + "-shm")

    assert _others(c) == {"db": 0, "logs": 0}

    assert not os.path.exists(path + "-wal") and not os.path.exists(path + "-shm")
    assert mounts_of_others(path, registry.mount_ids()) == {}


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
