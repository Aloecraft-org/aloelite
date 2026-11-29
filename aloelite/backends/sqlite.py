# ./aloelite/backends/sqlite.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
The SQLite backend: a volume store in one file (or in memory).

Everything here is what SQLite does its own way: the capability probe, the
connection pragmas, the schema era in `PRAGMA user_version`, the table-shape
migrations of files written by earlier eras, and `BEGIN IMMEDIATE`.

The sqlite binding itself is chosen in aloelite/_sqlite.py.
"""

from __future__ import annotations

import sys
from typing import Any, Mapping

from .._sqlite import sqlite3
from ..errors import Unsupported
from . import Backend

# ---------------------------------------------------------------------------
# surface
# ---------------------------------------------------------------------------

__all__ = ["MIN_SQLITE", "SqliteBackend"]

# The newest sqlite feature the schema/templates rely on is jsonb() (3.45);
# unixepoch('subsec') (3.42) has the nastier failure mode -- an unknown
# modifier returns NULL instead of raising, which flows through printf as
# zeros and through coalesce into NOT NULL violations. Probe BOTH capabilities
# at open, not the version string: version parsing lies (vendor backports),
# capabilities don't.
MIN_SQLITE = (3, 45)

# How long a writer waits for another connection's write, in milliseconds.
BUSY_TIMEOUT_MS = 5000


# Table-shape upgrades. Each entry takes a file FROM the era one below its
# key; a new era that changes a table adds its step here.
_MIGRATIONS = {
    2: lambda conn: _migrate_to_era2(conn),
    3: lambda conn: _migrate_to_era3(conn),
    4: lambda conn: _migrate_to_era4(conn),
    5: lambda conn: _migrate_to_era5(conn),
}


class SqliteBackend(Backend):
    name = "sqlite"
    schema_file = "schema.sql"
    Error = sqlite3.Error
    IntegrityError = sqlite3.IntegrityError

    def connect(self, db_ref: str, *, check_same_thread: bool = True) -> Any:
        # check_same_thread=False is for holders that serialize every call
        # through their own lock (manager direct sessions); the engine itself
        # adds no thread safety.
        # "sqlite://" + path is the spelled-out form of a bare path.
        path = db_ref.removeprefix("sqlite://")
        return sqlite3.connect(path, check_same_thread=check_same_thread)

    def check_capabilities(self, conn: Any) -> None:
        _check_sqlite_capabilities(conn)

    def configure(self, conn: Any) -> None:
        _configure(conn)

    def install_schema(self, conn: Any, script: str, era: int) -> None:
        _install_schema(conn, script, era)

    def execute(self, conn: Any, sql: str, params: Mapping[str, Any]) -> Any:
        return conn.execute(sql, params)

    def begin(self, conn: Any) -> None:
        # IMMEDIATE: every operation writes, so it takes the write lock as it
        # begins, where busy_timeout lets it wait for another connection's
        # write. A deferred BEGIN reads first and upgrades later, and SQLite
        # refuses that upgrade at once (SQLITE_BUSY) when another connection
        # committed in between: two daemons on one file then failed writes.
        conn.execute("BEGIN IMMEDIATE")

    def commit(self, conn: Any) -> None:
        conn.execute("COMMIT")

    def rollback(self, conn: Any) -> None:
        # SQLite ends the transaction itself on some failures: a full disk
        # or a page limit reached, an I/O error, out of memory. A ROLLBACK
        # then has nothing to end, and its "no transaction is active" would
        # be raised in place of the error that says what happened.
        if conn.in_transaction:
            conn.execute("ROLLBACK")

    def in_transaction(self, conn: Any) -> bool:
        return bool(conn.in_transaction)

    def compact(self, conn: Any) -> None:
        conn.execute("VACUUM")


# ---------------------------------------------------------------------------
# depth: connection pragmas
# ---------------------------------------------------------------------------


def _configure(conn: sqlite3.Connection) -> None:
    # row access by column name everywhere
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # Multi-connection model (mount is a row, not a connection): WAL lets
    # readers and the single writer coexist; busy_timeout makes a second
    # writer wait briefly rather than fail instantly.
    #
    # PROBE THE RESULT, do not trust an exception. `PRAGMA journal_mode`
    # RETURNS the resulting mode; a request it cannot honor comes back as
    # the unchanged mode with no error raised (':memory:' answers
    # 'memory'). The same silent-failure shape as unixepoch('subsec'), and
    # the reason the old try/except never fired on the case it named.
    #
    # WAL needs a shared-memory file (mmap MAP_SHARED). An aloelite FUSE
    # mount now serves that (tests/test_posix_surface.py runs sqlite in WAL
    # there, two processes), so nesting no longer forces the fallback --
    # but network filesystems still refuse it, so the fallback stays.
    # PERSIST avoids journal unlink churn.
    try:
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
    except sqlite3.OperationalError:
        mode = "refused"
    if str(mode).lower() not in ("wal", "memory"):
        conn.execute("PRAGMA journal_mode = PERSIST")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    # Transactions are opened by begin() alone; disable the driver's
    # implicit BEGIN-before-DML so autocommit is the default outside one.
    conn.isolation_level = None


# ---------------------------------------------------------------------------
# depth: migrations of files written by earlier schema eras
# ---------------------------------------------------------------------------

# ms epochs stay below 1e15 until the year 33658; ns epochs passed 1e18 in
# 2001. Any stored value under this bound is an unmigrated millisecond value,
# which is what makes the x1e6 rewrite safe to rerun after a crash.
_NS_BOUND = 10**15


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM pragma_table_info(?) WHERE name = ?", (table, column)
        ).fetchone()
        is not None
    )


def _migrate_to_era2(conn: sqlite3.Connection) -> None:
    """Era 1 -> 2. Additive columns (guarded per-column so a crashed run can
    rerun), the ms->ns value rewrite (guarded by _NS_BOUND), and the drop of
    the era-1 PI-1 partial unique index (its narrowed replacement is the
    edge_guard_single_parent trigger pair, rebuilt with the derived objects)."""
    for table, column, decl in [
        ("node", "uid", "INTEGER"),
        ("node", "gid", "INTEGER"),
        ("node", "mode", "INTEGER"),
        ("node", "atime", "INTEGER"),
        ("node", "ctime", "INTEGER"),
        ("edge", "name", "TEXT"),
        ("mount", "access", "TEXT NOT NULL DEFAULT 'rw'"),
        ("mount", "principal", "TEXT"),
    ]:
        if not _column_exists(conn, table, column):
            conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {decl}')
    for table, column in [
        ("node", "created_at"),
        ("node", "modified_at"),
        ("volume", "created_at"),
        ("mount", "created_at"),
        ("mount", "expires_at"),
        ("lock", "created_at"),
        ("lock", "expires_at"),
    ]:
        conn.execute(
            f'UPDATE "{table}" SET "{column}" = "{column}" * 1000000 '
            f'WHERE "{column}" IS NOT NULL AND "{column}" < {_NS_BOUND} '
            f'AND "{column}" > 0'
        )
    conn.execute("DROP INDEX IF EXISTS edge_active_placement")


def _migrate_to_era3(conn: sqlite3.Connection) -> None:
    """Era 2 -> 3. Materialise edge.name for every placement that inherited it.

    In era 2 a null edge.name meant "use the node's name", so every lookup had
    to match on coalesce(edge.name, node.name) -- a predicate across two
    tables, which no index can serve. Era 3 makes the column always hold the
    placement's name, which is what lets edge_from_name turn a child lookup
    into a seek.

    Idempotent by its own WHERE: a crashed run reruns harmlessly, and rows
    that already carry an override are not touched. A row whose node has
    vanished would be unreachable by path either way; the coalesce keeps it
    non-null so the era-3 guard holds.
    """
    conn.execute(
        "UPDATE edge SET name = coalesce("
        "  (SELECT n.name FROM node n WHERE n.node_id = edge.to_id), edge.to_id"
        ") WHERE name IS NULL"
    )


def _migrate_to_era4(conn: sqlite3.Connection) -> None:
    """Era 3 -> 4. Additive columns, each guarded so a crashed run reruns.
    Existing volumes take the column defaults: no default retention (as
    before), and retention_on_delete = 1, so the next prune keeps a deleted
    entry's latest version and drops the history beneath it. Existing mounts
    have no recorded holder, so only their lease can end them, as before."""
    for table, column, decl in [
        (
            "volume",
            "retention_keep",
            "INTEGER CHECK (retention_keep IS NULL OR retention_keep >= 1)",
        ),
        (
            "volume",
            "retention_on_delete",
            "INTEGER NOT NULL DEFAULT 1 CHECK (retention_on_delete >= -1)",
        ),
        ("mount", "holder", "TEXT"),
    ]:
        if not _column_exists(conn, table, column):
            conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {decl}')


def _migrate_to_era5(conn: sqlite3.Connection) -> None:
    """Era 4 -> 5. Earlier eras wrote a full manifest per version, which a
    delta reader resolves unchanged, so no manifest row is rewritten. What is
    missing is the record of which versions exist and how long each is:

    1. Rows above the committed pointer go. They are abandoned writes that
       only a prune would have collected, and they sit at the very numbers
       the next commits will take.
    2. content_commit is created and filled: one row per version that has
       manifest rows (its chunk count, and the sum of its chunk lengths as
       its size), then the committed version of every entry from the content
       row itself, which also covers a committed version with no chunks.

    Reruns harmlessly after a crash: the delete is idempotent and the fill is
    INSERT OR IGNORE over manifests that are still full."""
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'content_version'"
        ).fetchone()
        is None
    ):
        return  # a file from before chunked content: nothing to record
    conn.execute(
        "DELETE FROM content_version WHERE version > coalesce("
        "  (SELECT c.version FROM content c"
        "   WHERE c.node_id = content_version.content_id), 0)"
    )
    conn.execute(_CONTENT_COMMIT_DDL)
    conn.execute(
        "INSERT OR IGNORE INTO content_commit (content_id, version, size, chunks) "
        "SELECT cv.content_id, cv.version, coalesce(sum(cc.length), 0), count(*) "
        "FROM content_version cv "
        "LEFT JOIN content_chunk cc ON cc.chunk_hash = cv.chunk_hash "
        "GROUP BY cv.content_id, cv.version"
    )
    conn.execute(
        "INSERT OR REPLACE INTO content_commit (content_id, version, size, chunks) "
        "SELECT c.node_id, c.version, c.size, "
        "  (SELECT count(*) FROM content_version cv "
        "   WHERE cv.content_id = c.node_id AND cv.version = c.version) "
        "FROM content c WHERE c.version > 0"
    )


# The era-5 migration fills this table before the schema script runs, so it
# has to create it. Must stay the same shape as content_commit in schema.sql
# (tests/test_schema_era.py compares a migrated file against a fresh one).
_CONTENT_COMMIT_DDL = """
CREATE TABLE IF NOT EXISTS content_commit (
  content_id TEXT    NOT NULL REFERENCES node (node_id) ON DELETE CASCADE,
  version    INTEGER NOT NULL,
  size       INTEGER NOT NULL,
  chunks     INTEGER NOT NULL,
  PRIMARY KEY (content_id, version)
) STRICT
"""

# ---------------------------------------------------------------------------
# depth: installing the schema under the era gate
# ---------------------------------------------------------------------------


def _schema_statements(script: str) -> list[str]:
    """The schema script as single statements, so it can run inside one
    transaction: executescript() commits whatever transaction is open first.
    A trigger body's inner semicolons do not end its statement."""
    statements, pending = [], ""
    for line in script.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            statements.append(pending)
            pending = ""
    if pending.strip():
        statements.append(pending)
    return statements


def _install_schema(conn: sqlite3.Connection, script: str, current: int) -> None:
    """Gate on the file's schema era, migrate it, install the schema, stamp.

    All of it under one write lock (BEGIN IMMEDIATE), with the era read again
    once the lock is held: two first opens of a new file (two daemons
    started together) then install the schema once, in turn. Without the
    lock the second open saw some tables of the first's half-run script and
    migrated a file that had none of the rest ("no such table: edge"). The
    stamp is written last, inside the same transaction, so a file stamped at
    the current era is a complete one. The script still runs on every open (it
    replaces derived objects, see schema.sql), so every open writes, as it
    always has.
    """
    era = conn.execute("PRAGMA user_version").fetchone()[0]
    if era > current:
        raise Unsupported(
            f"file was written by a newer aloelite (schema era {era}; "
            f"this build understands {current}). Upgrade aloelite "
            f"to open it."
        )
    conn.execute("BEGIN IMMEDIATE")
    try:
        era = conn.execute("PRAGMA user_version").fetchone()[0]
        fresh = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' LIMIT 1"
            ).fetchone()
            is None
        )
        if era < current:
            # Table-shape migrations first (new columns, value rewrites),
            # oldest era to newest, so the derived objects rebuilt below
            # can reference the new columns. Each step is idempotent; the
            # stamp at the end is what marks the whole upgrade done. A
            # fresh file has no tables to migrate -- the schema script below
            # creates them era-current.
            if not fresh:
                for target in range(max(era + 1, 2), current + 1):
                    step = _MIGRATIONS.get(target)
                    if step is not None:
                        step(conn)
            # Derived objects belong to the installed version, not to the
            # file's creation era: drop every view and trigger so
            # the schema script below re-creates them from the CURRENT schema.
            # They hold no data, so this is always safe; tables keep
            # IF NOT EXISTS and are never dropped here.
            derived = conn.execute(
                "SELECT type, name FROM sqlite_master WHERE type IN ('trigger', 'view')"
            ).fetchall()
            for typ, name in derived:
                if typ == "trigger":
                    conn.execute(f'DROP TRIGGER IF EXISTS "{name}"')
            for typ, name in derived:
                if typ == "view":
                    conn.execute(f'DROP VIEW IF EXISTS "{name}"')
        for statement in _schema_statements(script):
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version = {current}")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


# ---------------------------------------------------------------------------
# depth: the capability probe
# ---------------------------------------------------------------------------


def _check_sqlite_capabilities(conn: sqlite3.Connection) -> None:
    """Refuse a too-old sqlite AT OPEN with an actionable message, instead of
    letting it surface later as a NOT NULL IntegrityError, a wrong-answer NULL
    timestamp, or -- through FUSE -- a bare EIO with the traceback invisible."""
    try:
        conn.execute("SELECT jsonb(1)")
        subsec_ok = conn.execute("SELECT unixepoch('subsec') IS NOT NULL").fetchone()[0]
    except sqlite3.OperationalError:
        subsec_ok = False
    if not subsec_ok:
        floor = ".".join(map(str, MIN_SQLITE))
        # The rescue differs by platform, and naming the wrong one wastes the
        # reader's time in the worst way: `bundled-sqlite` resolves to
        # pysqlite3-binary, which publishes manylinux wheels ONLY (the marker
        # in pyproject says platform_system == 'Linux'). On Windows that extra
        # installs nothing at all, so telling a Windows user to run it sends
        # them round the same loop with no change and no error.
        if sys.platform == "win32":
            fixes = (
                "Fixes: install a CPython whose bundled sqlite3.dll is >= "
                f'{floor} (check with: python -c "import sqlite3; '
                'print(sqlite3.sqlite_version)"), or replace the sqlite3.dll in '
                "your Python installation's DLLs directory with a current one "
                "from sqlite.org. The 'bundled-sqlite' extra is Linux-only and "
                "will not help here."
            )
        else:
            fixes = (
                "Fixes: pip install 'aloelite[bundled-sqlite]', or provide "
                f"libsqlite3 >= {floor}."
            )
        raise Unsupported(
            f"host sqlite {sqlite3.sqlite_version} is too old for aloelite "
            f"(needs jsonb + unixepoch subsec, sqlite >= {floor}). {fixes}"
        )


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
