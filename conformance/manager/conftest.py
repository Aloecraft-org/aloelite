# ./conformance/manager/conftest.py
# License: Apache-2.0
"""
Fixtures for the drive manager's HTTP suite (README.md beside this file).

Entry points:
  server        one drive manager for the whole session, default settings
  client        a page-like client of it (sends X-Aloelite: 1)
  bare          a client that sends no custom header (curl, a script)
  start_server  a factory for a server with settings of its own;
                start_server.again(s, ...) starts one over s's data folder
  drive         a new drive with one plain volume, attached: (fid, vid)

Fan-out: none.
"""

from __future__ import annotations

import uuid

import pytest

from .server import start


@pytest.fixture(scope="session")
def server(tmp_path_factory):
    s = start(tmp_path_factory.mktemp("manager-root"))
    yield s
    s.stop()


@pytest.fixture
def client(server):
    return server.client()


@pytest.fixture
def bare(server):
    return server.client(page=False)


@pytest.fixture
def start_server(tmp_path_factory):
    started = []

    def _start(**kw):
        s = start(tmp_path_factory.mktemp("manager-root"), **kw)
        started.append(s)
        return s

    def _again(server, **kw):
        """A server over the data folder an earlier one used."""
        s = start(server.root, **kw)
        started.append(s)
        return s

    _start.again = _again

    yield _start
    for s in started:
        s.stop()


def new_drive(client, *volumes, name=None):
    """POST /filesystems: -> the response body. `volumes` are names or
    {name, encrypted, pin} dicts."""
    specs = [v if isinstance(v, dict) else {"name": v} for v in volumes]
    r = client.post(
        "/filesystems",
        json_body={
            "display_name": name or f"d-{uuid.uuid4().hex[:8]}",
            "volumes": specs,
        },
    )
    assert r.status == 201, r
    return r.json()


def attach(client, vid, pin=None):
    body = {"mode": "direct"}
    if pin is not None:
        body["pin"] = pin
    r = client.post(f"/volumes/{vid}/mount", json_body=body)
    assert r.status == 200, r
    return r.json()


@pytest.fixture
def drive(client):
    made = new_drive(client, "files")
    vid = made["volumes"][0]["id"]
    attach(client, vid)
    yield made["id"], vid
    client.delete(f"/filesystems/{made['id']}")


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
