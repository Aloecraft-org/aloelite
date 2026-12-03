"""
Preflight on the host itself (`aloelite-web --mount-dir`, $ALOELITE_MNT):
mounts go under a folder of the user's own, so nothing has to be shared from
a host and nobody but root needs CAP_SYS_ADMIN; and the container layout
asks what it always asked.
"""

from __future__ import annotations

import pytest

import manager.__main__ as entry
from manager.config import Config
from manager.engine import preflight
from manager.engine.direct import DirectSessionRegistry
from manager.engine.store import JsonVolumeStore
from manager.engine.supervisor import MountSupervisor
from manager.engine.test_supervisor import FakeBackend
from manager.statedb import open_state


@pytest.fixture
def store(tmp_path):
    s = JsonVolumeStore(str(tmp_path / "store.json"))
    yield s
    s.close()


def _conf(tmp_path, text: str) -> str:
    path = tmp_path / "fuse.conf"
    path.write_text(text)
    return str(path)


# --- where mounts go --------------------------------------------------------
def test_no_folder_named_is_the_container_layout(monkeypatch):
    monkeypatch.delenv(preflight.MNT_ENV, raising=False)
    assert preflight.host_mount_dir() is None


def test_the_folder_named_is_absolute(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(preflight.MNT_ENV, "mounts")
    assert preflight.host_mount_dir() == str(tmp_path / "mounts")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(preflight.MNT_ENV, "~/m")
    assert preflight.host_mount_dir() == str(tmp_path / "m")


def test_fuse_alone_keeps_the_containers_layout_only_in_the_container(monkeypatch):
    ok = preflight.CheckResult("x", True, True)
    no = preflight.CheckResult("x", False, True, "no")
    monkeypatch.setattr(preflight, "check_mnt_rshared", lambda mnt: ok)
    monkeypatch.setattr(preflight, "check_cap_sys_admin", lambda: ok)
    assert preflight.in_container_layout()
    # a host: /mnt is nobody's shared mount
    monkeypatch.setattr(preflight, "check_mnt_rshared", lambda mnt: no)
    assert not preflight.in_container_layout()
    # an ordinary user, even where /mnt is shared
    monkeypatch.setattr(preflight, "check_mnt_rshared", lambda mnt: ok)
    monkeypatch.setattr(preflight, "check_cap_sys_admin", lambda: no)
    assert not preflight.in_container_layout()


def test_the_folder_fuse_takes_is_inside_the_data_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert preflight.default_host_mount_dir("~/.aloelite") == str(
        tmp_path / ".aloelite" / "mounts"
    )
    assert preflight.default_host_mount_dir(str(tmp_path / "d")) == str(
        tmp_path / "d" / "mounts"
    )


# --- the checks -------------------------------------------------------------
def test_anyone_but_root_mounts_through_fusermount3(monkeypatch):
    monkeypatch.setattr(preflight, "_is_root", lambda: False)
    monkeypatch.setattr(preflight.shutil, "which", lambda name: "/usr/bin/" + name)
    assert preflight.check_mount_privilege().ok
    monkeypatch.setattr(preflight.shutil, "which", lambda name: None)
    r = preflight.check_mount_privilege()
    assert not r.ok and r.fatal and "fuse3" in r.detail


def test_root_mounts_with_its_own_capability(monkeypatch):
    monkeypatch.setattr(preflight, "_is_root", lambda: True)
    cap = preflight.CheckResult("CAP_SYS_ADMIN available", False, True, "x")
    monkeypatch.setattr(preflight, "check_cap_sys_admin", lambda: cap)
    r = preflight.check_mount_privilege()
    assert not r.ok and r.fatal
    cap.ok = True
    assert preflight.check_mount_privilege().ok


def test_a_device_the_user_cannot_open_is_said(monkeypatch):
    """fusermount3 opens /dev/fuse as the user who asked: a device that is
    there and closed to them fails every mount."""
    monkeypatch.setattr(preflight.os.path, "exists", lambda path: True)
    monkeypatch.setattr(preflight.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(preflight.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(preflight, "_dev_fuse_opens", lambda: False)
    r = preflight.check_dev_fuse(host=True)
    assert not r.ok and r.fatal and "not open to this user" in r.detail
    assert "not open to this user" in preflight.fuse_missing()
    monkeypatch.setattr(preflight, "_dev_fuse_opens", lambda: True)
    assert preflight.check_dev_fuse(host=True).ok
    assert preflight.fuse_missing() is None


def test_the_mount_folder_is_made(tmp_path):
    mnt = tmp_path / "a" / "mounts"
    assert preflight.check_mnt_writable(str(mnt)).ok
    assert mnt.is_dir()


def test_a_mount_folder_that_cannot_be_is_fatal(tmp_path):
    (tmp_path / "file").write_text("")
    r = preflight.check_mnt_writable(str(tmp_path / "file" / "mounts"))
    assert not r.ok and r.fatal


def test_allow_other_on_the_host(monkeypatch, tmp_path):
    off = _conf(tmp_path, "#user_allow_other\n")
    monkeypatch.setattr(preflight, "_is_root", lambda: False)
    r = preflight.check_allow_other(conf_path=off, host=True)
    assert not r.ok and not r.fatal
    assert "only the user running the drive manager" in r.detail
    assert not preflight.allow_other_usable(conf_path=off)
    on = _conf(tmp_path, "user_allow_other\n")
    assert preflight.allow_other_usable(conf_path=on)
    # root may always ask
    monkeypatch.setattr(preflight, "_is_root", lambda: True)
    assert preflight.allow_other_usable(conf_path=off)


def test_allow_other_in_the_container_reads_as_before(tmp_path):
    off = _conf(tmp_path, "")
    r = preflight.check_allow_other(conf_path=off)
    assert not r.ok and "consumer containers may not see the mount" in r.detail


# --- the run ----------------------------------------------------------------
def _names(results) -> list[str]:
    return [r.name for r in results]


def test_the_host_run_asks_for_no_share_and_no_capability(monkeypatch, tmp_path, store):
    monkeypatch.delenv("ALOELITE_DIRECT_ONLY", raising=False)
    monkeypatch.setattr(preflight, "_is_root", lambda: False)
    monkeypatch.setattr(preflight.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(preflight.os.path, "exists", lambda path: True)
    monkeypatch.setattr(preflight, "_dev_fuse_opens", lambda: True)
    mnt = str(tmp_path / "mounts")
    results = preflight.run_preflight(
        store, aloelite_root=str(tmp_path), mnt=mnt, host=True, log=lambda line: None
    )
    names = _names(results)
    assert f"{mnt} writable" in names and "may mount" in names
    assert not any("rshared" in n or "CAP_SYS_ADMIN" in n for n in names)
    assert all(r.ok or not r.fatal for r in results)


def test_the_container_run_asks_what_it_asked(monkeypatch, tmp_path, store):
    monkeypatch.delenv("ALOELITE_DIRECT_ONLY", raising=False)
    monkeypatch.setattr(preflight, "_mountinfo_lines", lambda: [])
    with pytest.raises(SystemExit):
        preflight.run_preflight(
            store,
            aloelite_root=str(tmp_path),
            mnt="/mnt",
            log=lambda line: None,
        )


# --- the entrypoint ----------------------------------------------------------
_H = {"X-Aloelite": "1"}


class _Closing:
    """What a built drive manager holds open besides its supervisor."""

    def __init__(self, registry, state):
        self.registry, self.state = registry, state

    def close(self):
        self.registry.shutdown()
        self.state.close()


def _build(monkeypatch, tmp_path, store, supervisor=None):
    monkeypatch.setattr(entry, "ALOELITE_ROOT", str(tmp_path))
    state = open_state(str(tmp_path / "state.sqlite"))
    registry = DirectSessionRegistry()
    _store, supervisor, app = entry.build(
        store=store,
        supervisor=supervisor,
        registry=registry,
        config=Config({}),
        state=state,
    )
    return supervisor, app, _Closing(registry, state)


def test_on_the_host_mounts_are_made_in_the_users_folder(monkeypatch, tmp_path, store):
    mnt = str(tmp_path / "mounts")
    monkeypatch.setenv(preflight.MNT_ENV, mnt)
    monkeypatch.setattr(entry, "allow_other_usable", lambda: False)
    supervisor, _app, state = _build(monkeypatch, tmp_path, store)
    try:
        assert supervisor.mnt_dir == mnt
        assert supervisor.allow_other is False
        assert supervisor.drive_dir("photos") == f"{mnt}/photos"
    finally:
        supervisor.shutdown()
        state.close()


def test_on_the_host_a_mount_is_shown_where_it_is(monkeypatch, tmp_path, store):
    """No second namespace: the path a person is shown is the path made."""
    mnt = str(tmp_path / "mounts")
    monkeypatch.setenv(preflight.MNT_ENV, mnt)
    backend = FakeBackend()
    faked = MountSupervisor(
        store,
        aloelite_root=str(tmp_path),
        mnt_dir=mnt,
        fuse_runner=backend.runner,
        ready_probe=backend.ready,
        unmount_cmd=backend.unmount_cmd,
        poll_interval=0.01,
    )
    supervisor, app, state = _build(monkeypatch, tmp_path, store, faked)
    try:
        c = app.test_client()
        made = c.post(
            "/filesystems",
            json={"display_name": "photos", "volumes": [{"name": "main"}]},
            headers=_H,
        )
        assert made.status_code == 201, made.get_data(as_text=True)
        r = c.post(f"/filesystems/{made.get_json()['id']}/mount", json={}, headers=_H)
        assert r.status_code == 200, r.get_data(as_text=True)
        body = r.get_json()
        assert body["mount"]["host_path"] == f"{mnt}/photos"
        assert body["mount"]["mountpoint"] == f"{mnt}/photos"
        assert body["volumes"][0]["host_path"] == f"{mnt}/photos/main"
    finally:
        supervisor.shutdown()
        state.close()


def test_in_the_container_mounts_are_under_mnt(monkeypatch, tmp_path, store):
    monkeypatch.delenv(preflight.MNT_ENV, raising=False)
    supervisor, _app, state = _build(monkeypatch, tmp_path, store)
    try:
        assert supervisor.mnt_dir == preflight.MANAGER_MNT
        assert supervisor.allow_other is True
    finally:
        supervisor.shutdown()
        state.close()


# --- aloelite-web: what --fuse means where --------------------------------------
@pytest.fixture
def web_main(monkeypatch, tmp_path):
    """web_main(*flags) runs aloelite-web's argument handling up to the hand
    over to the server and returns the ALOELITE_* environment it left. The
    environment is put back afterwards: web.main writes os.environ itself."""
    import os

    import manager.web as web

    before = dict(os.environ)
    for key in [k for k in os.environ if k.startswith("ALOELITE_")]:
        monkeypatch.delenv(key)
    monkeypatch.setattr(entry, "main", lambda: 0)

    def run(*flags):
        monkeypatch.setattr(
            "sys.argv", ["aloelite-web", "--root", str(tmp_path), *flags]
        )
        assert web.main() == 0
        return {k: v for k, v in os.environ.items() if k.startswith("ALOELITE_")}

    yield run
    os.environ.clear()
    os.environ.update(before)


def test_no_flag_makes_no_mounts(web_main):
    env = web_main()
    assert env["ALOELITE_DIRECT_ONLY"] == "1" and preflight.MNT_ENV not in env


def test_fuse_on_a_host_takes_a_folder_in_the_data_folder(
    monkeypatch, web_main, tmp_path
):
    monkeypatch.setattr(preflight, "in_container_layout", lambda: False)
    env = web_main("--fuse")
    assert env["ALOELITE_DIRECT_ONLY"] == "0"
    assert env[preflight.MNT_ENV] == str(tmp_path / "mounts")


def test_fuse_in_the_container_keeps_mnt(monkeypatch, web_main):
    monkeypatch.setattr(preflight, "in_container_layout", lambda: True)
    env = web_main("--fuse")
    assert env["ALOELITE_DIRECT_ONLY"] == "0" and preflight.MNT_ENV not in env


def test_a_folder_that_is_named_is_the_one_used(monkeypatch, web_main, tmp_path):
    monkeypatch.setattr(preflight, "in_container_layout", lambda: True)
    env = web_main("--mount-dir", str(tmp_path / "elsewhere"))
    assert env["ALOELITE_DIRECT_ONLY"] == "0"
    assert env[preflight.MNT_ENV] == str(tmp_path / "elsewhere")
