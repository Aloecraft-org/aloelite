# ./conformance/manager/test_shortcuts.py
# License: Apache-2.0
"""Pinned and Recent: a person's two lists, and how they follow a file
that is deleted or moved through the files routes."""

from .conftest import attach, new_drive


def _vol(client, name="Shorts"):
    made = new_drive(client, "v", name=name)
    vid = made["volumes"][0]["id"]
    attach(client, vid)
    for f in ("a.txt", "b.txt"):
        client.upload(f"/volumes/{vid}/files/upload", f, b"x", query={"path": "/"})
    client.post(f"/volumes/{vid}/files/mkdir", query={"path": "/dir/sub"})
    return made["id"], vid


def _mine(lists, vid):
    return {k: [i["path"] for i in v if i["volume"] == vid] for k, v in lists.items()}


def test_pin_and_unpin(client):
    fid, vid = _vol(client)
    r = client.put("/shortcuts/pinned", json_body={"volume": vid, "path": "/a.txt"})
    assert r.status == 200
    item = next(i for i in r.json()["pinned"] if i["volume"] == vid)
    assert item == {
        "volume": vid,
        "path": "/a.txt",
        "type": "file",
        "at": item["at"],
        "name": "a.txt",
        "volume_name": "v",
        "drive": fid,
        "drive_name": "Shorts",
    }
    r = client.put(
        "/shortcuts/pinned", json_body={"volume": vid, "path": "/dir/", "type": "dir"}
    )
    pinned = [i for i in r.json()["pinned"] if i["volume"] == vid]
    assert pinned[0]["path"] == "/dir" and pinned[0]["type"] == "dir"
    r = client.delete("/shortcuts/pinned", query={"volume": vid, "path": "/a.txt"})
    assert r.status == 200
    assert _mine(r.json(), vid)["pinned"] == ["/dir"]
    # unpinning what is not pinned is fine
    assert (
        client.delete("/shortcuts/pinned", query={"volume": vid, "path": "/zz"}).status
        == 200
    )


def test_recent_is_newest_first_and_kept_short(client):
    _fid, vid = _vol(client)
    for i in range(14):
        r = client.post(
            "/shortcuts/recent", json_body={"volume": vid, "path": f"/f{i}"}
        )
        assert r.status == 200
    recent = _mine(client.get("/shortcuts").json(), vid)["recent"]
    assert recent == [f"/f{i}" for i in range(13, 1, -1)]


def test_refusals(client):
    _fid, vid = _vol(client)
    assert (
        client.put(
            "/shortcuts/pinned", json_body={"volume": "nope", "path": "/a"}
        ).status
        == 404
    )
    assert (
        client.put("/shortcuts/pinned", json_body={"volume": vid, "path": "a"}).status
        == 400
    )
    assert client.put("/shortcuts/pinned", json_body={"volume": vid}).status == 400
    assert (
        client.post("/shortcuts/recent", json_body={"volume": vid, "path": 3}).status
        == 400
    )
    assert (
        client.delete("/shortcuts/pinned", query={"volume": vid, "path": "x"}).status
        == 400
    )


def test_delete_and_move_carry_the_lists(client):
    _fid, vid = _vol(client)
    for p in ("/a.txt", "/dir", "/dir/sub"):
        client.put("/shortcuts/pinned", json_body={"volume": vid, "path": p})
    client.post("/shortcuts/recent", json_body={"volume": vid, "path": "/b.txt"})
    client.post(
        f"/volumes/{vid}/files/transfer",
        json_body={"op": "move", "src": "/dir", "dst": "/moved"},
    )
    lists = _mine(client.get("/shortcuts").json(), vid)
    assert sorted(lists["pinned"]) == ["/a.txt", "/moved", "/moved/sub"]
    client.delete(f"/volumes/{vid}/files", query={"path": "/moved"})
    client.delete(f"/volumes/{vid}/files", query={"path": "/b.txt"})
    lists = _mine(client.get("/shortcuts").json(), vid)
    assert lists == {"pinned": ["/a.txt"], "recent": []}
    # a copy carries nothing
    client.post(
        f"/volumes/{vid}/files/transfer",
        json_body={"op": "copy", "src": "/a.txt", "dst": "/c.txt"},
    )
    assert _mine(client.get("/shortcuts").json(), vid)["pinned"] == ["/a.txt"]


def test_a_deleted_volume_takes_its_items(client):
    _fid, vid = _vol(client)
    client.put("/shortcuts/pinned", json_body={"volume": vid, "path": "/a.txt"})
    client.delete(f"/volumes/{vid}")
    assert _mine(client.get("/shortcuts").json(), vid) == {"pinned": [], "recent": []}


def test_a_renamed_drive_shows_its_new_name(client):
    fid, vid = _vol(client, name="Before")
    client.put("/shortcuts/pinned", json_body={"volume": vid, "path": "/a.txt"})
    client.patch(f"/filesystems/{fid}", json_body={"display_name": "After"})
    item = next(
        i for i in client.get("/shortcuts").json()["pinned"] if i["volume"] == vid
    )
    assert item["drive_name"] == "After"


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
