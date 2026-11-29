# ./manager/statedb.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
manager.statedb — the drive manager's own database.

Users, their sessions, the event history and each person's pinned and recent
items live here, in one SQLite file beside volumes.json.
Never inside a drive: signing in, or looking at a drive, must not change the
drive, and a drive that is copied elsewhere must not carry this host's
accounts with it.

Entry points:
  open_state(path)          a StateDb on that file (":memory:" for tests)
  StateDb.run(sql, params)  one statement, committed; returns the cursor
  StateDb.all(sql, params)  every row, as sqlite3.Row
  StateDb.one(sql, params)  the first row, or None
  StateDb.close()

Configurable values:
  STATE_NAME   the file's name under the data root
  SCHEMA       every table, by owner; created when missing

Fan-out: SCHEMA. A module that keeps state here adds its tables to it.
"""

from __future__ import annotations

import os
import threading

from aloelite._sqlite import sqlite3

STATE_NAME = "drive-manager.db"

SCHEMA: dict[str, str] = {
    # manager/users.py
    "users": """
        CREATE TABLE IF NOT EXISTS user (
          name          TEXT PRIMARY KEY,   -- normalised (lower case)
          password_hash TEXT NOT NULL,
          admin         INTEGER NOT NULL DEFAULT 0,
          created_at    REAL NOT NULL,
          created_by    TEXT
        ) STRICT;
        CREATE TABLE IF NOT EXISTS session (
          token_hash TEXT PRIMARY KEY,      -- sha256 of the cookie's value
          user       TEXT NOT NULL,
          builtin    INTEGER NOT NULL DEFAULT 0,  -- the config file's admin
          created_at REAL NOT NULL,
          expires_at REAL NOT NULL
        ) STRICT;
        CREATE INDEX IF NOT EXISTS session_user ON session (user);
    """,
    # manager/events.py
    "events": """
        CREATE TABLE IF NOT EXISTS event (
          id          INTEGER PRIMARY KEY AUTOINCREMENT,
          at          REAL NOT NULL,        -- unix seconds
          kind        TEXT NOT NULL,        -- a key of events.KINDS
          user        TEXT,                 -- who did it; NULL with sign-in off
          volume      TEXT,                 -- the manager's volume id
          volume_name TEXT,                 -- as it was named then
          drive       TEXT,                 -- the manager's filesystem id
          drive_name  TEXT,
          subject     TEXT,                 -- what else: a username, a path
          detail      TEXT                  -- JSON, per kind
        ) STRICT;
        CREATE INDEX IF NOT EXISTS event_volume ON event (volume, id);
        CREATE INDEX IF NOT EXISTS event_kind ON event (kind, id);
    """,
    # manager/shortcuts.py
    "shortcuts": """
        CREATE TABLE IF NOT EXISTS shortcut (
          kind   TEXT NOT NULL,             -- a name in shortcuts.KINDS
          user   TEXT NOT NULL,             -- '' while sign-in is off
          volume TEXT NOT NULL,             -- the manager's volume id
          path   TEXT NOT NULL,             -- inside the volume, from /
          is_dir INTEGER NOT NULL,
          at     REAL NOT NULL,             -- unix seconds: pinned, or opened
          PRIMARY KEY (kind, user, volume, path)
        ) STRICT;
        CREATE INDEX IF NOT EXISTS shortcut_volume ON shortcut (volume);
    """,
}


def state_path(root: str) -> str:
    return os.path.join(root, STATE_NAME)


class StateDb:
    """One connection, shared by every request thread behind one lock. The
    statements here are single-row reads and writes, so serialising them
    costs nothing that matters and avoids a connection per thread."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._con = sqlite3.connect(path, check_same_thread=False, timeout=5.0)
        self._con.row_factory = sqlite3.Row
        with self._lock:
            if path != ":memory:":
                self._con.execute("PRAGMA journal_mode=WAL")
            for ddl in SCHEMA.values():
                self._con.executescript(ddl)
            self._con.commit()

    def run(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._con.execute(sql, params)
            self._con.commit()
            return cur

    def all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._con.execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._con.execute(sql, params).fetchone()

    def close(self) -> None:
        with self._lock:
            self._con.close()


def open_state(path: str) -> StateDb:
    return StateDb(path)


__all__ = ["SCHEMA", "STATE_NAME", "StateDb", "open_state", "state_path"]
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
