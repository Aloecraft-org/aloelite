# ./conformance/manager/test_events.py
# License: Apache-2.0
"""The history: what each route records, its words, and its pages."""

import pytest

from .conftest import attach, new_drive

KINDS = {
    "manager.started": "Drive Manager started",
    "user.signed_in": "Signed in",
    "user.signed_out": "Signed out",
    "user.sign_in_paused": "Sign-in paused",
    "user.added": "User added",
    "user.removed": "User removed",
    "user.password_changed": "Password changed",
    "user.admin_granted": "Made admin",
    "user.admin_revoked": "Admin role removed",
    "drive.created": "Drive created",
    "drive.imported": "Drive imported",
    "drive.renamed": "Drive renamed",
    "drive.downloaded": "Drive downloaded",
    "drive.deleted": "Drive deleted",
    "drive.mounted": "Drive mounted",
    "drive.unmounted": "Drive unmounted",
    "drive.webdav_changed": "Drive WebDAV changed",
    "volume.created": "Volume created",
    "volume.deleted": "Volume deleted",
    "volume.attached": "Volume attached",
    "volume.detached": "Volume detached",
    "volume.mounted": "Volume mounted",
    "volume.unmounted": "Volume unmounted",
    "volume.settings_changed": "Volume settings changed",
    "volume.pin_changed": "Volume PIN changed",
    "volume.pruned": "Space freed",
    "volume.webdav_changed": "Volume WebDAV changed",
    "volume.files_uploaded": "Files uploaded",
}


@pytest.fixture
def fresh(start_server):
    return start_server().client()


def _texts(c, **query):
    return [
        (e["kind"], e["text"]) for e in c.get("/events", query=query).json()["events"]
    ]


def test_kinds_and_the_start(fresh):
    body = fresh.get("/events").json()
    assert body["kinds"] == KINDS
    assert body["next"] is None
    (start,) = body["events"]
    assert start["kind"] == "manager.started"
    assert start["text"] == "the Drive Manager started"
    assert set(start) == {
        "id",
        "at",
        "kind",
        "text",
        "user",
        "volume",
        "volume_name",
        "drive",
        "drive_name",
        "subject",
        "detail",
    }
    assert start["user"] is None and start["detail"] is None


def test_a_drive_and_its_volumes_through_their_life(fresh):
    c = fresh
    made = new_drive(c, "v", name="Life")
    fid, vid = made["id"], made["volumes"][0]["id"]
    attach(c, vid)
    c.patch(f"/volumes/{vid}/info", json_body={"retention": 2})
    c.post(f"/volumes/{vid}/prune")
    c.delete(f"/volumes/{vid}/mount")
    c.patch(f"/filesystems/{fid}", json_body={"display_name": "Later"})
    c.patch(f"/filesystems/{fid}", json_body={"display_name": "Later"})  # no change
    c.get(f"/filesystems/{fid}/export")
    c.delete(f"/filesystems/{fid}")
    assert _texts(c, drive=fid)[::-1] == [
        ("drive.created", "created drive Life"),
        ("volume.created", "created volume v in drive Life"),
        ("volume.attached", "attached volume v"),
        ("volume.settings_changed", "changed the retention of volume v"),
        ("volume.pruned", "freed up space in volume v"),
        ("volume.detached", "detached volume v"),
        ("drive.renamed", "renamed drive Life to Later"),
        ("drive.downloaded", "downloaded drive Later"),
        ("volume.deleted", "deleted volume v from drive Later"),
        ("drive.deleted", "deleted drive Later"),
    ]
    events = {
        e["kind"]: e for e in c.get("/events", query={"drive": fid}).json()["events"]
    }
    assert events["volume.created"]["detail"] == {"encrypted": False}
    assert events["volume.created"]["volume"] == vid
    assert events["volume.created"]["volume_name"] == "v"
    assert events["volume.settings_changed"]["detail"] == {"retention": 2}
    assert set(events["volume.pruned"]["detail"]) == {
        "entries",
        "versions",
        "chunks",
        "freed_bytes",
    }
    assert events["drive.renamed"]["subject"] == "Life"


def test_import_and_a_volume_alone(fresh):
    c = fresh
    made = new_drive(c, "a", "b", name="Src")
    data = c.get(f"/filesystems/{made['id']}/export").body
    imp = c.upload("/filesystems/import", "In.sqlite", data).json()
    e = c.get("/events", query={"drive": imp["id"]}).json()["events"]
    assert [(x["kind"], x["text"], x["detail"]) for x in e] == [
        ("drive.imported", "imported drive In.sqlite", {"volumes": 2})
    ]
    solo = c.post("/volumes", json_body={"name": "solo"}).json()
    kinds = [k for k, _t in _texts(c, volume=solo["id"])]
    assert kinds == ["volume.created"]
    c.delete(f"/volumes/{solo['id']}")
    assert _texts(c, volume=solo["id"])[0][0] == "volume.deleted"


def test_filters_and_pages(fresh):
    c = fresh
    for i in range(5):
        new_drive(c, name=f"p{i}")
    page = c.get("/events", query={"kind": "drive.created", "limit": 2}).json()
    assert [e["text"] for e in page["events"]] == [
        "created drive p4",
        "created drive p3",
    ]
    assert page["next"] == page["events"][-1]["id"]
    page2 = c.get(
        "/events", query={"kind": "drive.created", "limit": 2, "before": page["next"]}
    ).json()
    assert [e["text"] for e in page2["events"]] == [
        "created drive p2",
        "created drive p1",
    ]
    page3 = c.get(
        "/events", query={"kind": "drive.created", "limit": 2, "before": page2["next"]}
    ).json()
    assert [e["text"] for e in page3["events"]] == ["created drive p0"]
    assert page3["next"] is None
    assert c.get("/events", query={"kind": "nope"}).status == 400
    assert c.get("/events", query={"limit": "x"}).status == 400
    assert c.get("/events", query={"before": "1.5"}).status == 400
    assert len(c.get("/events", query={"limit": 0}).json()["events"]) == 1
    assert c.get("/events", query={"user": "nobody"}).json()["events"] == []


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
