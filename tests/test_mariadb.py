# License: Apache-2.0 (disclaimer at bottom of file)
"""
The MariaDB backend (aloelite/backends/mariadb.py): what it does its own
way. What it shares with SQLite is tested by the rest of the suite, run with
ALOELITE_TEST_STORE set (see conftest.py).

The bind rewriting, the script splitting and the reference parsing need only
the driver. Everything else needs a server and is skipped without
ALOELITE_TEST_STORE=mariadb://...
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from urllib.parse import urlsplit, urlunsplit

import pytest

pymysql = pytest.importorskip("pymysql")

from aloelite import errors  # noqa: E402
from aloelite.aloelite import Aloelite  # noqa: E402
from aloelite.backends import mariadb  # noqa: E402
from aloelite.db import SCHEMA_ERA  # noqa: E402

STORE = os.environ.get("ALOELITE_TEST_STORE", "")
server = pytest.mark.skipif(
    not STORE.startswith("mariadb"), reason="needs ALOELITE_TEST_STORE=mariadb://"
)


# -- no server --------------------------------------------------------------


def test_named_binds_become_pymysql_binds_and_are_listed_once():
    query, names = mariadb._binds(
        "SELECT a FROM t WHERE (:x IS NULL OR a = :x) AND b = :y"
    )
    assert query == "SELECT a FROM t WHERE (%(x)s IS NULL OR a = %(x)s) AND b = %(y)s"
    assert names == ("x", "y")


def test_colons_and_words_that_are_not_binds_are_left_alone():
    sql = "SELECT ':not', \"q:x\", `r:y`, 10 % 3 -- :nor this\nFROM t WHERE a = :a"
    query, names = mariadb._binds(sql)
    assert query == (
        "SELECT ':not', \"q:x\", `r:y`, 10 %% 3 -- :nor this\nFROM t WHERE a = %(a)s"
    )
    assert names == ("a",)


def test_the_lock_table_is_quoted_and_nothing_that_only_contains_the_word():
    query, names = mariadb._binds(
        "SELECT l.lock_id FROM lock l JOIN `lock` m ON 'lock' = :lock "
        "WHERE l.lock_id IN (SELECT lock_id FROM valid_lock)"
    )
    assert query == (
        "SELECT l.lock_id FROM `lock` l JOIN `lock` m ON 'lock' = %(lock)s "
        "WHERE l.lock_id IN (SELECT lock_id FROM valid_lock)"
    )
    assert names == ("lock",)


def test_a_script_is_split_at_its_delimiters():
    script = (
        "-- a comment; with a semicolon\n"
        "CREATE TABLE a (\n  x int  -- why; not\n);\n"
        "DELIMITER //\n"
        "CREATE TRIGGER t BEFORE INSERT ON a FOR EACH ROW\n"
        "BEGIN\n  SET NEW.x = 1;\nEND\n//\n"
        "DELIMITER ;\n"
        "CREATE VIEW v AS SELECT 1;\n"
    )
    assert mariadb._statements(script) == [
        "CREATE TABLE a (\n  x int\n)",
        "CREATE TRIGGER t BEFORE INSERT ON a FOR EACH ROW\n"
        "BEGIN\n  SET NEW.x = 1;\nEND",
        "CREATE VIEW v AS SELECT 1",
    ]


def test_a_reference_is_read_into_what_the_driver_is_given():
    args = mariadb._connect_args("mariadb://me:p%40ss@db.example:3307/store")
    assert (args["host"], args["port"], args["database"]) == (
        "db.example",
        3307,
        "store",
    )
    assert (args["user"], args["password"]) == ("me", "p@ss")
    args = mariadb._connect_args("mariadb://me@/store?unix_socket=/run/m.sock")
    assert args["unix_socket"] == "/run/m.sock" and "host" not in args
    with pytest.raises(ValueError, match="names a database"):
        mariadb._connect_args("mariadb://me@host")


# -- a store on a server ----------------------------------------------------


@pytest.fixture
def store():
    """A store of its own: a new database on the test server, dropped after."""
    name = "own_" + uuid.uuid4().hex[:16]
    admin = mariadb.MariadbBackend().connect(STORE)
    admin.execute(f"CREATE DATABASE `{name}`")
    yield urlunsplit(urlsplit(STORE)._replace(path="/" + name))
    admin.execute(f"DROP DATABASE `{name}`")
    admin.close()


def _meta(fs: Aloelite) -> dict[str, str]:
    rows = fs.db.connection.execute("SELECT `key`, value FROM aloelite_meta").fetchall()
    return {row["key"]: row["value"] for row in rows}


def _made(fs: Aloelite) -> object:
    return fs.db.connection.execute(
        "SELECT create_time FROM information_schema.tables "
        "WHERE table_schema = DATABASE() AND table_name = 'node'"
    ).fetchone()[0]


@server
def test_a_store_round_trips_bytes_metadata_and_a_listing(store):
    every_byte = bytes(range(256)) * 64  # four chunks; quotes, backslashes, NULs
    with Aloelite(store) as fs:
        volume = fs.create_volume("v", chunk_size=4096)
        with fs.mount(volume.id) as m:
            m.mkdir("/d")
            m.put("/d/a.bin", every_byte)
            m.put("/d/B", b"")
            m.put("/d/it's \\ 100%", b"x")
            m.set_metadata("/d/it's \\ 100%", {"k": 'v " \\ é'})
            assert m.read_all("/d/a.bin") == every_byte
            assert [e.name for e in m.list("/d")] == ["a.bin", "B", "it's \\ 100%"]
            assert m.stat("/d/it's \\ 100%").metadata == {"k": 'v " \\ é'}
    with Aloelite(store) as fs, fs.mount("v") as m:
        assert m.stat("/d/a.bin").size == 256 * 64


@server
def test_names_compare_by_bytes_case_and_trailing_spaces_included(store):
    with Aloelite(store) as fs:
        fs.create_volume("v")
        with fs.mount("v") as m:
            for name in ("b", "B", "a", "a ", "_", "é", "😀"):
                m.put(f"/{name}", name.encode())
            assert m.read_all("/a") == b"a" and m.read_all("/a ") == b"a "
            assert m.read_all("/b") == b"b" and m.read_all("/B") == b"B"
        rows = fs.db.connection.execute(
            "SELECT name FROM node WHERE type = 'entry' ORDER BY name"
        ).fetchall()
        names = [row["name"] for row in rows]
        assert names == sorted(names, key=lambda s: s.encode())


@server
def test_a_deep_path_resolves(store):
    path = "/" + "/".join(f"level-{i:03d}" for i in range(60))
    with Aloelite(store) as fs:
        fs.create_volume("v")
        with fs.mount("v") as m:
            m.mkdir(path, parents=True)
            m.put(path + "/leaf", b"deep")
            assert m.read_all(path + "/leaf") == b"deep"
            assert m.stat(path).type == "container"


@server
def test_the_store_is_stamped_and_a_second_open_installs_nothing(store):
    with Aloelite(store) as fs:
        meta = _meta(fs)
        assert meta["schema_era"] == str(SCHEMA_ERA)
        before = _made(fs)
    time.sleep(1.1)  # create_time has whole seconds
    with Aloelite(store) as fs:
        assert _made(fs) == before
        assert _meta(fs) == meta


@server
def test_a_changed_schema_script_is_installed_again_and_data_stays(store):
    with Aloelite(store) as fs:
        fs.create_volume("v")
        fs.db.connection.execute(
            "UPDATE aloelite_meta SET value = 'stale' WHERE `key` = 'schema_hash'"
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
            "UPDATE aloelite_meta SET value = ? WHERE `key` = 'schema_era'",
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
def test_writers_on_two_connections_take_turns(store):
    with Aloelite(store) as fs:
        fs.create_volume("v")
    failures: list[BaseException] = []

    def write(worker: int):
        try:
            with Aloelite(store) as fs, fs.mount("v", allow_overlap=True) as m:
                for i in range(15):
                    m.put(f"/w{worker}-{i}", b"x" * 10)
        except BaseException as exc:  # noqa: BLE001 - reported below
            failures.append(exc)

    threads = [threading.Thread(target=write, args=(w,)) for w in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert failures == []
    with Aloelite(store) as fs, fs.mount("v") as m:
        assert len(m.list("/")) == 60
        assert fs.health_check() == []


@server
def test_a_writer_that_waits_too_long_gets_an_error_and_holds_nothing(
    store, monkeypatch
):
    monkeypatch.setattr(mariadb, "LOCK_TIMEOUT_S", 0)
    with Aloelite(store) as one, Aloelite(store) as two:
        one.create_volume("v")
        one.db.backend.begin(one.db._conn)
        with pytest.raises(two.db.backend.Error, match="another writer"):
            two.create_volume("w")
        one.db.backend.rollback(one.db._conn)
        two.create_volume("w")
        assert sorted(v.name for v in one.list_volumes()) == ["v", "w"]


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
            "N_m, access) SELECT 'm', volume_id, root_node_id, 0, 'x', 'wx' "
            "FROM volume",
            "ACC",
        ),
        (
            "INSERT INTO edge (edge_id, from_id, to_id, volume_id, name) "
            "SELECT 'e', root_node_id, root_node_id, volume_id, NULL FROM volume",
            "D-5",
        ),
        ("UPDATE volume SET retention_keep = 0", "retention_keep"),
    ],
)
def test_a_guard_refuses_as_an_integrity_error_with_the_reference_message(
    store, statement, message
):
    with Aloelite(store) as fs:
        fs.create_volume("v")
        with pytest.raises(fs.db.backend.IntegrityError, match=message):
            fs.db.connection.execute(statement, {})


@server
def test_changing_an_owner_to_what_it_is_still_moves_ctime(store):
    with Aloelite(store) as fs:
        fs.create_volume("v")
        with fs.mount("v") as m:
            m.put("/a", b"1")
            m.set_owner("/a", mode=0o600)
            before = m.stat("/a").ctime
            m.set_owner("/a", mode=0o600)
            assert m.stat("/a").ctime > before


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


@server
def test_a_server_that_is_not_mariadb_is_refused(store, monkeypatch):
    backend = mariadb.MariadbBackend()
    conn = backend.connect(store)
    backend.check_capabilities(conn)

    class Old:
        def execute(self, sql):
            return self

        def fetchone(self):
            return (self.version,)

    for version, message in (
        ("8.0.36", "not a MariaDB server"),
        ("10.5.23-MariaDB-1:10.5.23", "too old"),
    ):
        Old.version = version
        with pytest.raises(errors.Unsupported, match=message):
            backend.check_capabilities(Old())
    conn.close()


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
