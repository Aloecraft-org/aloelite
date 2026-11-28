"""
Host policy: what the person running the drive manager lets its clients do.

The settings are rows of manager/config.py's one table, the API refuses what
they rule out, and GET /policy tells a client so that it need not offer it.
With nothing set, the drive manager behaves as it did before the settings
existed, which the rest of the suite checks by never setting them.
"""

from __future__ import annotations

import io

import pytest

from manager import config as mconfig
from manager import users as musers
from manager.api import create_app
from manager.config import WHO, Config, ConfigError, human_size, size
from manager.engine.direct import DirectSessionRegistry
from manager.engine.store import JsonVolumeStore
from manager.users import hash_password

_H = {"X-Aloelite": "1"}
_ADMIN = ("root", "correct horse battery")
_USER = ("sam", "a long enough password")
_WHO_SETTINGS = ("policy.create_drive", "policy.import_drive", "policy.download_drive")


@pytest.fixture(autouse=True)
def _cheap_hashes(monkeypatch):
    monkeypatch.setattr(musers, "SCRYPT_LOG2_N", 4)


@pytest.fixture
def host(tmp_path):
    """host(**policy) is an app over one data directory, so a second call
    is the same drives under a different policy. `sign_in=True` configures
    the admin."""
    store = JsonVolumeStore(str(tmp_path / "store.json"))
    registries = []

    def make(sign_in: bool = False, **policy):
        values = {f"policy.{k}": v for k, v in policy.items()}
        if sign_in:
            values["admin.username"] = _ADMIN[0]
            values["admin.password_hash"] = hash_password(_ADMIN[1])
        registries.append(DirectSessionRegistry())
        app = create_app(
            store,
            supervisor=None,
            registry=registries[-1],
            aloelite_root=str(tmp_path),
            config=Config(values),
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


def _drive(client, name="first") -> str:
    """A drive with one volume; returns the drive's id."""
    r = client.post("/volumes", json={"name": name}, headers=_H)
    assert r.status_code == 201, r.json
    return client.get("/filesystems").json[0]["id"]


def _attached(client, name="files") -> str:
    """A volume this client has attached; returns the volume's id."""
    r = client.post("/volumes", json={"name": name}, headers=_H)
    assert r.status_code == 201, r.json
    vid = r.json["id"]
    r = client.post(f"/volumes/{vid}/mount", json={"mode": "direct"}, headers=_H)
    assert r.status_code == 200, r.json
    return vid


def _upload(client, vid, data: bytes, name="a.bin"):
    return client.post(
        f"/volumes/{vid}/files/upload?path=/",
        data={"file": (io.BytesIO(data), name)},
        headers=_H,
    )


def _import(client, data: bytes, name="take.sqlite"):
    return client.post(
        "/filesystems/import", data={"file": (io.BytesIO(data), name)}, headers=_H
    )


# -- the settings ----------------------------------------------------------
def test_every_policy_setting_may_change_at_runtime_and_says_what_it_is():
    """The owner's condition for the table: a runtime settings page later is
    a page over these rows, so each one says so and explains itself."""
    rows = [s for s in mconfig.SETTINGS if s.name.startswith("policy.")]
    assert {s.name for s in rows} >= set(_WHO_SETTINGS) | {"policy.max_upload_size"}
    for s in rows:
        assert s.runtime, s.name
        assert s.help and s.env.startswith("ALOELITE_POLICY_"), s.name
        assert not s.secret, s.name


@pytest.mark.parametrize(
    "text, n",
    [("0", 0), (4096, 4096), ("64K", 1 << 16), ("2g", 2 << 30), (" 3M ", 3 << 20)],
)
def test_a_size_is_bytes_or_a_binary_suffix(text, n):
    assert size(text) == n


@pytest.mark.parametrize("text", ["", "G", "1.5G", "-1", "2GB", "big", True])
def test_what_is_not_a_size_is_refused(text):
    with pytest.raises(ValueError):
        size(text)


def test_a_size_reads_back_in_the_unit_it_fills():
    assert human_size(100 << 20) == "100 MiB"
    assert human_size(2 << 30) == "2 GiB"
    assert human_size(1536) == "1.5 KiB"
    assert human_size(512) == "512 bytes"


def test_the_file_and_the_environment_both_set_policy(tmp_path):
    path = tmp_path / "drive-manager.yaml"
    path.write_text("policy:\n  create_drive: Nobody\n  max_upload_size: 2G\n")
    config = mconfig.load(str(path), environ={})
    assert config.get("policy.create_drive") == "nobody"
    assert config.get("policy.max_upload_size") == 2 << 30
    assert config.get("policy.import_drive") == "everyone"  # untouched: default
    config = mconfig.load(str(path), environ={"ALOELITE_POLICY_MAX_UPLOAD_SIZE": "64K"})
    assert config.get("policy.max_upload_size") == 1 << 16


@pytest.mark.parametrize(
    "env, says",
    [
        ({"ALOELITE_POLICY_CREATE_DRIVE": "root"}, "one of everyone, admins, nobody"),
        ({"ALOELITE_POLICY_MAX_UPLOAD_SIZE": "big"}, "must be a size"),
    ],
)
def test_a_value_the_setting_cannot_take_stops_the_start(env, says):
    with pytest.raises(ConfigError, match=says):
        mconfig.load(environ=env)


@pytest.mark.parametrize("name", _WHO_SETTINGS)
def test_admins_without_sign_in_stops_the_start(host, name):
    """There would be nobody the setting could mean."""
    with pytest.raises(ConfigError, match="needs sign-in"):
        host(**{name.split(".")[1]: "admins"})
    host(sign_in=True, **{name.split(".")[1]: "admins"})  # with an admin: fine


# -- with nothing set ---------------------------------------------------------
def test_the_default_policy_allows_what_was_always_allowed(host):
    c = host().test_client()
    assert c.get("/policy").json == {
        "create_drive": {"who": "everyone", "allowed": True},
        "import_drive": {"who": "everyone", "allowed": True},
        "download_drive": {"who": "everyone", "allowed": True},
        "max_upload_size": None,
    }
    fid = _drive(c)
    assert c.get(f"/filesystems/{fid}/export").status_code == 200


def test_every_who_setting_is_reported_and_guards_a_route():
    """A setting that names who may do something has to be both enforced
    and reported: api.py's table is where each one gets its route."""
    from manager.api import _POLICY_WHO

    in_table = {s.name for s in mconfig.SETTINGS if s.choices == WHO}
    assert set(_POLICY_WHO) == in_table == set(_WHO_SETTINGS)


# -- nobody -------------------------------------------------------------------
def test_nobody_may_create_a_drive_but_a_volume_still_joins_one(host):
    fid = _drive(host().test_client())
    c = host(create_drive="nobody").test_client()
    assert c.get("/policy").json["create_drive"] == {"who": "nobody", "allowed": False}
    r = c.post("/volumes", json={"name": "second"}, headers=_H)
    assert (r.status_code, r.json["error"]) == (
        403,
        "this host lets nobody create a drive",
    )
    assert len(c.get("/filesystems").json) == 1  # and nothing was made
    r = c.post("/volumes", json={"name": "second", "fs_id": fid}, headers=_H)
    assert r.status_code == 201, r.json


def test_nobody_may_download_a_drive_by_either_route(host):
    c0 = host().test_client()
    fid = _drive(c0)
    vid = c0.get("/volumes").json[0]["id"]
    c = host(download_drive="nobody").test_client()
    for path in (f"/filesystems/{fid}/export", f"/volumes/{vid}/export"):
        r = c.get(path)
        assert (r.status_code, r.json["error"]) == (
            403,
            "this host lets nobody download a drive",
        ), path


def test_nobody_may_import_a_drive(host, tmp_path):
    c0 = host().test_client()
    fid = _drive(c0)
    drive = c0.get(f"/filesystems/{fid}/export").data
    c = host(import_drive="nobody").test_client()
    r = _import(c, drive)
    assert (r.status_code, r.json["error"]) == (
        403,
        "this host lets nobody import a drive",
    )
    assert len(c.get("/filesystems").json) == 1
    assert _import(c0, drive).status_code == 201  # the same file, where allowed


# -- admins -------------------------------------------------------------------
def test_admins_only_is_answered_for_whoever_asks(host, tmp_path):
    app = host(
        sign_in=True,
        create_drive="admins",
        import_drive="admins",
        download_drive="admins",
    )
    admin = _signed_in(app)
    r = admin.post(
        "/users", json={"username": _USER[0], "password": _USER[1]}, headers=_H
    )
    assert r.status_code == 201, r.json
    user = _signed_in(app, _USER)

    for key in ("create_drive", "import_drive", "download_drive"):
        assert admin.get("/policy").json[key] == {"who": "admins", "allowed": True}
        assert user.get("/policy").json[key] == {"who": "admins", "allowed": False}

    r = user.post("/volumes", json={"name": "mine"}, headers=_H)
    assert (r.status_code, r.json["error"]) == (
        403,
        "this host lets only admins create a drive",
    )
    fid = _drive(admin)
    assert user.get(f"/filesystems/{fid}/export").status_code == 403
    r = admin.get(f"/filesystems/{fid}/export")
    assert r.status_code == 200
    assert _import(user, r.data).status_code == 403
    assert _import(admin, r.data).status_code == 201
    # a user still adds a volume to the drive the admin made
    r = user.post("/volumes", json={"name": "mine", "fs_id": fid}, headers=_H)
    assert r.status_code == 201, r.json


def test_policy_is_not_told_to_someone_who_is_not_signed_in(host):
    app = host(sign_in=True, create_drive="admins")
    assert app.test_client().get("/policy").status_code == 401


# -- the largest upload -------------------------------------------------------
def test_an_upload_past_the_limit_is_refused_before_it_is_stored(host):
    c = host(max_upload_size=4096).test_client()
    assert c.get("/policy").json["max_upload_size"] == 4096
    vid = _attached(c)
    r = _upload(c, vid, b"x" * 8192, "big.bin")
    assert r.status_code == 413
    assert r.json["error"] == "larger than this host takes in one upload (4 KiB)"
    assert _upload(c, vid, b"x" * 1024, "small.bin").status_code == 201
    names = [e["name"] for e in c.get(f"/volumes/{vid}/files?path=/").json]
    assert names == ["small.bin"]


def test_an_import_past_the_limit_is_refused(host):
    c0 = host().test_client()
    fid = _drive(c0)
    drive = c0.get(f"/filesystems/{fid}/export").data
    assert len(drive) > 4096
    c = host(max_upload_size=4096).test_client()
    assert _import(c, drive).status_code == 413
    assert len(c.get("/filesystems").json) == 1


def test_a_limited_host_asks_how_large_an_upload_is(host):
    """A chunked upload has no Content-Length, so the limit could only be
    found by reading past it. With no limit set it is an ordinary upload."""
    body = (
        b'--x\r\nContent-Disposition: form-data; name="file"; filename="a"\r\n'
        b"\r\nhi\r\n--x--\r\n"
    )

    def chunked(client, vid):
        return client.open(
            f"/volumes/{vid}/files/upload?path=/",
            method="POST",
            input_stream=io.BytesIO(body),
            content_type="multipart/form-data; boundary=x",
            headers=_H,
            environ_overrides={
                "HTTP_TRANSFER_ENCODING": "chunked",
                "wsgi.input_terminated": True,
            },
        )

    c = host().test_client()
    vid = _attached(c)
    assert chunked(c, vid).status_code == 201
    limited = host(max_upload_size=4096).test_client()
    r = chunked(limited, vid)
    assert r.status_code == 411, r.get_data(as_text=True)
    assert "Content-Length" in r.json["error"]
