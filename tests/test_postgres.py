# ./tests/test_postgres.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
The PostgreSQL backend (aloelite/backends/postgres.py): what it does its own
way. What it shares with SQLite is tested by the rest of the suite, run with
ALOELITE_TEST_STORE set (see conftest.py).

The bind rewriting needs only the driver. Everything else needs a server and
is skipped without ALOELITE_TEST_STORE=postgresql://...
"""

from __future__ import annotations

import os
import threading
import uuid

import pytest

psycopg = pytest.importorskip("psycopg")

from aloelite import errors  # noqa: E402
from aloelite.aloelite import Aloelite  # noqa: E402
from aloelite.backends import postgres  # noqa: E402
from aloelite.db import SCHEMA_ERA  # noqa: E402

STORE = os.environ.get("ALOELITE_TEST_STORE", "")
server = pytest.mark.skipif(
    not STORE.startswith("postgres"), reason="needs ALOELITE_TEST_STORE=postgresql://"
)


# -- binds: no server -------------------------------------------------------


def test_named_binds_become_psycopg_binds_and_are_listed_once():
    query, names = postgres._binds(
        "SELECT a FROM t WHERE (:x IS NULL OR a = :x) AND b = :y", frozenset()
    )
    assert query == "SELECT a FROM t WHERE (%(x)s IS NULL OR a = %(x)s) AND b = %(y)s"
    assert names == ("x", "y")


def test_a_none_is_written_as_null_and_not_bound():
    query, names = postgres._binds("SELECT :x IS NULL, :y", frozenset({"x"}))
    assert query == "SELECT NULL IS NULL, %(y)s"
    assert names == ("y",)


def test_colons_that_are_not_binds_are_left_alone():
    sql = "SELECT a::text, ':not', \"q:x\", 10 % 3 -- :nor this\nFROM t WHERE a = :a"
    query, names = postgres._binds(sql, frozenset())
    assert query == (
        "SELECT a::text, ':not', \"q:x\", 10 %% 3 -- :nor this\nFROM t WHERE a = %(a)s"
    )
    assert names == ("a",)


# -- a store on a server ----------------------------------------------------


@pytest.fixture
def store():
    """A store of its own: a new schema on the test server, dropped after."""
    name = "own_" + uuid.uuid4().hex[:16]
    with psycopg.connect(STORE, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA "{name}"')
    joiner = "&" if "?" in STORE else "?"
    yield f"{STORE}{joiner}options=-csearch_path%3D{name}"
    with psycopg.connect(STORE, autocommit=True) as admin:
        admin.execute(f'DROP SCHEMA "{name}" CASCADE')


def _meta(fs: Aloelite) -> dict[str, str]:
    rows = fs.db.connection.execute("SELECT key, value FROM aloelite_meta").fetchall()
    return {row["key"]: row["value"] for row in rows}


@server
def test_a_store_round_trips_bytes_metadata_and_a_listing(store):
    with Aloelite(store) as fs:
        volume = fs.create_volume("v", chunk_size=4096)
        with fs.mount(volume.id) as m:
            m.mkdir("/d")
            m.put("/d/a.bin", bytes(range(256)) * 64)  # four chunks
            m.put("/d/B", b"")
            assert m.read_all("/d/a.bin") == bytes(range(256)) * 64
            assert [e.name for e in m.list("/d")] == ["a.bin", "B"]
    with Aloelite(store) as fs, fs.mount("v") as m:
        assert m.stat("/d/a.bin").size == 256 * 64


@server
def test_names_sort_by_bytes_not_by_the_databases_locale(store):
    with Aloelite(store) as fs:
        fs.create_volume("v")
        with fs.mount("v") as m:
            for name in ("b", "B", "a", "_", "é"):
                m.put(f"/{name}", b"")
        rows = fs.db.connection.execute(
            "SELECT name FROM node WHERE type = 'entry' ORDER BY name"
        ).fetchall()
        names = [row["name"] for row in rows]
        assert names == sorted(names, key=lambda s: s.encode())


@server
def test_the_store_is_stamped_and_a_second_open_installs_nothing(store):
    with Aloelite(store) as fs:
        meta = _meta(fs)
        assert meta["schema_era"] == str(SCHEMA_ERA)
        before = fs.db.connection.execute(
            "SELECT oid FROM pg_class WHERE relname = 'directory_listing' "
            "AND relnamespace = current_schema()::regnamespace"
        ).fetchone()[0]
    with Aloelite(store) as fs:
        after = fs.db.connection.execute(
            "SELECT oid FROM pg_class WHERE relname = 'directory_listing' "
            "AND relnamespace = current_schema()::regnamespace"
        ).fetchone()[0]
        assert after == before  # the view was not dropped and created again
        assert _meta(fs) == meta


@server
def test_a_changed_schema_script_is_installed_again_and_data_stays(store):
    with Aloelite(store) as fs:
        fs.create_volume("v")
        fs.db.connection.execute(
            "UPDATE aloelite_meta SET value = 'stale' WHERE key = 'schema_hash'"
        )
        fs.db.connection.execute("DROP VIEW health_anomaly")
    with Aloelite(store) as fs:
        assert _meta(fs)["schema_hash"] != "stale"
        assert fs.health_check() == []
        assert [v.name for v in fs.list_volumes()] == ["v"]


@server
def test_a_store_from_a_newer_era_is_refused(store):
    with Aloelite(store) as fs:
        fs.db.connection.execute(
            "UPDATE aloelite_meta SET value = ? WHERE key = 'schema_era'",
            (str(SCHEMA_ERA + 1),),
        )
    with pytest.raises(errors.Unsupported, match="newer aloelite"):
        Aloelite(store)


@server
def test_two_first_opens_of_a_new_store_install_it_once(store):
    failures: list[BaseException] = []

    def first_open():
        try:
            Aloelite(store).close()
        except BaseException as exc:  # noqa: BLE001 - reported below
            failures.append(exc)

    threads = [threading.Thread(target=first_open) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert failures == []
    with Aloelite(store) as fs:
        assert fs.health_check() == []


@server
@pytest.mark.parametrize(
    "statement, message",
    [
        (
            "INSERT INTO node (node_id, type, name, created_at) "
            "VALUES ('n', 'device', 'x', 0)",
            "NODE-2",
        ),
        (
            "INSERT INTO mount (mount_id, volume_id, mount_point, created_at, "
            "N_m, access) SELECT 'm', volume_id, root_node_id, 0, '\\x00', 'wx' "
            "FROM volume",
            "ACC",
        ),
        (
            "INSERT INTO edge (edge_id, from_id, to_id, volume_id, name) "
            "SELECT 'e', root_node_id, root_node_id, volume_id, NULL FROM volume",
            "D-5",
        ),
    ],
)
def test_a_guard_refuses_as_an_integrity_error_with_the_reference_message(
    store, statement, message
):
    with Aloelite(store) as fs:
        fs.create_volume("v")
        with pytest.raises(fs.db.backend.IntegrityError, match=message):
            fs.db.connection.execute(statement)


@server
def test_a_failed_operation_leaves_the_connection_usable(store):
    with Aloelite(store) as fs:
        fs.create_volume("v")
        with fs.mount("v") as m:
            m.put("/a", b"1")
            with pytest.raises(errors.FsError):
                m.mkdir("/a/b")  # /a is an entry
            m.put("/c", b"2")
            assert m.read_all("/c") == b"2"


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
