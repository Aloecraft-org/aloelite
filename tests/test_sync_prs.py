"""script/sync_prs.py: which open pull requests into dev get flagged."""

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
    assert sync_prs.plan(pr) == "conflict"


def test_merges():
    pr = {"mergeable": True, "mergeable_state": "clean"}
    assert sync_prs.plan(pr) == "merges"


def test_unknown_mergeability_is_skipped():
    assert sync_prs.plan({"mergeable": None}) == "unknown"


def test_every_action_has_a_handler():
    assert {"conflict", "merges", "unknown"} == set(sync_prs.ACTIONS)


class FakeGitHub:
    def __init__(self):
        self.calls = []

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        return 200, {}


PR = {
    "number": 7,
    "labels": [{"name": "conflicts-with-dev"}],
    "head": {"sha": "abc", "ref": "claude/x"},
}


def test_merging_pr_loses_a_stale_label_and_nothing_is_pushed():
    gh = FakeGitHub()
    assert sync_prs.do_merges(gh, PR, "0123456789") == "merges"
    assert [(m, p) for m, p, _ in gh.calls] == [
        ("DELETE", "issues/7/labels/conflicts-with-dev")
    ]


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
