# ./tests/test_storage_full.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
When SQLite will not grow the file, the engine says so and loses nothing.

A full disk and a page limit set on the connection (`PRAGMA max_page_count`,
which is how the drive manager holds a drive to the host's size limit) fail
the same way: SQLITE_FULL, and SQLite ends the transaction itself. These tests
use the page limit, because a test cannot fill a disk.
"""

from __future__ import annotations

import os

import pytest

from aloelite._sqlite import sqlite3
from aloelite.aloelite import Aloelite

# SQLite's page limit stands in for a full disk
pytestmark = pytest.mark.sqlite_only

_LIMIT = 2 * 1024 * 1024


@pytest.fixture
def capped(tmp_path):
    """A mounted volume on a connection that may not grow past _LIMIT."""
    path = str(tmp_path / "drive.sqlite")
    with Aloelite(path) as fs:
        fs.create_volume("main")
    fs = Aloelite(path)
    con = fs.db.connection
    page = con.execute("PRAGMA page_size").fetchone()[0]
    con.execute(f"PRAGMA max_page_count={_LIMIT // page}")
    mount = fs.mount("main")
    try:
        yield fs, mount, path
    finally:
        fs.close()


def _fill(mount):
    """Write files that cannot be deduplicated until one does not fit."""
    with pytest.raises(sqlite3.OperationalError) as refused:
        for i in range(8):
            mount.put(f"/f{i}", os.urandom(1024 * 1024))
    return refused.value


def test_a_write_that_does_not_fit_says_the_file_is_full(capped):
    """Not "cannot rollback - no transaction is active": SQLite has already
    ended the transaction, and the error that says why must be the one
    raised."""
    _fs, mount, _path = capped
    assert "full" in str(_fill(mount))


def test_a_streamed_write_that_does_not_fit_says_so_too(capped):
    _fs, mount, _path = capped
    with pytest.raises(sqlite3.OperationalError, match="full"):
        with mount.open_write("/stream") as w:
            for _ in range(8):
                w.write(os.urandom(1024 * 1024))


def test_what_was_committed_survives_and_the_volume_stays_usable(capped):
    fs, mount, path = capped
    mount.put("/keep", b"committed before the limit")
    _fill(mount)
    assert mount.read_all("/keep") == b"committed before the limit"
    assert os.path.getsize(path) <= _LIMIT
    mount.put("/small", b"this still fits")  # the connection is not stuck
    assert mount.read_all("/small") == b"this still fits"
    assert fs.health_check() == []
    assert mount.verify().problems == []


def _fill_to_the_last_page(mount):
    """Small files until one does not fit: what is left is less than one."""
    with pytest.raises(sqlite3.OperationalError):
        for i in range(64):
            mount.put(f"/small{i}", os.urandom(60_000))


def test_a_write_refused_at_its_commit_does_not_leave_the_entry_locked(capped):
    """A write shorter than a chunk stores nothing until it is closed, so it
    is the commit that fails. The lock it took was to be released in that
    same transaction; left standing, the entry could not be written by
    anyone else until the lock's ttl lapsed, nor removed at all."""
    fs, mount, _path = capped
    mount.put("/was", b"here before")
    _fill_to_the_last_page(mount)
    for path in ("/new", "/was"):
        with pytest.raises(sqlite3.OperationalError, match="full"):
            with mount.open_write(path) as w:
                w.write(os.urandom(60_000))
    assert mount.read_all("/was") == b"here before"
    assert mount.read_all("/new") == b""  # the entry made to write into
    other = fs.mount("main", allow_overlap=True)
    with other.open_write("/was") as w:  # not LockHeld
        w.write(b"another writer")
    assert mount.read_all("/was") == b"another writer"
    mount.purge("/new")  # not a FOREIGN KEY failure on the lock row
    assert not mount.exists("/new")
    assert fs.health_check() == []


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
