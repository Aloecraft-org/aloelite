# ./conftest.py
"""
Runs the test suite against a storage backend other than SQLite.

    ALOELITE_TEST_STORE=postgresql://user@host/db pytest
    ALOELITE_TEST_STORE=mariadb://user:password@host/db pytest
    ALOELITE_TEST_STORE=mssql://user:password@host/db pytest

With the variable set, every store a test opens by a SQLite reference
(":memory:" or a file path) is opened in a store of its own on that server
instead (a schema on PostgreSQL, a database on the others): a new one per
":memory:", the same one for the same path, so a test that closes a file and
opens it again finds its data. The stores are dropped when the test ends.
Unset, nothing here does anything.

Tests that are about SQLite itself are marked `sqlite_only` and skipped.
"""

import hashlib
import os
import threading
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

STORE = os.environ.get("ALOELITE_TEST_STORE")


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "sqlite_only: about the SQLite backend itself, or a SQLite file"
    )


def pytest_collection_modifyitems(config, items):
    if not STORE:
        return
    skip = pytest.mark.skip(reason="about SQLite; ALOELITE_TEST_STORE is set")
    for item in items:
        if item.get_closest_marker("sqlite_only"):
            item.add_marker(skip)


class _Postgres:
    """Each store is a schema of the server's database."""

    schema_file = "schema.postgres.sql"

    def _admin(self):
        import psycopg

        return psycopg.connect(STORE, autocommit=True)

    def create(self, name):
        with self._admin() as admin:
            admin.execute(f'CREATE SCHEMA IF NOT EXISTS "{name}"')

    def drop(self, names):
        with self._admin() as admin:
            for name in names:
                admin.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')

    def ref(self, name):
        joiner = "&" if "?" in STORE else "?"
        return f"{STORE}{joiner}options=-csearch_path%3D{name}"

    def qmark(self, conn, sql, params):
        return conn.execute(sql.replace("%", "%%").replace("?", "%s"), params or None)


class _Mariadb:
    """Each store is a database of the server; the one STORE names is only
    where the tests connect to make the others."""

    schema_file = "schema.mariadb.sql"

    def _admin(self):
        from aloelite.backends import backend_for

        return backend_for(STORE).connect(STORE)

    def create(self, name):
        admin = self._admin()
        admin.execute(f"CREATE DATABASE IF NOT EXISTS `{name}`")
        admin.close()

    def drop(self, names):
        admin = self._admin()
        for name in names:
            admin.execute(f"DROP DATABASE IF EXISTS `{name}`")
        admin.close()

    def ref(self, name):
        url = urlsplit(STORE)
        return urlunsplit(url._replace(path="/" + name))

    def qmark(self, conn, sql, params):
        from aloelite.backends.mariadb import _binds

        return conn.execute(
            _binds(sql)[0].replace("?", "%s"), tuple(params) if params else None
        )


class _Mssql(_Mariadb):
    """Each store is a database of the server, as on MariaDB."""

    schema_file = "schema.mssql.sql"

    def create(self, name):
        admin = self._admin()
        admin.execute(f"IF DB_ID('{name}') IS NULL CREATE DATABASE [{name}]")
        admin.close()

    def drop(self, names):
        admin = self._admin()
        for name in names:
            admin.execute(
                f"IF DB_ID('{name}') IS NOT NULL BEGIN "
                f"ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
                f"DROP DATABASE [{name}] END"
            )
        admin.close()

    def qmark(self, conn, sql, params):
        from aloelite.backends.mssql import _binds, _sent

        return conn.execute(
            _binds(sql)[0].replace("?", "%s"),
            tuple(_sent(value) for value in params) if params else None,
        )


_SERVERS = {
    "postgresql": _Postgres,
    "postgres": _Postgres,
    "mariadb": _Mariadb,
    "mssql": _Mssql,
}
SERVER = _SERVERS[STORE.split("://")[0]]() if STORE else None


class _Qmark:
    """A server connection whose execute() takes sqlite3's "?" binds."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        if isinstance(params, dict):
            from aloelite.backends import backend_for

            return backend_for(STORE).execute(self._conn, sql, params)
        return SERVER.qmark(self._conn, sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.fixture(autouse=True)
def _store_under_test(monkeypatch):
    if not STORE:
        yield
        return
    from aloelite import aloelite as facade
    from aloelite.backends import backend_for
    from aloelite.db import Db

    made: list[str] = []
    making = threading.Lock()
    real_open = Db.open.__func__

    def schema_for(ref: object) -> str:
        text = str(ref)
        if text == ":memory:":
            name = "t_" + uuid.uuid4().hex[:16]
        else:
            name = (
                "t_" + hashlib.sha256(os.path.abspath(text).encode()).hexdigest()[:16]
            )
        with making:
            if name not in made:
                SERVER.create(name)
                made.append(name)
        return name

    def remap(ref: object) -> str:
        if "://" in str(ref):
            return str(ref)
        return SERVER.ref(schema_for(ref))

    def open_remapped(cls, db_ref, templates_path, *, schema_path=None, **kw):
        ref = remap(db_ref)
        if schema_path is not None:
            schema_path = Path(schema_path).with_name(backend_for(ref).schema_file)
        db = real_open(cls, ref, templates_path, schema_path=schema_path, **kw)
        if ref != str(db_ref) and str(db_ref) != ":memory:":
            # callers look for the file a SQLite open would have left behind
            Path(str(db_ref)).touch()
        return db

    monkeypatch.setattr(Db, "open", classmethod(open_remapped))
    # Tests reach past the engine with `db.connection.execute("... ?", (x,))`,
    # in sqlite3's bind style. Hand them a connection that speaks it.
    monkeypatch.setattr(Db, "connection", property(lambda db: _Qmark(db._conn)))
    monkeypatch.setattr(
        facade,
        "_default_schema",
        lambda path: facade._spec(
            f"sql/{SERVER.schema_file}", f"../sql/{SERVER.schema_file}"
        ),
    )
    yield
    if made:
        SERVER.drop(made)
