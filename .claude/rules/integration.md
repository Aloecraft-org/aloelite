# Integration branch

Pull requests from parallel runs meet on `dev`, not on `main`. The owner
merges `dev` into `main`, one pull request per batch. This file belongs
to this repo, not to technoproj.

## Branches

- `main`: what the owner merged. Every merge cuts a `-dev.N` build.
- `dev`: the integration branch. Nothing releases from it. CI runs on
  every pull request into it and in its merge queue
  (`.github/rulesets/dev.json`).
- A run's branch: from `dev`, the name operating.md step 5 gives.

## A run's pull request

- Base `dev`. Exception: a change the owner asks to reach `main` on its
  own (a hotfix) targets `main`, and once it merges, `main` is merged
  into `dev` the same day.
- A pull request that needs another open one: a draft, based on that
  one's branch, saying so in its first line. Its base moves to `dev`
  when the lower one merges.
- Changelog bullets go in a fragment of its own,
  `changes/<pr>-<slug>.yaml`, once `.technoproj` sets `fragments`. The
  run's log entry goes in a file of its own once `.claude/log/` exists.

## Merging into dev

- The coordinator adds a pull request to `dev`'s merge queue (auto-merge)
  when it is ready and its checks pass. The queue tests it on top of the
  ones ahead and merges it only if that passes.
- A conflict with `dev` is fixed on the pull request's branch by merging
  `dev` into it. Never rebase or force-push a branch with a pull request.

## dev to main

- The coordinator opens one pull request from `dev` to `main` when a
  batch is ready or before a release, listing each pull request it
  carries. The owner reviews and merges it with a merge commit, never a
  squash, so `dev` stays an ancestor of `main`.
- Release preparation (stamping, folding the fragments, the entry's
  status) is a pull request into `dev` like any other.
