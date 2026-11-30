# ./conftest.py
"""
Runs the test suite against a storage backend other than SQLite.

    ALOELITE_TEST_STORE=postgresql://user@host/db pytest

With the variable set, every store a test opens by a SQLite reference
(":memory:" or a file path) is opened in a schema of its own on that server
instead: a new one per ":memory:", the same one for the same path, so a test
that closes a file and opens it again finds its data. The schemas are
dropped when the test ends. Unset, nothing here does anything.

Tests that are about SQLite itself are marked `sqlite_only` and skipped.
"""

import hashlib
import os
import threading
import uuid
from pathlib import Path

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


class _Qmark:
    """A psycopg connection whose execute() takes sqlite3's "?" binds."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        if isinstance(params, dict):
            from aloelite.backends.postgres import PostgresBackend

            return PostgresBackend().execute(self._conn, sql, params)
        return self._conn.execute(
            sql.replace("%", "%%").replace("?", "%s"), params or None
        )

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.fixture(autouse=True)
def _store_under_test(monkeypatch):
    if not STORE:
        yield
        return
    import psycopg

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
                with psycopg.connect(STORE, autocommit=True) as admin:
                    admin.execute(f'CREATE SCHEMA IF NOT EXISTS "{name}"')
                made.append(name)
        return name

    def remap(ref: object) -> str:
        if "://" in str(ref):
            return str(ref)
        joiner = "&" if "?" in STORE else "?"
        return f"{STORE}{joiner}options=-csearch_path%3D{schema_for(ref)}"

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
            "sql/schema.postgres.sql", "../sql/schema.postgres.sql"
        ),
    )
    yield
    with psycopg.connect(STORE, autocommit=True) as admin:
        for name in made:
            admin.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
