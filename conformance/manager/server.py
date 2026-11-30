# ./conformance/manager/server.py
# License: Apache-2.0
"""
The drive manager under test, started as a process and spoken to over HTTP.

The suite in this directory knows nothing about either implementation: it
starts a server, sends requests and reads answers, so the Python drive
manager and the Rust one are held to the same behaviour by the same tests.

Entry points:
  start(root, *, config=None, env=None, args=())   a running Server
  Server.client(**kw)                              a Client for it
  Client.get/post/put/patch/delete(path, ...)       one request, a Response
  multipart(field, filename, data)                 (body, content type)

Configurable values:
  SERVER_ENV      names the server: unset runs the Python drive manager
                  (`python -m manager.web`); a path runs that program, which
                  takes the same flags (the Rust `aloelite-web`)
  START_SECONDS   how long a server has to answer /health

Fan-out: none.
"""

from __future__ import annotations

import http.client
import json
import os
import shlex
import socket
import subprocess
import sys
import time
import urllib.parse
import uuid

SERVER_ENV = "ALOELITE_WEB"
START_SECONDS = 30

# depth: the process


def command() -> list[str]:
    """How the server under test is started, before its flags."""
    named = os.environ.get(SERVER_ENV, "").strip()
    if named:
        return shlex.split(named)
    return [sys.executable, "-m", "manager.web"]


def implementation() -> str:
    """'python' or 'rust': for the few tests that state a known difference."""
    return "rust" if os.environ.get(SERVER_ENV, "").strip() else "python"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, proc: subprocess.Popen, port: int, root: str, log: str):
        self.proc = proc
        self.port = port
        self.root = root
        self.log = log

    def client(self, **kw) -> "Client":
        return Client(self.port, **kw)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)

    def output(self) -> str:
        try:
            with open(self.log, encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""


def start(root, *, config: str | None = None, env: dict | None = None, args=()):
    """A server over the data folder `root`, answering /health. `config` is
    the text of a drive-manager.yaml for it; `env` adds to an environment
    from which every ALOELITE_ setting of the caller's is removed."""
    root = str(root)
    os.makedirs(root, exist_ok=True)
    port = _free_port()
    argv = [*command(), "--host", "127.0.0.1", "--port", str(port), "--root", root]
    if config is not None:
        path = os.path.join(root, "drive-manager.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(config)
        argv += ["--config", path]
    argv += list(args)
    clean = {k: v for k, v in os.environ.items() if not k.startswith("ALOELITE_")}
    clean.update(env or {})
    log = os.path.join(root, f"server-{port}.log")
    with open(log, "wb") as out:
        proc = subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT, env=clean)
    server = Server(proc, port, root, log)
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"the server exited ({proc.returncode}):\n{server.output()}"
            )
        try:
            if server.client().get("/health").status in (200, 503):
                return server
        except OSError:
            pass
        time.sleep(0.1)
    server.stop()
    raise RuntimeError(
        f"the server did not answer in {START_SECONDS}s:\n{server.output()}"
    )


# depth: the client


class Response:
    def __init__(self, status: int, headers, body: bytes):
        self.status = status
        self.headers = headers  # http.client.HTTPMessage: case-insensitive
        self.body = body

    def json(self):
        return json.loads(self.body)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def __repr__(self) -> str:
        return f"<Response {self.status} {self.body[:200]!r}>"


class Client:
    """One client of the server: its cookies, and whether it sends the
    header a page's own script sends (X-Aloelite: 1)."""

    def __init__(self, port: int, *, page: bool = True):
        self.port = port
        self.page = page
        self.cookies: dict[str, str] = {}

    def request(
        self, method, path, *, json_body=None, body=None, headers=None, query=None
    ):
        if query:
            path = path + "?" + urllib.parse.urlencode(query)
        sent = {}
        if self.page:
            sent["X-Aloelite"] = "1"
        if json_body is not None:
            body = json.dumps(json_body).encode()
            sent["Content-Type"] = "application/json"
        if self.cookies:
            sent["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        sent.update(headers or {})
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            con.request(method, path, body=body, headers=sent)
            r = con.getresponse()
            data = r.read()
            for raw in r.headers.get_all("Set-Cookie") or []:
                self._keep(raw)
            return Response(r.status, r.headers, data)
        finally:
            con.close()

    def _keep(self, raw: str) -> None:
        pair = raw.split(";", 1)[0]
        name, _, value = pair.partition("=")
        name, value = name.strip(), value.strip().strip('"')
        attrs = raw.lower()
        if not value or "max-age=0" in attrs or "expires=thu, 01 jan 1970" in attrs:
            self.cookies.pop(name, None)
        else:
            self.cookies[name] = value

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, **kw):
        return self.request("POST", path, **kw)

    def put(self, path, **kw):
        return self.request("PUT", path, **kw)

    def patch(self, path, **kw):
        return self.request("PATCH", path, **kw)

    def delete(self, path, **kw):
        return self.request("DELETE", path, **kw)

    def upload(self, path, filename: str, data: bytes, *, query=None, field="file"):
        body, ctype = multipart(field, filename, data)
        return self.post(path, body=body, headers={"Content-Type": ctype}, query=query)


def multipart(field: str, filename: str, data: bytes) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    return head + data + tail, f"multipart/form-data; boundary={boundary}"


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
