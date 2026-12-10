# ./tests/test_fuse_overlay.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
The Python daemon's dirty-extent overlay (`aloelite.fuse._OpenFile`), driven
directly against a volume, no kernel. The live-mount behaviour is in
test_fuse_mount.py; this pins what a flush commits, which a mount cannot see.
Mirrors the overlay unit tests in rust/aloelite-fuse/src/overlay.rs.
"""

from __future__ import annotations

import random
import time

import pytest

from aloelite import errors
from aloelite.aloelite import Aloelite

fuse = pytest.importorskip("aloelite.fuse", reason="pyfuse3 not installed")


@pytest.fixture
def m(tmp_path):
    with Aloelite(str(tmp_path / "o.fs")) as fs:
        vol = fs.create_volume("data")
        with fs.mount(vol.id) as mount:
            yield mount


def test_a_flush_of_scattered_extents_is_one_version(m):
    """A database checkpoint: many small writes far apart, then one fsync.
    Each extent used to land as its own write_range, so its own version."""
    m.put("/f", b"." * (64 << 10))
    before = m.stat("/f").version
    of = fuse._OpenFile(m, m.stat("/f").id)
    for i in range(200):
        of.write(i * 300, b"W")
    of.flush()
    assert m.stat("/f").version == before + 1
    got = m.read_all("/f")
    assert all(got[i * 300] == ord("W") for i in range(200))
    assert got.count(b"W") == 200


def test_a_refused_flush_keeps_the_dirty_bytes(m):
    """All or nothing: when the commit is refused, nothing lands and the
    extents stay buffered for the next attempt."""
    m.put("/f", b"0123456789")
    of = fuse._OpenFile(m, m.stat("/f").id)
    of.write(2, b"XY")
    of.write(8, b"Z")
    m.remove("/f")
    with pytest.raises(errors.NotFound):
        of.flush()
    assert of.extents and of.dirty


def test_random_writes_match_a_plain_buffer_and_keep_the_extents_canonical(m):
    """Every merge case (inside, overlapping either end, adjacent, spanning
    several extents, past EOF) checked against a bytearray model, and the
    extents stay sorted with at least one byte between neighbours."""
    rng = random.Random(96)
    m.put("/f", b"")
    of = fuse._OpenFile(m, m.stat("/f").id)
    model = bytearray()
    for _ in range(3000):
        off = rng.randrange(0, 1 << 16)
        data = bytes([rng.randrange(256)]) * rng.choice((1, 7, 512, 4096))
        of.write(off, data)
        if len(model) < off + len(data):
            model.extend(bytes(off + len(data) - len(model)))
        model[off : off + len(data)] = data
        ext = of.extents
        assert all(a + len(b) < c for (a, b), (c, _) in zip(ext, ext[1:]))
        assert of.dirty == sum(len(b) for _, b in ext)
    assert of.size == len(model)
    for _ in range(200):
        off = rng.randrange(0, len(model))
        assert of.read(off, 9000) == bytes(model[off : off + 9000])
    of.flush()
    assert m.read_all("/f") == bytes(model)


def test_a_database_load_costs_no_more_per_write_as_extents_pile_up(m):
    """Issue #96: pgbench's load stalled the Python daemon for minutes
    because each write rebuilt the extent list and copied the extent it
    extended. Thousands of scattered pages plus a sequential run, below the
    flush threshold, must stay cheap. The bound is loose on purpose: the old
    overlay took minutes here."""
    m.put("/f", b"")
    of = fuse._OpenFile(m, m.stat("/f").id)
    page = b"p" * 8192
    t0 = time.monotonic()
    for i in range(1500):  # scattered: every other page
        of.write(2 * i * 8192, page)
    for i in range(2000):  # sequential, one growing extent
        of.write((4000 + i) * 8192, page)
    assert time.monotonic() - t0 < 5
    assert len(of.extents) == 1501
    assert of.dirty == 3500 * 8192


def test_create_takes_a_chunk_size_and_an_existing_volume_keeps_its_own(tmp_path):
    """--chunk-size reaches the volume --create makes; CV-1 fixes it there, so
    naming a different size for a volume that exists is refused."""
    with Aloelite(str(tmp_path / "c.fs")) as fs:
        vid = fuse._find_or_create_volume(fs, "db", create=True, chunk_size=65536)
        assert fs.db.chunk_size_of(vid) == 65536
        same = fuse._find_or_create_volume(fs, "db", create=True, chunk_size=65536)
        assert same == vid
        assert fuse._find_or_create_volume(fs, "db", create=True) == vid
        with pytest.raises(fuse.ChunkSizeFixed):
            fuse._find_or_create_volume(fs, "db", create=True, chunk_size=16384)
        plain = fuse._find_or_create_volume(fs, "plain", create=True)
        assert fs.db.chunk_size_of(plain) == 1 << 20


def test_mount_retention_settings_reach_the_volume_and_a_prune_enforces_them(tmp_path):
    """--retention / --retention-on-delete are volume settings the daemon
    writes before mounting; --prune-every runs _prune_once on a timer."""
    with Aloelite(str(tmp_path / "r.fs")) as fs:
        vid = fuse._find_or_create_volume(fs, "db", create=True, chunk_size=4)

        def settings():
            v = fs.list_volumes()[0]
            return v.retention, v.retention_on_delete

        fuse._apply_retention(fs, vid, None, None)  # not asked: left alone
        assert settings() == (None, 1)
        fuse._apply_retention(fs, vid, 1, 0)
        with fs.mount(vid) as m:
            m.put("/kept", b"aaaa")
            m.put("/kept", b"bbbb")
            m.put("/gone", b"cccc")
            m.remove("/gone")
            fuse._prune_once(fs, vid)
            assert m.read_all("/kept") == b"bbbb"
        rows = fs.db.connection.execute(
            "SELECT (SELECT count(*) FROM content_version), "
            "(SELECT count(*) FROM content_chunk), "
            "(SELECT count(*) FROM node WHERE type = 'entry')"
        ).fetchone()
        assert tuple(rows) == (1, 1, 1)
        fuse._apply_retention(fs, vid, -1, -1)  # "all" clears the default
        assert settings() == (None, -1)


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
