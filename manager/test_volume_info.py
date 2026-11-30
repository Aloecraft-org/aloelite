"""
A volume itself: what it is, what it keeps, its PIN, and the chunk size it
is made with (the page's Info card, and the routes under it).

Changing what a volume keeps destroys nothing; freeing up space is the act
that does, and only what the retention in force gave up. The host says who
may change settings and which chunk sizes a new volume may have.
"""

from __future__ import annotations

import io
import os
import time

import pytest

from manager import users as musers
from manager.api import create_app
from manager.config import CHUNK_SIZE_CEILING, Config, ConfigError, check
from manager.engine.direct import DirectSessionRegistry
from manager.engine.store import JsonVolumeStore
from manager.users import hash_password

_H = {"X-Aloelite": "1"}
_ADMIN = ("root", "correct horse battery")
_USER = ("sam", "a long enough password")
_PIN = "s3cret"
_KIB = 1 << 10
_MIB = 1 << 20


@pytest.fixture(autouse=True)
def _cheap_hashes(monkeypatch):
    monkeypatch.setattr(musers, "SCRYPT_LOG2_N", 4)


@pytest.fixture
def host(tmp_path):
    """host(**policy) is an app over one data directory; host.store is its
    store. `sign_in=True` configures the admin."""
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

    make.store = store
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


def _volume(client, name="files", **more) -> str:
    r = client.post("/volumes", json={"name": name, **more}, headers=_H)
    assert r.status_code == 201, r.json
    return r.json["id"]


def _attach(client, vid, pin=None):
    body = {"mode": "direct", **({"pin": pin} if pin else {})}
    return client.post(f"/volumes/{vid}/mount", json=body, headers=_H)


def _upload(client, vid, data: bytes, name="a.bin"):
    return client.post(
        f"/volumes/{vid}/files/upload?path=/",
        data={"file": (io.BytesIO(data), name)},
        headers=_H,
    )


def _delete(client, vid, name="a.bin"):
    return client.delete(f"/volumes/{vid}/files?path=/{name}", headers=_H)


def _info(client, vid) -> dict:
    r = client.get(f"/volumes/{vid}/info")
    assert r.status_code == 200, r.json
    return r.json


def _keep(client, vid, **body):
    return client.patch(f"/volumes/{vid}/info", json=body, headers=_H)


def _free(client, vid):
    return client.post(f"/volumes/{vid}/prune", headers=_H)


# -- what a volume is ---------------------------------------------------------
def test_info_says_what_a_volume_is_and_what_it_keeps(host):
    client = host().test_client()
    vid = _volume(client, "plans")
    info = _info(client, vid)  # not attached: none of this is content
    assert info["name"] == "plans"
    assert info["drive"]["name"] == "plans"
    assert info["encryption"] == "none"
    assert info["chunk_size"] == _MIB
    # the engine's defaults: every earlier version, and a deleted file's last
    assert info["retention"] is None
    assert info["retention_on_delete"] == 1
    assert info["can_change"] is True
    assert abs(info["created_at"] - time.time()) < 60


def test_info_of_an_encrypted_volume_needs_no_pin(host):
    client = host().test_client()
    vid = _volume(client, "vault", encrypted=True, pin=_PIN)
    assert _info(client, vid)["encryption"] == "convergent"


def test_info_of_a_volume_that_is_not_there_is_a_404(host):
    assert host().test_client().get("/volumes/nope/info").status_code == 404


# -- what it keeps ------------------------------------------------------------
@pytest.mark.parametrize("attached", [False, True])
def test_what_a_volume_keeps_can_be_changed_attached_or_not(host, attached):
    client = host().test_client()
    vid = _volume(client)
    if attached:
        assert _attach(client, vid).status_code == 200
    r = _keep(client, vid, retention=3, retention_on_delete=0)
    assert r.status_code == 200, r.json
    assert (r.json["retention"], r.json["retention_on_delete"]) == (3, 0)
    # one of the two leaves the other as it was, and null clears the first
    r = _keep(client, vid, retention=None)
    assert (r.json["retention"], r.json["retention_on_delete"]) == (None, 0)
    info = _info(client, vid)
    assert (info["retention"], info["retention_on_delete"]) == (None, 0)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"retention": 0},
        {"retention": -1},
        {"retention": "2"},
        {"retention": True},
        {"retention_on_delete": -2},
        {"retention_on_delete": None},
        {"retention_on_delete": 1.5},
        {"chunk_size": 65536},  # fixed when the volume was made
        {"name": "other"},
    ],
)
def test_a_change_that_makes_no_sense_is_refused_and_changes_nothing(host, body):
    client = host().test_client()
    vid = _volume(client)
    r = _keep(client, vid, **body)
    assert r.status_code == 400, r.json
    info = _info(client, vid)
    assert (info["retention"], info["retention_on_delete"]) == (None, 1)
    assert info["chunk_size"] == _MIB


def test_freeing_up_space_with_the_defaults_keeps_a_deleted_file(host):
    client = host().test_client()
    vid = _volume(client)
    assert _attach(client, vid).status_code == 200
    assert _upload(client, vid, os.urandom(300 * _KIB)).status_code < 300
    assert _delete(client, vid).status_code < 300
    r = _free(client, vid)
    assert r.status_code == 200, r.json
    # the deleted file's last version is still kept, so nothing went
    assert r.json["chunks"] == 0 and r.json["freed_bytes"] == 0


def test_changing_what_is_kept_removes_nothing_until_space_is_freed(host):
    """The loop part 2 left open: a full drive, a delete that frees
    nothing, a change to what is kept, freeing up space, and room again."""
    client = host(max_drive_size=2 * _MIB).test_client()
    vid = _volume(client)
    assert _attach(client, vid).status_code == 200
    big = os.urandom(_MIB + 200 * _KIB)
    assert _upload(client, vid, big).status_code < 300
    assert _delete(client, vid).status_code < 300
    # the deleted file still takes its room
    assert _upload(client, vid, os.urandom(len(big)), "b.bin").status_code == 507

    assert _keep(client, vid, retention_on_delete=0).status_code == 200
    r = _free(client, vid)
    assert r.status_code == 200, r.json
    # the change by itself removed nothing: it was all still there to free
    assert r.json["entries"] == 1
    assert r.json["chunks"] >= 2
    assert r.json["freed_bytes"] >= _MIB
    assert _upload(client, vid, os.urandom(len(big)), "b.bin").status_code < 300
    # and a second time there is nothing left to free
    assert _free(client, vid).json["chunks"] == 0


def test_earlier_versions_go_when_the_volume_stops_keeping_them(host):
    client = host().test_client()
    vid = _volume(client)
    assert _attach(client, vid).status_code == 200
    first, second = os.urandom(300 * _KIB), os.urandom(300 * _KIB)
    assert _upload(client, vid, first).status_code < 300
    assert _upload(client, vid, second).status_code < 300
    assert _free(client, vid).json["chunks"] == 0  # every version is kept
    assert _keep(client, vid, retention=1).status_code == 200
    r = _free(client, vid)
    assert r.json["versions"] >= 1 and r.json["chunks"] >= 1
    got = client.get(f"/volumes/{vid}/files/download?path=/a.bin")
    assert got.data == second


def test_space_can_be_freed_in_a_volume_that_is_not_attached(host):
    client = host().test_client()
    vid = _volume(client)
    assert _attach(client, vid).status_code == 200
    assert _upload(client, vid, os.urandom(300 * _KIB)).status_code < 300
    assert _delete(client, vid).status_code < 300
    assert client.delete(f"/volumes/{vid}/mount", headers=_H).status_code == 204
    assert _keep(client, vid, retention_on_delete=0).status_code == 200
    r = _free(client, vid)
    assert r.status_code == 200, r.json
    assert r.json["entries"] == 1 and r.json["chunks"] >= 1


# -- an encrypted volume ------------------------------------------------------
def test_an_encrypted_volumes_settings_need_this_client_attached(host):
    app = host()
    mine, theirs = app.test_client(), app.test_client()
    vid = _volume(mine, "vault", encrypted=True, pin=_PIN)
    for client in (mine, theirs):  # nobody has it attached yet
        assert _keep(client, vid, retention=2).status_code == 401
        assert _free(client, vid).status_code == 401
    assert _attach(mine, vid, _PIN).status_code == 200
    assert _keep(theirs, vid, retention=2).status_code == 401
    assert _free(theirs, vid).status_code == 401
    assert _keep(mine, vid, retention=2).status_code == 200
    assert _free(mine, vid).status_code == 200
    # the cookie alone is not enough: a cross-site form could send it
    assert mine.patch(f"/volumes/{vid}/info", json={"retention": 4}).status_code == 403
    assert _info(theirs, vid)["retention"] == 2


def test_a_pin_change_needs_the_current_pin_and_detaches_nobody(host):
    app = host()
    mine, later = app.test_client(), app.test_client()
    vid = _volume(mine, "vault", encrypted=True, pin=_PIN)
    assert _attach(mine, vid, _PIN).status_code == 200
    assert _upload(mine, vid, b"kept").status_code < 300

    def change(pin, new_pin):
        body = {"pin": pin, "new_pin": new_pin}
        return later.post(f"/volumes/{vid}/pin", json=body, headers=_H)

    r = change("wrong", "n3w-pin")
    assert r.status_code == 400 and "current PIN is wrong" in r.json["error"]
    assert change(_PIN, "").status_code == 400
    assert change(_PIN, "n3w-pin").status_code == 204  # no attach of its own
    # whoever is attached stays attached, and reads what was written
    got = mine.get(f"/volumes/{vid}/files/download?path=/a.bin", headers=_H)
    assert got.data == b"kept"
    # the next attach needs the new PIN
    assert _attach(later, vid, _PIN).status_code == 400
    assert _attach(later, vid, "n3w-pin").status_code == 200
    got = later.get(f"/volumes/{vid}/files/download?path=/a.bin", headers=_H)
    assert got.data == b"kept"


def test_a_pin_changes_while_nobody_is_attached(host):
    client = host().test_client()
    vid = _volume(client, "vault", encrypted=True, pin=_PIN)
    body = {"pin": _PIN, "new_pin": "n3w-pin"}
    assert client.post(f"/volumes/{vid}/pin", json=body, headers=_H).status_code == 204
    assert _attach(client, vid, _PIN).status_code == 400
    assert _attach(client, vid, "n3w-pin").status_code == 200


def test_a_volume_that_is_not_encrypted_has_no_pin_to_change(host):
    client = host().test_client()
    vid = _volume(client)
    r = client.post(
        f"/volumes/{vid}/pin", json={"pin": "a", "new_pin": "b"}, headers=_H
    )
    assert r.status_code == 400 and "not encrypted" in r.json["error"]


def test_a_pin_the_host_holds_for_a_mount_at_start_is_not_changed_here(host):
    client = host().test_client()
    vid = _volume(client, "vault", encrypted=True, pin=_PIN)
    rec = host.store.get(vid)
    rec.auto_mount, rec.pin_env = True, "VAULT_PIN"
    host.store.put(rec)
    body = {"pin": _PIN, "new_pin": "n3w-pin"}
    r = client.post(f"/volumes/{vid}/pin", json=body, headers=_H)
    assert r.status_code == 409 and "pin_env" in r.json["error"]
    assert _attach(client, vid, _PIN).status_code == 200  # unchanged


# -- who may change settings --------------------------------------------------
def test_the_host_says_who_may_change_a_volumes_settings(host):
    app = host(sign_in=True, volume_settings="admins")
    admin = _signed_in(app)
    r = admin.post(
        "/users", json={"username": _USER[0], "password": _USER[1]}, headers=_H
    )
    assert r.status_code == 201, r.json
    user = _signed_in(app, _USER)
    plain = _volume(admin)
    vault = _volume(admin, "vault", encrypted=True, pin=_PIN)

    r = _keep(user, plain, retention=1)
    assert r.status_code == 403
    assert r.json["error"] == "this host lets only admins change a volume's settings"
    body = {"pin": _PIN, "new_pin": "n3w-pin"}
    assert user.post(f"/volumes/{vault}/pin", json=body, headers=_H).status_code == 403
    assert _info(user, plain)["can_change"] is False
    assert user.get("/policy").json["volume_settings"] == {
        "who": "admins",
        "allowed": False,
    }
    # freeing up space removes only what the retention in force gave up
    assert _free(user, plain).status_code == 200

    assert _info(admin, plain)["can_change"] is True
    assert _keep(admin, plain, retention=1).status_code == 200
    assert admin.post(f"/volumes/{vault}/pin", json=body, headers=_H).status_code == 204


def test_nobody_means_an_admin_is_refused_too(host):
    app = host(sign_in=True, volume_settings="nobody")
    admin = _signed_in(app)
    vid = _volume(admin)
    r = _keep(admin, vid, retention=1)
    assert r.status_code == 403
    assert r.json["error"] == "this host lets nobody change a volume's settings"
    assert _info(admin, vid)["can_change"] is False


# -- chunk size ---------------------------------------------------------------
def test_a_volume_has_the_chunk_size_it_is_made_with(host):
    client = host().test_client()
    small = _volume(client, "db", chunk_size=64 * _KIB)
    assert _info(client, small)["chunk_size"] == 64 * _KIB
    assert _info(client, _volume(client, "other"))["chunk_size"] == _MIB
    assert client.get("/policy").json["chunk_size"] == {
        "min": 4 * _KIB,
        "max": 16 * _MIB,
        "default": _MIB,
    }


@pytest.mark.parametrize("chunk_size", [2 * _MIB, 1024, 0, -1, "64K", 65536.0, True])
def test_a_chunk_size_outside_the_hosts_range_is_refused(host, chunk_size):
    client = host(chunk_size_min=4 * _KIB, chunk_size_max=_MIB).test_client()
    r = client.post(
        "/volumes", json={"name": "v", "chunk_size": chunk_size}, headers=_H
    )
    assert r.status_code == 400, r.json
    if isinstance(chunk_size, int) and not isinstance(chunk_size, bool):
        assert "between 4 KiB and 1 MiB" in r.json["error"]
    assert client.get("/filesystems").json == []  # and no drive was made for it


def test_the_chunk_size_nobody_chose_moves_into_the_hosts_range(host):
    client = host(chunk_size_max=256 * _KIB).test_client()
    assert client.get("/policy").json["chunk_size"]["default"] == 256 * _KIB
    assert _info(client, _volume(client))["chunk_size"] == 256 * _KIB
    client = host(chunk_size_min=4 * _MIB).test_client()
    assert _info(client, _volume(client, "big"))["chunk_size"] == 4 * _MIB


@pytest.mark.parametrize(
    "low, high",
    [(_MIB, 64 * _KIB), (0, _MIB), (_MIB, 2 * CHUNK_SIZE_CEILING)],
)
def test_a_chunk_size_range_that_cannot_be_is_a_start_up_error(low, high):
    values = {"policy.chunk_size_min": low, "policy.chunk_size_max": high}
    with pytest.raises(ConfigError, match="policy.chunk_size_min"):
        check(Config(values))


# -- the history --------------------------------------------------------------
def test_the_history_says_what_was_done_to_a_volume(host):
    client = host().test_client()
    vid = _volume(client, "vault", encrypted=True, pin=_PIN)
    assert _attach(client, vid, _PIN).status_code == 200
    assert _keep(client, vid, retention=2).status_code == 200
    assert _free(client, vid).status_code == 200
    body = {"pin": _PIN, "new_pin": "n3w-pin"}
    assert client.post(f"/volumes/{vid}/pin", json=body, headers=_H).status_code == 204
    events = {e["kind"]: e for e in client.get("/events").json["events"]}
    assert events["volume.settings_changed"]["detail"] == {"retention": 2}
    assert "freed_bytes" in events["volume.pruned"]["detail"]
    assert events["volume.pin_changed"]["volume_name"] == "vault"
    # a PIN is never part of the history
    assert "n3w-pin" not in client.get("/events").get_data(as_text=True)


# -- deleting a volume ----------------------------------------------------------
def _second(client, first_vid, name, **more) -> str:
    """Another volume in the drive that holds `first_vid`."""
    drive = _info(client, first_vid)["drive"]["id"]
    return _volume(client, name, fs_id=drive, **more)


def _in_the_drive(host, vid) -> list[str]:
    """The names of the volumes the drive's file holds, as the engine sees it."""
    from aloelite.aloelite import Aloelite

    with Aloelite(host.store.sqlite_path_of(host.store.get(vid))) as fs:
        return [v.name for v in fs.list_volumes()]


def test_deleting_a_volume_takes_it_out_of_a_drive_that_keeps_others(host):
    client = host().test_client()
    keep = _volume(client, "keep")
    gone = _second(client, keep, "gone", encrypted=True, pin=_PIN)
    for vid, pin in ((keep, None), (gone, _PIN)):
        assert _attach(client, vid, pin).status_code == 200
        assert _upload(client, vid, os.urandom(300 * _KIB)).status_code < 300
    assert _in_the_drive(host, keep) == ["keep", "gone"]

    r = client.delete(f"/volumes/{gone}", headers=_H)  # attached, and no PIN asked

    assert (r.status_code, r.data) == (204, b"")
    assert _in_the_drive(host, keep) == ["keep"]
    assert [v["name"] for v in client.get("/volumes").json] == ["keep"]
    # the other volume is whole, and still attached
    assert client.get(f"/volumes/{keep}/files/download?path=/a.bin").status_code == 200
    assert client.get(f"/volumes/{gone}/info").status_code == 404


def test_a_deleted_volumes_room_and_name_are_free_again(host):
    client = host(max_drive_size=2 * _MIB).test_client()
    keep = _volume(client, "keep")
    gone = _second(client, keep, "gone")
    assert _attach(client, keep).status_code == 200
    assert _attach(client, gone).status_code == 200
    big = os.urandom(_MIB + 200 * _KIB)
    assert _upload(client, gone, big).status_code < 300
    assert _upload(client, keep, os.urandom(len(big))).status_code == 507  # full

    assert client.delete(f"/volumes/{gone}", headers=_H).status_code == 204

    assert _upload(client, keep, os.urandom(len(big))).status_code < 300
    assert _second(client, keep, "gone")  # 201: the name is not taken


def test_deleting_a_volume_ends_a_mount_a_crashed_session_left(host):
    from aloelite import operations as ops
    from aloelite.aloelite import Aloelite

    client = host().test_client()
    keep = _volume(client, "keep")
    gone = _second(client, keep, "gone")
    with Aloelite(host.store.sqlite_path_of(host.store.get(gone))) as fs:
        ops.mount(fs.db, fs.resolve_volume_name("gone"))  # never unmounted, no lease

    assert client.delete(f"/volumes/{gone}", headers=_H).status_code == 204
    assert _in_the_drive(host, keep) == ["keep"]


def test_deleting_a_drives_last_volume_leaves_the_drive_empty(host):
    """The drive stays, and the engine has taken the volume out of its file:
    the name is free again, in the same drive."""
    client = host().test_client()
    keep = _volume(client, "keep")
    gone = _second(client, keep, "gone")
    path = host.store.sqlite_path_of(host.store.get(keep))
    drive = _info(client, keep)["drive"]["id"]

    assert client.delete(f"/volumes/{gone}", headers=_H).status_code == 204
    assert client.delete(f"/volumes/{keep}", headers=_H).status_code == 204

    assert os.path.exists(path)
    (listed,) = client.get("/filesystems").json
    assert (listed["id"], listed["volumes"]) == (drive, [])
    r = client.post("/volumes", json={"name": "keep", "fs_id": drive}, headers=_H)
    assert r.status_code == 201, r.json
    assert _in_the_drive(host, r.json["id"]) == ["keep"]


def test_a_drive_is_deleted_with_its_volumes_and_its_file(host):
    client = host().test_client()
    keep = _volume(client, "keep")
    _second(client, keep, "other")
    path = host.store.sqlite_path_of(host.store.get(keep))
    drive = _info(client, keep)["drive"]["id"]
    # attached: the drive goes all the same, and the session with it
    assert (
        client.post(
            f"/volumes/{keep}/mount", json={"mode": "direct"}, headers=_H
        ).status_code
        == 200
    )

    assert client.delete(f"/filesystems/{drive}", headers=_H).status_code == 204

    assert not os.path.exists(path)
    assert client.get("/filesystems").json == [] and client.get("/volumes").json == []
    assert client.delete(f"/filesystems/{drive}", headers=_H).status_code == 404


def test_a_name_the_drive_holds_without_a_record_is_refused_with_a_reason(host):
    """A volume made in the drive's file by something else, or left there by
    a "Delete volume" from before the engine could delete one."""
    from aloelite.aloelite import Aloelite

    client = host().test_client()
    keep = _volume(client, "keep")
    drive = _info(client, keep)["drive"]["id"]
    with Aloelite(host.store.sqlite_path_of(host.store.get(keep))) as fs:
        fs.create_volume("stray")

    r = client.post("/volumes", json={"name": "stray", "fs_id": drive}, headers=_H)

    assert (r.status_code, r.json["error"]) == (
        409,
        "the drive already holds a volume of that name",
    )
    assert _in_the_drive(host, keep) == ["keep", "stray"]
    assert [v["name"] for v in client.get("/volumes").json] == ["keep"]
