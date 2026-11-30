# ./bench/suites/sqlitedb.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
A SQLite database that lives on a mount, used by several processes at once.

`postgres` (apps.py) is one server that owns its files. This is the other
shape a database takes: no server, every client opens the file itself, and
the clients coordinate through the filesystem. In WAL mode that means file
locks and a shared mapping of the `-shm` file, which is the part of a mount
this suite exists to hold to account.

  sqlite     writer processes each commit one row at a time while reader
             processes query the same database; both journal modes; then
             the space the volume took against the bytes in the database,
             and `PRAGMA integrity_check`. ext4 on the same disk is the
             baseline.

Surface
-------
Entry points
  sqlite(run, scratch, cfg)     the suite

Configurable values
  SQLITE_FRONTENDS   which frontends host the database (only mounts can)
  JOURNAL_MODES      the journal-mode axis, by the name a row carries
  SYNCHRONOUS        applied in every cell, so each commit is durable
  BUSY_TIMEOUT_MS    how long a writer waits for the write lock
  WORKER_WAIT_S      how long one cell's workers may take
  WORKER             the program each writer and reader process runs
  cfg keys           sqlite_writers, sqlite_readers, sqlite_commits and
                     sqlite_modes (the volume axis) come from harness.SCALES

Fan-out points
  SQLITE_FRONTENDS x cfg["sqlite_modes"] x JOURNAL_MODES is the matrix; ext4
  appears once per journal mode. `_hosting` is the one function that
  branches on frontend.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from ..corpus import FUSE_DAEMONS, fuse_session, rust_available
from ..harness import Row, Run, each, fuse_available, latency_detail

SQLITE_FRONTENDS = ("ext4", "fuse", "rust-fuse")
# Row name -> what `PRAGMA journal_mode` is given. TRUNCATE is the rollback
# journal a mount serves best: no unlink and re-create per transaction.
JOURNAL_MODES = {"wal": "wal", "rollback": "truncate"}
# FULL in both modes: WAL's default (NORMAL after the first open on some
# builds) does not sync per commit, and a rollback journal always does, so
# anything else would compare a durable commit with one that is not.
SYNCHRONOUS = "FULL"
BUSY_TIMEOUT_MS = 30_000
WORKER_WAIT_S = 900

# argv: db path, role, journal mode, synchronous, busy timeout, commits.
# A writer commits `commits` single-row transactions and reports each one's
# latency. A reader counts rows until its stdin closes, and reports how many
# queries it ran and how many returned fewer rows than the one before.
WORKER = r"""
import json, sqlite3, sys, threading, time
db, role, journal, sync, busy_ms, commits = sys.argv[1:7]
conn = sqlite3.connect(db, timeout=int(busy_ms) / 1000)
conn.execute(f"PRAGMA journal_mode={journal}")
conn.execute(f"PRAGMA synchronous={sync}")
out = {"role": role, "busy": 0}
if role == "writer":
    lat = []
    for k in range(int(commits)):
        t = time.perf_counter()
        try:
            conn.execute("INSERT INTO t(k, pad) VALUES (?, ?)", (k, "x" * 200))
            conn.commit()
        except sqlite3.OperationalError:
            conn.rollback()
            out["busy"] += 1
            continue
        lat.append(time.perf_counter() - t)
    out["latencies"] = lat
else:
    stop = threading.Event()
    threading.Thread(
        target=lambda: (sys.stdin.read(), stop.set()), daemon=True
    ).start()
    queries = backwards = last = 0
    started = time.perf_counter()
    while not stop.is_set():
        try:
            rows = conn.execute("SELECT count(*) FROM t").fetchone()[0]
        except sqlite3.OperationalError:
            out["busy"] += 1
            continue
        backwards += rows < last
        last = rows
        queries += 1
    out.update(queries=queries, backwards=backwards,
               seconds=time.perf_counter() - started)
conn.close()
print(json.dumps(out))
"""


# ---------------------------------------------------------------------------
# the suite
# ---------------------------------------------------------------------------
def sqlite(run: Run, scratch: Path, cfg: dict) -> None:
    frontends = [f for f in SQLITE_FRONTENDS if f == "ext4" or fuse_available()]
    if not fuse_available():
        run.skip("sqlite:fuse", "no FUSE (needs /dev/fuse, fusermount3, pyfuse3)")
    if "rust-fuse" in frontends and not rust_available():
        frontends.remove("rust-fuse")
        run.skip("sqlite:rust-fuse", "`cargo build --release --bins` in rust/")
    print(f"   sqlite {sqlite3.sqlite_version}, synchronous={SYNCHRONOUS}", flush=True)

    cells = [
        (f, m, j)
        for f in frontends
        for m in (("n/a",) if f == "ext4" else cfg["sqlite_modes"])
        for j in JOURNAL_MODES
    ]
    failed = []
    for cell in each("sqlite", cells):
        frontend, mode, journal = cell
        name = "/".join(cell)
        workdir = scratch / "-".join(cell).replace("/", "")
        try:
            _cell(run, workdir, frontend, mode, journal, cfg)
        except Exception as exc:
            # As in `postgres`: one cell's failure costs that cell's rows
            # only, and the suite still fails at the end.
            run.skip(f"sqlite:{name}", f"{exc.__class__.__name__}: {exc}")
            failed.append(name)
        finally:
            subprocess.run(
                ["fusermount3", "-uz", str(workdir / "mnt")], capture_output=True
            )
    if failed:
        raise RuntimeError(f"sqlite failed on {', '.join(failed)}")


def _cell(run, workdir, frontend, mode, journal, cfg) -> None:
    """One frontend x volume x journal mode: load it, then check and weigh it."""
    workdir.mkdir(parents=True)
    fs_file = workdir / "vol.fs"
    label = {"suite": "sqlite", "frontend": frontend, "volume": mode}
    writers, readers = cfg["sqlite_writers"], cfg["sqlite_readers"]
    commits = cfg["sqlite_commits"]

    with _hosting(frontend, mode, fs_file, workdir) as root:
        db = root / "bench.db"
        conn = _open(db, journal)
        conn.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, k, pad)")
        conn.commit()
        conn.close()

        elapsed, wrote, read = _load(db, journal, writers, readers, commits)
        latencies = [s for w in wrote for s in w["latencies"]]
        run.add(
            Row(
                metric=f"sqlite_{journal}_commit_tps",
                unit="tps",
                value=len(latencies) / elapsed,
                n=len(latencies),
                detail={
                    **latency_detail(latencies),
                    "busy": float(sum(w["busy"] for w in wrote)),
                },
                note=f"{writers} writer processes, {commits} one-row commits "
                f"each, {readers} readers running",
                **label,
            )
        )
        run.add(
            Row(
                metric=f"sqlite_{journal}_read_qps",
                unit="ops/s",
                value=sum(r["queries"] / r["seconds"] for r in read),
                n=sum(r["queries"] for r in read),
                detail={
                    "backwards": float(sum(r["backwards"] for r in read)),
                    "busy": float(sum(r["busy"] for r in read)),
                },
                note=f"count(*) from {readers} reader processes while the "
                "writers run; `backwards` counts answers smaller than the "
                "one before, so 0 is the pass",
                **label,
            )
        )

        conn = _open(db, journal)
        rows = conn.execute("SELECT count(*) FROM t").fetchone()[0]
        check = conn.execute("PRAGMA integrity_check").fetchall()
        conn.close()  # the last close checkpoints and removes -wal and -shm
        findings = sum(1 for (line,) in check if line != "ok")
        run.add(
            Row(
                metric=f"sqlite_{journal}_integrity",
                unit="count",
                value=float(findings + abs(rows - len(latencies))),
                detail={"rows": float(rows), "committed": float(len(latencies))},
                note="integrity_check findings plus rows that differ from the "
                "commits the writers reported; 0 is the pass",
                **label,
            )
        )
        logical = db.stat().st_size
        if frontend == "ext4":
            backing = logical

    if frontend != "ext4":
        backing = fs_file.stat().st_size
    run.add(
        Row(
            metric=f"sqlite_{journal}_space_amplification",
            unit="ratio",
            value=backing / logical if logical else 0.0,
            detail={
                "db_bytes": float(logical),
                "backing_bytes": float(backing),
                "bytes_per_commit": backing / len(latencies) if latencies else 0.0,
            },
            note="bytes on the host disk per byte in the database file, "
            "after the load and the closing checkpoint",
            **label,
        )
    )


# ---------------------------------------------------------------------------
# depth: where the database lives
# ---------------------------------------------------------------------------
@contextmanager
def _hosting(frontend, mode, fs_file, workdir) -> Iterator[Path]:
    """The directory the database goes in: a plain one, or a live mount.

    One mount per cell and every process goes through it. Locks and shared
    mappings are arbitrated per mount (doc/COMPATIBILITY.md), so a second
    mount of the same volume would not be measuring a supported shape.
    """
    if frontend == "ext4":
        root = workdir / "ext4"
        root.mkdir()
        yield root
        return
    mp = workdir / "mnt"
    with fuse_session(fs_file, mode, mp, name="db", impl=FUSE_DAEMONS[frontend]):
        yield mp


# ---------------------------------------------------------------------------
# depth: running the load
# ---------------------------------------------------------------------------
def _open(db: Path, journal: str) -> sqlite3.Connection:
    """A connection in the cell's journal mode. The mode is asserted: sqlite
    answers a mode it cannot grant with the old one and no error, and a cell
    that quietly ran in another mode would be a wrong row, not a slow one."""
    conn = sqlite3.connect(db, timeout=BUSY_TIMEOUT_MS / 1000)
    want = JOURNAL_MODES[journal]
    got = conn.execute(f"PRAGMA journal_mode={want}").fetchone()[0]
    if got != want:
        conn.close()
        raise RuntimeError(f"journal_mode={want} was refused on {db} (got {got})")
    conn.execute(f"PRAGMA synchronous={SYNCHRONOUS}")
    return conn


def _load(db, journal, writers, readers, commits):
    """Run the writers to completion with the readers alongside.

    Returns (seconds the writers took, writer reports, reader reports).
    Readers start first and stop when their stdin closes, so every commit
    lands with every reader running.
    """

    def spawn(role, stdin=None):
        return subprocess.Popen(
            [
                sys.executable,
                "-c",
                WORKER,
                str(db),
                role,
                JOURNAL_MODES[journal],
                SYNCHRONOUS,
                str(BUSY_TIMEOUT_MS),
                str(commits),
            ],
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def report(proc):
        out, err = proc.communicate(timeout=WORKER_WAIT_S)
        if proc.returncode != 0:
            raise RuntimeError(f"sqlite worker exited {proc.returncode}: {err[-500:]}")
        return json.loads(out)

    reading = [spawn("reader", subprocess.PIPE) for _ in range(readers)]
    try:
        started = time.perf_counter()
        writing = [spawn("writer") for _ in range(writers)]
        wrote = [report(p) for p in writing]
        elapsed = time.perf_counter() - started
        read = [report(p) for p in reading]  # communicate() closes stdin
    finally:
        for p in reading:
            if p.poll() is None:
                p.kill()
    return elapsed, wrote, read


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
