# ./aloelite/keyrecord.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
The key record of an encrypted volume: the five fields a mount needs besides
the PIN. Pure; no DB. operations.py reads and writes the rows, this module
says what a record is, when one can be trusted, and how one travels in a
file. rust/aloelite-core/src/keyrecord.rs mirrors it and the two must agree
byte for byte (conformance/vectors/format-v1.json, `key_record`).

Surface:
    KeyRecord                     the five fields; .digest, .well_formed
    damage(primary, copy, digest) why the volume row cannot be trusted, or None
    encode(record) -> bytes       the export document (`aloelite key export`)
    decode(data) -> KeyRecord     the reverse; ValueError says what is wrong

Format constants (changing any one makes every existing export and every
stored digest unreadable):
    FORMAT, VERSION               what an export document calls itself
    WRAPPED_KEY_LEN, WRAP_NONCE_LEN
    ENC_MODES                     the modes an encrypted volume can have
    DIGEST_DOMAIN                 domain separation of the checksum

The checksum is SHA-256 over DIGEST_DOMAIN and the five fields, each behind
its length as four big-endian bytes, in the order of KeyRecord. It detects
damage. It is not a MAC: the PIN is what authenticates a record.
"""

from __future__ import annotations

import hashlib
import json
from typing import NamedTuple

FORMAT = "aloelite-key-record"
VERSION = 1
WRAPPED_KEY_LEN = 48  # a 32-byte key and its 16-byte Poly1305 tag
WRAP_NONCE_LEN = 12
ENC_MODES = ("convergent", "random")
DIGEST_DOMAIN = b"aloelite-key-record-v1"

# The reasons `damage` gives. Each ends by saying what repairs it: the
# operation, and the CLI verb that calls it.
DAMAGE_PLAIN_WITH_KEY = (
    "the volume is marked unencrypted but the file holds a key for it; "
    "restore_key_record (`aloelite key repair`) with the PIN puts the record back"
)
DAMAGE_NO_COPY = (
    "the key record is not whole and the file holds no copy of it; "
    "restore_key_record (`aloelite key import`) with a key export puts it back"
)
DAMAGE_COPY_INTACT = (
    "the key record differs from its copy in the file, and the copy is intact; "
    "restore_key_record (`aloelite key repair`) with the PIN repairs it"
)
DAMAGE_BOTH = (
    "the key record and its copy in the file are both damaged; "
    "restore_key_record (`aloelite key import`) with a key export puts it back"
)


class KeyRecord(NamedTuple):
    """One volume's key record, as stored: nothing here is secret without
    the PIN, and nothing here is usable with a different volume or root (both
    ids are the Argon2id salt)."""

    volume_id: str | None
    root_node_id: str | None
    enc_mode: str | None
    wrapped_key: bytes | None
    wrap_nonce: bytes | None

    @property
    def well_formed(self) -> bool:
        return (
            isinstance(self.volume_id, str)
            and isinstance(self.root_node_id, str)
            and self.enc_mode in ENC_MODES
            and isinstance(self.wrapped_key, bytes)
            and len(self.wrapped_key) == WRAPPED_KEY_LEN
            and isinstance(self.wrap_nonce, bytes)
            and len(self.wrap_nonce) == WRAP_NONCE_LEN
        )

    @property
    def digest(self) -> bytes:
        """The checksum of a well-formed record (32 bytes)."""
        h = hashlib.sha256(DIGEST_DOMAIN)
        for field in (
            self.volume_id.encode(),
            self.root_node_id.encode(),
            self.enc_mode.encode(),
            self.wrapped_key,
            self.wrap_nonce,
        ):
            h.update(len(field).to_bytes(4, "big"))
            h.update(field)
        return h.digest()


def damage(
    primary: KeyRecord, copy: KeyRecord | None, copy_digest: bytes | None
) -> str | None:
    """Why the volume row's record cannot be trusted, or None when it can.

    `primary` is the volume row, `copy` and `copy_digest` its volume_key row
    (both None when there is none). The row is trusted when it equals the
    copy or matches the copy's checksum: either says two places in the file
    agree on it. With no copy (a volume encrypted before era 6 and not
    mounted since) a whole record is all there is to go on, and the PIN
    decides.
    """
    if primary.enc_mode == "none":
        has_key = primary.wrapped_key is not None or primary.wrap_nonce is not None
        return DAMAGE_PLAIN_WITH_KEY if has_key or copy is not None else None
    if copy is None:
        return None if primary.well_formed else DAMAGE_NO_COPY
    if primary.well_formed and (primary == copy or primary.digest == copy_digest):
        return None
    intact = copy.well_formed and copy.digest == copy_digest
    return DAMAGE_COPY_INTACT if intact else DAMAGE_BOTH


# ---------------------------------------------------------------------------
# depth: the export document
# ---------------------------------------------------------------------------
def encode(record: KeyRecord) -> bytes:
    """The record as a small JSON document: the fields in a fixed order,
    blobs in lowercase hex, two-space indent, one trailing newline."""
    doc = {
        "format": FORMAT,
        "version": VERSION,
        "volume_id": record.volume_id,
        "root_node_id": record.root_node_id,
        "enc_mode": record.enc_mode,
        "wrapped_key": record.wrapped_key.hex(),
        "wrap_nonce": record.wrap_nonce.hex(),
        "checksum": record.digest.hex(),
    }
    return (json.dumps(doc, indent=2) + "\n").encode()


def decode(data: bytes) -> KeyRecord:
    try:
        doc = json.loads(data)
    except ValueError:
        raise ValueError("not a key export: not JSON") from None
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ValueError(f"not a key export: no format {FORMAT!r}")
    if doc.get("version") != VERSION:
        raise ValueError(
            f"key export version {doc.get('version')!r}; this build reads {VERSION}"
        )
    try:
        record = KeyRecord(
            volume_id=doc["volume_id"],
            root_node_id=doc["root_node_id"],
            enc_mode=doc["enc_mode"],
            wrapped_key=bytes.fromhex(doc["wrapped_key"]),
            wrap_nonce=bytes.fromhex(doc["wrap_nonce"]),
        )
        checksum = bytes.fromhex(doc["checksum"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("key export is missing a field or holds a bad one") from None
    if not record.well_formed:
        raise ValueError("key export does not hold a whole key record")
    if record.digest != checksum:
        raise ValueError("key export is damaged: its checksum does not match")
    return record


__all__ = [
    "KeyRecord",
    "damage",
    "encode",
    "decode",
    "FORMAT",
    "VERSION",
    "WRAPPED_KEY_LEN",
    "WRAP_NONCE_LEN",
    "ENC_MODES",
    "DIGEST_DOMAIN",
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
