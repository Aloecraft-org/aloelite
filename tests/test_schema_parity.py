# ./tests/test_schema_parity.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
Every backend's schema script declares the same store: the same tables with
the same columns in the same order, and the same views. A change made to
sql/schema.sql and not to another dialect's file fails here, before a
database is involved.

Read from the script text, so it runs without any server.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SQL = Path(__file__).resolve().parent.parent / "aloelite" / "sql"
REFERENCE = "schema.sql"
DIALECTS = sorted(p.name for p in SQL.glob("schema.*.sql"))

# Indexes a dialect adds for its own planner are its own business; the
# reference's must all be there.
# A dialect may have to quote a name that is a reserved word to it.
# One has no IF NOT EXISTS and guards the statement instead.
_TABLE = re.compile(r"CREATE TABLE (?:IF NOT EXISTS )?`?(\w+)`? \((.*?)\n\)", re.S)
_VIEW = re.compile(r"CREATE (?:OR REPLACE |OR ALTER )?VIEW (?:IF NOT EXISTS )?(\w+) AS")
_INDEX = re.compile(r"CREATE INDEX (?:IF NOT EXISTS )?(\w+)\s+ON `?(\w+)`? \(([^)]*)\)")
_CONSTRAINT = ("PRIMARY", "UNIQUE", "CHECK", "FOREIGN", "CONSTRAINT")


def _without_comments(script: str) -> str:
    return re.sub(r"--[^\n]*", "", script)


def _tables(script: str) -> dict[str, list[str]]:
    out = {}
    for name, body in _TABLE.findall(_without_comments(script)):
        columns = []
        for line in body.split("\n"):
            word = line.strip().split(" ")[0]
            if word and not word.startswith(_CONSTRAINT) and line.startswith("  "):
                if re.match(r"^  \w", line):  # a continuation line is indented further
                    columns.append(word.lower())
        out[name] = columns
    return out


def _views(script: str) -> set[str]:
    return set(_VIEW.findall(_without_comments(script)))


def _indexes(script: str) -> dict[str, tuple[str, str]]:
    return {
        name: (table, re.sub(r"\s+", "", columns))
        for name, table, columns in _INDEX.findall(_without_comments(script))
    }


def test_the_reference_schema_is_read_at_all():
    reference = (SQL / REFERENCE).read_text()
    assert len(_tables(reference)) == 12
    assert "node_id" in _tables(reference)["node"]
    assert "directory_listing" in _views(reference)


@pytest.mark.parametrize("dialect", DIALECTS)
def test_a_dialect_declares_the_reference_tables_columns_and_views(dialect):
    reference = (SQL / REFERENCE).read_text()
    other = (SQL / dialect).read_text()
    assert _tables(other) == _tables(reference)
    assert _views(other) == _views(reference)
    theirs = _indexes(other)
    for name, shape in _indexes(reference).items():
        assert theirs.get(name) == shape, name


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
