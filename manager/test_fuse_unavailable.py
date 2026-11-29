"""
A FUSE mount on a host that cannot make one (issue #20): the mount routes
answer 503 with a JSON error, as manager/api-spec.yaml promises, and make
nothing on the host; and a rollback on such a host keeps its first error.
"""

from __future__ import annotations

import os

import pytest

import manager.engine.supervisor as msup
from manager.api import create_app
from manager.config import Config
from manager.engine import preflight
from manager.engine.direct import DirectSessionRegistry
from manager.engine.store import JsonVolumeStore
from manager.engine.supervisor import MountSupervisor
from manager.engine.test_supervisor import FakeBackend

_H = {"X-Aloelite": "1"}
_MISSING = "FUSE is unavailable on this host: fusermount3 is not installed"


@pytest.fixture
def manager(tmp_path, monkeypatch):
    """A drive manager whose supervisor is the real one, defaults and all,
    on a host that lacks FUSE."""
    monkeypatch.setattr(msup, "fuse_missing", lambda: _MISSING)
    store = JsonVolumeStore(str(tmp_path / "store.json"))
    registry = DirectSessionRegistry()
    supervisor = MountSupervisor(
        store, aloelite_root=str(tmp_path), mnt_dir=str(tmp_path / "mnt")
    )
    app = create_app(
        store,
        supervisor=supervisor,
        registry=registry,
        aloelite_root=str(tmp_path),
        config=Config({}),
    )
    app.testing = True
    yield app.test_client(), store, tmp_path / "mnt"
    supervisor.shutdown()
    registry.shutdown()
    store.close()


def test_a_volume_mount_without_mode_answers_503(manager):
    c, store, mnt = manager
    vid = c.post("/volumes", json={"name": "photos"}, headers=_H).json["id"]

    r = c.post(f"/volumes/{vid}/mount", json={}, headers=_H)

    assert r.status_code == 503
    assert r.json == {"error": _MISSING}
    assert not store.get(vid).mounted
    assert not mnt.exists() or os.listdir(mnt) == []


def test_policy_says_the_host_cannot_mount_and_what_it_lacks(manager):
    """What the page reads so as not to offer a mount (GET /policy)."""
    c, _store, _mnt = manager

    r = c.get("/policy")

    assert r.json["host_mount"] == {"allowed": False, "missing": _MISSING}


def test_policy_says_a_host_with_fuse_can_mount(tmp_path):
    """Asked on each request: FUSE that arrives is reported without a restart."""
    store = JsonVolumeStore(str(tmp_path / "store.json"))
    lacks = [_MISSING]
    supervisor = MountSupervisor(
        store,
        aloelite_root=str(tmp_path),
        mnt_dir=str(tmp_path / "mnt"),
        fuse_check=lambda: lacks[0],
    )
    app = create_app(
        store, supervisor=supervisor, aloelite_root=str(tmp_path), config=Config({})
    )
    app.testing = True
    c = app.test_client()
    try:
        assert c.get("/policy").json["host_mount"]["allowed"] is False

        lacks[0] = None

        assert c.get("/policy").json["host_mount"] == {"allowed": True, "missing": None}
    finally:
        supervisor.shutdown()
        store.close()


def test_a_direct_attach_still_works(manager):
    c, store, _ = manager
    vid = c.post("/volumes", json={"name": "photos"}, headers=_H).json["id"]

    r = c.post(f"/volumes/{vid}/mount", json={"mode": "direct"}, headers=_H)

    assert r.status_code == 200, r.json
    assert store.get(vid).mounted


def test_a_drive_mount_answers_503_and_makes_no_directory(manager):
    c, store, mnt = manager
    vid = c.post("/volumes", json={"name": "photos"}, headers=_H).json["id"]
    fid = store.get(vid).fs_id

    r = c.post(f"/filesystems/{fid}/mount", json={"name": "family"}, headers=_H)

    assert r.status_code == 503
    assert r.json == {"error": _MISSING}
    assert not (mnt / "family").exists()
    assert not store.get_fs(fid).mountpoint


def test_a_rollback_without_fusermount3_keeps_the_first_error(tmp_path, monkeypatch):
    """The issue's traceback: the mount failed, and the rollback's
    fusermount3 call raised FileNotFoundError over it."""
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    store = JsonVolumeStore(str(tmp_path / "store.json"))
    backend = FakeBackend("exit_early")
    supervisor = MountSupervisor(
        store,
        aloelite_root=str(tmp_path),
        mnt_dir=str(tmp_path / "mnt"),
        fuse_runner=backend.runner,
        ready_probe=backend.ready,
        ready_timeout=1.0,
        poll_interval=0.01,
    )
    app = create_app(
        store, supervisor=supervisor, aloelite_root=str(tmp_path), config=Config({})
    )
    app.testing = True
    c = app.test_client()
    try:
        vid = c.post("/volumes", json={"name": "photos"}, headers=_H).json["id"]

        r = c.post(f"/volumes/{vid}/mount", json={}, headers=_H)

        assert r.status_code == 500
        assert "error" in r.json
    finally:
        supervisor.shutdown()
        store.close()


def test_fuse_missing_names_what_is_missing(monkeypatch):
    monkeypatch.setattr(preflight.os.path, "exists", lambda p: True)
    monkeypatch.setattr(preflight.shutil, "which", lambda name: None)
    assert preflight.fuse_missing() == _MISSING

    monkeypatch.setattr(preflight.os.path, "exists", lambda p: p != "/dev/fuse")
    assert preflight.fuse_missing() == "FUSE is unavailable on this host: no /dev/fuse"


def test_lazy_unmount_tolerates_a_missing_fusermount3(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    preflight._lazy_unmount(str(tmp_path / "nothing-here"))
