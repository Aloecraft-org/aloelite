"""
GET /health/status: the drive manager's running state, which the page's
status bar reads. It says what is on and since when, and keeps where things
are on the host for an admin once sign-in is on.
"""

from __future__ import annotations

import time

import pytest

import manager.__main__ as entry
from manager import users as musers
from manager.api import create_app
from manager.config import Config
from manager.engine import preflight
from manager.engine.direct import DirectSessionRegistry
from manager.engine.store import JsonVolumeStore
from manager.statedb import open_state
from manager.users import hash_password

_H = {"X-Aloelite": "1"}
_ADMIN = ("root", "correct horse battery")
_USER = ("sam", "a long enough password")


@pytest.fixture(autouse=True)
def _cheap_hashes(monkeypatch):
    monkeypatch.setattr(musers, "SCRYPT_LOG2_N", 4)


@pytest.fixture
def host(tmp_path):
    """host(sign_in=False, **create_app arguments) is an app over one data
    directory."""
    store = JsonVolumeStore(str(tmp_path / "store.json"))
    registries = []

    def make(sign_in: bool = False, **kw):
        values = {}
        if sign_in:
            values["admin.username"] = _ADMIN[0]
            values["admin.password_hash"] = hash_password(_ADMIN[1])
        # said, not read from an environment another test may have left set
        kw.setdefault("webdav", False)
        kw.setdefault("s3", False)
        registries.append(DirectSessionRegistry())
        app = create_app(
            store,
            supervisor=None,
            registry=registries[-1],
            aloelite_root=str(tmp_path),
            config=Config(values),
            **kw,
        )
        app.testing = True
        return app

    try:
        yield make
    finally:
        for registry in registries:
            registry.shutdown()
        store.close()


def _signed_in(app, who=_ADMIN):
    client = app.test_client()
    r = client.post(
        "/session", json={"username": who[0], "password": who[1]}, headers=_H
    )
    assert r.status_code == 200, r.json
    return client


def test_it_says_what_runs_and_what_is_on(host, tmp_path):
    before = time.time()
    r = host().test_client().get("/health/status")
    assert r.status_code == 200
    s = r.json
    assert isinstance(s["version"], str) and s["version"]
    assert before <= s["started"] <= time.time()
    assert s["checkout"] is None or set(s["checkout"]) == {"branch", "commit"}
    assert s["mounts"] == {
        "on": False,
        "missing": "this drive manager makes no host mounts",
        "dir": None,
    }
    assert s["webdav"] == {"on": False}
    assert s["s3"] == {"on": False}
    assert s["sign_in"] == {"on": False}
    assert s["data_dir"] == str(tmp_path)
    # only the drive manager's own entrypoint knows where it listens
    assert s["address"] is None


def test_the_hosts_switches_show(host):
    s = host(webdav=True).test_client().get("/health/status").json
    assert s["webdav"] == {"on": True}


def test_where_it_listens_is_what_the_entrypoint_recorded(host):
    app = host()
    listen = {"host": "127.0.0.1", "port": 8080, "tls": None, "local": True}
    app.config["LISTEN"] = listen
    assert app.test_client().get("/health/status").json["address"] == listen


def test_started_is_the_same_until_the_drive_manager_starts_again(host):
    app = host()
    c = app.test_client()
    first = c.get("/health/status").json["started"]
    assert c.get("/health/status").json["started"] == first
    time.sleep(0.01)
    again = host().test_client().get("/health/status").json["started"]
    assert again > first


def test_with_sign_in_on_it_wants_a_session_and_the_host_is_for_admins(host, tmp_path):
    app = host(sign_in=True)
    app.config["LISTEN"] = {
        "host": "0.0.0.0",
        "port": 8080,
        "tls": None,
        "local": False,
    }
    assert app.test_client().get("/health/status").status_code == 401
    # /health itself stays open
    assert app.test_client().get("/health").status_code == 200

    admin = _signed_in(app)
    s = admin.get("/health/status").json
    assert s["sign_in"] == {"on": True}
    assert s["data_dir"] == str(tmp_path)
    assert s["address"]["host"] == "0.0.0.0"

    made = admin.post(
        "/users", json={"username": _USER[0], "password": _USER[1]}, headers=_H
    )
    assert made.status_code == 201, made.json
    s = _signed_in(app, _USER).get("/health/status").json
    assert s["data_dir"] is None and s["address"] is None
    assert s["mounts"]["dir"] is None
    assert s["version"]


# -- the entrypoint: direct-only mode makes no mounts, and says so ----------
def test_direct_only_says_mounts_are_off_and_refuses_one(monkeypatch, tmp_path):
    monkeypatch.setenv("ALOELITE_DIRECT_ONLY", "1")
    monkeypatch.delenv(preflight.MNT_ENV, raising=False)
    monkeypatch.setattr(entry, "ALOELITE_ROOT", str(tmp_path))
    store = JsonVolumeStore(str(tmp_path / "store.json"))
    state = open_state(str(tmp_path / "state.sqlite"))
    registry = DirectSessionRegistry()
    _store, supervisor, app = entry.build(
        store=store, registry=registry, config=Config({}), state=state
    )
    try:
        c = app.test_client()
        s = c.get("/health/status").json
        assert s["mounts"] == {"on": False, "missing": entry.MOUNTS_OFF, "dir": None}
        assert c.get("/policy").json["host_mount"] == {
            "allowed": False,
            "missing": entry.MOUNTS_OFF,
        }
        made = c.post(
            "/filesystems",
            json={"display_name": "photos", "volumes": [{"name": "main"}]},
            headers=_H,
        )
        assert made.status_code == 201, made.json
        r = c.post(f"/filesystems/{made.json['id']}/mount", json={}, headers=_H)
        assert r.status_code == 503 and r.json["error"] == entry.MOUNTS_OFF
    finally:
        supervisor.shutdown()
        registry.shutdown()
        state.close()
        store.close()
