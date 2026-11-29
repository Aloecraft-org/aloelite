"""
WebDAV settings: which volumes the WebDAV frontend serves.

The host's switch (--webdav) is the gate, and by itself it serves nothing.
Under it a drive has a setting and a volume has one: a volume's own wins,
else its drive's, else off. Real engine and tmp files; where a host mount is
needed the FUSE runner is the faked one of test_drive_mount.
"""

from __future__ import annotations

import base64
import subprocess

import pytest

from manager import users as musers
from manager.api import create_app
from manager.config import Config
from manager.engine.direct import FRONTEND_FUSE, DirectSessionRegistry
from manager.engine.store import JsonVolumeStore
from manager.engine.supervisor import MountSupervisor
from manager.test_drive_mount import _NO_FUSE, _Backend
from manager.users import hash_password

_H = {"X-Aloelite": "1"}
_PIN = "s3cret"
_ADMIN = ("root", "correct horse battery")
_USER = ("sam", "a long enough password")
_NO_HOST = "this host does not serve WebDAV"


def _basic(name: str, password: str) -> dict:
    raw = base64.b64encode(f"{name}:{password}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


@pytest.fixture(autouse=True)
def _cheap_hashes(monkeypatch):
    monkeypatch.setattr(musers, "SCRYPT_LOG2_N", 4)


class _Host:
    """A drive manager over one data directory, and what a test does to it."""

    def __init__(self, tmp_path, *, webdav=True, fuse=False, sign_in=False, who=None):
        """`webdav` is the host's switch; `who` is policy.webdav."""
        self.store = JsonVolumeStore(str(tmp_path / "store.json"))
        self.registry = DirectSessionRegistry()
        self.supervisor = None
        if fuse == "real":
            self.supervisor = MountSupervisor(
                self.store,
                aloelite_root=str(tmp_path),
                mnt_dir=str(tmp_path / "mnt"),
                allow_other=False,
                ready_timeout=10.0,
            )
        elif fuse:
            backend = _Backend()
            backend.registry = self.registry  # refuses what the engine does
            self.supervisor = MountSupervisor(
                self.store,
                aloelite_root=str(tmp_path),
                mnt_dir=str(tmp_path / "mnt"),
                fuse_runner=backend.runner,
                ready_probe=backend.ready,
                unmount_cmd=backend.unmount_cmd,
                ready_timeout=2.0,
                join_timeout=1.0,
                poll_interval=0.01,
            )
        values = {"policy.webdav": who} if who else {}
        if sign_in:
            values["admin.username"] = _ADMIN[0]
            values["admin.password_hash"] = hash_password(_ADMIN[1])
        self.app = create_app(
            self.store,
            supervisor=self.supervisor,
            registry=self.registry,
            aloelite_root=str(tmp_path),
            webdav=webdav,
            config=Config(values),
        )
        self.app.testing = True
        self.c = self.app.test_client()

    def close(self):
        if self.supervisor is not None:
            self.supervisor.shutdown()
        self.registry.shutdown()
        self.store.close()

    def signed_in(self, who=_ADMIN):
        client = self.app.test_client()
        r = client.post(
            "/session", json={"username": who[0], "password": who[1]}, headers=_H
        )
        assert r.status_code == 200, r.json
        return client

    def volume(self, name, fid=None, *, pin=None, client=None) -> str:
        made = {"name": name}
        if fid is not None:
            made["fs_id"] = fid
        if pin is not None:
            made.update(encrypted=True, pin=pin)
        r = (client or self.c).post("/volumes", json=made, headers=_H)
        assert r.status_code == 201, r.json
        return r.json["id"]

    def drive(self, display_name, *volumes, client=None) -> tuple[str, list[str]]:
        """A drive called `display_name` holding `volumes`; its id, theirs."""
        c = client or self.c
        first = self.volume(volumes[0], client=c)
        fid = self.store.get(first).fs_id
        r = c.patch(
            f"/filesystems/{fid}", json={"display_name": display_name}, headers=_H
        )
        assert r.status_code == 200, r.json
        rest = [self.volume(name, fid, client=c) for name in volumes[1:]]
        return fid, [first] + rest

    def set_drive(self, fid, enabled, client=None):
        return (client or self.c).put(
            f"/filesystems/{fid}/webdav", json={"enabled": enabled}, headers=_H
        )

    def set_volume(self, vid, enabled, client=None):
        return (client or self.c).put(
            f"/volumes/{vid}/webdav", json={"enabled": enabled}, headers=_H
        )

    def dav(self, volume, path="/", method="PROPFIND", **kw) -> int:
        """The status a WebDAV client gets for `volume` (an id or a name)."""
        headers = {"Depth": "0", **kw.pop("headers", {})}
        r = self.c.open(f"/dav/{volume}{path}", method=method, headers=headers, **kw)
        return r.status_code

    def listed(self, fid) -> dict:
        return next(d for d in self.c.get("/filesystems").json if d["id"] == fid)

    def listed_volume(self, vid) -> dict:
        return next(v for v in self.c.get("/volumes").json if v["id"] == vid)

    def history(self) -> list[str]:
        r = self.c.get("/events")
        return [e["text"] for e in reversed(r.json["events"])]


@pytest.fixture
def host(tmp_path):
    made = []

    def make(**kw):
        made.append(_Host(tmp_path, **kw))
        return made[-1]

    try:
        yield make
    finally:
        for h in made:
            h.close()


_METHODS = ("OPTIONS", "PROPFIND", "GET", "PUT", "MKCOL", "DELETE", "LOCK")


def _not_set(vid) -> dict:
    """A volume with no setting, in a drive with none."""
    return {"setting": None, "on": False, "served": False, "path": f"/dav/{vid}/"}


def _by_its_drive(vid) -> dict:
    """A volume with no setting of its own, in a drive that is on."""
    return {"setting": None, "on": True, "served": True, "path": f"/dav/{vid}/"}


# -- with nothing set ---------------------------------------------------------
def test_a_host_that_serves_webdav_serves_no_volume_until_one_is_turned_on(host):
    """The host's switch alone exposes nothing: someone turns WebDAV on for
    a drive or for a volume first."""
    h = host()
    fid, (a, b) = h.drive("Family photos", "2024", "raw files")

    # not served is not there: every method, OPTIONS too, by id and by name
    for method in _METHODS:
        assert h.dav(a, "/x", method=method, data=b"") == 404, method
    assert (h.dav(b), h.dav("2024")) == (404, 404)
    assert not h.registry.is_unlocked(a)  # and no session was opened to say so
    drive = h.listed(fid)
    assert drive["webdav"] == {"setting": None, "on": False}
    assert [v["webdav"] for v in drive["volumes"]] == [_not_set(a), _not_set(b)]
    assert h.listed_volume(a)["webdav"] == _not_set(a)  # GET /volumes says the same


def test_a_host_that_does_not_serve_webdav_has_nothing_to_set(host):
    h = host(webdav=False)
    fid, (a,) = h.drive("Family photos", "2024")

    drive = h.listed(fid)
    assert drive["webdav"] is None and drive["volumes"][0]["webdav"] is None
    assert h.dav(a) == 404  # no WebDAV surface at all, as before
    for r in (h.set_drive(fid, True), h.set_volume(a, True)):
        assert (r.status_code, r.json) == (409, {"error": _NO_HOST})
    assert h.store.get_fs(fid).webdav is None and h.store.get(a).webdav is None


# -- a drive's setting --------------------------------------------------------
def test_a_drive_turned_on_brings_its_volumes_and_no_other_drive_s(host):
    h = host()
    fid, (a, b) = h.drive("Family photos", "2024", "raw files")
    other, (c,) = h.drive("Work", "reports")

    r = h.set_drive(fid, True)

    assert (r.status_code, r.json) == (
        200,
        {"id": fid, "webdav": {"setting": True, "on": True}},
    )
    assert (h.dav(a), h.dav(b), h.dav("2024"), h.dav(c)) == (207, 207, 207, 404)
    drive = h.listed(fid)
    assert drive["webdav"] == {"setting": True, "on": True}
    assert [v["webdav"] for v in drive["volumes"]] == [
        _by_its_drive(a),
        _by_its_drive(b),
    ]
    assert h.listed(other)["webdav"] == {"setting": None, "on": False}

    assert h.set_drive(fid, False).json["webdav"] == {"setting": False, "on": False}
    for method in _METHODS:
        assert h.dav(a, "/x", method=method, data=b"") == 404, method
    assert (h.dav(b), h.dav("2024")) == (404, 404)
    assert [v["webdav"] for v in h.listed(fid)["volumes"]] == [
        _not_set(a),
        _not_set(b),
    ]


def test_a_drive_s_setting_can_be_cleared(host):
    h = host()
    fid, (a,) = h.drive("Family photos", "2024")
    h.set_drive(fid, True)
    assert h.dav(a) == 207

    r = h.set_drive(fid, None)

    assert r.json["webdav"] == {"setting": None, "on": False}
    assert h.dav(a) == 404


# -- a volume's setting -------------------------------------------------------
def test_a_volume_s_own_setting_wins_over_its_drive_s(host):
    h = host()
    fid, (a, b) = h.drive("Family photos", "2024", "raw files")

    # on in a drive that is not: by having no setting, then by being off
    r = h.set_volume(a, True)
    assert (r.status_code, r.json) == (
        200,
        {
            "id": a,
            "webdav": {
                "setting": True,
                "on": True,
                "served": True,
                "path": f"/dav/{a}/",
            },
        },
    )
    assert (h.dav(a), h.dav(b)) == (207, 404)
    h.set_drive(fid, False)
    assert (h.dav(a), h.dav(b)) == (207, 404)

    # off in a drive that is on
    h.set_drive(fid, True)
    h.set_volume(a, False)
    assert (h.dav(a), h.dav(b)) == (404, 207)
    assert h.listed_volume(a)["webdav"] == {
        "setting": False,
        "on": False,
        "served": False,
        "path": f"/dav/{a}/",
    }

    # not set: as its drive again
    assert h.set_volume(a, None).json["webdav"]["on"] is True
    assert (h.dav(a), h.dav(b)) == (207, 207)


def test_a_volume_webdav_does_not_serve_gives_up_its_name(host):
    """Two drives may each hold a "backups". Over WebDAV the name is refused
    while both are served, and means the served one once the other is off."""
    h = host()
    _, (mine,) = h.drive("Laptop", "backups")
    _, (theirs,) = h.drive("Desktop", "backups")
    assert h.dav("backups") == 404  # neither is served yet
    h.set_volume(mine, True)
    h.set_volume(theirs, True)
    assert h.dav("backups") == 409

    h.set_volume(theirs, False)

    assert h.dav("backups", "/note.txt", method="PUT", data=b"kept") == 201
    assert h.dav(mine, "/note.txt", method="GET") == 200
    assert h.dav(theirs) == 404


@pytest.mark.parametrize("body", [{}, {"enabled": "yes"}, {"enabled": 1}, ["on"]])
def test_the_setting_is_true_false_or_null(host, body):
    h = host()
    fid, (a,) = h.drive("Family photos", "2024")
    for path in (f"/filesystems/{fid}/webdav", f"/volumes/{a}/webdav"):
        r = h.c.put(path, json=body, headers=_H)
        assert (r.status_code, r.json) == (
            400,
            {"error": "enabled must be true, false or null"},
        ), path
    assert h.store.get_fs(fid).webdav is None and h.store.get(a).webdav is None


def test_no_such_drive_or_volume(host):
    h = host()
    r = h.set_drive("nope", True)
    assert (r.status_code, r.json) == (404, {"error": "no such filesystem"})
    r = h.set_volume("nope", True)
    assert (r.status_code, r.json) == (404, {"error": "no such volume"})


def test_the_settings_are_kept(host, tmp_path):
    h = host()
    fid, (a, b) = h.drive("Family photos", "2024", "raw files")
    h.set_drive(fid, False)
    h.set_volume(a, True)

    again = JsonVolumeStore(str(tmp_path / "store.json"))
    try:
        assert again.get_fs(fid).webdav is False
        assert (again.get(a).webdav, again.get(b).webdav) == (True, None)
    finally:
        again.close()


# -- who may change them ------------------------------------------------------
def test_the_host_says_who_may_change_webdav_settings(host):
    h = host(sign_in=True, who="admins")
    admin = h.signed_in()
    r = admin.post(
        "/users", json={"username": _USER[0], "password": _USER[1]}, headers=_H
    )
    assert r.status_code == 201, r.json
    user = h.signed_in(_USER)
    fid, (a,) = h.drive("Family photos", "2024", client=admin)

    assert user.get("/policy").json["webdav"] == {"who": "admins", "allowed": False}
    for r in (h.set_drive(fid, False, user), h.set_volume(a, False, user)):
        assert (r.status_code, r.json) == (
            403,
            {"error": "this host lets only admins change WebDAV settings"},
        )
    assert h.store.get_fs(fid).webdav is None and h.store.get(a).webdav is None

    assert admin.get("/policy").json["webdav"] == {"who": "admins", "allowed": True}
    assert h.set_drive(fid, False, admin).status_code == 200
    assert h.set_volume(a, True, admin).status_code == 200


def test_nobody_may_change_webdav_settings(host):
    h = host(who="nobody")
    fid, (a,) = h.drive("Family photos", "2024")
    for r in (h.set_drive(fid, True), h.set_volume(a, True)):
        assert (r.status_code, r.json) == (
            403,
            {"error": "this host lets nobody change WebDAV settings"},
        )
    assert h.store.get_fs(fid).webdav is None and h.store.get(a).webdav is None
    assert h.dav(a) == 404


def test_an_encrypted_volume_s_setting_needs_it_attached(host):
    """Like its other settings (the Info card): whoever changes it has
    proven the PIN from this browser."""
    h = host()
    fid, (plain,) = h.drive("Family photos", "2024")
    vault = h.volume("vault", fid, pin=_PIN)
    mine = h.app.test_client()
    r = mine.post(
        f"/volumes/{vault}/mount", json={"mode": "direct", "pin": _PIN}, headers=_H
    )
    assert r.status_code == 200, r.json
    stranger = h.app.test_client()

    r = h.set_volume(vault, False, stranger)
    assert r.status_code == 401, r.json
    assert h.store.get(vault).webdav is None
    assert h.set_volume(plain, False, stranger).status_code == 200  # not gated

    assert h.set_volume(vault, False, mine).status_code == 200
    assert h.store.get(vault).webdav is False


# -- a volume mounted on the host ---------------------------------------------
def test_a_volume_mounted_on_the_host_is_not_served_and_stays_mounted(host):
    """A volume has one frontend. A WebDAV request for a FUSE-mounted volume
    used to open a session of its own and rewrite the record as attached, so
    the store forgot the host mount."""
    h = host(fuse=True)
    fid, (a,) = h.drive("Family photos", "2024")
    h.set_drive(fid, True)
    assert h.dav(a) == 207  # WebDAV has it, attached
    r = h.c.post(f"/filesystems/{fid}/mount", json={}, headers=_H)
    assert r.status_code == 200 and r.json["volumes"][0]["mounted"], r.json
    mountpoint = h.store.get(a).mountpoint

    for method in ("OPTIONS", "PROPFIND", "GET", "PUT"):
        assert h.dav(a, "/x", method=method, data=b"") == 409, method
    assert h.dav("2024") == 409  # by name too

    rec = h.store.get(a)
    assert (rec.mounted, rec.frontend, rec.mountpoint) == (
        True,
        FRONTEND_FUSE,
        mountpoint,
    )
    assert not h.registry.is_unlocked(a)  # and no session was opened beside it
    assert h.listed_volume(a)["webdav"] == {
        "setting": None,
        "on": True,
        "served": False,
        "path": f"/dav/{a}/",
    }

    assert h.c.delete(f"/filesystems/{fid}/mount", headers=_H).status_code == 204
    assert h.dav(a) == 207
    assert h.listed_volume(a)["webdav"]["served"] is True


def test_with_sign_in_on_a_host_mounted_volume_says_so_to_a_user_only(host):
    """While sign-in is on, WebDAV says nothing about a plain volume to a
    client that is not a drive manager user: 401 comes before the 409."""
    h = host(sign_in=True, fuse=True)
    admin = h.signed_in()
    fid, (a,) = h.drive("Family photos", "2024", client=admin)
    assert h.set_drive(fid, True, admin).status_code == 200
    r = admin.post(f"/filesystems/{fid}/mount", json={}, headers=_H)
    assert r.status_code == 200 and r.json["volumes"][0]["mounted"], r.json

    for method in ("OPTIONS", "PROPFIND", "GET"):
        assert h.dav(a, method=method) == 401, method
        assert h.dav(a, method=method, headers=_basic(_ADMIN[0], "wrong")) == 401
        assert h.dav(a, method=method, headers=_basic(*_ADMIN)) == 409, method
    assert not h.registry.is_unlocked(a)


@pytest.mark.fuse
@pytest.mark.skipif(_NO_FUSE, reason="needs /dev/fuse, fusermount3 and pyfuse3")
def test_webdav_gives_way_to_a_real_host_mount_and_comes_back(host, tmp_path):
    """The engine's own refusal is why the sessions end first: a host mount
    of a volume WebDAV still holds a session on is a MountConflict."""
    h = host(fuse="real")
    fid, (a,) = h.drive("Family photos", "2024")
    h.set_drive(fid, True)
    assert h.dav(a, "/kept.txt", method="PUT", data=b"kept") == 201

    r = h.c.post(f"/filesystems/{fid}/mount", json={"name": "photos"}, headers=_H)

    assert r.status_code == 200 and r.json["volumes"][0]["mounted"], r.json
    on_host = tmp_path / "mnt" / "photos" / "2024" / "kept.txt"
    read = subprocess.run(["cat", str(on_host)], capture_output=True, timeout=5)
    assert read.stdout == b"kept"  # what WebDAV wrote, the host reads
    assert h.dav(a) == 409
    assert h.store.get(a).frontend == FRONTEND_FUSE

    assert h.c.delete(f"/filesystems/{fid}/mount", headers=_H).status_code == 204
    assert h.dav(a, "/kept.txt", method="GET") == 200


# -- the history --------------------------------------------------------------
def test_the_history_says_what_was_set(host):
    h = host()
    fid, (a,) = h.drive("Family photos", "2024")
    h.set_drive(fid, False)
    h.set_drive(fid, False)  # nothing changed: nothing to say
    h.set_volume(a, True)
    h.set_volume(a, None)
    h.set_drive(fid, None)

    assert h.history()[-4:] == [
        "set WebDAV off for drive Family photos",
        "set WebDAV on for volume 2024",
        "set WebDAV to its drive's setting for volume 2024",
        "set WebDAV to the default for drive Family photos",
    ]
