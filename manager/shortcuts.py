# ./manager/shortcuts.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
manager.shortcuts — what a person pinned, and what they opened last.

The page's Pinned and Recent lists. A row names a file or a folder by its
volume and its path, for one user (the empty name while sign-in is off).
Kept in the drive manager's own database, never in a drive: looking at a
file must not change the drive it is in.

Entry points:
  Shortcuts(db)                     on an open StateDb
  Shortcuts.listing(user)           {kind: [row, ...]}, newest first
  Shortcuts.pin(user, volume, path, is_dir)
  Shortcuts.unpin(user, volume, path)
  Shortcuts.opened(user, volume, path, is_dir)   one more recent item
  Shortcuts.forget_path(volume, path)   a path, and what is under it, is gone
  Shortcuts.moved(volume, src, dst)     a path, and what is under it, moved
  Shortcuts.forget_volume(volume)       a volume is gone
  norm_path(text)                   a path as the rows hold it, or None

Configurable values:
  RECENT_KEPT   how many recent items a user keeps; the oldest go first
  PINNED_MAX    how many pins a user may hold; one more is refused

Fan-out: KINDS, the two lists. A list is a name here and a row's `kind`.
"""

from __future__ import annotations

import posixpath
import time

from .statedb import StateDb

RECENT_KEPT = 12
PINNED_MAX = 100

PINNED = "pinned"
RECENT = "recent"
KINDS = (PINNED, RECENT)


def norm_path(text) -> str | None:
    """`text` as an absolute path inside a volume ("/a/b"), or None when it
    is not one. The root is a path too."""
    if not isinstance(text, str) or not text.startswith("/") or "\x00" in text:
        return None
    path = posixpath.normpath(text)
    return "/" + path.lstrip("/")


class TooManyPins(Exception):
    """A user already holds PINNED_MAX pins."""


class Shortcuts:
    def __init__(self, db: StateDb) -> None:
        self._db = db

    def listing(self, user: str) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {kind: [] for kind in KINDS}
        for row in self._db.all(
            "SELECT kind, volume, path, is_dir, at FROM shortcut"
            " WHERE user = ? ORDER BY at DESC, path",
            (user,),
        ):
            out[row["kind"]].append(
                {
                    "volume": row["volume"],
                    "path": row["path"],
                    "type": "dir" if row["is_dir"] else "file",
                    "at": row["at"],
                }
            )
        return out

    def pin(self, user: str, volume: str, path: str, is_dir: bool) -> None:
        held = self._db.one(
            "SELECT count(*) AS n FROM shortcut WHERE kind = ? AND user = ?",
            (PINNED, user),
        )
        if held["n"] >= PINNED_MAX and not self._has(PINNED, user, volume, path):
            raise TooManyPins(f"{PINNED_MAX} pins at most")
        self._put(PINNED, user, volume, path, is_dir)

    def unpin(self, user: str, volume: str, path: str) -> None:
        self._db.run(
            "DELETE FROM shortcut WHERE kind = ? AND user = ? AND volume = ?"
            " AND path = ?",
            (PINNED, user, volume, path),
        )

    def opened(self, user: str, volume: str, path: str, is_dir: bool) -> None:
        self._put(RECENT, user, volume, path, is_dir)
        # depth: keep the newest RECENT_KEPT of this user's
        self._db.run(
            "DELETE FROM shortcut WHERE kind = ? AND user = ? AND rowid NOT IN ("
            " SELECT rowid FROM shortcut WHERE kind = ? AND user = ?"
            " ORDER BY at DESC, rowid DESC LIMIT ?)",
            (RECENT, user, RECENT, user, RECENT_KEPT),
        )

    def forget_path(self, volume: str, path: str) -> None:
        """Every user's rows for `path` and for what is under it."""
        under = path.rstrip("/") + "/"
        self._db.run(
            "DELETE FROM shortcut WHERE volume = ?"
            " AND (path = ? OR substr(path, 1, ?) = ?)",
            (volume, path, len(under), under),
        )

    def moved(self, volume: str, src: str, dst: str) -> None:
        """Every user's rows for `src` and under it now name `dst`. A row
        that was already at the new path gives way."""
        under = src.rstrip("/") + "/"
        self._db.run(
            "UPDATE OR REPLACE shortcut SET path = ? || substr(path, ?)"
            " WHERE volume = ? AND (path = ? OR substr(path, 1, ?) = ?)",
            (dst.rstrip("/"), len(src.rstrip("/")) + 1, volume, src, len(under), under),
        )

    def forget_volume(self, volume: str) -> None:
        self._db.run("DELETE FROM shortcut WHERE volume = ?", (volume,))

    def _has(self, kind: str, user: str, volume: str, path: str) -> bool:
        return (
            self._db.one(
                "SELECT 1 FROM shortcut WHERE kind = ? AND user = ? AND volume = ?"
                " AND path = ?",
                (kind, user, volume, path),
            )
            is not None
        )

    def _put(self, kind: str, user: str, volume: str, path: str, is_dir: bool) -> None:
        self._db.run(
            "INSERT INTO shortcut (kind, user, volume, path, is_dir, at)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (kind, user, volume, path)"
            " DO UPDATE SET is_dir = excluded.is_dir, at = excluded.at",
            (kind, user, volume, path, int(bool(is_dir)), time.time()),
        )


__all__ = [
    "KINDS",
    "PINNED",
    "PINNED_MAX",
    "RECENT",
    "RECENT_KEPT",
    "Shortcuts",
    "TooManyPins",
    "norm_path",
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
