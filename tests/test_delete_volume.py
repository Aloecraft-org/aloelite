# ./tests/test_delete_volume.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
delete_volume destroys one volume of a file and nothing else.

The conformance suite cannot hold this operation: every scenario step acts
through a mount, and delete_volume takes the file handle. So each engine
tests it itself, with the same cases under the same names:
rust/aloelite-core/src/ops/session.rs has this list in Rust.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from aloelite import Db, errors
from aloelite import operations as ops
from aloelite._sqlite import sqlite3
from aloelite.aloelite import Aloelite
from aloelite.crypto import IdentityCipher

_ROOT = Path(__file__).resolve().parent.parent
SCHEMA = _ROOT / "aloelite/sql/schema.sql"
TEMPLATES = _ROOT / "aloelite/config/sql-templates.yaml"

# every table that holds a row of a volume, and the column that names it
_VOLUME_ROWS = {
    "volume": "volume_id = :v",
    "node": "volume_id = :v",
    "edge": "volume_id = :v",
    "mount": "volume_id = :v",
}
# rows that hang off a node; none may outlive the nodes of a deleted volume
_NODE_ROWS = {
    "content": "node_id",
    "content_version": "content_id",
    "content_commit": "content_id",
    "xattr": "node_id",
    "lock": "node_id",
}


@pytest.fixture
def db() -> Db:
    d = Db.open(":memory:", TEMPLATES, schema_path=SCHEMA)
    yield d
    d.close()


@pytest.fixture
def two(db):
    """Two volumes with content: `keep` stays mounted, `gone` is unmounted."""
    keep = ops.create_volume(db, "keep", 4096)
    gone = ops.create_volume(db, "gone", 4096)
    keep_mount = ops.mount(db, keep.id)
    ops.create_container(db, keep_mount, "/docs")
    ops.create_entry(db, keep_mount, "/docs/kept.txt", b"kept" * 3000)
    gone_mount = ops.mount(db, gone.id)
    ops.create_container(db, gone_mount, "/a")
    ops.create_container(db, gone_mount, "/a/b")
    ops.create_entry(db, gone_mount, "/a/b/file.bin", b"gone" * 3000)
    ops.write_all(db, gone_mount, "/a/b/file.bin", b"second version" * 900)
    ops.create_entry(db, gone_mount, "/a/removed.txt", b"in the recycle bin")
    ops.remove(db, gone_mount, "/a/removed.txt")
    ops.set_xattr(db, gone_mount, "/a/b/file.bin", "user.note", b"x")
    ops.unmount(db, gone_mount)
    return keep, gone, keep_mount


def _count(db: Db, sql: str, **params) -> int:
    return db.connection.execute(sql, params).fetchone()[0]


def _orphans(db: Db) -> dict[str, int]:
    """Rows left behind by a deleted volume: any row naming a node that no
    longer exists, and any pool chunk nothing references."""
    left = {
        table: _count(
            db,
            f"SELECT count(*) FROM {table} "
            f"WHERE {column} NOT IN (SELECT node_id FROM node)",
        )
        for table, column in _NODE_ROWS.items()
    }
    left["content_chunk"] = _count(
        db,
        "SELECT count(*) FROM content_chunk "
        "WHERE chunk_hash NOT IN (SELECT chunk_hash FROM content_version)",
    )
    return {table: n for table, n in left.items() if n}


def test_delete_volume_removes_it_and_leaves_the_other(db, two):
    keep, gone, keep_mount = two
    ops.delete_volume(db, gone.id)

    assert [v.name for v in ops.list_volumes(db)] == ["keep"]
    for table, where in _VOLUME_ROWS.items():
        assert _count(db, f"SELECT count(*) FROM {table} WHERE {where}", v=gone.id) == 0
    assert _orphans(db) == {}
    assert ops.health_check(db) == []
    # the other volume is whole, and still writable through its mount
    assert ops.read_all(db, keep_mount, "/docs/kept.txt") == b"kept" * 3000
    ops.create_entry(db, keep_mount, "/docs/new.txt", b"after")
    assert ops.read_all(db, keep_mount, "/docs/new.txt") == b"after"


def test_delete_volume_keeps_a_chunk_another_volume_also_holds(db):
    keep = ops.create_volume(db, "keep", 4096)
    gone = ops.create_volume(db, "gone", 4096)
    shared, only_gone = b"s" * 4096, b"g" * 4096
    keep_mount = ops.mount(db, keep.id)
    ops.create_entry(db, keep_mount, "/shared.bin", shared)
    gone_mount = ops.mount(db, gone.id)
    ops.create_entry(db, gone_mount, "/shared.bin", shared)
    ops.create_entry(db, gone_mount, "/own.bin", only_gone)
    ops.unmount(db, gone_mount)
    assert _count(db, "SELECT count(*) FROM content_chunk") == 2  # deduplicated

    ops.delete_volume(db, gone.id)

    assert _count(db, "SELECT count(*) FROM content_chunk") == 1
    assert ops.read_all(db, keep_mount, "/shared.bin") == shared


def test_delete_volume_refuses_a_mounted_volume_unless_forced(db, two):
    keep, gone, _ = two
    live = ops.mount(db, gone.id)

    with pytest.raises(errors.MountConflict) as caught:
        ops.delete_volume(db, gone.id)
    assert caught.value.context["conflicting_mount"] == live
    # refused whole: the volume and its content are as they were
    assert {v.name for v in ops.list_volumes(db)} == {"keep", "gone"}
    assert ops.read_all(db, live, "/a/b/file.bin") == b"second version" * 900

    ops.delete_volume(db, gone.id, force=True)
    assert [v.name for v in ops.list_volumes(db)] == ["keep"]
    with pytest.raises(errors.MountInvalid):
        ops.list(db, live, "/")
    assert _orphans(db) == {}


def test_delete_volume_ignores_a_retired_or_expired_mount(db):
    retired = ops.create_volume(db, "retired")
    ops.unmount(db, ops.mount(db, retired.id))
    ops.delete_volume(db, retired.id)

    expired = ops.create_volume(db, "expired")
    ops.mount(db, expired.id, ttl_ms=1)
    time.sleep(0.01)
    ops.delete_volume(db, expired.id)

    assert ops.list_volumes(db) == []


def test_delete_volume_forced_takes_an_open_writers_lock_with_it(db, two):
    _, gone, _ = two
    live = ops.mount(db, gone.id)
    fd = ops.open_write(db, live, "/a/b/file.bin")
    assert _count(db, "SELECT count(*) FROM lock") == 1

    ops.delete_volume(db, gone.id, force=True)

    assert _count(db, "SELECT count(*) FROM lock") == 0
    with pytest.raises(errors.FsError):
        fd.close()  # the lock and the node are gone: nothing is committed
    assert _orphans(db) == {}


def test_delete_volume_unknown_volume_is_not_found(db):
    ops.create_volume(db, "keep")
    with pytest.raises(errors.NotFound):
        ops.delete_volume(db, "00000000-0000-7000-8000-000000000000")
    assert [v.name for v in ops.list_volumes(db)] == ["keep"]


def test_delete_volume_asks_no_pin_and_ends_the_session_cipher(db):
    plain = ops.create_volume(db, "plain")
    plain_mount = ops.mount(db, plain.id)
    ops.create_entry(db, plain_mount, "/readme.txt", b"plain text")
    vault = ops.create_volume(db, "vault", pin=b"1234")
    vault_mount = ops.mount(db, vault.id, pin=b"1234")
    ops.create_entry(db, vault_mount, "/secret.txt", b"sealed")
    assert not isinstance(db.cipher, IdentityCipher)

    ops.delete_volume(db, vault.id, force=True)

    assert [v.name for v in ops.list_volumes(db)] == ["plain"]
    assert _count(db, "SELECT count(*) FROM content_chunk") == 1
    # the connection held the vault's key; it must not outlive the vault
    assert isinstance(db.cipher, IdentityCipher) and db.active_session is None
    assert ops.read_all(db, plain_mount, "/readme.txt") == b"plain text"


def test_delete_volume_of_the_last_volume_leaves_an_empty_file(db):
    only = ops.create_volume(db, "only")
    mount = ops.mount(db, only.id)
    ops.create_entry(db, mount, "/f", b"data")
    ops.unmount(db, mount)

    ops.delete_volume(db, only.id)

    assert ops.list_volumes(db) == []
    for table in ("node", "edge", "mount", "lock", "content", "content_chunk"):
        assert _count(db, f"SELECT count(*) FROM {table}") == 0
    assert ops.health_check(db) == []


def test_delete_volume_frees_the_name(tmp_path):
    with Aloelite(str(tmp_path / "drive.sqlite")) as fs:
        fs.create_volume("keep")
        first = fs.create_volume("gone")
        with pytest.raises(errors.FsError):
            fs.create_volume("gone", ensure_unique=True)

        fs.delete_volume(first.id)

        again = fs.create_volume("gone", ensure_unique=True)
        assert again.id != first.id
        mount = fs.mount("gone")
        mount.create_entry("/fresh.txt", b"a new volume")
        assert mount.read_all("/fresh.txt") == b"a new volume"


def test_delete_volume_on_a_damaged_file_is_corrupt_and_changes_nothing(db, two):
    keep, gone, _ = two
    # damage: a mount of `keep` anchored on a node that belongs to `gone`
    db.connection.execute(
        "INSERT INTO mount (mount_id, volume_id, mount_point, state, created_at, N_m) "
        "VALUES ('stray', :keep, :point, 'unmounted', 0, x'00')",
        {"keep": keep.id, "point": gone.root},
    )
    before = {
        table: _count(db, f"SELECT count(*) FROM {table}")
        for table in ("volume", "node", "edge", "mount", "content_chunk")
    }

    with pytest.raises(errors.Corrupt) as caught:
        ops.delete_volume(db, gone.id)
    assert isinstance(caught.value.__cause__, sqlite3.IntegrityError)

    after = {table: _count(db, f"SELECT count(*) FROM {table}") for table in before}
    assert after == before
    assert not db.connection.in_transaction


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
