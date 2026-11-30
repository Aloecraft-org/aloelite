"""script/sync_prs.py: which action an open pull request into dev gets."""

import importlib.util
import pathlib

spec = importlib.util.spec_from_file_location(
    "sync_prs",
    pathlib.Path(__file__).resolve().parent.parent / "script" / "sync_prs.py",
)
sync_prs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync_prs)


def test_conflict():
    pr = {"mergeable": False, "mergeable_state": "dirty"}
    assert sync_prs.plan(pr, 3) == "conflict"


def test_behind_and_clean_is_updated():
    pr = {"mergeable": True, "mergeable_state": "clean"}
    assert sync_prs.plan(pr, 2) == "update"


def test_current():
    pr = {"mergeable": True, "mergeable_state": "clean"}
    assert sync_prs.plan(pr, 0) == "current"


def test_unknown_mergeability_is_skipped():
    assert sync_prs.plan({"mergeable": None}, 4) == "unknown"


def test_every_action_has_a_handler():
    assert {"conflict", "update", "current", "unknown"} == set(sync_prs.ACTIONS)


class FakeGitHub:
    def __init__(self, update_status=202):
        self.calls = []
        self.update_status = update_status

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path.endswith("update-branch"):
            return self.update_status, {"message": "x"}
        if path.endswith("dispatches"):
            return 204, None
        return 200, {}


PR = {
    "number": 7,
    "labels": [{"name": "conflicts-with-dev"}],
    "head": {"sha": "abc", "ref": "claude/x"},
}


def test_update_merges_dev_then_dispatches_ci_on_the_branch():
    gh = FakeGitHub()
    out = sync_prs.do_update(gh, PR, "0123456789")
    assert out == "updated to 0123456, CI dispatched"
    methods = [(m, p) for m, p, _ in gh.calls]
    assert methods == [
        ("DELETE", "issues/7/labels/conflicts-with-dev"),
        ("PUT", "pulls/7/update-branch"),
        ("POST", "actions/workflows/main.yml/dispatches"),
    ]
    assert gh.calls[1][2] == {"expected_head_sha": "abc"}
    assert gh.calls[2][2] == {"ref": "claude/x"}


def test_refused_update_dispatches_nothing():
    gh = FakeGitHub(update_status=422)
    assert sync_prs.do_update(gh, PR, "0123456789").startswith("update refused")
    assert not any(p.endswith("dispatches") for _, p, _ in gh.calls)


def test_conflict_is_flagged_once():
    gh = FakeGitHub()
    assert sync_prs.do_conflict(gh, PR, "0123456789") == "conflict, already flagged"
    assert gh.calls == []
    fresh = dict(PR, labels=[])
    sync_prs.do_conflict(gh, fresh, "0123456789")
    assert [p for _, p, _ in gh.calls] == [
        "labels",
        "issues/7/labels",
        "issues/7/comments",
    ]
