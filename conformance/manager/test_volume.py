# ./conformance/manager/test_volume.py
# License: Apache-2.0
"""A volume itself: what it is and keeps (info), freeing space (prune),
the drive's file (stat, checkpoint), and the engine's mounts on it."""

from .conftest import attach, new_drive


def _put(client, vid, name, data):
    r = client.upload(f"/volumes/{vid}/files/upload", name, data, query={"path": "/"})
    assert r.status == 201, r


def test_info_needs_no_attach(client):
    made = new_drive(client, "v", name="Infos")
    vid = made["volumes"][0]["id"]
    r = client.get(f"/volumes/{vid}/info")
    assert r.status == 200
    info = r.json()
    assert info["id"] == vid
    assert info["name"] == "v"
    assert info["drive"] == {"id": made["id"], "name": "Infos"}
    assert isinstance(info["created_at"], (int, float)) and info["created_at"] > 1e9
    assert info["encryption"] == "none"
    assert info["chunk_size"] == 1 << 20
    assert info["retention"] is None
    assert info["retention_on_delete"] == 1
    assert info["can_change"] is True


def test_info_of_a_missing_volume(client):
    assert client.get("/volumes/nope/info").status == 404
    assert client.patch("/volumes/nope/info", json_body={"retention": 2}).status == 404


def test_change_retention(client):
    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    r = client.patch(f"/volumes/{vid}/info", json_body={"retention": 3})
    assert r.status == 200
    assert r.json()["retention"] == 3
    r = client.patch(
        f"/volumes/{vid}/info", json_body={"retention": None, "retention_on_delete": 0}
    )
    assert r.status == 200
    assert r.json()["retention"] is None
    assert r.json()["retention_on_delete"] == 0
    # and while attached, through the session's own connection
    attach(client, vid)
    r = client.patch(f"/volumes/{vid}/info", json_body={"retention_on_delete": 5})
    assert r.status == 200 and r.json()["retention_on_delete"] == 5
    assert client.get(f"/volumes/{vid}/info").json()["retention_on_delete"] == 5


def test_change_retention_refusals(client):
    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    for body in (
        {},
        [],
        {"name": "x"},
        {"retention": 0},
        {"retention": -1},
        {"retention": "2"},
        {"retention": True},
        {"retention_on_delete": -2},
        {"retention_on_delete": None},
        {"retention_on_delete": 1.5},
    ):
        r = client.patch(f"/volumes/{vid}/info", json_body=body)
        assert r.status == 400, body


def test_prune(client):
    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    attach(client, vid)
    for i in range(4):
        _put(client, vid, "f", bytes([i]) * 70000)
    _put(client, vid, "gone", b"x" * 5000)
    client.delete(f"/volumes/{vid}/files", query={"path": "/gone"})
    client.patch(
        f"/volumes/{vid}/info", json_body={"retention": 1, "retention_on_delete": 0}
    )
    r = client.post(f"/volumes/{vid}/prune")
    assert r.status == 200
    body = r.json()
    assert set(body) == {"entries", "versions", "chunks", "freed_bytes"}
    assert body["entries"] >= 1
    assert body["versions"] >= 3
    assert body["chunks"] >= 1
    assert isinstance(body["freed_bytes"], int) and body["freed_bytes"] >= 0
    got = client.get(f"/volumes/{vid}/files/download", query={"path": "/f"})
    assert got.body == bytes([3]) * 70000
    again = client.post(f"/volumes/{vid}/prune").json()
    assert again["entries"] == again["versions"] == again["chunks"] == 0
    assert client.post("/volumes/nope/prune").status == 404


def test_prune_without_an_attach(client):
    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    assert client.post(f"/volumes/{vid}/prune").status == 200


def test_pin_change_on_a_plain_volume(client):
    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    r = client.post(f"/volumes/{vid}/pin", json_body={"pin": "a", "new_pin": "b"})
    assert r.status == 400
    assert (
        client.post("/volumes/nope/pin", json_body={"pin": "a", "new_pin": "b"}).status
        == 404
    )


def test_stat(client):
    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    r = client.get(f"/volumes/{vid}/stat")
    assert r.status == 200
    body = r.json()
    assert body["id"] == vid and body["name"] == "v"
    assert isinstance(body["size_bytes"], int) and body["size_bytes"] > 0
    assert isinstance(body["mtime"], (int, float))
    assert body["mounted"] is False
    assert client.get("/volumes/nope/stat").status == 404


def test_checkpoint(client):
    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    attach(client, vid)
    _put(client, vid, "f", b"x" * 10000)
    r = client.post(f"/volumes/{vid}/checkpoint")
    assert r.status == 200
    body = r.json()
    assert body["id"] == vid
    assert isinstance(body["wal_frames_checkpointed"], int)
    assert body["wal_frames_remaining"] == 0
    assert client.post("/volumes/nope/checkpoint").status == 404


def test_mounts_listing(client):
    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    assert client.get(f"/volumes/{vid}/mounts").json() == []
    attach(client, vid)
    rows = client.get(f"/volumes/{vid}/mounts").json()
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == {
        "id",
        "volume",
        "label",
        "mount_path",
        "state",
        "expires_at",
        "created_at",
        "principal",
    }
    assert row["state"] == "active"
    assert row["mount_path"] == "/"
    assert row["label"] == "v:/"
    assert row["principal"] is None
    client.delete(f"/volumes/{vid}/mount")
    assert client.get(f"/volumes/{vid}/mounts").json() == []
    history = client.get(f"/volumes/{vid}/mounts", query={"all": "1"}).json()
    assert [r["state"] for r in history] == ["unmounted"]
    assert client.get("/volumes/nope/mounts").status == 404


def test_other_mounts_count_what_this_server_does_not_hold(client, server):
    # a mount made by another program on the drive's file, while the server
    # has the file open (so that a -shm is beside it)
    import os
    import sqlite3

    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    attach(client, vid)
    path = os.path.join(server.root, f"{made['id']}.sqlite")
    from aloelite.aloelite import Aloelite

    with Aloelite(path) as fs:
        m = fs.mount("v", allow_overlap=True)
        item = next(v for v in client.get("/volumes").json() if v["id"] == vid)
        assert item["other_mounts"] == 1
        m.unmount()
    item = next(v for v in client.get("/volumes").json() if v["id"] == vid)
    assert item["other_mounts"] == 0
    del sqlite3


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
