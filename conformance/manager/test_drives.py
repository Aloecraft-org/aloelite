# ./conformance/manager/test_drives.py
# License: Apache-2.0
"""Drives and volumes: making, listing, renaming, deleting, and moving a
drive between hosts as one file (export, import)."""

import os
import uuid

from .conftest import attach, new_drive


def _drive(client, fid):
    return next(d for d in client.get("/filesystems").json() if d["id"] == fid)


def test_a_drive_is_made_with_its_volumes(client):
    name = f"Photos {uuid.uuid4().hex[:6]}"
    made = new_drive(client, "a", {"name": "b"}, name=name)
    assert made["display_name"] == name
    assert [v["name"] for v in made["volumes"]] == ["a", "b"]
    for v in made["volumes"]:
        assert set(v) == {"id", "name", "encrypted", "mounted"}
        assert v["encrypted"] is False and v["mounted"] is False
    d = _drive(client, made["id"])
    assert d["display_name"] == name
    assert isinstance(d["created_at"], (int, float))
    assert isinstance(d["size_bytes"], int) and d["size_bytes"] > 0
    assert d["mount"] is None
    assert d["webdav"] is None
    assert sorted(v["name"] for v in d["volumes"]) == ["a", "b"]
    item = d["volumes"][0]
    assert {
        "id",
        "name",
        "fs_id",
        "encrypted",
        "mounted",
        "frontend",
        "attached",
        "other_mounts",
        "auto_mount",
        "webdav",
    } <= set(item)
    assert item["fs_id"] == made["id"]
    assert item["mounted"] is False and item["attached"] is False
    assert item["frontend"] is None and item["other_mounts"] == 0
    assert item["auto_mount"] is False and item["webdav"] is None


def test_a_drive_may_start_empty(client):
    made = new_drive(client)
    assert made["volumes"] == []
    assert _drive(client, made["id"])["volumes"] == []


def test_the_volumes_listing_holds_every_volume(client):
    made = new_drive(client, "x")
    vid = made["volumes"][0]["id"]
    listed = {v["id"]: v for v in client.get("/volumes").json()}
    assert listed[vid]["name"] == "x"
    assert listed[vid]["fs_id"] == made["id"]


def test_a_drive_needs_a_name(client):
    for body in (
        {},
        {"display_name": ""},
        {"display_name": "   "},
        {"display_name": 3},
    ):
        r = client.post("/filesystems", json_body=body)
        assert r.status == 400, body
        assert "error" in r.json()


def test_a_drive_refuses_bad_volume_lists(client):
    cases = [
        {"display_name": "d", "volumes": "a"},
        {"display_name": "d", "volumes": [{"name": "a"}, {"name": "a"}]},
        {"display_name": "d", "volumes": [{}]},
        {"display_name": "d", "volumes": ["a"]},
        {"display_name": "d", "volumes": [{"name": "a", "encrypted": True}]},
        {"display_name": "d", "volumes": [{"name": "a", "pin": "1234"}]},
    ]
    before = len(client.get("/filesystems").json())
    for body in cases:
        r = client.post("/filesystems", json_body=body)
        assert r.status == 400, body
    assert len(client.get("/filesystems").json()) == before


def test_chunk_size_is_held_to_the_hosts_range(client):
    for bad in (1024, 64 << 20, "1M", True):
        r = client.post(
            "/filesystems", json_body={"display_name": "d", "chunk_size": bad}
        )
        assert r.status == 400, bad
    made = client.post(
        "/filesystems",
        json_body={
            "display_name": "d",
            "volumes": [{"name": "v"}],
            "chunk_size": 65536,
        },
    ).json()
    vid = made["volumes"][0]["id"]
    assert client.get(f"/volumes/{vid}/info").json()["chunk_size"] == 65536


def test_a_volume_without_a_drive_makes_one(client):
    name = f"solo-{uuid.uuid4().hex[:6]}"
    r = client.post("/volumes", json_body={"name": name})
    assert r.status == 201
    body = r.json()
    assert body == {
        "id": body["id"],
        "name": name,
        "encrypted": False,
        "mounted": False,
    }
    fid = next(
        v["fs_id"] for v in client.get("/volumes").json() if v["id"] == body["id"]
    )
    assert _drive(client, fid)["display_name"] == name


def test_a_volume_in_a_drive(client):
    made = new_drive(client, "first")
    r = client.post("/volumes", json_body={"name": "second", "fs_id": made["id"]})
    assert r.status == 201
    assert sorted(v["name"] for v in _drive(client, made["id"])["volumes"]) == [
        "first",
        "second",
    ]
    again = client.post("/volumes", json_body={"name": "second", "fs_id": made["id"]})
    assert again.status == 409
    missing = client.post("/volumes", json_body={"name": "x", "fs_id": "nope"})
    assert missing.status == 404


def test_a_volume_needs_a_name_and_a_consistent_pin(client):
    assert client.post("/volumes", json_body={}).status == 400
    assert (
        client.post("/volumes", json_body={"name": "v", "encrypted": True}).status
        == 400
    )
    assert client.post("/volumes", json_body={"name": "v", "pin": "1"}).status == 400


def test_rename_a_drive(client):
    made = new_drive(client)
    r = client.patch(
        f"/filesystems/{made['id']}", json_body={"display_name": " New name "}
    )
    assert r.status == 200
    assert r.json() == {"id": made["id"], "display_name": "New name"}
    assert _drive(client, made["id"])["display_name"] == "New name"
    assert client.patch(f"/filesystems/{made['id']}", json_body={}).status == 400
    assert (
        client.patch("/filesystems/nope", json_body={"display_name": "x"}).status == 404
    )


def test_delete_a_volume_keeps_its_drive(client):
    made = new_drive(client, "only")
    vid = made["volumes"][0]["id"]
    attach(client, vid)
    assert client.delete(f"/volumes/{vid}").status == 204
    assert all(v["id"] != vid for v in client.get("/volumes").json())
    assert _drive(client, made["id"])["volumes"] == []
    assert client.delete(f"/volumes/{vid}").status == 404
    # the name is free again in the drive's file
    r = client.post("/volumes", json_body={"name": "only", "fs_id": made["id"]})
    assert r.status == 201


def test_delete_a_drive_removes_its_file(client, server):
    made = new_drive(client, "a", "b")
    attach(client, made["volumes"][0]["id"])
    path = os.path.join(server.root, f"{made['id']}.sqlite")
    assert os.path.exists(path)
    assert client.delete(f"/filesystems/{made['id']}").status == 204
    assert not os.path.exists(path)
    assert all(d["id"] != made["id"] for d in client.get("/filesystems").json())
    vids = {v["id"] for v in made["volumes"]}
    assert not vids & {v["id"] for v in client.get("/volumes").json()}
    assert client.delete(f"/filesystems/{made['id']}").status == 404


def test_the_data_folder_holds_the_drive_and_its_record(client, server):
    import json

    made = new_drive(client, "v")
    with open(os.path.join(server.root, "volumes.json")) as f:
        doc = json.load(f)
    assert doc["version"] == 2
    fs = doc["filesystems"][made["id"]]
    assert fs["sqlite_path"].endswith(f"{made['id']}.sqlite")
    vid = made["volumes"][0]["id"]
    assert doc["volumes"][vid]["fs_id"] == made["id"]
    assert doc["volumes"][vid]["name"] == "v"


def test_export_and_import_a_drive(client):
    made = new_drive(client, "docs", name="Carry")
    vid = made["volumes"][0]["id"]
    attach(client, vid)
    assert (
        client.upload(
            f"/volumes/{vid}/files/upload", "a.txt", b"hello", query={"path": "/"}
        ).status
        == 201
    )

    r = client.get(f"/filesystems/{made['id']}/export")
    assert r.status == 200
    assert r.body[:16] == b"SQLite format 3\x00"
    assert r.headers["Content-Disposition"] == 'attachment; filename="Carry.sqlite"'
    assert int(r.headers["Content-Length"]) == len(r.body)
    again = client.get(f"/volumes/{vid}/export")
    assert again.status == 200 and again.body[:16] == b"SQLite format 3\x00"

    imp = client.upload("/filesystems/import", "Carried.sqlite", r.body)
    assert imp.status == 201, imp
    body = imp.json()
    assert body["display_name"] == "Carried.sqlite"
    assert [v["name"] for v in body["volumes"]] == ["docs"]
    new_vid = body["volumes"][0]["id"]
    assert new_vid != vid
    attach(client, new_vid)
    got = client.get(f"/volumes/{new_vid}/files/download", query={"path": "/a.txt"})
    assert got.body == b"hello"


def test_export_of_a_missing_drive_is_404(client):
    assert client.get("/filesystems/nope/export").status == 404
    assert client.get("/volumes/nope/export").status == 404


def test_import_refuses_what_is_not_a_drive(client):
    assert (
        client.upload("/filesystems/import", "x.sqlite", b"not sqlite at all!").status
        == 400
    )
    r = client.post(
        "/filesystems/import",
        body=b"",
        headers={"Content-Type": "multipart/form-data; boundary=x"},
    )
    assert r.status == 400


def test_import_refuses_an_sqlite_file_that_is_not_aloelite(client, tmp_path):
    import sqlite3

    path = tmp_path / "other.sqlite"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (x)")
    con.commit()
    con.close()
    before = len(client.get("/filesystems").json())
    r = client.upload("/filesystems/import", "other.sqlite", path.read_bytes())
    assert r.status == 400
    assert len(client.get("/filesystems").json()) == before


def test_export_name_gets_an_extension_and_loses_its_path(client):
    made = new_drive(client, name='a/b"c')
    r = client.get(f"/filesystems/{made['id']}/export")
    assert r.headers["Content-Disposition"] == 'attachment; filename="bc.sqlite"'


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
