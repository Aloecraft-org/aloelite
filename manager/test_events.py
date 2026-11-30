"""
The event history: which actions add to it, who they are attributed to, and
how it is read back a page at a time.

manager/api-spec.yaml lists the kinds; the first test holds that list and
events.KINDS to each other, so a kind cannot be added to one and not the
other.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
import yaml

from aloelite._sqlite import sqlite3
from manager import events as mevents
from manager import users as musers
from manager.api import create_app
from manager.config import Config
from manager.engine.direct import DirectSessionRegistry
from manager.engine.store import JsonVolumeStore
from manager.events import KINDS, Events
from manager.statedb import open_state
from manager.users import THROTTLE_AFTER, hash_password

_SPEC = yaml.safe_load((Path(__file__).resolve().parent / "api-spec.yaml").read_text())
_H = {"X-Aloelite": "1"}
_ADMIN = ("root", "correct horse battery")


@pytest.fixture(autouse=True)
def _cheap_hashes(monkeypatch):
    monkeypatch.setattr(musers, "SCRYPT_LOG2_N", 4)


class _Supervisor:
    """Stands in for the FUSE supervisor; the mount routes need only these."""

    def mount(self, record, pin, mp_path=None):
        return f"/mnt/aloelite/{mp_path}"

    def unmount(self, record):
        return None

    def is_active(self, mountpoint):
        return True


def _app(tmp_path, *, sign_in: bool):
    values = {}
    if sign_in:
        values = {
            "admin.username": _ADMIN[0],
            "admin.password_hash": hash_password(_ADMIN[1]),
        }
    store = JsonVolumeStore(str(tmp_path / "store.json"))
    registry = DirectSessionRegistry()
    app = create_app(
        store,
        supervisor=_Supervisor(),
        registry=registry,
        aloelite_root=str(tmp_path),
        config=Config(values),
    )
    app.testing = True
    return app, store, registry


@pytest.fixture
def app(tmp_path):
    app, store, registry = _app(tmp_path, sign_in=True)
    try:
        yield app
    finally:
        registry.shutdown()
        store.close()


@pytest.fixture
def open_app(tmp_path):
    """Sign-in off: nobody has a name."""
    app, store, registry = _app(tmp_path, sign_in=False)
    try:
        yield app
    finally:
        registry.shutdown()
        store.close()


def _sign_in(app, name=_ADMIN[0], password=_ADMIN[1]):
    client = app.test_client()
    r = client.post(
        "/session", json={"username": name, "password": password}, headers=_H
    )
    assert r.status_code == 200, r.json
    return client


_ATTACH = {"mode": "direct", "pin": "s3cret"}


def _vault(client) -> str:
    """An encrypted volume in a drive of its own; returns the volume's id."""
    made = {"name": "vault", "encrypted": True, "pin": "s3cret"}
    r = client.post("/volumes", json=made, headers=_H)
    assert r.status_code == 201, r.json
    return r.json["id"]


def _history(client, **query) -> list[dict]:
    """Oldest first, which is the order a test reads in."""
    r = client.get("/events", query_string=query)
    assert r.status_code == 200, r.json
    return list(reversed(r.json["events"]))


def _told(client, **query) -> list[tuple]:
    return [(e["user"], e["text"]) for e in _history(client, **query)]


# -- the list of kinds ---------------------------------------------------
def test_the_spec_lists_exactly_the_kinds_the_code_has():
    assert _SPEC["events"]["kinds"] == list(KINDS)


def test_every_kind_reads_as_a_phrase_with_only_known_names():
    for name, kind in KINDS.items():
        assert kind.label and kind.text, name
        # a template naming anything else would print "?" in the history
        kind.text.format(volume="v", drive="d", subject="s")


# -- Events on its own ---------------------------------------------------
@pytest.fixture
def history():
    db = open_state(":memory:")
    try:
        yield Events(db)
    finally:
        db.close()


def test_a_page_is_newest_first_and_next_continues_without_a_gap(history):
    ids = [history.record("user.signed_in", user=f"u{i}") for i in range(7)]
    first, nxt = history.page(limit=3)
    assert [e["id"] for e in first] == ids[:-4:-1]
    second, nxt = history.page(limit=3, before=nxt)
    assert [e["id"] for e in second] == ids[-4:-7:-1]
    last, nxt = history.page(limit=3, before=nxt)
    assert [e["id"] for e in last] == ids[:1]
    assert nxt is None


def test_a_full_last_page_ends_the_history(history):
    for _ in range(4):
        history.record("user.signed_in", user="dana")
    page, nxt = history.page(limit=4)
    assert len(page) == 4 and nxt is None


def test_filters_narrow_by_kind_volume_drive_and_user(history):
    history.record("volume.attached", user="dana", volume="v1", drive="d1")
    history.record("volume.attached", user="lee", volume="v2", drive="d1")
    history.record("volume.detached", user="dana", volume="v1", drive="d1")
    history.record("drive.renamed", user="lee", drive="d2", subject="old")

    def count(**q):
        return len(history.page(**q)[0])

    assert count() == 4
    assert count(kind="volume.attached") == 2
    assert count(volume="v1") == 2
    assert count(drive="d1") == 3
    assert count(user="lee") == 2
    assert count(user="lee", drive="d1") == 1


def test_the_page_size_is_bounded(history):
    for _ in range(3):
        history.record("user.signed_in", user="dana")
    assert len(history.page(limit=0)[0]) == 1
    assert len(history.page(limit=10**9)[0]) == 3


def test_an_undeclared_kind_is_refused(history):
    with pytest.raises(ValueError, match="KINDS"):
        history.record("volume.shared")


def test_text_uses_the_names_as_they_were(history):
    history.record(
        "volume.created", volume="v1", volume_name="vault", drive="d1", drive_name="a"
    )
    history.record("drive.renamed", drive="d1", drive_name="b", subject="a")
    texts = [e["text"] for e in history.page()[0]]
    assert texts == ["renamed drive a to b", "created volume vault in drive a"]


def test_a_kind_no_longer_declared_still_reads(history, monkeypatch):
    history.record("user.signed_in", user="dana")
    monkeypatch.delitem(mevents.KINDS, "user.signed_in")
    assert history.page()[0][0]["text"] == "user.signed_in"


def test_the_history_keeps_only_the_newest(monkeypatch):
    monkeypatch.setattr(mevents, "PRUNE_EVERY", 10)
    db = open_state(":memory:")
    try:
        history = Events(db, keep=25)
        ids = [history.record("user.signed_in", user="dana") for _ in range(60)]
        kept = [e["id"] for e in history.page(limit=200)[0]]
        # trimmed to the newest 25 at the 60th insert
        assert kept == ids[:-26:-1]
    finally:
        db.close()


# -- what the API records ------------------------------------------------
def test_a_volume_s_life_is_recorded_with_who_did_each_step(app):
    c = _sign_in(app)
    vid = _vault(c)
    fid = c.get("/filesystems").json[0]["id"]
    r = c.post(f"/volumes/{vid}/mount", json=_ATTACH, headers=_H)
    assert r.status_code == 200, r.json
    token = r.json["token"]
    assert (
        c.delete(
            f"/volumes/{vid}/mount", headers={"X-Aloelite-Token": token}
        ).status_code
        == 204
    )
    assert (
        c.patch(
            f"/filesystems/{fid}", json={"display_name": "cellar"}, headers=_H
        ).status_code
        == 200
    )
    c.get(f"/filesystems/{fid}/export").close()
    assert c.delete(f"/volumes/{vid}", headers=_H).status_code == 204
    # the drive outlives its last volume, and goes when it is asked to
    assert c.delete(f"/filesystems/{fid}", headers=_H).status_code == 204

    assert _told(c) == [
        ("root", "signed in"),
        ("root", "created drive vault"),
        ("root", "created volume vault in drive vault"),
        ("root", "attached volume vault"),
        ("root", "detached volume vault"),
        ("root", "renamed drive vault to cellar"),
        ("root", "downloaded drive cellar"),
        ("root", "deleted volume vault from drive cellar"),
        ("root", "deleted drive cellar"),
    ]
    # the volume and the drive are gone; their events still say which
    assert [e["kind"] for e in _history(c, volume=vid)] == [
        "volume.created",
        "volume.attached",
        "volume.detached",
        "volume.deleted",
    ]
    assert len(_history(c, drive=fid)) == 8


def test_a_rename_to_the_same_name_is_not_an_event(app):
    c = _sign_in(app)
    c.post("/volumes", json={"name": "plain"}, headers=_H)
    fid = c.get("/filesystems").json[0]["id"]
    c.patch(f"/filesystems/{fid}", json={"display_name": "plain"}, headers=_H)
    assert _history(c, kind="drive.renamed") == []


def test_a_second_browser_attaching_and_leaving_are_both_recorded(app):
    root = _sign_in(app)
    root.post("/users", json={"username": "dana", "password": "password1"}, headers=_H)
    dana = _sign_in(app, "dana", "password1")
    vid = _vault(root)
    r = root.post(f"/volumes/{vid}/mount", json=_ATTACH, headers=_H)
    assert r.status_code == 200, r.json
    t = dana.post(f"/volumes/{vid}/mount", json=_ATTACH, headers=_H).json["token"]
    # dana leaves; root is still attached, so the volume stays up
    r = dana.delete(f"/volumes/{vid}/mount", headers={"X-Aloelite-Token": t})
    assert r.status_code == 200 and r.json == {"locked": False}

    assert _told(root, volume=vid)[1:] == [
        ("root", "attached volume vault"),
        ("dana", "attached volume vault"),
        ("dana", "detached volume vault"),
    ]
    assert len(_history(root, user="dana", kind="volume.attached")) == 1


def test_a_wrong_pin_attaches_nothing_and_records_nothing(app):
    c = _sign_in(app)
    vid = _vault(c)
    wrong = {"mode": "direct", "pin": "nope"}
    assert c.post(f"/volumes/{vid}/mount", json=wrong, headers=_H).status_code == 400
    assert _history(c, kind="volume.attached") == []


def test_a_fuse_mount_says_where(app):
    c = _sign_in(app)
    vid = c.post("/volumes", json={"name": "plain"}, headers=_H).json["id"]
    r = c.post(f"/volumes/{vid}/mount", json={"mount_name": "work"}, headers=_H)
    assert r.status_code == 200, r.json
    assert c.delete(f"/volumes/{vid}/mount", headers=_H).status_code == 204

    mounted, unmounted = _history(c, volume=vid)[1:]
    assert mounted["text"] == "mounted volume plain at /mnt/aloelite/work"
    assert mounted["subject"] == r.json["mountpoint"]
    assert mounted["detail"] == {"host_path": r.json["host_path"]}
    assert unmounted["text"] == "unmounted volume plain"


def test_an_imported_drive_is_recorded_with_its_volume_count(app, tmp_path):
    c = _sign_in(app)
    c.post("/volumes", json={"name": "plain"}, headers=_H)
    fid = c.get("/filesystems").json[0]["id"]
    r = c.get(f"/filesystems/{fid}/export")
    blob = r.get_data()
    r.close()
    r = c.post(
        "/filesystems/import",
        data={"file": (io.BytesIO(blob), "copy.sqlite")},
        content_type="multipart/form-data",
        headers=_H,
    )
    assert r.status_code == 201, r.json
    (event,) = _history(c, kind="drive.imported")
    assert event["text"] == "imported drive copy.sqlite"
    assert event["drive"] == r.json["id"]
    assert event["detail"] == {"volumes": 1}


def test_account_changes_name_the_admin_and_the_account(app):
    root = _sign_in(app)
    made = {"username": "dana", "password": "password1"}
    assert root.post("/users", json=made, headers=_H).status_code == 201
    root.patch("/users/dana", json={"admin": True}, headers=_H)
    root.patch("/users/dana", json={"admin": True}, headers=_H)  # no change
    root.patch("/users/dana", json={"admin": False}, headers=_H)
    root.patch("/users/dana", json={"password": "password2"}, headers=_H)
    dana = _sign_in(app, "dana", "password2")
    own = {"password": "password3", "current_password": "password2"}
    assert dana.patch("/users/dana", json=own, headers=_H).status_code == 200
    assert dana.delete("/session", headers=_H).status_code == 200
    assert root.delete("/users/dana", headers=_H).status_code == 200

    assert _told(root)[1:] == [
        ("root", "added user dana"),
        ("root", "made dana an admin"),
        ("root", "removed the admin role from dana"),
        ("root", "changed the password of dana"),
        ("dana", "signed in"),
        ("dana", "changed the password of dana"),
        ("dana", "signed out"),
        ("root", "removed user dana"),
    ]


def test_signing_out_without_a_session_is_not_an_event(app):
    assert app.test_client().delete("/session", headers=_H).status_code == 200
    assert _history(_sign_in(app), kind="user.signed_out") == []


# -- the one kind somebody who is not signed in can cause ----------------
def _fail(app, name, times=THROTTLE_AFTER):
    c = app.test_client()
    for _ in range(times):
        r = c.post("/session", json={"username": name, "password": "x"}, headers=_H)
        assert r.status_code == 401


def test_repeated_failures_for_an_account_are_one_event(app):
    _fail(app, _ADMIN[0], times=THROTTLE_AFTER - 1)
    c = _sign_in(app)  # the right password ends the run of failures
    assert _history(c, kind="user.sign_in_paused") == []
    c.post("/users", json={"username": "dana", "password": "password1"}, headers=_H)

    _fail(app, "dana")
    # paused now: more attempts are turned away and add nothing
    r = app.test_client().post(
        "/session", json={"username": "dana", "password": "x"}, headers=_H
    )
    assert r.status_code == 429
    (event,) = _history(c, kind="user.sign_in_paused")
    assert event["user"] is None and event["subject"] == "dana"
    assert event["text"] == "sign-in as dana was paused after repeated failures"


def test_failures_for_names_nobody_has_leave_no_trace(app):
    # (a name that is not a username at all shares one bucket with the others)
    for name in ("mallory", "nobody", "x" * 500):
        _fail(app, name)
    told = _told(_sign_in(app))
    assert told == [("root", "signed in")]


# -- sign-in off ---------------------------------------------------------
def test_with_sign_in_off_events_have_no_user_and_anyone_may_read(open_app):
    c = open_app.test_client()
    c.post("/volumes", json={"name": "plain"}, headers=_H)
    assert _told(c) == [
        (None, "created drive plain"),
        (None, "created volume plain in drive plain"),
    ]


# -- reading it back over HTTP -------------------------------------------
def test_events_pages_over_http_and_carries_the_labels(open_app):
    c = open_app.test_client()
    for i in range(5):
        c.post("/volumes", json={"name": f"v{i}"}, headers=_H)
    seen, before = [], None
    for _ in range(10):
        query = {"limit": 4, "kind": "volume.created"}
        if before is not None:
            query["before"] = before
        r = c.get("/events", query_string=query)
        assert r.status_code == 200
        assert r.json["kinds"] == mevents.labels()
        seen += [e["volume_name"] for e in r.json["events"]]
        before = r.json["next"]
        if before is None:
            break
    assert seen == ["v4", "v3", "v2", "v1", "v0"]


@pytest.mark.parametrize(
    "query", [{"kind": "volume.shared"}, {"before": "x"}, {"limit": "many"}]
)
def test_a_bad_query_is_a_400(open_app, query):
    r = open_app.test_client().get("/events", query_string=query)
    assert r.status_code == 400 and r.json["error"]


# -- the history is never worth failing the action for --------------------
def _full(*a, **kw):
    raise sqlite3.OperationalError("database or disk is full")


def test_note_logs_what_record_would_raise(history, monkeypatch, caplog):
    assert history.note("user.signed_in", user="dana") == 1
    monkeypatch.setattr(history, "record", _full)
    assert history.note("user.signed_in", user="dana") is None
    assert "user.signed_in was not recorded" in caplog.text
    monkeypatch.undo()
    with pytest.raises(ValueError):  # the caller's bug, not the disk's
        history.note("volume.shared")


def test_an_action_succeeds_when_the_history_cannot_be_written(
    open_app, monkeypatch, caplog
):
    monkeypatch.setattr(open_app.config["EVENTS"], "record", _full)
    c = open_app.test_client()
    r = c.post("/volumes", json={"name": "plain"}, headers=_H)
    assert r.status_code == 201
    assert [v["name"] for v in c.get("/volumes").json] == ["plain"]
    assert "was not recorded" in caplog.text
