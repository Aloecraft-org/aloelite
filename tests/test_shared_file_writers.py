# ./tests/test_shared_file_writers.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
Several processes may write one aloelite file at once: each daemon mounts
its own volume over its own connection. SQLite lets one of them write at a
time, and the others must wait their turn (busy_timeout), not fail.

A transaction that starts as a reader and upgrades to a writer cannot wait:
once another connection has committed since its read, SQLite refuses the
upgrade at once (SQLITE_BUSY), and a FUSE daemon turns that into EIO. So
every engine transaction takes the write lock when it begins.

The second half is the same for opening: two first opens of a new file must
not both install the schema.
"""

from __future__ import annotations

import threading
import time

from aloelite._sqlite import sqlite3
from aloelite.aloelite import Aloelite

_HOLD_S = 0.3


def _hold_write_lock(path: str, started: threading.Event) -> None:
    """Another writer: take the write lock, commit a change after a pause."""
    con = sqlite3.connect(path, timeout=5.0)
    con.isolation_level = None
    con.execute("BEGIN IMMEDIATE")
    con.execute("UPDATE volume SET name = name")
    started.set()
    time.sleep(_HOLD_S)
    con.execute("COMMIT")
    con.close()


def test_a_write_waits_for_another_connection_s_write(tmp_path):
    path = str(tmp_path / "drive.sqlite")
    with Aloelite(path) as fs:
        fs.create_volume("a")
        fs.create_volume("b")
    fs = Aloelite(path)
    try:
        mount = fs.mount("a")
        mount.put("/before", b"x")
        started = threading.Event()
        other = threading.Thread(target=_hold_write_lock, args=(path, started))
        other.start()
        started.wait(5)
        t0 = time.monotonic()
        mount.put("/during", b"y")  # raised "database is locked" before
        waited = time.monotonic() - t0
        other.join()
        assert mount.read_all("/during") == b"y"
        assert waited >= _HOLD_S / 2
    finally:
        fs.close()


def test_two_writers_on_two_volumes_of_one_file_both_succeed(tmp_path):
    path = str(tmp_path / "drive.sqlite")
    with Aloelite(path) as fs:
        fs.create_volume("a")
        fs.create_volume("b")
    errors: list[BaseException] = []

    def writer(name: str) -> None:
        try:
            with Aloelite(path) as fs:
                mount = fs.mount(name)
                for i in range(40):
                    mount.put(f"/f{i}", bytes([i]) * 70_000)
                mount.unmount()
        except BaseException as e:  # noqa: BLE001 - reported below
            errors.append(e)

    threads = [threading.Thread(target=writer, args=(n,)) for n in "ab"]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


def test_two_first_opens_of_a_new_file_do_not_race(tmp_path):
    path = str(tmp_path / "new.sqlite")
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []

    def opener() -> None:
        try:
            barrier.wait()
            with Aloelite(path) as fs:
                fs.list_volumes()
        except BaseException as e:  # noqa: BLE001 - reported below
            errors.append(e)

    for _round in range(5):
        for suffix in ("", "-wal", "-shm"):
            try:
                (tmp_path / f"new.sqlite{suffix}").unlink()
            except FileNotFoundError:
                pass
        threads = [threading.Thread(target=opener) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert errors == []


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
