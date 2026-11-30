# ./aloelite/backends/postgres.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
The PostgreSQL backend: a volume store in a PostgreSQL schema.

    Aloelite("postgresql://user@host/database")

The store is the tables of sql/schema.postgres.sql in the connection's
search_path, so one database can hold several stores, one per schema
("...?options=-csearch_path%3Dname").

Writers take turns. A transaction holds one advisory lock for the whole
store, which is what SQLite's single writer gives the engine and what every
operation was written against. Readers never wait for it.

Needs the `postgres` extra (psycopg 3).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping

from ..errors import Unsupported
from . import Backend

try:
    import psycopg
    from psycopg.pq import TransactionStatus
    from psycopg.types.string import StrDumper
except ImportError as exc:  # the driver is an optional dependency
    raise Unsupported(
        "a postgresql:// store needs the PostgreSQL driver: "
        "pip install 'aloelite[postgres]'"
    ) from exc

# ---------------------------------------------------------------------------
# surface
# ---------------------------------------------------------------------------

__all__ = ["MIN_POSTGRES", "PostgresBackend", "Row"]

# CREATE OR REPLACE TRIGGER, which the schema script relies on, arrived in 14.
MIN_POSTGRES = 14

# How long a writer waits for another connection's write, in milliseconds.
# The same wait as the SQLite backend's busy_timeout.
LOCK_TIMEOUT_MS = 5000

# First key of the store's advisory lock; the second is a hash of the schema
# name, so two stores in one database do not wait on each other. Any fixed
# number works, as long as every aloelite uses the same one.
LOCK_CLASS = 0x0A10E117

# Where the schema era and the schema script's hash are kept (SQLite keeps
# its era in PRAGMA user_version).
META_TABLE = "aloelite_meta"

# Table-shape upgrades, as in the SQLite backend: each entry takes a store
# FROM the era one below its key. PostgreSQL stores begin at era 5, so there
# is none yet; a new era that changes a table adds its step here.
_MIGRATIONS: dict[int, Any] = {}


class PostgresBackend(Backend):
    name = "postgres"
    schema_file = "schema.postgres.sql"
    Error = psycopg.Error
    IntegrityError = psycopg.IntegrityError

    def connect(self, db_ref: str, *, check_same_thread: bool = True) -> Any:
        # check_same_thread is SQLite's; a psycopg connection serializes its
        # own use across threads.
        conn = psycopg.connect(db_ref, autocommit=True, row_factory=_row_factory)
        # A str is sent as text, not as an untyped literal: "$1 IS NULL" then
        # has a type to resolve to. Every text value the engine binds meets a
        # text column or an explicit CAST.
        conn.adapters.register_dumper(str, StrDumper)
        return conn

    def check_capabilities(self, conn: Any) -> None:
        version = conn.info.server_version // 10000
        if version < MIN_POSTGRES:
            raise Unsupported(
                f"PostgreSQL {version} is too old for aloelite "
                f"(needs PostgreSQL >= {MIN_POSTGRES})."
            )

    def configure(self, conn: Any) -> None:
        conn.execute(f"SET lock_timeout = {LOCK_TIMEOUT_MS}")

    def install_schema(self, conn: Any, script: str, era: int) -> None:
        _install_schema(self, conn, script, era)

    def execute(self, conn: Any, sql: str, params: Mapping[str, Any]) -> Any:
        absent = frozenset(name for name, value in params.items() if value is None)
        query, names = _binds(sql, absent)
        return conn.execute(query, {name: params[name] for name in names})

    def begin(self, conn: Any) -> None:
        conn.execute("BEGIN")
        try:
            conn.execute(
                "SELECT pg_advisory_xact_lock(%s, hashtext(current_schema()))",
                (LOCK_CLASS,),
            )
        except BaseException:
            self.rollback(conn)
            raise

    def commit(self, conn: Any) -> None:
        conn.execute("COMMIT")

    def rollback(self, conn: Any) -> None:
        if self.in_transaction(conn):
            conn.execute("ROLLBACK")

    def in_transaction(self, conn: Any) -> bool:
        return conn.info.transaction_status != TransactionStatus.IDLE

    def compact(self, conn: Any) -> None:
        conn.execute("VACUUM")


class Row(tuple):
    """A result row that answers `row[0]`, `row["column"]` and `.keys()`,
    as sqlite3.Row does. PostgreSQL folds an unquoted column name to lower
    case, so a name is looked up as written and then folded."""

    __slots__ = ()
    _index: dict[str, int] = {}

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            index = self._index.get(key)
            if index is None:
                index = self._index[key.lower()]
            return tuple.__getitem__(self, index)
        return tuple.__getitem__(self, key)

    def keys(self) -> list[str]:
        return list(self._index)


# ---------------------------------------------------------------------------
# depth: rows
# ---------------------------------------------------------------------------


def _row_factory(cursor: Any) -> Any:
    """psycopg calls this once per result set and the maker once per row."""
    columns = cursor.description or ()
    row_type = type(
        "Row",
        (Row,),
        {"__slots__": (), "_index": {c.name: i for i, c in enumerate(columns)}},
    )
    return row_type


# ---------------------------------------------------------------------------
# depth: named binds (":name") to psycopg's ("%(name)s")
# ---------------------------------------------------------------------------

# A quoted string, a quoted identifier, a line comment, a cast ("::"), a bind,
# or a percent sign. Only the last two are rewritten; the others are matched
# so that a colon inside them is left alone.
_TOKEN = re.compile(
    r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|--[^\n]*|::|:([A-Za-z_][A-Za-z0-9_]*)|%"""
)
_BINDS: dict[tuple[str, frozenset[str]], tuple[str, tuple[str, ...]]] = {}


def _binds(sql: str, absent: frozenset[str]) -> tuple[str, tuple[str, ...]]:
    """The statement in psycopg's bind style, and the names it binds.

    Two things SQLite's binding does that the PostgreSQL protocol does not:
    a value the statement never names is ignored (so only the names found
    are passed on), and a NULL needs no type. A parameter sent as NULL has
    none, and "$1 IS NULL" then cannot be planned, so a bind whose value is
    None is written into the statement as the literal NULL instead."""
    key = (sql, absent)
    out = _BINDS.get(key)
    if out is None:
        names: list[str] = []

        def swap(found: re.Match[str]) -> str:
            name = found.group(1)
            if name is None:
                return "%%" if found.group(0) == "%" else found.group(0)
            if name in absent:
                return "NULL"
            if name not in names:
                names.append(name)
            return f"%({name})s"

        out = _BINDS[key] = (_TOKEN.sub(swap, sql), tuple(names))
    return out


# ---------------------------------------------------------------------------
# depth: installing the schema under the era gate
# ---------------------------------------------------------------------------


def _install_schema(
    backend: PostgresBackend, conn: Any, script: str, current: int
) -> None:
    """Gate on the store's schema era, migrate, install the schema, stamp.

    One transaction under the store's write lock, so two first opens of a
    new store install it once, in turn. Unlike the SQLite backend this does
    not run the script on every open: a store stamped with the current era
    and this script's hash is left untouched, and an open then writes
    nothing. A script that changed within an era (a view rewritten) has
    another hash and is run again."""
    digest = hashlib.sha256(script.encode()).hexdigest()
    backend.begin(conn)
    try:
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS {META_TABLE} "
            '(key text COLLATE "C" PRIMARY KEY, value text NOT NULL)'
        )
        meta = dict(conn.execute(f"SELECT key, value FROM {META_TABLE}").fetchall())
        fresh = "schema_era" not in meta
        era = int(meta.get("schema_era", 0))
        if era > current:
            raise Unsupported(
                f"store was written by a newer aloelite (schema era {era}; "
                f"this build understands {current}). Upgrade aloelite "
                f"to open it."
            )
        if fresh or era < current or meta.get("schema_hash") != digest:
            if not fresh:
                for target in range(era + 1, current + 1):
                    step = _MIGRATIONS.get(target)
                    if step is not None:
                        step(conn)
            conn.execute(script.encode())
            for key, value in (("schema_era", str(current)), ("schema_hash", digest)):
                conn.execute(
                    f"INSERT INTO {META_TABLE} (key, value) VALUES (%s, %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )
    except BaseException:
        backend.rollback(conn)
        raise
    backend.commit(conn)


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
