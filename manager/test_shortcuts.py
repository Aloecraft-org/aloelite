# ./manager/test_shortcuts.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
Pinned and recent: a person's own two lists of files and folders (GET
/shortcuts and the routes under it, manager/shortcuts.py).

They are each user's own, they follow a file that is moved or deleted
through the files routes, and they never say what an encrypted volume holds
to a client that is not attached to it.
"""

from __future__ import annotations

import io

import pytest

from manager import users as musers
from manager.api import create_app
from manager.config import Config
from manager.engine.direct import DirectSessionRegistry
from manager.engine.store import JsonVolumeStore
from manager.shortcuts import PINNED_MAX, RECENT_KEPT
from manager.users import hash_password

_H = {"X-Aloelite": "1"}
_ADMIN = ("root", "correct horse battery")
_USER = ("sam", "a long enough password")
_PIN = "s3cret"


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
    make.root = str(tmp_path)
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


def _drive(client, name="photos", *volumes, **more):
    """Make a drive; -> (its id, its volumes' ids in order)."""
    body = {"display_name": name, "volumes": [dict(v) for v in volumes], **more}
    r = client.post("/filesystems", json=body, headers=_H)
    assert r.status_code == 201, r.json
    return r.json["id"], [v["id"] for v in r.json["volumes"]]


def _attach(client, vid, pin=None) -> dict:
    body = {"mode": "direct", **({"pin": pin} if pin else {})}
    r = client.post(f"/volumes/{vid}/mount", json=body, headers=_H)
    assert r.status_code == 200, r.json
    token = r.json.get("token")
    return {**_H, **({"X-Aloelite-Token": token} if token else {})}


def _put(client, vid, path, headers=_H, data=b"x"):
    folder, _, name = path.rpartition("/")
    r = client.post(
        f"/volumes/{vid}/files/upload?path={folder or '/'}",
        data={"file": (io.BytesIO(data), name)},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r.status_code == 201, r.json


def _pin(client, vid, path, kind="file", headers=_H):
    return client.put(
        "/shortcuts/pinned",
        json={"volume": vid, "path": path, "type": kind},
        headers=headers,
    )


def _opened(client, vid, path, headers=_H):
    return client.post(
        "/shortcuts/recent", json={"volume": vid, "path": path}, headers=headers
    )


def _paths(body, kind) -> list[str]:
    return [item["path"] for item in body[kind]]


@pytest.fixture
def plain(host):
    """(client, volume id) with a plain volume `main` of drive `photos`,
    attached."""
    client = host().test_client()
    _fid, (vid,) = _drive(client, "photos", {"name": "main"})
    _attach(client, vid)
    return client, vid


def test_a_pin_is_listed_with_the_names_it_is_found_by(plain):
    client, vid = plain
    _put(client, vid, "/notes.md")

    r = _pin(client, vid, "/notes.md")

    assert r.status_code == 200, r.json
    (item,) = r.json["pinned"]
    assert {k: item[k] for k in ("volume", "path", "name", "type")} == {
        "volume": vid,
        "path": "/notes.md",
        "name": "notes.md",
        "type": "file",
    }
    assert (item["drive_name"], item["volume_name"]) == ("photos", "main")
    assert client.get("/shortcuts").json == r.json


def test_a_pin_is_removed_and_removing_it_twice_is_not_an_error(plain):
    client, vid = plain
    assert _pin(client, vid, "/2026", "dir").json["pinned"][0]["type"] == "dir"

    for _ in range(2):
        r = client.delete(f"/shortcuts/pinned?volume={vid}&path=/2026", headers=_H)
        assert (r.status_code, r.json["pinned"]) == (200, [])


def test_recent_is_newest_first_and_keeps_only_so_many(plain):
    client, vid = plain

    for n in range(RECENT_KEPT + 3):
        assert _opened(client, vid, f"/f{n}").status_code == 200
    assert _opened(client, vid, "/f5").status_code == 200  # opened again

    recent = _paths(client.get("/shortcuts").json, "recent")
    assert len(recent) == RECENT_KEPT
    assert recent[:2] == ["/f5", f"/f{RECENT_KEPT + 2}"]
    assert recent.count("/f5") == 1 and "/f0" not in recent


def test_a_user_holds_only_so_many_pins(plain):
    client, vid = plain
    for n in range(PINNED_MAX):
        assert _pin(client, vid, f"/p{n}").status_code == 200

    r = _pin(client, vid, "/one-more")

    assert (r.status_code, r.json["error"]) == (409, f"{PINNED_MAX} pins at most")
    assert _pin(client, vid, "/p0").status_code == 200  # pinned already


@pytest.mark.parametrize("path", [None, "", "notes.md", 7])
def test_what_is_not_a_path_in_the_volume_is_refused(plain, path):
    client, vid = plain

    assert _pin(client, vid, path).status_code == 400
    assert _opened(client, vid, path).status_code == 400


def test_a_volume_that_is_not_there_is_refused(plain):
    client, _vid = plain

    assert _pin(client, "nope", "/a").status_code == 404
    assert _opened(client, "nope", "/a").status_code == 404


def test_a_deleted_file_takes_its_items_with_it_and_a_folder_what_is_under_it(plain):
    client, vid = plain
    client.post(f"/volumes/{vid}/files/mkdir?path=/2026", headers=_H)
    _put(client, vid, "/2026/a.txt")
    _put(client, vid, "/2026b.txt")
    for path in ("/2026", "/2026/a.txt", "/2026b.txt"):
        _pin(client, vid, path)
        _opened(client, vid, path)

    assert (
        client.delete(f"/volumes/{vid}/files?path=/2026", headers=_H).status_code == 204
    )

    body = client.get("/shortcuts").json
    assert _paths(body, "pinned") == ["/2026b.txt"]
    assert _paths(body, "recent") == ["/2026b.txt"]


def test_a_moved_folder_keeps_its_items_under_the_new_path_and_a_copy_does_not(plain):
    client, vid = plain
    client.post(f"/volumes/{vid}/files/mkdir?path=/raw", headers=_H)
    _put(client, vid, "/raw/a.txt")
    _pin(client, vid, "/raw", "dir")
    _pin(client, vid, "/raw/a.txt")

    r = client.post(
        f"/volumes/{vid}/files/transfer",
        json={"op": "copy", "src": "/raw", "dst": "/copy"},
        headers=_H,
    )
    assert r.status_code == 200, r.json
    assert sorted(_paths(client.get("/shortcuts").json, "pinned")) == [
        "/raw",
        "/raw/a.txt",
    ]

    r = client.post(
        f"/volumes/{vid}/files/transfer",
        json={"op": "move", "src": "/raw", "dst": "/edited"},
        headers=_H,
    )
    assert r.status_code == 200, r.json
    assert sorted(_paths(client.get("/shortcuts").json, "pinned")) == [
        "/edited",
        "/edited/a.txt",
    ]


def test_a_deleted_volume_and_a_deleted_drive_take_their_items(host):
    client = host().test_client()
    fid, (a, b) = _drive(client, "photos", {"name": "a"}, {"name": "b"})
    for vid in (a, b):
        _attach(client, vid)
        _pin(client, vid, "/x")
        _opened(client, vid, "/x")

    assert client.delete(f"/volumes/{a}", headers=_H).status_code == 204
    body = client.get("/shortcuts").json
    assert [i["volume"] for i in body["pinned"] + body["recent"]] == [b, b]

    assert client.delete(f"/filesystems/{fid}", headers=_H).status_code == 204
    assert client.get("/shortcuts").json == {"pinned": [], "recent": []}


def test_an_encrypted_volume_s_items_are_for_the_client_that_is_attached(host):
    app = host()
    mine, other = app.test_client(), app.test_client()
    _fid, (vid,) = _drive(
        mine, "safe", {"name": "vault", "encrypted": True, "pin": _PIN}
    )
    attached = _attach(mine, vid, _PIN)
    assert _pin(mine, vid, "/will.txt", headers=attached).status_code == 200
    assert _opened(mine, vid, "/will.txt", headers=attached).status_code == 200

    # with sign-in off the lists are shared, and still say nothing here
    assert other.get("/shortcuts").json == {"pinned": [], "recent": []}
    assert _pin(other, vid, "/guess.txt").status_code == 401
    assert _opened(other, vid, "/guess.txt").status_code == 401
    assert _paths(mine.get("/shortcuts", headers=attached).json, "pinned") == [
        "/will.txt"
    ]

    # detached, the client that pinned it is told nothing either
    assert mine.delete(f"/volumes/{vid}/mount", headers=attached).status_code == 204
    assert mine.get("/shortcuts", headers=attached).json == {
        "pinned": [],
        "recent": [],
    }


def test_each_user_has_their_own_lists(host):
    app = host(sign_in=True)
    admin = _signed_in(app)
    r = admin.post(
        "/users",
        json={"username": _USER[0], "password": _USER[1], "admin": False},
        headers=_H,
    )
    assert r.status_code == 201, r.json
    user = _signed_in(app, _USER)
    _fid, (vid,) = _drive(admin, "photos", {"name": "main"})
    _attach(admin, vid)

    _pin(admin, vid, "/admins.txt")
    _pin(user, vid, "/users.txt")
    _opened(user, vid, "/users.txt")

    assert _paths(admin.get("/shortcuts").json, "pinned") == ["/admins.txt"]
    assert _paths(admin.get("/shortcuts").json, "recent") == []
    assert _paths(user.get("/shortcuts").json, "pinned") == ["/users.txt"]
    assert app.test_client().get("/shortcuts").status_code == 401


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
