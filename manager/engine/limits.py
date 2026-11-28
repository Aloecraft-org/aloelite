# ./manager/engine/limits.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
manager.engine.limits — the host's limit on a drive's size, held by SQLite.

A drive is one SQLite file, and SQLite will hold a connection to a largest
file (`PRAGMA max_page_count`). That is the one place a limit holds for every
write, whichever frontend it came through and however it was made: a write
that would grow the file past it fails as a full disk does, and is undone.

Entry points:
  cap(fs, max_bytes)   hold an engine handle's connection to max_bytes
  is_full(exc)         whether an error is SQLite refusing to grow the file
  reclaim(fs, mount)   prune the mount's volume after a write that did not fit
  size_of(path)        a drive's size as the limit counts it
  free_bytes(fs)       how much of a drive's file is free to be written again

Configurable values: none here. The limit is policy.max_drive_size in
manager/config.py; the callers ask for it when they open a connection.

Fan-out: none.

The limit lives on the connection, so it covers the connections the drive
manager opens (the page, WebDAV and S3 share them) and not a FUSE mount,
which is another connection on the host's own side.

Why reclaim exists: a streamed write stores each full chunk as it arrives,
and the engine leaves the chunks of a write that failed for its prune to
collect (aloelite/descriptor.py, abort). Nothing else in the drive manager
prunes, so without it one upload too large for the room left would leave the
drive full of its own remains, and refuse the next upload that fits.
"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import quote

from aloelite._sqlite import sqlite3


def cap(fs: Any, max_bytes: int) -> None:
    """Hold `fs` (an Aloelite) to a file of at most `max_bytes`; 0 is no
    limit. SQLite will not set a limit below the file's current size, so a
    drive that is already larger simply cannot grow."""
    if not max_bytes:
        return
    con = fs.db.connection
    page = con.execute("PRAGMA page_size").fetchone()[0]
    con.execute(f"PRAGMA max_page_count={max(int(max_bytes) // page, 1)}")


def is_full(exc: BaseException) -> bool:
    """True for SQLITE_FULL: the page limit above, or the host's disk."""
    if not isinstance(exc, sqlite3.Error):
        return False
    name = getattr(exc, "sqlite_errorname", None)
    return name == "SQLITE_FULL" if name else "disk is full" in str(exc)


def reclaim(fs: Any, mount: Any) -> None:
    """Prune the content of `mount`'s volume: the engine's prune_content,
    which discards what unfinished writes left and applies the volume's
    retention settings. Never raises: it runs while a write's own failure is
    being reported, and that is the failure to report."""
    try:
        fs.prune_content(mount.info().volume)
    except Exception:
        pass


def free_bytes(fs: Any) -> int:
    """How much of the drive's file is free to be written again: the pages
    SQLite has taken back from what was pruned. A drive's file does not
    shrink when something in it is removed, so this, and not the file's
    size, is what a prune gives back."""
    con = fs.db.connection
    pages = con.execute("PRAGMA freelist_count").fetchone()[0]
    return pages * con.execute("PRAGMA page_size").fetchone()[0]


def size_of(sqlite_path: str) -> int | None:
    """A drive's size in bytes as SQLite counts it: its pages, wherever they
    are. This is the figure the limit is held against. While a drive is in
    use, what is written goes to the write-ahead log first and the file on
    its own lags behind. With no log beside it the file is the whole drive,
    and it is not opened: opening one would leave a log there. None when
    there is no file."""
    try:
        on_disk = os.stat(sqlite_path).st_size
    except OSError:
        return None
    try:
        if not os.stat(sqlite_path + "-wal").st_size:
            return on_disk
    except OSError:
        return on_disk
    try:  # read-only: asking never changes a drive
        uri = f"file:{quote(os.path.abspath(sqlite_path))}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=1.0)
    except sqlite3.Error:
        return on_disk
    try:
        pages = con.execute("PRAGMA page_count").fetchone()[0]
        return pages * con.execute("PRAGMA page_size").fetchone()[0]
    except sqlite3.Error:
        return on_disk
    finally:
        con.close()


__all__ = ["cap", "free_bytes", "is_full", "reclaim", "size_of"]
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
