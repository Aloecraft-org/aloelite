# Log

Append only. One entry per run: plan, what was done, what was learned,
what is next.

## 2026-10-03 fill the lockstep scaffold

Plan: fill what the owner's answers already settle (owner, sources) as a
PROPOSAL; leave goal.md and the I1 iteration for the owner.

Done: owner `Michael Godfrey` in authority.yaml; sources.yaml points at this
repo's CHANGELOG.yaml as the facts source, README.md and doc/ as docs.

Next: the owner writes goal.md and I1 in roadmap.md; then `technoproj
lockstep check` passes and goes in CI. Step 4 of the migration (working
notes out of doc/) is its own pull request.

## 2026-11-01 embeddable file explorer

Plan: the owner asked directly for a file explorer a web page embeds with
one import and one call. Outside I0 Seed, but an owner request, so one
branch, one pull request. Build it over the Mount API only, so it needs
nothing new from the crate; test both handle shapes (Fs directly, Worker
with OPFS) in Chromium.

Done: `rust/aloelite-wasm/explorer/` (module, demo page, demo Worker),
a section in the crate README, a 0.5.0 `added` entry, `rust/pkg/` ignored.
Browser test (Playwright, scratch only): browse, preview text, image and
binary, download, upload, edit and save, rename, new folder, delete, in
both modes, and persistence across a reload in OPFS mode.

Learned: a module Worker drops messages posted before `serve` runs; the
README's Worker example has this race when the page calls right away (the
demo Worker queues early messages). A durable rw mount left by a reloaded
page meets the next as `mount_conflict`, so the explorer mounts with a
renewed ttl and the demo stacks with `allow_overlap`.

Next: owner reviews the pull request; decide whether the README Worker
example should queue early messages too.

## 2026-11-02 install scripts, after diluvium-drt's

Plan: the owner asked in the project thread for install scripts like
diluvium-drt's. That is outside I0, which is still active; the owner's
direct ask is the authority for it, and nothing here touches lockstep.
One pull request on claude/project-thread-obz8nw:
1. install.sh (POSIX sh) and install.ps1 at the root, ported from
   diluvium-drt's: start/install/get/help modes stamped per release,
   versions kept side by side, SHA256SUMS verification, mirror first then
   GitHub. Differences: no release log (aloelite's mirror releases.json
   lists dev builds), no completions (the CLI has no such verb), the FUSE
   daemon as an optional extra, and 0.4.0's old tarball names as a
   fallback, since 0.4.0 is still latest.
2. script/test-installer.sh and .ps1, offline against a file:// mirror;
   an `installer` job in main.yml.
3. release.yml stamps sixteen copies into the release assets.
4. README install section, RELEASING asset table, CHANGELOG.yaml entry.

Done: all four, on the one branch. install.sh passes its offline tests
under dash and bash, and was run live: `latest` installed v0.4.0 from its
tarball via the mirror, `dev` installed v0.5.0-dev.4's bare binaries,
and with the mirror unreachable both resolution and download fell back to
GitHub. install.ps1 and its tests could not be run here (no PowerShell in
the container); the `installer-windows` job in main.yml is their first
run. The README one-liners point at main's raw copy, which works once
merged; the stamped `latest/start.sh` URL works from the first release
that ships the installers (0.5.0). `ruff format --check` flags four
files, the same four on main before this change.

Learned: aloelite's mirror index lists dev builds, so it needs no
release-log branch; drt's does not, which is why drt has one.

Next: the owner merges the PR; then a dev tag would exercise the
`installers` job before 0.5.0 does.

## 2026-11-01 issue #8: what DRT's page filesystem needs

Plan: the owner asked directly for issue #8 end to end, outside the
roadmap (I0 Seed is still active and has no build). One PR on
claude/project-thread-03e809: (1) `Db::open_image` / `Db::snapshot` in
aloelite-core, used by `Fs.openMemory(bytes?)` / `fs.export()`, the Extism
plug-in and `Image`; normalise a WAL-mode header so native files load;
stop `check_sqlite_capabilities` masking real errors as "too old". (2)
`mount` sets `active` before commit in both engines (ACC-4; the
`set_mount_state` template already names "mount activate" as a consumer).
(3) README: pool.list() shows `-journal` files. (4) wasm-bindgen 0.2.127
via ego-platform main, only if the browser suite stays green.

Done: see the PR. Browser suite run locally in headless Chromium through
wasm-bindgen-test-runner's NO_HEADLESS server driven by Playwright
(chromedriver here cannot bind: no IPv6).

Learned: `ruff format --check .` fails on main today on Markdown code
blocks in README.md, doc/csi_driver.md, doc/volume_manager.md and
rust/aloelite-extism/README.md (a newer ruff formats Markdown); not from
this work.

## 2026-11-02 dev builds on merge, nightly.yml retired

Plan: find why no dev release followed dev.4; cut one now; replace the
cause rather than patch around it.

Done: dev.5 was tagged 2026-10-03 by nightly.yml before its build, the
build died in `image` (Docker Hub reset), and every nightly after skipped
because HEAD still matched the dev.5 tag. Dispatched the nightly by hand on
2026-11-02 for v0.5.0-dev.6 (0a23703, published). Then turned on
technoproj v0.4.1's `dev_builds`: release.yml runs on push to main, the
shared preflight allocates the number, and the publish leg creates the
tag after the build passes. release.yml rehearses on pull_request
instead of on a branch push. nightly.yml kept at the owner's word ("merge
to main produces a dev release; nightly is released nightly") but now
dispatches release.yml with the next number and pushes no tag, skipping
when HEAD already has one or a main release run is going. technoproj
needs no change.

Learned: the session clone's origin/main was stale (b4ea3be); fetch main
before branching.

## 2026-11-28 postgres benchmark suite

Plan: the owner asked directly for benchmarks, Postgres first, outside
the roadmap (I0 Seed still active). One PR on claude/project-thread-j1p9cd:
a `postgres` suite in a new `apps` group (bench/suites/apps.py) that runs
a real cluster with PGDATA on each mount and ext4, reports tps, latency,
space amplification before and after prune, and pg_amcheck after a
daemon SIGKILL; `fuse_session(allow_other=)`; doc/BENCHMARKS.md section;
PostgreSQL install step in benchmark.yml.

Done: smoke run here as root, ext4 and rust-fuse in both modes, all
pg_amcheck clean. Python daemon measured only with a local, uncommitted
fix (below).

Learned: (1) default retention (NULL, keep all) makes a PGDATA volume
grow ~27x in a minute, and prune + VACUUM returns none of it; keep-last-1
brings it to 0.74x. (2) the Python daemon ignores ctx.uid on mkdir/create
and mounts with default_permissions, so a root daemon serving another
uid via allow_other breaks initdb; the Rust daemon also records its own
uid but has no default_permissions. (3) a SIGKILLed daemon's mount row
blocks a remount for MOUNT_TTL_MS (5 min); the suite retires it and
prunes. (4) aloelite-fuse exits 1 with EINVAL after an external
`fusermount3 -u`. (5) non-root FUSE mounts fail in the cloud container;
CI runs non-root and is untested here.

## 2026-11-28 one version per fsync (issue #15 follow-up, item 1)

Plan: the owner picked item 1 of three proposed in the thread: batch a
file's dirty extents into one transaction and version. Add `write_ranges`
to mount-api.yaml, both engines, the api table (Value::items for the
browser and plug-in surfaces) and both conformance runners, with three
scenarios; switch both daemons' flush to it; re-run the postgres suite.
Stacked on PR #14's branch; it goes out as its own PR once #14 merges.

Done: all of the above. Overlay unit tests in both daemons assert 200
scattered writes + one flush = one version. A refused flush now keeps
the extents buffered (it used to commit some and lose the rest in Rust).

Measured (smoke, rust-fuse, before -> after): `pgbench -i` 34 s -> 4.2 s
plain, 71 s -> 3.9 s convergent; space 27.6x -> 10.2x plain, 24.8x ->
7.4x convergent. TPC-B unchanged (~1 fsync per transaction already
meant one version per transaction); that cost is item 3 (in-place or
delta manifests, smaller chunks). The Python daemon still cannot be
measured as root (#15).

Added on the owner's ask, same PR (#16): `--chunk-size SIZE` on both
daemons and both CLIs (a global there, like the pin flags; cli.yaml
updated). Refused where no volume is created and for an existing volume
of another size (CV-1). Measured on postgres, rust-fuse plain: 1M 121
tps / 10.2x, 64K 194 tps / 2.6x, 16K 64 tps / 2.2x; the 16K loss is
the per-version full manifest copy (CV-4). Also in #16: a token for
setup-geckodriver, whose anonymous release lookup was rate-limited.

## 2026-11-28 volume retention default, retention on delete, purge

Plan: the owner's direction in the thread, after the CV-6 discussion. He
writes CV-6r1 himself (doc/REQUIREMENTS.md is his alone): a retention
policy on the entry, or a volume default, or neither, and with neither
every version is kept; enforced only by pruning. Plus a volume integer
`retention_on_delete` (-1 everything, 0 nothing, N last N; default 1),
a `purge()` that destroys a deleted entry and overrides the setting, and
both settings exposed together so a volume can turn retention off for
something like postgres. He approved schema era 4 in 0.5.0 on a decision
card. Steps: schema + era-4 migration; Python engine; spec; Rust port;
conformance scenarios; CLI and both daemons; periodic prune in the
daemons, since retention acts only at a prune; re-run the postgres suite.

Done: `volume.retention_keep` and `volume.retention_on_delete`; views
`effective_retention` and `purgeable_node`, `retained_version` rewritten
over them; `set_default_retention`, `set_retention_on_delete`, `purge`,
`purge_by_id` in both engines, mount-api.yaml and the api table;
conformance/scenarios/purge.yaml; `--retention`, `--retention-on-delete`
on both CLIs (`volume create`, new `volume set`, a new file) and both
daemons; `rm --purge`; `--prune-every SECONDS` on both daemons, default
0. bench: $ALOELITE_BENCH_FUSE_ARGS passes daemon flags.

Choices the owner has seen and not objected to: the entry's policy beats
the volume default; settings act at prune and only purge is immediate;
"deleted" means no active placement left, so a hardlinked file is not;
existing volumes take retention_on_delete = 1.

Found on the way: `prune_content_versions` used a row-value NOT IN, which
SQLite answers with a scan of the retained list per manifest row. 102,400
rows took 3.7 s; as NOT EXISTS, 0.38 s. With `--prune-every 2` the old
form made initdb on a 64K volume take 42 s.

Not done, and why: an rw handle on a file that is unlinked while open
reads through a path that no longer resolves, so with retention_on_delete
= 0 a prune can take the node from under it. Flushing such a handle
already failed before this change (overlays are path-addressed). A read
descriptor holds a lock and is spared.

For the owner: CV-6r1 is his to write; PI-7 (archived placements are
retained), TX-3 and OP-5 read as contradicted by retention_on_delete = 0
and purge, and need his revision or his word that they stand.

## 2026-11-28 issue #15: the three daemon bugs

Plan: the owner asked directly for issue #15, outside the roadmap (I0
Seed still active). One branch, claude/project-thread-9x8lfm, no PR
until the owner says so. (1) Ownership on create: `create_container`,
`create_entry`, `create_special` take optional uid/gid/mode in
mount-api.yaml and both engines (set in the same transaction), a
conformance scenario for it, and both daemons pass the caller's
uid/gid (setgid-directory gid inheritance included) and always record
the mode; mkdir stops writing the era-1 `mode` metadata. Rust daemon
mounts with default_permissions like pyfuse3 does. (2) Stale mount row
after SIGKILL: a design choice, put to the owner as a decision card;
nothing schema-side starts before the answer, because the era-4 thread
is changing the schema. (3) `aloelite-fuse` exit 1 after an external
unmount: fuser 0.18's `is_mounted` reads POLLERR backwards, so teardown
umounts a path that is no longer mounted (EINVAL), and could unmount an
unrelated filesystem mounted there since; fuser 0.19 fixes it upstream.
Move to fuser 0.19 (new Owner argument feeds (1)) and add a test.

Answer: the owner picked "record daemon host and pid" for (2). The era-4
thread (PR #17, claude/project-thread-j1p9cd) asked me to add the column on
top of its branch, so this branch is based on it.

Done: (1) and (3) in bc40251, (2) in the next commit. Holder format and
the retire rule live in mount-api.yaml `mount.holder`; aloelite/holder.py
and rust/aloelite-fuse/src/holder.rs implement it. Liveness is judged only
for the same boot_id AND pid namespace inode (the pair names one pid
space), via kill(pid, 0) == ESRCH or a changed /proc starttime; anything
else is left to the lease, so a live daemon in another container is never
evicted. Verified here as root: initdb as postgres on both daemons with
--allow-other; kill -9 then remount for all four py/rs pairings; exit 0
after fusermount3 -u, relative mountpoint included. bench drops
`_reap_dead_mounts` and the `reap_p50_ms` detail.

Learned: fuser 0.18's `is_mounted` returns true on POLLERR (backwards);
0.19 (2026-11-20) fixes it and adds `Owner` to the create callbacks.
`sql/` is a symlink to `aloelite/sql/`. Not run here: WASI and browser
targets (no wasm32 target or wasi-sdk installed).

Next: the owner says when to open the PR; it targets PR #17's branch
until that merges.

## 2026-11-28 delta manifests (CV-4r1), schema era 5

Plan: the owner committed CV-4r1 to doc/REQUIREMENTS.md himself (5f22de2)
and asked for it to be built, outside the roadmap (I0 Seed still active).
He then asked for the branch to sit on claude/project-thread-9x8lfm (the
issue #15 work), so this is main + those two commits + this one. Steps:
(1) schema era 5: `content_version` rows become per-version deltas, a
`content_commit` table records each committed version's size and chunk
count, a position index resolves a chunk in one seek; (2) Python engine;
(3) Rust port; (4) tests in both plus shared conformance scenarios;
(5) rerun the commit profile and the Postgres bench; (6) docs, changelog.

Design, as built:
- Position i of version V = the row with the greatest version <= V at
  (content_id, i), for i < chunks(V). chunks(V) lives in `content_commit`,
  written only by two triggers on `content`, so neither engine can commit
  without it. Version 0 (the empty birth state) has no record.
- Writers no longer carry anything: `next_version` is committed + 1 and a
  direct writer stages only the positions it rebuilds. Every growth path
  already rebuilt from the prior EOF chunk to the new end, which is the
  invariant that stops rows beyond an old shrink from resurfacing.
- Streams stage at `staging_version` (above 2^62) and close renumbers
  (`promote_staged`). Staging at committed + 1, as before, would let a dead
  writer's rows be inherited by the next commit of that number.
- An append stream whose base moved mid-stream (same mount writing through
  its own lock) writes its prefix out with `copy_chunk_refs_range`, the
  only remaining caller.
- Prune never moves rows. Retention is keep-last-N, so retained versions
  are the run from `retention_floor.floor` to committed; a row below the
  floor goes if a later row at its position exists at or below the floor,
  or its position is past the floor's chunk count. This differs from what
  I first described to the owner (folding rows upward); told him.
- `versions_pruned` still counts manifest rows deleted.
- Migration: delete rows above committed, create and fill `content_commit`
  from the full manifests. Old manifests are valid deltas as they stand.

Learned: SQLite refuses a correlated column in LIMIT/OFFSET ("no such
column"), so the N-th highest version is a window rank, not OFFSET keep-1.
A recursive CTE yields rows FIFO and CROSS JOIN pins it as the outer loop,
which is what lets `read_chunks` return chunks in order with no ORDER BY
sorting the payloads. An era-1 file has no `content_version` table, so the
era-5 step returns early there.

Done: both engines, 638 Python tests, 257 Rust tests, 108 conformance
scenarios (4 new). Commit profile, 8 KiB write, Python engine, synchronous
FULL: 64K chunks 16 MiB file 7.0 -> 1.0 ms, 64 MiB 32 -> 0.94 ms; 16K
chunks 16 MiB 30 -> 0.8 ms; 1M chunks unchanged (the chunk rewrite
dominates). Postgres smoke bench, TPC-B tps before -> after: 1M 121 ->
115; 64K 194 -> 574 (rust-fuse), 602 (fuse); 16K 64 -> 835, 693; 64K with
retention 1 and a prune every 5 s 185 -> 795, 656. The Python daemon cell
now runs as root (issue #15 fixes are under this branch).

Learned: with no sqlite_stat1 the planner drives the prune from a full
manifest scan; CROSS JOIN pins the entry-first order. A stale release
daemon showed it as a 2 s stall per prune in the bench, so rebuild
`--release` after any template change before benchmarking.

Next: PR targets claude/project-thread-9x8lfm until that merges. Not run
here: WASI and browser targets. Requirements text the owner may want to
look at is in the PR body.

## 2026-11-28 manager UI: explorer as the page (prototype)

Plan: the owner asked in the project thread for three things after a
survey of comparable web file managers: an issue for the mount 500, a
design doc, and a prototype of the left-rail layout on a branch. Outside
I0 Seed; the owner's direct ask is the authority. Nothing touches
lockstep.
1. Issue for `POST /volumes/<id>/mount` answering 500 without
   `mode: direct` where FUSE is unavailable.
2. Design doc as a Claude Doc outside the repo (the owner reads it
   there; no documentation file is created here).
3. One draft pull request on claude/project-thread-wwekkv: rework
   `manager/ui/templates/admin.html` and `manager/ui/static/admin.js` in
   place so the explorer is the page, with volumes in a left rail. No
   new routes. Scope: folder in the URL hash, one "+ New" menu, PIN
   prompt in place of the unlock modal, multi-select with a bulk
   toolbar, a details panel from the listing's fields, grid view.
   `script/browser_check.py` and `script/ui_check.py` follow the new
   markup and are run locally in Chromium.

Done: issue #20; the design doc (Claude Doc, linked in the project
thread); the prototype on claude/project-thread-wwekkv, in place in
admin.html and admin.js, scope as planned, plus an upload tray. Both
browser checks follow the new markup and pass locally in Chromium
(browser_check.py 8 of 8, ui_check.py 26 of 26), `pytest manager` passes
(176), and a scratch Playwright script covered the new behaviour: deep
link, reload, back, row and multi selection, bulk move, download and
delete, grid thumbnails (direct and blob), the PIN pane, the phone
layout. A 0.5.0 `changed` entry.

Learned: Alpine calls a component's `init()` itself, so `x-init="init()"`
on the same element ran it twice; harmless until init() subscribed to
`hashchange`, then every deep link mounted twice and one answered 500.
Flask caches templates outside debug, so a template edit needs a manager
restart to show. The Mount API has no verb that lists an entry's
versions, reads an older one, or lists or restores deleted entries, so
version history and Trash in the UI need engine work in both engines
first. `ruff format --check .` flags the same five files as main.

Next: the owner reviews the draft pull request and the doc's open
questions. The scratch Playwright script is not committed; folding its
checks into script/ui_check.py is the follow-up if the layout is kept.

## 2026-11-28 manager UI: the owner's answers

Plan: the owner answered the design doc's open questions in the thread.
Record them in the doc (several users with per-volume grants; "drive"
for an aloelite file; three-dot menu; no-build-step stays the default;
versions and Trash are worth new verbs; phone is critical and the rail
becomes a drawer; pastes undecided; plus a SQLite explorer and a
client-only wasm mode as new scope). In the prototype, same branch and
pull request: say "drive" in the page, make the rail a drawer on a
phone, and make several volumes in one drive practical.

Done: the doc has Decisions, Added scope, a parked utility-bar idea and
four new open questions. admin.html and admin.js: UI labels say drive
(routes unchanged), the rail is a bootstrap responsive offcanvas that
opens by itself while no volume is open, the New volume dialog always
shows the drive select and starts on the open volume's drive.
browser_check.py 8 of 8, ui_check.py 28 of 28, `pytest manager` 176.

Next: the owner decides how far "drive" goes (API, CLI, docs), and the
access-control design is its own piece of work before any code.

## 2026-11-28 manager UI: "in use" badge

Plan: the owner finds the "open elsewhere" badge clunky. Same branch and
pull request: the badge says "in use" with an info mark and a tooltip
that explains it (hover or focus, so a tap works on a phone). Update
script/browser_check.py to match.

Done: admin.html splits the badge in two (open or FUSE; in use with a
bootstrap tooltip). browser_check.py 8 of 8, ui_check.py all pass.

Next: the owner decides whether pull request #21 merges as the base for
the drive manager roadmap proposed in the thread.

## 2026-11-28 drive manager: batch, steps 1 to 4

Plan: the owner agreed the roadmap in the thread and asked for a branch
on top of pull request #21, through step 4 (events) preferably. He also
asked for attach and detach as the verbs for an engine mount (an
aloelite mount is not necessarily a lock), and for "who created this"
to be tracked for later without a schema change. Started 20:23 UTC;
limits.run_minutes is 60, so stop at the first step boundary after it.

Steps, in order. Each is a pull request stacked on the one before:
1. claude/project-thread-wwekkv-1, on claude/project-thread-wwekkv
   (pull request #21). The page is named Drive Manager and is served at
   `/` (`/admin` redirects). Attach and detach wording. The top bar's
   filter becomes a utility bar with a paste mode that saves to the
   volume's /pastes folder, as the Pastes dialog already does.
   manager/ui-spec.yaml starts the web UI spec, held to the template by
   a test.
2. claude/project-thread-wwekkv-2, on -1. Range on
   GET /volumes/<vid>/files/download for both frontends; the preview
   plays media from the route.
3. claude/project-thread-wwekkv-3, on -2. Users: a config file with the
   admin's credentials, users kept in the manager's own database, a
   session cookie, admin-only user routes, sign-in and a Users page,
   and the username as the engine mount's principal. Off unless an
   admin is configured.
4. claude/project-thread-wwekkv-4, on -3. Events: kinds declared once,
   stored in the manager's database, GET /events paged, an Events page.

Also: an issue to track created_by; the design doc shrinks to the
decisions and a pointer to the spec.

Done (stopped at 21:23 UTC, the step boundary after the limit):
- Step 1, pull request #22. 187 manager tests; browser_check and
  ui_check (32) pass.
- Step 2, pull request #24. 200 tests; the media checks (B4) pass.
  doc/ROADMAP.md lost its Range item.
- Step 3, pull request #25. 257 tests; users_check (18) passes on
  desktop and phone. Two commits followed the first: statedb.py imported
  the stdlib sqlite3 instead of aloelite._sqlite (found while writing
  step 4's except clause; nothing here has pysqlite3, so no test could
  have shown it), and the README's route table gained the session and
  user routes.
- Step 4, pull request #26. 286 tests; events_check (16) is new and
  passes on desktop and phone, ui_check gained 4 for sign-in off.
- Issue #23 tracks created_by. The design doc is down to the decisions,
  the roadmap and three open points, and points at manager/ui-spec.yaml.

Decided while building, each stated in its pull request:
- A failed sign-in is not an event; the pause it starts is, and only
  for an account that exists. Anyone can fail a sign-in, so recording
  each would let them push the real history out of events.keep rows.
- Changes to single files are not events. One line each to add.
- manager.started is an event: a restart ends every attachment with no
  volume.detached, and nothing else would say so.
- Events.note logs a history that cannot be written and does not fail
  the request; an undeclared kind still raises.
- No client address is stored.

Not checked: CI. It runs only for pull requests into main, so #22, #24,
#25 and #26 get none until each is retargeted as the one below merges.
The Rust and conformance suites were not run; nothing under rust/,
aloelite/ or conformance/ changed.

Next:
- The owner merges #21, #22, #24, #25, #26 in that order; each needs
  its base changed to main after the one below lands.
- Step 5 (host policy, a volume's Info card), then step 6 (how a drive
  is exposed, starting with one process per FUSE mount). Step 7 waits
  for the access control conversation and the K_u or K_v decision in
  doc/ENCRYPTION.md.
- Worth proposing: a ruff banned-api rule for a direct `import sqlite3`
  outside aloelite/_sqlite.py, tests and bench, so the binding rule is
  checked instead of remembered.
- doc/volume_manager.md and doc/csi_driver.md still say Volume Manager.
  They describe the provisioner, so the rename there is the owner's call.

## 2026-11-28 dev builds on merge: pull request #13 brought up to main

Plan: the owner asked why merging #21 to #26 cut no dev build, then
chose "bring #13 up to date". Merge main into
claude/project-thread-nayceo, resolve the conflicts, run the release
checks, push. Nothing else on this branch.

Done: the cause is that #13 was never merged. main has no `dev_builds`
in .technoproj (`technoproj release dev-tag --if-changed` exits 1 there
and prints v0.5.0-dev.9 on this branch), and its release.yml does not
run on a push to main. v0.5.0-dev.7 and dev.8 came from the nightly,
which GitHub starts 8 to 11 hours after its 06:00 UTC schedule; today's
ran at 14:53 UTC, before the day's merges. Merged main (a3085eb) into
this branch. Two conflicts: this log, where both sides had appended
(the 2026-11-02 entry now sits in date order), and changelog.json,
regenerated with `technoproj-changelog generate`. `technoproj check`,
`technoproj release check-workflow`, `technoproj-changelog check` and
`consistency` pass on the result.

Since the batch entry above: the owner merged #21, #22, #24, #25 and
#26, the last three in one go as a GitHub stack, which rebased the
branches itself. That entry's "Not checked: CI" no longer holds: CI ran
green on every head (started by hand with workflow_dispatch while the
pull requests were stacked) and on main after the merges.

Next: the owner merges #13, and that merge cuts v0.5.0-dev.9. Step 5
starts on its own branch from main at his word ("jump straight to step
5").

## 2026-11-28 drive manager: step 5, host policy

Plan: the owner merged steps 1 to 4 and said to go straight to step 5
(host policy and a volume's Info card) on a branch from main, without
waiting for pull request #13's checks. Outside I0 Seed; his word in the
project thread is the authority. Started 22:12 UTC; limits.run_minutes
is 60, so the run stops at the first part boundary after 23:12.

Step 5 is three parts. Each is a pull request that leaves a working
product, stacked in this order:
1. claude/project-thread-wwekkv, on main. Host policy: who may create,
   import and download a drive (everyone, admins or nobody) and the
   largest single upload. Declared in manager/config.py's one table with
   the runtime flag, enforced by the API, reported by GET /policy, and
   the page does not offer what the caller may not do.
2. claude/project-thread-wwekkv-2, on 1. A limit on a drive's size. It
   has to hold for every client the drive manager serves (the page,
   WebDAV, S3), so it is a page-count cap on the engine connection, and
   the engine's txn() has to stop hiding SQLite's "full" error behind a
   failed ROLLBACK first (seen in a scratch run: a 2 MiB cap answered
   "cannot rollback - no transaction is active").
3. claude/project-thread-wwekkv-3, on 2. A volume's Info card from its
   three-dot menu: its properties, retention editable, PIN change, and
   a chunk size chosen at creation inside a range the host sets.

Reading chosen for the owner's "is upload/download okay?": moving a
whole drive on and off the host (import, download), which is where his
message asked it. Files inside a volume are limited by size, not
switched off. Said in the pull request.

Done, part 1 (pull request #28, 22:33 UTC): the four settings, the API's
refusals, GET /policy and the page. 318 manager tests (31 new), the full
suite 752 passed and 3 skipped here; script/policy_check.py is new (18
checks, desktop and phone) and the four older browser checks pass.
Pull request #13 was brought up to main first, at the owner's word, and
is green; it is his to merge.

Decided while building, each stated in the pull request:
- `nobody` refuses an admin too, and `admins` without a configured
  admin stops the start (config.check, so the launcher prints it).
- GET /policy answers for whoever asks: {who, allowed} per setting.
- The upload limit is read from Content-Length and covers the page's
  two upload routes; a chunked upload to a limited host is a 411.
- `policy` is now a reserved S3 bucket name.

Found: the New volume dialog opened once per page load (a `showCreate`
flag nothing reset; it is in 0.4.0). Fixed in the same pull request,
with a changelog entry of its own and a check in script/ui_check.py.

Learned: `ruff format <path>` formats a file that pyproject excludes
when the path is named, so never name a file under script/ to it. An
entry's name is in the explorer's markup once per layout, so a browser
check needs `:visible`. Werkzeug's test client always sends a
Content-Length; a chunked request is `HTTP_TRANSFER_ENCODING: chunked`
with `wsgi.input_terminated`.

Done, part 2 (pull request #29 on #28's branch, 22:58 UTC):
`policy.max_drive_size`, held by SQLite (`PRAGMA max_page_count`) on
every connection the drive manager opens, so it is one limit for the
page, WebDAV and S3. 507 from the API and WebDAV, 403 QuotaExceeded from
S3, 413 for an import past it. The full suite is 768 passed and 3
skipped (16 new); script/policy_check.py fills a drive and reads the
refusal (23 checks) and the other four browser checks pass.

The plan had the limit and the txn() fix. Building it found four more
things, all in the pull request:
- A streamed write stores each full chunk as it arrives and the engine
  leaves a failed write's chunks for prune_content. Nothing in the drive
  manager pruned, so one upload too large left the drive full. The
  registry now prunes the volume when a write is refused for room
  (registry.reclaim, called by each frontend once it has left the
  session). Decided here and flagged to the owner: prune_content also
  applies retention, and doc/REQUIREMENTS.md leaves "when prune may run"
  open.
- Descriptor.close() released its lock inside the commit that failed,
  so a short write refused at its commit left the entry locked until
  the ttl and unremovable (the lock row refers to the node). Fixed in
  the engine; tests/test_storage_full.py holds both engine fixes.
- A new file whose transfer fails was left as an empty entry by all
  three frontends; drop_unwritten (manager/engine/direct.py) is the one
  place that removes it.
- GET /filesystems reported the file's size, which lags behind the
  write-ahead log (144 KB for a drive holding 1 MiB). It now asks
  SQLite, and only while a log exists, because opening a drive nobody
  has open leaves a log beside it.

Not done, said in the pull request: deleting files does not free room,
because deleted files and earlier versions are kept until a prune that
retention allows. Part 3 has to prune when it makes retention editable.
S3 HeadObject answered ContentLength 0 for a 2 MiB object in the new
test; not looked into. The Rust engine was not checked for either fix.

Learned: a test of a size limit needs noise (os.urandom), because the
engine stores a repeated chunk once. DAV and S3 leave their session
through ExitStack.close(), so an exception never passes through
registry.session's generator; anything that must run on a failed write
has to be called by the frontend. `Config({...})` built in a test is
not coerced, so a size there is an int. A read-only connection to a
WAL drive nobody else has open creates -wal and -shm and cannot remove
them.

Stopped at 23:00 UTC with part 3 not started: it does not fit in what
is left of limits.run_minutes. Next run: part 3 on
claude/project-thread-wwekkv-3, from this branch.

Added after the stop note, inside the hour (23:06 UTC): the S3
HeadObject finding was looked into after all. Werkzeug recomputes
Content-Length from a HEAD's empty body, so every HeadObject answered 0;
manager/dav.py already restamps the header and manager/s3.py now does
the same, with a test. It is in pull request #29 as one more fix.

## 2026-11-28 drive manager: step 5, a volume's Info card

Plan: the owner chose "Start part 3 now" (23:14 UTC) on the card that
followed part 2. Outside I0 Seed, as parts 1 and 2 were; his word in
the thread is the authority. One run of at most limits.run_minutes, on
claude/project-thread-wwekkv-3 from part 2's head, as a pull request
into claude/project-thread-wwekkv-2. No agents.

Also in this run, at his word at 23:21 UTC ("fix the conflicts on PR 28
and 29"): pull request #13 had merged, so main is merged into #28 and
#28 into #29 (the log keeps both sets of entries, the changelog files
are regenerated). This branch starts from that head.

Steps, in order:
1. API. GET and PATCH /volumes/<vid>/info (properties; retention and
   retention_on_delete editable), POST /volumes/<vid>/prune ("free up
   space": prune, then prune_content, and what it gave back), POST
   /volumes/<vid>/pin (change_pin), `chunk_size` on POST /volumes inside
   policy.chunk_size_min and policy.chunk_size_max, and
   policy.volume_settings (who may change a volume's settings).
   Work on a volume itself goes through the attached session's own
   connection when there is one and a short-lived, capped one when
   there is not.
2. Tests: the routes, the policy refusals, and the loop part 2 left
   open (a full drive, delete, change retention, free up space, the
   upload fits).
3. The page: Info in a volume's three-dot menu, chunk size in the New
   volume dialog, on a phone too.
4. A browser check, the two specs, README, changelog.
5. Pull request, checks.

Decided before writing code, to be flagged in the pull request:
- Lean safe (his words): a retention change destroys nothing by
  itself. Freeing up space is a separate, explicit act that says it
  cannot be undone.
- Changing settings (retention, PIN) is one "who may" setting, default
  everyone. Freeing up space is not under it: it removes only what the
  retention in force no longer keeps, which the drive manager already
  does by itself when a drive is full (#29).
- An encrypted volume's settings need this browser to be attached to
  it. A PIN change needs the current PIN and nothing else.

Done, part 3 (23:39 UTC, inside the run): the routes, the three
settings, the Info card and the chunk size chooser, as planned.
manager/test_volume_info.py holds the routes (39 tests) and
script/info_check.py the page (22 checks, desktop and phone);
script/policy_check.py gained the card for an admin and a user (25).
pytest 813 passed, 3 skipped; the pinned lint, the release metadata
checks and the five older page checks pass.

Found while building it:
- The loop part 2 left open closes: a full drive, a delete, "keep
  nothing of a deleted file", free up space, and the upload fits
  (test_changing_what_is_kept_removes_nothing_until_space_is_freed).
- "Saving removes nothing" is true of the save. On a drive at its
  limit the registry's own prune (#29) then applies the new numbers the
  next time a write is refused, without anyone freeing space. The card
  says so: "or when the drive runs out of room".
- A prune's worth is the pages SQLite takes back (PRAGMA
  freelist_count), not the file's size: the file never shrinks
  (auto_vacuum is off), and a later write reuses those pages. The rail's
  drive size therefore does not go down after freeing space. A VACUUM
  would shrink the file; it needs the drive to itself and room for a
  copy, so it is not done here.
- Neither engine has a verb that deletes a volume. "Delete volume" on a
  drive that holds others removes the drive manager's record only: the
  volume's files stay in the drive, count toward its limit and cannot
  be reached again from the page. Not changed here; it needs an engine
  verb in both engines, which is the owner's call. Said in the pull
  request.
- A volume in an imported drive keeps its chunk size, whatever the
  host's range is. The range is for volumes made here.

Not done: the Info card has no per-file retention (the engine has
set_retention per entry) and no list of versions; both belong to
version history and Trash, later in the roadmap. doc/REQUIREMENTS.md
still lists when a prune may run as open; nothing here makes a
requirement false.

Learned: a page check that needs room taken must upload new noise each
time, because a chunk already stored takes none (the first run of
info_check "filled" the drive with the same bytes twice and it fitted).
A push to a stacked pull request whose base is not main started
pull_request runs of both workflows (23:23 UTC, #29), so the hand
dispatch of main.yml is only needed before GitHub has the stack.

Added 23:43 UTC, inside the run: the owner merged #28 (23:37 UTC) and
#29 (23:38 UTC) while part 3 was being finished, so pull request #31,
opened against claude/project-thread-wwekkv-2 two minutes later, was
pointed at main. Nothing was rebased this time: both branches stayed
where they were and main has their heads as ancestors, so this branch
merges into main as it is. With #31, all of step 5 is merged or in
review. Step 6 (exposure) waits for his go.

Added 23:50 UTC, at the owner's comments on the Info card's screenshots
(six pins, 23:46 to 23:48 UTC): "overly conversational language" on the
heading "What this volume keeps", on ", set when the volume was created"
after the chunk size and on the label "Earlier versions of a file";
"verbose/confusing language" on the hint under the two fields and on the
paragraph under Space. Plan, on this branch, for #31:
1. The card reads like a properties panel: a noun for a heading or a
   field, a bare value for a property, one line of hint at most. The
   heading becomes "Retention" (his own word for it), the fields
   "Versions per file" and "Versions per deleted file" with "All",
   "Latest" and a number, or "None". Someone who may not change them
   sees the same two as properties, not as sentences.
2. The same register for everything else #31 put on the page: the Space
   line, the confirm button, what a prune reports, the PIN form, the
   chunk size field in the New volume dialog, the toasts, the event
   sentence.
3. manager/ui-spec.yaml gets the rule, so it holds for what comes next.
   The checks, the README and the changelog entry quote the new labels.
He also answered one open point (23:49 UTC): changing a volume's
settings open to everyone by default is "correct, for now".

Done 23:56 UTC, the wording: the Info card is labels and values. Heading
"Retention"; fields "Versions per file" (All, or Latest and a number)
and "Versions per deleted file" (All, Latest and a number, None); one
hint, "Takes effect when space is freed."; the chunk size is a bare
value; Space has one line, "Permanently removes versions and deleted
files beyond retention.", and its confirm button says "Delete
permanently"; a prune reports "Freed 1.3 MB." or "Nothing to free.";
the PIN form says "Change PIN" and "Confirm new PIN"; encryption is
"Encrypted (convergent)", the engine's own name for the mode. Someone
who may not change retention sees the same two rows as properties. The
New volume dialog marks the "(default)" size and its hint is two short
sentences. Toast "Retention saved"; the event reads "changed the
retention of volume X". manager/ui-spec.yaml has the rule as
rules.wording, and info_check holds the card to it (headings, choices,
bare chunk size). README and the changelog entry say "retention" where
they said "what it keeps".

Checked: pytest manager (375 passed; the full suite was not rerun, only
strings changed and CI runs it), the pinned ruff, the technoproj
checks, info_check (23), policy_check (25), browser_check and ui_check.

Not changed: text the earlier steps put on the page ("Nothing here
yet.", "Create your first volume", "Empty folder, drop files anywhere
to upload"). It is in the same voice, and he has not been asked about
it; said in the reply.

Learned: the owner reads a card as a properties panel. A heading or a
field is a noun, a property is a bare value, a hint is one line. Write
that first, not a sentence to be cut down later.

Added 23:59 UTC: a prune that removes something without a whole page
coming free (an empty deleted file, or content another file still
holds) reports "No space freed.", and one that finds nothing reports
"Nothing to free." For a minute both said "Nothing to free.", which was
not true of the first: what it removed is gone for good.

## 2026-11-29 AdminLTE port, run 1: the shell

Plan (thread "Port drive manager to AdminLTE", started 00:15 UTC on the
owner's request to run it alongside step 6's back-end work): vendor
AdminLTE 4, verify its stylesheet replaces bootstrap.min.css and its
sidebar script copes with Alpine's menu, swap the top bar and rail for its
header and sidebar with every browser check green, then open one pull
request. Only manager/ui/, the UI spec and script/*_check.py are touched
(plus the shared changelog, README is unchanged).

Done:
- AdminLTE 4.10.0 (2026-10-01, MIT) vendored: adminlte.min.css (Bootstrap
  5.3.8 compiled with the layout, its peer dependency matches our bundle)
  replaces bootstrap.min.css; adminlte.min.js loads after bootstrap's.
  Its push menu, treeview and colour toggles are delegated click handlers
  on document, so markup Alpine renders later works.
- Shell: .app-wrapper / .app-header / .app-sidebar (#rail) / .app-main.
  The wrapper is pinned to the viewport so the rail, the explorer and the
  details column scroll on their own as before (our old .app-main is now
  .mgr-content; .app-main is AdminLTE's). Phone: sidebar-expand-md, the
  drawer is open while body has .sidebar-open; a closed drawer is also
  visibility:hidden so Tab skips it; Escape closes it as offcanvas did.
- Gotchas found: AdminLTE's colour mode would follow a dark OS setting
  over light-only colours, so data-lte-color-mode="off". Its
  accessibility script reads out every added .alert-success/.alert-danger
  element through its own live region, so toasts were announced twice;
  each toast now sits inside a plain role=status wrapper.
- The owner said yes (00:25 UTC, decision card) to shortening the older
  text: "No drives", "New volume", "Import a drive: + New",
  "Drive creation: admins only", "Drive limit: 1.0 MB", "No volume open",
  "Empty folder", "No matches for ...", the users and events intros, the
  PIN and password hints, the confirm bodies. The delete-volume dialog is
  left as it is: the parallel thread is building the delete verb.

Checked: all six browser checks, pytest manager (375 passed), pinned ruff,
technoproj check, changelog check and consistency.

Next (run 2): tables and panels as AdminLTE cards, a phone pass, and the
header and sidebar-brand heights (they differ by a few pixels).

## 2026-11-29 AdminLTE port, run 2: cards and the phone

Plan: stacked on #33 (branch claude/project-thread-8f29eq-2); the
coordinator passed on the go and the owner wrote "start" (00:34 UTC).
Listings and panes as AdminLTE cards, header height equal to the
sidebar brand, a phone pass, checks green.

Done: the file list (list and grid), the users table, the Add user form,
the events table, and the sign-in and PIN panes are cards; a table in a
card gets the card's padding on its outer columns. The header is 3.5rem,
AdminLTE's sidebar-brand height, so the two bottom borders are one line.
The Events link's active colour was AdminLTE's grey (its selector won);
it is the rail's blue again. Phone pass by screenshot (390px): header,
drawer, PIN card, list with sizes folded under names, grid, users and
events pages; nothing overflowed and nothing needed changing.

Checked: all six browser checks after the card change, test_ui_spec and
test_web_files, technoproj-changelog check.

Added 00:50 UTC, at the owner's comment on phone-explorer.png ("border
radius is conflicting"): a table's cells painted a square white
background over the card's rounded corners. Tables in a card now have a
transparent background, and their corner cells take the card's inner
radius. Checked: browser_check and ui_check, and a retake.

## 2026-11-29 New aloelite logo

Plan: the owner picked a logo in the project thread (round 4, "O2":
the Aloecraft disc, leaf and drop unmoved, with a white folder glyph
carrying a small blue drop centered in front). Replace it everywhere on
main that shows the logo or an icon, in one pull request. Branch
claude/project-thread-41u546 (session-assigned).

Done: doc/aloelite.svg and doc/favicon.svg are the new SVG; doc/aloelite.png
and doc/icon.png are 768px renders (every doc header and the README load
doc/aloelite.png by URL, so no Markdown changed, and doc/REQUIREMENTS.md
is untouched). The Drive Manager gains static/favicon.svg and a 180px
apple-touch-icon.png, links both, and shows the logo as its sidebar and
signed-out brand instead of the cylinder glyph. `make docgen` copies
doc/favicon.svg into .html_doc, which the generated pages already linked
as /favicon.svg. The candidate sheets and the generator scripts are in the
project's shared files (logo/), not in the repo.

Checked: test_web_files and test_ui_spec (54 passed), pinned ruff on the
test file, technoproj check, changelog generate/check/consistency, and a
screenshot of the manager header with the new brand.

## 2026-11-29 engine: delete a volume (issue #32)

Plan, written 00:24 UTC before any change. Started 00:17 UTC at the
owner's "yes" in the thread to the issue and to building the verb
before step 6. Outside I0 Seed, as the drive manager runs were; his
word in the thread is the authority. One run, 60 minutes, branch
claude/project-thread-wwekkv from main f8ab225, one pull request.

What is wrong today: neither engine can delete a volume. The drive
manager's "Delete volume" on a drive that holds other volumes drops only
its own record: the files stay in the drive, count toward its size
limit, cannot be reached from the page, and creating a volume of that
name again answers 500.

The verb: `delete_volume(fs, volume, force = false) -> void`, raises
not_found, mount_conflict, corrupt. One transaction:
  1. refuse with mount_conflict while a VALID mount is on the volume,
     unless force; with force those mounts end with the volume
  2. locks on the volume's nodes, then its mount rows (their locks
     cascade)
  3. its placements (edge.volume_id), then the root link, then its
     nodes (content, manifests, commits and xattrs cascade)
  4. the volume row
  5. the pool sweep prune_content already runs, so chunks nothing else
     references are gone when it returns
A foreign key that refuses any of it is a damaged file: corrupt, and
nothing is changed.

My decisions, flagged in the pull request for the owner:
- a live mount refuses the delete (lean safe); force is the override
- no PIN is asked for: the settings verbs ask for none, and whoever
  holds the file can delete the file. Access control may change this.
- the verb sweeps the pool itself. purge leaves that to the next
  prune_content, but a deleted volume has no later prune of its own,
  and the space is the point of the issue.
- freed pages are not zeroed, as with every delete here (SQLite's
  secure_delete is off); the file shrinks at the next VACUUM.

Steps, in order:
  1. mount-api.yaml and sql-templates.yaml: the operation and its
     templates
  2. Python: ops.delete_volume, the facade method, `volume delete` in
     the CLI, tests/test_delete_volume.py
  3. Rust: ops::delete_volume, the table and dispatch in aloelite-api,
     `volume delete` in the CLI, the same cases as tests
  4. drive manager: DELETE /volumes/<id> calls it when the drive keeps
     other volumes; POST /volumes answers 409 when the drive already
     holds the name; api-spec.yaml and tests
  5. README, CHANGELOG.yaml (generated files regenerated), the pull
     request

Conformance: every scenario step acts through a mount, so the suite
cannot call a verb that takes the handle (purge.yaml says the same of
the volume settings). Both engines get the same cases as their own
tests. Letting a scenario call a handle-level verb is a change to the
suite's format and to both runners; a suggestion for the pull request,
not this run.

Not touched: manager/ui/, manager/ui-spec.yaml, manager/test_ui_spec.py
and script/*_check.py. The AdminLTE port the owner asked for in another
thread owns the page. doc/REQUIREMENTS.md is the owner's: VOL-1 to
VOL-4 say nothing about deleting a volume, so the requirement goes to
him as a queue item with its text prepared.

Done 00:40 UTC, 23 minutes after the start. (The plan's first line said
00:34 until I checked the clock: it was written at 00:24. Times here come
from `date`, not from my sense of them.)

Built, as planned, on claude/project-thread-wwekkv:
- 5281c74 queue item: the requirement for deleting a volume, text
  prepared, for the owner to write. doc/REQUIREMENTS.md untouched.
- c76fef1 the verb in both engines. mount-api.yaml declares it;
  sql-templates.yaml has its seven leaves (check_volume_mounted,
  delete_volume_locks, _mounts, _edges, unlink_root,
  delete_volume_nodes, delete_volume) and it reuses
  prune_content_chunks. mount_conflict's description now covers a
  mounted volume, and the Rust variant carries its message. Each
  connection forgets the deleted volume's id mint and drops the session
  cipher when the session was on that volume.
- 72c3088 `volume delete NAME [--force]` in both CLIs. A sub-verb can
  have flags now: cli.yaml declares them and both contract tests hold
  them. The Rust parser accepts a sub-verb's flag only after its name,
  as argparse does.
- 7cd55f1 the drive manager: DELETE /volumes/<id> calls the verb when
  the drive keeps other volumes, forced; POST /volumes answers 409 for
  a name the drive's file holds without a record. api-spec.yaml said
  200 and 409 for the delete where the code answers 204: corrected.
- README, CHANGELOG.yaml and the generated files, in the commit with
  this entry.

Checked: pytest (829 passed, 3 skipped, the whole suite), the pinned
ruff, technoproj check, technoproj-changelog check and consistency,
release check-workflow; cargo fmt, clippy -D warnings, and cargo test
--workspace, where everything passes except
a_killed_daemons_mount_does_not_block_a_remount (aloelite-fuse), which
fails here at `fusermount3 -u`: this container has /dev/fuse and no
fusermount3. The assertion is on that command's status, before anything
this run changed could matter, and CI installs fuse3. Not run: the
browser checks (no page file changed).

My decisions, all in the pull request for the owner: a valid mount
refuses unless forced; no PIN; the verb sweeps the pool itself; the
drive manager forces (it has detached its own sessions, and a direct
session's mount has no lease, so a crashed session's row would make the
volume undeletable from the page); `volume delete` never defaults its
NAME and refuses a name two volumes share.

Found, not fixed:
- Deleting is quadratic in a large file. Each node removed makes SQLite
  scan every placement for edge.from_id, because both indexes on
  from_id are partial (archived = 0) and a foreign key check cannot use
  them. Measured with the Python engine, deleting a volume of N files
  beside another of N: 2,000 in 0.27 s, 4,000 in 0.89 s, 8,000 in
  3.8 s. prune and purge pay the same scan per node they remove. The
  fix is a full index on edge (from_id): a schema change that costs
  every write and every file a little, so it is the owner's decision
  and its own run. Said in the changelog entry and the pull request.
- DELETE /volumes/<id> has no guard and no policy setting: any client
  the host admits can delete any volume, encrypted ones included. It
  was so before (the last volume took the drive's file with it); it now
  destroys data in every case. Belongs with access control, which the
  owner has deferred; a `policy.delete_volume` setting would be the
  same shape as `policy.volume_settings`. Said in the pull request.
- Volumes an earlier "Delete volume" left in a drive are still there.
  Nothing lists or removes them. A new volume of such a name is now a
  409 with a reason, not a 500.
- The conformance suite cannot call a verb that takes the handle
  (create_volume, the retention settings, prune, delete_volume). A
  scenario step that names the file, with the harness exposing its
  volumes, would let it. A change to the format and both runners.

Learned: both runners already skip everything volume-level, so "the
same cases in both engines, under the same names" is the convention to
follow until the suite can do it; and measure before calling a verb
done, because the foreign key cost was invisible in every test.

Added 00:40 UTC (from `date`): pull request #35, opened 00:39 UTC and
watched. The "Done" line above says 00:40 and 23 minutes; the clock
said 00:38 when it was written, 21 minutes after the start. Memory and
the design doc (rev 35) say what #35 holds and what it left open. The
AdminLTE port is pull requests #33 and #34 from another thread; they
and #35 share CHANGELOG.yaml, README.md and this log, so whichever
merges later needs main merged into it.

Added 01:22 UTC, after #35 was opened. Pull request #33 (the AdminLTE
shell) merged at 00:44 and conflicted with #35 in this log and in
changelog.json. Main is merged into the branch: both log entries kept,
the changelog files regenerated, pytest 829 passed on the merged tree.

manager-browser failed once on d029398 and passed when the same job was
run again on the same commit. Cause: `new_file` in
script/browser_check.py paused 600 ms after Save and then closed the
editor. A save that has not landed by then (or one that failed) leaves
unsaved edits, the page asks "Discard changes?", and the editor stays
open, so the check timed out waiting for it to close. Reproduced with a
server that holds browser B's upload back 0.9 s (a wrapper in the
scratchpad, not in the repo): the check as it was fails with the same
error every time, and the new one passes 4 runs of 4. With every upload
refused the new check prints the editor's error and fails A3 and B3,
where the old one died on the same timeout.

The check now waits for the title's "unsaved" to go, or for the
editor's error, up to OUTCOME_MS, and `listed_files` waits for the name
its caller looks for. My first attempt waited for a disabled Save
button and was wrong: the button is disabled while it still reads
"Save" for about 3 ms at the start of every save (the page's x-show
runs a moment after its x-bind), and that wait returned early 6 times
in 10. Measured before it went in; the "unsaved" wait read 20 held-back
saves of 20 correctly.

Not known: what held that one save back on the runner. The job keeps no
server log for that step. Here a save takes about 60 ms in the browser,
on main and on the branch alike, and the diff has nothing on the upload
path.

script/browser_check.py was the AdminLTE thread's while its pull
requests were open. #34 does not touch it and merged while this was
being fixed, so main is merged in a second time (changelog.json again;
this entry now follows main's two, where an append belongs). The new
check passes on that page too, and the old one still fails on it with
the save held back. That thread ended when #34 merged, so there is
nobody to tell; the page files are free again. Seen on the page and not
changed here, since it is no part of deleting a volume: closing the
editor while its save is still on the way asks "Discard changes?". It
is in the pull request under "Found, not fixed".

## 2026-11-29 multi-volume crash isolation fixes

Plan: the owner asked (thread "Assess multi-volume crash isolation",
01:08 UTC, "yes please do so") for the fixes found by that assessment;
the coordinator confirmed this thread owns the manager per-process change.
Outside the roadmap (I0 Seed still active), like the last few runs.
Branch claude/project-thread-gf8ywf, one pull request.
1. Engine, both: txn() opens with BEGIN IMMEDIATE. Every txn caller
   writes; a deferred BEGIN upgraded to a write lock fails SQLITE_BUSY at
   once instead of waiting busy_timeout, which surfaced as EIO when two
   daemons wrote volumes in one file.
2. Engine, both: schema install/migration under BEGIN IMMEDIATE, era read
   again inside the lock, so two first opens of a new file cannot race
   ("no such table: edge").
3. Manager: each FUSE mount runs in its own child process. pyfuse3 keeps
   one session per process, so two mounts in one process froze the
   manager. Keep the supervisor's thread per mount as the child's
   babysitter so the lifecycle and its tests stay.
Tests for each, then the Every-run checks and a changelog entry.

Done: all three. Engine: txn() is BEGIN IMMEDIATE in db.py and db.rs;
schema install is one BEGIN IMMEDIATE transaction with the era read again
inside it (db.py _install_schema, db.rs install_schema), and schema.sql
lost its own BEGIN/COMMIT around the directory_listing swap (the whole
script is now one transaction). Manager: manager/engine/mount_child.py is
one mount per process (job and PIN on stdin, stdin EOF = stop, error as one
JSON line on stdout); the supervisor's default runner starts it, the
thread-per-mount lifecycle and test_supervisor.py are unchanged. A child
that dies on its own gets its dead session lazy-unmounted, and is_active
reads false for it. No restart policy yet. doc/volume_manager.md said
"no new process per volume" was a requirement; it now describes the
process per mount (the owner asked for it). fuse_main's docstring no
longer claims one-per-thread works.

Checked: new tests tests/test_shared_file_writers.py and
rust/aloelite-store/tests/shared_file.rs fail on main (2 of 3 Python, 2 of
3 Rust) and pass here; manager/engine/test_supervisor_fuse.py (real FUSE:
two mounts side by side, two volumes of one file writing at once, a killed
child, a killed manager, a wrong PIN). pytest 849 passed; ruff 0.15.8 check
clean, format --check flags the same 5 Markdown files as main; cargo fmt,
clippy -D warnings, cargo test --workspace green; technoproj check,
changelog check and consistency OK. technoproj lockstep check still fails
on goal.md and the sources.yaml dispatch block, as on main.

## 2026-11-29 drive manager: the page calls itself Aloelite

Plan, written 04:08 UTC before any change. The owner asked in the thread
(04:01 UTC, after seeing the new logo beside "Drive Manager"): "Can we
just have it say aloelite most of the time instead of drive manager?".
Outside I0 Seed, as the drive manager runs were; his word in the thread
is the authority. One small run, branch claude/project-thread-wwekkv
restarted from main ef4c96a (its pull request #35 merged at 04:01 UTC),
one pull request.

Where the page names itself today (manager/ui/templates/admin.html):
the tab's title "Aloelite Drive Manager"; "Drive Manager" beside the
logo, at the top of the rail and in the header while signed out; the
header's aria-label; the heading "Sign in to the Drive Manager"; and the
Events page's line "Drive Manager actions, newest first. Not listed:
file changes, FUSE, WebDAV, S3.". The server sends one event phrase,
"the Drive Manager started". admin.js names neither.

My reading of "most of the time": what a person looks at all the time
says the product's name, and "Drive Manager" stays where a text has to
tell this program from aloelite's other parts.
1. "Aloelite" beside the logo (both places), as the header's label, and
   "Sign in to Aloelite". Capital A: the tab's title and the docs write
   the name so; the command stays `aloelite`. A guess at his taste, said
   in the pull request.
2. Unchanged: the tab's title (it already begins with Aloelite, and a
   title has to tell this tab from the docs), the Events page's line and
   the event phrase (they tell what was done through this program from
   FUSE, WebDAV and S3), the start-up line, the documentation, and the
   component's name everywhere in code and specs.
3. manager/ui-spec.yaml says it (meta.shown_as, rules.naming) and
   manager/test_ui_spec.py holds the page to it.
4. CHANGELOG.yaml, one line under 0.5.0 changed; regenerate.
5. Before and after screenshots, desktop and phone, to the project's
   files. Checks: pytest, pinned ruff, technoproj and changelog checks,
   script/browser_check.py, and users_check.py for the sign-in pane.

Not in this run: the sign-in card's person glyph (he has not answered
whether the logo goes there), and a title that names the open volume.

Added 04:16 UTC. At 04:12 UTC, with the change made and checked on main,
the owner wrote in the thread: "Rebase on top of,
https://github.com/Aloecraft-org/aloelite/pull/37". Nothing was pushed
yet, so the two commits were replayed onto #37's head e10b523, which
holds main ef4c96a: this entry now follows #37's, and changelog.json and
CHANGELOG.md are regenerated from the merged CHANGELOG.yaml. The pull
request targets #37's branch, claude/project-thread-gf8ywf, and says so
in its first line.

Done: admin.html says "Aloelite" beside the logo in both places, as the
header's aria-label and in the sign-in heading. ui-spec.yaml gains
meta.shown_as and rules.naming; test_ui_spec.py gains
test_the_page_calls_itself_what_the_spec_says, which fails on the page
as it was (['Drive Manager', 'Drive Manager']). The changelog's logo
entry gains a sentence. Unchanged, as planned: the tab's title, the
Events page, the event phrase.

Checked on main before the move: pytest 830 passed, 3 skipped. On #37's
head after it: pytest 833 passed, 4 skipped; pinned ruff; technoproj check, changelog
check and consistency, release check-workflow; script/browser_check.py
(12 checks) and script/users_check.py (18, sign-in on, desktop and
phone), both before and after the move. No Rust file is touched and
cargo was not run again: rust/ under this change is byte for byte #37's
(tree 7154044), which its own rust job passed on e10b523. Screenshots,
before and after, desktop and phone, are in the project's files
(manager-ui/, logo-* before and name-aloelite-* after).

Two guesses the pull request puts to him: the capital A, and leaving the
tab's title as it is.

Added 05:32 UTC. The owner merged #37 into main at 05:27 UTC (4a114ca,
whose tree is e10b523's) and #38 fifty-nine seconds later. #38 still had
#37's branch as its base: GitHub had not moved it to main in between,
and neither had I. So #38 was merged into claude/project-thread-gf8ywf
(merge commit 0725535), and main still says "Drive Manager" in all three
places. Nothing is lost: this branch's three commits go to main in a new
pull request, with this note as the fourth.

My mistake, not his: the thread reply told him "merge #37 first, then
#38", which he did. Yesterday's stack of this thread's own branches was
rebased and retargeted by GitHub when its bottom merged, and I took that
to hold for a pull request on another thread's branch. Seen today: it
did not happen within the minute.

Checked for this note: the code is the tree the checks above ran on
(main's tree is e10b523's, and only this file differs from 856536b), so
pytest and the browser checks were not run again. Run again: pinned
ruff, technoproj check, changelog check and consistency, release
check-workflow.

Finding for the next stack on a branch this thread does not own: open
the upper pull request as a draft, so it cannot be merged into the lower
one's branch. When the lower one merges, set the upper one's base to
main, read its checks there, and only then mark it ready.

## 2026-11-29 Logo: the folder opens toward the viewer

Plan: the owner asked to see the merged logo (PR #36) with the folder
opening toward the observer, then picked "V4" (front flap tipped
furthest, a page inside, the inside of the folder dark slate) and said
"Put v4 on main". Replace the same files #36 placed; one pull request.

Done: doc/aloelite.svg, doc/favicon.svg and manager/ui/static/favicon.svg
are the V4 SVG; doc/aloelite.png, doc/icon.png (768px) and
manager/ui/static/apple-touch-icon.png (180px, white background) are
re-rendered. The 0.5.0 changelog bullet says "an open folder". No code
or markup changed.

Checked: technoproj-changelog generate, check and consistency.

## 2026-11-29 0.5.0 readiness review

Plan: the owner asked (thread "Prepare the 0.5.0 release", 05:31 UTC) for
a deep look for bugs and doc problems and to get ready for 0.5.0. Outside
the roadmap (I0 Seed still active), like the last few runs. Branch
claude/project-thread-r7l2ti, one pull request. No tag, no publish: those
wait for his word.
1. Run every check in .claude/CLAUDE.md on main 4a114ca.
2. Read the release path end to end: installers against the live mirror
   and GitHub, the dev builds, the Benchmarks runs on main, the image.
3. Probe the drive manager's routes for what a client can make it do.
4. Fix what blocks 0.5.0 and is ours to fix; list the rest for him.

Checked on main: pytest 832 passed, 4 skipped; ruff 0.15.8 check and
format clean; cargo fmt, clippy -D warnings clean; cargo test all green
but `a_killed_daemons_mount_does_not_block_a_remount` (no fusermount3
here, as before); technoproj check, changelog check, consistency and
release check-workflow OK; lockstep check fails as on main.

Found and fixed here:
- `mount_name` on POST /volumes/<id>/mount was a path. "../outside" made
  the supervisor makedirs + chmod 0777 a directory outside mnt_dir and
  mount over it (reproduced with the faked backend). Now one directory
  name (MOUNT_NAME_RE in supervisor.py), else BadMountName -> 400.
- install.sh / install.ps1 `dev` took the index's first dev row. The
  mirror's releases.json lists dev.12, dev.9, dev.8, dev.11, dev.10, so
  order is not a property of the index. Now the highest number.
- CHANGELOG 0.5.0 had no `upgrading` for the era 3 -> 5 break (checked:
  a 0.4.0-written file opens and reads in both engines at 0.5.0 and 0.4.0
  then refuses it) and no `known_issues`.
- README and GETTING_STARTED named `aloecraft/aloelite-manager`, which
  exists on no registry, and `docker pull aloecraft/aloelite` (Docker Hub,
  last pushed 0.3.5). They now name ghcr.io/aloecraft-org/aloelite, what
  release.yml pushes.

Found, not fixed (in the reply to the owner): the Benchmarks `measure`
job has failed on every push to main since #14 because PostgreSQL crashes
on the Python FUSE daemon during pgbench init (Rust daemon fine); GHCR
anonymous pull answers "authentication required" (package private?); the
mirror is stale (generated 00:20 UTC, newest dev.12 while GitHub has
dev.17) and carries dev builds RELEASING.md says are never mirrored;
the 0.5.0 summary covers only the aloelite-api crate; README is 718
lines against the one-screen rule; `aloelite-fuse` without pyfuse3 dies
with a traceback; issue #20; doc/HANDOFF-* still in doc/.

## 2026-11-29 drive manager, step 6: a drive's mount

Plan, written 07:27 UTC. The owner wrote "Go" in the thread at 07:21 UTC,
to my "Step 6 (exposure) is next here and starts when you say go."
Outside the roadmap (I0 Seed is still active), like the last runs. Branch
claude/project-thread-wwekkv, started again from main 676ab4e. One pull
request. The limit is 60 minutes, so it ends by 08:21 UTC.

Step 6 in his words (thread, 2026-11-28): "I could imagine the drive has
a fuse mount on the filesystem, and then volumes could be mounted and
unmounted to that, showing up as subdirectories under that mount." Its
first part, one process per FUSE mount, is on main (#37). This run is
the next part, a drive's mount. WebDAV settings in the page, and S3 and
replication status, are later runs.

My reading, for him to overrule: a drive's mount is one directory on the
host, <mnt>/<name>. A volume mounted to it is a FUSE mount of its own, in
its own process as #37 built it, at <mnt>/<name>/<volume>. It is not one
FUSE session for the whole drive: that needs a daemon that serves
several volumes, in both engines, and it would put a drive's volumes
back in one process.

Depends on #40 (thread "Prepare the 0.5.0 release", open, being rebased
at 07:25 UTC): it makes a mount name one directory name
(MOUNT_NAME_RE, BadMountName in manager/engine/supervisor.py), which is
exactly what a drive's directory and a volume's place under it are made
of. I found the same hole reading the mount route and leave the fix to
#40. This branch goes on top of #40's rebased head; if #40 is still open
when this is ready, the pull request is a draft into #40's branch.

1. Store: a drive records its mount's name (FilesystemRecord.mount_name).
2. Supervisor: a volume can be mounted under a drive's directory
   (<mnt>/<drive>/<volume>), both names held to #40's rule.
3. API: POST and DELETE /filesystems/<fid>/mount, and GET /filesystems
   says where a drive is mounted. Mounting a drive mounts each of its
   volumes that needs no PIN. An encrypted one is mounted to it with its
   PIN through POST /volumes/<vid>/mount, which lands under the drive's
   directory while the drive is mounted. Unmounting a drive unmounts its
   volumes. Events drive.mounted and drive.unmounted.
4. A drive's mount ends with the drive manager: shutdown and the
   start-up recovery clear it. Coming back after a restart is not in
   this run.
5. api-spec.yaml, doc/volume_manager.md where it becomes false,
   CHANGELOG.yaml.
6. The page (a drive's menu: Mount, Unmount, its path; a volume's menu
   under a mounted drive) only if 1 to 5 are green by 07:55 UTC.
   Otherwise it is the next run.

Tests: the routes with the faked supervisor, and real FUSE beside
manager/engine/test_supervisor_fuse.py. Then the Every-run checks.

Done by 07:49 UTC. 1 to 5 as planned, and 6, the page, since 1 to 5 were
green at 07:45 UTC.

- Store: FilesystemRecord.mount_name, .mountpoint.
- Supervisor: mount(..., under=<drive>), mount_drive, unmount_drive;
  shutdown clears a drive's mount; a volume is never mounted over a
  drive's directory; an existing directory is taken over only when it is
  empty and nothing is mounted on it.
- Start-up recovery: a stale drive mount is cleared, with the empty
  directories its volumes were mounted on. A directory that holds data
  is left.
- API: POST and DELETE /filesystems/<fid>/mount; GET /filesystems carries
  mount, and a mounted volume's host_path; POST /volumes/<vid>/mount
  lands under a mounted drive's directory and refuses mount_name and
  persist there; events drive.mounted, drive.unmounted.
- The page: "Mount the drive" and "Unmount the drive" in a drive's
  three-dot menu; the drive's host path under its name in the rail; a
  volume left out says why in a toast ("vault: PIN required"); the
  volume's FUSE dialog under a mounted drive shows the drive's path and
  asks for no name. A mounted volume's line in the rail now shows the
  host's path (it showed the manager-internal one). ui-spec.yaml
  drive_mount says so.

Beyond the plan, each because a drive's mount would be wrong without it:

- A volume has one frontend. On main, a browser's attach of a
  FUSE-mounted volume, and a second FUSE mount under another name, both
  answered 200, and the record forgot the first mount: after the
  "unmount" two mounts were still served with no record of them (seen
  by running those three requests against 3772d81). Both answer 409
  now. A
  FUSE mount of an attached volume ends the browsers' sessions once it
  is up.
- When none of a drive's volumes can be mounted and at least one failed
  (a host without FUSE), the directory is removed again and the request
  answers 500 with the reason. A drive whose volumes only wait for PINs
  is mounted.
- A volume's own mount cannot take a mounted drive's name, and a drive
  cannot take a name a mount holds: 409 "mount name is taken".
- A volume's directory is its name as one directory name, or its id when
  another volume of the drive would take, or already holds, the same.

Checked:

- pytest, the whole suite: 911 passed, none skipped (126 s), with FUSE
  available. The last edit after that run was a double-click guard in
  admin.js; test_ui_spec.py, test_drive_mount.py and test_api_spec.py
  were run again after it, and the browser run too.
- 42 new tests: 33 in manager/test_drive_mount.py (the routes over the
  real supervisor with the runner faked, one of them through real FUSE),
  7 in manager/engine/test_supervisor.py, 1 through real FUSE in
  test_supervisor_fuse.py, 1 in test_ui_spec.py. The 38 that existed
  before the page part all failed on 3772d81.
- Real FUSE ran here: this container had neither fusermount3 nor
  pyfuse3, so I installed fuse3 (apt) and pyfuse3 (pip) for the session.
  CI's test job installs both.
- The page in a real browser, by hand: a scratch launcher with real FUSE
  under a scratch mount directory, 16 checks at 1280 px and at 390 px,
  no page errors. Screenshots: /mnt/project-files/manager-ui/step6-*.png.
  Not committed as a check: CI's browser job has no FUSE, and the stock
  server's mount directory is fixed at /mnt.
- script/browser_check.py (the one CI runs) against a stock server: ALL
  PASS.
- ruff 0.15.8 check and format check, technoproj check,
  technoproj-changelog check and consistency, technoproj release
  check-workflow: OK. No Rust file is touched, so cargo was not run.
- doc/REQUIREMENTS.md says nothing about the drive manager's mounts:
  this needs no requirement and makes none false. Not edited.

Not built, to say so plainly:

- One FUSE session for a whole drive (my reading above chose a directory).
- A drive's mount coming back after a restart.
- From the page: choosing the directory's name, and giving PINs while
  mounting the drive (an encrypted volume is mounted from its own
  dialog afterwards). The API takes both (name, pins).
- A committed browser check for the page part.
- WebDAV settings in the page, S3 and replication status: later runs.

Found, not changed:

- FUSE mounting, a volume's and now a drive's, is open to everyone who
  can use the page; no policy.* setting covers it. An encrypted volume
  mounted on the host is read by every client through the page, as
  before (the FUSE frontend is not gated by PIN sessions).
- recover_stale_mounts runs fusermount3 unguarded: on a host without it,
  a stale FUSE record stops the start with FileNotFoundError.
- The stock server's mount directory is a constant (/mnt, MANAGER_MNT).
- doc/volume_manager.md, "Mounting", step 3 still says a thread calls
  trio.run; false since #37. The file is far past one screen.
- host_path is built from HOST_MNT_PREFIX (/mnt/aloelite), right only
  where the container's /mnt is bound there.

Afterwards, the same day. The pull request is #43, opened 07:51 UTC as a
draft on #40's branch. CI/CD dispatched on this branch passed on 7a89701
(run 229, all nine jobs). The design doc's "What is next" says step 6
has started, and its "Still open" carries the reading of a drive's
mount with a suggestion.

#40 merged into main at 16:43 UTC (7b47d93, the same tree as 600df0f).
GitHub left #43 on #40's branch, as it left #38 on #37's, so I set its
base to main at 16:44 UTC; GitHub took the change. Merging this branch
into main gives this branch's tree, the one run 229 tested. A base
change starts no checks, and this note's push does: they are read on
the pull request into main before it is marked ready.

## 2026-11-29 Logo: V2 instead of V4

Plan: the owner looked at V4 on main (#41) and said "Actually, make it
v2 on main". Round 5 "V2": the folder open toward the viewer, flap
tipped less than V4, no page inside, the inside dark slate. Same files
as #41; one pull request.

Done: the same six files re-rendered from V2 (doc logo and favicon SVG,
doc PNGs at 768px, manager favicon and 180px apple-touch icon). The
changelog's "an open folder" still holds, so it is unchanged.

Checked: doc/aloelite.png matches a fresh render of the round 5 V2 SVG
(0 pixels differ); test_web_files.

## 2026-11-29 a conflict-free pull request flow

Plan: the owner asked for a flow where one merge stops sending every other
open pull request back for a conflict fix and a full re-run. Nearly every
conflict was in two places technoproj owns: the top of the newest
CHANGELOG.yaml entry (and so CHANGELOG.md and changelog.json) and the end
of this file. So the fix is in technoproj, and this repo takes it up when
a technoproj release carries it. Here: CI for an integration branch `dev`
and its merge queue (this pull request), and the rule and authority for
it (a PROPOSAL pull request of its own).

Done:
- technoproj #28: changelog fragments (`changes/<pr>-<slug>.yaml`,
  folded at release by `technoproj-changelog fold`) and the run log as
  one file per run (`.claude/log/YYYY-MM-DD-slug.md`). Not released.
- Here: main.yml runs on pull requests into `dev` and on `merge_group`;
  benchmark.yml's smoke job on pull requests into `dev`. No push trigger
  on `dev` (technoproj ci check), and nothing releases from it.
- `.github/rulesets/dev.json`: the ruleset the owner imports for `dev`,
  with the nine CI/CD jobs required and a merge queue.
- `dev` created from main at 2ac9308 (after #42 merged).

Found, not changed: release.yml's concurrency never cancels, which
technoproj ci check (on technoproj main, not v0.4.1) reports.

Next: the owner merges technoproj #28 and cuts a technoproj release; then
one pull request here bumps the pin, places the new shared rules, turns
on `fragments` and starts `.claude/log/`.

## 2026-11-29 WebDAV sign-in and lockout settings

Plan: thread "Plan access control and OIDC". Investigation first (issues
#46 engine key slots, #47 drive manager access control, both titled
"[Draft until 0.5.0]" at the owner's ask). It found that `/dav` served an
unencrypted volume with no credential while sign-in was on. The owner
said yes to the fix, with the lockout as two settings (attempts, delay;
-1 infinite). One branch from `dev`, one PR into `dev`; keep the
`manager/dav.py` edit small, since the UI thread's WebDAV-in-the-page
work edits it too.

Done: `signin.lockout_attempts` and `signin.lockout_seconds` (runtime
settings, -1 = never pause / no end; a new password or a restart ends an
endless pause). `Users.check_basic` checks a WebDAV Basic pair, counts
failures apart from the page's, and remembers a correct pair for
`BASIC_CACHE_SECONDS` (a changed password or a removed user ends that).
`/dav` on an unencrypted volume needs a user while sign-in is on; the
encrypted path (PIN) is unchanged. Changelog: 0.5.0 `security`.

Read as: -1 attempts means never pause; -1 seconds means a pause with no
end. Said in the PR.

Next: a draft issue for the page to show and set the two settings and to
say what WebDAV asks for.

## 2026-11-29 a mount without FUSE answers 503 (issue #20)

Plan: the owner agreed in the project thread to fix #20 for 0.5.0. One
pull request into `dev` on claude/project-thread-hn84j6. Leaves
manager/dav.py alone (another thread is on it).
1. preflight: `fuse_missing()` names what is missing (/dev/fuse,
   fusermount3, pyfuse3), and `_lazy_unmount` tolerates a missing
   fusermount3 so a rollback cannot hide the first error.
2. errors: `FuseUnavailable` (-> 503). The supervisor raises it from
   `mount` and `mount_drive` before it makes a directory, unless a custom
   runner is injected (tests bring their own FUSE).
3. api: both mount routes answer it with the spec's 503 and a JSON
   error; api-spec.yaml adds the 503 to the drive's mount.
4. Tests, a 0.5.0 `fixed` bullet, ruff, pytest.

Done: all four. `MountSupervisor(fuse_check=)` is the new injection
point; a custom `fuse_runner` turns the default check off. The drive's
mount route checks before it makes the directory, so a host without FUSE
no longer makes and removes one. pytest 882 passed, 5 skipped (the FUSE
modules); ruff 0.15.8; the four technoproj checks.

Next: the owner merges the pull request into `dev` with the batch.

## 2026-11-29 drive manager, step 6: WebDAV settings in the page

Plan: the owner's go for the next run of step 6 ("Check those out and then
continue with step 6", after the dev flow landed). Outside the roadmap, like
the runs before it: roadmap.md is still at I0 Seed. This is this thread's
first run under .claude/rules/integration.md: the branch starts from `dev`
(6b818e6, equal to main) and the pull request targets `dev`.

His words for it (2026-11-28): "since WebDAV is already an HTTP protocol,
this should be fully configurable (if enabled) through the web UI. Like I'd
want to do it per volume, per drive, etc."

Today WebDAV is one switch at start-up (`--webdav`, ALOELITE_WEBDAV,
`create_app(webdav=)`), and then `/dav/<volume>` serves every volume.

The reading for this run, to put to him:
- The start-up switch stays the host's gate ("if enabled"). No page for the
  host's switch: there is no settings page yet.
- A drive has a setting and a volume has one. A volume's own setting wins,
  else its drive's, else on. So a host that serves WebDAV today serves the
  same volumes after this change, until someone turns one off.
- A volume WebDAV does not serve does not exist over WebDAV: 404, and its
  name no longer makes another volume's name ambiguous.

Steps:
1. Store: `webdav` on FilesystemRecord and VolumeRecord (true, false, or
   null for "not set"), and one function for what is in force.
2. dav.py: serve only what is in force. Also mend what #43 left in dav.py:
   a request for a FUSE-mounted volume opens a direct session and rewrites
   the record as direct, so the store forgets the host mount. A volume has
   one frontend, so such a request is refused (409), the record untouched.
3. API: PUT /filesystems/<fid>/webdav and PUT /volumes/<vid>/webdav, the
   setting and what is in force on GET /filesystems and GET /volumes,
   `policy.webdav` for who may change it, two event kinds.
4. Page: "Turn on WebDAV" and "Turn off WebDAV" in a drive's menu; a WebDAV
   section on a volume's Info card with the setting and the address.
5. Tests first for 1 to 3, the page spec and its test, the browser check
   (CI starts its server with WebDAV on), docs, changelog.

Not in this run: S3 and replication status (the next run of step 6), a
host-wide switch in the page, WebDAV and a host mount on one volume at the
same time.

Done by 17:56 UTC, steps 1 to 5 as planned:
- Store: `webdav` on both records, and `webdav_on(volume, drive)` in
  manager/engine/store.py for what is in force.
- dav.py: `_require_volume` answers 404 for a volume not in force, by id
  and by name, and resolves a name among served volumes only. `_dispatch`
  answers 409 "mounted on the host" before any session is opened, and
  `_mark_mounted` does not write over a host mount's record.
  `_session_token` is untouched: pull request #49 (another thread, sign-in
  for a plain volume on /dav) edits it.
- API: the two PUT routes ({"enabled": true | false | null}), `webdav` on
  GET /filesystems for each drive and volume (null on a host that does not
  serve WebDAV), `policy.webdav`, the kinds `drive.webdav_changed` and
  `volume.webdav_changed`. A volume's route is gated like its other
  settings: 401 for an encrypted volume the caller has not attached.
- Page: "Turn off WebDAV" and "Turn on WebDAV" in a drive's menu; on a
  volume's Info card a WebDAV section with "Same as the drive (On|Off)",
  "On", "Off", the address with Copy, "Not served while mounted on the
  host", and "Password: The volume's PIN" for an encrypted volume.
- script/webdav_check.py, and CI's browser job starts its manager with
  ALOELITE_WEBDAV=1 and runs it after browser_check.py. doc/WEBDAV.md
  ("Which volumes"), doc/volume_manager.md (the two routes), CHANGELOG.yaml.

Beyond the plan, found by the page against real FUSE: #43 (my own work)
mounted a drive's volume first and ended its browser sessions after. The
engine refuses a mount under an attached volume (`MountConflict: an rw
mount already covers this subtree`), so on a real host "Mount the drive"
answered 500 for a drive with an attached volume, and #43's test passed
only because the faked runner did not refuse. Now `_fuse_mount` in api.py
checks the PIN and the name, ends the sessions, then mounts, for a drive's
mount and a volume's own. A mount that then fails leaves the volume
detached. The faked runner in test_drive_mount.py now refuses what the
engine refuses: with it, #43's own test fails on dev and passes here.

Checked:
- pytest: 935 passed (115 s), after the last code change except one line
  ruff format rejoined in api.py; the four manager modules that cover it
  passed again after that (99). manager/test_webdav_settings.py is new (15
  tests, one through real FUSE, all failing before the change).
- ruff 0.15.8 check and format --check, technoproj check,
  technoproj-changelog check and consistency, technoproj release
  check-workflow: all pass.
- script/browser_check.py, then script/webdav_check.py, against one stock
  manager started as CI starts it: both pass (26 checks in the new one, a
  WebDAV client that is not the browser, 1280 px and 390 px).
- The same page against a manager with real FUSE mounts under a scratch
  directory (a scratch script, 32 checks): the card says "Not served while
  mounted on the host", the client gets 409, the mount stays the volume's,
  and it is served again after "Unmount the drive".

Not built, to say so plainly:
- No switch in the page for the host. Whether a host serves WebDAV is
  still decided at start-up.
- A volume cannot be served over WebDAV and mounted on the host at once.
- The drive's setting shows only as its menu action and on each volume's
  card. The rail has no WebDAV mark.
- The address on the card is by id. The by-name address is not shown.
- CI's browser job has no FUSE, so the 409 is covered by pytest only.
- S3 and replication status: the next run of step 6.

Found, not changed:
- A plain volume is served on /dav without a credential, sign-in on or
  off. #49 changes that, and issue #50 asks for the Info card to name the
  sign-in as the WebDAV password. This run's card names no password for a
  plain volume.
- `policy.webdav` defaults to everyone, like `policy.volume_settings`.
- Turning WebDAV off for a volume does not end the sessions WebDAV
  clients opened on it. The 404 comes before any session is used (checked
  in the browser run). That such a session then stays in the registry
  until the manager stops is read from the code, not tested.
- doc/WEBDAV.md says a volume is addressed by id only. dav.py also takes a
  unique name.

After the pull request opened (#51, 17:56 UTC):
- CI's browser job failed once. Its Playwright launches the headless
  shell, which refuses navigator.clipboard.writeText ("Write permission
  denied") unless the context is granted it, so the page said "Copy failed"
  and the check waited for "Address copied". Reproduced here with the
  headless shell binary. The full Chromium the check had run in allows the
  write. The check now grants the clipboard and compares it with the
  address on the card. The page is unchanged: a person's browser lets a
  click write to the clipboard.
- #49 (sign-in for a plain volume on /dav) landed in dev first, 17:59 UTC.
  Merged dev into the branch: manager/api.py (the blueprint call keeps
  url_prefix and takes #49's users and on_paused), this log, and
  changelog.json (regenerated).
- With #49 in the tree, a host-mounted plain volume asks for the sign-in
  before it answers 409 while sign-in is on (one test, failing before the
  change). An encrypted one answers 409 without its PIN, because checking
  a PIN opens a session beside the mount.
- Not built, with #49 in the tree: the Info card does not say that a plain
  volume's WebDAV asks for the drive manager sign-in while sign-in is on.
  Issue #50 has it.
- Checked on the merged tree: pytest 945 passed (125 s); ruff check and
  format --check; the four technoproj checks; browser_check.py then
  webdav_check.py (26 checks) in the headless shell against one stock
  manager with ALOELITE_WEBDAV=1.

After the owner's lean on the default (18:14 UTC). This part came after
the run's first hour, as follow-up on his and the coordinator's words on
#51, not as new work:
- He wrote of "with no setting, WebDAV is on": "I think the answer is no,
  but I don't know the context to say for sure". The last word is now
  off: a volume's own setting wins, then its drive's, else it is not
  served. `drive_webdav_on` in manager/engine/store.py states it once,
  for dav.py and for the API's answer. A decision card in the thread asks
  him to settle it: off, on, or off with a host setting that makes unset
  mean on.
- What off costs: a host started with --webdav served every volume and
  now serves none until WebDAV is turned on for a drive or a volume, once.
  CHANGELOG.yaml says so under `changed`. doc/WEBDAV.md, the README's
  WebDAV section, doc/WINDOWS.md and the comment in
  script/windows/Install-AloeliteTasks.ps1 gain the step. The Windows
  script's commands are unchanged, and neither it nor the guide was run
  on Windows.
- manager/test_webdav_settings.py rewritten for the default (19 tests).
  manager/test_dav.py's volumes are turned on, since unset is off.
  script/webdav_check.py starts from Off and turns WebDAV on from a
  volume's Info card and from the drive's menu (28 checks).
- #48 (a mount on a host without FUSE answers 503) landed in dev. Merged
  dev into the branch: this log (dev's entry first), CHANGELOG.yaml (both
  first `fixed` bullets kept), the generated files regenerated. Having
  both made a gap: this branch's `_fuse_mount` ends a volume's sessions
  before it mounts, so a host without FUSE would have ended them and then
  answered 503. `MountSupervisor.require_fuse` (public now, it was
  `_require_fuse`) is asked before the sessions end (one test in
  test_drive_mount.py, failing without the change).
- Found, not changed: doc/WINDOWS.md says an unencrypted volume needs no
  credentials at all. Since #49 that holds only while sign-in is off.
- Checked on the merged tree: pytest 952 passed (128 s); ruff 0.15.8
  check and format --check; technoproj check, technoproj-changelog check
  and consistency, technoproj release check-workflow; browser_check.py
  then webdav_check.py (28 checks) in the headless shell against one
  stock manager started as CI starts it. One docstring in store.py
  changed after the full run, and the two WebDAV test modules passed
  again after it (107).

## 2026-11-29 drive manager: the last page items for 0.5.0

Plan, set at 19:45 UTC on the owner's word of 19:42 UTC: "Let's leave the
install script as rust only. Open an issue to reconcile rust with manager in
0.5.1, then knock out the remaining UI tasks in one go if you can." Outside
the roadmap, like the runs before it (roadmap.md is at I0 Seed). One pull
request into `dev`, one commit per item, pushed as each is done. No agents.

1. Issue #52, "[Draft until 0.5.0] Reconcile the Rust build with the drive
   manager", holds the gap and today's measurements.
2. The page offers a host mount only where the host can make one.
3. The Info card names the sign-in a plain volume's WebDAV takes (one part
   of #50; the rest of #50 is not in this run).
4. S3 and replication status, display only. His words (2026-11-28): "the UI
   should at least be able to display some info from these things, and the
   manager should not get in the way of being able to set up S3 or
   replication."
5. A mount the drive manager did not start shows in the page.

Done by 20:20 UTC:
- 2: `GET /policy` gains `host_mount {allowed, missing}`, asked of the
  supervisor on each request (`MountSupervisor.fuse_missing`). The page
  hides "Mount the drive" and "FUSE mount…" where it is false. CI's host has
  no pyfuse3, so script/browser_check.py now checks the entries against the
  answer there; here it was run against a host with FUSE and one without,
  and against the page as it was, where it fails.
- 3: "Sign-in: Drive manager user" on the card's WebDAV section, for a plain
  volume while sign-in is on. script/users_check.py now wants a host that
  serves WebDAV and walks it with a WebDAV client (401, then 207 with the
  user's pair).
- 4: `GET /s3` and an S3 section on the Info card. manager/s3.py gained
  `S3Frontend`, `S3Activity`, `bucket_state` and `NOT_SERVED`. Replication
  status is the frontend's own counters for the volume since the process
  started (last write, writes, reads, errors with the last code); nothing
  is read from a replica. script/s3_check.py is new and local, like the
  other page checks that need their own host.
- 5: `other_mounts` on each volume in the lists, and the "in use" badge with
  "In use by another program". Tried in a browser beside a real Rust
  `aloelite-fuse` (0.5.0-dev.24) on a scratch mountpoint; no committed
  browser check does that, manager/test_other_mounts.py uses a second
  Python process.

Narrowed against what I told the owner at 19:30 UTC: I said the page would
"not attach over" such a mount. It still attaches. The engine lets mounts
overlap on purpose (operations.mount, D-4: "authorization, not
correctness"), the page's own sessions all pass allow_overlap, and a
refusal built on mount rows would lock people out through a stale row.

Found on the way, fixed in the same pull request, each in the commit of the
item that found it:
- The S3 frontend served a volume mounted on the host: it opened a session
  beside the mount and rewrote the record as attached, the bug #51 fixed
  for WebDAV. Now 409 InvalidBucketState, record untouched.
- A killed drive manager held its volumes for ever: its mounts have no
  lease and named no holder, so a FUSE daemon was refused the volume. The
  registry now passes `holder=identity()` and retires dead holders' mounts
  at unlock. Tried both ways with the dev.24 builds (refused before,
  mounted after).
- "Locked" is a retired word (ui-spec.yaml vocabulary). My first wording of
  one S3 reason used it and test_ui_spec.py did not see it, because it only
  reads literals with a space in them. The reason now reads "Encrypted, not
  attached". The test's blind spot is still there.

Not done, and why:
- A mount left by a drive manager older than this change names no holder.
  Nothing retires it, and no command does either: `aloelite mounts` lists
  mounts and there is no verb to end one.
- The "Who is attached" list does not mark which rows are another
  program's.
- S3 holds each body (64 MiB) and a multipart upload (1 GiB) in memory.
  doc/S3.md says so already; the nano measurements of this morning did not
  cover S3. `GET /s3` reports what is staged.
- The rest of #50, the page mounting through the Rust daemon, and the
  install script: #52, 0.5.1.

Checks: pytest, ruff 0.15.8, technoproj check, technoproj-changelog check
and consistency, technoproj release check-workflow, script/browser_check.py
and script/webdav_check.py as CI runs them, script/users_check.py and
script/s3_check.py against their own hosts. No Rust file changed.

## 2026-11-29 Logo: big folder, green drop in front (B3)

Plan: the owner asked for the logo on main (V2) with the folder big and
the green Aloecraft drop moved from behind the folder onto its front,
replacing the small blue drop; he picked round 6 "B3" (folder about
1.75x, vertically centred on the disc, larger drop) and said "put that
in". First logo change under the dev flow (.claude/rules/integration.md):
branch from dev, pull request into dev.

Done: the same six files as #42 re-rendered from B3 (doc logo and
favicon SVG, doc PNGs at 768px, manager favicon and 180px apple-touch
icon). The 0.5.0 changelog bullet describes the new mark; regenerated.

Checked: doc/aloelite.png matches a fresh render of the B3 SVG (0 pixels
differ); changelog generate, check and consistency; test_web_files.

## 2026-11-29 Storage backends, step 1: the seam in the Python engine

Plan: the owner asked to start on SQL backends other than SQLite
(Postgres and MariaDB first, SQL Server if practical). Read the October
scoping doc, both engines and #46/#23, sent him the plan and one open
choice (which engine goes first; recommended Python, as
doc/RUST_PORT.md says). This run does only the step every ordering
needs: a backend seam in the Python engine with SQLite as its one
backend and no change in behaviour, plus the shared format for a
per-backend template. Branch from dev, pull request into dev.

Done:
- `aloelite/backends/`: `Backend` (connect, capability check, connection
  settings, schema install and era stamp, execute, begin/commit/
  rollback, compact), the `BACKENDS` registry keyed by reference scheme,
  and `SqliteBackend`, which now holds what db.py did SQLite's way (the
  probe, the pragmas, the era migrations, BEGIN IMMEDIATE). Moved, not
  rewritten.
- `Db` reaches the database only through its backend. Its two inline
  statements (the watermark read and flush) use named binds now.
  `SCHEMA_ERA` stays in db.py (script/checks.py reads it there).
- `sql-templates.yaml`: an optional `dialects:` map per template.
  `Templates.load(path, dialect)` picks it. No template has one yet.
  The Rust build script reads `sql` only, so it is unaffected.
- Outside db.py: `delete_volume` catches the backend's IntegrityError,
  `prune --vacuum` calls `Db.compact()`.

Not done, and why:
- No Postgres or MariaDB code. Next step, after the owner's answer.
- `Db.connection` still hands out the raw connection (tests, bench and
  manager/engine/limits.py use it with SQLite PRAGMAs). Those callers
  are SQLite-only until a second backend exists to test them against.
- The transaction model for a shared database (one writer at a time by
  a store-wide lock, as told to the owner) is not built; `begin` is
  where it goes.
- An era-6 migration (#46) now belongs in aloelite/backends/sqlite.py,
  not db.py.

Checks: pytest (933 passed, 6 skipped) before the last formatting-only
edits, then the files touched after it again (167 passed); ruff 0.15.8;
technoproj check, technoproj-changelog check and consistency. No Rust
file changed and cargo was not run here; CI runs it. No changelog
bullet: nothing a user can see changed, and 0.5.0 is the newest entry
and is marked released.

## 2026-11-29 SQLite WAL on a mount: the docs were stale, the Rust daemon untested

Plan: the owner quoted the README ("SQLite in WAL mode can't run on an
aloelite mount: no shared-writable mmap") and asked for it addressed.
Find why both daemons lack shared mmap, then fix it properly. Branch
from dev, pull request into dev.

Found: nothing is missing. Both daemons leave the kernel page cache on
(no direct_io), so MAP_SHARED and the -shm wal-index work within one
mount. doc/COMPATIBILITY.md already said so and tests/test_posix_surface.py
holds it for the Python daemon. The README, FAQ, Getting Started and
Troubleshooting still carried the pre-era-2 statement (and "hard links
unsupported", equally stale). The Rust daemon had no test of its own:
mount.rs listed sqlite and mmap as "not ported".

Measured on real mounts (x86_64 cloud box, 3 writer and 2 reader
processes, 900 one-row commits, WAL): integrity ok on both daemons, no
reader saw the count go backwards. Rust daemon 209 commits/s and a
468 MiB volume file at the default 1M chunk, 745/s and 34 MiB at
--chunk-size 64K. Python daemon 124/s at 1M. ext4 3,255/s. The Rust CLI
making an aloelite file on a Rust mount leaves it in WAL (header bytes
18,19 = 2,2).

Done: the four documents now say WAL works, name the one-mount limit and
point a database at a small chunk size and retention. mount.rs gains
shared-mapping and sqlite tests (rollback and WAL, WAL across two
processes) against the daemon binary in its own process.

Learned: a test that maps a file on the mount (sqlite does, for -shm)
deadlocks if the daemon runs in the test's own process, which is how
`Mounted` runs it. Three such tests hung until moved to a spawned
daemon. That is likely why they were never ported.

Not done, and why:
- No changelog bullet: 0.5.0 is released and CHANGELOG.yaml has no
  unreleased entry; opening 0.5.1 is release preparation.
- Two mounts of one volume still do not share locks or mappings
  (doc/COMPATIBILITY.md, D-4). A WAL database opened through both is
  not safe. Not measured here.
- The default chunk size is still 1M, which is what makes a database on
  a default volume slow and large. Owner's call (noted on 2026-11-28).
- Not run on ARM or on a 512 MB box.

Checks: cargo fmt, clippy, cargo test -p aloelite-fuse; pytest
tests/test_posix_surface.py with pyfuse3; technoproj check,
technoproj-changelog check and consistency.

## 2026-11-29 Benchmarks: a SQLite database on a mount

Plan: the owner asked whether the WAL numbers in #58 had benchmarks.
They did not (a one-off probe). He picked "Add a SQLite suite" on the
card. One suite beside `postgres`, its own pull request into dev after
#58, since #58 was already reviewed and queued.

Done: `bench/suites/sqlitedb.py:sqlite`, in the `apps` group. Writer
processes commit one row at a time while reader processes count rows,
WAL and rollback journal (TRUNCATE), synchronous=FULL, ext4 baseline,
both daemons, one mount per cell. Rows: commit tps with latencies, read
qps with a `backwards` count, integrity, host bytes per database byte
and per commit. Chunk size comes from $ALOELITE_BENCH_FUSE_ARGS as it
does for `postgres`. Scale keys in harness.SCALES, section and columns
in report.py, and a section in doc/BENCHMARKS.md.

Measured (smoke, one run per column, 4-vCPU x86_64 cloud box, sqlite
3.53.1): WAL tps rust-fuse 218 / 778 / 837 at 1M / 64K / 16K, fuse
116 / 347 / 356, ext4 2,933. Rollback rust-fuse 189 / 190 / 203, fuse
113 / 113 / 135, ext4 880. Every cell integrity ok, no reader went
backwards. A second 1M run after merging dev: 215 and 109.

Not done, and why:
- `--retention 1 --prune-every 5` was tried at 64K and 16K and changed
  nothing for WAL: a smoke run ends before a prune lands. Not written up
  as a result.
- The WAL read rate differs 15 to 50x between the daemons (rust-fuse
  about 400,000 queries/s, fuse 8,000 to 30,000). Not investigated.
- Slowest single commit was 1.5 to 5 s on a mount and 0.2 to 0.6 s on
  ext4, at p99 under 30 ms. Likely sqlite's busy backoff among three
  writers; not investigated.
- Not run at ci or full scale, on ARM, or on a 512 MB box.

Checks: ruff 0.15.8 check and format, pytest (981), the suite at smoke
scale four times, technoproj check, technoproj-changelog check and
consistency. No Rust file changed.

## 2026-11-29 drive manager: drives first (the owner's first-run feedback on 0.5.0)

Asked by the owner in the project thread "Collect 0.5.0 feedback", from a
fresh 0.5.0 install: the page opened on a warning, "New volume" made a
drive nobody asked for and showed it where the button had been, "No
volumes" filled a page that had no drive, and there was no way to make a
drive. He was shown four mock-ups first (A to L, in
/mnt/project-files/feedback-0-5-0/) and answered each; at 23:20 UTC he
asked for the whole of it in one turn. Not a roadmap iteration (I0 Seed is
still open): done on his word. Branch claude/project-thread-73gog9, from
dev.

Plan:
1. Server: POST /filesystems (a drive with its volumes, all or none),
   DELETE /filesystems/<fid>, DELETE /volumes/<vid> keeps the drive,
   pinned and recent (manager/shortcuts.py, a table in the state DB).
2. Page: the place the page is in (all, drive, volume) drives the tree, the
   breadcrumb and the main area; New drive dialog; folder bar; Pinned and
   Recent in the rail; the host's FUSE note in the Mount dialogs.
3. api-spec.yaml and ui-spec.yaml with their tests; unit tests for the
   routes; the browser checks.
4. Changelog, README and GETTING_STARTED where they said "New volume
   creates a filesystem file", a script for the owner's pull-and-restart
   loop, the pull request into dev.

Done:
- 1 to 4 as planned. New files: manager/shortcuts.py,
  manager/test_drives.py, manager/test_shortcuts.py,
  script/drives_check.py, script/dev-manager.sh.
- "Mount the drive" now opens a dialog (name, notes) where it used to mount
  at once. The preflight warning is no longer on the page.
- CI's manager-browser job runs script/drives_check.py after the other two.

Found on the way:
- AdminLTE focuses the first focusable element of a dialog on
  shown.bs.modal, after any handler on the dialog itself, so a field is
  given the focus with `autofocus`, not with a handler.
- Alpine's <template> elements sit between Bootstrap's breadcrumb items, so
  its `+` divider never matches: the breadcrumb draws its own.
- "+ New" lists the drive, the volume and the import before the file
  entries now, so "the first file input in the menu" is the import, not
  the upload. script/policy_check.py asks for the one with `multiple`.

Not done, and why:
- The changelog bullets are under `planned`: 0.5.0 is released in
  CHANGELOG.yaml and no 0.5.1 entry is open. Opening one is a version bump,
  which is release preparation and not this pull request's.
- On a phone the rail still opens by itself while no volume is open, over
  the new drives pane. Left as it was; the pane has a button for the rail.
- Recent does not record a download: thumbnails download. It records a
  preview, an open for editing and a save, as the page reports them.
- `POST /volumes` without `fs_id` still creates a drive, for clients of the
  API. The page no longer sends it.
- The Mount dialog was looked at with a host note put in by hand: this
  container has no FUSE, so no mount was made through it here.
- The whole pytest suite and the Rust checks were not run here: nothing
  under aloelite/, conformance/ or rust/ changed. CI runs them.

Limits: authority.yaml gives a run 60 minutes. This one took longer, at
the owner's word to do it in one turn.

Checks: pytest manager, ruff 0.15.8, technoproj check, technoproj-changelog
check and consistency (technoproj v0.4.1), and in a browser
script/browser_check.py, webdav_check.py and drives_check.py one after the
other on one manager as CI runs them, then ui_check.py, info_check.py,
policy_check.py, users_check.py, events_check.py and s3_check.py, each
against its own host.

After the pull request opened (#61):
- CI's manager-browser job failed once, on "a list folds" in the new
  script/drives_check.py: the check read the list in the instant it clicked
  the heading. The check now waits for what a click changes (51fc0e5).
- The Benchmarks smoke job failed once on that commit, in the postgres
  suite on rust-fuse/plain: `pg_ctl stop` got "could not open PID file
  .../postmaster.pid: Input/output error" (run 46326648787, attempt 1). The
  one re-run passed. Nothing the bench runs is in this pull request; the
  fault is the Rust daemon's or the suite's and is not looked into here.
- dev moved twice (#56 to #58, then #60). Both merges conflicted only in
  this file, which every run appends to.

## 2026-11-30 dev-manager.sh took an existing .venv as ready

The owner ran `BRANCH=dev script/dev-manager.sh` in his checkout at 00:56
UTC and the drive manager died on "No module named 'flask'": he had a .venv
already, and the script installed only when there was none. I had tried it
in a fresh clone only.

Plan: the script asks the environment whether aloelite is installed in it
and the drive manager imports, and installs if not. One pull request into
dev.

Done: `ready()` in script/dev-manager.sh; `VENV` names another environment.
Tried in a clone with an empty .venv made beforehand (the owner's case):
it installs, then serves. Nothing else changed.

## 2026-11-30 0.5.0 feedback, round two: menu wording, FUSE on a host

The owner, 01:05 to 01:15 UTC: three drive menu items read wrong ("Download
the drive" should be "Export drive", and "Rename" and "Delete" lose their
article); he wants a status bar at the bottom of the side panel; and
`script/dev-manager.sh --fuse` died at the start checks on his laptop
(first under sudo, which asked him to trust github.com as root; then as
himself, on CAP_SYS_ADMIN and "/mnt rshared").

Plan, on the pull request already open from this branch (#62):
1. The three renames.
2. A mock-up of the status bar, sent before anything is built (his rule).
3. FUSE mounts on a host as an ordinary user: `--fuse` is the container's
   layout (mounts under /mnt, shared from the host, CAP_SYS_ADMIN, the host
   path /mnt/aloelite), and nothing names another folder.
4. The status bar, once he has answered the mock-up.

Done:
- 1: 07cf385.
- 2: /mnt/project-files/feedback-0-5-0/mockup-4-status-bar.png, sent 01:11.
- 3: `aloelite-web --mount-dir PATH` (ALOELITE_MNT). Mounts are made under
  PATH and shown there; the start checks ask for a writable PATH and for
  fusermount3 (root: its own CAP_SYS_ADMIN) in place of the share and the
  capability; allow_other is asked for only where the host lets this user
  ask, since fusermount3 refuses the whole mount otherwise; loopback and
  ~/.aloelite as in direct mode. `--fuse` and `python -m manager` are as
  they were. script/dev-manager.sh installs the FUSE extra when it is
  asked to mount, and no longer restarts a drive manager that stops right
  after its start.
  Checked against real FUSE as an ordinary user in this session: a drive
  with a plain and an encrypted volume mounted through the route, files
  written and read through the mount, unmounted through the route, and
  again unmounted by stopping the drive manager. /dev/fuse here is 0600
  root; I opened it to 0666 for the check, as distributions ship it.
  Not checked: as root on a host (only reasoned: root needs no fuse.conf
  line), and the owner's own laptop.

Choices of mine the owner has not agreed to: the flag's name; that `--fuse`
alone still means the container's layout rather than picking a folder.

After the owner's "Status bar looks good" (01:27 UTC):
- 4: the status bar. `GET /health/status` (under /health so that S3 loses no
  further volume name; it wants a session, unlike /health) says the version,
  a checkout's branch and commit, when the process started, and which of
  mounts, WebDAV, S3 and sign-in are on; the address and the data folder
  are for an admin once sign-in is on. The page asks it every 15 seconds,
  shows one line and the rows a click opens, says "Not reachable" while
  there is no answer and "Restarted" with a Reload button when `started`
  changed. script/status_check.py runs its own drive manager through a stop
  and a start, and is in CI's manager-browser job.
- One thing not as the mock-up drew it: the mock-up's dot turned amber
  while the host had a note about mounts. On a host run by an ordinary user
  that note is nearly always there, and a page that always looks warned is
  what the owner first complained of. The note is amber in the opened rows
  and the line stays green.
- Direct-only mode now refuses a FUSE mount (503, "start with --mount-dir
  PATH") instead of trying one under the container's /mnt, so the bar's
  "Mounts off" is true of what the routes do.
- script/dev-manager.sh runs as one function, so that a pull that changes
  the script does not change it under bash.

Checked: pytest manager (551), ruff, the changelog and technoproj checks;
in a browser status_check.py, browser_check.py, webdav_check.py,
drives_check.py, ui_check.py and info_check.py; and the bar on a drive
manager run by an ordinary user with a drive really mounted.

## 2026-11-30 A shorter README

Plan: the owner read a from-scratch README draft in the thread "Compare
similar projects' READMEs and docs", wrote "readme looks good, get it in
and use this as screenshot", and attached the drive manager screenshot
the 0.5.0 feedback thread made. Replace README.md with the draft, commit
the screenshot as doc/drive-manager.png, and lose none of the reference
the old README carried. Branch from #62's head, because the screenshot
shows #62's status bar and #62 edits README.md: a draft pull request
based on that branch, to move to dev when #62 merges.

Done:
- README.md is the draft (146 lines, 719 words; it was 723 lines on #62's
  head). Changes from what the owner read: a Reference link in the header
  and the documentation table, the screenshot's alt text, and "Apache
  2.0." without a link, because the repo has no LICENSE file to link to.
- doc/drive-manager.png is the owner's upload, byte for byte the file at
  /mnt/project-files/readme-screenshot/drive-manager.png (2400x1320).
  The README names it by its raw URL on main, as it does the logo, so it
  shows on GitHub and PyPI once this reaches main.
- doc/REFERENCE.md (new) is the old README from "Implementation Status"
  to "Design Background", word for word as it stood on #62's head, so it
  carries #62's "Export drive" and `--mount-dir` text. Only the header,
  a contents list and one heading level (Python API) are new.
- doc/GETTING_STARTED.md points at REFERENCE.md where it said the README
  has the full API surface.
- CHANGELOG.yaml: a `planned` entry.

Run for real against this tree: the quick start's commands and its
Python lines, and the first line `aloelite-web` prints. The output in
the README is theirs with the hint lines left out. Not run: the
`aloelite-fuse` line (no /dev/fuse in the session).

Found and not fixed:
- The repo has no LICENSE file. pyproject.toml and the README say Apache
  2.0. Adding the text is the owner's call.
- "Versioned" is not in the README's first line: earlier versions are
  kept until pruned, and nothing reads one back (manager/ui-spec.yaml
  lists version history as not here yet).
- doc/REFERENCE.md is a new documentation file. human-surfaces.md wants
  the owner's ask for one; the owner was asked in the thread, and the
  pull request stays a draft meanwhile. It is also far past one screen,
  as the README was. Splitting it by topic into the pages that exist
  (WEBDAV.md, ENCRYPTION.md, BENCHMARKS.md, volume_manager.md) is later
  work.
- The README is about two and a half screens rendered, not one.

Checks: ruff 0.15.8, technoproj check, technoproj-changelog check and
consistency, technoproj release check-workflow; pytest (1008 passed, 6
skipped). No Rust file changed and cargo was not run here; CI runs it.

## 2026-11-29 Storage backends, step 2: PostgreSQL in the Python engine

Plan: the owner chose "Python first, Rust follows" on the card. Step 2
is PostgreSQL on the Python engine, on top of step 1 (#57, which the
owner merged into dev while this was being built; the branch was
restarted from dev and this is its own pull request).
Order: the schema in PostgreSQL's dialect; the backend (driver, binds,
era stamp, write lock); run the existing tests against it and add a
template override only where a statement fails; then CI, the extra and
the README. The bar is the conformance suite passing on PostgreSQL.

Done:
- `aloelite/sql/schema.postgres.sql`: the same 10 tables and 16 views.
  text COLLATE "C", bigint, bytea; node.metadata is jsonb; guards are
  plpgsql raising the reference messages as SQLSTATE 23000; the clock is
  `aloelite_now_ns()`. `tests/test_schema_parity.py` holds every
  `schema.*.sql` to schema.sql (tables, columns in order, views, the
  reference's indexes), from the text, no server needed.
- `aloelite/backends/postgres.py` (psycopg 3, the new `postgres` extra):
  `:name` binds rewritten to psycopg's, a None written as the literal
  NULL (a NULL parameter has no type and "$1 IS NULL" cannot be
  planned), unused values dropped, str sent as text. A transaction takes
  one advisory lock per store (schema), so writers take turns as on a
  file. Era and the script's hash are in `aloelite_meta`; an open of a
  current store runs no DDL.
- 13 templates carry a `postgres:` override: jsonb casts (3), greatest
  (1), strpos and collations in resolve_path, generate_series in place
  of the position walks (3), ctid for rowid and JOIN for CROSS JOIN ..
  ON (2), and the three statements over the `subtree` view, which walk
  from :root (PostgreSQL does not push the filter into a recursive view:
  EXPLAIN showed 6,134 rows built to keep one subtree of a 2,040 node
  store).
- Two base statements made portable, same result on SQLite: path_of's
  `is_root` is CASE WHEN EXISTS .. THEN 1 ELSE 0, list_mounts tests
  `:include_unmounted <> 0`. These reach the Rust engine through
  build.rs.
- CLI, admin and the FUSE daemon skip the "no such file" check for a
  reference that is not a file; `aloelite-admin info` prints the backend
  for one and never a URL's password (`backends.printable`).
- `conftest.py`: with ALOELITE_TEST_STORE set, every store a test opens
  by a SQLite reference opens in a schema of its own on that server.
  Tests about SQLite itself are marked `sqlite_only` (schema era file
  migrations, the page-limit "disk full" tests, the drive manager's
  request cycle). Four tests were made backend-neutral instead.
- CI job `postgres` (14 and 17): `pytest tests` with the variable set.
- README: a PostgreSQL section.

Measured, this container, PostgreSQL 16 over a unix socket against a
SQLite file, one run: 2,040 creates 6.0 s against 1.8 s; 200 stats
114 ms against 8 ms; 8 MiB write 144 ms against 84 ms; read 46 ms
against 10 ms. Each statement is a round trip.

Not done, and why:
- The drive manager on a PostgreSQL store. It opens SQLite files by
  path in many places (limits, export, state). `manager/` tests are not
  part of the PostgreSQL run.
- FUSE on a PostgreSQL store: the daemon accepts the URL and nothing
  has mounted one. Untested.
- The Rust engine: step 4.
- A lost connection is not retried; the error is psycopg's.
- A writer that waits past 5 s gets psycopg's LockNotAvailable where
  SQLite gives "database is locked". Neither is mapped to an FsError.
- No migration exists for a PostgreSQL store (it starts at era 5). Era
  6 (#46) has to add its table to both schema files and a step to both
  backends' `_MIGRATIONS`; the parity test fails until the files agree.
- No changelog bullet. 0.5.0 is the newest entry and is released, and
  opening the 0.5.1 entry is release preparation. The bullet is in the
  pull request for whoever opens it.
- PostgreSQL 14 has only run in CI, not here.

Checks: with ALOELITE_TEST_STORE on PostgreSQL 16, `pytest tests`: 465
passed, 20 skipped, on a C-locale database and again on an en-US (ICU)
one. On SQLite, full `pytest`: 952 passed, 16 skipped. `cargo test
--workspace --no-fail-fast`: every target passes except
`a_killed_daemons_mount_does_not_block_a_remount`, which needs
fusermount3 (absent here, installed in CI). ruff 0.15.8, technoproj
check, changelog check and consistency, release check-workflow.

Merged dev into this branch on 2026-11-30 (dev had moved: #58, #60 to #63). Two
conflicts: this log, kept in both sides' order with this entry last, and
README.md, which dev rewrote as a short front page. The PostgreSQL section
went to doc/REFERENCE.md, where the old README's reference content now is.

## 2026-11-30 The drive manager in Rust: step 0, the HTTP suite

Plan (the owner's word, 13:46 UTC, in the thread "Collect 0.5.0
feedback": a separate `aloelite-web` beside `aloelite-fuse`, started by
`aloelite web`; keep or retire the Python manager once Rust passes; this
is 0.5.1; run autonomously). One pull request per step, each into `dev`,
stacked where one needs the one before:
- Step 0 (branch claude/project-thread-1cwqmz): a black-box HTTP suite
  in conformance/manager/, green against the Python server.
- Slice 1, on top of it: the `aloelite-web` crate with the page, health
  and status, policy, drives, volumes, attach, files, export and import,
  shortcuts and events; the suite and the browser checks green on it.
- Slices 2 to 6 after it: encrypted volumes and PIN sessions; mounts
  through aloelite-fuse; sign-in and users; WebDAV; S3 and TLS.

Done in step 0:
- conformance/manager/: server.py starts a server as a process
  (`ALOELITE_WEB` names a program, unset is `python -m manager.web`) and
  speaks plain http.client; 83 tests over the page and its assets, health
  and status, policy and the settings file, drives and volumes, attach,
  every files route (ranges, If-Range, inline types), info, prune, stat,
  checkpoint, mounts, export and import, shortcuts and events. 12 s.
- pyproject.toml: the directory is a testpath, so `pytest` runs it.

Found and fixed: on an attached volume, POST /files/transfer onto a
name in use answered 200 and the moved (or copied) file landed beside
the one in the way as a second entry of that name, the one nobody sees.
Both engines' move and copy do this; the direct branch now refuses with
409 as the spec and the FUSE branch do, after a 404 for a missing
source. Not changed: the engines themselves (a move onto a name in use
making an invisible twin looks like an engine bug worth its own look).

Found: retention_on_delete defaults to 1, not -1 as one might read from
api-spec.yaml's "-1 every one, 0 nothing"; the spec does not state the
default, so nothing is wrong, only easy to misread.

## 2026-11-30 Storage backends, step 3: MariaDB in the Python engine

Plan: the owner asked for MariaDB to start while #59 (PostgreSQL) waited
in dev's merge queue; #59 merged while this was built, so this branch is
dev plus one commit. Same order as step 2: the schema in MariaDB's
dialect; the backend; run the existing tests against it and add a
template override only where a statement fails; its own tests; CI, the
extra, the reference. The bar is the conformance suite on MariaDB.

Done:
- `aloelite/sql/schema.mariadb.sql`: the same 10 tables and 16 views.
  varchar utf8mb4_nopad_bin (byte order, case and trailing spaces
  count: SQLite's BINARY), bigint, longblob, metadata json. Ids are
  varchar(64), names varchar(255): a key column needs a length. No
  partial indexes, so the three "WHERE archived = 0" indexes cover all
  edges. The clock is written out as
  CAST(UNIX_TIMESTAMP(SYSDATE(6)) * 1000000000 AS SIGNED); no stored
  function, which needs a privilege a store's owner often lacks.
- Triggers: no WHEN and no UPDATE OF, so conditions are in the bodies
  and "named the column" is "the value changed". A trigger may not
  write its own table, so node_touch_name and node_touch_owner set NEW
  in the node's BEFORE UPDATE trigger. Guards SIGNAL SQLSTATE 23000
  with the reference messages.
- `aloelite/backends/mariadb.py` (PyMySQL, the new `mariadb` extra;
  pure Python, nothing to compile on a nano). `:name` to `%(name)s`,
  and the bare table name `lock` quoted in the same pass (reserved
  here; the templates stay as they are). Session: PIPES_AS_CONCAT,
  NO_BACKSLASH_ESCAPES, strict, connection collation
  utf8mb4_nopad_bin, READ COMMITTED. FOUND_ROWS so rowcount is rows
  matched. DECIMAL results (sum over bigint) come back as int. Errors
  1644 (SIGNAL) and 4025 (CHECK) are raised as IntegrityError, which
  PyMySQL files under OperationalError. One named lock per database
  (GET_LOCK) per transaction: writers take turns. Era and script hash
  in `aloelite_meta`; an open of a current store reads it and takes no
  lock. DDL commits here, so an install is not atomic: every statement
  is re-runnable and the stamp is written last. MySQL is refused by
  name; the floor is MariaDB 10.6.
- `Row` and `row_type` moved to `aloelite/backends/__init__.py`; the
  PostgreSQL backend uses them from there.
- 18 templates carry a `mariadb:` override. What forced them: no
  jsonb()/json() (3); greatest (1); recursive walks whose seed must be
  CAST to full width or values are cut (resolve_path, the three subtree
  statements); no MATERIALIZED and WITH after INSERT (the four position
  walks); no ON CONFLICT (2); no rowid, and the prunes as joined
  DELETEs (2); create_edge and set_owner (below).
- Error 1442: a statement may not read a table that one of its triggers
  writes. create_edge read the node's name while edge_touch_ctime
  writes the node. On MariaDB create_edge sends '' for "the node's own
  name" and edge_guard_insert reads it; NULL is still refused (D-5).
  archive_subtree's walk starts from :root and not from the node row
  for the same reason.
- set_owner sets ctime itself: the reference trigger fires because the
  statement names uid, gid and mode, even when nothing changes.
- `conftest.py` picks the server by the scheme of ALOELITE_TEST_STORE;
  on MariaDB each store a test opens is a database of its own.
- CI job `mariadb` (10.6 and 11.4): `pytest tests` with the variable
  set. Only 10.11 was run here; 10.6 is first tested by CI.
- doc/REFERENCE.md: a MariaDB section. doc/HANDOFF-0.4.md said
  "MariaDB is explicitly dropped"; that line now states the goal as the
  owner gave it on 2026-11-29.

Results here, MariaDB 10.11.14 over a unix socket: `pytest tests` 479
passed, 30 skipped; on PostgreSQL 16 473 passed, 36 skipped; the whole
suite on SQLite 1023 passed, 32 skipped. Export from a file to MariaDB
and back read the same bytes and metadata.

Measured, one run, 2,040 node store, against a SQLite file: creates
9.6 s against 1.1 s (each commit is flushed); 200 stats 400 ms against
8 ms; 8 MiB write 198 ms against 70 ms; read 17 ms against 8 ms. The
prunes took 10 s each as "(key) IN (SELECT .. UNION ALL ..)" and 39 ms
and 26 ms as joined DELETEs.

Not done, and why:
- Drive manager and FUSE on a MariaDB store: as for PostgreSQL.
- A name longer than 255 characters, or a chunk larger than the
  server's max_allowed_packet, fails with the driver's error.
- A changelog bullet: 0.5.0 is released and there is no open entry.
  The text is in the pull request.
- Seen, not changed: `aloelite-admin export` does not carry xattrs,
  file to file included.
- Rust: step 4. SQL Server: the owner's decision, after this.

Done in slice 1 (branch claude/project-thread-1cwqmz-1, stacked on #67):
- rust/aloelite-web: config, store (volumes.json), state
  (drive-manager.db), registry (one SQLite connection per attached
  client, so no cipher save and restore), app, routes, service, drives,
  files, main. axum 0.8 on a two-worker tokio runtime; engine calls on
  the blocking pool. The page and its assets embedded by build.rs.
- The suite: 83 of 83 on Rust, first run after it compiled. Browser
  checks against it: browser_check.py (two profiles, PIN sessions,
  ranges), drives_check.py, status_check.py (restarted with no switch:
  ALOELITE_STATUS_SWITCH, since WebDAV is not ported). So encrypted
  volumes and PIN sessions already work; slice 2 is adding them to the
  HTTP suite.
- `aloelite web ...` in the Rust CLI runs the aloelite-web beside it,
  else on PATH (exec on Unix); cli.yaml's delegations note says so.
- CI: a manager-rust job runs the suite and the three checks through
  `aloelite web`. Not added to .github/rulesets/dev.json's required
  checks: that is a repo setting for the owner.
- Refused at start, not ignored: --fuse, --mount-dir, --webdav, TLS
  flags, --hash-password, ALOELITE_MNT/WEBDAV/S3/TLS*, a configured admin.

Seen, not mine: aloelite-fuse's a_killed_daemons_mount_does_not_block_a_remount
fails in this container (fusermount3 -u of the dead mount) with no
change to aloelite-fuse.

Done in slice 2 (branch claude/project-thread-1cwqmz-2, stacked on -1):
- conformance/manager/test_encrypted.py, 11 tests: pin required with
  encryption and refused without; the PIN admits a client, token in the
  body and as an HttpOnly, SameSite=Lax cookie on /volumes; plain volumes
  get none; files, download, mkdir, checkpoint and export answer 401
  without a session; a wrong token is none, the right bearer is; a cookie
  alone needs X-Aloelite for writes and settings; two clients, two
  sessions, the same files; detach ends one session (200 locked:false,
  cookie cleared), the last one locks (204), a stranger gets 401, a
  cookie-only detach needs the header, ?all=1 locks for everyone; the PIN
  change (its refusals, sessions kept, the next attach needs the new
  PIN, one event); --auth off makes an unlocked volume everyone's.
- Green on Python and on Rust as they were: the Rust server needed no
  change. Once a volume is locked its files routes answer 409 (not
  attached), not 401; the tests say so.

Slice 3 started (branch claude/project-thread-1cwqmz-3, stacked on -1):
- conformance/manager/test_mounts.py, 14 tests over real kernel mounts
  with --mount-dir: status and policy, the drive's directory and a
  volume per subdirectory, the files routes through a mount, an
  encrypted volume waiting for its PIN, pins, twice/404, one frontend,
  a host mount ending a browser's session, unmounting a drive or one
  volume, deleting a drive, the history, mounts ending with the server.
  Each skips where /health/status says mounts are off. 14/14 on Python
  (pyfuse3 needed libfuse3-dev from apt in this container).
- On Rust they fail: --mount-dir is refused at start. Not pushed as a PR
  until Rust passes, so the manager-rust job stays green.
Plan for the Rust side, next run:
- mounts.rs: one `aloelite-fuse -f FILE -v NAME --pin-env VAR MOUNTPOINT`
  child per volume (PIN in the child's environment only), ready when
  /proc/mounts lists the mountpoint, a wrong PIN read from the child's
  exit; unmount with fusermount3 -u then wait; every child unmounted at
  shutdown. aloelite-fuse found beside aloelite-web, else on PATH.
- api.py's _volume_dir naming (dedupe to ids), mount_filesystem,
  unmount_filesystem, the FUSE branch of mount_volume/unmount_volume,
  persist and auto-mount at start (pin_env/pin_file), preflight's FUSE
  checks, status/policy mounts on.
- The files routes' FUSE branch over std::fs under the mountpoint
  (api.py _files_root/_safe_join), same shapes as the direct branch.
- rust/aloelite-web/src/mounts.rs written: Supervisor (one aloelite-fuse
  child per mount, PIN through ALOELITE_MOUNT_PIN + --pin-env, ready on
  /proc/mounts, "wrong PIN" on the child's stderr -> BadPin, fusermount3
  -u then -uz, shutdown), unit-tested. Not wired yet, so clippy reports
  it unused on this branch.
Left for the next run, in order: App.mounts + --mount-dir/ALOELITE_MNT
in main.rs (host_path is the mountpoint itself when a mount dir is set:
api.py host_mnt_prefix); status/policy from Supervisor::missing();
_dir_name/_volume_dir (MOUNT_NAME_RE [A-Za-z0-9_][A-Za-z0-9._-]{0,127},
fill "-", fall back to the id); mount_filesystem (name taken 409, pins,
_mount_to_drive reasons "mounted elsewhere"/"PIN required"/"wrong
PIN"/"not ready in time", every volume failing -> 500 and the directory
removed); unmount_filesystem; mount_volume/unmount_volume FUSE branch
(_fuse_mount ends direct sessions first, events volume.mounted with
host_path); mount_status ready via is_active; delete drive/volume
unmounting first; the files routes through the mountpoint; shutdown
unmounting everything; then test_mounts.py on Rust, CI (manager-rust
needs fuse3 and /dev/fuse), a PR.
Stopped at the 60-minute run limit (authority.yaml limits.run_minutes).

Run continued 14:24 UTC on the coordinator's word ("continue with slice
3 and onward"; Michael's 13:46 message attached). Slice 3 finished:
- host_mounts.rs (dir_name, volume_dir, fuse_mount ending sessions
  first, mount_to_drive, unmount_drive, auto_mount_all for persist),
  mounted_files.rs (the files routes through a mountpoint), the drive
  and volume mount routes in drives.rs, --mount-dir/ALOELITE_MNT,
  status/policy from Supervisor::missing(), preflight clearing stale
  host mounts, every mount ended at shutdown.
- persist: a test added (mount, restart over the same data folder,
  mounted again; encrypted needs pin_env or pin_file; a hand unmount
  forgets it). start_server.again(s) in conftest starts a server over
  s's data folder.
- 109/109 on Python and on Rust (through `aloelite web`). Browser checks
  on Rust: browser_check, drives_check (also with --mount-dir),
  status_check, ui_check, info_check. CI manager-rust gets fuse3,
  builds aloelite-fuse, and runs ui_check and info_check too.
- Not ported in this slice: --fuse (the container layout, mounts under
  /mnt seen by the host at HOST_MNT_PREFIX) and allow_other; a host mount
  is for the server's own user.

Slice 4 (branch claude/project-thread-1cwqmz-4, stacked on -3):
- conformance/manager/test_users.py, 11 tests: off without an admin; the
  gate (401 "sign in required" outside /, /admin, /static, /health,
  /session); sign in/out and the aloe_u cookie; the header for changes;
  the history's user; admins manage users (refusals, self-role 409,
  self-remove 409, removal ends sessions); own password change (current
  password, other sessions end, this one renewed; config admin 409);
  lockout with Retry-After; a hash made by hashlib signs in;
  --hash-password output checks with hashlib; sign-in off loopback
  refused without TLS. Plus test_policy: a small upload refused at its
  commit leaves nothing listed.
- rust/aloelite-web/src/users.rs (scrypt 0.12, same tables and hash
  format), the gate as axum middleware in routes.rs (the user rides in
  request extensions into Req), /session and /users in service.rs,
  --hash-password (echo-off prompt on a terminal), --insecure.
  scrypt/salsa20/pbkdf2/sha2 at opt-level 3 in dev builds (a sign-in
  took seconds unoptimised).
- Found by policy_check.py on Rust: aloelite-core's Descriptor::close
  did not release its own lock when the commit failed (a full drive),
  so the empty entry could not be purged (FOREIGN KEY on the lock row)
  and stayed listed. The Python engine releases it (descriptor.py
  _release_own_lock). Fixed in the engine, with
  aloelite-store/tests/storage_full.rs mirroring
  tests/test_storage_full.py; it fails without the fix (LockHeld).
- 121/121 on both servers; cargo test --workspace all green this time
  (the killed-daemon FUSE test passed too); events_check, policy_check
  on Rust pass and join the manager-rust job. users_check needs WebDAV.
- Not ported: WebDAV's own failure count (BASIC) waits for slice 5.

Slice 5 (branch claude/project-thread-1cwqmz-5, stacked on -4), run
started 14:50 UTC on the coordinator's word that Michael's "run
autonomously" stands. Plan:
1. conformance/manager/test_dav.py: the WebDAV protocol and settings
   tests from manager/test_dav.py and test_webdav_settings.py, as HTTP
   against a server started with --webdav. Green on Python first.
2. rust/aloelite-web: dav.rs (verbs, properties, conditionals),
   davlock.rs (class 2 locks, the If: header), Basic auth (PIN cache for
   encrypted volumes, users' Basic check with its own failure count).
3. Suite and users_check.py green on Rust; then the PR, stacked on #70.
Result:
- conformance/manager/test_dav.py, 69 tests over HTTP (the protocol
  tests of manager/test_dav.py and the settings tests of
  test_webdav_settings.py, plus a cut-off PUT over a raw socket, the
  507 on a full drive, the host-mounted 409 over a real mount). Left
  out as not observable over HTTP: the PIN cache reusing one mount,
  PROPPATCH keeping the FUSE frontend's metadata keys.
- rust/aloelite-web: dav.rs, davlock.rs (roxmltree for request bodies,
  DTDs refused), Users::check_basic with failure counts per way in
  (page, basic), the gate skips /dav/, --webdav / ALOELITE_WEBDAV and
  the off-loopback refusal without TLS.
- 190/190 on both servers; users_check and status_check (with its
  WebDAV switch) pass on Rust and join the manager-rust job.

Slice 6, S3 (branch claude/project-thread-1cwqmz-6, stacked on -5), same
run. Plan:
1. conformance/manager/test_s3.py from manager/test_s3.py, botocore over
   HTTP. Green on Python first.
2. rust/aloelite-web: sigv4.rs (SigV4 with hmac/sha2), s3.rs (path-style
   buckets as the router fallback, keys and scopes from the same
   ALOELITE_S3_* variables, multipart staged in memory, activity
   counters for the Info card).
3. Suite and s3_check.py green on Rust; the PR, stacked on #71. TLS next
   if time is left.
Result:
- test_s3.py, 33 tests. Found and NOT fixed (Python): a key under an
  object that is a file (put "a", then get "a/b") answers 500 instead
  of NoSuchKey, so that test is left out of the suite.
- 223/223 on Rust; s3_check.py passes on Rust and joins manager-rust.
- The stale manager-rust comment (WebDAV not ported) is corrected.
- TLS is the slice's other half and is not started in this run.

Slice 6b, TLS (branch claude/project-thread-1cwqmz-7, stacked on -6), a
new run on the coordinator's word (Michael's "run autonomously" stands;
watch binary size for the nano). Plan:
1. conformance/manager/test_tls.py: the server-level tests of
   manager/test_tls.py over a real handshake. Green on Python first.
2. rust/aloelite-web/src/tls.rs: resolve the material as
   manager/__main__.py does, self-signed under <root>/tls with rcgen,
   reuse checked by expiry and SAN (webpki); serve with rustls on ring
   through hyper-util. The off-loopback refusals accept TLS.
3. Measure the release binary and idle RSS against slice 6.
Result:
- test_tls.py, 11 tests, green on both. 234/234 on Rust.
- rcgen's IsCa::ExplicitNoCa writes cA FALSE, which DER forbids and
  Python's cryptography refuses to parse; the basicConstraints
  extension is written by hand (critical, empty), as Python makes it.
- Size, x86_64 release (no aarch64 toolchain here, so the nano's number
  is a guess of about the same): stripped 7.56 MB -> 9.11 MB (+1.55 MB),
  unstripped 9.58 -> 11.53 MB; idle RSS after one request 8.0 MB plain
  -> 9.6 MB with TLS.
- Left: the --fuse container layout is the only setting still refused.

## 2026-11-30 Storage backends, step 4a: the seam in the Rust engine

Plan: #76 (MariaDB) merged, so the Rust side starts, as the owner chose
on 2026-11-29 ("Python first, Rust follows"). Step 4 in three pull
requests, as in Python: 4a the seam with SQLite the only backend behind
it and no behaviour change; 4b PostgreSQL in a native-only crate; 4c
MariaDB the same way. This run is 4a. The owner has a card open on
where SQL Server goes; nothing here depends on the answer.

Design, and why:
- Values cross the seam as rusqlite's own vocabulary: `ToSql` in,
  `FromSql` out. Every id and record type already implements both, its
  five storage classes are what these databases store, and rusqlite is
  in core on every target already. So the ~100 `named_params!` call
  sites and the ~110 `row.get(..)` sites do not change.
- `backend::Row` is an enum: a row still inside SQLite (nothing copied,
  as before) or a row a driver fetched (`FetchedRow`, names matched
  without case, as SQLite matches them).
- A template constant is now `Template { name, sql }`. Core holds only
  the reference text. A server crate finds its `dialects:` override by
  the name, from its own build script, so no dialect text is compiled
  into the wasm builds and core stays free of `cfg`.
- `Db` holds `Box<dyn Backend + Send>`. `Db::open(Connection, ..)` is
  unchanged for every caller; `Db::with_backend` is how another store
  arrives.

Done:
- `aloelite-core/src/backend.rs`: `Backend`, `Template`, `Statement`
  (a template or written-out SQL), `Row`, `FetchedRow`, `Column`.
- `aloelite-core/src/sqlite.rs`: `SqliteBackend`, with the capability
  probe, pragmas, era gate and migrations moved out of db.rs unchanged.
- db.rs: run/one/all/scalar/txn go through the backend; the watermark
  statements use named binds (as db.py's do since #57); `Db::compact`,
  `Db::sqlite`, `Db::backend_name`. `Db::connection()` stays for the
  tests and panics on a store that is not SQLite.
- The three raw-connection uses outside core go through the seam: the
  CLI's `is_encrypted` and `prune --vacuum`, the conformance runner's
  pool-row count.
- doc/RUST_PORT.md states where the seam is.

Checks: `cargo fmt`, `cargo clippy --workspace --all-targets -D
warnings`, `cargo test --workspace`: all pass but
`a_killed_daemons_mount_does_not_block_a_remount`, which needs
fusermount3 and fails in this container before the change too. The
wasm targets are not installed here; CI builds them.

Not done: `FsError` has no variant for a server's error and the wire
code for one is not decided (`sqlite` is in the API's EXTRA_CODES);
that comes with 4b, where it is first needed. `delete_volume` still
recognises a constraint failure by rusqlite's code.

## 2026-11-30 Storage backends, step 4b: PostgreSQL in the Rust engine

On the owner's word in the project thread ("Rust first, SQL Server
after"), not from the roadmap.

Plan:
1. A crate, `rust/aloelite-postgres`, that implements `Backend` on the
   sync `postgres` driver and keeps the store `backends/postgres.py`
   keeps: same tables, same stamp in `aloelite_meta`, same advisory lock.
2. Hold it to the conformance scenarios on a real server.
3. `aloelite -f postgresql://...` in the Rust CLI.
4. CI: the crate's tests on PostgreSQL 14 and 17, and one store used by
   both engines in turn.

Design decisions:
- Binds are declared from the value's storage class (`prepare_typed`:
  bigint, float8, text, bytea). A NULL is written into the statement as
  the literal, because a NULL parameter has no type and `$1 IS NULL`
  cannot then be planned. Statements are prepared once per (text, shape).
- Results are read into SQLite's five classes by one `FromSql` that
  accepts any column type: a boolean is 0 or 1, jsonb is its text, a
  numeric (sum over bigint) is decoded from the wire form into an
  integer.
- The overrides come from `dialects.postgres` in sql-templates.yaml by
  the crate's own build script, looked up by template name. Core holds
  none of it.
- `FsError::Store { backend, message, constraint }` is the error of a
  store that is not SQLite, and `FsError::is_constraint()` is how
  `delete_volume` now recognises a refused delete on either.
- The CLI has one module that tells a file from a URL
  (`aloelite-cli/src/store.rs`); the server arm is compiled out on wasm.

Done:
- `rust/aloelite-postgres`: `open`, `open_with`, `PostgresBackend`,
  `binds::rewrite`, the era gate and schema install.
- Tests: bind rewriting and numeric decoding (no server); all 108
  conformance scenarios and four open-time tests (era gate, stamp,
  constraint flag) on a server named by `ALOELITE_TEST_STORE`.
  `harness::open_stores_with` lets a backend crate run the scenarios on
  its own store.
- Rust CLI: every verb takes a `postgresql://` reference; a password in
  the URL is masked wherever the reference is printed.
- Python CLI: bare `aloelite -f postgresql://...` on an existing store
  no longer fails on `os.path.getsize`, and masks the password too.
- `script/test-shared-store.sh` and CI job `rust-postgres` (14, 17).
- doc/REFERENCE.md, doc/RUST_PORT.md, rust/README.md.

Checks: `cargo fmt`, `cargo clippy --workspace --all-targets -D
warnings`, `cargo test --workspace` (the one FUSE test that needs
fusermount3 fails here, as before), the crate's tests and the shared
store script on PostgreSQL 16, `ruff`, `pytest tests -k cli` on SQLite
and PostgreSQL. The wasm targets are not installed here; CI builds them.

Not done:
- TLS. The crate links no TLS library, so a server that requires it
  refuses the connection.
- A wire code for `FsError::Store` in aloelite-api; it reports as
  `internal` there. No frontend that uses the API opens a server store.
- `aloelite-fuse` on a server store. It opens files only.
- The native `aloelite` binary now links the driver; its size was not
  measured.
- MariaDB for Rust (4c).

## 2026-11-30 Storage backends, step 4c: MariaDB in the Rust engine

On the owner's word in the project thread ("Rust first, SQL Server
after"), not from the roadmap. Built on step 4b's branch state while its
pull request waited; this session pushes one branch.

Plan:
1. A crate, `rust/aloelite-mariadb`, that implements `Backend` on the
   sync `mysql` driver and keeps the store `backends/mariadb.py` keeps.
2. Hold it to the conformance scenarios on a real server.
3. `aloelite -f mariadb://...` in the Rust CLI.
4. CI: the crate's tests on MariaDB 10.6 and 11.4, and one store used by
   both engines in turn.

Design decisions:
- Every statement is prepared (the binary protocol), so integers come
  back as integers and a column's type says what its bytes are: a
  DECIMAL (sum over bigint) is read as an integer, a column in the
  binary character set is a blob, anything else is text.
- `:name` becomes `?`; the name bound to each `?` is kept with the
  rewritten text and looked up on every call, so two callers of one
  statement may give its values in any order. The Postgres crate's
  prepared-statement key gained the names for the same reason.
- The reference is parsed here (`reference.rs`), not by the driver: the
  scheme and the `unix_socket` key are the Python backend's. `ssl_ca` is
  refused, because no TLS library is linked.
- The schema script is split on its DELIMITER lines as the Python
  backend splits it (`schema.rs`); the stamp is the same hash.

Done:
- `rust/aloelite-mariadb`: `open`, `open_with`, `options`,
  `MariadbBackend`, `binds::rewrite`, `reference::parse`,
  `schema::statements`.
- Tests: bind rewriting, reference parsing, script splitting and the
  version string (no server); all 108 conformance scenarios and six
  open-time tests (era gate, stamp, constraint flag, matched-row count,
  the write lock) on a server named by `ALOELITE_TEST_STORE`.
- Rust CLI: every verb takes a `mariadb://` reference.
- CI job `rust-mariadb` (10.6, 11.4), with the shared-store script.
- doc/REFERENCE.md, doc/RUST_PORT.md, rust/README.md.

Checks: `cargo fmt`, `cargo clippy --workspace --all-targets -D
warnings`, the crate's tests and the shared-store script on MariaDB
10.11. Only 10.11 was run here; CI runs the floor.

Not done: TLS; a wire code for `FsError::Store`; `aloelite-fuse` on a
server store; reconnecting after a lost connection.

## 2026-11-30 --fuse picks its own folder on a host

The owner, 13:30 UTC, to my open question "whether you want the
`--mount-dir` name or `--fuse` picking a folder by itself": "sure". Read as
yes to both: the name stays, and `--fuse` alone works on a host.

Plan: one pull request into dev. `aloelite-web --fuse` with no folder named
keeps the container's layout where it can start (a shared /mnt and
CAP_SYS_ADMIN) and otherwise takes `mounts` in the data folder, as
`--mount-dir` would. `python -m manager` is not touched.

Done: `in_container_layout` and `default_host_mount_dir` in
manager/engine/preflight.py, asked by manager/web.py; the start prints
where mounts go; direct-only mode's refusal and the status bar now say
"start with --fuse". Found on the way: a /dev/fuse that is there and
closed to the user (fusermount3 opens it as that user) passed the start
checks and failed every mount; the check and `fuse_missing` now say so.

Checked: pytest manager (558), ruff, the changelog and technoproj checks,
script/status_check.py; and with real FUSE in this session, `--fuse`
alone as an ordinary user (mounted under <data>/mounts without
allow_other, written through, unmounted by stopping) and as root, which
round two had left unchecked (same, with allow_other). /dev/fuse here is
0600 root and was opened to 0666 for the ordinary user's run.
Not checked: `--fuse` inside the container, where the choice rests on
two checks that are unit-tested with their answers faked.

Later the same day: dev moved under the pull request (#59 and #67), with
one conflict, here in this log; dev was merged in and both entries kept.
#67 added a conftest.py at the root, so pytest now leaves a
`__pycache__/` there, which `.gitignore` (`*/**/__pycache__`) did not
cover and a session's stop hook reported as untracked. The pattern is
now `__pycache__`, which holds at every depth.
The merge queue then dropped the pull request when #76 merged ahead of
it, with the same conflict in this log; dev was merged in again.
And a third time when the Rust drive manager merged (#68 to #75). That
merge had a second, silent conflict: CI's manager-rust job runs
script/status_check.py against the Rust server, the check asks that the
Mounts row name the flag that turns mounts on, and this pull request
changed that flag to --fuse where the Rust server, which does not take
--fuse yet, names --mount-dir. Run here against the Rust server it
failed on exactly that. The check now takes the flag from
ALOELITE_STATUS_MOUNT_FLAG (default --fuse) and the manager-rust step
sets --mount-dir. Not done: `--fuse` on a plain host in the Rust server,
which is the Rust port's to add; the setting goes when it has.
A fourth merge of dev followed #78 (the storage seam in the Rust
engine), the run log again. The Rust port answered with #79, stacked on
this branch, which adds `--fuse` on a plain host to the Rust server and
removes the setting above.

## 2026-11-30 aloelite-web: --fuse and the install script

Plan: port PR #65's `--fuse` to the Rust drive manager (mounts under
`<root>/mounts` on a host, the container layout and its start checks
only where /mnt is rshared and CAP_SYS_ADMIN holds, the new "start with
--fuse" wording), hold both servers to it with
`conformance/manager/test_layout.py`, drop #65's
`ALOELITE_STATUS_MOUNT_FLAG` stopgap, then ship `aloelite-web` on Linux
in install.sh and release.yml. Stacked on #65's branch.

Done: all of the above; RELEASING.md's asset table lists
`aloelite_web_<platform>`; test-installer.sh checks it on dash and bash.
HTTP suite 238 passed on Rust; test_layout 4/4 on both servers.

Next: Michael decides keep-or-retire for the Python manager now that
Rust passes the suite.

## 2026-11-30 Storage backends, step 5a: SQL Server in the Python engine

On the owner's word in the project thread ("Rust first, SQL Server
after"; the Rust backends merged in #78), not from the roadmap.

Plan:
1. Find out whether it is practical: a server to test on here, a driver
   a small host can install, and how far the statements are from T-SQL.
2. `schema.mssql.sql`, `backends/mssql.py`, the statements' T-SQL forms.
3. The whole engine suite on a server through conftest.py, then tests of
   what this backend does its own way.
4. CI job, docs.

What step 1 found:
- SQL Server 2025 installs from Microsoft's apt repository and runs in
  this container without systemd. `python-tds` is pure Python and
  connects.
- The floor is SQL Server 2025 (or Azure SQL): `||`, which the
  statements use, arrived there. 2022 would need every such statement
  written again.
- A comparison pads trailing spaces under every collation, so 'a' and
  'a ' are one name unless the length is compared too.
- A recursive step may hold no aggregate, TOP or outer join.

Design decisions:
- Text is varchar under Latin1_General_100_BIN2_UTF8: UTF-8, code point
  order. Ids varchar(64), names varchar(1020) (255 four-byte
  characters), because a key column needs a length.
- A name is compared with its length in bytes (DATALENGTH), in the
  schema and in the statements. The xattr primary key cannot do that:
  two xattrs of one file that differ only in trailing spaces collide.
- Triggers fire per statement here, so the guards are AFTER triggers
  over `inserted`/`deleted` that THROW 51000; that ends the transaction,
  and `rollback` runs only if one is still open. `UPDATE(column)` is the
  reference's `UPDATE OF column`.
- 29 statements have a T-SQL form. Two walks (resolve_path, path_of)
  are a batch with a WHILE loop and a table variable.
- A recursive walk stops at 100 steps unless its statement says
  `OPTION (MAXRECURSION 0)`, and a view cannot say it, so the backend
  appends it to every query that does not already carry an OPTION.
- The write lock is `sp_getapplock`, owned by the transaction. A new
  store's first open tries to turn READ_COMMITTED_SNAPSHOT on, so that
  readers do not wait for a writer; where it may not, readers wait.
- The driver's cursor is read to the end of its stream on every
  statement: an error a later statement of a batch raised is only
  there.
- `?ssl_ca=/path` or `?ssl_ca=system` encrypts and verifies. The extra
  caps pyOpenSSL below 26.2, which removed the call python-tds 1.17
  checks the server's name with.

Done:
- `aloelite/sql/schema.mssql.sql`, `aloelite/backends/mssql.py`, the
  `mssql:` dialect of 29 templates, extra `mssql`, registry entry.
- conftest.py: `_Mssql`, a database per store.
- tests/test_mssql.py (23 tests). tests/test_schema_parity.py reads the
  guarded CREATE forms. Two tests' own SQL lost a `LIMIT 1` that
  `fetchone` already made.
- CI job `mssql` (2025). doc/REFERENCE.md.

Checks: `pytest tests` with `ALOELITE_TEST_STORE=mssql://...` on SQL
Server 2025: 487 passed, 46 skipped; on SQLite: 486 passed. `ruff`.
Tried by hand: the CLI, `aloelite-admin export` in both directions, an
encrypted connection against a certificate of my own (wrong CA and
wrong host name are refused).

Not done:
- Azure SQL itself was not tried: there is no account to try it on.
- The Rust engine: step 5b, the next entry.
- No test of the encrypted connection in CI: the service container's
  certificate is not one the job has.
- Drive manager and FUSE on a server store, as on the other two.

## 2026-11-30 Storage backends, step 5b: SQL Server in the Rust engine

On the owner's word in the project thread ("Rust first, SQL Server
after"), not from the roadmap. Lands on #80 with step 5a: the session
may push one branch.

Plan:
1. Read the driver (`tiberius` 0.13) before assuming its API: what it
   costs to link, how it types a bind, how it reads a UTF-8 column.
2. `rust/aloelite-mssql`, the twin of `backends/mssql.py`, shaped like
   the two server crates beside it.
3. The conformance scenarios and the open-time tests on a server.
4. CLI, the shared-store script with the Python engine, CI job, docs.

What step 1 found:
- The driver is asynchronous only. A connection owns a single-threaded
  tokio runtime and waits on it per statement (`session.rs`), which is
  what the `postgres` crate does inside itself.
- Its `rustls` feature names aws-lc as the crypto provider; the release
  builds carry ring and no aws-lc. So this crate links no TLS, like its
  two siblings, and refuses `?ssl_ca=`. Azure SQL takes only encrypted
  connections: the Rust engine does not reach it yet, the Python engine
  does.
- It reads a varchar column through the collation's pre-UTF-8 code page
  (Windows-1252 for Latin1_General) and does not know the UTF-8 flag.
  Every byte has a character in that page, so `values.rs` encodes the
  text back to its bytes and reads them as UTF-8. Tested with names
  outside ASCII, through the server.
- A NULL bind needs a type. nvarchar, the driver's default, is refused
  by a varbinary column; varbinary converts unasked to every column
  type the store has, so a NULL goes as that.

Design decisions:
- Binds are numbered (`@P1`), one number per name however often the
  statement uses it; values are looked up by name on each call.
- Session settings, BEGIN, COMMIT, the lock and the schema's batches go
  as plain batches: inside sp_executesql a SET does not last and a
  transaction may not be left open.
- A statement's count is the sum of its statements' counts (the
  UPDATE-then-INSERT upsert reports 1 either way).
- `Session` is public: a test makes and drops its database with it, as
  `aloelite_mariadb::options` serves the MariaDB tests.

Done:
- `rust/aloelite-mssql` (lib, binds, reference, schema, session,
  values; tests conformance, store).
- `aloelite-cli` opens `mssql://`.
- CI job `rust-mssql` (2025), with the shared-store script.
- doc/REFERENCE.md, doc/RUST_PORT.md, rust/README.md.

Checks, on SQL Server 2025 here: all 108 conformance scenarios, 7 store
tests, 12 unit tests; `script/test-shared-store.sh` with the Python
engine. `cargo fmt`, `cargo clippy -D warnings`. The release `aloelite`
grows from 8.9 MB to 10.4 MB.

Not done:
- TLS in any of the three Rust server crates, and so Azure SQL from
  Rust.
- `.claude/CLAUDE.md` still says eight crates; that is a PROPOSAL pull
  request of its own.

## 2026-12-03 a dev build for the lkx cluster

Plan: the owner wants a dev build on main to start the lkx cluster on
(thread "Cut a dev build for the lkx cluster"). Dev was green with no open
PRs. Two gaps, and he chose to fix both before the cut: (1) `.technoproj`
still said 0.5.0, already released, so the merge would cut
`v0.5.0-dev.27`, which sorts below 0.5.0; (2) a dev build takes only the
first row of release.yml's matrix (linux x86_64 gnu), per ALIGNMENT.md §7,
so it ships nothing for his ARM64 t4g.nano boxes.
Steps: 1. bump to 0.5.1 with an unreleased entry (branch -1, into dev);
2. technoproj PR so §7 lets a dev build also take linux arm64 gnu;
3. aloelite release.yml slice plus the re-copied ALIGNMENT.md (branch -2,
into dev, after 2); 4. the dev to main PR.

Done (step 1): version 0.5.1 in .technoproj, pyproject.toml,
rust/Cargo.toml and the workspace crates in Cargo.lock; a 0.5.1 entry,
`status: unreleased`, whose summary points at `planned`; regenerated.
`technoproj release dev-tag --if-changed` now prints `v0.5.1-dev.27`.

Learned: the SQL backends merged into dev (#57, #59, #76, #78, #80) have no
changelog bullets, in `planned` or anywhere. To add before 0.5.1 ships.

## 2026-12-08 probes for a monitoring service

Plan: the owner asked for probes a monitoring service can poll: up and
ready, plus drives, volumes, FUSE mounts, what is serving, replication
(thread "Propose observability probes for aloelite"). The proposal went to
him as a document first; he answered "do all of it". One branch, one pull
request into dev, Rust server first and the Python server held to it by
`conformance/manager/test_health.py`.
Steps: 1. `/health/live`, `/health/ready`, `/health/detail` and `overall`
on `/health/status` in `aloelite-web`; 2. the same in `manager/`; 3. opt-in
metrics, watched S3 buckets, the litestream pointer; 4. `aloelite status`
in both commands, held by `cli.yaml`; 5. api-spec, REFERENCE.md, changelog.

Done: all five. New files `rust/aloelite-web/src/health.rs`,
`manager/health.py`, `aloelite/status.py`, `rust/aloelite-cli/src/status.rs`,
`conformance/manager/test_health.py` (32 tests, both servers). The rule:
`down` only when the process cannot do its job (page, store, state file,
fatal preflight), and only that turns `/health/ready` to 503; `degraded`
when something a person set up is not working (a drive file gone or
unreadable, a dead mount or session, low disk, a certificate near its end,
a watched bucket gone quiet, litestream sync errors); a choice (detached,
mounts off) is neither.

Differs from the proposal document:
- Metrics are at `/health/metrics`, not `/metrics`: a path at the root
  would take a bucket name from the S3 frontend. The setting is
  `metrics.enabled`, because YAML reads the key `on` as true.
- `aloelite status` exits 0 ok, 3 degraded, 1 down. The contract already
  gives 2 to a usage error.
- `health.token` lets a monitor read detail and metrics with a Bearer
  header instead of an admin session.
- Detail lists the engine's mount rows as `sessions` (source manager,
  mount or external), beside the volume's FUSE `mount`. This shows the
  mounts issue #72 is about; it does not stop an attach over one.
- Litestream publishes no lag metric. The pointer reports its sizes and
  sync counts per database and degrades on a sync error count that rose.

Checks: pytest 1,347 passed, 3 skipped; `cargo test --workspace`;
`conformance/manager` 270 passed on the Rust server; the WASI check of
`aloelite-cli`; ruff, cargo fmt, clippy, technoproj check and the three
changelog checks.

Not done: the cost on aarch64 is not measured; the page does not show
`overall`; no restart of a dead mount child (the probe only reports it).

Learned: after a mount child is killed, its session's holder is seen gone
before the Python supervisor reaps the child, so `overall` turns degraded
one poll before `mount.state` says dead. The test waits for `mount.dead`.
## 2026-12-09 key record: characterization tests for issue #91

Plan: the owner suspects a changed PIN or key record destroyed two
encrypted volumes (issue #91) and wants tests that characterize it before
any fix (thread "Characterize PIN corruption data loss"). Investigation
only: read every writer of the key record in both engines, probe both with
empty PINs and a damaged record, write what fails as tests, change no
product code.

Found, both engines:
- Only `create_volume` and `change_pin` write `wrapped_key`/`wrap_nonce`;
  the per-write `flush_watermarks` rewrites the same row but not those
  columns. No engine path that changes the record on its own was found,
  and a soak (two writers, prunes, kills) left it byte-identical. The
  incident is not reproduced.
- An empty PIN is accepted at create and at change, and an empty or
  newline-only `--pin-file` (or a pipe already read once, as with
  `/dev/fd/N`) reads as one: `volume create` then answers `(encrypted)`,
  exit 0.
- A flipped bit, a NULL or a short `wrapped_key`/`wrap_nonce` all answer
  `BadKey` ("wrong PIN"); `health_check` reports nothing.
- `UPDATE volume SET enc_mode = 'none'` makes the volume mount with no PIN:
  reads return the stored ciphertext as content, writes land in the clear,
  deep `verify` and `health_check` report nothing.
- No schema guard on any of the five columns.
- Ruled out: the SQLite WAL-reset bug (fixed in 3.51.3; 0.5.0 bundles
  3.53.2 through libsqlite3-sys 0.38.2), a cross-volume prune (scoped by
  volume), an unlink of a live `-wal` by the engine or a daemon.

Done: `tests/test_key_record.py` (1 passes, 19 strict xfail) and
`rust/aloelite-cli/tests/key_record.rs` (1 passes, 9 ignored, all 9 fail
under `-- --ignored`), same cases and names. `ruff`, `cargo fmt`,
`cargo clippy -p aloelite-cli --all-targets -D warnings`.

Not done: the soak through two real `aloelite-fuse` daemons (this session
has no `fusermount3`); the consumed-pipe case as a test; any fix.

## 2026-12-09 key record: second copy, guards, repair, export, key log; EIO lines

Plan: the owner chose, in the thread "Characterize PIN corruption data
loss": fix what the characterization tests found (issue #91) and build
items 1 to 4 of the list offered with them, in both engines. (1) key
export and import, (2) a second copy of the key record with a checksum,
(3) a record of every key change, (4) the real error behind every EIO in
both FUSE daemons (issue #87). Not chosen and not built: the watermark out
of the volume row, a soak through real daemons in CI, an integrity check
at daemon start.

Done, both engines, schema era 6:
- `volume_key` (the record again, with a SHA-256 checksum the host
  computes) and `key_event`, neither with a foreign key, so a lost volume
  row leaves both. Guard triggers: the row's record may only become what
  its copy already is, so an operation writes the copy first; a
  `volume_id` never changes. All four dialects.
- `mount`, `change_pin` and `export_key_record` compare row and copy
  before the PIN is tried: `corrupt: key record damaged: ...`, never
  `bad_key`. A plain volume holding a key or a copy is damage too, which
  closes "marked `none`, mounts without a PIN, serves ciphertext".
  `health_anomaly` reports `key_record_damaged`.
- A volume with no copy (an era-5 file) is trusted when its row is whole
  and adopted at the first mount the PIN opens. Era 6 has no migration
  step; the bump keeps an older build from writing a record without its
  copy.
- `restore_key_record(volume, pin, record=None)`: the PIN judges each
  candidate (an export, or the file's two, checksum match first) and
  nothing is written unless one opens. `export_key_record` is a JSON
  document with its checksum, pinned by a new `key_record` section of
  `conformance/vectors/format-v1.json`. CLI verb `key` (export, import,
  repair, log) in `cli.yaml`.
- An empty PIN is refused by `create_volume` and `change_pin` and by the
  CLIs before them; a wrong PIN that was empty says so. `mount` still
  takes one, or a volume already sealed under it could never be opened.
- `aloelite-fuse` (errno.rs `report`) and `aloelite/fuse.py` (`_wrap`)
  write one line per EIO: operation, inode and name, the engine's error.

Checked: `pytest` (whole tree), `cargo test --workspace`, `ruff`, `cargo
fmt`, `cargo clippy -D warnings`, the technoproj checks. This session got
`fuse3`, PostgreSQL 16, MariaDB 10.11 and SQL Server 2025 from apt, so the
FUSE tests ran, and `tests/test_key_record.py` passed on all three servers
(45 each; its damage helpers go through the store's own connection and
only the two-process soak stays SQLite-only). A file made by `dev`'s build
(era 5) opened, mounted and was adopted in both engines; `dev`'s build
then refused it as era 6.

Decided here, for the owner to overrule:
- `key_event.actor` is the engine, host and process (`rust/0.5.1 host=h
  pid=n`), not a mount's holder: the two operations that write a key
  record take the file, not a mount.
- No CRLF strip on a `--pin-file`. A volume whose PIN was read as
  `1234\r` would stop opening.
- A damaged `enc_mode` is not caught by the PIN (the seal does not cover
  it), only by the checksum. Repair therefore tries the checksum-matching
  candidate first.

Not done: the incident of issue #91 is still not reproduced, so nothing
here is known to be its cause. The soak through two real daemons. An
empty-PIN volume is not flagged by `health_check` (finding one costs an
Argon2id per volume).

## 2026-12-10 rerun jobs no runner picked up

Plan: port diluvium PR 62 (a workflow that reruns jobs GitHub cancelled
because no hosted runner picked them up) to this repo, one pull request
into `dev`.

Done: `.github/workflows/rerun-no-runner.yml`, watching CI/CD and Release
rather than diluvium's single `Tests`. Here the exposed jobs are
`installer-windows` and the darwin/windows rows a tag builds; a starved
tag build publishes nothing until rerun. The self-dispatch uses the
default branch from the event instead of a literal `main`, and the branch
filter is URI-encoded. It takes effect once it reaches main
(`workflow_run` runs the default branch's copy).

Checked: the script, with its POSTs swapped for `echo`, against real runs:
aloelite's concurrency-cancelled and replaced CI/CD runs are skipped,
successful Release runs are left alone, and diluvium run 48377418022
attempt 1's two macOS jobs are found as starved. No aloelite run in the
visible history was starved yet. The technoproj checks pass.

## 2026-12-10 PostgreSQL on the Python daemon (issue #96)

Plan: the owner linked issue #96 (Benchmarks `measure` red on every push
since 2026-11-29: `pgbench -i -s 5` on the Python FUSE mount crashes a
server process after ~10 min; Rust 40 s). Reproduce with the server log
kept, find the cause, fix it in both daemons if both have it, and make a
failed bench cell print its logs. One branch, one pull request into dev.

Found, by running the load by hand (Postgres 16 and 18.7) with the log
kept and py-spy on the daemon:
- The crash is a PANIC, not memory: `could not fdatasync file
  "000000010000000000000004": No such file or directory` in the WAL
  writer. A checkpoint had recycled a segment (rename) that a backend
  still held open. Every write handle in both daemons kept the path it was
  opened by, so after a rename its writes went to the old name (a new file
  there took them, silently) or failed ENOENT. Data loss, not only a
  crash; it needed a checkpoint during the load, which only the slow
  daemon gave.
- The slowness: 97% of the daemon's time was `_OpenFile.write` rebuilding,
  re-sorting and summing the extent list per write and copying the
  extent a write extended. Quadratic up to `_DIRTY_FLUSH`. The Rust
  overlay is a port of it, same shape, just faster.
- `path_of` of a removed node answered `corrupt`; the spec says
  `not_found`. With handles resolving by node, an unlinked-open file
  needs the right answer (ENOENT, not EIO).

Done:
- Both overlays: bisect into the touching run, grow the first extent in
  place, splice only the run, keep `dirty` incrementally; reads bisect
  too. The overlay holds the node and asks `path_of` at each use.
- Both daemons: no handle keeps a path (`Write`/`Append` in fs.rs, the
  handle dicts in fuse.py); append commits resolve the inode.
- `path_of` (both engines): an unplaced node is `not_found`; only a
  missing parent or the depth bound is `corrupt`. Conformance step added
  to `remove-detaches-a-leaf`.
- bench: a failed `postgres` cell prints `postgres.log` and the daemon
  log (`LOG_TAIL_BYTES`).
- Tests: overlay model tests and a load-cost test in both languages;
  rename-while-open through a live mount for O_RDWR, O_WRONLY, O_APPEND,
  O_TRUNC and a reader, in both languages. Each failed before the fix.

Measured here (4 vCPU cloud session, one run each): `pgbench -i -s 5` on
the Python daemon 17.7 s (was > 11 min, then the PANIC); `-s 20` on
Postgres 18.7 with `checkpoint_timeout=30s`, `max_wal_size=32MB` (16
checkpoints recycling WAL during the load) 65.7 s, no error.

Not done: the bench workflow does not upload the scratch directory;
printing the logs was enough to answer this issue. A write to a file
after its last unlink still fails (engine writes are by path), as before.

## 2026-12-11 a rename onto a taken name replaces it (issue #98)

Plan: answer whether an existing mode covers #98 (none does), then fix
it the way the owner chose on the thread's card. Branch
claude/project-thread-904gd7, one PR into dev.

Found:
- `rename` and `move` never looked at the target name, in either
  engine. That is NODE-5 working as written in doc/REQUIREMENTS.md
  (same-name siblings are permitted, newest visible), so the engine
  default is not a bug. The POSIX surfaces were: both FUSE daemons and
  both CLIs' `mv` passed rename(2)/mv(1) straight to it. DAV MOVE
  already worked around it by removing the destination first.
- The owner first picked "replace in the engine"; NODE-5 makes the
  database guard and repair I had proposed contradict his requirement,
  so a second card offers an opt-in `replace` (recommended, built) vs
  the engine always replacing.

Done:
- mount-api.yaml: `rename` and `move` take `replace: bool = false`;
  raises grow by not_a_container, not_an_entry, not_empty (and
  lock_held on move, which it already raised).
- Both engines: `_clear_target` / `clear_target` archives every active
  placement under the name in the caller's transaction, the visible one
  held to rename(2)'s type and emptiness rules, each to ACC-11; the
  same node under both names is a no-op.
- Both FUSE daemons replace; RENAME_NOREPLACE is EEXIST, RENAME_EXCHANGE
  EINVAL. Both CLIs' `mv` and `AloelitePath.rename` replace. DAV and the
  files routes unchanged (`replace` false; DAV clears first itself,
  recursively, which rename(2) would refuse).
- conformance/scenarios/replace.yaml: 8 scenarios, both engines. CLI
  test in both languages; live-mount tests in both daemons (the Rust
  one fails with replace forced off).

Not done: no repair pass and no database guard (NODE-5 permits
siblings). A name that already holds copies is cleaned the next time
something is renamed onto it with replace.

## 2026-12-15 phone uploads that never showed

Plan: the owner uploaded two photos from his phone through drive.aloelite.org;
the drive grew to ~15 MB and no file showed. Find where they went, fix the
cause in both managers, and add his two asks: several files in one upload,
and one "N files uploaded" event per upload. One branch, one PR into dev.

Done: reproduced the symptom on the Rust manager. An upload cut short
aborts the write and purges the new entry, but the chunks it staged stay
(CV-3: above the committed pointer, reclaimed by prune_content), so the
drive grows by what arrived and lists nothing. The Python manager reads the
whole form before writing, so it cannot do this. The host could not be
checked: the lkx tools are read-only and aloelite-web logs nothing for a
failed upload. Built: the upload route takes several `file` fields (both
managers, `names` in the answer, each file committed as it arrives); one
`volume.files_uploaded` event per upload; a cut upload prunes the volume
(as a drive-full write already did) and both managers log a line; the page
sends a selection or a folder's dropped files as one upload, keeps a failed
upload in the tray with Retry, and holds a screen wake lock while uploading.

Learned: the HTTP suite's FUSE tests need fusermount3, which this session
lacked (20 errors/failures, all at the server's preflight).

Next: owner re-uploads the photos; whether the cut came from the phone
locking or a proxy timeout in front of web1 is still a guess.
