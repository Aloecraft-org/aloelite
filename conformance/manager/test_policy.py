# ./conformance/manager/test_policy.py
# License: Apache-2.0
"""The host's settings (drive-manager.yaml and ALOELITE_POLICY_*): what
GET /policy reports and what each route then refuses. The `admins` value
needs sign-in, and is covered with the users."""

import os

import pytest

from .conftest import attach, new_drive


@pytest.fixture(scope="module")
def strict(tmp_path_factory):
    from .server import start

    s = start(
        tmp_path_factory.mktemp("strict"),
        config=(
            "policy:\n"
            "  create_drive: nobody\n"
            "  import_drive: nobody\n"
            "  download_drive: nobody\n"
            "  volume_settings: nobody\n"
            "  webdav: nobody\n"
            "  max_upload_size: 64K\n"
            "  chunk_size_min: 64K\n"
            "  chunk_size_max: 256K\n"
        ),
    )
    yield s
    s.stop()


def test_policy_reports_the_settings(strict):
    body = strict.client().get("/policy").json()
    for name in (
        "create_drive",
        "import_drive",
        "download_drive",
        "volume_settings",
        "webdav",
    ):
        assert body[name] == {"who": "nobody", "allowed": False}, name
    assert body["max_upload_size"] == 65536
    assert body["chunk_size"] == {"min": 65536, "max": 262144, "default": 262144}


def test_nobody_creates_or_imports_a_drive(strict):
    c = strict.client()
    r = c.post("/filesystems", json_body={"display_name": "d"})
    assert r.status == 403
    assert r.json() == {"error": "this host lets nobody create a drive"}
    assert c.post("/volumes", json_body={"name": "v"}).status == 403
    r = c.upload("/filesystems/import", "x.sqlite", b"SQLite format 3\x00")
    assert r.status == 403
    assert r.json() == {"error": "this host lets nobody import a drive"}


def test_the_environment_wins_over_the_file(start_server):
    s = start_server(
        config="policy:\n  create_drive: nobody\n",
        env={"ALOELITE_POLICY_CREATE_DRIVE": "everyone"},
    )
    c = s.client()
    assert c.get("/policy").json()["create_drive"]["who"] == "everyone"
    assert c.post("/filesystems", json_body={"display_name": "d"}).status == 201


def test_limits_on_a_drive_that_exists(start_server):
    s = start_server(
        config=(
            "policy:\n"
            "  download_drive: nobody\n"
            "  volume_settings: nobody\n"
            "  max_upload_size: 1K\n"
        )
    )
    c = s.client()
    made = new_drive(c, "v")
    fid, vid = made["id"], made["volumes"][0]["id"]
    r = c.get(f"/filesystems/{fid}/export")
    assert r.status == 403
    assert r.json() == {"error": "this host lets nobody download a drive"}
    assert c.get(f"/volumes/{vid}/export").status == 403
    r = c.patch(f"/volumes/{vid}/info", json_body={"retention": 2})
    assert r.status == 403
    assert r.json() == {"error": "this host lets nobody change a volume's settings"}
    assert c.get(f"/volumes/{vid}/info").json()["can_change"] is False
    assert (
        c.post(f"/volumes/{vid}/pin", json_body={"pin": "a", "new_pin": "b"}).status
        == 403
    )
    attach(c, vid)
    ok = c.upload(f"/volumes/{vid}/files/upload", "s", b"x" * 100, query={"path": "/"})
    assert ok.status == 201
    big = c.upload(
        f"/volumes/{vid}/files/upload", "b", b"x" * 2048, query={"path": "/"}
    )
    assert big.status == 413
    assert big.json() == {"error": "larger than this host takes in one upload (1 KiB)"}
    names = [e["name"] for e in c.get(f"/volumes/{vid}/files").json()]
    assert names == ["s"]


def test_chunk_size_range_from_the_host(strict, start_server):
    s = start_server(config="policy:\n  chunk_size_min: 64K\n  chunk_size_max: 256K\n")
    c = s.client()
    r = c.post("/filesystems", json_body={"display_name": "d", "chunk_size": 4096})
    assert r.status == 400
    assert r.json() == {
        "error": "chunk_size must be between 64 KiB and 256 KiB on this host"
    }
    made = new_drive(c, "v")
    vid = made["volumes"][0]["id"]
    assert c.get(f"/volumes/{vid}/info").json()["chunk_size"] == 262144


def test_a_setting_that_cannot_be_honoured_stops_the_start(tmp_path):
    from .server import start

    for config in (
        "policy:\n  create_drive: someone\n",
        "policy:\n  create_drive: admins\n",
        "policy:\n  max_drive_size: 1K\n",
        "nonsense: 1\n",
    ):
        with pytest.raises(RuntimeError, match="exited"):
            start(tmp_path / str(abs(hash(config))), config=config)


def test_max_drive_size(start_server):
    s = start_server(config="policy:\n  max_drive_size: 1M\n")
    c = s.client()
    assert c.get("/policy").json()["max_drive_size"] == 1 << 20
    made = new_drive(c, "v")
    vid = made["volumes"][0]["id"]
    attach(c, vid)
    ok = c.upload(
        f"/volumes/{vid}/files/upload", "small", b"x" * 1000, query={"path": "/"}
    )
    assert ok.status == 201
    data = bytes(range(256)) * 8192  # 2 MiB, past the limit
    full = c.upload(f"/volumes/{vid}/files/upload", "big", data, query={"path": "/"})
    assert full.status == 507
    assert full.json() == {
        "error": "the drive is full: this host limits a drive to 1 MiB"
    }
    names = [e["name"] for e in c.get(f"/volumes/{vid}/files").json()]
    assert names == ["small"]
    # the space the failed write took is given back
    again = c.upload(
        f"/volumes/{vid}/files/upload", "more", b"y" * 100000, query={"path": "/"}
    )
    assert again.status == 201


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


def test_a_small_upload_refused_at_its_commit_leaves_nothing_listed(start_server):
    """A file smaller than a chunk is stored when it is closed, so it is the
    commit the full drive refuses; the entry made to write into goes too."""
    s = start_server(config="policy:\n  max_drive_size: 1M\n")
    c = s.client()
    vid = new_drive(c, "v")["volumes"][0]["id"]
    attach(c, vid)
    status, n = 201, 0
    while status == 201 and n < 64:
        r = c.upload(
            f"/volumes/{vid}/files/upload",
            f"fill-{n}",
            os.urandom(60_000),
            query={"path": "/"},
        )
        status, n = r.status, n + 1
    assert status == 507
    refused = f"fill-{n - 1}"
    late = c.upload(
        f"/volumes/{vid}/files/upload", "late", os.urandom(60_000), query={"path": "/"}
    )
    assert late.status == 507
    names = [e["name"] for e in c.get(f"/volumes/{vid}/files").json()]
    assert refused not in names and "late" not in names
