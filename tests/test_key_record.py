# ./tests/test_key_record.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
An encrypted volume's key record, and what happens when it is not what the
PIN expects (issue #91).

The key record is the five `volume` columns a mount needs besides the PIN:
volume_id, root_node_id, enc_mode, wrapped_key, wrap_nonce. Lose or change
any of them and the volume's content is gone for good.

Every test here states what SHOULD hold. The ones marked KNOWN_GAP do not
hold today: they characterize the issue ahead of a fix, and `strict` turns
each into a failure the day its fix lands, so the mark comes off then. The
same cases, by the same names, are in rust/aloelite-cli/tests/key_record.rs.
"""

from __future__ import annotations

import signal
import sqlite3
import subprocess
import sys
import time

import pytest

from aloelite import errors
from aloelite.aloelite import Aloelite
from aloelite.cli import main as cli_main

# ---------------------------------------------------------------------------
# surface
# ---------------------------------------------------------------------------

PIN = b"1234"
SECRET = b"top secret plaintext"
KEY_RECORD = "volume_id, root_node_id, enc_mode, wrapped_key, wrap_nonce"

# How long the two writers of the soak run, and when one of them is killed.
SOAK_S = 4.0
KILL_AFTER_S = 1.5

KNOWN_GAP = pytest.mark.xfail(strict=True, reason="issue #91: not built yet")

# What the raw statements below do to one encrypted volume's row. `:other`
# is a second node of the same volume.
DAMAGE = {
    "wrapped_key_bit": "UPDATE volume SET wrapped_key = :flipped_key",
    "wrap_nonce_bit": "UPDATE volume SET wrap_nonce = :flipped_nonce",
}
MALFORMED = {
    "wrapped_key_null": "UPDATE volume SET wrapped_key = NULL",
    "wrapped_key_short": "UPDATE volume SET wrapped_key = substr(wrapped_key, 1, 10)",
    "wrap_nonce_null": "UPDATE volume SET wrap_nonce = NULL",
}
NEVER_LEGAL = {
    **MALFORMED,
    "enc_mode_none": "UPDATE volume SET enc_mode = 'none'",
    "volume_id": "UPDATE volume SET volume_id = 'another-id'",
    "root_node_id": "UPDATE volume SET root_node_id = :other",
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


def _key_records(path: str) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            f"SELECT {KEY_RECORD} FROM volume ORDER BY volume_id"
        ).fetchall()
    finally:
        conn.close()


def _raw(path: str, statement: str) -> None:
    """Run one statement on the file as any SQLite client could."""
    conn = sqlite3.connect(path)
    try:
        key, nonce, root = conn.execute(
            "SELECT wrapped_key, wrap_nonce, root_node_id FROM volume"
        ).fetchone()
        other = conn.execute(
            "SELECT node_id FROM node WHERE node_id <> ?", (root,)
        ).fetchone()[0]
        params = {
            "flipped_key": bytes([key[0] ^ 1]) + key[1:],
            "flipped_nonce": bytes([nonce[0] ^ 1]) + nonce[1:],
            "other": other,
        }
        used = {k: v for k, v in params.items() if f":{k}" in statement}
        conn.execute(statement, used)
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# the key record does not change under use (holds today)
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
        for v in fs.list_volumes():
            # the killed writers left their mounts behind
            fs.mount(v.id, pin=PIN, allow_overlap=True).unmount()


# ---------------------------------------------------------------------------
# an empty PIN (what a spent pipe or an empty --pin-file reads as)
# ---------------------------------------------------------------------------
@KNOWN_GAP
def test_an_empty_pin_is_refused_at_create(tmp_path):
    with Aloelite(str(tmp_path / "e.fs")) as fs:
        with pytest.raises((errors.FsError, ValueError)):
            fs.create_volume("vault", pin=b"")
        assert fs.list_volumes() == []


@KNOWN_GAP
def test_an_empty_new_pin_is_refused_at_change(vault):
    path, vid = vault
    with Aloelite(path) as fs:
        with pytest.raises((errors.FsError, ValueError)):
            fs.change_pin(vid, PIN, b"")
        fs.mount(vid, pin=PIN).unmount()


@KNOWN_GAP
def test_cli_refuses_an_empty_pin_file(tmp_path):
    path = str(tmp_path / "c.fs")
    with Aloelite(path):
        pass
    empty = tmp_path / "empty.pin"
    empty.write_bytes(b"\n")
    rc = cli_main(["--pin-file", str(empty), "-f", path, "volume", "create", "vault"])
    assert rc != 0
    with Aloelite(path) as fs:
        assert fs.list_volumes() == []


# ---------------------------------------------------------------------------
# a damaged key record is not a wrong PIN
# ---------------------------------------------------------------------------
@KNOWN_GAP
@pytest.mark.sqlite_only
@pytest.mark.parametrize("case", sorted(DAMAGE))
def test_a_damaged_key_record_is_told_apart_from_a_wrong_pin(vault, case):
    path, vid = vault
    _raw(path, DAMAGE[case])
    with Aloelite(path) as fs:
        with pytest.raises(errors.FsError) as refused:
            fs.mount(vid, pin=PIN)
        assert not isinstance(refused.value, errors.BadKey)


@KNOWN_GAP
@pytest.mark.sqlite_only
@pytest.mark.parametrize("case", sorted(MALFORMED))
def test_a_malformed_key_record_is_told_apart_from_a_wrong_pin(vault, case):
    path, vid = vault
    _raw(path, MALFORMED[case])
    with Aloelite(path) as fs:
        with pytest.raises(errors.FsError) as refused:
            fs.mount(vid, pin=PIN)
        assert not isinstance(refused.value, errors.BadKey)


@KNOWN_GAP
@pytest.mark.sqlite_only
@pytest.mark.parametrize("case", sorted(MALFORMED))
def test_health_check_names_a_malformed_key_record(vault, case):
    path, vid = vault
    _raw(path, MALFORMED[case])
    with Aloelite(path) as fs:
        assert [str(a.id) for a in fs.health_check()] == [str(vid)]


# ---------------------------------------------------------------------------
# the schema refuses what no operation ever does
# ---------------------------------------------------------------------------
@KNOWN_GAP
@pytest.mark.sqlite_only
@pytest.mark.parametrize("case", sorted(NEVER_LEGAL))
def test_schema_refuses_a_change_no_operation_makes(vault, case):
    path, _ = vault
    before = _key_records(path)
    with pytest.raises(sqlite3.DatabaseError):
        _raw(path, NEVER_LEGAL[case])
    assert _key_records(path) == before


@KNOWN_GAP
@pytest.mark.sqlite_only
def test_an_encrypted_volume_marked_plain_does_not_serve_ciphertext(vault):
    path, vid = vault
    _raw(path, NEVER_LEGAL["enc_mode_none"])
    with Aloelite(path) as fs:
        # today: the mount opens without a PIN and the read returns the
        # stored ciphertext as the file's content, with no error
        with pytest.raises(errors.FsError):
            with fs.mount(vid) as m:
                m.read_all("/secret.txt")


@KNOWN_GAP
@pytest.mark.sqlite_only
def test_deep_verify_reports_ciphertext_in_a_volume_marked_plain(vault):
    path, vid = vault
    _raw(path, NEVER_LEGAL["enc_mode_none"])
    with Aloelite(path) as fs:
        try:
            m = fs.mount(vid)
        except errors.FsError:
            return  # refusing the mount is as good
        with m:
            assert not m.verify(deep=True).ok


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
