# ./aloelite/status.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
`aloelite status`: the state of one volume store, for a monitoring service
on a host that runs no drive manager (aloelite-fuse alone, a cron job).

It reads the store's own mount table: every session on a volume, who holds
it and how long its lease has left. A session whose holder is provably
gone, or whose lease has run out, is dead, and the store is `degraded`. A
store that cannot be opened is `down`. The same rules as the drive
manager's GET /health/detail (manager/health.py), and the same words.

Surface:
    take(db_ref)            -> the picture, a dict (what --json prints)
    exit_code(picture)      -> 0 ok, 3 degraded, 1 down
    text(picture)           -> lines for a person
    to_json(picture)        -> one line of JSON (--json)
    prometheus(picture)     -> the textfile collector's format (--prom)

Configurable:
    OK, DEGRADED, DOWN      the three states
    EXIT                    the exit code of each
    PREFIX                  what every metric's name starts with

The format of --json and --prom is fixed by aloelite/config/cli.yaml
(`status`) and shared with rust/aloelite-cli/src/status.rs.
"""

from __future__ import annotations

import json
import os
import time

from .backends import is_file, printable
from .holder import is_gone

OK = "ok"
DEGRADED = "degraded"
DOWN = "down"
EXIT = {OK: 0, DEGRADED: 3, DOWN: 1}
PREFIX = "aloelite_"


def take(db_ref: str) -> dict:
    """The store's picture. Never raises for a store that is missing or
    does not answer: that is `down`, with the reason."""
    file = is_file(db_ref)
    store = {
        "ref": printable(db_ref),
        "kind": "file" if file else "server",
        "file_bytes": _size(db_ref) if file else None,
        "wal_bytes": (_size(db_ref + "-wal") or 0) if file else None,
        "roundtrip_ms": None,
    }
    if file and not os.path.exists(db_ref):
        return _picture(store, [], [_reason("store.missing", "no such file")])
    try:
        began = time.perf_counter()
        volumes = _volumes(db_ref)
        store["roundtrip_ms"] = round((time.perf_counter() - began) * 1000, 3)
    except Exception as e:
        return _picture(store, [], [_reason("store.unreachable", _why(e))])
    reasons = []
    for v in volumes:
        dead = sum(1 for s in v["sessions"] if s["state"] == "dead")
        if dead:
            reasons.append(
                _reason(
                    "session.dead",
                    f"{dead} session(s) on the volume are held by a process "
                    "that is gone",
                    volume=v["id"],
                )
            )
    return _picture(store, volumes, reasons)


def exit_code(picture: dict) -> int:
    return EXIT[picture["overall"]]


def text(picture: dict) -> str:
    lines = [f"{picture['store']['ref']}: {picture['overall']}"]
    for reason in picture["reasons"]:
        if "volume" not in reason:
            lines.append(f"  {reason['detail']}")
    for v in picture["volumes"]:
        dead = sum(1 for s in v["sessions"] if s["state"] == "dead")
        lines.append(
            f"  {v['name'] or '(unnamed)'}  sessions={len(v['sessions'])} dead={dead}"
        )
    return "\n".join(lines)


def to_json(picture: dict) -> str:
    return json.dumps(picture)


def prometheus(picture: dict) -> str:
    store = picture["store"]
    ref = _label("store", store["ref"])
    out: list[str] = []

    def family(name: str, help_: str, rows: list[tuple[str, object]]) -> None:
        if not rows:
            return
        out.append(f"# HELP {PREFIX}{name} {help_}")
        out.append(f"# TYPE {PREFIX}{name} gauge")
        for labels, value in rows:
            out.append(f"{PREFIX}{name}{{{labels}}} {value}")

    down = picture["overall"] == DOWN
    family(
        "store_up", "1 when the volume store opens and answers.", [(ref, int(not down))]
    )
    if down:
        return "\n".join(out) + "\n"
    family(
        "store_degraded",
        "1 when a session on the store is held by a process that is gone.",
        [(ref, int(picture["overall"] == DEGRADED))],
    )
    family(
        "store_roundtrip_seconds",
        "How long the store took to list its volumes and sessions.",
        [(ref, store["roundtrip_ms"] / 1000)],
    )
    if store["kind"] == "file":
        family(
            "store_file_bytes",
            "Size of the store's file.",
            [(ref, store["file_bytes"])],
        )
        family(
            "store_wal_bytes",
            "Size of the store's write-ahead log.",
            [(ref, store["wal_bytes"])],
        )
    family("store_volumes", "Volumes in the store.", [(ref, len(picture["volumes"]))])
    family(
        "store_sessions",
        "Sessions on a volume, by state.",
        [
            (
                ",".join(
                    (
                        ref,
                        _label("volume", v["name"] or v["id"]),
                        _label("state", state),
                    )
                ),
                sum(1 for s in v["sessions"] if s["state"] == state),
            )
            for v in picture["volumes"]
            for state in (OK, "dead")
        ],
    )
    return "\n".join(out) + "\n"


# -- depth ---------------------------------------------------------------------


def _picture(store: dict, volumes: list[dict], reasons: list[dict]) -> dict:
    if any(r["kind"].startswith("store.") for r in reasons):
        overall = DOWN
    else:
        overall = DEGRADED if reasons else OK
    return {
        "overall": overall,
        "reasons": reasons,
        "checked_at": time.time(),
        "store": store,
        "volumes": volumes,
    }


def _reason(kind: str, detail: str, **about) -> dict:
    return {"kind": kind, "detail": detail, **about}


def _why(e: Exception) -> str:
    code = getattr(e, "code", None)
    return f"{code}: {e}" if code else f"{type(e).__name__}: {e}"


def _volumes(db_ref: str) -> list[dict]:
    from .aloelite import Aloelite  # lazy: the CLI's --help stays fast

    with Aloelite(db_ref) as fs:
        volumes = fs.list_volumes()
        mounts = fs.list_mounts()
        encrypted = {}
        for v in volumes:
            crow = fs.db.one("resolution.get_volume_crypto", {"volume": v.id})
            encrypted[v.id] = bool(crow and crow["enc_mode"] != "none")
    now = time.time_ns()
    out = []
    for v in volumes:
        sessions = []
        for m in mounts:
            if m.volume != v.id:
                continue
            holder = dict(
                tok.split("=", 1) for tok in (m.holder or "").split(" ") if "=" in tok
            )
            expired = m.expires_at is not None and m.expires_at <= now
            sessions.append(
                {
                    "id": m.id,
                    "path": m.mount_path,
                    "host": holder.get("host"),
                    "pid": int(holder["pid"])
                    if holder.get("pid", "").isdigit()
                    else None,
                    "lease_left_s": None
                    if m.expires_at is None
                    else (m.expires_at - now) // 1_000_000_000,
                    "state": "dead" if is_gone(m.holder) or expired else OK,
                }
            )
        out.append(
            {
                "id": v.id,
                "name": v.name,
                "encrypted": encrypted[v.id],
                "sessions": sessions,
            }
        )
    return out


def _size(path: str) -> int | None:
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def _label(name: str, value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'{name}="{escaped}"'


__all__ = [
    "DEGRADED",
    "DOWN",
    "EXIT",
    "OK",
    "PREFIX",
    "exit_code",
    "prometheus",
    "take",
    "text",
    "to_json",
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
