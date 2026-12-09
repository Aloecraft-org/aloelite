# License: Apache-2.0 (disclaimer at bottom of file)
"""
The SQL Server backend: a volume store in a SQL Server or Azure SQL database.

    Aloelite("mssql://user:password@host/database")

The store is the tables of sql/schema.mssql.sql in that database, in the
user's default schema: one store per database. A port follows the host
("host:1433"). The connection is encrypted when the reference names what to
verify the server against: a CA file ("?ssl_ca=/path/ca.pem"), or the host's
own trusted authorities ("?ssl_ca=system"), which is what Azure SQL takes.

Writers take turns. A transaction holds one application lock for the whole
store, which is what SQLite's single writer gives the engine and what every
operation was written against. Readers do not wait for it; they wait for a
writer's rows only in a database whose READ_COMMITTED_SNAPSHOT is off, which
a new store's first open tries to turn on.

Needs the `mssql` extra (python-tds).
"""

from __future__ import annotations

import hashlib
import os
import re
import ssl
import threading
from typing import Any, Mapping
from urllib.parse import parse_qs, unquote, urlsplit

from ..errors import Unsupported
from . import Backend, row_type

try:
    import pytds
except ImportError as exc:  # the driver is an optional dependency
    raise Unsupported(
        "a mssql:// store needs the SQL Server driver: pip install 'aloelite[mssql]'"
    ) from exc

# ---------------------------------------------------------------------------
# surface
# ---------------------------------------------------------------------------

__all__ = ["MIN_MSSQL", "MssqlBackend"]

# SQL Server 2025: the first with "||", which every statement that joins
# strings uses. Azure SQL Database reports version 12 and is always current.
MIN_MSSQL = 17

# The engine edition Azure SQL Database and Managed Instance report.
AZURE_EDITIONS = (5, 8)

# What "?ssl_ca=" says to verify the server against the certificate
# authorities this host trusts, which is how an Azure SQL server is verified.
SYSTEM_CA = "system"

# How long a writer waits for another connection's write, in milliseconds.
# The same wait as the SQLite backend's busy_timeout.
LOCK_TIMEOUT_MS = 5000

# The store's write lock: an application lock, which is the database's own.
LOCK_NAME = "aloelite"

# Where the schema era and the schema script's hash are kept (SQLite keeps
# its era in PRAGMA user_version).
META_TABLE = "aloelite_meta"

# What the schema's indexes and the engine's statements assume of a session.
SESSION = (
    "SET ANSI_NULLS, QUOTED_IDENTIFIER, ANSI_PADDING, ANSI_WARNINGS, "
    "CONCAT_NULL_YIELDS_NULL, ARITHABORT ON",
    "SET NUMERIC_ROUNDABORT OFF",
    "SET NOCOUNT OFF",
    "SET XACT_ABORT OFF",
    "SET TRANSACTION ISOLATION LEVEL READ COMMITTED",
    f"SET LOCK_TIMEOUT {LOCK_TIMEOUT_MS}",
)

# A recursive walk stops with an error after 100 steps unless its statement
# says otherwise, and a view cannot say it. The engine bounds its own walks.
RECURSION = " OPTION (MAXRECURSION 0)"

# The statements RECURSION may follow.
QUERIES = ("SELECT", "WITH", "INSERT", "UPDATE", "DELETE", "MERGE")

# The schema's own error (THROW 51000 in a guard trigger), and the server's
# for a NULL in a NOT NULL column, a foreign key or CHECK, and a duplicate
# key: integrity violations all.
GUARD_ERRNO = 51000
INTEGRITY_ERRNOS = (GUARD_ERRNO, 515, 547, 2601, 2627)

# The server's error when a lock wait runs out.
LOCK_TIMEOUT_ERRNO = 1222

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
    "lock",
    "xattr",
    "volume_key",
    "key_event",
)

# Table-shape upgrades, as in the SQLite backend: each entry takes a store
# FROM the era one below its key. SQL Server stores begin at era 5, so there
# is none yet; a new era that changes a table adds its step here.
_MIGRATIONS: dict[int, Any] = {}


class MssqlBackend(Backend):
    name = "mssql"
    schema_file = "schema.mssql.sql"
    Error = pytds.Error
    IntegrityError = pytds.IntegrityError

    def __init__(self) -> None:
        self._open = False  # this connection has a transaction open

    def connect(self, db_ref: str, *, check_same_thread: bool = True) -> Any:
        # check_same_thread is SQLite's; _Connection serializes its own use.
        return _Connection(pytds.connect(**_connect_args(db_ref)))

    def check_capabilities(self, conn: Any) -> None:
        major, edition = conn.execute(
            "SELECT CAST(SERVERPROPERTY('ProductMajorVersion') AS int), "
            "CAST(SERVERPROPERTY('EngineEdition') AS int)"
        ).fetchone()
        if edition not in AZURE_EDITIONS and (major or 0) < MIN_MSSQL:
            raise Unsupported(
                f"SQL Server version {major} is too old for aloelite "
                f"(needs SQL Server 2025, version {MIN_MSSQL}, or Azure SQL)."
            )

    def configure(self, conn: Any) -> None:
        for setting in SESSION:
            conn.execute(setting)

    def install_schema(self, conn: Any, script: str, era: int) -> None:
        _install_schema(self, conn, script, era)

    def execute(self, conn: Any, sql: str, params: Mapping[str, Any]) -> Any:
        query, names = _binds(sql)
        try:
            return conn.execute(query, {name: _sent(params[name]) for name in names})
        except pytds.IntegrityError:
            raise
        except pytds.Error as exc:
            raise _integrity(exc) from exc

    def begin(self, conn: Any) -> None:
        conn.execute("BEGIN TRANSACTION")
        self._open = True
        try:
            conn.execute(
                "DECLARE @got int; "
                f"EXEC @got = sp_getapplock @Resource = '{LOCK_NAME}', "
                "@LockMode = 'Exclusive', @LockOwner = 'Transaction', "
                f"@LockTimeout = {LOCK_TIMEOUT_MS}; "
                f"IF @got < 0 THROW {LOCK_TIMEOUT_ERRNO + 50000}, "
                "'aloelite: another writer held the store''s lock too long', 1"
            )
        except BaseException:
            self.rollback(conn)
            raise

    def commit(self, conn: Any) -> None:
        conn.execute("COMMIT TRANSACTION")
        self._open = False

    def rollback(self, conn: Any) -> None:
        # A guard's THROW has already undone the transaction; the lock went
        # with it.
        self._open = False
        conn.execute("IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION")

    def in_transaction(self, conn: Any) -> bool:
        return self._open

    def compact(self, conn: Any) -> None:
        for table in TABLES:
            conn.execute(f"ALTER INDEX ALL ON {table} REBUILD")


# ---------------------------------------------------------------------------
# depth: the connection. python-tds' has no execute() of its own and is not
# safe to share between threads.
# ---------------------------------------------------------------------------


class _Connection:
    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self._turn = threading.RLock()

    def execute(self, sql: str, params: Any = None) -> Any:
        """Run one statement; the cursor returned holds every row already."""
        with self._turn:
            cursor = self._conn.cursor()
            cursor.execute(sql, params)
            return _Fetched(cursor)

    def close(self) -> None:
        with self._turn:
            self._conn.close()


class _Fetched:
    """A statement's rows and count, read off the wire before the next
    statement is sent: the driver has one result stream per connection."""

    def __init__(self, cursor: Any) -> None:
        self.rowcount = cursor.rowcount
        self.description = cursor.description
        self._rows = list(cursor.fetchall()) if cursor.description else []
        self._next = 0
        # To the end of the stream: an error a later statement of a batch
        # raised is only there, and so are the rows of a batch that works
        # before it answers.
        while cursor.nextset():
            if cursor.description and not self.description:
                self.description = cursor.description
                self._rows = list(cursor.fetchall())
        cursor.close()

    def fetchone(self) -> Any:
        if self._next >= len(self._rows):
            return None
        self._next += 1
        return self._rows[self._next - 1]

    def fetchall(self) -> list[Any]:
        rows, self._next = self._rows[self._next :], len(self._rows)
        return rows

    def __iter__(self) -> Any:
        return iter(self.fetchall())


def _rows(columns: Any) -> Any:
    make = row_type(list(columns))
    return lambda values: make(values)


def _connect_args(db_ref: str) -> dict[str, Any]:
    url = urlsplit(db_ref)
    query = {key: values[-1] for key, values in parse_qs(url.query).items()}
    database = unquote(url.path.lstrip("/"))
    if not database:
        raise ValueError(
            "a mssql:// reference names a database: mssql://user@host/database"
        )
    args: dict[str, Any] = {
        "dsn": url.hostname or "localhost",
        "database": database,
        "user": unquote(url.username) if url.username else None,
        "password": unquote(url.password) if url.password else "",
        "autocommit": True,
        "bytes_to_unicode": False,  # bytes are a blob, not text
        "row_strategy": _rows,
        "appname": "aloelite",
    }
    if url.port:
        args["port"] = url.port
    if "ssl_ca" in query:
        args["cafile"] = _ca_file(query["ssl_ca"])
    return args


def _ca_file(named: str) -> str:
    """The CA file a reference asks for; SYSTEM_CA is the host's own."""
    if named != SYSTEM_CA:
        return named
    paths = ssl.get_default_verify_paths()
    found = paths.cafile or paths.openssl_cafile
    if not found or not os.path.exists(found):
        raise Unsupported(
            "this host has no CA bundle where Python looks for one; "
            "name a CA file in the reference: ?ssl_ca=/path/ca.pem"
        )
    return found


def _sent(value: Any) -> Any:
    """A value as the driver must be handed it: bytes say they are a blob,
    or the driver sends them as text."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return pytds.Binary(bytes(value))
    return value


def _integrity(exc: Exception) -> Exception:
    """`exc`, as an IntegrityError if the server's number says it is one."""
    number = getattr(exc, "number", None)
    if number in INTEGRITY_ERRNOS:
        return pytds.IntegrityError(*exc.args)
    return exc


# ---------------------------------------------------------------------------
# depth: named binds (":name") to python-tds' ("%(name)s")
# ---------------------------------------------------------------------------

# A quoted string, a quoted identifier (two styles), a line comment, a bind,
# or a percent sign. A bind and a percent sign are rewritten; the others are
# matched so that what is inside them is left alone.
_TOKEN = re.compile(
    r"""'(?:[^']|'')*'|"(?:[^"]|"")*"|\[[^\]]*\]|--[^\n]*"""
    r"""|:([A-Za-z_][A-Za-z0-9_]*)|%"""
)
_BINDS: dict[str, tuple[str, tuple[str, ...]]] = {}


def _binds(sql: str) -> tuple[str, tuple[str, ...]]:
    """The statement in python-tds' bind style, and the names it binds. Only
    the names found are passed on: SQLite ignores a value the statement never
    names, and the engine relies on it."""
    out = _BINDS.get(sql)
    if out is None:
        names: list[str] = []

        def swap(found: re.Match[str]) -> str:
            name = found.group(1)
            if name is not None:
                if name not in names:
                    names.append(name)
                return f"%({name})s"
            text = found.group(0)
            # a percent sign inside a string is the driver's to read, too
            return text.replace("%", "%%")

        text = _TOKEN.sub(swap, sql.strip().rstrip(";"))
        if text.split(None, 1)[0].upper() in QUERIES and "OPTION (" not in text:
            text += RECURSION
        out = _BINDS[sql] = (text, tuple(names))
    return out


# ---------------------------------------------------------------------------
# depth: installing the schema under the era gate
# ---------------------------------------------------------------------------

_GO = re.compile(r"(?m)^GO[ \t]*$")


def _batches(script: str) -> list[str]:
    """The script's batches. It is written for sqlcmd, whose GO lines say
    where a batch ends; a server knows no GO."""
    return [batch for batch in _GO.split(script) if batch.strip()]


def _stamp(conn: Any) -> dict[str, str]:
    if conn.execute(f"SELECT OBJECT_ID('{META_TABLE}', 'U')").fetchone()[0] is None:
        return {}  # a new store
    rows = conn.execute(f"SELECT [key], value FROM {META_TABLE}").fetchall()
    return {row[0]: row[1] for row in rows}


def _install_schema(
    backend: MssqlBackend, conn: Any, script: str, current: int
) -> None:
    """Gate on the store's schema era, migrate, install the schema, stamp.

    A store stamped with the current era and this script's hash is left
    untouched: an open then reads one row pair and takes no lock. Otherwise
    the script runs in one transaction under the store's write lock, so two
    first opens of a new store install it once, in turn."""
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

    done, era = state()
    if done:
        return
    if not era:
        _snapshot_reads(conn)
    backend.begin(conn)
    try:
        done, era = state()  # another opener may have installed it meanwhile
        if not done:
            if era:
                for target in range(era + 1, current + 1):
                    step = _MIGRATIONS.get(target)
                    if step is not None:
                        step(conn)
            for batch in _batches(script):
                conn.execute(batch)
            conn.execute(
                f"IF OBJECT_ID('{META_TABLE}', 'U') IS NULL "
                f"CREATE TABLE {META_TABLE} ("
                "[key] varchar(64) COLLATE Latin1_General_100_BIN2_UTF8 PRIMARY KEY, "
                "value varchar(255) COLLATE Latin1_General_100_BIN2_UTF8 NOT NULL)"
            )
            for key, value in (("schema_era", str(current)), ("schema_hash", digest)):
                conn.execute(
                    f"UPDATE {META_TABLE} SET value = %(value)s WHERE [key] = %(key)s; "
                    f"IF @@ROWCOUNT = 0 INSERT INTO {META_TABLE} ([key], value) "
                    "VALUES (%(key)s, %(value)s)",
                    {"key": key, "value": value},
                )
        backend.commit(conn)
    except BaseException:
        backend.rollback(conn)
        raise


def _snapshot_reads(conn: Any) -> None:
    """Let readers see the last committed rows instead of waiting for a
    writer's, as they do on every other backend. Azure SQL has it on. It can
    be changed only while no one else is in the database, and by its owner:
    a store where it cannot be is still a store, with readers that wait."""
    on = conn.execute(
        "SELECT is_read_committed_snapshot_on FROM sys.databases "
        "WHERE database_id = DB_ID()"
    ).fetchone()
    if on and on[0]:
        return
    try:
        conn.execute(
            "ALTER DATABASE CURRENT SET READ_COMMITTED_SNAPSHOT ON WITH NO_WAIT"
        )
    except pytds.Error:
        pass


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
