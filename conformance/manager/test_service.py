# ./conformance/manager/test_service.py
# License: Apache-2.0
"""The page, liveness, the running state, the host's policy, and the
routes that say a frontend or sign-in is off."""

import re

from .server import implementation


def test_the_page_is_served_at_the_root(client):
    r = client.get("/")
    assert r.status == 200
    assert r.headers["Content-Type"].startswith("text/html")
    assert "<html" in r.text.lower()
    # the page's own assets are where its links say
    for link in re.findall(r'(?:src|href)="(/static/[^"]+)"', r.text):
        asset = client.get(link)
        assert asset.status == 200, link
        assert asset.body, link


def test_the_page_says_no_template_syntax(client):
    # a server that copies the page without rendering it leaves {{ ... }}
    assert "{{" not in client.get("/").text.split("<script", 1)[0]


def test_static_types(client):
    assert (
        client.get("/static/alpine.min.js")
        .headers["Content-Type"]
        .startswith(("application/javascript", "text/javascript"))
    )
    assert (
        client.get("/static/adminlte.min.css")
        .headers["Content-Type"]
        .startswith("text/css")
    )
    assert (
        client.get("/static/favicon.svg")
        .headers["Content-Type"]
        .startswith("image/svg+xml")
    )


def test_an_unknown_asset_is_404(client):
    assert client.get("/static/no-such-file.js").status == 404


def test_admin_redirects_to_the_root(client):
    r = client.get("/admin")
    assert r.status == 302
    assert r.headers["Location"] in ("/", f"http://127.0.0.1:{client.port}/")


def test_health(client):
    r = client.get("/health")
    assert r.status == 200
    body = r.json()
    assert body["ok"] is True
    assert body["checks"] == {"templates": True, "store": True}
    assert isinstance(body["preflight"], list)
    assert body["warnings"] == []


def test_status(client):
    r = client.get("/health/status")
    assert r.status == 200
    body = r.json()
    assert set(body) >= {
        "version",
        "checkout",
        "started",
        "mounts",
        "webdav",
        "s3",
        "sign_in",
        "address",
        "data_dir",
    }
    assert isinstance(body["version"], str) and body["version"]
    assert isinstance(body["started"], (int, float))
    assert body["mounts"]["on"] is False
    assert body["mounts"]["dir"] is None
    assert isinstance(body["mounts"]["missing"], str)
    assert body["webdav"] == {"on": False}
    assert body["s3"] == {"on": False}
    assert body["sign_in"] == {"on": False}
    assert body["address"] == {
        "host": "127.0.0.1",
        "port": client.port,
        "tls": None,
        "local": True,
    }
    assert body["data_dir"]


def test_started_is_stable_across_requests(client):
    a = client.get("/health/status").json()["started"]
    b = client.get("/health/status").json()["started"]
    assert a == b


def test_policy_defaults(client):
    body = client.get("/policy").json()
    for name in (
        "create_drive",
        "import_drive",
        "download_drive",
        "volume_settings",
        "webdav",
    ):
        assert body[name] == {"who": "everyone", "allowed": True}, name
    assert body["max_upload_size"] is None
    assert body["max_drive_size"] is None
    assert body["chunk_size"] == {"min": 4096, "max": 16 << 20, "default": 1 << 20}
    assert body["host_mount"]["allowed"] is False
    assert isinstance(body["host_mount"]["missing"], str)


def test_session_says_sign_in_is_off(client):
    assert client.get("/session").json() == {"users": False, "user": None}


def test_s3_off(client):
    assert client.get("/s3").json() == {"enabled": False}


def test_unknown_route_is_404(client):
    assert client.get("/no/such/route").status == 404


def test_implementation_is_known():
    assert implementation() in ("python", "rust")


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
