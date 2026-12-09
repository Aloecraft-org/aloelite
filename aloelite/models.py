# ./aloelite/models.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
Record models (Pydantic v2).

The plain-data return shapes from the `records` section of mount-api.yaml. These
are what the flat function layer returns; across the future FFI boundary they
project to each language's idiomatic struct. They are deliberately dumb: no
behavior, no DB access, just typed, validated data.

Construction convention: every model has a `from_row` classmethod that takes a
sqlite3.Row (or any mapping) and applies the small DB->model conventions in one
place — SQLite has no bool (0/1 ints) and emits enum tokens as plain strings, so
those coercions live here rather than scattered through the function layer.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Optional

from pydantic import BaseModel, ConfigDict, computed_field

from .types import (
    EdgeId,
    LockId,
    MountId,
    MountState,
    NodeId,
    NodeType,
    Timestamp,
    VolumeId,
)


def _b(value: Any) -> bool:
    """SQLite stores booleans as 0/1 integers; normalize to bool."""
    return bool(value)


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class VolumeInfo(_Record):
    id: VolumeId
    name: str | None
    root: NodeId | None
    api_version: int
    created_at: Timestamp
    # CV-6r1: the default keep-last-N for entries with no policy of their own
    # (None = no default), and what a prune keeps of a deleted entry
    # (-1 everything, 0 nothing, N the last N versions).
    retention: int | None = None
    retention_on_delete: int = 1

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> "VolumeInfo":
        return cls(
            id=VolumeId(r["volume_id"]),
            name=r["name"],
            root=NodeId(r["root_node_id"]) if r["root_node_id"] is not None else None,
            api_version=r["api_version"],
            created_at=Timestamp(r["created_at"]),
            retention=r["retention_keep"],
            retention_on_delete=r["retention_on_delete"],
        )


class NodeInfo(_Record):
    id: NodeId
    type: NodeType
    name: str
    created_at: Timestamp
    # own content/metadata change, NOT placement (a move does not bump it)
    modified_at: Timestamp
    volume: VolumeId | None
    size: Optional[int]
    # CV-3 committed version pointer: advances on every commit, so unlike
    # modified_at (millisecond) it cannot alias two writes. That makes it a
    # STRONG HTTP validator, which If-Match and If-Range both require.
    # None for anything with no content row -- directories, chiefly.
    version: Optional[int] = None
    # NODE-6: shallow {string:string} annotation map; {} when unset
    metadata: dict[str, str]
    # era 2: ownership + POSIX metadata. uid/gid/mode are None until set
    # (hosts fall back to process defaults); atime/ctime coalesce to
    # modified/created in SQL so they are always present. nlink is DERIVED
    # (count of active placements — >1 means the entry is hardlinked).
    uid: Optional[int] = None
    gid: Optional[int] = None
    mode: Optional[int] = None
    atime: Optional[Timestamp] = None
    ctime: Optional[Timestamp] = None
    nlink: int = 1

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> "NodeInfo":
        # get_node already coalesces modified_at -> created_at in SQL, but guard
        # here too for rows that come from elsewhere.
        modified = r["modified_at"] if r["modified_at"] is not None else r["created_at"]
        # get_node returns metadata as a JSON string via json(); NULL => empty map.
        raw_meta = r["metadata"]
        metadata = json.loads(raw_meta) if raw_meta is not None else {}
        keys = r.keys()

        def _opt(col: str) -> Any:
            return r[col] if col in keys else None

        return cls(
            id=NodeId(r["node_id"]),
            type=NodeType(r["type"]),
            name=r["name"],
            created_at=Timestamp(r["created_at"]),
            modified_at=Timestamp(modified),
            volume=VolumeId(r["volume_id"]) if r["volume_id"] is not None else None,
            size=r["size"],
            version=r["version"] if "version" in r.keys() else None,
            metadata=metadata,
            uid=_opt("uid"),
            gid=_opt("gid"),
            mode=_opt("mode"),
            atime=_opt("atime"),
            ctime=_opt("ctime"),
            nlink=_opt("nlink") or 1,
        )


class DirEntry(_Record):
    node: NodeId
    name: str
    type: NodeType
    visible: bool
    edge: EdgeId
    # The listing context: the container path list() was called with, stamped
    # by the host at fetch time (NOT a table column — from_row never sets it).
    # Named current_directory, not path-on-node: placement can change and
    # NODE-5 allows several names; this is where the entry was SEEN.
    current_directory: str = "/"

    @computed_field
    @property
    def path(self) -> str:
        """Full path as seen from the listing: current_directory joined with
        name. Contextual to the fetch, not a stored property of the node."""
        base = self.current_directory.rstrip("/")
        return f"{base}/{self.name}"

    @classmethod
    def from_row(cls, r: Mapping[str, Any], current_directory: str = "/") -> "DirEntry":
        return cls(
            node=NodeId(r["node_id"]),
            name=r["name"],
            type=NodeType(r["type"]),
            visible=_b(r["visible"]),
            edge=EdgeId(r["edge_id"]),
            current_directory=current_directory,
        )


class MountInfo(_Record):
    id: MountId
    volume: VolumeId
    mount_point: NodeId
    # the mount point's volume-absolute path, recomputed on read (may be None
    # until path_of has been resolved by the caller)
    mount_path: str | None
    state: MountState
    expires_at: Timestamp | None
    created_at: Timestamp
    # the process holding the mount, as the host that made it spelled it
    holder: str | None = None

    @classmethod
    def from_row(
        cls, r: Mapping[str, Any], mount_path: str | None = None
    ) -> "MountInfo":
        return cls(
            id=MountId(r["mount_id"]),
            volume=VolumeId(r["volume_id"]),
            mount_point=NodeId(r["mount_point"]),
            mount_path=mount_path,
            state=MountState(r["state"]),
            expires_at=Timestamp(r["expires_at"])
            if r["expires_at"] is not None
            else None,
            created_at=Timestamp(r["created_at"]),
            holder=r["holder"],
        )


class LockInfo(_Record):
    id: LockId
    mount: MountId
    node: NodeId
    expires_at: Timestamp | None

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> "LockInfo":
        return cls(
            id=LockId(r["lock_id"]),
            mount=MountId(r["mount_id"]),
            node=NodeId(r["node_id"]),
            expires_at=Timestamp(r["expires_at"])
            if r["expires_at"] is not None
            else None,
        )


class Anomaly(_Record):
    kind: str
    # Deliberately a bare str, NOT a typed Id: health_anomaly emits the id of
    # whatever kind of thing the anomaly is about (a node, edge, or volume id
    # depending on `kind`), so it is heterogeneous by design.
    id: str

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> "Anomaly":
        return cls(kind=r["kind"], id=r["id"])


class KeyEvent(_Record):
    """One write of a volume's key record (key_event)."""

    volume: VolumeId
    created_at: Timestamp
    # 'create' | 'change_pin' | 'adopt' | 'restore'
    op: str
    # the engine and process that wrote it, as that host spelled them
    actor: str | None
    # the checksum of the record the write left, lowercase hex
    checksum: str

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> "KeyEvent":
        return cls(
            volume=VolumeId(r["volume_id"]),
            created_at=Timestamp(r["created_at"]),
            op=r["op"],
            actor=r["actor"],
            checksum=bytes(r["digest"]).hex(),
        )


class VerifyReport(_Record):
    # verify: committed-version integrity sweep. Empty problems = clean.
    entries_checked: int
    chunks_checked: int
    problems: list[str]

    @property
    def ok(self) -> bool:
        return not self.problems


class PruneReport(_Record):
    nodes_pruned: int
    locks_pruned: int


class ContentPruneReport(_Record):
    # CV-7: result of prune_content — superseded/aborted manifest versions
    # dropped, and pool chunks reclaimed because no retained version referenced
    # them.
    versions_pruned: int
    chunks_pruned: int


__all__ = [
    "VolumeInfo",
    "NodeInfo",
    "DirEntry",
    "MountInfo",
    "LockInfo",
    "Anomaly",
    "VerifyReport",
    "PruneReport",
    "ContentPruneReport",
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
