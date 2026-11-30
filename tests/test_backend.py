# ./tests/test_backend.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
The storage backend seam (aloelite/backends/): which backend a database
reference names, and how a template's `dialects:` override is chosen.
"""

import sys
from pathlib import Path

import pytest

from aloelite import Aloelite
from aloelite.backends import BACKENDS, Backend, backend_for, is_file, printable
from aloelite.backends.sqlite import SqliteBackend
from aloelite.db import Templates
from aloelite.errors import Unsupported


@pytest.mark.parametrize(
    "ref",
    [
        ":memory:",
        "volumes.aloelite",
        "/var/lib/aloelite/a.fs",
        "C:\\data\\a.fs",
        "C:/data/a.fs",
        "sqlite:///tmp/a.fs",
        Path("relative/a.fs"),
    ],
)
def test_a_reference_with_no_other_scheme_is_sqlite(ref):
    assert isinstance(backend_for(ref), SqliteBackend)


def test_a_reference_is_printed_without_its_password():
    assert printable("postgresql://me:s3cret@db/x") == "postgresql://me:***@db/x"
    assert printable("postgresql://db/x?password=s3cret&a=1") == (
        "postgresql://db/x?password=***&a=1"
    )
    assert printable("/var/lib/a:b@c.fs") == "/var/lib/a:b@c.fs"
    assert printable("postgresql://me@db/x") == "postgresql://me@db/x"
    assert printable("mariadb://me:s3cret@db:3306/x") == "mariadb://me:***@db:3306/x"


def test_only_a_file_reference_is_a_file():
    assert is_file("a.fs") and is_file("sqlite:///tmp/a.fs")
    assert not is_file(":memory:") and not is_file("postgresql://db/x")


def test_an_unknown_scheme_is_refused_by_name():
    with pytest.raises(ValueError, match="oracle"):
        backend_for("oracle://host/db")


def test_every_registered_backend_loads_or_names_the_extra_it_needs():
    for key in BACKENDS:
        try:
            backend = backend_for(f"{key}://x")
        except Unsupported as missing:  # its driver is an optional dependency
            assert "pip install 'aloelite[" in str(missing)
            continue
        assert isinstance(backend, Backend)
        assert backend.name in BACKENDS


@pytest.mark.parametrize(
    "driver, module, extra, ref",
    [
        ("psycopg", "postgres", "postgres", "postgresql://host/db"),
        ("pymysql", "mariadb", "mariadb", "mariadb://host/db"),
    ],
)
def test_a_backend_without_its_driver_says_which_extra_installs_it(
    monkeypatch, driver, module, extra, ref
):
    monkeypatch.setitem(sys.modules, driver, None)  # importing it now fails
    monkeypatch.delitem(sys.modules, f"aloelite.backends.{module}", raising=False)
    with pytest.raises(Unsupported, match=rf"aloelite\[{extra}\]"):
        backend_for(ref)


def test_a_dialect_override_wins_only_for_its_backend(tmp_path):
    spec = tmp_path / "t.yaml"
    spec.write_text(
        "meta: {version: 3}\n"
        "resolution:\n"
        "  plain: {sql: 'SELECT 1'}\n"
        "  split:\n"
        "    sql: 'SELECT 2'\n"
        "    dialects: {postgres: 'SELECT 3'}\n"
    )
    default = Templates.load(spec)
    postgres = Templates.load(spec, "postgres")
    assert default.sql("resolution.split") == "SELECT 2"
    assert postgres.sql("resolution.split") == "SELECT 3"
    assert postgres.sql("resolution.plain") == "SELECT 1"


def test_the_sqlite_scheme_is_a_bare_path_spelled_out(tmp_path):
    with Aloelite(f"sqlite://{tmp_path}/a.fs") as fs:
        fs.create_volume("v")
    assert (tmp_path / "a.fs").exists()


def test_compact_runs_outside_a_transaction(tmp_path):
    with Aloelite(tmp_path / "a.fs") as fs:
        fs.db.compact()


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
