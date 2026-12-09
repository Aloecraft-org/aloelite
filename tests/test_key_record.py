# ./tests/test_key_record.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
An encrypted volume's key record, and what happens when it is not what the
PIN expects (issue #91).

The key record is the five `volume` columns a mount needs besides the PIN:
volume_id, root_node_id, enc_mode, wrapped_key, wrap_nonce. Lose or change
any of them and the volume's content is gone for good. So the file keeps it
twice (volume_key), guards the volume row against any statement that does
not go through the copy, tells damage apart from a wrong PIN, and can put a
record back from the copy or from an export.

The same cases, by the same names, are in
rust/aloelite-cli/tests/key_record.rs.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import time

import pytest

from aloelite import errors, keyrecord
from aloelite.aloelite import Aloelite
from aloelite.cli import main as cli_main

# ---------------------------------------------------------------------------
# surface
# ---------------------------------------------------------------------------

PIN = b"1234"
NEW_PIN = b"5678"
SECRET = b"top secret plaintext"
KEY_RECORD = "volume_id, root_node_id, enc_mode, wrapped_key, wrap_nonce"

# How long the two writers of the soak run, and when one of them is killed.
SOAK_S = 4.0
KILL_AFTER_S = 1.5

# What can happen to one encrypted volume's row: the column, and what it
# becomes (None is NULL, a function takes the value there now, OTHER_NODE is
# a second node of the same volume). Every one of them is refused by the
# schema as written; `_damage` makes them the way a bad page write would,
# past the guards.
OTHER_NODE = object()
BIT_FLIPS = {
    "wrapped_key_bit": ("wrapped_key", lambda key: bytes([key[0] ^ 1]) + key[1:]),
    "wrap_nonce_bit": ("wrap_nonce", lambda nonce: bytes([nonce[0] ^ 1]) + nonce[1:]),
}
MALFORMED = {
    "wrapped_key_null": ("wrapped_key", None),
    "wrapped_key_short": ("wrapped_key", lambda key: key[:10]),
    "wrap_nonce_null": ("wrap_nonce", None),
}
ENC_MODE_NONE = ("enc_mode", "none")
DAMAGE = {
    **BIT_FLIPS,
    **MALFORMED,
    "enc_mode_none": ENC_MODE_NONE,
    "enc_mode_other": ("enc_mode", "random"),
    "root_node_id": ("root_node_id", OTHER_NODE),
}
NEVER_LEGAL = {**DAMAGE, "volume_id": ("volume_id", "another-id")}
# The copy gone, as a file from before it has it; and the copy itself damaged.
NO_COPY = "DELETE FROM volume_key"
COPY_DAMAGED = "UPDATE volume_key SET root_node_id = 'gone'"
# How each backend drops the guards (one trigger holds both on a server).
GUARD_DROPS = {
    "sqlite": (
        "DROP TRIGGER IF EXISTS volume_guard_id",
        "DROP TRIGGER IF EXISTS volume_guard_key",
    ),
    "postgres": ("DROP TRIGGER IF EXISTS volume_guard_key ON volume",),
    "mariadb": ("DROP TRIGGER IF EXISTS volume_guard_key",),
    "mssql": ("DROP TRIGGER IF EXISTS volume_guard_key",),
}

# One writer of the soak: its own process, its own connection, its own volume.
WRITER = """
import os, sys
from aloelite.aloelite import Aloelite
path, name, keep = sys.argv[1], sys.argv[2], int(sys.argv[3])
fs = Aloelite(path)
vid = fs.resolve_volume_name(name)
fs.set_retention_on_delete(vid, keep)
m = fs.mount(vid, pin=b"1234", allow_overlap=True)  # a killed writer leaves its mount
i = 0
while True:
    i += 1
    d = f"/d{i % 5}"
    m.mkdir(d, parents=True, exist_ok=True)
    m.put(f"{d}/f{i % 11}", os.urandom(1 + (i * 7919) % 20000))
    if i % 3 == 0 and m.exists(f"{d}/f{(i + 4) % 11}"):
        m.remove(f"{d}/f{(i + 4) % 11}")
    if i % 10 == 0:
        fs.prune(vid)
        fs.prune_content(vid)
"""


# ---------------------------------------------------------------------------
# depth: fixtures and helpers
# ---------------------------------------------------------------------------
@pytest.fixture
def vault(tmp_path):
    """(path, volume id) of a file with one encrypted volume holding SECRET."""
    path = str(tmp_path / "vault.fs")
    with Aloelite(path) as fs:
        v = fs.create_volume("vault", pin=PIN)
        with fs.mount(v.id, pin=PIN) as m:
            m.mkdir("/dir")
            m.put("/secret.txt", SECRET)
    return path, v.id


def _execute(fs: Aloelite, sql: str, params: dict | None = None):
    """One statement on the store, as any client of it could run one: the
    store's own connection and none of the engine. conftest.py makes named
    binds work on a server store as they do on SQLite."""
    return fs.db.connection.execute(sql, params or {})


def _plain(value):
    return bytes(value) if isinstance(value, (bytearray, memoryview)) else value


def _rows(path: str, sql: str) -> list[tuple]:
    with Aloelite(path) as fs:
        return [tuple(_plain(v) for v in row) for row in _execute(fs, sql).fetchall()]


def _key_records(path: str) -> list[tuple]:
    return _rows(path, f"SELECT {KEY_RECORD} FROM volume ORDER BY volume_id")


def _raw(path: str, change: str | tuple, *, past_guards: bool = False) -> None:
    """Run one change on the store: a statement, or a (column, value) of the
    one encrypted volume's row as the cases above give them."""
    with Aloelite(path) as fs, fs.db.txn():
        if past_guards:
            for drop in GUARD_DROPS[fs.db.backend.name]:
                _execute(fs, drop)
        if isinstance(change, str):
            _execute(fs, change)
            return
        column, value = change
        vid, root, now = (
            _plain(v)
            for v in _execute(
                fs,
                f"SELECT volume_id, root_node_id, {column} FROM volume "
                "ORDER BY created_at, volume_id",
            ).fetchall()[0]  # the fixture's volume: the first one made
        )
        if value is None:
            _execute(
                fs,
                f"UPDATE volume SET {column} = NULL WHERE volume_id = :v",
                {"v": vid},
            )
            return
        if value is OTHER_NODE:
            value = _execute(
                fs,
                "SELECT node_id FROM node WHERE volume_id = :v AND node_id <> :root",
                {"v": vid, "root": root},
            ).fetchone()[0]
        elif callable(value):
            value = value(now)
        _execute(
            fs,
            f"UPDATE volume SET {column} = :value WHERE volume_id = :v",
            {"value": value, "v": vid},
        )


def _damage(path: str, change: str | tuple) -> None:
    """Change the store the way a bad page write would: no guard sees it."""
    _raw(path, change, past_guards=True)


def _refused(path: str):
    """What the store raises for a statement its schema refuses."""
    with Aloelite(path) as fs:
        return fs.db.backend.Error


def _reads_secret(path: str, vid, pin: bytes = PIN) -> bool:
    with Aloelite(path) as fs, fs.mount(vid, pin=pin) as m:
        return m.read_all("/secret.txt") == SECRET


# ---------------------------------------------------------------------------
# the key record does not change under use
# ---------------------------------------------------------------------------
@pytest.mark.sqlite_only
def test_key_record_survives_two_writers_prunes_and_a_kill(tmp_path):
    path = str(tmp_path / "drive.fs")
    with Aloelite(path) as fs:
        fs.create_volume("keep", pin=PIN)
        fs.create_volume("stage", pin=PIN)
    created = _key_records(path)

    def writer(name: str, keep: int) -> subprocess.Popen:
        return subprocess.Popen([sys.executable, "-c", WRITER, path, name, str(keep)])

    procs = {"keep": writer("keep", -1), "stage": writer("stage", 0)}
    try:
        time.sleep(KILL_AFTER_S)
        procs["stage"].send_signal(signal.SIGKILL)  # mid-write, more likely than not
        procs["stage"].wait()
        assert _key_records(path) == created
        procs["stage"] = writer("stage", 0)
        time.sleep(SOAK_S - KILL_AFTER_S)
        for p in procs.values():
            assert p.poll() is None, "a writer died on its own"
    finally:
        for p in procs.values():
            p.kill()
            p.wait()

    assert _key_records(path) == created
    with Aloelite(path) as fs:
        assert fs.health_check() == []
        for v in fs.list_volumes():
            # the killed writers left their mounts behind
            fs.mount(v.id, pin=PIN, allow_overlap=True).unmount()


# ---------------------------------------------------------------------------
# an empty PIN (what a spent pipe or an empty --pin-file reads as)
# ---------------------------------------------------------------------------
def test_an_empty_pin_is_refused_at_create(tmp_path):
    with Aloelite(str(tmp_path / "e.fs")) as fs:
        with pytest.raises((errors.FsError, ValueError)):
            fs.create_volume("vault", pin=b"")
        assert fs.list_volumes() == []


def test_an_empty_new_pin_is_refused_at_change(vault):
    path, vid = vault
    with Aloelite(path) as fs:
        with pytest.raises((errors.FsError, ValueError)):
            fs.change_pin(vid, PIN, b"")
        fs.mount(vid, pin=PIN).unmount()


def test_cli_refuses_an_empty_pin_file(tmp_path, capsys):
    path = str(tmp_path / "c.fs")
    with Aloelite(path):
        pass
    empty = tmp_path / "empty.pin"
    empty.write_bytes(b"\n")
    rc = cli_main(["--pin-file", str(empty), "-f", path, "volume", "create", "vault"])
    assert rc == 1
    assert "the PIN is empty" in capsys.readouterr().err
    with Aloelite(path) as fs:
        assert fs.list_volumes() == []


def test_cli_says_when_a_wrong_pin_was_empty(vault, tmp_path, capsys):
    path, _ = vault
    empty = tmp_path / "empty.pin"
    empty.write_bytes(b"")
    assert cli_main(["--pin-file", str(empty), "-f", path, "pin", "check"]) == 1
    err = capsys.readouterr().err
    assert "wrong PIN" in err and "the PIN is empty" in err


# ---------------------------------------------------------------------------
# a damaged key record is not a wrong PIN
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("case", sorted(BIT_FLIPS))
def test_a_damaged_key_record_is_told_apart_from_a_wrong_pin(vault, case):
    path, vid = vault
    _damage(path, BIT_FLIPS[case])
    with Aloelite(path) as fs:
        with pytest.raises(errors.Corrupt, match="key record damaged"):
            fs.mount(vid, pin=PIN)
        with pytest.raises(errors.Corrupt, match="key record damaged"):
            fs.change_pin(vid, PIN, NEW_PIN)
        with pytest.raises(errors.Corrupt, match="key record damaged"):
            fs.export_key_record(vid)


@pytest.mark.parametrize("case", sorted(MALFORMED))
def test_a_malformed_key_record_is_told_apart_from_a_wrong_pin(vault, case):
    path, vid = vault
    _damage(path, MALFORMED[case])
    with Aloelite(path) as fs:
        with pytest.raises(errors.Corrupt, match="key record damaged"):
            fs.mount(vid, pin=PIN)


def test_a_wrong_pin_on_a_whole_key_record_is_still_a_wrong_pin(vault):
    path, vid = vault
    with Aloelite(path) as fs:
        with pytest.raises(errors.BadKey):
            fs.mount(vid, pin=b"nope")


@pytest.mark.parametrize("case", sorted(DAMAGE))
def test_health_check_names_a_damaged_key_record(vault, case):
    path, vid = vault
    with Aloelite(path) as fs:
        assert fs.health_check() == []
    _damage(path, DAMAGE[case])
    with Aloelite(path) as fs:
        found = [(a.kind, str(a.id)) for a in fs.health_check()]
    assert found == [("key_record_damaged", str(vid))]


def test_a_damaged_copy_does_not_stop_a_mount_and_is_reported(vault):
    path, vid = vault
    _damage(path, COPY_DAMAGED)
    assert _reads_secret(path, vid)  # the volume row still matches the checksum
    with Aloelite(path) as fs:
        assert [a.kind for a in fs.health_check()] == ["key_record_damaged"]
        fs.restore_key_record(vid, PIN)
        assert fs.health_check() == []


# ---------------------------------------------------------------------------
# the schema refuses a key record that does not go through its copy
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("case", sorted(NEVER_LEGAL))
def test_schema_refuses_a_change_no_operation_makes(vault, case):
    path, _ = vault
    before = _key_records(path)
    with pytest.raises(_refused(path)):
        _raw(path, NEVER_LEGAL[case])
    assert _key_records(path) == before


def test_schema_refuses_a_key_on_a_plain_volume(tmp_path):
    path = str(tmp_path / "plain.fs")
    with Aloelite(path) as fs:
        fs.create_volume("plain")
    for change in (
        ("enc_mode", "convergent"),
        ("wrapped_key", bytes(keyrecord.WRAPPED_KEY_LEN)),
        ("wrap_nonce", bytes(keyrecord.WRAP_NONCE_LEN)),
    ):
        with pytest.raises(_refused(path)):
            _raw(path, change)


def test_an_encrypted_volume_marked_plain_does_not_serve_ciphertext(vault):
    path, vid = vault
    _damage(path, ENC_MODE_NONE)
    with Aloelite(path) as fs:
        # before the copy: the mount opened without a PIN and the read
        # returned the stored ciphertext as the file's content, with no error
        with pytest.raises(errors.Corrupt, match="marked unencrypted"):
            fs.mount(vid)
        with pytest.raises(errors.Corrupt, match="marked unencrypted"):
            fs.mount(vid, pin=PIN)


# ---------------------------------------------------------------------------
# putting a key record back: the file's own copy, or an export
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("case", sorted(DAMAGE))
def test_repair_puts_the_copy_back(vault, case):
    path, vid = vault
    created = _key_records(path)
    _damage(path, DAMAGE[case])
    with Aloelite(path) as fs:
        with pytest.raises(errors.BadKey):
            fs.restore_key_record(vid, b"nope")
        fs.restore_key_record(vid, PIN)
        assert fs.health_check() == []
    assert _key_records(path) == created
    assert _reads_secret(path, vid)


def test_import_puts_an_export_back_when_both_copies_are_gone(vault):
    path, vid = vault
    created = _key_records(path)
    with Aloelite(path) as fs:
        export = fs.export_key_record(vid)
    _damage(path, BIT_FLIPS["wrapped_key_bit"])
    _damage(path, NO_COPY)
    with Aloelite(path) as fs:
        with pytest.raises(errors.BadKey):  # the row is whole, and wrong
            fs.restore_key_record(vid, PIN)
        with pytest.raises(errors.BadKey):
            fs.restore_key_record(vid, b"nope", export)
        fs.restore_key_record(vid, PIN, export)
        assert fs.health_check() == []
    assert _key_records(path) == created
    assert _reads_secret(path, vid)


def test_an_export_is_a_checked_document(vault, tmp_path):
    path, vid = vault
    with Aloelite(path) as fs:
        export = fs.export_key_record(vid)
        other = fs.create_volume("other", pin=PIN)
        plain = fs.create_volume("plain")
        record = keyrecord.decode(export)
        assert record.volume_id == str(vid) and keyrecord.encode(record) == export
        with pytest.raises(ValueError, match="checksum"):
            fs.restore_key_record(vid, PIN, export.replace(b"convergent", b"random"))
        with pytest.raises(ValueError, match="not a key export"):
            fs.restore_key_record(vid, PIN, b"1234")
        with pytest.raises(ValueError, match="of volume"):
            fs.restore_key_record(other.id, PIN, export)
        with pytest.raises(errors.EncryptionRequired):
            fs.export_key_record(plain.id)
        with pytest.raises(errors.NotFound):
            fs.export_key_record("no-such-volume")
    assert _reads_secret(path, vid)


def test_an_export_from_before_a_pin_change_brings_the_old_pin_back(vault):
    path, vid = vault
    with Aloelite(path) as fs:
        export = fs.export_key_record(vid)
        fs.change_pin(vid, PIN, NEW_PIN)
        with pytest.raises(errors.BadKey):
            fs.mount(vid, pin=PIN)
        fs.restore_key_record(vid, PIN, export)
        with pytest.raises(errors.BadKey):
            fs.mount(vid, pin=NEW_PIN)
    assert _reads_secret(path, vid)


# ---------------------------------------------------------------------------
# the key log
# ---------------------------------------------------------------------------
def test_every_write_of_the_key_record_is_logged(vault):
    path, vid = vault
    with Aloelite(path) as fs:
        export = fs.export_key_record(vid)
        fs.change_pin(vid, PIN, NEW_PIN)
        with pytest.raises(errors.BadKey):
            fs.change_pin(vid, PIN, NEW_PIN)  # refused: nothing to log
        fs.restore_key_record(vid, PIN, export)
        events = fs.list_key_events(vid)
        assert [e.op for e in events] == ["create", "change_pin", "restore"]
        assert events[0].checksum == events[2].checksum != events[1].checksum
        assert events[0].checksum == keyrecord.decode(export).digest.hex()
        assert all(e.actor.startswith("python/") for e in events)
        assert events == sorted(events, key=lambda e: e.created_at)
        assert fs.list_key_events(fs.create_volume("plain").id) == []


def test_delete_volume_takes_the_copy_and_the_log_with_it(vault):
    path, vid = vault
    with Aloelite(path) as fs:
        fs.delete_volume(vid)
    assert _rows(path, "SELECT count(*) FROM volume_key") == [(0,)]
    assert _rows(path, "SELECT count(*) FROM key_event") == [(0,)]


def test_a_volume_from_before_the_copy_is_adopted_at_its_first_mount(vault):
    path, vid = vault
    _damage(path, NO_COPY)  # as an era-5 file has it
    with Aloelite(path) as fs:
        assert fs.health_check() == []
        with pytest.raises(errors.BadKey):
            fs.mount(vid, pin=b"nope")
        assert _rows(path, "SELECT count(*) FROM volume_key") == [(0,)]
        fs.mount(vid, pin=PIN).unmount()
        assert [e.op for e in fs.list_key_events(vid)] == ["create", "adopt"]
    assert _rows(path, f"SELECT {KEY_RECORD} FROM volume_key") == _key_records(path)
    _damage(path, BIT_FLIPS["wrapped_key_bit"])
    with Aloelite(path) as fs:
        with pytest.raises(errors.Corrupt):
            fs.mount(vid, pin=PIN)


# ---------------------------------------------------------------------------
# the CLI: key export, import, repair, log
# ---------------------------------------------------------------------------
def test_cli_key_export_import_repair_and_log(vault, tmp_path, capsys):
    path, vid = vault
    pin = tmp_path / "pin"
    pin.write_bytes(PIN + b"\n")
    wrong = tmp_path / "wrong"
    wrong.write_bytes(b"nope\n")
    out = tmp_path / "vault.key"

    def run(*argv: str, pin_file=pin) -> tuple[int, str, str]:
        rc = cli_main(["--pin-file", str(pin_file), "-f", path, *argv])
        captured = capsys.readouterr()
        return rc, captured.out, captured.err

    assert run("key", "export", str(out))[0] == 0
    assert out.stat().st_mode & 0o777 == 0o600
    rc, printed, _ = run("key", "export")
    assert rc == 0 and printed.encode() == out.read_bytes()

    _damage(path, BIT_FLIPS["wrapped_key_bit"])
    rc, _, err = run("pin", "check")
    assert rc == 1 and "key record damaged" in err and "wrong PIN" not in err
    rc, _, err = run("key", "repair", pin_file=wrong)
    assert rc == 1 and "wrong PIN" in err and "nothing was changed" in err
    assert run("key", "repair")[0] == 0
    assert run("pin", "check")[0] == 0

    _damage(path, MALFORMED["wrapped_key_null"])
    _damage(path, NO_COPY)
    rc, _, err = run("key", "repair")
    assert rc == 1 and "corrupt" in err
    assert run("key", "import", str(out))[0] == 0
    assert _reads_secret(path, vid)

    rc, printed, _ = run("key", "log")
    assert rc == 0
    assert [line.split()[2] for line in printed.splitlines()] == [
        "create",
        "restore",
        "restore",
    ]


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
