# ./conformance/manager/test_files.py
# License: Apache-2.0
"""Attaching a plain volume and the files routes over it: list, upload,
download (whole, a range, inline), make a folder, move, copy, delete."""

from .conftest import attach, new_drive


def _ls(client, vid, path="/"):
    r = client.get(f"/volumes/{vid}/files", query={"path": path})
    assert r.status == 200, r
    return {e["name"]: e for e in r.json()}


def _put(client, vid, name, data, path="/"):
    r = client.upload(f"/volumes/{vid}/files/upload", name, data, query={"path": path})
    assert r.status == 201, r
    return r


def test_attach_a_plain_volume(client):
    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    r = client.post(f"/volumes/{vid}/mount", json_body={"mode": "direct"})
    assert r.status == 200
    assert r.json() == {"id": vid, "frontend": "direct"}
    item = next(v for v in client.get("/volumes").json() if v["id"] == vid)
    assert item["mounted"] is True and item["attached"] is True
    assert item["frontend"] == "direct"
    assert item["mountpoint"] is None
    assert "host_path" not in item
    st = client.get(f"/volumes/{vid}/mount").json()
    assert st == {
        "id": vid,
        "mounted": True,
        "mountpoint": None,
        "frontend": "direct",
        "ready": True,
    }
    again = client.post(f"/volumes/{vid}/mount", json_body={"mode": "direct"})
    assert again.status == 409


def test_detach(client):
    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    attach(client, vid)
    assert client.delete(f"/volumes/{vid}/mount").status == 204
    item = next(v for v in client.get("/volumes").json() if v["id"] == vid)
    assert item["mounted"] is False and item["attached"] is False
    assert item["frontend"] is None
    assert client.get(f"/volumes/{vid}/mount").json()["ready"] is False
    assert client.delete(f"/volumes/{vid}/mount").status == 404


def test_mount_and_files_of_a_missing_volume(client):
    assert (
        client.post("/volumes/nope/mount", json_body={"mode": "direct"}).status == 404
    )
    assert client.delete("/volumes/nope/mount").status == 404
    assert client.get("/volumes/nope/mount").status == 404
    assert client.get("/volumes/nope/files").status == 404


def test_a_pin_on_a_plain_volume_is_refused(client):
    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    r = client.post(
        f"/volumes/{vid}/mount", json_body={"mode": "direct", "pin": "1234"}
    )
    assert r.status == 400


def test_persist_is_not_for_an_attach(client):
    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    r = client.post(
        f"/volumes/{vid}/mount", json_body={"mode": "direct", "persist": True}
    )
    assert r.status == 400


def test_files_need_an_attach(client):
    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    assert client.get(f"/volumes/{vid}/files").status == 409
    assert (
        client.get(f"/volumes/{vid}/files/download", query={"path": "/a"}).status == 409
    )
    assert client.upload(f"/volumes/{vid}/files/upload", "a", b"x").status == 409
    assert (
        client.post(f"/volumes/{vid}/files/mkdir", query={"path": "/d"}).status == 409
    )
    assert client.delete(f"/volumes/{vid}/files", query={"path": "/a"}).status == 409
    r = client.post(
        f"/volumes/{vid}/files/transfer",
        json_body={"op": "move", "src": "/a", "dst": "/b"},
    )
    assert r.status == 409


def test_an_empty_volume_lists_nothing(client, drive):
    _fid, vid = drive
    assert client.get(f"/volumes/{vid}/files").json() == []


def test_upload_list_download(client, drive):
    _fid, vid = drive
    r = _put(client, vid, "hello.txt", b"hello world")
    assert r.json() == {"name": "hello.txt", "names": ["hello.txt"]}
    entry = _ls(client, vid)["hello.txt"]
    assert entry["type"] == "file"
    assert entry["size"] == 11
    assert isinstance(entry["mtime"], (int, float)) and entry["mtime"] > 1e9
    got = client.get(f"/volumes/{vid}/files/download", query={"path": "/hello.txt"})
    assert got.status == 200
    assert got.body == b"hello world"
    assert got.headers["Content-Type"] == "application/octet-stream"
    assert got.headers["Content-Disposition"] == 'attachment; filename="hello.txt"'
    assert got.headers["Accept-Ranges"] == "bytes"
    assert got.headers["Cache-Control"] == "no-store"
    assert got.headers["ETag"].startswith('"')
    assert got.headers["Content-Length"] == "11"


def test_upload_replaces_a_file(client, drive):
    _fid, vid = drive
    _put(client, vid, "a.txt", b"one")
    _put(client, vid, "a.txt", b"second")
    got = client.get(f"/volumes/{vid}/files/download", query={"path": "/a.txt"})
    assert got.body == b"second"


def test_upload_into_a_folder_and_a_path_in_the_name(client, drive):
    _fid, vid = drive
    assert (
        client.post(f"/volumes/{vid}/files/mkdir", query={"path": "/docs"}).status
        == 201
    )
    _put(client, vid, "../../x/b.txt", b"b", path="/docs")
    assert set(_ls(client, vid, "/docs")) == {"b.txt"}


def test_upload_needs_a_file_part(client, drive):
    _fid, vid = drive
    body = b'--x\r\nContent-Disposition: form-data; name="other"\r\n\r\nv\r\n--x--\r\n'
    r = client.post(
        f"/volumes/{vid}/files/upload",
        body=body,
        headers={"Content-Type": "multipart/form-data; boundary=x"},
    )
    assert r.status == 400
    assert client.upload(f"/volumes/{vid}/files/upload", "..", b"x").status == 400


def _form(*files):
    """A multipart body with one `file` field per (filename, data)."""
    boundary = "b0undary"
    body = b"".join(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        + data
        + b"\r\n"
        for name, data in files
    )
    body += f"--{boundary}--\r\n".encode()
    return body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}


def _uploads(client, vid):
    events = client.get(
        "/events", query={"kind": "volume.files_uploaded", "volume": vid}
    ).json()["events"]
    return [(e["subject"], e["detail"]) for e in events]


def test_several_files_are_one_upload_and_one_event(client, drive):
    _fid, vid = drive
    body, headers = _form(("a.jpg", b"aaa"), ("b.jpg", b"bbbb"))
    r = client.post(f"/volumes/{vid}/files/upload", body=body, headers=headers)
    assert r.status == 201
    assert r.json() == {"name": "a.jpg", "names": ["a.jpg", "b.jpg"]}
    ls = _ls(client, vid)
    assert {n: e["size"] for n, e in ls.items()} == {"a.jpg": 3, "b.jpg": 4}
    assert _uploads(client, vid) == [("2 files", {"path": "/", "files": 2})]
    _put(client, vid, "c.txt", b"c")
    assert _uploads(client, vid)[0] == ("1 file", {"path": "/", "files": 1})


def test_an_upload_stopped_by_a_bad_file_keeps_the_ones_before_it(client, drive):
    _fid, vid = drive
    body, headers = _form(("a.jpg", b"aaa"), ("..", b"x"), ("c.jpg", b"c"))
    r = client.post(f"/volumes/{vid}/files/upload", body=body, headers=headers)
    assert r.status == 400
    assert set(_ls(client, vid)) == {"a.jpg"}
    assert _uploads(client, vid) == [("1 file", {"path": "/", "files": 1})]


def test_an_upload_that_stores_nothing_is_not_an_event(client, drive):
    _fid, vid = drive
    assert client.upload(f"/volumes/{vid}/files/upload", "..", b"x").status == 400
    assert _uploads(client, vid) == []


def test_a_large_file_round_trips(client, drive):
    _fid, vid = drive
    data = bytes(range(256)) * (3 * 4096 + 17)  # several chunks, a ragged end
    _put(client, vid, "big.bin", data)
    got = client.get(f"/volumes/{vid}/files/download", query={"path": "/big.bin"})
    assert got.body == data


def test_ranges(client, drive):
    _fid, vid = drive
    _put(client, vid, "r.bin", b"0123456789")
    url = f"/volumes/{vid}/files/download"
    q = {"path": "/r.bin"}
    r = client.get(url, query=q, headers={"Range": "bytes=2-5"})
    assert r.status == 206 and r.body == b"2345"
    assert r.headers["Content-Range"] == "bytes 2-5/10"
    assert r.headers["Content-Length"] == "4"
    r = client.get(url, query=q, headers={"Range": "bytes=7-"})
    assert r.status == 206 and r.body == b"789"
    r = client.get(url, query=q, headers={"Range": "bytes=-3"})
    assert r.status == 206 and r.body == b"789"
    r = client.get(url, query=q, headers={"Range": "bytes=8-100"})
    assert r.status == 206 and r.body == b"89"
    r = client.get(url, query=q, headers={"Range": "bytes=10-"})
    assert r.status == 416
    assert r.headers["Content-Range"] == "bytes */10"
    # several ranges, or one that does not parse: the whole file
    r = client.get(url, query=q, headers={"Range": "bytes=0-1,3-4"})
    assert r.status == 200 and r.body == b"0123456789"
    r = client.get(url, query=q, headers={"Range": "lines=1-2"})
    assert r.status == 200


def test_if_range(client, drive):
    _fid, vid = drive
    _put(client, vid, "r.bin", b"0123456789")
    url = f"/volumes/{vid}/files/download"
    q = {"path": "/r.bin"}
    tag = client.get(url, query=q).headers["ETag"]
    r = client.get(url, query=q, headers={"Range": "bytes=0-1", "If-Range": tag})
    assert r.status == 206
    _put(client, vid, "r.bin", b"abcdefghij")
    assert client.get(url, query=q).headers["ETag"] != tag
    r = client.get(url, query=q, headers={"Range": "bytes=0-1", "If-Range": tag})
    assert r.status == 200 and r.body == b"abcdefghij"


def test_inline_types(client, drive):
    _fid, vid = drive
    url = f"/volumes/{vid}/files/download"
    for name, want in (
        ("notes.md", "text/plain"),
        ("Makefile", "text/plain"),
        (".bashrc", "text/plain"),
        ("main.rs", "text/plain"),
        ("a.png", "image/png"),
        ("page.html", "text/html"),
        ("a.unknownext", "application/octet-stream"),
    ):
        _put(client, vid, name, b"x")
        r = client.get(url, query={"path": f"/{name}", "inline": "1"})
        assert r.status == 200, name
        assert r.headers["Content-Type"].split(";")[0] == want, name
        assert r.headers["Content-Disposition"] == f'inline; filename="{name}"'


def test_download_of_what_is_not_a_file(client, drive):
    _fid, vid = drive
    url = f"/volumes/{vid}/files/download"
    assert client.get(url, query={"path": "/missing"}).status == 404
    client.post(f"/volumes/{vid}/files/mkdir", query={"path": "/d"})
    assert client.get(url, query={"path": "/d"}).status == 404


def test_listing_a_file_or_a_missing_folder_is_404(client, drive):
    _fid, vid = drive
    _put(client, vid, "f", b"x")
    assert client.get(f"/volumes/{vid}/files", query={"path": "/f"}).status == 404
    assert client.get(f"/volumes/{vid}/files", query={"path": "/nope"}).status == 404


def test_mkdir(client, drive):
    _fid, vid = drive
    r = client.post(f"/volumes/{vid}/files/mkdir", query={"path": "/a/b"})
    assert r.status == 201
    assert _ls(client, vid)["a"]["type"] == "dir"
    assert _ls(client, vid)["a"]["size"] == 0
    assert "b" in _ls(client, vid, "/a")
    assert client.post(f"/volumes/{vid}/files/mkdir", query={"path": "/"}).status == 400
    assert (
        client.post(f"/volumes/{vid}/files/mkdir", query={"path": "/a"}).status == 409
    )


def test_delete(client, drive):
    _fid, vid = drive
    _put(client, vid, "f", b"x")
    client.post(f"/volumes/{vid}/files/mkdir", query={"path": "/d/e"})
    _put(client, vid, "g", b"y", path="/d/e")
    assert client.delete(f"/volumes/{vid}/files", query={"path": "/f"}).status == 204
    assert client.delete(f"/volumes/{vid}/files", query={"path": "/d"}).status == 204
    assert _ls(client, vid) == {}
    assert client.delete(f"/volumes/{vid}/files", query={"path": "/f"}).status == 404
    assert client.delete(f"/volumes/{vid}/files", query={"path": "/"}).status == 400


def test_move_and_copy(client, drive):
    _fid, vid = drive
    _put(client, vid, "a.txt", b"A")
    url = f"/volumes/{vid}/files/transfer"
    r = client.post(url, json_body={"op": "copy", "src": "/a.txt", "dst": "/b.txt"})
    assert r.status == 200
    assert r.json() == {"src": "/a.txt", "dst": "/b.txt"}
    r = client.post(url, json_body={"op": "move", "src": "/a.txt", "dst": "/c.txt"})
    assert r.status == 200
    assert set(_ls(client, vid)) == {"b.txt", "c.txt"}
    got = client.get(f"/volumes/{vid}/files/download", query={"path": "/c.txt"})
    assert got.body == b"A"
    client.post(f"/volumes/{vid}/files/mkdir", query={"path": "/d"})
    r = client.post(url, json_body={"op": "move", "src": "/b.txt", "dst": "/d/b.txt"})
    assert r.status == 200
    assert set(_ls(client, vid, "/d")) == {"b.txt"}
    r = client.post(url, json_body={"op": "copy", "src": "/d", "dst": "/e"})
    assert r.status == 200
    assert set(_ls(client, vid, "/e")) == {"b.txt"}


def test_transfer_refusals(client, drive):
    _fid, vid = drive
    _put(client, vid, "a", b"A")
    _put(client, vid, "b", b"B")
    url = f"/volumes/{vid}/files/transfer"
    for body in (
        {},
        {"op": "link", "src": "/a", "dst": "/c"},
        {"op": "move", "src": "/a"},
        {"op": "move", "src": "/a", "dst": "/"},
    ):
        assert client.post(url, json_body=body).status == 400, body
    assert (
        client.post(url, json_body={"op": "move", "src": "/zz", "dst": "/c"}).status
        == 404
    )
    r = client.post(url, json_body={"op": "copy", "src": "/a", "dst": "/b"})
    assert r.status == 409
    r = client.post(url, json_body={"op": "move", "src": "/zz", "dst": "/b"})
    assert r.status == 404


def test_nothing_is_moved_or_copied_onto_a_name_in_use(client, drive):
    _fid, vid = drive
    _put(client, vid, "a", b"A")
    _put(client, vid, "b", b"B")
    client.post(f"/volumes/{vid}/files/mkdir", query={"path": "/d"})
    url = f"/volumes/{vid}/files/transfer"
    for op in ("move", "copy"):
        for dst in ("/b", "/d"):
            r = client.post(url, json_body={"op": op, "src": "/a", "dst": dst})
            assert r.status == 409, (op, dst)
    assert set(_ls(client, vid)) == {"a", "b", "d"}
    got = client.get(f"/volumes/{vid}/files/download", query={"path": "/b"})
    assert got.body == b"B"


def test_two_volumes_of_one_drive_are_apart(client):
    made = new_drive(client, "one", "two")
    a, b = (v["id"] for v in made["volumes"])
    attach(client, a)
    attach(client, b)
    _put(client, a, "only-in-a", b"x")
    assert _ls(client, b) == {}
    assert set(_ls(client, a)) == {"only-in-a"}


def test_a_detached_volume_keeps_its_files(client):
    made = new_drive(client, "v")
    vid = made["volumes"][0]["id"]
    attach(client, vid)
    _put(client, vid, "kept", b"k")
    client.delete(f"/volumes/{vid}/mount")
    attach(client, vid)
    assert set(_ls(client, vid)) == {"kept"}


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
