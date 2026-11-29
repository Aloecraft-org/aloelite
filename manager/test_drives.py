# ./manager/test_drives.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
A drive as a thing of its own: made with the volumes it starts with (POST
/filesystems), left standing when its last volume goes, and deleted only
when it is asked to be (DELETE /filesystems/<fid>).
"""

from __future__ import annotations

import io
import os

import pytest

from manager import users as musers
from manager.api import create_app
from manager.config import Config
from manager.engine.direct import DirectSessionRegistry
from manager.engine.store import JsonVolumeStore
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


def _in_the_file(host, fid) -> list[str]:
    from aloelite.aloelite import Aloelite

    with Aloelite(host.store.get_fs(fid).sqlite_path) as fs:
        return sorted(v.name for v in fs.list_volumes())


def test_a_drive_is_made_with_its_name_and_its_volumes(host):
    client = host().test_client()

    fid, (main, private) = _drive(
        client,
        "photos",
        {"name": "main"},
        {"name": "private", "encrypted": True, "pin": _PIN},
    )

    (listed,) = client.get("/filesystems").json
    assert (listed["id"], listed["display_name"]) == (fid, "photos")
    assert [(v["name"], v["encrypted"]) for v in listed["volumes"]] == [
        ("main", False),
        ("private", True),
    ]
    assert _in_the_file(host, fid) == ["main", "private"]
    # both are usable as made: the plain one as it is, the other by its PIN
    _attach(client, main)
    _attach(client, private, _PIN)
    r = client.post(
        f"/volumes/{private}/mount", json={"mode": "direct", "pin": "no"}, headers=_H
    )
    assert r.status_code == 400, r.json


def test_a_drive_may_be_made_empty_and_filled_later(host):
    client = host().test_client()

    fid, volumes = _drive(client, "later")

    assert volumes == [] and _in_the_file(host, fid) == []
    r = client.post("/volumes", json={"name": "first", "fs_id": fid}, headers=_H)
    assert r.status_code == 201, r.json
    assert _in_the_file(host, fid) == ["first"]


@pytest.mark.parametrize(
    "body, says",
    [
        ({"volumes": [{"name": "main"}]}, "display_name is required"),
        ({"display_name": "  "}, "display_name is required"),
        ({"display_name": "d", "volumes": "main"}, "volumes is a list"),
        ({"display_name": "d", "volumes": [{}]}, "name is required"),
        (
            {"display_name": "d", "volumes": [{"name": "a"}, {"name": "a"}]},
            "two volumes are named a",
        ),
        (
            {"display_name": "d", "volumes": [{"name": "a", "encrypted": True}]},
            "pin is required when encrypted is true",
        ),
        (
            {"display_name": "d", "volumes": [{"name": "a", "pin": "x"}]},
            "pin must be omitted when encrypted is false",
        ),
        (
            {"display_name": "d", "chunk_size": 1},
            "chunk_size must be between 4 KiB and 16 MiB on this host",
        ),
    ],
)
def test_a_drive_that_cannot_be_made_whole_is_not_made(host, body, says):
    client = host().test_client()

    r = client.post("/filesystems", json=body, headers=_H)

    assert (r.status_code, r.json["error"]) == (400, says)
    assert client.get("/filesystems").json == []
    assert [n for n in os.listdir(host.root) if n.endswith(".sqlite")] == []


def test_the_chunk_size_is_given_to_every_volume_made_with_the_drive(host):
    client = host().test_client()

    _fid, (a, b) = _drive(
        client, "db", {"name": "a"}, {"name": "b"}, chunk_size=64 << 10
    )

    for vid in (a, b):
        assert client.get(f"/volumes/{vid}/info").json["chunk_size"] == 64 << 10


def test_who_may_create_a_drive_is_the_hosts(host):
    app = host(sign_in=True, create_drive="admins")
    admin = _signed_in(app)
    r = admin.post(
        "/users",
        json={"username": _USER[0], "password": _USER[1], "admin": False},
        headers=_H,
    )
    assert r.status_code == 201, r.json
    user = _signed_in(app, _USER)

    r = user.post("/filesystems", json={"display_name": "mine"}, headers=_H)

    assert (r.status_code, r.json["error"]) == (
        403,
        "this host lets only admins create a drive",
    )
    assert (
        admin.post(
            "/filesystems", json={"display_name": "ours"}, headers=_H
        ).status_code
        == 201
    )


def test_a_drive_and_its_volumes_are_in_the_history(host):
    client = host().test_client()
    fid, _ = _drive(client, "photos", {"name": "main"}, {"name": "raw"})

    assert client.delete(f"/filesystems/{fid}", headers=_H).status_code == 204

    told = [e["text"] for e in reversed(client.get("/events").json["events"])]
    assert told == [
        "created drive photos",
        "created volume main in drive photos",
        "created volume raw in drive photos",
        "deleted volume main from drive photos",
        "deleted volume raw from drive photos",
        "deleted drive photos",
    ]


def test_an_empty_drive_can_be_downloaded_and_imported_again(host):
    client = host().test_client()
    fid, _ = _drive(client, "empty")

    data = client.get(f"/filesystems/{fid}/export").data
    r = client.post(
        "/filesystems/import",
        data={"file": (io.BytesIO(data), "empty.sqlite")},
        headers=_H,
        content_type="multipart/form-data",
    )

    assert r.status_code == 201, r.json
    assert r.json["volumes"] == []
    assert len(client.get("/filesystems").json) == 2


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
