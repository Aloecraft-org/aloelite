#!/usr/bin/env python3
"""Flag every open pull request into `dev` that no longer merges into it.

Run by .github/workflows/sync-prs.yml each time `dev` moves. A pull request
that `dev` has moved past can stop merging without anyone seeing it: the
conflict shows only when someone opens it. So, for each open pull request
into `dev` from this repository:

- it conflicts with `dev`: label it CONFLICT_LABEL and say so once in a
  comment. Resolving it is the owning run's job (merge `dev` into the
  branch, .claude/rules/integration.md); nothing here edits code.
- it merges: nothing, except removing a stale CONFLICT_LABEL.

A pull request that is behind but merges is left alone on purpose. The
merge queue tests it on top of `dev` before merging it, so updating it
buys nothing, and an update pushed with the workflow's token starts
pull_request runs that wait for a maintainer's approval.

Surface
-------
Entry points
  main()                  the workflow's step; reads GITHUB_REPOSITORY,
                          GITHUB_TOKEN and BASE from the environment
  plan(pr)                -> the action for one pull request; pure
Configurable values
  BASE                    the integration branch (env BASE, default dev)
  CONFLICT_LABEL          the label a conflicting pull request carries
  MERGEABLE_TRIES, MERGEABLE_WAIT
                          GitHub computes mergeability lazily; how long
                          to wait for it before skipping a pull request
Fan-out
  ACTIONS                 action name -> what main() does for it
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("BASE", "dev")
CONFLICT_LABEL = "conflicts-with-dev"
MERGEABLE_TRIES = 6
MERGEABLE_WAIT = 5  # seconds

API = "https://api.github.com"


def plan(pr):
    """-> "conflict", "merges" or "unknown". pr is the GitHub pull request
    object."""
    if pr.get("mergeable") is None:
        return "unknown"
    if pr["mergeable"] is False or pr.get("mergeable_state") == "dirty":
        return "conflict"
    return "merges"


# depth: GitHub REST calls


class GitHub:
    def __init__(self, repo, token):
        self.repo = repo
        self.token = token

    def call(self, method, path, body=None):
        url = (
            path
            if path.startswith("http")
            else "%s/repos/%s/%s" % (API, self.repo, path)
        )
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(req) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"message": raw.decode(errors="replace")}

    def open_prs(self):
        prs, page = [], 1
        while True:
            _, got = self.call(
                "GET", "pulls?state=open&base=%s&per_page=100&page=%d" % (BASE, page)
            )
            prs += got or []
            if not got or len(got) < 100:
                return prs
            page += 1

    def pr(self, number):
        for _ in range(MERGEABLE_TRIES):
            _, pr = self.call("GET", "pulls/%d" % number)
            if pr.get("mergeable") is not None:
                return pr
            time.sleep(MERGEABLE_WAIT)
        return pr


# depth: the actions


def labels_of(pr):
    return {label["name"] for label in pr.get("labels", [])}


def do_conflict(gh, pr, base_sha):
    n = pr["number"]
    if CONFLICT_LABEL in labels_of(pr):
        return "conflict, already flagged"
    gh.call(
        "POST",
        "labels",
        {
            "name": CONFLICT_LABEL,
            "color": "d93f0b",
            "description": "Does not merge into dev",
        },
    )
    gh.call("POST", "issues/%d/labels" % n, {"labels": [CONFLICT_LABEL]})
    gh.call(
        "POST",
        "issues/%d/comments" % n,
        {
            "body": (
                "`%s` moved to %s and this branch no longer merges into it. Merge "
                "`%s` into this branch to resolve it "
                "(`.claude/rules/integration.md`).\n\n"
                "_Posted by the sync-prs workflow._" % (BASE, base_sha[:7], BASE)
            )
        },
    )
    return "conflict, flagged"


def clear_label(gh, pr):
    if CONFLICT_LABEL in labels_of(pr):
        gh.call("DELETE", "issues/%d/labels/%s" % (pr["number"], CONFLICT_LABEL))


def do_merges(gh, pr, base_sha):
    clear_label(gh, pr)
    return "merges"


def do_unknown(gh, pr, base_sha):
    return "skipped: GitHub had not computed mergeability yet"


ACTIONS = {
    "conflict": do_conflict,
    "merges": do_merges,
    "unknown": do_unknown,
}


def main():
    gh = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])
    _, branch = gh.call("GET", "branches/%s" % BASE)
    base_sha = branch["commit"]["sha"]
    for listed in gh.open_prs():
        if listed["head"]["repo"] is None or (
            listed["head"]["repo"]["full_name"] != gh.repo
        ):
            print("#%d: skipped, from a fork" % listed["number"])
            continue
        pr = gh.pr(listed["number"])
        action = plan(pr)
        print("#%d: %s" % (pr["number"], ACTIONS[action](gh, pr, base_sha)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
