# ./conformance/manager/test_health.py
# License: Apache-2.0
"""The probes under /health, for a monitoring service: live (it answers),
ready (it can do its job, 200 or 503), detail (drives, volumes, mounts,
frontends, disk and replication, with the reasons for anything wrong) and
metrics (the same as Prometheus text, off until asked for).

One rule decides the state. `down`: the server cannot do its job, and
ready is 503. `degraded`: it serves, but something a person set up is not
working; ready stays 200 and `reasons` names it. What a person chose (a
detached volume, mounts off) is neither.

Every server here takes its picture afresh on each request
(health.cache_seconds: 0), so a test sees what it just did."""

import http.server
import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from .conftest import attach, new_drive
from .test_s3 import S3_ENV, sdk
from .test_tls import load, material
from .test_tls import servers as tls_servers  # noqa: F401  (a fixture)
from .test_users import ADMIN_ENV, sign_in

FRESH = "health:\n  cache_seconds: 0\n"
TOKEN = "probe-token-for-the-monitor"

# Holds a session on volume argv[2] of the drive argv[1] as a FUSE daemon
# beside the drive manager would (holder and all), says so, and keeps it
# until its stdin closes or it is killed.
_HOLD = """
import sys
from aloelite.aloelite import Aloelite
from aloelite.holder import identity

fs = Aloelite(sys.argv[1])
fs.mount(sys.argv[2], holder=identity())
print("held", flush=True)
sys.stdin.read()
"""


@pytest.fixture(scope="module")
def fresh(tmp_path_factory):
    from .server import start

    s = start(tmp_path_factory.mktemp("health-root"), config=FRESH)
    yield s
    s.stop()


def detail(client, **kw):
    r = client.get("/health/detail", **kw)
    assert r.status == 200, r
    return r.json()


def kinds(body):
    return [r["kind"] for r in body["reasons"]]


def drive_path(server, fid):
    return os.path.join(server.root, f"{fid}.sqlite")


def volume_of(body, vid):
    return next(v for v in body["volumes"] if v["id"] == vid)


# depth: live and ready


def test_live_answers(fresh):
    r = fresh.client().get("/health/live")
    assert r.status == 200
    assert r.json() == {"live": True}


def test_ready_names_its_checks_and_says_no_more(fresh):
    r = fresh.client().get("/health/ready")
    assert r.status == 200
    body = r.json()
    assert body == {
        "ready": True,
        "overall": "ok",
        "checks": [
            {"name": "page", "ok": True},
            {"name": "store", "ok": True},
            {"name": "state", "ok": True},
            {"name": "preflight", "ok": True},
        ],
    }


def test_status_carries_the_state(fresh):
    assert fresh.client().get("/health/status").json()["overall"] == "ok"


# depth: detail


def test_detail_of_an_empty_host(start_server):
    server = start_server(config=FRESH)
    body = detail(server.client())
    assert set(body) == {
        "overall",
        "reasons",
        "checked_at",
        "service",
        "serving",
        "disk",
        "drives",
        "volumes",
        "replication",
    }
    assert body["overall"] == "ok"
    assert body["reasons"] == []
    assert body["drives"] == [] and body["volumes"] == []
    assert body["replication"] == []
    assert abs(body["checked_at"] - time.time()) < 60
    service = body["service"]
    assert set(service) == {"version", "started", "pid", "rss_bytes"}
    assert service["pid"] == server.proc.pid
    assert service["version"] == server.client().get("/health/status").json()["version"]
    assert service["rss_bytes"] > 0
    assert body["serving"] == {
        "address": {
            "host": "127.0.0.1",
            "port": server.port,
            "tls": None,
            "local": True,
        },
        "tls": {"on": False, "not_after": None},
        "webdav": {"on": False, "volumes": 0},
        "s3": {"on": False, "buckets": 0},
        "sign_in": {"on": False},
        "mounts": {
            "on": False,
            "missing": body["serving"]["mounts"]["missing"],
            "dir": None,
        },
    }
    assert isinstance(body["serving"]["mounts"]["missing"], str)
    disk = body["disk"]
    assert os.path.samefile(disk["path"], server.root)
    assert 0 < disk["free_bytes"] <= disk["total_bytes"]
    assert 0 < disk["free_ratio"] <= 1


def test_detail_lists_drives_volumes_and_the_sessions_on_them(fresh):
    client = fresh.client()
    made = new_drive(client, "files", {"name": "vault", "encrypted": True, "pin": "p"})
    fid = made["id"]
    files, vault = (v["id"] for v in made["volumes"])
    attach(client, files)

    body = detail(client)

    assert body["overall"] == "ok", body["reasons"]
    d = next(d for d in body["drives"] if d["id"] == fid)
    assert d["name"] == made["display_name"]
    assert d["state"] == "ok"
    assert d["file_bytes"] == os.path.getsize(drive_path(fresh, fid))
    assert d["wal_bytes"] >= 0
    assert d["volumes"] == 2
    assert d["mount"] is None
    v = volume_of(body, files)
    assert v["name"] == "files" and v["drive"] == fid
    assert v["encrypted"] is False
    assert v["attached"] is True
    assert v["frontend"] == "direct"
    assert v["webdav"] is False and v["s3"] is False
    assert v["mount"] is None
    assert [(s["source"], s["state"]) for s in v["sessions"]] == [("manager", "ok")]
    assert v["sessions"][0]["pid"] == fresh.proc.pid
    locked = volume_of(body, vault)
    assert locked["encrypted"] is True
    assert locked["attached"] is False
    assert locked["frontend"] is None
    assert locked["sessions"] == []
    client.delete(f"/filesystems/{fid}")


def test_a_detached_volume_is_not_a_fault(fresh):
    client = fresh.client()
    made = new_drive(client, "idle")
    body = detail(client)
    assert volume_of(body, made["volumes"][0]["id"])["attached"] is False
    assert body["overall"] == "ok"
    client.delete(f"/filesystems/{made['id']}")


# depth: degraded


def test_a_missing_drive_file_degrades_and_the_server_stays_ready(start_server):
    server = start_server(config=FRESH)
    client = server.client()
    made = new_drive(client, "gone")
    other = new_drive(client, "kept")
    os.remove(drive_path(server, made["id"]))

    body = detail(client)

    assert body["overall"] == "degraded"
    assert body["reasons"] == [
        {
            "kind": "drive.missing",
            "detail": body["reasons"][0]["detail"],
            "drive": made["id"],
        }
    ]
    states = {d["id"]: d["state"] for d in body["drives"]}
    assert states == {made["id"]: "missing", other["id"]: "ok"}
    assert (
        next(d for d in body["drives"] if d["id"] == made["id"])["file_bytes"] is None
    )
    ready = client.get("/health/ready")
    assert ready.status == 200
    assert ready.json()["ready"] is True
    assert ready.json()["overall"] == "degraded"
    assert client.get("/health/status").json()["overall"] == "degraded"
    # the drive that is there still serves
    attach(client, other["volumes"][0]["id"])


def test_a_drive_file_that_is_not_sqlite_is_unreadable(start_server):
    server = start_server(config=FRESH)
    client = server.client()
    made = new_drive(client, "scrambled")
    with open(drive_path(server, made["id"]), "wb") as f:
        f.write(b"not a database, whatever the name says")

    body = detail(client)

    assert kinds(body) == ["drive.unreadable"]
    assert body["reasons"][0]["drive"] == made["id"]
    assert body["drives"][0]["state"] == "unreadable"
    assert body["overall"] == "degraded"


def test_low_disk_space_degrades(start_server):
    # no host has all of its disk free
    server = start_server(config="health:\n  cache_seconds: 0\n  disk_free_min: 100\n")
    body = detail(server.client())
    assert kinds(body) == ["disk.low"]
    assert body["overall"] == "degraded"
    never = start_server(config="health:\n  cache_seconds: 0\n  disk_free_min: 0\n")
    assert detail(never.client())["overall"] == "ok"


def test_a_session_held_elsewhere_is_shown_and_a_dead_one_degrades(start_server):
    server = start_server(config=FRESH)
    client = server.client()
    made = new_drive(client, "shared")
    vid = made["volumes"][0]["id"]
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD, drive_path(server, made["id"]), "shared"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"

        body = detail(client)

        v = volume_of(body, vid)
        assert v["attached"] is False
        assert [(s["source"], s["state"], s["pid"]) for s in v["sessions"]] == [
            ("external", "ok", holder.pid)
        ]
        assert isinstance(v["sessions"][0]["host"], str)
        assert body["overall"] == "ok", body["reasons"]

        holder.send_signal(signal.SIGKILL)
        holder.wait(10)
        body = detail(client)

        assert volume_of(body, vid)["sessions"][0]["state"] == "dead"
        assert body["reasons"] == [
            {
                "kind": "session.dead",
                "detail": body["reasons"][0]["detail"],
                "drive": made["id"],
                "volume": vid,
            }
        ]
        assert body["overall"] == "degraded"

        # the next attach retires what a dead process held
        attach(client, vid)
        body = detail(client)
        assert [s["source"] for s in volume_of(body, vid)["sessions"]] == ["manager"]
        assert body["overall"] == "ok", body["reasons"]
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(10)


def test_a_mount_whose_process_died_degrades(start_server, tmp_path):
    mnt = tmp_path / "mnt"
    server = start_server(config=FRESH, args=("--mount-dir", str(mnt)))
    client = server.client()
    mounts = client.get("/health/status").json()["mounts"]
    if not mounts["on"]:
        pytest.skip(f"mounts are off on this host: {mounts['missing']}")
    made = new_drive(client, "data", name="Probe")
    vid = made["volumes"][0]["id"]
    assert client.post(f"/filesystems/{made['id']}/mount", json_body={}).status == 200

    body = detail(client)

    assert body["serving"]["mounts"] == {"on": True, "missing": None, "dir": str(mnt)}
    d = body["drives"][0]
    assert d["mount"]["mountpoint"] == f"{mnt}/Probe"
    v = volume_of(body, vid)
    assert v["frontend"] == "fuse"
    assert v["mount"] == {
        "mountpoint": f"{mnt}/Probe/data",
        "host_path": f"{mnt}/Probe/data",
        "state": "ok",
    }
    assert [(s["source"], s["state"]) for s in v["sessions"]] == [("mount", "ok")]
    assert body["overall"] == "ok", body["reasons"]

    os.kill(v["sessions"][0]["pid"], signal.SIGKILL)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        body = detail(client)
        # The session's holder is seen gone before the child is reaped, so
        # `overall` turns first: wait for the mount itself.
        if "mount.dead" in kinds(body):
            break
        time.sleep(0.1)

    assert volume_of(body, vid)["mount"]["state"] == "dead"
    assert "mount.dead" in kinds(body)
    assert client.get("/health/ready").status == 200
    subprocess.run(["fusermount3", "-u", "-z", f"{mnt}/Probe/data"], check=False)


def test_a_certificate_about_to_expire_degrades(tls_servers, tmp_path):  # noqa: F811
    root = str(tmp_path / "root")
    server = tls_servers(
        root, "--tls-self-signed", env={"ALOELITE_HEALTH_CACHE_SECONDS": "0"}
    )
    cert, _ = material(root)

    status, raw = server.get("/health/detail", cafile=cert)

    assert status == 200
    body = json.loads(raw)
    assert body["serving"]["address"]["tls"] == "self-signed"
    assert body["serving"]["tls"] == {
        "on": True,
        "not_after": load(cert).not_valid_after_utc.timestamp(),
    }
    assert body["overall"] == "ok", body["reasons"]
    server.stop()

    # the same certificate, on a host that wants three years' notice
    wary = tls_servers(
        root,
        "--tls-self-signed",
        env={"ALOELITE_HEALTH_CACHE_SECONDS": "0", "ALOELITE_HEALTH_TLS_DAYS": "1000"},
    )
    body = json.loads(wary.get("/health/detail", cafile=cert)[1])
    assert kinds(body) == ["tls.expiring"]
    assert body["overall"] == "degraded"


# depth: who may read it


def test_with_sign_in_live_and_ready_stay_open_and_detail_is_an_admins(start_server):
    server = start_server(
        config=FRESH,
        env={**ADMIN_ENV, "ALOELITE_HEALTH_TOKEN": TOKEN, "ALOELITE_METRICS": "1"},
    )
    nobody = server.client()
    assert nobody.get("/health/live").status == 200
    assert nobody.get("/health/ready").status == 200
    for path in ("/health/detail", "/health/metrics"):
        assert nobody.get(path).status == 401, path
        wrong = {"Authorization": "Bearer not-the-token"}
        assert nobody.get(path, headers=wrong).status == 401, path
        right = {"Authorization": f"Bearer {TOKEN}"}
        assert nobody.get(path, headers=right).status == 200, path
    admin = sign_in(server)
    assert detail(admin)["serving"]["sign_in"] == {"on": True}
    r = admin.post(
        "/users", json_body={"username": "pat", "password": "a long password"}
    )
    assert r.status == 201, r
    pat = sign_in(server, "pat", "a long password")
    assert pat.get("/health/detail").status == 403
    assert pat.get("/health/metrics").status == 403
    assert pat.get("/health/ready").status == 200


def test_metrics_being_off_is_said_only_to_who_may_read_them(start_server):
    server = start_server(config=FRESH, env=ADMIN_ENV)
    assert server.client().get("/health/metrics").status == 401
    assert sign_in(server).get("/health/metrics").status == 404


# depth: metrics


def series(text):
    """name{labels} -> value, for every sample line."""
    out = {}
    for line in text.splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.rpartition(" ")
            out[name] = float(value)
    return out


def test_metrics_are_off_until_asked_for(fresh):
    assert fresh.client().get("/health/metrics").status == 404


def test_metrics_say_what_detail_says(start_server):
    server = start_server(
        config="health:\n  cache_seconds: 0\nmetrics:\n  enabled: true\n"
    )
    client = server.client()
    made = new_drive(
        client, "files", "idle", {"name": "vault", "encrypted": True, "pin": "p"}
    )
    attach(client, made["volumes"][0]["id"])
    client.get("/")
    client.get("/no/such/route")

    r = client.get("/health/metrics")

    assert r.status == 200
    assert r.headers["Content-Type"].startswith("text/plain")
    got = series(r.text)
    assert got["aloelite_up"] == 1
    assert got["aloelite_ready"] == 1
    assert got["aloelite_degraded"] == 0
    version = client.get("/health/status").json()["version"]
    assert got[f'aloelite_build_info{{version="{version}"}}'] == 1
    assert abs(got["aloelite_start_time_seconds"] - time.time()) < 600
    assert got["aloelite_process_resident_bytes"] > 0
    assert got['aloelite_drives{state="ok"}'] == 1
    assert got['aloelite_volumes{state="attached"}'] == 1
    assert got['aloelite_volumes{state="detached"}'] == 1
    assert got['aloelite_volumes{state="locked"}'] == 1
    assert got['aloelite_sessions{source="manager",state="ok"}'] == 1
    labels = f'{{drive="{made["id"]}",name="{made["display_name"]}"}}'
    assert got[f"aloelite_drive_file_bytes{labels}"] > 0
    assert f"aloelite_drive_wal_bytes{labels}" in got
    assert 0 < got["aloelite_disk_free_bytes"] <= got["aloelite_disk_total_bytes"]
    assert got['aloelite_http_requests_total{frontend="page",class="2xx"}'] == 1
    assert got['aloelite_http_requests_total{frontend="api",class="4xx"}'] == 1
    assert got['aloelite_http_requests_total{frontend="api",class="2xx"}'] >= 2
    assert got['aloelite_http_request_seconds_count{frontend="page"}'] == 1
    assert got['aloelite_http_request_seconds_sum{frontend="api"}'] > 0
    # a family is described once, before its samples
    assert r.text.count("# TYPE aloelite_drives gauge") == 1
    assert r.text.count("# TYPE aloelite_http_requests_total counter") == 1
    # one series per volume only where the host asks for it
    assert not any(name.startswith("aloelite_volume_") for name in got)


def test_metrics_per_volume(start_server):
    server = start_server(
        config=FRESH + "metrics:\n  enabled: true\n  per_volume: true\n"
    )
    client = server.client()
    made = new_drive(client, "files", "idle")
    files, idle = (v["id"] for v in made["volumes"])
    attach(client, files)

    got = series(client.get("/health/metrics").text)

    def at(vid, name):
        return f'{{drive="{made["id"]}",volume="{vid}",name="{name}"}}'

    assert got[f"aloelite_volume_attached{at(files, 'files')}"] == 1
    assert got[f"aloelite_volume_attached{at(idle, 'idle')}"] == 0
    assert got[f"aloelite_volume_sessions{at(files, 'files')}"] == 1
    assert got[f"aloelite_volume_sessions{at(idle, 'idle')}"] == 0


def test_metrics_say_degraded(start_server):
    server = start_server(
        config=FRESH + "  disk_free_min: 100\nmetrics:\n  enabled: true\n"
    )
    got = series(server.client().get("/health/metrics").text)
    assert got["aloelite_degraded"] == 1
    assert got["aloelite_ready"] == 1


def test_the_picture_is_kept_for_cache_seconds(start_server):
    server = start_server(config="health:\n  cache_seconds: 600\n")
    client = server.client()
    first = detail(client)
    new_drive(client, "later")
    again = detail(client)
    assert again["checked_at"] == first["checked_at"]
    assert again["drives"] == []


# depth: replication


def test_a_watched_bucket_waits_is_fresh_and_goes_stale(start_server):
    server = start_server(
        config=FRESH + 'replication:\n  watch: "backups=2s, never-written=1h"\n',
        env=S3_ENV,
    )
    client = server.client()
    new_drive(client, "backups", "other")

    body = detail(client)

    assert body["replication"] == [
        {
            "kind": "s3_target",
            "bucket": "backups",
            "last_write": None,
            "age_s": body["replication"][0]["age_s"],
            "max_age_s": 2,
            "state": "waiting",
        },
        {
            "kind": "s3_target",
            "bucket": "never-written",
            "last_write": None,
            "age_s": body["replication"][1]["age_s"],
            "max_age_s": 3600,
            "state": "waiting",
        },
    ]
    assert body["overall"] == "ok", body["reasons"]
    assert body["serving"]["s3"] == {"on": True, "buckets": 2}

    s3 = sdk(server)
    s3.put_object(Bucket="backups", Key="gen/0001.wal", Body=b"frames")
    s3.put_object(Bucket="other", Key="x", Body=b"y")
    body = detail(client)

    backups, never, other = body["replication"]
    assert backups["state"] == "ok"
    assert abs(backups["last_write"] - time.time()) < 60
    assert never["state"] == "waiting"
    # a bucket nobody watches is listed once it is written to
    assert other["bucket"] == "other"
    assert other["max_age_s"] is None and other["state"] == "ok"
    assert body["overall"] == "ok", body["reasons"]

    time.sleep(2.5)
    body = detail(client)

    assert body["replication"][0]["state"] == "stale"
    assert body["reasons"] == [
        {
            "kind": "replication.stale",
            "detail": body["reasons"][0]["detail"],
            "bucket": "backups",
        }
    ]
    assert body["overall"] == "degraded"
    assert client.get("/health/ready").status == 200


def test_replication_in_metrics(start_server):
    server = start_server(
        config=FRESH
        + 'metrics:\n  enabled: true\nreplication:\n  watch: "backups=1h"\n',
        env=S3_ENV,
    )
    client = server.client()
    new_drive(client, "backups")
    got = series(client.get("/health/metrics").text)
    assert got['aloelite_replication_stale{bucket="backups"}'] == 0
    assert (
        'aloelite_replication_last_write_timestamp_seconds{bucket="backups"}' not in got
    )
    sdk(server).put_object(Bucket="backups", Key="k", Body=b"v")
    got = series(client.get("/health/metrics").text)
    last = got['aloelite_replication_last_write_timestamp_seconds{bucket="backups"}']
    assert abs(last - time.time()) < 60


def test_a_watched_bucket_with_s3_off_is_stale(start_server):
    server = start_server(config=FRESH + 'replication:\n  watch: "backups=1h"\n')
    body = detail(server.client())
    assert body["replication"][0]["state"] == "stale"
    assert kinds(body) == ["replication.stale"]


@pytest.mark.parametrize(
    "config",
    [
        'replication:\n  watch: "backups"\n',
        'replication:\n  watch: "backups=soon"\n',
        'replication:\n  watch: "backups=0"\n',
        "replication:\n  litestream_metrics: https://127.0.0.1:9090/metrics\n",
        "health:\n  cache_seconds: -1\n",
        "health:\n  disk_free_min: 101\n",
        "health:\n  tls_days: -1\n",
        "metrics:\n  enabled: perhaps\n",
    ],
)
def test_a_setting_that_cannot_be_honoured_stops_the_start(start_server, config):
    with pytest.raises(RuntimeError, match="the server exited"):
        start_server(config=config)


class Litestream:
    """Stands in for litestream's metrics endpoint: serves `text`."""

    def __init__(self):
        self.text = ""
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = outer.text.encode()
                self.send_response(200 if self.path == "/metrics" else 404)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/metrics"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def say(self, path, *, errors, db_size=8192, wal_size=4096, syncs=12):
        self.text = (
            "# HELP litestream_db_size The current size of the real DB\n"
            "# TYPE litestream_db_size gauge\n"
            f'litestream_db_size{{db="{path}"}} {db_size}\n'
            f'litestream_wal_size{{db="{path}"}} {wal_size}\n'
            f'litestream_sync_count{{db="{path}"}} {syncs}\n'
            f'litestream_sync_error_count{{db="{path}"}} {errors}\n'
            'litestream_db_size{db="/elsewhere/not-a-drive.db"} 1\n'
            "go_goroutines 9\n"
        )

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def test_litestream_is_read_for_the_drives_it_replicates(start_server):
    ls = Litestream()
    try:
        server = start_server(
            config=FRESH + f"replication:\n  litestream_metrics: {ls.url}\n"
        )
        client = server.client()
        made = new_drive(client, "replicated")
        new_drive(client, "not replicated")
        path = os.path.realpath(drive_path(server, made["id"]))
        ls.say(path, errors=0)

        body = detail(client)

        assert body["replication"] == [
            {
                "kind": "litestream",
                "drive": made["id"],
                "db": path,
                "db_bytes": 8192,
                "wal_bytes": 4096,
                "syncs": 12,
                "sync_errors": 0,
                "state": "ok",
            }
        ]
        assert body["overall"] == "ok", body["reasons"]

        ls.say(path, errors=3, syncs=13)
        body = detail(client)

        assert body["replication"][0]["sync_errors"] == 3
        assert body["replication"][0]["state"] == "errors"
        assert body["reasons"] == [
            {
                "kind": "replication.errors",
                "detail": body["reasons"][0]["detail"],
                "drive": made["id"],
            }
        ]
        assert body["overall"] == "degraded"

        # no new errors since the last look: it has recovered
        body = detail(client)
        assert body["replication"][0]["state"] == "ok"
        assert body["overall"] == "ok"
    finally:
        ls.stop()


def test_litestream_that_does_not_answer_degrades(start_server):
    ls = Litestream()
    url = ls.url
    ls.stop()
    server = start_server(config=FRESH + f"replication:\n  litestream_metrics: {url}\n")
    body = detail(server.client())
    assert body["replication"] == [
        {"kind": "litestream", "url": url, "state": "unreachable"}
    ]
    assert kinds(body) == ["replication.unreachable"]
    assert body["overall"] == "degraded"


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
