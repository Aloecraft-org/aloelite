# ./tests/test_fuse_errno.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
What the FUSE daemon answers for an engine error, and what it logs: EIO is
the one errno that names no cause, so every answer of it leaves a line saying
which operation, on what, and the error behind it (issue #87).

rust/aloelite-fuse/src/errno.rs holds the Rust daemon to the same.
"""

from __future__ import annotations

import errno

import pytest

from aloelite import errors

fuse = pytest.importorskip("aloelite.fuse", reason="pyfuse3 not installed")

LOGGER = "aloelite.fuse"


def test_an_eio_says_what_was_behind_it(caplog):
    def engine_call():
        raise errors.Corrupt("node=abc has no version")

    def mkdir(parent_inode, name):  # the handler is the frame that catches
        try:
            engine_call()
        except Exception as e:
            return fuse._wrap(e)

    with caplog.at_level("ERROR", logger=LOGGER):
        assert mkdir(7, b"state").errno == errno.EIO
    assert caplog.messages == [
        "EIO mkdir parent_inode=7 name=b'state': Corrupt: node=abc has no version"
    ]


def test_an_error_with_no_errno_of_its_own_is_an_eio_and_logged(caplog):
    def getattr(inode):
        try:
            raise RuntimeError("the inode map lost 9")
        except Exception as e:
            return fuse._wrap(e)

    with caplog.at_level("ERROR", logger=LOGGER):
        assert getattr(9).errno == errno.EIO
    assert caplog.messages == [
        "EIO getattr inode=9: RuntimeError: the inode map lost 9"
    ]


def test_no_other_errno_is_logged(caplog):
    def lookup(parent_inode, name):
        try:
            raise errors.NotFound("node=abc")
        except Exception as e:
            return fuse._wrap(e)

    with caplog.at_level("ERROR", logger=LOGGER):
        assert lookup(1, b"gone").errno == errno.ENOENT
    assert caplog.messages == []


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
