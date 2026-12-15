# ./manager/events.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
manager.events — what happened through the drive manager, and who did it.

A small, append-only history in the manager's own database (statedb.py),
never in a drive: looking at a drive must not change it. Each event keeps the
names of the volume and drive as they were, so the history still reads after
either is renamed or deleted.

What is not here: anything done without the JSON API (a program writing
through a FUSE mount, a WebDAV client and an S3 client are not seen), and
changes to single files, which would bury everything else. An upload is one
event however many files it holds.

Entry points:
  Events(db, keep=100_000)
  Events.record(kind, user=, volume=, drive=, subject=, detail=)
  Events.note(kind, ...)           record() for work that is already done
  Events.page(before=, limit=, kind=, volume=, drive=, user=)
  labels()                         kind -> its short label, for a filter

Configurable values:
  KINDS                            every kind of event
  PAGE_DEFAULT, PAGE_MAX           rows in one page of history
  PRUNE_EVERY                      inserts between two trims to `keep` rows

Fan-out: KINDS. A new kind is one line there and one record() where it
happens. "Shared" arrives with access control, which has nothing to record
yet.

A kind that someone who is not signed in can cause must be bounded, or they
can push the real history out of the `keep` rows. The one such kind,
user.sign_in_paused, happens at most once per account per pause.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass

from aloelite._sqlite import sqlite3

from .statedb import StateDb

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Kind:
    label: str  # the filter's entry: "Volume attached"
    text: str  # the history line; {volume} {drive} {subject} are filled in


KINDS: dict[str, Kind] = {
    # the manager itself. A start is in the history because it ends every
    # attachment made before it, and nothing else would say so.
    "manager.started": Kind("Drive Manager started", "the Drive Manager started"),
    # people
    "user.signed_in": Kind("Signed in", "signed in"),
    "user.signed_out": Kind("Signed out", "signed out"),
    "user.sign_in_paused": Kind(
        "Sign-in paused", "sign-in as {subject} was paused after repeated failures"
    ),
    "user.added": Kind("User added", "added user {subject}"),
    "user.removed": Kind("User removed", "removed user {subject}"),
    "user.password_changed": Kind(
        "Password changed", "changed the password of {subject}"
    ),
    "user.admin_granted": Kind("Made admin", "made {subject} an admin"),
    "user.admin_revoked": Kind(
        "Admin role removed", "removed the admin role from {subject}"
    ),
    # drives (an aloelite file; the API says filesystem)
    "drive.created": Kind("Drive created", "created drive {drive}"),
    "drive.imported": Kind("Drive imported", "imported drive {drive}"),
    "drive.renamed": Kind("Drive renamed", "renamed drive {subject} to {drive}"),
    "drive.downloaded": Kind("Drive downloaded", "downloaded drive {drive}"),
    "drive.deleted": Kind("Drive deleted", "deleted drive {drive}"),
    "drive.mounted": Kind("Drive mounted", "mounted drive {drive} at {subject}"),
    "drive.unmounted": Kind("Drive unmounted", "unmounted drive {drive}"),
    # {subject} is the setting in words: on, off, or to the default
    "drive.webdav_changed": Kind(
        "Drive WebDAV changed", "set WebDAV {subject} for drive {drive}"
    ),
    # volumes
    "volume.created": Kind(
        "Volume created", "created volume {volume} in drive {drive}"
    ),
    "volume.deleted": Kind(
        "Volume deleted", "deleted volume {volume} from drive {drive}"
    ),
    "volume.attached": Kind("Volume attached", "attached volume {volume}"),
    "volume.detached": Kind("Volume detached", "detached volume {volume}"),
    "volume.mounted": Kind("Volume mounted", "mounted volume {volume} at {subject}"),
    "volume.unmounted": Kind("Volume unmounted", "unmounted volume {volume}"),
    # a volume itself (its Info card). The detail says what was set, or what
    # a prune removed.
    "volume.settings_changed": Kind(
        "Volume settings changed", "changed the retention of volume {volume}"
    ),
    "volume.pin_changed": Kind(
        "Volume PIN changed", "changed the PIN of volume {volume}"
    ),
    "volume.pruned": Kind("Space freed", "freed up space in volume {volume}"),
    # {subject}: on, off, or to its drive's setting
    "volume.webdav_changed": Kind(
        "Volume WebDAV changed", "set WebDAV {subject} for volume {volume}"
    ),
    # one upload, however many files it held; {subject} is "N files"
    "volume.files_uploaded": Kind(
        "Files uploaded", "uploaded {subject} to volume {volume}"
    ),
}

PAGE_DEFAULT = 50
PAGE_MAX = 200
PRUNE_EVERY = 500


def labels() -> dict[str, str]:
    return {name: kind.label for name, kind in KINDS.items()}


class _Blank(dict):
    """A name the row does not carry reads as "?", not a KeyError."""

    def __missing__(self, key: str) -> str:
        return "?"


class Events:
    def __init__(self, db: StateDb, keep: int = 100_000) -> None:
        self._db = db
        self._keep = max(1, int(keep))
        self._lock = threading.Lock()
        self._since_prune = 0

    def record(
        self,
        kind: str,
        *,
        user: str | None = None,
        volume: str | None = None,
        volume_name: str | None = None,
        drive: str | None = None,
        drive_name: str | None = None,
        subject: str | None = None,
        detail: dict | None = None,
    ) -> int:
        if kind not in KINDS:
            raise ValueError(f"unknown event kind {kind!r}: declare it in KINDS")
        cur = self._db.run(
            "INSERT INTO event (at, kind, user, volume, volume_name, drive,"
            " drive_name, subject, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                time.time(),
                kind,
                user,
                volume,
                volume_name,
                drive,
                drive_name,
                subject,
                json.dumps(detail, sort_keys=True) if detail else None,
            ),
        )
        with self._lock:
            self._since_prune += 1
            due = self._since_prune >= PRUNE_EVERY
            if due:
                self._since_prune = 0
        if due:
            self._db.run(
                "DELETE FROM event WHERE id <= (SELECT MAX(id) FROM event) - ?",
                (self._keep,),
            )
        return int(cur.lastrowid)

    def note(self, kind: str, **fields) -> int | None:
        """record(), for a caller whose work is already done. The history
        failing to take a row (a full disk, a locked file) is logged and not
        raised: the caller would otherwise report a failure that did not
        happen. An undeclared kind still raises, being the caller's bug."""
        try:
            return self.record(kind, **fields)
        except sqlite3.Error:
            _LOG.exception("event %s was not recorded", kind)
            return None

    def page(
        self,
        *,
        before: int | None = None,
        limit: int = PAGE_DEFAULT,
        kind: str | None = None,
        volume: str | None = None,
        drive: str | None = None,
        user: str | None = None,
    ) -> tuple[list[dict], int | None]:
        """Newest first. Returns (events, next) where `next` is the `before`
        that fetches the page after this one, or None at the end."""
        limit = max(1, min(int(limit), PAGE_MAX))
        where, params = [], []
        for column, value in (
            ("kind", kind),
            ("volume", volume),
            ("drive", drive),
            ("user", user),
        ):
            if value:
                where.append(f"{column} = ?")
                params.append(value)
        if before is not None:
            where.append("id < ?")
            params.append(int(before))
        sql = "SELECT * FROM event"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        rows = self._db.all(sql, (*params, limit + 1))
        more = len(rows) > limit
        rows = rows[:limit]
        out = [self._public(r) for r in rows]
        return out, (out[-1]["id"] if more and out else None)

    @staticmethod
    def _public(row) -> dict:
        kind = KINDS.get(row["kind"])
        names = _Blank(
            volume=row["volume_name"] or row["volume"] or "?",
            drive=row["drive_name"] or row["drive"] or "?",
            subject=row["subject"] or "?",
        )
        return {
            "id": row["id"],
            "at": row["at"],
            "kind": row["kind"],
            # a kind retired from KINDS still reads, as its bare name
            "text": kind.text.format_map(names) if kind else row["kind"],
            "user": row["user"],
            "volume": row["volume"],
            "volume_name": row["volume_name"],
            "drive": row["drive"],
            "drive_name": row["drive_name"],
            "subject": row["subject"],
            "detail": json.loads(row["detail"]) if row["detail"] else None,
        }


__all__ = ["KINDS", "PAGE_DEFAULT", "PAGE_MAX", "Events", "Kind", "labels"]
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
