# ./manager/httprange.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
manager.httprange — entity tags and byte ranges for a served entry.

One answer to "which bytes does this request want, and of which version",
shared by the JSON download route (api.py) and the WebDAV frontend (dav.py),
so the two cannot drift.

Entry points:
  etag(info)                         the validator for an entry's StatInfo
  parse_etag_list(raw)               an If-Match / If-None-Match / If-Range value
  etag_matches(candidates, current)  RFC 9110 8.8.3.2 comparison
  byte_range(header, size)           one range, or None for "the whole thing"
  if_range_holds(raw, current)       whether a Range may still be honoured
  Unsatisfiable                      raised by byte_range; the caller answers 416

Fan-out: none. Every function is pure; the callers own the response.
"""

from __future__ import annotations

import re

# An entity-tag cannot contain a double quote (RFC 9110 8.8.3: etagc excludes
# it), so scanning for quoted runs is exact. Splitting on commas would NOT be:
# a comma is a legal etagc and may appear inside the quotes.
_ETAG_RE = re.compile(r'(W/)?"([^"]*)"')

# A single range only. See byte_range for why a list is not honoured.
_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


class Unsatisfiable(Exception):
    """The requested range lies outside the entity. Carries the entity size,
    which a 416 owes the client as `Content-Range: bytes */<size>`."""

    def __init__(self, size: int) -> None:
        super().__init__(f"unsatisfiable range for an entity of {size} bytes")
        self.size = size

    @property
    def content_range(self) -> str:
        return f"bytes */{self.size}"


# depth: validators
def etag(info) -> str:
    """A STRONG validator wherever the engine can back one.

    content.version is the CV-3 committed version pointer: it advances on
    every commit, so unlike modified_at -- a clock reading, demonstrably
    capable of aliasing two writes in one tick -- it identifies content
    exactly. That distinction is not cosmetic. If-Match and If-Range both
    require STRONG comparison (RFC 9110 8.8.3.2), and a weak validator can
    never satisfy one, so a weak etag would silently reduce both headers to
    permanent no-ops: every If-Match would 412 and every resumed download
    would restart.

    Containers have no content row and so no version; they fall back to the
    weak form, which is all a collection can honestly offer.
    """
    if info.version is None:
        return f'W/"{info.id}-{info.modified_at}"'
    return f'"{info.id}-{info.version}"'


def parse_etag_list(raw: str) -> str | list[tuple[bool, str]]:
    """An If-Match/If-None-Match value as '*' or [(is_weak, opaque), ...]."""
    if raw.strip() == "*":
        return "*"
    return [(bool(weak), opaque) for weak, opaque in _ETAG_RE.findall(raw)]


def etag_matches(candidates, current: str | None, *, strong: bool) -> bool:
    """RFC 9110 8.8.3.2 comparison. Under STRONG comparison a weak tag on
    either side never matches; under weak comparison only the opaque parts
    are compared."""
    if current is None:
        return False
    found = _ETAG_RE.fullmatch(current.strip())
    if not found:
        return False
    cur_weak, cur_opaque = bool(found.group(1)), found.group(2)
    for weak, opaque in candidates:
        if opaque != cur_opaque:
            continue
        if strong and (weak or cur_weak):
            continue
        return True
    return False


# depth: ranges
def byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    """A single byte range as inclusive (first, last), or None for 'serve
    the whole thing'. Raises Unsatisfiable when the range lies outside the
    entity.

    Multi-range requests are answered with the full body: RFC 7233 lets a
    server ignore a Range it does not want to satisfy, and multipart/
    byteranges buys nothing for the clients that actually range-request
    here (media seeking, resumable downloads, davfs2's read-ahead). A header
    that does not parse is ignored the same way.
    """
    if not header:
        return None
    match = _RANGE_RE.fullmatch(header.strip())
    if match is None:
        return None
    first, last = match.group(1), match.group(2)
    if not first and not last:
        return None
    if not first:  # suffix range: the final N bytes
        length = int(last)
        if length == 0 or size == 0:
            raise Unsatisfiable(size)
        return max(0, size - length), size - 1
    start = int(first)
    end = int(last) if last else size - 1
    if start >= size or start > end:
        raise Unsatisfiable(size)
    return start, min(end, size - 1)


def if_range_holds(raw: str | None, current: str) -> bool:
    """Whether a Range may be honoured given the request's If-Range.

    THE RESUMED-DOWNLOAD CORRUPTION GUARD. A client resuming an interrupted
    transfer sends the validator it started with; if the file changed
    meanwhile, serving the requested range would splice new bytes onto the
    prefix it already holds and produce a corrupt file with no error
    anywhere. Ignoring the Range and sending the whole current entity is the
    RFC 9110 14.2 answer and is never wrong -- only more expensive.

    Comparison is STRONG, and the date form is deliberately not honoured:
    Last-Modified is second-resolution here, so it cannot distinguish a
    same-second change, and treating it as sufficient would reintroduce
    exactly the corruption this guards against.
    """
    if not raw:
        return True
    parsed = parse_etag_list(raw)
    return parsed != "*" and etag_matches(parsed, current, strong=True)


__all__ = [
    "Unsatisfiable",
    "byte_range",
    "etag",
    "etag_matches",
    "if_range_holds",
    "parse_etag_list",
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
