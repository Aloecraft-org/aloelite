# License: Apache-2.0 (disclaimer at bottom of file)
"""
The SQL Server backend (aloelite/backends/mssql.py): what it does its own
way. What it shares with SQLite is tested by the rest of the suite, run with
ALOELITE_TEST_STORE set (see conftest.py).

The bind rewriting, the script splitting and the reference parsing need only
the driver. Everything else needs a server and is skipped without
ALOELITE_TEST_STORE=mssql://...
"""

from __future__ import annotations

import os
import threading
import uuid
from urllib.parse import urlsplit, urlunsplit

import pytest

pytds = pytest.importorskip("pytds")

from aloelite import errors  # noqa: E402
from aloelite.aloelite import Aloelite  # noqa: E402
from aloelite.backends import mssql  # noqa: E402
from aloelite.db import SCHEMA_ERA  # noqa: E402

STORE = os.environ.get("ALOELITE_TEST_STORE", "")
server = pytest.mark.skipif(
    not STORE.startswith("mssql"), reason="needs ALOELITE_TEST_STORE=mssql://"
)


# -- no server --------------------------------------------------------------


def test_named_binds_become_driver_binds_and_are_listed_once():
    query, names = mssql._binds(
        "SELECT a FROM t WHERE (:x IS NULL OR a = :x) AND b = :y"
    )
    assert query == (
        "SELECT a FROM t WHERE (%(x)s IS NULL OR a = %(x)s) AND b = %(y)s"
        " OPTION (MAXRECURSION 0)"
    )
    assert names == ("x", "y")


def test_colons_that_are_not_binds_are_left_alone_and_percent_is_doubled():
    sql = "SELECT ':not 5%', \"q:x\", [r:y], 10 % 3 -- :nor this\nFROM t WHERE a = :a"
    query, names = mssql._binds(sql)
    assert query == (
        "SELECT ':not 5%%', \"q:x\", [r:y], 10 %% 3 -- :nor this\n"
        "FROM t WHERE a = %(a)s OPTION (MAXRECURSION 0)"
    )
    assert names == ("a",)


def test_only_a_query_is_told_to_walk_without_a_limit():
    assert mssql._binds("SET NOCOUNT ON; SELECT 1")[0] == "SET NOCOUNT ON; SELECT 1"
    assert mssql._binds("WITH w AS (SELECT 1 AS a) SELECT a FROM w;")[0].endswith(
        "FROM w OPTION (MAXRECURSION 0)"
    )
    said = "SELECT 1 OPTION (MAXRECURSION 5)"
    assert mssql._binds(said)[0] == said


def test_a_script_is_split_at_its_go_lines():
    script = (
        "CREATE TABLE a (x int);\nGO\n"
        "CREATE TRIGGER t ON a AFTER INSERT AS\nBEGIN\n  SET NOCOUNT ON;\nEND\nGO  \n"
        "\nGO\n"
        "CREATE VIEW v AS SELECT 'GO' AS word;\n"
    )
    assert [batch.strip() for batch in mssql._batches(script)] == [
        "CREATE TABLE a (x int);",
        "CREATE TRIGGER t ON a AFTER INSERT AS\nBEGIN\n  SET NOCOUNT ON;\nEND",
        "CREATE VIEW v AS SELECT 'GO' AS word;",
    ]


def test_a_reference_is_read_into_what_the_driver_is_given():
    args = mssql._connect_args("mssql://me:p%40ss@db.example:1444/store")
    assert (args["dsn"], args["port"], args["database"]) == (
        "db.example",
        1444,
        "store",
    )
    assert (args["user"], args["password"]) == ("me", "p@ss")
    args = mssql._connect_args("mssql://me@db.example/store?ssl_ca=/etc/ca.pem")
    assert args["cafile"] == "/etc/ca.pem" and "port" not in args
    with pytest.raises(ValueError, match="names a database"):
        mssql._connect_args("mssql://me@host")


# -- a store on a server ----------------------------------------------------


@pytest.fixture
def store():
    """A store of its own: a new database on the test server, dropped after."""
    name = "own_" + uuid.uuid4().hex[:16]
    admin = mssql.MssqlBackend().connect(STORE)
    admin.execute(f"CREATE DATABASE [{name}]")
    yield urlunsplit(urlsplit(STORE)._replace(path="/" + name))
    admin.execute(
        f"ALTER DATABASE [{name}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
        f"DROP DATABASE [{name}]"
    )
    admin.close()


def _meta(fs: Aloelite) -> dict[str, str]:
    rows = fs.db.connection.execute("SELECT [key], value FROM aloelite_meta").fetchall()
    return {row["key"]: row["value"] for row in rows}


def _made(fs: Aloelite) -> object:
    return fs.db.connection.execute(
        "SELECT modify_date FROM sys.objects WHERE name = 'health_anomaly'"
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
            m.set_metadata("/d/it's \\ 100%", {"k": 'v " \\ é 日本'})
            assert m.read_all("/d/a.bin") == every_byte
            assert [e.name for e in m.list("/d")] == ["a.bin", "B", "it's \\ 100%"]
            assert m.stat("/d/it's \\ 100%").metadata == {"k": 'v " \\ é 日本'}
    with Aloelite(store) as fs, fs.mount("v") as m:
        assert m.stat("/d/a.bin").size == 256 * 64


@server
def test_names_compare_by_bytes_case_and_trailing_spaces_included(store):
    names = ("b", "B", "a", "a ", "a  ", " ", "_", "é", "日本語", "😀")
    with Aloelite(store) as fs:
        fs.create_volume("v")
        with fs.mount("v") as m:
            for name in names:
                m.put(f"/{name}", name.encode())
            for name in names:
                assert m.read_all(f"/{name}") == name.encode()
            assert sorted(e.name for e in m.list("/")) == sorted(names)
            m.rename("/a ", "c ")
            assert m.read_all("/a") == b"a" and m.read_all("/c ") == b"a "
            m.remove("/a  ")
            assert m.read_all("/a") == b"a"
            with pytest.raises(errors.NotFound):
                m.read_all("/c")
        rows = fs.db.connection.execute(
            "SELECT name FROM node WHERE type = 'entry' ORDER BY name"
        ).fetchall()
        listed = [row["name"].rstrip(" ") for row in rows]
        assert listed == sorted(listed, key=lambda s: s.encode())


@server
def test_a_path_deeper_than_the_servers_recursion_default_resolves(store):
    path = "/" + "/".join(f"l{i:03d}" for i in range(130))
    with Aloelite(store) as fs:
        fs.create_volume("v")
        with fs.mount("v") as m:
            m.mkdir(path, parents=True)
            m.put(path + "/leaf", b"deep")
            assert m.read_all(path + "/leaf") == b"deep"
            assert m.path_of(m.stat(path + "/leaf").id) == path + "/leaf"
            m.copy("/l000", "/copy")
            assert m.read_all(path.replace("/l000", "/copy", 1) + "/leaf") == b"deep"
            m.remove_recursive("/l000")
            assert [e.name for e in m.list("/")] == ["copy"]


@server
def test_the_store_is_stamped_and_a_second_open_installs_nothing(store):
    with Aloelite(store) as fs:
        meta = _meta(fs)
        assert meta["schema_era"] == str(SCHEMA_ERA)
        before = _made(fs)
    with Aloelite(store) as fs:
        assert _made(fs) == before
        assert _meta(fs) == meta


@server
def test_a_changed_schema_script_is_installed_again_and_data_stays(store):
    with Aloelite(store) as fs:
        fs.create_volume("v")
        fs.db.connection.execute(
            "UPDATE aloelite_meta SET value = 'stale' WHERE [key] = 'schema_hash'"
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
            "UPDATE aloelite_meta SET value = ? WHERE [key] = 'schema_era'",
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
    monkeypatch.setattr(mssql, "LOCK_TIMEOUT_MS", 0)
    with Aloelite(store) as one, Aloelite(store) as two:
        one.create_volume("v")
        one.db.backend.begin(one.db._conn)
        with pytest.raises(two.db.backend.Error, match="another writer"):
            two.create_volume("w")
        one.db.backend.rollback(one.db._conn)
        two.create_volume("w")
        assert sorted(v.name for v in one.list_volumes()) == ["v", "w"]


@server
def test_a_reader_does_not_wait_for_a_writer(store):
    with Aloelite(store) as one, Aloelite(store) as two:
        one.create_volume("v")
        with one.mount("v") as m:
            m.put("/a", b"1")
        with two.mount("v", access="ro", allow_overlap=True) as m:
            one.db.backend.begin(one.db._conn)
            one.db.connection.execute("UPDATE node SET atime = 1")
            assert m.read_all("/a") == b"1"
            assert m.stat("/a").atime != 1
            one.db.backend.rollback(one.db._conn)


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
            "N_m, access) SELECT 'm', volume_id, root_node_id, 0, 0x78, 'wx' "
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
def test_a_guard_that_refuses_inside_a_transaction_leaves_the_connection_usable(
    store,
):
    with Aloelite(store) as fs:
        fs.create_volume("v")
        backend, conn = fs.db.backend, fs.db._conn
        backend.begin(conn)
        with pytest.raises(backend.IntegrityError, match="NODE-2"):
            backend.execute(
                conn,
                "INSERT INTO node (node_id, type, name, created_at) "
                "VALUES ('n', 'device', 'x', 0)",
                {},
            )
        backend.rollback(conn)  # the guard's THROW already ended it
        assert not backend.in_transaction(conn)
        fs.create_volume("w")
        assert sorted(v.name for v in fs.list_volumes()) == ["v", "w"]


@server
def test_a_server_too_old_is_refused_and_azure_is_not(store):
    backend = mssql.MssqlBackend()
    conn = backend.connect(store)
    backend.check_capabilities(conn)

    class Reports:
        def __init__(self, major, edition):
            self.row = (major, edition)

        def execute(self, sql):
            return self

        def fetchone(self):
            return self.row

    with pytest.raises(errors.Unsupported, match="too old"):
        backend.check_capabilities(Reports(16, 3))
    backend.check_capabilities(Reports(12, 5))  # Azure SQL Database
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
