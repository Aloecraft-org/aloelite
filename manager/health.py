# ./manager/health.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
manager.health — probes for a monitoring service: whether the drive manager
lives, whether it is ready, and what state its drives, volumes, mounts,
frontends and replication are in. `rust/aloelite-web/src/health.rs` is the
same thing in Rust; both answer to `conformance/manager/test_health.py`.

One rule decides the three states. `down`: this process cannot do its job
at all, and /health/ready is 503. `degraded`: it serves, but something a
person set up is not working; /health/ready stays 200 and `reasons` says
what. Whatever a person chose (a detached volume, mounts off) is neither.

Entry points:
  register(app, host)     the four routes below, and the request counts
  Host                    what the probes ask of the drive manager
  overall(app)            "ok" | "degraded" | "down", for GET /health/status
  OPEN_ENDPOINTS          the routes that answer without a signed-in user

  GET /health/live        no lock, no I/O
  GET /health/ready       200 or 503, names only
  GET /health/detail      the whole picture, for an admin
  GET /health/metrics     the same as Prometheus text, opt-in

Configurable values:
  OK, DEGRADED, DOWN      the three states
  DOWN_KINDS              the reasons that mean down; any other: degraded
  FRONTENDS, CLASSES      what a request is counted under
  SCRAPE_SECONDS          how long litestream has to answer
  SCRAPE_BYTES            the most of its answer that is read
  LITESTREAM_GAUGES       the litestream series reported for a drive
  PREFIX                  what every metric's name starts with
The thresholds are settings (manager/config.py): health.cache_seconds,
health.disk_free_min, health.tls_days, health.token, metrics.enabled,
metrics.per_volume, replication.watch, replication.litestream_metrics.

Fan-out: `_take`, which asks each part in turn (service, serving, disk,
drives, volumes, replication) and collects the reasons; `_render`, one
block of metric lines per part.
"""

from __future__ import annotations

import hmac
import logging
import os
import shutil
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from flask import Flask, Response, g, jsonify, request

from .config import Config, human_size, watch
from .engine.direct import FRONTEND_FUSE
from .engine.store import FilesystemRecord, VolumeRecord

OK = "ok"
DEGRADED = "degraded"
DOWN = "down"
DOWN_KINDS = ("page.missing", "store.unreadable", "state.unreadable", "preflight.fatal")
FRONTENDS = ("page", "api", "webdav", "s3")
CLASSES = ("1xx", "2xx", "3xx", "4xx", "5xx")
SCRAPE_SECONDS = 2
SCRAPE_BYTES = 1 << 20
LITESTREAM_GAUGES = (
    ("litestream_db_size", "db_bytes"),
    ("litestream_wal_size", "wal_bytes"),
    ("litestream_sync_count", "syncs"),
    ("litestream_sync_error_count", "sync_errors"),
)
PREFIX = "aloelite_"
OPEN_ENDPOINTS = frozenset(
    {"health_live", "health_ready", "health_detail", "health_metrics"}
)

_SQLITE_MAGIC = b"SQLite format 3\x00"
_LOG = logging.getLogger(__name__)


@dataclass
class Host:
    """What the probes ask of the drive manager: its parts, and the answers
    only manager/api.py has (they close over its settings)."""

    store: Any
    registry: Any
    supervisor: Any  # None: this drive manager makes no mounts
    state: Any
    users: Any
    config: Config
    root: str
    mounts_missing: Callable[[], str | None]
    mounts_dir: str
    volume_webdav: Callable[[VolumeRecord], dict | None]
    volume_host_path: Callable[[VolumeRecord], str | None]
    drive_mount: Callable[[FilesystemRecord], dict | None]
    s3: Callable[[], Any]  # the S3 frontend, or None while it is off


# ---------------------------------------------------------------------------
# depth: the routes
# ---------------------------------------------------------------------------


def register(app: Flask, host: Host) -> None:
    """The probes' routes on `app`, and the counting of every request."""
    probes = _Probes(app, host)
    app.extensions["aloelite_health"] = probes

    @app.before_request
    def _began():
        g.health_began = time.perf_counter()

    @app.after_request
    def _count(response):
        probes.count(response.status_code)
        return response

    @app.get("/health/live", endpoint="health_live")
    def live():
        return jsonify(live=True), 200

    @app.get("/health/ready", endpoint="health_ready")
    def ready():
        checks = probes.checks()
        ok = all(passed for _, passed in checks)
        return jsonify(
            ready=ok,
            overall=probes.picture()["overall"] if ok else DOWN,
            checks=[{"name": name, "ok": passed} for name, passed in checks],
        ), (200 if ok else 503)

    @app.get("/health/detail", endpoint="health_detail")
    def detail():
        refused = probes.refused()
        if refused is not None:
            return refused
        return jsonify(probes.picture()), 200

    @app.get("/health/metrics", endpoint="health_metrics")
    def metrics():
        refused = probes.refused()
        if refused is not None:
            return refused
        if not host.config.get("metrics.enabled"):
            return jsonify(error="metrics are off: set metrics.enabled"), 404
        return Response(
            probes.render(probes.picture()),
            mimetype="text/plain",
            content_type="text/plain; version=0.0.4; charset=utf-8",
        )


def overall(app: Flask) -> str:
    """The state alone, for GET /health/status."""
    return app.extensions["aloelite_health"].picture()["overall"]


class _Reasons(list):
    def add(self, kind: str, detail: str, **about) -> None:
        self.append({"kind": kind, "detail": detail, **about})

    def overall(self) -> str:
        if any(r["kind"] in DOWN_KINDS for r in self):
            return DOWN
        return DEGRADED if self else OK


class _Probes:
    def __init__(self, app: Flask, host: Host) -> None:
        self.app = app
        self.host = host
        self._lock = threading.Lock()
        self._taken: tuple[float, dict] | None = None
        # requests by frontend and class, and seconds spent by frontend
        self._requests = {f: dict.fromkeys(CLASSES, 0) for f in FRONTENDS}
        self._seconds = dict.fromkeys(FRONTENDS, 0.0)
        # litestream's sync errors per database when last looked at
        self._sync_errors: dict[str, float] = {}

    # -- depth: who may read the picture, what a request is counted under ----

    def refused(self):
        """With sign-in on: an admin, or whoever sends health.token as a
        Bearer token (a monitoring service holds no session)."""
        if not self.host.users.enabled:
            return None
        token = self.host.config.get("health.token") or ""
        sent = request.headers.get("Authorization", "")
        sent = sent[len("Bearer ") :] if sent.startswith("Bearer ") else ""
        if token and hmac.compare_digest(token.encode(), sent.encode()):
            return None
        user = g.get("user")
        if user is None:
            return jsonify(error="sign in required"), 401
        if not user.admin:
            return jsonify(error="admins only"), 403
        return None

    def count(self, status: int) -> None:
        path = request.path
        if path in ("/", "/admin") or path.startswith("/static/"):
            frontend = "page"
        elif request.blueprint == "dav":
            frontend = "webdav"
        elif request.blueprint == "s3":
            frontend = "s3"
        else:
            frontend = "api"
        spent = time.perf_counter() - g.get("health_began", time.perf_counter())
        with self._lock:
            self._requests[frontend][CLASSES[min(max(status // 100, 1), 5) - 1]] += 1
            self._seconds[frontend] += spent

    # -- depth: the picture -----------------------------------------------------

    def checks(self) -> list[tuple[str, bool]]:
        """What makes the drive manager down, by name: cheap enough for
        every probe."""

        def passes(ask) -> bool:
            try:
                ask()
                return True
            except Exception as e:
                _LOG.error("health: %r", e)
                return False

        results = self.app.config.get("PREFLIGHT_RESULTS", [])
        return [
            ("page", passes(lambda: self.app.jinja_env.get_template("admin.html"))),
            ("store", passes(self.host.store.list)),
            ("state", passes(lambda: self.host.state.one("SELECT 1"))),
            ("preflight", not any(not r["ok"] and r["fatal"] for r in results)),
        ]

    def picture(self) -> dict:
        """The picture, taken again once it is older than
        health.cache_seconds, so that a probe in a loop does not open every
        drive each time."""
        keep = self.host.config.get("health.cache_seconds")
        with self._lock:
            taken = self._taken
        if taken is not None and time.monotonic() - taken[0] < keep:
            return taken[1]
        fresh = self._take()
        with self._lock:
            self._taken = (time.monotonic(), fresh)
        return fresh

    def _take(self) -> dict:
        host = self.host
        why = _Reasons()
        down = {
            "page": ("page.missing", "the page is not in this build"),
            "store": ("store.unreadable", "volumes.json cannot be read"),
            "state": ("state.unreadable", "drive-manager.db does not answer"),
            "preflight": (
                "preflight.fatal",
                "a start-up check failed: see GET /health",
            ),
        }
        for name, passed in self.checks():
            if not passed:
                why.add(*down[name])
        try:
            drives, records = host.store.list_fs(), host.store.list()
        except Exception:  # the store check above has said so
            drives, records = [], []
        serving = self._serving(records, why)
        disk = self._disk(why)
        sessions: dict[tuple[str, str], list[dict]] = {}
        drive_items = [self._drive(fsr, records, sessions, why) for fsr in drives]
        volume_items = [self._volume(rec, records, sessions, why) for rec in records]
        replication = self._replication(drives, records, why)
        return {
            "overall": why.overall(),
            "reasons": list(why),
            "checked_at": time.time(),
            "service": {
                "version": self.app.config["VERSION"],
                "started": self.app.config["STARTED"],
                "pid": os.getpid(),
                "rss_bytes": _rss_bytes(),
            },
            "serving": serving,
            "disk": disk,
            "drives": drive_items,
            "volumes": volume_items,
            "replication": replication,
        }

    def _serving(self, records: list[VolumeRecord], why: _Reasons) -> dict:
        host = self.host
        missing = host.mounts_missing()
        s3 = host.s3()
        dav = sum(1 for r in records if (host.volume_webdav(r) or {}).get("served"))
        buckets = sum(1 for r in records if s3.serves(r, records)) if s3 else 0
        listen = self.app.config.get("LISTEN")
        not_after = self.app.config.get("TLS_NOT_AFTER")
        days = host.config.get("health.tls_days")
        if (
            not_after is not None
            and days > 0
            and not_after - time.time() < days * 86400
        ):
            left = int((not_after - time.time()) // 86400)
            why.add(
                "tls.expiring",
                "the TLS certificate has expired"
                if left < 0
                else f"the TLS certificate expires in {left} days",
            )
        return {
            "address": listen,
            "tls": {"on": bool(listen and listen["tls"]), "not_after": not_after},
            "webdav": {"on": bool(self.app.config["WEBDAV"]), "volumes": dav},
            "s3": {"on": s3 is not None, "buckets": buckets},
            "sign_in": {"on": host.users.enabled},
            "mounts": {
                "on": missing is None,
                "missing": missing,
                "dir": host.mounts_dir if missing is None else None,
            },
        }

    def _disk(self, why: _Reasons) -> dict | None:
        root = os.path.abspath(self.host.root)
        try:
            total, _, free = shutil.disk_usage(root)
        except OSError:
            return None
        ratio = free / total if total else 1.0
        least = self.host.config.get("health.disk_free_min")
        if least > 0 and ratio * 100 < least:
            why.add(
                "disk.low",
                f"{human_size(free)} free under the data folder, less than {least}%",
            )
        return {
            "path": root,
            "total_bytes": total,
            "free_bytes": free,
            "free_ratio": round(ratio, 4),
        }

    def _drive(self, fsr, records, sessions, why: _Reasons) -> dict:
        state, detail = _drive_state(fsr.sqlite_path)
        if state != OK:
            why.add(f"drive.{state}", detail, drive=fsr.id)
        else:
            try:
                for name, item in self._drive_sessions(fsr.sqlite_path):
                    sessions.setdefault((fsr.id, name), []).append(item)
            except Exception as e:
                why.add("drive.unreadable", str(e), drive=fsr.id)
        return {
            "id": fsr.id,
            "name": fsr.display_name,
            "state": state,
            "file_bytes": _size(fsr.sqlite_path),
            "wal_bytes": _size(fsr.sqlite_path + "-wal") or 0,
            "volumes": sum(1 for r in records if r.fs_id == fsr.id),
            "mount": self.host.drive_mount(fsr),
        }

    def _drive_sessions(self, path: str) -> list[tuple[str, dict]]:
        """(volume name, session) for each session the drive's mount table
        lists. A drive nothing has open (no -shm) is not opened and has
        none (engine.direct.mounts_of_others says why)."""
        if not os.path.exists(path + "-shm"):
            return []
        from aloelite.aloelite import Aloelite  # lazy
        from aloelite.holder import is_gone

        with Aloelite(path, ensure_schema=False) as fs:
            names = {v.id: v.name for v in fs.list_volumes()}
            mounts = fs.list_mounts()
        mine = self.host.registry.mount_ids()
        now = time.time_ns()
        out = []
        for m in mounts:
            name = names.get(m.volume)
            if name is None:
                continue
            holder = _holder_fields(m.holder)
            pid = int(holder["pid"]) if holder.get("pid", "").isdigit() else None
            if m.id in mine or pid == os.getpid():
                source = "manager"
            elif pid is not None and _parent_of(pid) == os.getpid():
                source = "mount"
            else:
                source = "external"
            expired = m.expires_at is not None and m.expires_at <= now
            dead = source != "manager" and (is_gone(m.holder) or expired)
            out.append(
                (
                    name,
                    {
                        "source": source,
                        "host": holder.get("host"),
                        "pid": pid,
                        "lease_left_s": None
                        if m.expires_at is None
                        else (m.expires_at - now) // 1_000_000_000,
                        "state": "dead" if dead else OK,
                    },
                )
            )
        return out

    def _volume(self, rec: VolumeRecord, records, sessions, why: _Reasons) -> dict:
        host = self.host
        mount = None
        if rec.mounted and rec.frontend == FRONTEND_FUSE and rec.mountpoint:
            alive = bool(host.supervisor and host.supervisor.is_active(rec.mountpoint))
            if not alive:
                why.add(
                    "mount.dead",
                    f"the mount at {rec.mountpoint} is no longer served",
                    drive=rec.fs_id,
                    volume=rec.id,
                )
            mount = {
                "mountpoint": rec.mountpoint,
                "host_path": host.volume_host_path(rec),
                "state": OK if alive else "dead",
            }
        held = sessions.pop((rec.fs_id, rec.name), [])
        dead = sum(1 for s in held if s["state"] == "dead")
        if dead:
            why.add(
                "session.dead",
                f"{dead} session(s) on the volume are held by a process that is gone",
                drive=rec.fs_id,
                volume=rec.id,
            )
        s3 = host.s3()
        return {
            "id": rec.id,
            "name": rec.name,
            "drive": rec.fs_id,
            "encrypted": rec.encrypted,
            "attached": host.registry.is_unlocked(rec.id),
            "frontend": rec.frontend if rec.mounted else None,
            "auto_mount": rec.auto_mount,
            "webdav": bool((host.volume_webdav(rec) or {}).get("served")),
            "s3": bool(s3 and s3.serves(rec, records)),
            "mount": mount,
            "sessions": held,
        }

    # -- depth: replication ----------------------------------------------------

    def _replication(self, drives, records, why: _Reasons) -> list[dict]:
        """Buckets a replica writes to (replication.watch, and any other
        bucket written to since the start), then what litestream says of
        each drive it replicates out (replication.litestream_metrics)."""
        host = self.host
        s3 = host.s3()
        started = self.app.config["STARTED"]
        out = []

        def last_write(bucket: str) -> float | None:
            rec = next((r for r in records if r.name == bucket), None)
            return s3.last_write(rec.id) if s3 and rec else None

        watched = watch(host.config.get("replication.watch") or "")
        for bucket, max_age in watched:
            last = last_write(bucket)
            # nothing seen since the start: the start is when the wait began
            age = time.time() - (started if last is None else last)
            if s3 is None:
                state = "stale"
                why.add(
                    "replication.stale",
                    f"bucket '{bucket}' is watched and the S3 frontend is off",
                    bucket=bucket,
                )
            elif age > max_age:
                state = "stale"
                why.add(
                    "replication.stale",
                    f"bucket '{bucket}' has had no write for {int(age)}s, "
                    f"longer than {max_age}s",
                    bucket=bucket,
                )
            else:
                state = "waiting" if last is None else OK
            out.append(
                {
                    "kind": "s3_target",
                    "bucket": bucket,
                    "last_write": last,
                    "age_s": int(age),
                    "max_age_s": max_age,
                    "state": state,
                }
            )
        seen = {bucket for bucket, _ in watched}
        for rec in records:
            if rec.name in seen:
                continue
            seen.add(rec.name)
            last = last_write(rec.name)
            if last is not None:
                out.append(
                    {
                        "kind": "s3_target",
                        "bucket": rec.name,
                        "last_write": last,
                        "age_s": int(time.time() - last),
                        "max_age_s": None,
                        "state": OK,
                    }
                )
        scrape = host.config.get("replication.litestream_metrics")
        if scrape:
            out.extend(self._litestream(scrape, drives, why))
        return out

    def _litestream(self, url: str, drives, why: _Reasons) -> list[dict]:
        """What litestream's own metrics say of each drive file it
        replicates. It has no measure of lag: a drive is `errors` when its
        sync error count rose since the last look, and the endpoint is
        `unreachable` when it does not answer."""
        try:
            with urllib.request.urlopen(url, timeout=SCRAPE_SECONDS) as r:
                text = r.read(SCRAPE_BYTES).decode("utf-8", errors="replace")
        except (OSError, ValueError) as e:
            why.add(
                "replication.unreachable",
                f"litestream's metrics at {url} do not answer: {e}",
            )
            return [{"kind": "litestream", "url": url, "state": "unreachable"}]
        series = _prometheus_by_db(text)
        out = []
        for fsr in drives:
            path = os.path.realpath(fsr.sqlite_path)
            values = series.get(path) or series.get(fsr.sqlite_path)
            if values is None:
                continue
            item = {"kind": "litestream", "drive": fsr.id, "db": path}
            for metric, field in LITESTREAM_GAUGES:
                item[field] = _plain(values.get(metric))
            errors = values.get("litestream_sync_error_count", 0.0)
            before = self._sync_errors.get(path)
            self._sync_errors[path] = errors
            rose = before is not None and errors > before
            if rose:
                why.add(
                    "replication.errors",
                    "litestream reports new sync errors for the drive",
                    drive=fsr.id,
                )
            item["state"] = "errors" if rose else OK
            out.append(item)
        return out

    # -- depth: the picture as Prometheus text ---------------------------------

    def render(self, picture: dict) -> str:
        text = _Text()
        overall = picture["overall"]
        volumes, drives = picture["volumes"], picture["drives"]

        # the service
        text.one("up", "gauge", "1 while the server answers.", 1)
        text.one(
            "ready",
            "gauge",
            "1 when the server can do its job (GET /health/ready is 200).",
            int(overall != DOWN),
        )
        text.one(
            "degraded",
            "gauge",
            "1 when something a person set up is not working.",
            int(overall == DEGRADED),
        )
        text.family(
            "build_info",
            "gauge",
            "The version that runs.",
            [(_labels(version=picture["service"]["version"]), 1)],
        )
        text.one(
            "start_time_seconds",
            "gauge",
            "When this process started, in Unix seconds.",
            picture["service"]["started"],
        )
        if picture["service"]["rss_bytes"] is not None:
            text.one(
                "process_resident_bytes",
                "gauge",
                "Resident memory of this process.",
                picture["service"]["rss_bytes"],
            )

        # drives, volumes, mounts, sessions
        text.family(
            "drives",
            "gauge",
            "Drives by state.",
            _tally("state", (d["state"] for d in drives)),
        )
        for field, help_ in (
            ("file_bytes", "Size of a drive's file."),
            ("wal_bytes", "Size of a drive's write-ahead log."),
        ):
            text.family(
                f"drive_{field}",
                "gauge",
                help_,
                [
                    (_labels(drive=d["id"], name=d["name"]), d[field])
                    for d in drives
                    if d[field] is not None
                ],
            )
        text.family(
            "volumes",
            "gauge",
            "Volumes by state: attached, detached, or locked (encrypted and detached).",
            _tally("state", (_volume_state(v) for v in volumes)),
        )
        text.family(
            "mounts",
            "gauge",
            "FUSE mounts this server started, by state.",
            _tally("state", (v["mount"]["state"] for v in volumes if v["mount"])),
        )
        held: dict[tuple[str, str], int] = {}
        for v in volumes:
            for s in v["sessions"]:
                key = (s["source"], s["state"])
                held[key] = held.get(key, 0) + 1
        text.family(
            "sessions",
            "gauge",
            "Sessions in the drives' mount tables, by who holds them and state.",
            [(_labels(source=k[0], state=k[1]), n) for k, n in sorted(held.items())],
        )
        if self.host.config.get("metrics.per_volume"):

            def per_volume(value):
                return [
                    (
                        _labels(drive=v["drive"], volume=v["id"], name=v["name"]),
                        value(v),
                    )
                    for v in volumes
                ]

            text.family(
                "volume_attached",
                "gauge",
                "1 while a volume is attached or mounted.",
                per_volume(lambda v: int(_volume_state(v) == "attached")),
            )
            text.family(
                "volume_sessions",
                "gauge",
                "Sessions on a volume in its drive's mount table.",
                per_volume(lambda v: len(v["sessions"])),
            )

        # the host
        if picture["disk"] is not None:
            text.one(
                "disk_free_bytes",
                "gauge",
                "Free space under the data folder.",
                picture["disk"]["free_bytes"],
            )
            text.one(
                "disk_total_bytes",
                "gauge",
                "Size of the filesystem the data folder is on.",
                picture["disk"]["total_bytes"],
            )
        if picture["serving"]["tls"]["not_after"] is not None:
            text.one(
                "tls_not_after_timestamp_seconds",
                "gauge",
                "When the TLS certificate expires, in Unix seconds.",
                picture["serving"]["tls"]["not_after"],
            )

        # requests
        with self._lock:
            requests = {f: dict(c) for f, c in self._requests.items()}
            seconds = dict(self._seconds)
        text.family(
            "http_requests_total",
            "counter",
            "Requests answered, by frontend and status class.",
            [
                (_labels(frontend=f, **{"class": c}), requests[f][c])
                for f in FRONTENDS
                for c in CLASSES
                if requests[f][c]
            ],
        )
        text.family(
            "http_request_seconds_sum",
            "counter",
            "Seconds spent answering, by frontend.",
            [(_labels(frontend=f), seconds[f]) for f in FRONTENDS],
        )
        text.family(
            "http_request_seconds_count",
            "counter",
            "Requests answered, by frontend.",
            [(_labels(frontend=f), sum(requests[f].values())) for f in FRONTENDS],
        )

        # replication
        buckets = [r for r in picture["replication"] if r["kind"] == "s3_target"]
        text.family(
            "replication_last_write_timestamp_seconds",
            "gauge",
            "When a bucket was last written to, in Unix seconds.",
            [
                (_labels(bucket=r["bucket"]), r["last_write"])
                for r in buckets
                if r["last_write"] is not None
            ],
        )
        text.family(
            "replication_stale",
            "gauge",
            "1 when a watched bucket has gone longer without a write than it may.",
            [
                (_labels(bucket=r["bucket"]), int(r["state"] == "stale"))
                for r in buckets
                if r["max_age_s"] is not None
            ],
        )
        return text.text()


# ---------------------------------------------------------------------------
# depth: the host, and small readers
# ---------------------------------------------------------------------------


def _drive_state(path: str) -> tuple[str, str]:
    """Whether a drive's file is there and is SQLite, without opening it:
    (state, why not)."""
    try:
        with open(path, "rb") as f:
            head = f.read(len(_SQLITE_MAGIC))
    except FileNotFoundError:
        return "missing", "the drive's file is not there"
    except OSError as e:
        return "unreadable", f"the drive's file cannot be opened: {e}"
    if head != _SQLITE_MAGIC:
        return "unreadable", "the drive's file is not SQLite"
    return OK, ""


def _size(path: str) -> int | None:
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def _holder_fields(holder: str | None) -> dict[str, str]:
    """`linux boot=.. pidns=.. pid=.. start=.. host=..` as its fields."""
    return dict(tok.split("=", 1) for tok in (holder or "").split(" ") if "=" in tok)


def _parent_of(pid: int) -> int | None:
    """The parent of a process on this host, or None where /proc does not
    say. Field 4 of /proc/<pid>/stat; the command name before it may hold
    spaces and parentheses, so count from the last ')'."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            stat = f.read()
        return int(stat[stat.rfind(")") + 2 :].split()[1])
    except (OSError, IndexError, ValueError):
        return None


def _rss_bytes() -> int | None:
    """This process's resident memory, or None where /proc does not say."""
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGESIZE")
    except (OSError, IndexError, ValueError, AttributeError):
        return None


def _prometheus_by_db(text: str) -> dict[str, dict[str, float]]:
    """`name{db="/path",...} value` lines as db -> name -> value."""
    out: dict[str, dict[str, float]] = {}
    for line in text.splitlines():
        if line.startswith("#") or "{" not in line or "}" not in line:
            continue
        name, rest = line.split("{", 1)
        labels, value = rest.rsplit("}", 1)
        if 'db="' not in labels:
            continue
        db = labels.split('db="', 1)[1].split('"', 1)[0]
        try:
            out.setdefault(db, {})[name] = float(value.strip())
        except ValueError:
            continue
    return out


def _plain(value: float | None):
    """A whole number as an int, as JSON then shows it."""
    if value is not None and float(value).is_integer():
        return int(value)
    return value


def _volume_state(v: dict) -> str:
    if v["attached"] or v["mount"]:
        return "attached"
    return "locked" if v["encrypted"] else "detached"


def _labels(**pairs: str) -> str:
    """`{a="x",b="y"}`, escaped as the text format asks."""
    body = ",".join(
        '%s="%s"'
        % (k, str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n"))
        for k, v in pairs.items()
    )
    return "{" + body + "}"


def _tally(label: str, values) -> list[tuple[str, int]]:
    """How many of `values` there are of each, as rows of one family."""
    counts: dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return [(_labels(**{label: v}), n) for v, n in sorted(counts.items())]


class _Text:
    def __init__(self) -> None:
        self._lines: list[str] = []

    def family(self, name: str, kind: str, help_: str, rows) -> None:
        """One family: its HELP and TYPE, then a line per (labels, value)."""
        if not rows:
            return
        self._lines.append(f"# HELP {PREFIX}{name} {help_}")
        self._lines.append(f"# TYPE {PREFIX}{name} {kind}")
        for labels, value in rows:
            self._lines.append(f"{PREFIX}{name}{labels} {_plain(value)!r}")

    def one(self, name: str, kind: str, help_: str, value) -> None:
        self.family(name, kind, help_, [("", value)])

    def text(self) -> str:
        return "\n".join(self._lines) + "\n"


__all__ = [
    "CLASSES",
    "DEGRADED",
    "DOWN",
    "DOWN_KINDS",
    "FRONTENDS",
    "LITESTREAM_GAUGES",
    "OK",
    "OPEN_ENDPOINTS",
    "PREFIX",
    "SCRAPE_BYTES",
    "SCRAPE_SECONDS",
    "Host",
    "overall",
    "register",
]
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
