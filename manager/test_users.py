"""
Users and sign-in: off unless the host configures an admin, and once on,
every route answers 401 without a session except the ones the spec marks
`session: open`.

The last point is checked against manager/api-spec.yaml route by route, so a
route added later cannot forget the gate, and the spec cannot claim a route
is open (or admin-only) when it is not.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from aloelite._sqlite import sqlite3
from manager import config as mconfig
from manager import users as musers
from manager.api import create_app
from manager.config import Config, ConfigError
from manager.engine.direct import DirectSessionRegistry
from manager.engine.store import JsonVolumeStore
from manager.statedb import open_state
from manager.users import COOKIE, Users, hash_password

_SPEC = yaml.safe_load((Path(__file__).resolve().parent / "api-spec.yaml").read_text())
_H = {"X-Aloelite": "1"}
_ADMIN = ("root", "correct horse battery")


@pytest.fixture(autouse=True)
def _cheap_hashes(monkeypatch):
    """A real scrypt cost makes this file take a minute for no extra proof."""
    monkeypatch.setattr(musers, "SCRYPT_LOG2_N", 4)


def _config(**extra) -> Config:
    values = {
        "admin.username": _ADMIN[0],
        "admin.password_hash": hash_password(_ADMIN[1]),
    }
    values.update(extra)
    return Config(values)


@pytest.fixture
def app(tmp_path):
    store = JsonVolumeStore(str(tmp_path / "store.json"))
    registry = DirectSessionRegistry()
    app = create_app(
        store,
        supervisor=None,
        registry=registry,
        aloelite_root=str(tmp_path),
        config=_config(),
    )
    app.testing = True
    try:
        yield app
    finally:
        registry.shutdown()
        store.close()


def _sign_in(app, name=_ADMIN[0], password=_ADMIN[1]):
    client = app.test_client()
    r = client.post(
        "/session", json={"username": name, "password": password}, headers=_H
    )
    assert r.status_code == 200, r.json
    return client


# -- off by default ------------------------------------------------------
def test_sign_in_is_off_without_an_admin(tmp_path):
    store = JsonVolumeStore(str(tmp_path / "store.json"))
    try:
        app = create_app(
            store, supervisor=None, aloelite_root=str(tmp_path), config=Config()
        )
        c = app.test_client()
        assert c.get("/session").json == {"users": False, "user": None}
        assert c.get("/volumes").status_code == 200
        assert c.post("/session", json={}, headers=_H).status_code == 409
        assert c.get("/users").status_code == 409
    finally:
        store.close()


# -- the gate ------------------------------------------------------------
def test_the_page_and_the_session_routes_stay_reachable(app):
    c = app.test_client()
    assert c.get("/").status_code == 200
    assert c.get("/health").status_code == 200
    assert c.get("/session").json == {"users": True, "user": None}


def _concrete(path: str) -> str:
    return (
        path.replace("<vid>", "nope")
        .replace("<fid>", "nope")
        .replace("<name>", "nobody")
    )


@pytest.mark.parametrize(
    "route", _SPEC["routes"], ids=lambda r: f"{r['method']} {r['path']}"
)
def test_every_route_needs_a_session_unless_the_spec_says_open(app, route):
    """No cookie at all. `session: open` routes answer; every other route in
    the spec answers 401 before it looks at anything else."""
    r = app.test_client().open(
        _concrete(route["path"]), method=route["method"], headers=_H, json={}
    )
    gate = {"error": "sign in required"}
    if route.get("session") == "open":
        # (sign-in itself answers 401 for bad credentials, in other words)
        assert not (r.status_code == 401 and r.get_json(silent=True) == gate), (
            "the spec calls this route open"
        )
    else:
        assert r.status_code == 401
        assert r.json == gate


@pytest.mark.parametrize(
    "route",
    [r for r in _SPEC["routes"] if r.get("session") == "admin"],
    ids=lambda r: f"{r['method']} {r['path']}",
)
def test_admin_routes_refuse_an_ordinary_user(app, route):
    admin = _sign_in(app)
    made = admin.post(
        "/users", json={"username": "dana", "password": "longenough"}, headers=_H
    )
    assert made.status_code == 201
    dana = _sign_in(app, "dana", "longenough")
    r = dana.open(_concrete(route["path"]), method=route["method"], headers=_H, json={})
    assert r.status_code == 403
    assert r.json == {"error": "admins only"}


def test_a_state_change_needs_the_custom_header(app):
    c = _sign_in(app)
    assert c.post("/volumes", json={"name": "v"}).status_code == 403
    assert c.post("/volumes", json={"name": "v"}, headers=_H).status_code == 201


# -- signing in and out --------------------------------------------------
def test_sign_in_sets_an_http_only_cookie_and_sign_out_ends_it(app):
    c = app.test_client()
    r = c.post("/session", json={"username": "ROOT", "password": _ADMIN[1]}, headers=_H)
    assert r.status_code == 200
    assert r.json["user"] == {
        "name": "root",
        "admin": True,
        "builtin": True,
        "created_at": None,
        "created_by": None,
    }
    cookie = r.headers["Set-Cookie"]
    assert cookie.startswith(f"{COOKIE}=") and "HttpOnly" in cookie
    assert "SameSite=Lax" in cookie and "Path=/" in cookie
    assert c.get("/volumes").status_code == 200

    assert c.delete("/session", headers=_H).json == {"users": True, "user": None}
    assert c.get("/volumes").status_code == 401


def test_a_wrong_password_and_an_unknown_name_get_the_same_answer(app):
    c = app.test_client()
    wrong = c.post(
        "/session", json={"username": "root", "password": "nope-nope"}, headers=_H
    )
    unknown = c.post(
        "/session", json={"username": "ghost", "password": "nope-nope"}, headers=_H
    )
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json == unknown.json == {"error": "wrong username or password"}


def test_sign_in_needs_the_custom_header(app):
    r = app.test_client().post(
        "/session", json={"username": "root", "password": _ADMIN[1]}
    )
    assert r.status_code == 403


def test_repeated_failures_pause_that_username(app):
    c = app.test_client()
    for _ in range(musers.THROTTLE_AFTER):
        r = c.post("/session", json={"username": "root", "password": "x"}, headers=_H)
        assert r.status_code == 401
    r = c.post("/session", json={"username": "root", "password": _ADMIN[1]}, headers=_H)
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) > 0
    # another name is not paused
    assert (
        c.post(
            "/session", json={"username": "x", "password": "y"}, headers=_H
        ).status_code
        == 401
    )


def _lockout_users(attempts, seconds) -> Users:
    return Users(
        open_state(":memory:"),
        admin=(_ADMIN[0], hash_password(_ADMIN[1])),
        lockout=lambda: (attempts, seconds),
    )


def test_lockout_attempts_of_minus_one_never_pauses():
    users = _lockout_users(musers.FOREVER, 60)
    for _ in range(50):
        with pytest.raises(musers.BadCredentials):
            users.sign_in(_ADMIN[0], "wrong")
    assert users.sign_in(_ADMIN[0], _ADMIN[1])[1].name == _ADMIN[0]


def test_lockout_attempts_and_seconds_are_the_hosts():
    users = _lockout_users(2, 600)
    with pytest.raises(musers.BadCredentials):
        users.sign_in(_ADMIN[0], "wrong")
    with pytest.raises(musers.BadCredentials) as e:
        users.sign_in(_ADMIN[0], "wrong")
    assert e.value.paused == _ADMIN[0]
    with pytest.raises(musers.Throttled) as t:
        users.sign_in(_ADMIN[0], _ADMIN[1])
    assert 590 < t.value.retry_after <= 601


def test_lockout_seconds_of_minus_one_pauses_until_a_new_password():
    users = _lockout_users(1, musers.FOREVER)
    users.add("alice", "a good password")
    with pytest.raises(musers.BadCredentials):
        users.sign_in("alice", "wrong")
    with pytest.raises(musers.Throttled) as t:
        users.sign_in("alice", "a good password")
    assert t.value.retry_after is None
    users.set_password("alice", "another good one")
    assert users.sign_in("alice", "another good one")[1].name == "alice"


def test_a_pause_with_no_end_has_no_retry_after(tmp_path):
    store = JsonVolumeStore(str(tmp_path / "store.json"))
    app = create_app(
        store,
        supervisor=None,
        aloelite_root=str(tmp_path),
        config=_config(**{"signin.lockout_attempts": 1, "signin.lockout_seconds": -1}),
    )
    try:
        c = app.test_client()
        body = {"username": "root", "password": "x"}
        assert c.post("/session", json=body, headers=_H).status_code == 401
        body["password"] = _ADMIN[1]
        r = c.post("/session", json=body, headers=_H)
        assert r.status_code == 429
        assert "Retry-After" not in r.headers
    finally:
        store.close()


def test_lockout_settings_refuse_what_means_nothing():
    for name, bad in (
        ("signin.lockout_attempts", 0),
        ("signin.lockout_attempts", -2),
        ("signin.lockout_seconds", -2),
    ):
        with pytest.raises(ConfigError, match=name):
            mconfig.check(Config({name: bad}))
    mconfig.check(Config({"signin.lockout_attempts": -1, "signin.lockout_seconds": 0}))
    cfg = mconfig.load(None, environ={"ALOELITE_SIGNIN_LOCKOUT_ATTEMPTS": "-1"})
    assert cfg.get("signin.lockout_attempts") == -1


def test_basic_pairs_are_remembered_until_the_password_changes(monkeypatch):
    users = _lockout_users(5, 60)
    users.add("alice", "a good password")
    assert users.check_basic("alice", "a good password").name == "alice"
    calls = []
    real = musers.verify_password
    monkeypatch.setattr(
        musers, "verify_password", lambda *a: calls.append(a) or real(*a)
    )
    users.check_basic("alice", "a good password")
    assert calls == []  # remembered: no scrypt
    monkeypatch.setattr(musers, "verify_password", real)
    users.set_password("alice", "another good one")
    with pytest.raises(musers.BadCredentials):
        users.check_basic("alice", "a good password")
    assert users.check_basic("alice", "another good one").name == "alice"
    users.remove("alice")
    with pytest.raises(musers.BadCredentials):
        users.check_basic("alice", "another good one")


def test_basic_failures_do_not_pause_the_page():
    users = _lockout_users(2, 600)
    for _ in range(2):
        with pytest.raises(musers.BadCredentials):
            users.check_basic(_ADMIN[0], "wrong")
    with pytest.raises(musers.Throttled):
        users.check_basic(_ADMIN[0], _ADMIN[1])
    assert users.sign_in(_ADMIN[0], _ADMIN[1])[1].name == _ADMIN[0]


def test_an_expired_session_is_refused(app):
    c = _sign_in(app)
    app.config["STATE"].run("UPDATE session SET expires_at = 1")
    assert c.get("/volumes").status_code == 401


# -- accounts ------------------------------------------------------------
def test_an_admin_manages_users(app):
    admin = _sign_in(app)
    r = admin.post(
        "/users",
        json={"username": "Dana", "password": "longenough", "admin": False},
        headers=_H,
    )
    assert r.status_code == 201
    assert r.json["name"] == "dana" and r.json["created_by"] == "root"
    assert [u["name"] for u in admin.get("/users").json] == ["root", "dana"]

    # the name is taken, whatever its case
    again = admin.post(
        "/users", json={"username": "DANA", "password": "longenough"}, headers=_H
    )
    assert again.status_code == 409

    dana = _sign_in(app, "dana", "longenough")
    assert dana.get("/session").json["user"]["admin"] is False
    assert dana.get("/volumes").status_code == 200

    assert (
        admin.patch("/users/dana", json={"admin": True}, headers=_H).status_code == 200
    )
    assert dana.get("/users").status_code == 200

    assert admin.delete("/users/dana", headers=_H).json == {"removed": "dana"}
    assert dana.get("/volumes").status_code == 401  # their session went too
    assert admin.delete("/users/dana", headers=_H).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"username": "", "password": "longenough"},
        {"username": "has space", "password": "longenough"},
        {"username": "ok", "password": "short"},
        {"username": "ok"},
    ],
)
def test_a_bad_username_or_password_is_refused(app, body):
    assert _sign_in(app).post("/users", json=body, headers=_H).status_code == 400


def test_the_configured_admin_is_changed_in_the_config_not_here(app):
    admin = _sign_in(app)
    for call in (
        lambda: admin.patch("/users/root", json={"admin": False}, headers=_H),
        lambda: admin.delete("/users/root", headers=_H),
        lambda: admin.post(
            "/users", json={"username": "root", "password": "longenough"}, headers=_H
        ),
    ):
        assert call().status_code == 409


def test_a_user_changes_their_own_password_with_the_current_one(app):
    admin = _sign_in(app)
    admin.post(
        "/users", json={"username": "dana", "password": "first-pass"}, headers=_H
    )
    dana = _sign_in(app, "dana", "first-pass")
    other = _sign_in(app, "dana", "first-pass")  # the same person, another device

    wrong = dana.patch(
        "/users/dana",
        json={"password": "second-pass", "current_password": "nope"},
        headers=_H,
    )
    assert wrong.status_code == 403

    ok = dana.patch(
        "/users/dana",
        json={"password": "second-pass", "current_password": "first-pass"},
        headers=_H,
    )
    assert ok.status_code == 200
    assert dana.get("/volumes").status_code == 200  # this device stays signed in
    assert other.get("/volumes").status_code == 401  # the old password's did not
    _sign_in(app, "dana", "second-pass")

    # not somebody else's
    assert (
        dana.patch(
            "/users/root", json={"password": "whatever-1"}, headers=_H
        ).status_code
        == 403
    )


def test_an_admin_cannot_remove_or_demote_themselves(app):
    admin = _sign_in(app)
    admin.post(
        "/users",
        json={"username": "sam", "password": "longenough", "admin": True},
        headers=_H,
    )
    sam = _sign_in(app, "sam", "longenough")
    assert sam.delete("/users/sam", headers=_H).status_code == 409
    assert sam.patch("/users/sam", json={"admin": False}, headers=_H).status_code == 409


# -- the name reaches the engine -----------------------------------------
def test_an_attach_records_the_user_as_the_mounts_principal(app, tmp_path):
    c = _sign_in(app)
    vid = c.post("/volumes", json={"name": "vol"}, headers=_H).json["id"]
    assert (
        c.post(f"/volumes/{vid}/mount", json={"mode": "direct"}, headers=_H).status_code
        == 200
    )
    listed = c.get(f"/volumes/{vid}/mounts").json
    assert [m["principal"] for m in listed] == ["root"]

    # and it is in the drive itself, on the mount row
    (drive,) = tmp_path.glob("*.sqlite")
    con = sqlite3.connect(drive)
    try:
        rows = con.execute("SELECT principal FROM mount WHERE state != 'unmounted'")
        assert [r[0] for r in rows] == ["root"]
    finally:
        con.close()


# -- configuration -------------------------------------------------------
def test_config_file_then_environment(tmp_path):
    path = tmp_path / "drive-manager.yaml"
    path.write_text(
        "admin:\n  username: Root\n  password: from-the-file\nsession:\n  days: 3\n"
    )
    cfg = mconfig.load(str(path), environ={})
    assert cfg.get("session.days") == 3
    name, stored = cfg.admin
    assert name == "root" and musers.verify_password("from-the-file", stored)

    cfg = mconfig.load(str(path), environ={"ALOELITE_SESSION_DAYS": "30"})
    assert cfg.get("session.days") == 30


def test_config_refuses_what_it_does_not_understand(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("admin:\n  usernme: root\n")
    with pytest.raises(ConfigError, match="unknown setting 'admin.usernme'"):
        mconfig.load(str(path), environ={})
    with pytest.raises(ConfigError, match="cannot read config file"):
        mconfig.load(str(tmp_path / "missing.yaml"), environ={})
    with pytest.raises(ConfigError, match="must be int"):
        mconfig.load(None, environ={"ALOELITE_SESSION_DAYS": "soon"})


def test_an_admin_needs_a_password_and_a_password_needs_an_admin(tmp_path):
    with pytest.raises(ConfigError, match="without a password"):
        Config({"admin.username": "root"}).admin
    with pytest.raises(ConfigError, match="without admin.username"):
        Config({"admin.password": "longenough"}).admin
    assert Config().admin is None

    secret = tmp_path / "secret"
    secret.write_text("from-a-secret-file\n")
    name, stored = Config(
        {"admin.username": "root", "admin.password_file": str(secret)}
    ).admin
    assert musers.verify_password("from-a-secret-file", stored)


def test_sessions_survive_a_restart(tmp_path):
    """The state file is what a second process opens: a sign-in made before
    a restart is still good after it."""
    path = str(tmp_path / "drive-manager.db")
    admin = (_ADMIN[0], hash_password(_ADMIN[1]))
    first = open_state(path)
    token, _ = Users(first, admin=admin).sign_in(*_ADMIN)
    first.close()
    second = open_state(path)
    try:
        assert Users(second, admin=admin).user_for(token).name == "root"
    finally:
        second.close()
