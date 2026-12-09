# License: Apache-2.0 (disclaimer at bottom of file)
"""
The MariaDB backend: a volume store in a MariaDB database.

    Aloelite("mariadb://user:password@host/database")

The store is the tables of sql/schema.mariadb.sql in that database: one
store per database. A server on a unix socket is named in the query
("mariadb://user@/database?unix_socket=/run/mysqld/mysqld.sock"), and a CA
file to verify the server against as "?ssl_ca=/path/ca.pem".

Writers take turns. A transaction holds one named lock for the whole store,
which is what SQLite's single writer gives the engine and what every
operation was written against. Readers never wait for it.

MySQL is not MariaDB: the schema relies on statements MySQL does not have,
and a MySQL server is refused.

Needs the `mariadb` extra (PyMySQL).
"""

from __future__ import annotations

import hashlib
import re
import threading
from typing import Any, Mapping
from urllib.parse import parse_qs, unquote, urlsplit

from ..errors import Unsupported
from . import Backend, row_type

try:
    import pymysql
    from pymysql.constants import CLIENT, FIELD_TYPE, SERVER_STATUS
    from pymysql.converters import conversions
except ImportError as exc:  # the driver is an optional dependency
    raise Unsupported(
        "a mariadb:// store needs the MariaDB driver: pip install 'aloelite[mariadb]'"
    ) from exc

# ---------------------------------------------------------------------------
# surface
# ---------------------------------------------------------------------------

__all__ = ["MIN_MARIADB", "MariadbBackend"]

# The oldest long-term release the test suite is run against.
MIN_MARIADB = (10, 6)

# How long a writer waits for another connection's write, in seconds. The
# same wait as the SQLite backend's busy_timeout.
LOCK_TIMEOUT_S = 5

# The store's write lock, a server-wide name: one per database, so two
# stores on one server do not wait on each other.
LOCK_NAME = "CONCAT('aloelite:', MD5(DATABASE()))"

# Where the schema era and the schema script's hash are kept (SQLite keeps
# its era in PRAGMA user_version).
META_TABLE = "aloelite_meta"

# What the engine's statements assume of a session. PIPES_AS_CONCAT: "||"
# joins strings. NO_BACKSLASH_ESCAPES: a backslash in a string is a
# backslash. STRICT_ALL_TABLES: a value that does not fit is an error, not a
# value cut short.
SQL_MODE = (
    "STRICT_ALL_TABLES,PIPES_AS_CONCAT,NO_BACKSLASH_ESCAPES,NO_ENGINE_SUBSTITUTION"
)

# Byte order, case matters, a trailing space matters: SQLite's BINARY. Set
# for the connection as well as the columns, so that two bound values compare
# the way a value and a column do.
COLLATION = "utf8mb4_nopad_bin"

# Table names in the statements that are reserved words here. The templates
# and the tests write them bare; `execute` quotes them.
RESERVED = ("lock",)

# Server errors that are an integrity violation and that the driver files
# elsewhere: a SIGNAL from a guard trigger, and a failed CHECK.
INTEGRITY_ERRNOS = (1644, 4025)

# Every table of the store, for `compact`.
TABLES = (
    "node",
    "content",
    "content_chunk",
    "content_version",
    "content_commit",
    "volume",
    "edge",
    "mount",
    "`lock`",
    "xattr",
    "volume_key",
    "key_event",
)

# Table-shape upgrades, as in the SQLite backend: each entry takes a store
# FROM the era one below its key. MariaDB stores begin at era 5, so there is
# none yet; a new era that changes a table adds its step here.
_MIGRATIONS: dict[int, Any] = {}


class MariadbBackend(Backend):
    name = "mariadb"
    schema_file = "schema.mariadb.sql"
    Error = pymysql.Error
    IntegrityError = pymysql.IntegrityError

    def __init__(self) -> None:
        self._locked = False  # this connection holds the store's write lock

    def connect(self, db_ref: str, *, check_same_thread: bool = True) -> Any:
        # check_same_thread is SQLite's; _Connection serializes its own use.
        return _Connection(**_connect_args(db_ref))

    def check_capabilities(self, conn: Any) -> None:
        version = conn.execute("SELECT VERSION()").fetchone()[0]
        found = re.search(r"(\d+)\.(\d+)\.\d+-MariaDB", version)
        if found is None:
            raise Unsupported(
                f"{version!r} is not a MariaDB server; aloelite's mariadb:// "
                f"store needs MariaDB >= {_dotted(MIN_MARIADB)} "
                f"(MySQL is not supported)."
            )
        if (int(found.group(1)), int(found.group(2))) < MIN_MARIADB:
            raise Unsupported(
                f"MariaDB {found.group(1)}.{found.group(2)} is too old for aloelite "
                f"(needs MariaDB >= {_dotted(MIN_MARIADB)})."
            )

    def configure(self, conn: Any) -> None:
        conn.execute(f"SET NAMES utf8mb4 COLLATE {COLLATION}")
        conn.execute(f"SET SESSION sql_mode = '{SQL_MODE}'")
        # What PostgreSQL does by default: a statement sees what was
        # committed before it. The store's write lock orders the writers.
        conn.execute("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")

    def install_schema(self, conn: Any, script: str, era: int) -> None:
        _install_schema(self, conn, script, era)

    def execute(self, conn: Any, sql: str, params: Mapping[str, Any]) -> Any:
        query, names = _binds(sql)
        try:
            return conn.execute(query, {name: params[name] for name in names})
        except pymysql.OperationalError as exc:
            if exc.args and exc.args[0] in INTEGRITY_ERRNOS:
                raise pymysql.IntegrityError(*exc.args) from exc
            raise

    def begin(self, conn: Any) -> None:
        self._lock(conn)
        try:
            conn.execute("START TRANSACTION")
        except BaseException:
            self._unlock(conn)
            raise

    def commit(self, conn: Any) -> None:
        try:
            conn.execute("COMMIT")
        finally:
            self._unlock(conn)

    def rollback(self, conn: Any) -> None:
        try:
            if self.in_transaction(conn):
                conn.execute("ROLLBACK")
        finally:
            self._unlock(conn)

    def in_transaction(self, conn: Any) -> bool:
        return bool(conn.server_status & SERVER_STATUS.SERVER_STATUS_IN_TRANS)

    def compact(self, conn: Any) -> None:
        conn.execute(f"OPTIMIZE TABLE {', '.join(TABLES)}")

    # depth: the store's write lock. A named lock belongs to the session,
    # not to the transaction, so it is released by hand; the server releases
    # it when a connection is lost.

    def _lock(self, conn: Any) -> None:
        got = conn.execute(f"SELECT GET_LOCK({LOCK_NAME}, {LOCK_TIMEOUT_S})").fetchone()
        if got[0] != 1:
            raise pymysql.OperationalError(
                1205, "aloelite: another writer held the store's lock too long"
            )
        self._locked = True

    def _unlock(self, conn: Any) -> None:
        if self._locked:
            self._locked = False
            try:
                conn.execute(f"SELECT RELEASE_LOCK({LOCK_NAME})")
            except pymysql.Error:
                pass  # the connection is gone, and its locks with it


# ---------------------------------------------------------------------------
# depth: the connection. PyMySQL's has no execute() of its own, hands back
# plain tuples and is not safe to share between threads.
# ---------------------------------------------------------------------------


class _Cursor(pymysql.cursors.Cursor):
    def _do_get_result(self) -> None:
        super()._do_get_result()
        if self._rows:
            make = row_type([column[0] for column in self.description])
            self._rows = [make(row) for row in self._rows]


class _Connection(pymysql.connections.Connection):
    def __init__(self, **kwargs: Any) -> None:
        self._turn = threading.RLock()
        super().__init__(**kwargs)

    def execute(self, sql: str, params: Any = None) -> Any:
        """Run one statement; the cursor returned holds every row already."""
        with self._turn:
            cursor = self.cursor()
            cursor.execute(sql, params)
            return cursor


def _integral(text: str) -> Any:
    """sum() over bigint is a DECIMAL here; the engine expects the int
    SQLite and PostgreSQL give."""
    return int(text) if "." not in text else float(text)


_CONVERSIONS = {
    **conversions,
    FIELD_TYPE.DECIMAL: _integral,
    FIELD_TYPE.NEWDECIMAL: _integral,
}


def _connect_args(db_ref: str) -> dict[str, Any]:
    url = urlsplit(db_ref)
    query = {key: values[-1] for key, values in parse_qs(url.query).items()}
    database = unquote(url.path.lstrip("/"))
    if not database:
        raise ValueError(
            "a mariadb:// reference names a database: mariadb://user@host/database"
        )
    args: dict[str, Any] = {
        "database": database,
        "user": unquote(url.username) if url.username else None,
        "password": unquote(url.password) if url.password else "",
        "charset": "utf8mb4",
        "autocommit": True,
        "binary_prefix": True,  # a blob is sent as bytes, not as text
        # rowcount is the rows a statement matched, as SQLite and PostgreSQL
        # count, not only the rows whose values changed.
        "client_flag": CLIENT.FOUND_ROWS,
        "cursorclass": _Cursor,
        "conv": _CONVERSIONS,
    }
    if "unix_socket" in query:
        args["unix_socket"] = query["unix_socket"]
    else:
        args["host"] = url.hostname or "localhost"
        if url.port:
            args["port"] = url.port
    if "ssl_ca" in query:
        args["ssl_ca"] = query["ssl_ca"]
    return args


def _dotted(version: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in version)


# ---------------------------------------------------------------------------
# depth: named binds (":name") to PyMySQL's ("%(name)s"), and reserved names
# ---------------------------------------------------------------------------

# A quoted string, a quoted identifier (two styles), a line comment, a bind,
# a percent sign, or a word. A bind, a percent sign and a reserved word are
# rewritten; the others are matched so that what is inside them is left alone.
_TOKEN = re.compile(
    r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|`[^`]*`|--[^\n]*"""
    r"""|:([A-Za-z_][A-Za-z0-9_]*)|%|[A-Za-z_][A-Za-z0-9_.]*"""
)
_BINDS: dict[str, tuple[str, tuple[str, ...]]] = {}


def _binds(sql: str) -> tuple[str, tuple[str, ...]]:
    """The statement in PyMySQL's bind style, and the names it binds. Only
    the names found are passed on: SQLite ignores a value the statement never
    names, and the engine relies on it."""
    out = _BINDS.get(sql)
    if out is None:
        names: list[str] = []

        def swap(found: re.Match[str]) -> str:
            text = found.group(0)
            name = found.group(1)
            if name is not None:
                if name not in names:
                    names.append(name)
                return f"%({name})s"
            if text == "%":
                return "%%"
            return f"`{text}`" if text.lower() in RESERVED else text

        out = _BINDS[sql] = (_TOKEN.sub(swap, sql), tuple(names))
    return out


# ---------------------------------------------------------------------------
# depth: installing the schema under the era gate
# ---------------------------------------------------------------------------

_DELIMITER = re.compile(r"^DELIMITER\s+(\S+)\s*$")


def _statements(script: str) -> list[str]:
    """The script's statements. It is written for the `mariadb` client, whose
    DELIMITER lines say where a trigger's body ends; a server takes one
    statement at a time and knows no DELIMITER."""
    out: list[str] = []
    delimiter = ";"
    pending: list[str] = []
    for line in script.splitlines():
        found = _DELIMITER.match(line)
        if found:
            delimiter = found.group(1)
            continue
        if line.lstrip().startswith("--"):
            continue
        code = line.split(" -- ")[0].rstrip()
        if code.endswith(delimiter):
            pending.append(code[: -len(delimiter)])
            statement = "\n".join(pending).strip()
            if statement:
                out.append(statement)
            pending = []
        else:
            pending.append(code)
    return out


def _stamp(conn: Any) -> dict[str, str]:
    try:
        rows = conn.execute(f"SELECT `key`, value FROM {META_TABLE}").fetchall()
    except pymysql.ProgrammingError as exc:
        if exc.args[0] != 1146:  # no such table: a new store
            raise
        return {}
    return {row[0]: row[1] for row in rows}


def _install_schema(
    backend: MariadbBackend, conn: Any, script: str, current: int
) -> None:
    """Gate on the store's schema era, migrate, install the schema, stamp.

    A store stamped with the current era and this script's hash is left
    untouched: an open then reads one row pair and takes no lock. Otherwise
    the script runs under the store's write lock, so two first opens of a new
    store install it in turn. MariaDB commits at each DDL statement, so this
    is not one transaction: the stamp is written last, and an install that
    stopped half way is run again, whole, by the next open."""
    digest = hashlib.sha256(script.encode()).hexdigest()

    def state() -> tuple[bool, int]:
        meta = _stamp(conn)
        era = int(meta.get("schema_era", 0))
        if era > current:
            raise Unsupported(
                f"store was written by a newer aloelite (schema era {era}; "
                f"this build understands {current}). Upgrade aloelite "
                f"to open it."
            )
        return era == current and meta.get("schema_hash") == digest, era

    if state()[0]:
        return
    backend._lock(conn)
    try:
        done, era = state()  # another opener may have installed it meanwhile
        if done:
            return
        if era:
            for target in range(era + 1, current + 1):
                step = _MIGRATIONS.get(target)
                if step is not None:
                    step(conn)
        for statement in _statements(script):
            conn.execute(statement)
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS {META_TABLE} "
            f"(`key` varchar(64) PRIMARY KEY, value text NOT NULL) "
            f"ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = {COLLATION}"
        )
        for key, value in (("schema_era", str(current)), ("schema_hash", digest)):
            conn.execute(
                f"INSERT INTO {META_TABLE} (`key`, value) VALUES (%s, %s) "
                "ON DUPLICATE KEY UPDATE value = VALUES(value)",
                (key, value),
            )
    finally:
        backend._unlock(conn)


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
