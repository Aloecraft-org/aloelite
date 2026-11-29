"""
A drive's mount: one directory on the host, and each of the drive's volumes
mounted under it as a subdirectory.

The routes run against the real MountSupervisor with its FUSE runner faked
(engine/test_supervisor.FakeBackend), so the directories are really made and
removed; the same thing through real FUSE is engine/test_supervisor_fuse.py.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import stat
import subprocess

import pytest

from manager.api import create_app
from manager.config import Config
from manager.engine.direct import DirectSessionRegistry
from manager.engine.store import JsonVolumeStore
from manager.engine.supervisor import MountSupervisor
from manager.engine.test_supervisor import FakeBackend

_H = {"X-Aloelite": "1"}
_HOST = "/mnt/aloelite"  # api.HOST_MNT_PREFIX: where the host sees the mounts
_PIN = "s3cret"


class _Backend(FakeBackend):
    """A mount that refuses what the engine refuses: an encrypted volume
    without its PIN (the child reports BadKey, which the supervisor maps),
    and, once `registry` is the drive manager's, a volume a session still
    holds (MountConflict: a host mount takes no overlap)."""

    registry = None

    def runner(self, record, pin, mountpoint, stop_event, sqlite_path=None):
        if record.encrypted and pin != _PIN.encode():
            raise type("BadKey", (Exception,), {})("wrong pin")
        if self.registry is not None and self.registry.is_unlocked(record.id):
            raise type("MountConflict", (Exception,), {})(
                "an rw mount already covers this subtree"
            )
        super().runner(record, pin, mountpoint, stop_event, sqlite_path)


class _Manager:
    """A drive manager with sign-in off, and what a test looks at."""

    def __init__(self, tmp_path, mnt=None):
        self.mnt = str(mnt or tmp_path / "mnt")
        self.store = JsonVolumeStore(str(tmp_path / "store.json"))
        self.registry = DirectSessionRegistry()
        self.backend = _Backend()
        self.backend.registry = self.registry
        self.supervisor = MountSupervisor(
            self.store,
            aloelite_root=str(tmp_path),
            mnt_dir=self.mnt,
            fuse_runner=self.backend.runner,
            ready_probe=self.backend.ready,
            unmount_cmd=self.backend.unmount_cmd,
            ready_timeout=2.0,
            join_timeout=1.0,
            poll_interval=0.01,
        )
        app = create_app(
            self.store,
            supervisor=self.supervisor,
            registry=self.registry,
            aloelite_root=str(tmp_path),
            config=Config({}),
        )
        app.testing = True
        self.c = app.test_client()

    def close(self):
        self.supervisor.shutdown()
        self.registry.shutdown()
        self.store.close()

    # -- what a test does ----------------------------------------------------
    def volume(self, name, fid=None, *, pin=None) -> str:
        made = {"name": name}
        if fid is not None:
            made["fs_id"] = fid
        if pin is not None:
            made.update(encrypted=True, pin=pin)
        r = self.c.post("/volumes", json=made, headers=_H)
        assert r.status_code == 201, r.json
        return r.json["id"]

    def drive(self, display_name, *volumes) -> tuple[str, list[str]]:
        """A drive called `display_name` holding `volumes`; its id, theirs."""
        first = self.volume(volumes[0])
        fid = self.store.get(first).fs_id
        r = self.c.patch(
            f"/filesystems/{fid}", json={"display_name": display_name}, headers=_H
        )
        assert r.status_code == 200, r.json
        return fid, [first] + [self.volume(name, fid) for name in volumes[1:]]

    def mount(self, fid, **body):
        return self.c.post(f"/filesystems/{fid}/mount", json=body, headers=_H)

    def listed(self, fid) -> dict:
        return next(d for d in self.c.get("/filesystems").json if d["id"] == fid)

    def history(self, **query) -> list[str]:
        r = self.c.get("/events", query_string=query)
        return [e["text"] for e in reversed(r.json["events"])]


@pytest.fixture
def m(tmp_path):
    manager = _Manager(tmp_path)
    try:
        yield manager
    finally:
        manager.close()


# -- mounting ----------------------------------------------------------------
def test_a_drive_is_one_directory_with_a_volume_in_each_subdirectory(m):
    fid, (v2024, raw) = m.drive("Family photos", "2024", "raw files")

    r = m.mount(fid)

    assert r.status_code == 200, r.json
    directory = f"{m.mnt}/Family-photos"
    assert r.json["mount"] == {
        "name": "Family-photos",
        "mountpoint": directory,
        "host_path": f"{_HOST}/Family-photos",
    }
    assert [
        (v["id"], v["mounted"], v["mountpoint"], v["host_path"])
        for v in r.json["volumes"]
    ] == [
        (v2024, True, f"{directory}/2024", f"{_HOST}/Family-photos/2024"),
        (raw, True, f"{directory}/raw-files", f"{_HOST}/Family-photos/raw-files"),
    ]
    # the drive's directory is listed by everyone and written by nobody else
    assert stat.S_IMODE(os.stat(directory).st_mode) == 0o755
    assert sorted(os.listdir(directory)) == ["2024", "raw-files"]
    # each volume is a mount of its own, as far as the supervisor goes
    assert m.supervisor.is_active(f"{directory}/2024")
    assert m.supervisor.is_active(f"{directory}/raw-files")

    drive = m.listed(fid)
    assert drive["mount"] == r.json["mount"]
    assert [(v["frontend"], v["host_path"]) for v in drive["volumes"]] == [
        ("fuse", f"{_HOST}/Family-photos/2024"),
        ("fuse", f"{_HOST}/Family-photos/raw-files"),
    ]


def test_a_drive_that_is_not_mounted_says_so(m):
    fid, _ = m.drive("Plain", "a")
    assert m.listed(fid)["mount"] is None
    assert "host_path" not in m.listed(fid)["volumes"][0]


def test_an_encrypted_volume_waits_for_its_pin_then_lands_under_the_drive(m):
    fid, (plain,) = m.drive("Work", "notes")
    vault = m.volume("vault", fid, pin=_PIN)

    r = m.mount(fid)

    assert r.status_code == 200, r.json
    by_id = {v["id"]: v for v in r.json["volumes"]}
    assert by_id[plain]["mounted"] is True
    assert by_id[vault] == {
        "id": vault,
        "name": "vault",
        "mounted": False,
        "reason": "PIN required",
    }
    assert os.listdir(f"{m.mnt}/Work") == ["notes"]

    r = m.c.post(f"/volumes/{vault}/mount", json={"pin": _PIN}, headers=_H)

    assert r.status_code == 200, r.json
    assert r.json["mountpoint"] == f"{m.mnt}/Work/vault"
    assert r.json["host_path"] == f"{_HOST}/Work/vault"
    assert sorted(os.listdir(f"{m.mnt}/Work")) == ["notes", "vault"]


def test_pins_mount_the_encrypted_volumes_with_the_drive(m):
    fid, (plain,) = m.drive("Work", "notes")
    vault = m.volume("vault", fid, pin=_PIN)
    other = m.volume("other", fid, pin=_PIN)

    r = m.mount(fid, pins={vault: _PIN, other: "not it"})

    assert r.status_code == 200, r.json
    by_id = {v["id"]: v for v in r.json["volumes"]}
    assert by_id[vault]["mounted"] is True
    assert by_id[vault]["mountpoint"] == f"{m.mnt}/Work/vault"
    assert (by_id[other]["mounted"], by_id[other]["reason"]) == (False, "wrong PIN")
    # a refused volume leaves no directory behind, and the rest are mounted
    assert sorted(os.listdir(f"{m.mnt}/Work")) == ["notes", "vault"]
    assert m.store.get(other).mounted is False


def test_pins_that_are_not_a_map_are_refused_before_anything_is_made(m):
    fid, _ = m.drive("Work", "notes")
    r = m.mount(fid, pins=["s3cret"])
    assert (r.status_code, r.json["error"]) == (
        400,
        "pins maps a volume's id to its PIN",
    )
    assert m.listed(fid)["mount"] is None
    assert not os.path.exists(f"{m.mnt}/Work")


def test_two_volumes_that_would_share_a_directory_take_their_ids(m):
    fid, (spaced, dashed, alone) = m.drive("Clash", "a b", "a-b", "c")

    r = m.mount(fid)

    assert [os.path.basename(v["mountpoint"]) for v in r.json["volumes"]] == [
        spaced,
        dashed,
        "c",
    ]


def test_a_volume_does_not_take_the_directory_a_renamed_one_still_holds(m):
    """The directory is the name at mount time. A volume renamed since keeps
    it, and one that takes the old name is mounted at its id."""
    fid, (first, second) = m.drive("Drive", "photos", "later")
    assert m.mount(fid).status_code == 200
    assert m.c.delete(f"/volumes/{second}/mount", headers=_H).status_code == 204
    first_rec = m.store.get(first)
    first_rec.name = "old"
    m.store.put(first_rec)
    second_rec = m.store.get(second)
    second_rec.name = "photos"
    m.store.put(second_rec)

    r = m.c.post(f"/volumes/{second}/mount", json={}, headers=_H)

    assert r.status_code == 200, r.json
    assert r.json["mountpoint"] == f"{m.mnt}/Drive/{second}"
    assert m.store.get(first).mountpoint == f"{m.mnt}/Drive/photos"


def test_a_name_with_nothing_usable_in_it_falls_back_to_the_id(m):
    fid, (vid,) = m.drive("…", "??")
    r = m.mount(fid)
    assert r.status_code == 200, r.json
    assert r.json["mount"]["name"] == fid
    assert r.json["volumes"][0]["mountpoint"] == f"{m.mnt}/{fid}/{vid}"


# -- the name ----------------------------------------------------------------
def test_the_directory_takes_the_name_asked_for(m):
    fid, _ = m.drive("Family photos", "2024")
    r = m.mount(fid, name="photos")
    assert r.status_code == 200, r.json
    assert r.json["mount"]["host_path"] == f"{_HOST}/photos"
    assert os.listdir(f"{m.mnt}/photos") == ["2024"]


@pytest.mark.parametrize("name", ["../out", "a/b", ".hidden", "-rf", "x" * 129, 7])
def test_a_name_that_is_not_one_directory_name_is_refused(m, tmp_path, name):
    fid, _ = m.drive("Family photos", "2024")
    before = sorted(os.listdir(tmp_path))

    r = m.mount(fid, name=name)

    assert r.status_code == 400, r.json
    assert "not one directory name" in r.json["error"]
    assert m.listed(fid)["mount"] is None
    assert sorted(os.listdir(tmp_path)) == before  # nothing made, in or out


def test_a_name_another_mount_holds_is_refused(m):
    one, _ = m.drive("One", "a")
    two, (b,) = m.drive("Two", "b")
    three, (c,) = m.drive("Three", "c")
    assert m.mount(one, name="shared").status_code == 200
    # another drive's
    r = m.mount(two, name="shared")
    assert (r.status_code, r.json["error"]) == (409, "mount name is taken")
    # a volume's own mount
    r = m.c.post(f"/volumes/{c}/mount", json={"mount_name": "solo"}, headers=_H)
    assert r.status_code == 200, r.json
    r = m.mount(two, name="solo")
    assert (r.status_code, r.json["error"]) == (409, "mount name is taken")
    assert m.listed(two)["mount"] is None
    # and the other way round: a volume is never mounted over a drive
    r = m.c.post(f"/volumes/{b}/mount", json={"mount_name": "shared"}, headers=_H)
    assert (r.status_code, r.json["error"]) == (409, "mount name is taken")
    assert os.listdir(f"{m.mnt}/shared") == ["a"]


def test_a_directory_somebody_else_filled_is_not_taken_over(m):
    fid, _ = m.drive("Kept", "a")
    os.makedirs(f"{m.mnt}/Kept")
    with open(f"{m.mnt}/Kept/theirs.txt", "w") as fh:
        fh.write("not ours")

    r = m.mount(fid)

    assert (r.status_code, r.json["error"]) == (409, "mount name is taken")
    assert os.listdir(f"{m.mnt}/Kept") == ["theirs.txt"]


def test_a_directory_that_cannot_be_made_is_reported(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where the mount directory should be")
    m = _Manager(tmp_path, mnt=blocker)
    try:
        fid, _ = m.drive("Work", "notes")
        r = m.mount(fid)
        assert r.status_code == 500, r.json
        assert "cannot make" in r.json["error"]
        assert m.listed(fid)["mount"] is None
    finally:
        m.close()


def test_a_drive_none_of_whose_volumes_can_be_mounted_is_not_mounted(m):
    """A host without FUSE, say: an empty directory that reads as a mounted
    drive would be a lie."""
    fid, (notes, plans) = m.drive("Work", "notes", "plans")
    m.backend.behavior = "exit_early"  # every mount dies before it is ready

    r = m.mount(fid)

    assert r.status_code == 500, r.json
    assert r.json["error"]
    assert m.listed(fid)["mount"] is None
    assert not os.path.exists(f"{m.mnt}/Work")
    assert m.history()[-2:] == [
        f"mounted drive Work at {m.mnt}/Work",
        "unmounted drive Work",
    ]


def test_a_drive_stays_mounted_when_only_some_volumes_fail(m):
    fid, (notes,) = m.drive("Work", "notes")
    vault = m.volume("vault", fid, pin=_PIN)

    r = m.mount(fid, pins={vault: "not it"})

    assert r.status_code == 200, r.json
    assert [v["mounted"] for v in r.json["volumes"]] == [True, False]
    # and one that only waits for PINs is mounted too: they come afterwards
    assert m.c.delete(f"/filesystems/{fid}/mount", headers=_H).status_code == 204
    assert m.c.delete(f"/volumes/{notes}", headers=_H).status_code == 204
    r = m.mount(fid)
    assert r.status_code == 200, r.json
    assert r.json["volumes"][0]["reason"] == "PIN required"
    assert os.listdir(f"{m.mnt}/Work") == []


def test_a_mounted_drive_is_not_mounted_twice(m):
    fid, _ = m.drive("Work", "notes")
    assert m.mount(fid).status_code == 200
    r = m.mount(fid, name="again")
    assert (r.status_code, r.json["error"]) == (409, "already mounted")
    assert not os.path.exists(f"{m.mnt}/again")


def test_a_drive_that_is_not_there(m):
    assert m.mount("nope").status_code == 404
    assert m.c.delete("/filesystems/nope/mount", headers=_H).status_code == 404


# -- a volume under a mounted drive -------------------------------------------
def test_a_volume_under_a_mounted_drive_goes_nowhere_else_and_is_not_remembered(m):
    fid, (notes,) = m.drive("Work", "notes")
    assert m.mount(fid).status_code == 200
    assert m.c.delete(f"/volumes/{notes}/mount", headers=_H).status_code == 204

    r = m.c.post(f"/volumes/{notes}/mount", json={"mount_name": "mine"}, headers=_H)
    assert r.status_code == 400, r.json
    assert r.json["error"] == "the drive is mounted; its volumes are mounted under it"
    r = m.c.post(f"/volumes/{notes}/mount", json={"persist": True}, headers=_H)
    assert r.status_code == 400, r.json
    assert r.json["error"] == "persist is not supported under a drive's mount"
    assert m.store.get(notes).mounted is False

    r = m.c.post(f"/volumes/{notes}/mount", json={}, headers=_H)
    assert r.status_code == 200, r.json
    assert r.json["host_path"] == f"{_HOST}/Work/notes"


def test_a_volume_with_a_mount_of_its_own_stays_where_it_is(m):
    fid, (notes, plans) = m.drive("Work", "notes", "plans")
    r = m.c.post(f"/volumes/{notes}/mount", json={"mount_name": "solo"}, headers=_H)
    assert r.status_code == 200, r.json

    r = m.mount(fid)

    by_id = {v["id"]: v for v in r.json["volumes"]}
    assert (by_id[notes]["mounted"], by_id[notes]["reason"]) == (
        False,
        "mounted elsewhere",
    )
    assert by_id[plans]["mounted"] is True
    assert m.store.get(notes).mountpoint == f"{m.mnt}/solo"
    # and the drive's unmount leaves it alone
    assert m.c.delete(f"/filesystems/{fid}/mount", headers=_H).status_code == 204
    assert m.store.get(notes).mounted is True
    assert m.supervisor.is_active(f"{m.mnt}/solo")


def test_a_volume_has_one_frontend(m):
    """Mounted on the host, it is not attached as well, nor mounted twice:
    either would make the record forget the mount it has."""
    fid, (notes,) = m.drive("Work", "notes")
    assert m.mount(fid).status_code == 200

    r = m.c.post(f"/volumes/{notes}/mount", json={"mode": "direct"}, headers=_H)
    assert (r.status_code, r.json["error"]) == (
        409,
        "mounted on the host; unmount it first",
    )
    r = m.c.post(f"/volumes/{notes}/mount", json={}, headers=_H)
    assert (r.status_code, r.json["error"]) == (409, "already mounted")

    rec = m.store.get(notes)
    assert (rec.frontend, rec.mountpoint) == ("fuse", f"{m.mnt}/Work/notes")
    assert m.c.delete(f"/volumes/{notes}/mount", headers=_H).status_code == 204
    assert not os.path.exists(f"{m.mnt}/Work/notes")


def test_mounting_on_the_host_ends_the_sessions_browsers_held(m):
    fid, (notes,) = m.drive("Work", "notes")
    vault = m.volume("vault", fid, pin=_PIN)
    for vid, body in (
        (notes, {"mode": "direct"}),
        (vault, {"mode": "direct", "pin": _PIN}),
    ):
        assert (
            m.c.post(f"/volumes/{vid}/mount", json=body, headers=_H).status_code == 200
        )
    assert m.registry.is_unlocked(notes) and m.registry.is_unlocked(vault)

    # the drive's mount takes the plain volume; the vault's own takes it
    assert m.mount(fid).status_code == 200
    assert not m.registry.is_unlocked(notes)
    assert m.registry.is_unlocked(vault)  # no PIN given: left as it was
    assert m.store.get(vault).frontend == "direct"
    r = m.c.post(f"/volumes/{vault}/mount", json={"pin": _PIN}, headers=_H)
    assert r.status_code == 200, r.json
    assert not m.registry.is_unlocked(vault)
    assert m.store.get(vault).frontend == "fuse"

    assert m.history(volume=notes)[-2:] == [
        "detached volume notes",
        f"mounted volume notes at {m.mnt}/Work/notes",
    ]


def test_a_wrong_pin_leaves_a_browsers_session_alone(m):
    fid, _ = m.drive("Work", "notes")
    vault = m.volume("vault", fid, pin=_PIN)
    body = {"mode": "direct", "pin": _PIN}
    assert m.c.post(f"/volumes/{vault}/mount", json=body, headers=_H).status_code == 200

    r = m.mount(fid, pins={vault: "not it"})

    assert r.status_code == 200, r.json
    assert m.registry.is_unlocked(vault)
    assert m.store.get(vault).frontend == "direct"


def test_a_name_that_cannot_be_mounted_leaves_a_session_alone(m):
    _, (notes,) = m.drive("Work", "notes")
    body = {"mode": "direct"}
    assert m.c.post(f"/volumes/{notes}/mount", json=body, headers=_H).status_code == 200

    r = m.c.post(f"/volumes/{notes}/mount", json={"mount_name": "../up"}, headers=_H)

    assert r.status_code == 400, r.json
    assert m.registry.is_unlocked(notes)
    assert m.store.get(notes).frontend == "direct"


def test_a_host_without_fuse_leaves_a_session_alone(m, monkeypatch):
    """The mount could never start, so nobody loses a session to it."""
    missing = "FUSE is unavailable on this host: no /dev/fuse"
    _, (notes,) = m.drive("Work", "notes")
    body = {"mode": "direct"}
    assert m.c.post(f"/volumes/{notes}/mount", json=body, headers=_H).status_code == 200
    monkeypatch.setattr(m.supervisor, "_fuse_check", lambda: missing)

    r = m.c.post(f"/volumes/{notes}/mount", json={}, headers=_H)

    assert (r.status_code, r.json) == (503, {"error": missing})
    assert m.registry.is_unlocked(notes)
    assert m.store.get(notes).frontend == "direct"


def test_a_mount_that_fails_leaves_the_volume_detached_and_says_so(m):
    """Its sessions had to end before the mount could be tried (the engine
    takes no overlap), so the volume is not attached afterwards, and the
    record does not say it is."""
    _, (notes,) = m.drive("Work", "notes")
    body = {"mode": "direct"}
    assert m.c.post(f"/volumes/{notes}/mount", json=body, headers=_H).status_code == 200
    m.backend.behavior = "exit_early"  # the mount comes to nothing

    r = m.c.post(f"/volumes/{notes}/mount", json={}, headers=_H)

    assert r.status_code == 500, r.json
    rec = m.store.get(notes)
    assert (rec.mounted, rec.frontend, rec.mountpoint) == (False, None, None)
    assert not m.registry.is_unlocked(notes)
    assert m.history(volume=notes)[-1] == "detached volume notes"


# -- unmounting --------------------------------------------------------------
def test_unmounting_a_drive_unmounts_its_volumes_and_removes_the_directory(m):
    fid, (notes, plans) = m.drive("Work", "notes", "plans")
    assert m.mount(fid).status_code == 200

    r = m.c.delete(f"/filesystems/{fid}/mount", headers=_H)

    assert r.status_code == 204
    assert not os.path.exists(f"{m.mnt}/Work")
    assert sorted(m.backend.unmount_calls) == [
        f"{m.mnt}/Work/notes",
        f"{m.mnt}/Work/plans",
    ]
    drive = m.listed(fid)
    assert drive["mount"] is None
    assert [(v["mounted"], v["frontend"]) for v in drive["volumes"]] == [
        (False, None)
    ] * 2
    # and it is over: a second unmount has nothing to do
    r = m.c.delete(f"/filesystems/{fid}/mount", headers=_H)
    assert (r.status_code, r.json["error"]) == (404, "not mounted")
    # the name is free again
    assert m.mount(fid).status_code == 200


def test_a_volume_unmounted_by_itself_leaves_the_drive_mounted(m):
    fid, (notes, plans) = m.drive("Work", "notes", "plans")
    assert m.mount(fid).status_code == 200

    assert m.c.delete(f"/volumes/{notes}/mount", headers=_H).status_code == 204

    assert os.listdir(f"{m.mnt}/Work") == ["plans"]
    assert m.listed(fid)["mount"]["name"] == "Work"


def test_deleting_the_last_volume_leaves_the_drive_mounted_and_empty(m):
    fid, (notes, plans) = m.drive("Work", "notes", "plans")
    assert m.mount(fid).status_code == 200

    assert m.c.delete(f"/volumes/{notes}", headers=_H).status_code == 204
    assert os.listdir(f"{m.mnt}/Work") == ["plans"]  # the drive is still there
    assert m.c.delete(f"/volumes/{plans}", headers=_H).status_code == 204

    assert os.listdir(f"{m.mnt}/Work") == []
    assert m.listed(fid)["mount"]["name"] == "Work"
    assert m.listed(fid)["volumes"] == []


def test_deleting_a_drive_takes_its_directory_with_it(m):
    fid, (notes, plans) = m.drive("Work", "notes", "plans")
    assert m.mount(fid).status_code == 200

    assert m.c.delete(f"/filesystems/{fid}", headers=_H).status_code == 204

    assert not os.path.exists(f"{m.mnt}/Work")
    assert m.c.get("/filesystems").json == []
    assert m.store.get(notes) is None and m.store.get(plans) is None


def test_the_mount_ends_with_the_drive_manager(m):
    fid, (notes,) = m.drive("Work", "notes")
    assert m.mount(fid).status_code == 200

    m.supervisor.shutdown()

    assert not os.path.exists(f"{m.mnt}/Work")
    assert m.listed(fid)["mount"] is None
    assert m.store.get(notes).mounted is False


# -- the history -------------------------------------------------------------
def test_the_history_says_when_a_drive_was_mounted_and_unmounted(m):
    fid, _ = m.drive("Family photos", "2024")
    assert m.mount(fid).status_code == 200
    assert m.c.delete(f"/filesystems/{fid}/mount", headers=_H).status_code == 204

    assert m.history()[-4:] == [
        f"mounted drive Family photos at {m.mnt}/Family-photos",
        f"mounted volume 2024 at {m.mnt}/Family-photos/2024",
        "unmounted volume 2024",
        "unmounted drive Family photos",
    ]


# -- through real FUSE --------------------------------------------------------
_NO_FUSE = (
    not os.path.exists("/dev/fuse")
    or shutil.which("fusermount3") is None
    or importlib.util.find_spec("pyfuse3") is None
)


@pytest.mark.fuse
@pytest.mark.skipif(_NO_FUSE, reason="needs /dev/fuse, fusermount3 and pyfuse3")
def test_a_mounted_drive_is_served_at_its_directory(tmp_path):
    """The routes over the real supervisor: what one volume is given through
    the drive's directory, the page reads back, and the other volume does not
    see."""
    store = JsonVolumeStore(str(tmp_path / "store.json"))
    registry = DirectSessionRegistry()
    supervisor = MountSupervisor(
        store,
        aloelite_root=str(tmp_path),
        mnt_dir=str(tmp_path / "mnt"),
        allow_other=False,
        ready_timeout=10.0,
    )
    app = create_app(
        store,
        supervisor=supervisor,
        registry=registry,
        aloelite_root=str(tmp_path),
        config=Config({}),
    )
    app.testing = True
    c = app.test_client()
    try:
        first = c.post("/volumes", json={"name": "2024"}, headers=_H).json["id"]
        fid = store.get(first).fs_id
        made = {"name": "raw files", "fs_id": fid}
        second = c.post("/volumes", json=made, headers=_H).json["id"]

        r = c.post(f"/filesystems/{fid}/mount", json={"name": "photos"}, headers=_H)

        assert r.status_code == 200, r.json
        assert [v["mounted"] for v in r.json["volumes"]] == [True, True], r.json
        drive = tmp_path / "mnt" / "photos"
        assert sorted(os.listdir(drive)) == ["2024", "raw-files"]
        subprocess.run(
            f"echo summer > '{drive}/2024/beach.txt'", shell=True, check=True, timeout=5
        )
        # the page's file routes read a mounted volume through its mount
        assert [e["name"] for e in c.get(f"/volumes/{first}/files").json] == [
            "beach.txt"
        ]
        assert c.get(f"/volumes/{second}/files").json == []

        assert c.delete(f"/filesystems/{fid}/mount", headers=_H).status_code == 204
        assert not drive.exists()
        with open("/proc/mounts") as fh:
            assert str(tmp_path) not in fh.read()
    finally:
        supervisor.shutdown()
        registry.shutdown()
        store.close()
