# ./conformance/manager/test_layout.py
# License: Apache-2.0
"""Where mounts go. Without --fuse there are none and the status says how
to turn them on. --fuse (or ALOELITE_DIRECT_ONLY=0) on a host makes them
under `mounts` in the data folder; --mount-dir names the folder instead.

The container's layout (/mnt shared with the host, CAP_SYS_ADMIN, seen by
the host under /mnt/aloelite) is what --fuse keeps where the process
stands in it. That needs root with CAP_SYS_ADMIN and an rshared /mnt, so
it is skipped here wherever it would apply, and left to the container's
own tests."""

import os

import pytest


def _in_container_layout() -> bool:
    """Whether /mnt is an rshared mount and this process has CAP_SYS_ADMIN,
    as manager/engine/preflight.py's in_container_layout asks."""
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            caps = next(
                int(line.split()[1], 16) for line in f if line.startswith("CapEff:")
            )
        if not caps & (1 << 21):
            return False
        with open("/proc/self/mountinfo", encoding="utf-8") as f:
            for line in f:
                pre = line.partition(" - ")[0].split()
                if len(pre) > 4 and pre[4] == "/mnt":
                    return any(t.startswith("shared:") for t in pre[6:])
    except (OSError, StopIteration, ValueError):
        pass
    return False


on_a_host = pytest.mark.skipif(
    _in_container_layout(), reason="this process stands in the container's layout"
)


def mounts_of(server):
    return server.client().get("/health/status").json()["mounts"]


def test_without_fuse_mounts_are_off_and_say_how(start_server):
    m = mounts_of(start_server())
    assert m["on"] is False
    assert m["missing"] == "FUSE mounts are off: start with --fuse"
    assert m["dir"] is None


@on_a_host
@pytest.mark.parametrize(
    "how", [{"args": ["--fuse"]}, {"env": {"ALOELITE_DIRECT_ONLY": "0"}}]
)
def test_fuse_on_a_host_mounts_in_the_data_folder(start_server, how):
    s = start_server(**how)
    m = mounts_of(s)
    assert m["missing"] != "FUSE mounts are off: start with --fuse"
    assert "/mnt rshared" not in s.output()
    if m["missing"] is None:
        assert m["dir"] == os.path.join(os.path.realpath(s.root), "mounts")
    assert os.path.isdir(os.path.join(s.root, "mounts"))


def test_mount_dir_wins_over_fuse(start_server, tmp_path):
    where = tmp_path / "elsewhere"
    s = start_server(args=["--fuse", "--mount-dir", str(where)])
    m = mounts_of(s)
    if m["missing"] is None:
        assert m["dir"] == str(where)
    assert not os.path.exists(os.path.join(s.root, "mounts"))
