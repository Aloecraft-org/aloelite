# ./conformance/manager/test_mounts.py
# License: Apache-2.0
"""FUSE mounts on the host (--mount-dir): a drive is one directory with a
volume mounted in each subdirectory, an encrypted volume waits for its PIN,
a volume has one frontend at a time, the files routes read a mounted
volume through its mount, and every mount ends with the drive manager.

Real kernel mounts: each test skips where the server reports mounts off
(no /dev/fuse, no fusermount3, or no FUSE support in that server)."""

import os
import subprocess

import pytest

from .conftest import attach, new_drive

PIN = "s3cret"


@pytest.fixture
def host(start_server, tmp_path):
    mnt = tmp_path / "mnt"
    server = start_server(args=("--mount-dir", str(mnt)))
    mounts = server.client().get("/health/status").json()["mounts"]
    if not mounts["on"]:
        pytest.skip(f"mounts are off on this host: {mounts['missing']}")
    return server, str(mnt)


def _mount(client, fid, **body):
    return client.post(f"/filesystems/{fid}/mount", json_body=body)


def _listed(client, fid):
    return next(d for d in client.get("/filesystems").json() if d["id"] == fid)


def _mounted(path):
    with open("/proc/mounts") as f:
        return any(line.split()[1] == path for line in f)


# depth: a drive's mount


def test_status_and_policy_say_mounts_are_on(host):
    server, mnt = host
    client = server.client()
    mounts = client.get("/health/status").json()["mounts"]
    assert mounts == {"on": True, "missing": None, "dir": mnt}
    assert client.get("/policy").json()["host_mount"] == {
        "allowed": True,
        "missing": None,
    }


def test_a_drive_is_one_directory_with_a_volume_in_each_subdirectory(host):
    server, mnt = host
    client = server.client()
    made = new_drive(client, "2024", "raw files", name="Family photos")
    fid = made["id"]
    v2024, raw = (v["id"] for v in made["volumes"])

    r = _mount(client, fid)

    assert r.status == 200, r
    body = r.json()
    directory = f"{mnt}/Family-photos"
    assert body["mount"] == {
        "name": "Family-photos",
        "mountpoint": directory,
        "host_path": directory,
    }
    assert [(v["id"], v["mounted"], v["mountpoint"]) for v in body["volumes"]] == [
        (v2024, True, f"{directory}/2024"),
        (raw, True, f"{directory}/raw-files"),
    ]
    assert sorted(os.listdir(directory)) == ["2024", "raw-files"]
    assert _mounted(f"{directory}/2024") and _mounted(f"{directory}/raw-files")
    drive = _listed(client, fid)
    assert drive["mount"] == body["mount"]
    assert [
        (v["frontend"], v["host_path"], v["attached"]) for v in drive["volumes"]
    ] == [
        ("fuse", f"{directory}/2024", True),
        ("fuse", f"{directory}/raw-files", True),
    ]
    status = client.get(f"/volumes/{v2024}/mount").json()
    assert status == {
        "id": v2024,
        "mounted": True,
        "mountpoint": f"{directory}/2024",
        "frontend": "fuse",
        "ready": True,
    }


def test_the_files_routes_read_a_mounted_volume_through_its_mount(host):
    server, mnt = host
    client = server.client()
    made = new_drive(client, "a", "b", name="Served")
    first, second = (v["id"] for v in made["volumes"])
    assert _mount(client, made["id"]).status == 200
    subprocess.run(
        ["sh", "-c", f"echo summer > '{mnt}/Served/a/beach.txt'"],
        check=True,
        timeout=10,
    )
    assert [e["name"] for e in client.get(f"/volumes/{first}/files").json()] == [
        "beach.txt"
    ]
    assert client.get(f"/volumes/{second}/files").json() == []
    r = client.upload(
        f"/volumes/{second}/files/upload",
        "up.txt",
        b"from the page",
        query={"path": "/"},
    )
    assert r.status == 201, r
    with open(f"{mnt}/Served/b/up.txt", "rb") as f:
        assert f.read() == b"from the page"
    r = client.get(f"/volumes/{first}/files/download", query={"path": "/beach.txt"})
    assert r.status == 200 and r.body == b"summer\n"


def test_an_encrypted_volume_waits_for_its_pin(host):
    server, mnt = host
    client = server.client()
    made = new_drive(
        client, "notes", {"name": "vault", "encrypted": True, "pin": PIN}, name="Work"
    )
    notes, vault = (v["id"] for v in made["volumes"])

    r = _mount(client, made["id"])

    assert r.status == 200, r
    by_id = {v["id"]: v for v in r.json()["volumes"]}
    assert by_id[notes]["mounted"] is True
    assert by_id[vault] == {
        "id": vault,
        "name": "vault",
        "mounted": False,
        "reason": "PIN required",
    }
    assert os.listdir(f"{mnt}/Work") == ["notes"]

    r = client.post(f"/volumes/{vault}/mount", json_body={"pin": "nope"})
    assert r.status == 400
    assert os.listdir(f"{mnt}/Work") == ["notes"]
    r = client.post(f"/volumes/{vault}/mount", json_body={"pin": PIN})
    assert r.status == 200, r
    assert r.json()["mountpoint"] == f"{mnt}/Work/vault"
    assert r.json()["host_path"] == f"{mnt}/Work/vault"
    assert sorted(os.listdir(f"{mnt}/Work")) == ["notes", "vault"]


def test_pins_mount_the_encrypted_volumes_with_the_drive(host):
    server, mnt = host
    client = server.client()
    made = new_drive(
        client,
        {"name": "vault", "encrypted": True, "pin": PIN},
        {"name": "other", "encrypted": True, "pin": PIN},
        name="Keys",
    )
    vault, other = (v["id"] for v in made["volumes"])
    r = _mount(client, made["id"], pins=[PIN])
    assert r.status == 400
    assert r.json()["error"] == "pins maps a volume's id to its PIN"
    assert not os.path.exists(f"{mnt}/Keys")

    r = _mount(client, made["id"], pins={vault: PIN, other: "not it"})

    assert r.status == 200, r
    by_id = {v["id"]: v for v in r.json()["volumes"]}
    assert by_id[vault]["mounted"] is True
    assert (by_id[other]["mounted"], by_id[other]["reason"]) == (False, "wrong PIN")
    assert os.listdir(f"{mnt}/Keys") == ["vault"]


def test_a_mounted_drive_is_not_mounted_twice_and_a_missing_one_is_404(host):
    server, mnt = host
    client = server.client()
    made = new_drive(client, "notes", name="Twice")
    assert _mount(client, made["id"]).status == 200
    r = _mount(client, made["id"], name="again")
    assert r.status == 409 and r.json()["error"] == "already mounted"
    assert not os.path.exists(f"{mnt}/again")
    assert _mount(client, "nope").status == 404
    assert client.delete("/filesystems/nope/mount").status == 404


# depth: one frontend at a time


def test_a_volume_under_a_mounted_drive_goes_nowhere_else(host):
    server, mnt = host
    client = server.client()
    made = new_drive(client, "notes", name="Under")
    notes = made["volumes"][0]["id"]
    assert _mount(client, made["id"]).status == 200
    assert client.delete(f"/volumes/{notes}/mount").status == 204
    assert os.listdir(f"{mnt}/Under") == []

    r = client.post(f"/volumes/{notes}/mount", json_body={"mount_name": "mine"})
    assert r.status == 400
    assert r.json()["error"] == "the drive is mounted; its volumes are mounted under it"
    r = client.post(f"/volumes/{notes}/mount", json_body={"persist": True})
    assert r.status == 400
    assert r.json()["error"] == "persist is not supported under a drive's mount"
    r = client.post(f"/volumes/{notes}/mount", json_body={})
    assert r.status == 200, r
    assert r.json()["host_path"] == f"{mnt}/Under/notes"


def test_a_volume_has_one_frontend(host):
    server, mnt = host
    client = server.client()
    made = new_drive(client, "notes", name="One")
    notes = made["volumes"][0]["id"]
    assert _mount(client, made["id"]).status == 200
    r = client.post(f"/volumes/{notes}/mount", json_body={"mode": "direct"})
    assert r.status == 409
    assert r.json()["error"] == "mounted on the host; unmount it first"
    r = client.post(f"/volumes/{notes}/mount", json_body={})
    assert r.status == 409 and r.json()["error"] == "already mounted"
    assert client.delete(f"/volumes/{notes}/mount").status == 204
    assert not os.path.exists(f"{mnt}/One/notes")


def test_mounting_on_the_host_ends_a_browsers_session(host):
    server, mnt = host
    client = server.client()
    made = new_drive(client, "notes", name="Taken")
    notes = made["volumes"][0]["id"]
    attach(client, notes)
    assert _mount(client, made["id"]).status == 200
    status = client.get(f"/volumes/{notes}/mount").json()
    assert (status["frontend"], status["mountpoint"]) == ("fuse", f"{mnt}/Taken/notes")
    texts = [
        e["text"]
        for e in client.get("/events", query={"volume": notes}).json()["events"]
    ]
    assert texts[:2] == [
        f"mounted volume notes at {mnt}/Taken/notes",
        "detached volume notes",
    ]


# depth: unmounting


def test_unmounting_a_drive_unmounts_its_volumes_and_removes_the_directory(host):
    server, mnt = host
    client = server.client()
    made = new_drive(client, "notes", "plans", name="Gone")
    fid = made["id"]
    assert _mount(client, fid).status == 200

    assert client.delete(f"/filesystems/{fid}/mount").status == 204

    assert not os.path.exists(f"{mnt}/Gone")
    assert not _mounted(f"{mnt}/Gone/notes")
    drive = _listed(client, fid)
    assert drive["mount"] is None
    assert [(v["mounted"], v["frontend"]) for v in drive["volumes"]] == [
        (False, None)
    ] * 2
    r = client.delete(f"/filesystems/{fid}/mount")
    assert r.status == 404 and r.json()["error"] == "not mounted"
    assert _mount(client, fid).status == 200


def test_a_volume_unmounted_by_itself_leaves_the_drive_mounted(host):
    server, mnt = host
    client = server.client()
    made = new_drive(client, "notes", "plans", name="Half")
    notes = made["volumes"][0]["id"]
    assert _mount(client, made["id"]).status == 200
    assert client.delete(f"/volumes/{notes}/mount").status == 204
    assert os.listdir(f"{mnt}/Half") == ["plans"]
    assert _listed(client, made["id"])["mount"]["name"] == "Half"


def test_deleting_a_drive_takes_its_directory_with_it(host):
    server, mnt = host
    client = server.client()
    made = new_drive(client, "notes", "plans", name="Deleted")
    assert _mount(client, made["id"]).status == 200
    assert client.delete(f"/filesystems/{made['id']}").status == 204
    assert not os.path.exists(f"{mnt}/Deleted")
    assert all(d["id"] != made["id"] for d in client.get("/filesystems").json())


def test_the_history_says_when_a_drive_was_mounted_and_unmounted(host):
    server, mnt = host
    client = server.client()
    made = new_drive(client, "2024", name="Family photos")
    assert _mount(client, made["id"]).status == 200
    assert client.delete(f"/filesystems/{made['id']}/mount").status == 204
    texts = [e["text"] for e in client.get("/events").json()["events"]][:4]
    assert list(reversed(texts)) == [
        f"mounted drive Family photos at {mnt}/Family-photos",
        f"mounted volume 2024 at {mnt}/Family-photos/2024",
        "unmounted volume 2024",
        "unmounted drive Family photos",
    ]


def test_every_mount_ends_with_the_drive_manager(host):
    server, mnt = host
    client = server.client()
    made = new_drive(client, "notes", name="Ends")
    assert _mount(client, made["id"]).status == 200
    server.stop()
    assert not _mounted(f"{mnt}/Ends/notes")
    assert not os.path.exists(f"{mnt}/Ends")


# depth: a mount the host makes again at start


def test_persist_mounts_a_volume_again_when_the_server_starts(start_server, tmp_path):
    mnt = tmp_path / "mnt"
    flags = ("--mount-dir", str(mnt))
    first = start_server(args=flags, env={"VAULT_PIN": PIN})
    client = first.client()
    if not client.get("/health/status").json()["mounts"]["on"]:
        pytest.skip("mounts are off on this host")
    made = new_drive(
        client, "notes", {"name": "vault", "encrypted": True, "pin": PIN}, name="Kept"
    )
    notes, vault = (v["id"] for v in made["volumes"])
    r = client.post(
        f"/volumes/{notes}/mount",
        json_body={"mount_name": "kept-notes", "persist": True},
    )
    assert r.status == 200, r
    with open(f"{mnt}/kept-notes/hello.txt", "w") as f:
        f.write("again")
    # an encrypted volume is mounted, but not remembered, without a PIN source
    r = client.post(f"/volumes/{vault}/mount", json_body={"pin": PIN, "persist": True})
    assert r.status == 400
    assert (
        r.json()["error"] == "persist on an encrypted volume needs pin_env or pin_file"
    )
    assert _mounted(f"{mnt}/{vault}")
    assert client.delete(f"/volumes/{vault}/mount").status == 204
    r = client.post(
        f"/volumes/{vault}/mount",
        json_body={"pin": PIN, "persist": True, "pin_env": "VAULT_PIN"},
    )
    assert r.status == 200, r
    first.stop()
    assert not _mounted(f"{mnt}/kept-notes")

    second = start_server.again(first, args=flags, env={"VAULT_PIN": PIN})
    client = second.client()
    for vid, where in [(notes, f"{mnt}/kept-notes"), (vault, f"{mnt}/{vault}")]:
        status = client.get(f"/volumes/{vid}/mount").json()
        assert (status["mounted"], status["mountpoint"], status["ready"]) == (
            True,
            where,
            True,
        )
    with open(f"{mnt}/kept-notes/hello.txt") as f:
        assert f.read() == "again"
    # unmounting it by hand is the end of remembering it
    assert client.delete(f"/volumes/{notes}/mount").status == 204
    second.stop()
    third = start_server.again(first, args=flags, env={"VAULT_PIN": PIN})
    assert third.client().get(f"/volumes/{notes}/mount").json()["mounted"] is False
