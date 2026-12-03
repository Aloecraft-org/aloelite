# ./aloelite/backends/__init__.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
Storage backends: the one seam between the engine and a SQL database.

`Db` (aloelite/db.py) owns the templates, the id mints and the transaction
boundary, and asks a Backend for everything a particular database does its
own way: connecting, the open-time checks, installing and stamping the
schema, running a statement, and beginning and ending a transaction.

A backend is named by the scheme of the reference `Db.open` is given
("postgresql://..."). A reference with no scheme is a SQLite file, as it
always was.
"""

from __future__ import annotations

import re
from importlib import import_module
from typing import Any, Mapping, Sequence

# ---------------------------------------------------------------------------
# surface
# ---------------------------------------------------------------------------

__all__ = [
    "BACKENDS",
    "DEFAULT_BACKEND",
    "Backend",
    "Row",
    "backend_for",
    "is_file",
    "printable",
    "row_type",
]

# Scheme -> "module:class". Named, not imported: a backend's driver is an
# optional dependency and is loaded only when a reference asks for it.
BACKENDS: dict[str, str] = {
    "sqlite": "aloelite.backends.sqlite:SqliteBackend",
    "postgresql": "aloelite.backends.postgres:PostgresBackend",
    "postgres": "aloelite.backends.postgres:PostgresBackend",
    "mariadb": "aloelite.backends.mariadb:MariadbBackend",
    "mssql": "aloelite.backends.mssql:MssqlBackend",
}

# What a reference with no scheme means: a path to a file, or ":memory:".
DEFAULT_BACKEND = "sqlite"


def backend_for(db_ref: object) -> "Backend":
    """The backend a database reference names."""
    scheme = _scheme_of(str(db_ref))
    try:
        module, _, cls = BACKENDS[scheme].partition(":")
    except KeyError:
        raise ValueError(
            f"no storage backend for {scheme!r} (known: {', '.join(sorted(BACKENDS))})"
        ) from None
    return getattr(import_module(module), cls)()


def is_file(db_ref: object) -> bool:
    """Whether the reference names a file on this host, which a caller may
    look for before opening. Any other store exists once it is reachable."""
    return _scheme_of(str(db_ref)) == DEFAULT_BACKEND and str(db_ref) != ":memory:"


def printable(db_ref: object) -> str:
    """The reference as it may be shown or logged: a URL without its
    password."""
    return _PASSWORD.sub(r"\1***", str(db_ref))


class Backend:
    """What a storage backend provides. One instance serves one connection.

    Rows a backend returns answer both `row["column"]` and `row[0]`, and a
    cursor has fetchone(), fetchall() and rowcount, as the DB-API has them.
    Statements arrive with named binds (":name") and a mapping of values; a
    backend whose driver wants another bind style rewrites them here.
    """

    # Registry key. Also the key of a template's `dialects:` override in
    # sql-templates.yaml; a template without one runs as written.
    name: str
    # The schema script under aloelite/sql/.
    schema_file: str
    # The driver's exception classes, for callers that must catch them.
    Error: type[Exception]
    IntegrityError: type[Exception]

    def connect(self, db_ref: str, *, check_same_thread: bool = True) -> Any:
        raise NotImplementedError

    def check_capabilities(self, conn: Any) -> None:
        """Refuse, with `Unsupported`, a database too old to run the schema."""
        raise NotImplementedError

    def configure(self, conn: Any) -> None:
        """Per-connection settings. Leaves the connection in autocommit:
        transactions are opened only by `begin`."""
        raise NotImplementedError

    def install_schema(self, conn: Any, script: str, era: int) -> None:
        """Gate on the stored schema era, migrate, install `script`, stamp
        `era`. Atomic, and safe when two openers race on a new database."""
        raise NotImplementedError

    def execute(self, conn: Any, sql: str, params: Mapping[str, Any]) -> Any:
        raise NotImplementedError

    def begin(self, conn: Any) -> None:
        """Open a write transaction, waiting for another writer to finish."""
        raise NotImplementedError

    def commit(self, conn: Any) -> None:
        raise NotImplementedError

    def rollback(self, conn: Any) -> None:
        """End the open transaction, if the database has not already."""
        raise NotImplementedError

    def in_transaction(self, conn: Any) -> bool:
        raise NotImplementedError

    def compact(self, conn: Any) -> None:
        """Return space freed by a prune to the host."""
        raise NotImplementedError


class Row(tuple):
    """A result row that answers `row[0]`, `row["column"]` and `.keys()`,
    as sqlite3.Row does, for a driver whose rows do not. A name is looked up
    as written and then without regard to case, as SQLite matches it: a
    server may fold the names it reports."""

    __slots__ = ()
    _index: dict[str, int] = {}
    _folded: dict[str, int] = {}

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            index = self._index.get(key)
            if index is None:
                index = self._folded[key.lower()]
            return tuple.__getitem__(self, index)
        return tuple.__getitem__(self, key)

    def keys(self) -> list[str]:
        return list(self._index)


def row_type(columns: Sequence[str]) -> type[Row]:
    """The Row class of one result set, whose columns are named `columns`."""
    index = {name: i for i, name in enumerate(columns)}
    folded = {name.lower(): i for name, i in index.items()}
    return type("Row", (Row,), {"__slots__": (), "_index": index, "_folded": folded})


# ---------------------------------------------------------------------------
# depth: reading the scheme
# ---------------------------------------------------------------------------

# Two letters at least, so a Windows drive ("C:\...") is a path.
_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]+)://")


# "user:secret@" in the authority, or "password=secret" in the query.
_PASSWORD = re.compile(r"(://[^:/?#@]*:|[?&]password=)[^@&#]*")


def _scheme_of(db_ref: str) -> str:
    found = _SCHEME.match(db_ref)
    return found.group(1).lower() if found else DEFAULT_BACKEND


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
