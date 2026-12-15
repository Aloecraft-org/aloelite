# Changelog

All notable changes to Aloelite are recorded here.

Generated from `CHANGELOG.yaml`, which is the source of truth --
edit that file, then run `technoproj-changelog generate`.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
`schema era` is the volume's on-disk `api_version`: a file written by
one era is readable by a build of that era, and an era bump is a
migration rather than a compatible change.

## Planned

### Drive manager: drives first

Merged after 0.5.0 and not in a release yet. These move into the next
version's entry when it is released.

- **A drive is created as a drive.** "New drive" asks for the drive's
  name and a table of the volumes it starts with, one named `main`
  unless it is changed; chunk size is under "Advanced". `POST
  /filesystems` creates the drive and its volumes together, all or
  none. "New volume" adds to a drive that exists and no longer makes
  one in the page. `POST /volumes` without `fs_id` still does.
- **Deleting a drive's last volume leaves the drive**, empty. `DELETE
  /volumes/<id>` used to remove the drive's file with its last volume.
  A drive is deleted by "Delete drive" in its menu (`DELETE
  /filesystems/<id>`), with every volume in it.
- **The page is in one place: every drive, one drive, or one volume.**
  The breadcrumb reads Drives, the drive, the volume, then the
  folders, and the drive and the volume each open a menu of the
  others beside them. The tree shows what is inside that place: all
  drives with their volumes, one drive's volumes, or one volume's
  top-level folders. A drive has an address, `#/d/<id>`.
- **A folder's folders are a bar above its files**, the same in the
  list and the grid.
- **Pinned and Recent** at the top of the rail, each folding: files
  and folders a person pinned, and files they previewed, opened to
  edit or saved (`GET /shortcuts` and the routes under it). Each
  user has their own; entries of an encrypted volume a client has not
  attached are not sent; they follow a move and a delete made
  through the files routes.
- **A fresh install no longer opens on a warning.** What the host
  said about FUSE at its start (`allow_other permitted`) is a note in
  the two Mount dialogs. "Mount the drive" opens a dialog that takes
  the mount's name.
- **No example values in fields.** The name fields are empty, and a
  placeholder is drawn lighter than typed text.
- **A status bar at the foot of the side panel.** One line that is
  always there (running, the version, whether mounts are on) and,
  on a click, rows for the version, mounts, WebDAV, S3, sign-in, the
  address and the data folder (`GET /health/status`). It says "Not
  reachable" while the drive manager does not answer, and "Restarted"
  with a Reload button when the page is older than the drive manager
  serving it. Where things are on the host is shown to an admin only
  once sign-in is on.
- **Direct-only mode refuses a FUSE mount** with 503 and says to start
  with `--fuse`. It used to try one under `/mnt`.
- **FUSE mounts on a host, without root.** `aloelite-web --fuse` on a
  host makes mounts under `mounts` in the data directory, and
  `--mount-dir PATH` (`ALOELITE_MNT`) under a folder that is named:
  one the user running it can write, shown at that path. It keeps
  the loopback bind and `~/.aloelite`, asks for fuse3 and the
  `[fuse]` extra, and asks for neither CAP_SYS_ADMIN nor a shared
  `/mnt`. A mount made by anyone but root is theirs alone unless
  `/etc/fuse.conf` has `user_allow_other`. `--fuse` used to stop at
  its start checks anywhere but the container; there (a shared `/mnt`
  and CAP_SYS_ADMIN) it mounts under `/mnt` as before.

### A shorter README

Merged after 0.5.0 and not in a release yet.

- **The README is a front page**, 146 lines where it was over 700: what
  Aloelite is, a picture of the drive manager, which install gives
  what, a quick start with its output, what you get, the status, and
  where each document is. It is also the PyPI page.
- **The reference it carried is in `doc/REFERENCE.md`**, word for
  word: the Python API, the Mount API, the commands, FUSE, WebDAV,
  the drive manager and its routes, the security notes, the
  performance summary and the design background.
- **The first example ran into an error on a new file.** `aloelite -f
  notebook.fs put report.pdf /docs/report.pdf` answers `not_found`
  until `/docs` exists; the quick start makes it first.

### The drive manager in Rust

Work toward 0.5.1, on `dev` and not in a release yet: the drive
manager's server rewritten in Rust as `aloelite-web`, beside
`aloelite-fuse`, serving the same page and API.

- **One HTTP suite for both drive managers**, in
  `conformance/manager/`: it starts a server as a process and holds
  it to `manager/api-spec.yaml` over HTTP, so the Python drive
  manager and the Rust one answer to the same tests. `ALOELITE_WEB`
  names the server to start.
- **Moving or copying onto a name in use is refused** with 409, as
  `api-spec.yaml` says and as a FUSE mount already did. On an
  attached volume the moved file used to land beside the one in the
  way and could not be seen, while the request answered 200.
- **`aloelite-web` in Rust serves the page, drives, volumes,
  encrypted volumes with their PIN sessions, files, export and
  import**, over the same data folder, and passes the HTTP suite and
  the page's browser checks. `aloelite web` in the Rust build runs
  it.
- **`aloelite-web` mounts drives on the host** with `--mount-dir`,
  through the `aloelite-fuse` installed beside it: a drive is one
  directory with a volume in each subdirectory, an encrypted volume
  mounts with its PIN, `persist` mounts a volume again at the next
  start, and every mount ends with the server. The HTTP suite holds
  both drive managers to this over real mounts.
- **`aloelite-web` has sign-in and users**, with the same accounts,
  sessions and `scrypt$...` password hashes as the Python drive
  manager, so a host keeps its users when it switches servers.
  `aloelite-web --hash-password` prints a hash for
  `admin.password_hash`.
- **`aloelite-web` serves WebDAV** with `--webdav`: the same
  `/dav/<volume>` URLs, class 2 locks, the PIN as an encrypted
  volume's password, and a drive manager user's name and password
  once sign-in is on, with WebDAV's failed sign-ins counted apart
  from the page's.
- **`aloelite-web` serves S3** with `ALOELITE_S3`: the same
  path-style buckets at the server root, SigV4 keys from the same
  environment variables, per-key bucket scopes, multipart uploads
  and batch deletes, and the same reasons a volume is not served.
- **`aloelite-web` serves HTTPS** with `--tls-cert` and `--tls-key`,
  or `--tls-self-signed`, which makes a certificate under
  `<root>/tls` and reuses it as the Python drive manager does, so a
  host keeps the certificate its clients trust when it switches
  servers. TLS adds about 1.5 MB to the stripped binary.
- **`aloelite-web` takes `--fuse`** as the Python drive manager does:
  mounts under `mounts` in the data folder on a host, or under `/mnt`
  with the container's start checks where `/mnt` is shared and it
  has CAP_SYS_ADMIN. Without it, mounts are off and the status says
  to start with `--fuse`.
- **The install script and the release ship `aloelite-web`** on
  Linux, as `aloelite_web_<platform>` beside `aloelite-fuse`.
- **A write a full drive refuses at its commit no longer leaves its
  file locked in the Rust engine.** A small upload to a drive at its
  size limit used to leave an empty file behind that could not be
  removed; it now goes, as it always did with the Python engine.

### Probes for a monitoring service

On `dev` and not in a release yet: a monitoring service can ask
whether Aloelite is up, whether it is ready, and what state its
drives, volumes, mounts, frontends and replication are in. Both
drive managers and both commands carry all of it.

- **`GET /health/live` and `GET /health/ready`** on the drive
  manager, open to anyone. Ready is 503 only when the drive manager
  cannot work at all (`down`); it stays 200 and says `degraded` when
  something a person set up is not working.
- **`GET /health/detail`** lists every drive, volume, FUSE mount and
  frontend, the disk and the TLS certificate, with a reason for each
  thing wrong: a drive's file missing or unreadable, a mount whose
  process died, a session held by a process that is gone, a disk
  nearly full, a certificate about to expire. It shows sessions that
  another program holds on a volume, such as an `aloelite-fuse` run
  beside the drive manager. With sign-in on it is for an admin, or
  for a monitor that sends the new `health.token` setting.
- **`GET /health/metrics`** gives the same as Prometheus text, with
  request counts per frontend, once `metrics.enabled` is set.
- **Replication is watched, not done.** `replication.watch` names
  buckets a replica writes to through S3 and how long each may be
  quiet before the drive manager reports degraded.
  `replication.litestream_metrics` reads a litestream on the same
  host and reports its sync errors for each drive file.
- **`aloelite status`** gives the same states for one volume store
  on a host with no drive manager: exit 0 ok, 3 degraded, 1 down,
  with `--json`, or `--prom` for node_exporter's textfile collector.
  It works on a file and on a database server's URL.
- **`GET /health/status` carries `overall`**, the same state.

### An encrypted volume's key record is kept twice and checked

Merged after 0.5.0 and not in a release yet (issue #91). An encrypted
volume opens through five values on its `volume` row, the key record.
Nothing checked them, the file held them once, and a changed one was
reported as a wrong PIN. Both engines, schema era 6.

- **A second copy with a checksum** (`volume_key`). A mount compares
  the two before it tries the PIN, and a record that differs from an
  intact copy, or is not whole, is `corrupt: key record damaged`,
  never `bad_key`. `health_check` reports it as `key_record_damaged`.
  A volume made by an older build gets its copy at the first mount
  its PIN opens.
- **The schema refuses a key record that does not match its copy**,
  and a `volume_id` that changes, so a statement from outside the
  engine cannot alter one. An encrypted volume marked `none` no
  longer mounts without a PIN and serves its stored ciphertext as
  content.
- **`restore_key_record` and `export_key_record`**, and on the command
  line `aloelite key repair`, `key import FILE`, `key export [FILE]`.
  Repair writes the file's own copy back, import writes an export
  back, and neither changes anything unless the PIN opens the record
  it is about to write. An export is a small JSON document with its
  checksum, the same bytes from either engine, and useless without
  the PIN.
- **Every write of a key record is logged** (`key_event`,
  `list_key_events`, `aloelite key log`): when, which operation, the
  record's checksum, and the engine, host and process that wrote it.
- **An empty PIN is refused** by `create_volume` and `change_pin`,
  and by both CLIs and `aloelite-admin` before that. An empty
  `--pin-file`, a pipe that was already read and an empty variable
  all read as one, and `volume create` then reported an encrypted
  volume that anyone could open. A wrong PIN that was empty says so.
  A volume that already has an empty PIN still mounts with it.
- **Both FUSE daemons log the error behind every EIO** (issue #87):
  the operation, the inode and name, and the engine's error, on
  stderr. EIO was the one answer that said nothing.

### PostgreSQL runs on the Python daemon

Merged after 0.5.0 and not in a release yet (issue #96). Loading
`pgbench -i -s 5` onto a Python FUSE mount ran for ten minutes and
then a server process died; the Rust daemon took 40 s.

- **A file renamed while open keeps its writes, in both daemons.** A
  handle kept the path it was opened by, so once the file was renamed
  its writes went to whatever took the old name, or failed with
  ENOENT if nothing had. PostgreSQL renames a WAL segment it still has
  open when it recycles one, and the failed `fdatasync` was a PANIC.
  Handles now find their file by its node at every write, flush and
  fsync.
- **The Python daemon's write buffer no longer slows down as it
  fills.** Every write rebuilt and re-sorted the list of buffered
  extents and copied the extent it extended, so a database load cost
  more per page the longer it ran. The same load now takes 18 s on
  the Python daemon here, down from more than ten minutes. The Rust
  daemon had the same shape and got the same fix.
- **`path_of` of a removed node is `not_found`**, as the spec says,
  in both engines. It answered `corrupt`.
- **A `postgres` bench cell that fails prints the server's log and
  the daemon's**, so the cause is in the job output.

### A rename onto a taken name replaces it

Merged after 0.5.0 and not in a release yet (issue #98).

- **Both FUSE daemons replace the target of a rename**, as rename(2)
  does, in one folder and across two. The old file stayed under the
  name, hidden, so removing the name brought it back and `rmdir`,
  `rm -r` and `shutil.rmtree` answered "Directory not empty". A
  folder replaces only an empty folder. `RENAME_NOREPLACE` answers
  EEXIST; `RENAME_EXCHANGE` answers EINVAL.
- **`aloelite mv` replaces the target too**, in both CLIs, and so does
  `AloelitePath.rename`.
- **`rename` and `move` take `replace`**, in both engines. It is off
  by default, which keeps same-name siblings (NODE-5). On, every
  placement under the name is archived in the same transaction,
  hidden ones included, so a name that already holds copies from
  before this fix is left with one the next time something is
  renamed onto it. A replaced file is a removal, and the volume's
  retention decides what prune keeps of it.

### Uploads: several files at once, failures that stay, one event

Merged after 0.5.0 and not in a release yet.

- **An upload cut short in the Rust drive manager gives its bytes
  back.** It left them in the drive as orphaned chunks until the next
  prune, so a phone upload that broke off grew the drive by the
  photo's size and showed no file. The volume is now pruned as it is
  after a write the drive had no room for, and both managers log a
  line for an upload that stopped.
- **Several files are one upload.** `POST
  /volumes/<vid>/files/upload` takes one `file` field per file, in
  both managers, commits each as it arrives and answers `names`. A
  file refused part-way keeps the files before it.
- **One event per upload, `volume.files_uploaded`**: "uploaded 2
  files to volume main".
- **The page sends a selection or a drop into one folder as one
  upload**, split only by the host's `max_upload_size`. A failed
  upload stays in the tray with Retry until dismissed, and the page
  keeps a phone's screen on while an upload runs.

## [0.5.1] - unreleased (prerelease)

`v0.5.1` &middot; schema era `6`

Open, not released. A merge to `main` from here cuts a
`v0.5.1-dev.<n>` build. What it carries so far is listed under
`planned` and moves into this entry when it is released.

### Upgrading

**Era-6 files do not open on 0.5.0.** Opening a file with this build,
in either engine, stamps it era 6 and there is no way back: 0.5.0 and
the 0.5.1 dev builds before this one then refuse it as written by a
newer aloelite. No data moves; the era is what keeps an older build
from writing a key record without its copy.


## [0.5.0] - 2026-11-29

`v0.5.0` &middot; schema era `5`

**The Drive Manager is a place to keep drives, not a demo.** It has
users and sign-in, a host policy for who may create, import and
download a drive, a size limit per drive, an Info card and an event
history per volume, and it mounts a drive on the host as one
directory with each volume in its own process, so one crash or one
second mount no longer takes the others down. WebDAV is switched per
drive and per volume, and S3's state is shown where it applies.

**The engine.** Schema era 5 records only the chunks a version
changes, which makes a database's small writes cheap; `write_ranges`
lands many byte ranges in one commit; volumes have a retention
policy, `purge` and `delete_volume`; two processes writing one file
wait for each other instead of failing. Both engines carry all of it.

**Everywhere else.** The Mount API dispatch is its own crate,
`aloelite-api`, behind the browser package and a new Extism plug-in.
`install.sh` and `install.ps1` install the Rust binaries, every
release ships BUILDINFO.txt and SHA256SUMS.txt with unversioned
asset names, and every merge to `main` cuts a dev build.

### Added

- **`delete_volume`: a volume can be deleted from a file that holds
  others.** Neither engine could; the only way to be rid of a volume
  was to delete the whole file. The operation removes the volume's
  nodes, placements, content, mounts and locks, and the volume row
  with its wrapped key, in one transaction, and sweeps the pool
  chunks nothing else references, so the space is free when it
  returns. A chunk another volume also holds stays. A volume with a
  valid mount is refused with `mount_conflict`; `force` deletes it
  anyway, and such a mount is `mount_invalid` at its next operation.
  No PIN is asked for. It is in both engines and every frontend that
  dispatches from the operation table, and on the command line as
  `aloelite volume delete NAME [--force]`, which refuses a name two
  volumes share and takes an id for one of them.

  The conformance suite cannot call it: a scenario step acts through
  a mount, and this operation takes the file. Each engine holds it
  with the same ten cases as its own tests.

  Deleting is slow in a large file. Removing a node makes SQLite
  look for placements that still name it as their container, and no
  index covers that for archived placements, so the cost is the
  volume's nodes times every placement in the file: 3.8 seconds for
  an 8,000-file volume beside another of the same size. `prune` and
  `purge` pay the same per node they remove.
- **The drive manager has a host policy: whoever runs it decides what
  its clients may do.** Three settings say who may create a drive,
  import one and download one (`policy.create_drive`,
  `policy.import_drive`, `policy.download_drive`, each `everyone`,
  `admins` or `nobody`), and `policy.max_upload_size` limits a single
  upload, whether a file into a volume or a drive being imported. They
  are set in `drive-manager.yaml` or with the `ALOELITE_POLICY_*`
  environment variables. The API answers 403 to what the policy rules
  out and 413 to an upload past the limit, `GET /policy` reports the
  policy as it applies to whoever is asking, and the web UI does not
  offer what would be refused. Adding a volume to a drive that exists
  is not creating a drive. `admins` needs sign-in, so the drive
  manager refuses to start with it while no admin is configured. The
  upload limit does not cover WebDAV, S3 or a FUSE mount. Every
  default is what the drive manager did before, so nothing changes
  until a setting is given. A volume named `policy` can no longer be
  served as an S3 bucket, because the route has the name.
- **A host can limit how large a drive grows.**
  `policy.max_drive_size` (`ALOELITE_POLICY_MAX_DRIVE_SIZE`) is the
  largest a drive's file may be: at least `1M`, or 0, the default, for
  no limit. SQLite holds it on every connection the drive manager
  opens, so it is one limit for the web UI, WebDAV and S3. A write
  the drive has no room for is refused (507; `QuotaExceeded` over S3)
  and undone: a file keeps what it had, and a file that was new is not
  there. The volume is then pruned, so the chunks the write had
  already stored do not keep the drive full. An import larger than
  the limit is answered 413. `GET /policy` reports the limit and a
  drive's menu in the web UI shows it. A FUSE mount is not limited.
  Deleted files and earlier versions count toward the limit until the
  volume is pruned: from its Info card, or by the drive manager itself
  when a write is refused for room.
- **A volume has an Info card in the drive manager, and its retention
  can be changed there.** "Info" in a volume's three-dot menu shows
  its drive, when it was created, its encryption and its chunk size,
  and lets its retention be changed: how many versions are kept per
  file (`retention`) and per deleted file (`retention_on_delete`).
  Saving removes nothing. "Free up space" runs the engine's prune and
  content prune for the volume, which is what removes the versions
  and deleted files beyond retention and gives their room back; it
  asks once more first, because it cannot be undone. An encrypted volume's PIN can be changed from the card
  with the current PIN, and whoever is attached stays attached. A new
  volume's chunk size can be chosen in the New volume dialog, inside
  `policy.chunk_size_min` and `policy.chunk_size_max` (4 KiB to 16 MiB
  unless the host says otherwise); a volume made without choosing
  still gets 1 MiB. `policy.volume_settings` says who may change a
  volume's settings: `everyone` (the default), `admins` or `nobody`.
  The routes are `GET` and `PATCH /volumes/<id>/info`,
  `POST /volumes/<id>/prune` and `POST /volumes/<id>/pin`, and
  `POST /volumes` takes `chunk_size`. Each change is in the event
  history. An encrypted volume has to be attached by the browser that
  changes its retention or frees its space.
- **The drive manager keeps a history of events, with an Events
  page.** Signing in and out, adding and removing users, a changed
  password or admin role, and a drive or volume being created,
  imported, renamed, downloaded, attached, detached, mounted,
  unmounted or deleted are each recorded with the signed-in user's
  name, in the manager's own `drive-manager.db`. An event keeps the
  volume's and the drive's name as it was, so the history still reads
  after a rename or a delete. `GET /events` returns it newest first, a
  page at a time (`before`, `limit`), filtered by `kind`, `volume`,
  `drive` or `user`; the Events page in the web UI shows it with a
  kind and a volume filter, and a volume's menu opens that volume's
  own history. Every signed-in user may read it. Changes to single
  files are not recorded, and neither is anything done through a FUSE
  mount, WebDAV or S3. Repeated failed sign-ins are recorded once per
  pause and only for an account that exists, so someone who is not
  signed in cannot fill the history. It keeps the newest 100000
  events (`events.keep`, `ALOELITE_EVENTS_KEEP`). A new kind of event
  is one line in `manager/events.py` and one call where it happens.
- **The drive manager has users and sign-in, off until the host names
  an admin.** A settings file (`drive-manager.yaml` in the data
  directory, or `aloelite-web --config PATH`) or the `ALOELITE_ADMIN_*`
  environment variables name the admin and its password;
  `aloelite-web --hash-password` prints the hash to put there. With an
  admin configured, the web UI shows a sign-in pane and every JSON
  route answers `401 {"error": "sign in required"}` without a session,
  except the page, `/health` and the `/session` routes. The admin adds
  and removes users, sets passwords and grants the admin role on a
  Users page (`/users` routes); a user changes their own password
  with the current one. Every signed-in user may use every volume, and
  an encrypted volume still asks each browser for its PIN. A direct
  attach records the username as the engine mount's principal, and
  "Who is attached" lists it. Passwords are stored as scrypt hashes
  and sessions as hashes of a random token, in the manager's own
  `drive-manager.db`, never in a drive. Five failed sign-ins in a row
  pause that username for a minute. Sign-in on a non-loopback address
  without TLS is refused at start, as WebDAV already is. WebDAV and S3
  keep their own credentials. Without an admin nothing changes.
  `manager/config.py` declares every setting once, with its
  environment variable and whether it may later be changed at
  runtime.
- **A volume has a default retention policy, and a setting for what
  it keeps of a deleted entry. Schema era 4.** Retention was per entry
  only, so a volume of files nobody had configured kept every version
  of all of them. `set_default_retention(volume, keep)` gives entries
  with no policy of their own a keep-last-N default; an entry's own
  `set_retention` still wins, and with neither every version is kept,
  as before. `set_retention_on_delete(volume, keep)` decides what a
  prune leaves of an entry with no placement left: its last N
  versions, `0` for nothing (the node itself is then swept), `-1` for
  everything. Both are enforced only by pruning, and both are on
  `VolumeInfo`. On the command line they are `--retention KEEP` and
  `--retention-on-delete KEEP` (`KEEP` a count or `all`): with
  `aloelite volume create`, the new `aloelite volume set`, a new
  file's default volume, and on both `aloelite-fuse` daemons, which
  set them before mounting. `aloelite volumes` shows them. Opening a
  file migrates it to era 4 in place, and 0.4.x then refuses it.
- **`purge`: remove an entry and destroy it at once.** `remove` only
  detaches; what survives is the volume's business at the next prune.
  `purge(path)` takes what `remove` takes, refuses what it refuses,
  and leaves no node, version or xattr behind whatever the volume
  retains. `purge_by_id(node)` reaches an entry that is already
  deleted and so has no path. A hardlinked file only loses the one
  name, because it is still a file. On the command line it is
  `aloelite rm --purge`. Pool chunks go at the next `prune_content`,
  since a chunk may be shared.
- **`--prune-every SECONDS` on both `aloelite-fuse` daemons.** Retention
  acts only at a prune, and nothing pruned a mounted volume. With this
  flag the daemon sweeps its volume on a timer. The default is 0,
  which never prunes.
- **`--chunk-size SIZE` on `aloelite` and both `aloelite-fuse`
  daemons.** It sets the chunk size (CV-1) of a volume the command
  creates: `aloelite-fuse --create`, `aloelite volume create`, or the
  default volume of a new file. SIZE is bytes or a binary `K`/`M`
  count (`65536`, `64K`, `1M`); the default stays 1 MiB. Chunk size
  was always per volume, but only the library could choose it. A
  chunk is rewritten whole when any byte in it changes, so a smaller
  one suits files edited in place: PostgreSQL on a 64 KiB volume ran
  1.6x the transactions in a quarter of the space of the 1 MiB
  default (`doc/BENCHMARKS.md`). The flag is refused wherever no
  volume is created, and for an existing volume of another size.
- **`write_ranges`: many byte ranges in one atomic commit.** It lands a
  list of `{offset, data}` ranges as one transaction and one new content
  version, exactly as if `write_range` had been applied to each in
  order. It is in `mount-api.yaml`, both engines, the browser and
  plug-in surfaces, and the conformance suite; `write_range` is now its
  one-range case.
- **New crate: `aloelite-extism`, Aloelite as an Extism plug-in.**
  Seven exports -- `fs_open`, `fs_open_memory`, `fs_open_image`,
  `fs_snapshot`, `fs_call`, `fs_close`, `fs_operations` -- over
  MessagePack, dispatching the same `aloelite-api` table the browser
  does. A host in Go, Python, Ruby, PHP, Java, C# or anything else with
  an Extism SDK gets the Mount API without a binding written for its
  language, and gets it inside a sandbox that reaches exactly the paths
  the manifest names.

  The target is `wasm32-wasip1`, the fourth this workspace builds for,
  and it is Extism's constraint rather than a preference: its runtime
  instantiates core modules over wasmtime's preview-1 layer and cannot
  load a component, which is what `wasm32-wasip2` produces. Preview 1
  also supplies the clock and the CSPRNG the engine asks for, so
  nothing is threaded in as a host function. CI builds the plug-in and
  runs it under a real Extism host.
- **Two storage shapes, and the second grants the plug-in nothing.**
  The volume is a file on a path the manifest allows, or it is bytes:
  `fs_open_image` takes the whole database and `fs_snapshot` hands it
  back, so a host can keep a volume in S3, a key/value store, a
  Postgres column or a field it already encrypts. An instance in that
  shape is given no `allowed_paths` at all -- the sandbox is complete
  and the plug-in reads nothing it was not handed.

  It goes through the call boundary rather than through Extism host
  functions on purpose: host functions must be registered per language
  and are the roughest corner of several SDKs, while an argument and a
  return value are the one thing every SDK does well. The costs are the
  memory-image model's usual ones and belong to the host: the volume
  must fit in plug-in memory, and durability is per snapshot, so an
  unsnapshotted write is a lost write.
- **The wire is MessagePack, for the reason the browser's integers are
  `BigInt`.** JSON has no integer type distinct from a double and no
  binary type: bytes would travel base64'd, and a nanosecond timestamp
  -- around 2^60, where a double's spacing is 256 ns -- would come back
  rounded by any host that parses into a double. MessagePack has
  `int64` and `bin`, and the writer is `rmp-serde`'s `to_vec_named`,
  byte-identical to Python's `msgpack.packb(use_bin_type=True)`.

  Errors travel in the payload as `{error: {code, message}}` rather
  than through Extism's error channel, which carries only a string:
  the spec's error is a code, and a code glued to a message is not one.
  Every export succeeds at the Extism level, including the ones that
  failed, which a host has to be told.
- **`extism` is a frontend in the benchmark harness.** The
  `throughput`, `smallfile`, `random` and `append` suites report it
  beside `direct` on the same corpora with the same barrier, so the gap
  between those two rows is what the WebAssembly sandbox costs and
  nothing else. It drops out silently when the plug-in has not been
  built for `wasm32-wasip1` or the host SDK is absent, the same way
  `rust-fuse` does without `cargo build`.

  Two of its rows' properties are the shape rather than the run, and
  `doc/BENCHMARKS.md` says so where the numbers are: SQLite falls back
  from WAL to a rollback journal (WAL wants shared memory WASI cannot
  offer), and a cold read discards the whole plug-in instance, since
  its page cache lives in linear memory. That second one costs a
  re-mount, because an encrypted volume's key is connection state
  (ENC-3) -- one Argon2id, outside every timed region.
- **Two things a host must get right, both learned the hard way.**
  Plug-in memory must be at least 96 MiB: Argon2id at the format's
  pinned 64 MiB runs inside the sandbox once per `create_volume` and
  once per `mount`, and a 64 MiB cap fails as `oom`, which reads like a
  bug in the plug-in and is not one. And a mount row is durable, so an
  rw mount left behind by a closed instance meets the next one as
  `mount_conflict`. `rust/aloelite-extism/README.md` is the host
  author's page.
- **`Fs.openMemory(bytes)` and `fs.export()` in `aloelite-wasm`.** A
  page can now save a memory volume store and load one back:
  `openMemory` takes an optional `Uint8Array` holding a whole SQLite
  volume file, and `export` returns the file as it stands, from a
  memory or pool handle alike. The bytes are the same file
  `pool.export` and a native `aloelite` produce, so a volume moves
  between a page, OPFS and a native host unchanged. The image code
  the browser, the Extism plug-in and `aloelite_store::image` each
  carried is now `Db::open_image` and `Db::snapshot` in
  `aloelite-core`, once. (#8)
- **A file explorer a web page embeds with one import.**
  `rust/aloelite-wasm/explorer/aloelite-explorer.js` is a dependency-free
  ES module: `renderExplorer(elementId, handle, opts)` draws a
  browsable tree over an `Fs` or a Worker running `serve`, with
  breadcrumbs, text, image and hex previews, and download. With
  `editable: true` it adds upload, new folder and file, rename, delete
  and in-place text editing. It speaks only Mount API operations, so
  it needs nothing from the engine that a page does not already have;
  `workerCall(worker)` is the page side of `serve`'s protocol, and
  `demo.html` beside it runs both an in-memory and an OPFS volume.
- **Install scripts for the native binaries: `install.sh` and
  `install.ps1`.** One line installs the Rust CLI, and on Linux the
  FUSE daemon beside it: `curl -fsSL .../start.sh | sh`, or
  `irm .../start.ps1 | iex` on Windows. They are ports of
  diluvium-drt's, so the commands are the same across Aloecraft
  tools -- `install`, `get`, `list`, `list-all`, `check`, `use`,
  `remove` -- and releases are kept side by side under
  `share/aloelite/versions/`, with `bin/aloelite` pointing at the one
  in use. Every download is checked against the release's
  `SHA256SUMS.txt`, from the mirror first and GitHub Releases second;
  a mismatch refuses and changes nothing.

  Every release, dev builds included, ships each script eight times
  -- `start`, `install`, `get` and `help`, each also as
  `*-aloelite` -- stamped with the release and the mode, because a
  script piped to a shell cannot see the URL it came from. `start`
  installs the latest stable release, the others the release they
  shipped with. Releases before 0.5.0 install too, from their
  per-triple tarballs, so `latest` works while 0.4.0 is latest.
- **A drive can be mounted on the host as one directory.** "Mount
  the drive" in a drive's three-dot menu, or `POST
  /filesystems/<id>/mount`, makes a directory under the mount
  directory, named after the drive (or `name`), and mounts each of the
  drive's volumes under it as a subdirectory:
  `/mnt/aloelite/<drive>/<volume>` on the host. The directory is not a
  FUSE session. Each volume is a FUSE mount of its own, in its own
  process, so a crash in one stays in that volume. An encrypted volume
  is mounted when its PIN is in `pins`, or afterwards from its own
  "FUSE mount…" (`POST /volumes/<id>/mount`), which mounts a volume of
  a mounted drive under the drive's directory and nowhere else.
  "Unmount the drive" (`DELETE /filesystems/<id>/mount`) unmounts the
  volumes under the directory and removes it. The rail shows where a
  mounted drive is and where each of its volumes is (`mount` and
  `host_path` in `GET /filesystems`), and the history records
  `drive.mounted` and `drive.unmounted`.

  A drive's mount ends with the drive manager and is not restored at
  the next start. When none of a drive's volumes can be mounted, on a
  host without FUSE for one, the drive is not mounted and the request
  says why. A volume that browsers or WebDAV clients have attached is
  detached from them before it is mounted, by a drive's mount and by
  a volume's own, because a volume has one frontend at a time.
- **WebDAV is turned on and off for a drive and for a volume.**
  On a drive manager that serves WebDAV (`--webdav`), a drive's
  three-dot menu has "Turn on WebDAV" and "Turn off WebDAV", and a
  volume's Info card has a WebDAV section: "Same as the drive", "On"
  or "Off", and the volume's address with a Copy button. A volume's
  own setting wins, then its drive's, and with neither set the volume
  is not served. A volume that is not served answers `404` on `/dav`,
  by id and by name, and its name no longer makes another volume's
  ambiguous. Over the API the settings are `PUT
  /filesystems/<id>/webdav` and `PUT /volumes/<id>/webdav` with
  `{"enabled": true | false | null}`, `GET /filesystems` reports
  `webdav` for each drive and volume, `policy.webdav`
  (`ALOELITE_POLICY_WEBDAV`) says who may change them, and the history
  records `drive.webdav_changed` and `volume.webdav_changed`.

  A volume mounted on the host is not served over WebDAV while it is
  mounted: `/dav` answers `409`, and the Info card says "Not served
  while mounted on the host". Whether the host serves WebDAV at all is
  still decided when the drive manager starts.

  While sign-in is on, the WebDAV section of an unencrypted volume
  names what a client signs in with: "Sign-in: Drive manager user".
  An encrypted volume's says "Password: The volume's PIN", as before,
  and with sign-in off an unencrypted volume has neither row.
  ([#50](https://github.com/Aloecraft-org/aloelite/issues/50), in
  part)
- **A volume's Info card shows what the S3 frontend does for it.**
  On a drive manager that serves S3 (`ALOELITE_S3=1`), the card has
  an S3 section: the volume's bucket, the endpoint with a Copy
  button, how a client addresses it, whether the volume is served
  and why not, and what the frontend did for it since the drive
  manager started: the last write, writes and reads with their
  sizes, and errors with the last one's code. The last write is how
  recently a replica shipped. Nothing about S3 is set in the web UI.
  `GET /s3` returns the same for every volume, with what multipart
  uploads hold in memory. The counts are kept in memory and begin
  again when the drive manager restarts.
- **The rail shows a volume another program has mounted.** A volume
  that a FUSE daemon run beside the drive manager holds, the Rust
  `aloelite-fuse` for one, has the "in use" badge, with "In use by
  another program" as its tooltip. `GET /volumes` and `GET
  /filesystems` count such mounts for each volume as `other_mounts`:
  the engine mounts whose lease has not run out and whose holder is
  not provably gone. The web UI still attaches such a volume, because
  the engine lets mounts overlap; the engine refuses a host mount
  over one.
- **The web UI offers a host mount only where the host can make
  one.** `GET /policy` reports `host_mount`: whether the host has
  FUSE, and what it lacks when it does not. Where it does not, "Mount
  the drive" and "FUSE mount…" are not in the menus. The mount routes
  answer `503` with the same reason, as before.

### Changed

- **`--webdav` by itself no longer serves every volume.** A drive
  manager started with `--webdav` (or `ALOELITE_WEBDAV=1`) served
  every volume on `/dav`. It now serves the volumes WebDAV is turned
  on for, by their own setting or their drive's, and none until then.
  After an upgrade a WebDAV client finds no volume (`404`) until
  WebDAV is turned on for the drive (its menu in the web UI, or `PUT
  /filesystems/<id>/webdav`) or for the volume (its Info card, or
  `PUT /volumes/<id>/webdav`). The setting is kept across restarts.
- **aloelite has a new logo**, in the new Aloecraft family: a large
  open folder on the Aloecraft blue disc and leaf, with the green
  Aloecraft drop on its front. It replaces the old logo and favicon in `doc/`, and
  the Drive Manager now has a favicon, a home-screen icon, and the
  logo as its sidebar brand. Its page calls itself Aloelite beside the
  logo and on the sign-in pane, where it said "Drive Manager".
- **The Drive Manager is laid out with AdminLTE 4.** Its header
  replaces the top bar and its sidebar is the rail; on a phone the
  rail is AdminLTE's drawer, which Escape or a tap beside it closes.
  The file list, the users and events tables and the sign-in and PIN
  panes are AdminLTE cards.
  AdminLTE 4.10.0 is vendored like every other asset, and its
  stylesheet (Bootstrap 5.3.8 with AdminLTE's layout) replaces
  `bootstrap.min.css`. The page's older text is labels and values
  now, like the Info card ("No drives", "No volume open", "Empty
  folder", "Drive limit: 1.0 MB"). No route changed.
- **The manager's file explorer is the page, not a modal.** Volumes
  sit in a left rail, grouped under the drive they live in, and the
  open folder fills the page. The page calls an aloelite file a
  drive; the routes still say `filesystems`. On a phone the rail is a
  drawer. The New volume dialog always offers the drive to add to,
  and starts on the drive being looked at. The folder is in the URL
  (`/#/v/<volume id>/<path>`), so reload, back and forward, and
  bookmarks land where you were. One "+ New" menu holds upload, new
  folder, new text file, new sketch, new volume and import.
  An encrypted volume asks for its PIN where its files will be,
  instead of in a modal. Entries can be selected, by checkbox or by
  clicking a row, and a selection can be downloaded, moved or deleted
  together; one selected entry opens a details column. A grid view
  shows image thumbnails. Dropping files anywhere on the page
  uploads them to the open folder. No route changed. The page also
  ran its start-up twice on every load, which is fixed.
- **The manager's page is the Drive Manager, served at `/`.**
  `/admin` redirects there, so bookmarks keep working. The page says
  attach and detach for a browser's connection to a volume and keeps
  "mount" for a FUSE path on the host; the API's error sentences say
  attach too ("attach required", was "unlock required"). A volume
  another browser has attached shows "in use", with a tooltip that
  explains it. The top bar's filter is a utility bar: a mode button
  switches it between filtering the open folder and a paste bin,
  where Enter saves the text as a file in the volume's `/pastes`
  folder. `manager/ui-spec.yaml` starts the web UI's spec, and
  `manager/test_ui_spec.py` holds the page to it.
- **Downloads answer byte ranges.**
  `GET /volumes/<id>/files/download` serves one byte range per
  request (`206` with `Content-Range`), answers `416` for a range
  outside the file, and sends `Accept-Ranges` and a strong `ETag`
  built from the entry's committed version. `If-Range` is checked
  against it, so a resumed download starts over when the file has
  changed instead of splicing two versions together. A request for
  several ranges gets the whole file. `curl -C -` resumes. The
  Drive Manager plays audio and video straight from the route and
  seeks without first loading the file into memory; on an encrypted
  volume the player rides the session cookie, and falls back to
  loading the file whole when that cookie is gone. The WebDAV
  frontend and this route now share one range and validator
  implementation (`manager/httprange.py`).
- **A version records only the chunks it changes. Schema era 5.**
  Every commit used to write a manifest row for every chunk of the
  file, changed or not, so the cost of a small write grew with the
  size of the file it landed in: an 8 KiB write into a 64 MiB file
  with 64 KiB chunks took 32 ms, almost all of it copying a thousand
  rows that said nothing new. A version now writes rows for the
  positions it changes and takes the rest from the version beneath it
  (CV-4r1). The same write takes about 1 ms, and no longer depends on
  the size of the file or on how small the chunks are. PostgreSQL's
  TPC-B on a mount with 64 KiB chunks went from 194 to 574
  transactions a second, and with 16 KiB chunks from 64 to 835
  (`doc/BENCHMARKS.md`). `append`,
  `write_range`, `write_ranges`, `truncate` and append-mode streams
  all write deltas; `write_all`, a truncate-mode stream and `copy`
  write every position, as they must. A new `content_commit` table
  records each committed version's size and chunk count. A stream's
  chunks are staged at a number far above any commit until its close,
  so chunks left by a writer that died can never be picked up by a
  later version. `prune_content` drops the rows no retained version
  still reads and leaves the rest where they are;
  `versions_pruned` counts those rows, as it did. Nothing changes in
  the Mount API. Opening a file migrates it to era 5 in place:
  existing manifests are read as they stand, and a build that only
  knows era 4 then refuses the file.
- **A prune now trims the history of deleted entries.** A volume's
  `retention_on_delete` defaults to 1, on volumes that already exist
  too. So the first `prune_content` after upgrading keeps the last
  committed version of every removed entry and drops the versions
  beneath it; before, a removed entry kept whatever its own policy
  said, which by default was everything. Set `--retention-on-delete
  all` before pruning to keep the old behaviour. Entries that are
  still placed are unaffected.
- **A flush or fsync on a mount commits one version, not one per dirty
  range.** Both FUSE daemons now hand every dirty extent of a file to a
  single `write_ranges`. Before, each extent was its own `write_range`:
  its own transaction, durable commit, rebuilt chunk and version, so a
  database checkpoint of 1,600 scattered pages took 1,600 commits and
  left 1,600 versions. A refused flush now also leaves every dirty byte
  buffered instead of committing some of them.
- **Release artifacts carry no version, and the checksum manifest is
  `SHA256SUMS.txt`.** Both from `doc/ALIGNMENT.md`, the Aloecraft-wide
  standard this repository is moving to. The mirror materialises
  `latest/` as a symlink to the tag directory, so a versioned filename
  means no download URL that stays put, and the mirror looks for the
  manifest by name -- that missing extension was the only reason
  aloelite's mirror was switched off.

  Names follow a fixed platform vocabulary rather than Rust triples:
  `aloelite-0.4.0-x86_64-unknown-linux-gnu.tar.gz` becomes
  `aloelite_linux_x86_64_gnu`, a bare binary. The arch token is
  `arm64` on every platform, Linux included -- the vocabulary is ours
  rather than the toolchain's, which is the whole reason for not using
  triples. Each platform ships its binaries separately -- the CLI, and
  `aloelite_fuse_*` where the daemon builds -- plus one
  `aloelite_complete_<platform>` archive carrying everything built for
  it and `BUILDINFO.txt`. `complete` is a reserved component name, so
  it sits in the second field rather than trailing as a profile. The
  wasm leaves are `aloelite_wasi.wasm` and `aloelite_web.tar.gz`. The
  wheel and sdist keep their versioned names, which PyPI mandates.

  Nothing published is renamed, and 0.4.0 is not an exception even
  though it shipped after this: a tag push runs the workflow file as
  it exists AT THAT TAG, and `v0.4.0` is `386c016`, which predates
  this. So 0.4.0's eleven assets are the old scheme -- versioned names,
  Rust triples, `SHA256SUMS` with no extension, no `BUILDINFO.txt`.
  Re-running it through this pipeline is not available either: the
  shared engine reads `.technoproj`'s `TECHNO_CHANGELOG` block, and
  that tree has none, so `release-check` refuses before it starts.

  `ALIGNMENT.md` §11 asks for exactly this -- 0.4.0 under the old
  spelling so that it ships at all, and 0.5.0 the first release under
  the new scheme, because one conforming release beats a half-migrated
  one. Two consequences follow and are worth knowing rather than
  discovering. The mirror carries 0.4.0 **self-attested** rather than
  verified, because the manifest it looks for by name is not there
  (§6); it is not refused. And `latest/aloelite_linux_x86_64_gnu` does
  not resolve while 0.4.0 is the latest release, because no file of
  that name exists in it -- the stable download URL that §4 is for
  begins working at 0.5.0.
- **The release tooling is `technoproj`, not a copy of it.**
  `script/changelog.py` -- 576 lines here, and 423 and 484 in two
  sibling repositories, one tool copied twice and then drifted -- is
  gone. What replaces it is
  [Aloecraft-org/technoproj](https://github.com/Aloecraft-org/technoproj),
  installed in CI and pinned to a commit.

  The divergence between the three copies turned out to be a schema and
  a fact table rather than logic, so what is aloelite's now lives in
  `.technoproj`'s `TECHNO_CHANGELOG` block -- the project name, the
  `schema era` fact, the keys an entry must carry, the candidate and
  planned sections, and a stamp for `rust/Cargo.toml`. The acceptance
  bar was byte-for-byte reproduction of the committed `CHANGELOG.md`,
  and it holds: the whole diff is the one intended line, the preamble
  naming `technoproj-changelog generate` instead of the old path.

  `script/version.mk` is still a copy, because `make` must read it with
  no network and no virtualenv -- but `technoproj sync` places it and
  `technoproj check` now runs in CI, so it is a copy that is checked
  rather than one that is trusted. That is the whole difference between
  this and the three forks it replaces.
- **The mirror reads `changelog.json`, and this tree commits it.**
  `emit_json: true`. A mirror can source a project from GitHub's
  release list or from its changelog, and aloelite's is the changelog
  now: the mirror host runs a stdlib-only Python with no build step,
  so it reads the JSON rather than parsing Markdown or asking an API.
  Each entry carries its rendered notes, so the mirror needs no
  renderer of its own. `technoproj-changelog check` runs in CI and is
  what stops the committed copy going stale.

  Which tags it carries is a per-entry `mirror: true`, not every
  release: the 0.3.x tags published to PyPI and cut no GitHub release
  at all, so there is nothing under them to mirror. 0.4.0 is the first
  and so far only entry marked, and `latest_requires` now names
  `mirror` alongside `stable`, so the newest release cannot claim
  `latest` without the question having been answered.
- **The wheel that ships is now the wheel that was tested.**
  `ALIGNMENT.md` §9 grew a third gate, and it is the one no other gate
  in this repository could have covered: CI installs this package with
  `pip install -e .`, which resolves it out of the source tree, so a
  packaging mistake is invisible to a green suite. The `python` job
  now installs the wheel it just built into a clean virtualenv and
  imports `aloelite.cli`, `manager.engine` and `manager.ui` through it,
  then runs the console entry point.

  The subpackages are the whole of it. aloeschema published five wheels
  with `aloeschema.data` simply absent -- `packages.find`'s `include`
  named the parent and setuptools does not imply children -- while its
  suite passed throughout. This tree is not carrying that bug: its
  globs are `["aloelite*", "manager*"]`, confirmed against the
  published 0.4.0 wheel pulled from PyPI rather than a local build. The
  gate is what keeps it true unattended, and it was run in both
  directions before being trusted -- the real wheel passes, one built
  with the globs removed is rejected with `ModuleNotFoundError: No
  module named 'manager.engine'`. A gate only ever seen to pass is not
  yet a gate.
- **`publish.yml` must never be renamed, and now says so.** PyPI's
  trusted publisher is a tuple of owner, repository, workflow FILENAME
  and environment, so a rename revokes the grant -- and because a tag's
  OIDC claim resolves from the commit the tag points at, renaming the
  file back cannot rescue a tag that already exists. aloeschema lost
  `0.3.0` to exactly this and cut `0.3.1` only to carry the rename.
  Nothing in a tree otherwise says that filename is load-bearing, which
  is why the warning belongs at the top of the file rather than in a
  document.
- **The one invariant that does not generalise moved to
  `script/checks.py`.** The engine calls it if it exists. For aloelite
  it is `SCHEMA_ERA` in `aloelite/db.py` against the era the newest
  entry claims -- the field that decides whether a volume someone
  already has still opens, and the reason `ALIGNMENT.md` insists
  compatibility is checked by name rather than by reading digits out of
  a version.
- **A `-dev.<n>` tag can never reach PyPI.** `publish.yml` now ignores
  `v*-dev.*`. Nothing cuts a dev tag yet, and that is the point:
  `0.5.0-dev.7` normalises to the perfectly valid PEP 440 version
  `0.5.0.dev7` and would have uploaded without complaint, and a PyPI
  upload can be yanked but never replaced or reused. Pruning works on
  GitHub releases and does not work there, so the exclusion has to land
  before the first dev tag rather than after.
- **Every merge to `main` cuts a dev build.** `"dev_builds": true` in
  `.technoproj` puts `release.yml` on technoproj's merge path: the
  shared preflight allocates the next `-dev.<n>` and the publish leg
  creates the tag only after every build job has passed. A failed
  build therefore leaves no tag, and a re-run or the next merge takes
  the same number; a merge whose commit already carries the newest dev
  tag cuts nothing. The number is allocated from the tags that exist
  rather than from a counter in the tree, so a build needs no commit
  and two branches cannot collide on one; `make dev-tag` prints what it
  would take. Old dev *releases* are pruned and their *tags* are kept,
  which is what makes a number name exactly one build forever.
  `release.yml` rehearses on a pull request that changes it rather
  than on a branch push.
- **`nightly.yml` releases `main`'s HEAD as a dev build every night**
  at 06:00 UTC, and on dispatch from any branch. It dispatches
  `release.yml` with the next number and pushes no tag, so it takes
  the same tag-after-build path as a merge. It skips when the newest
  dev tag already names HEAD, or while a Release run for `main` is
  still going; every dev build shares one concurrency group, so two
  never allocate the same number.
- **A dev tag takes a different route through `release.yml`.** It has
  no `CHANGELOG.yaml` entry and never will -- it names a commit, not a
  release -- so `release-check` would refuse it and `render md --tag`
  would find nothing to render. Instead the version comes from the
  tag, it is checked against the newest entry's `X.Y.Z`, `prerelease`
  is always true, and the body is a generated note that it is not a
  release.

  `ALIGNMENT.md` §7's "the suffix decides the rigor" is the rest of it.
  A dev tag builds one platform and skips cross-compilation and both
  wasm leaves, the image is amd64 only, and `CI/CD` no longer runs on
  `v*-dev.*` at all -- which is what `release.yml`'s gate exemption
  already assumed. The platform matrix moved out of `strategy.matrix`
  and into a `plan` job as data so that "one platform" is a slice
  rather than a second list; every row is byte-identical to the one it
  replaces.

  The one that would have been quietly wrong: a dev build is the single
  case where the tag is more authoritative than the tree, because the
  tree cannot know which commit was cut. `plan` derives the PEP 440
  spelling from the tag (`v0.5.0-dev.1` -> `0.5.0.dev1`) and the
  `python` job stamps it into `pyproject.toml` before building.
  Without it the wheel would have been named
  `aloelite-0.5.0-py3-none-any.whl` and claimed to be the release it
  is not.
- **`BUILDINFO.txt` ships with every release**, and travels inside each
  `complete` archive so someone who unpacked one can still read what
  they have. It carries what `.technoproj` cannot -- committing the
  file would change the commit it claims -- and what a filename must
  not: tag, version, commit, branch, build time, and `api_version`,
  the schema era this build writes.

  That last one is the point of the file rather than a detail. It is
  the fact a consumer has to check, because it decides whether an
  existing volume opens, and `ALIGNMENT.md` is explicit that
  compatibility is verified by named field and never by reading digits
  out of a version. The `branch` line is derived from which remote
  branch contains the commit, since a tag push carries no branch at
  all -- and it takes the DEFAULT branch among the candidates rather
  than the first one listed, which is `ALIGNMENT.md` revision 5's
  first finding and is a real difference here: a released commit sits
  on `main` and on the branch it was developed on, `git branch -r`
  lists them alphabetically, and `3b8c9e5` in this repository resolves
  to a `claude/...` branch under a bare `head -1`.
- **`release.yml` is technoproj's shared pipeline, not a copy of it.**
  Its first and last jobs now call technoproj's
  `release-preflight.yml` and `release-publish.yml`, pinned at
  `v0.3.1`, and everything between them -- the platform matrix, the
  wasm leaves, the image, the test gate -- is unchanged. Which tag,
  which commit, whether a run publishes, the changelog gate, the
  notes, `BUILDINFO.txt`, `SHA256SUMS.txt` and the release itself are
  what every Aloecraft repository was writing separately in shell, and
  now is not.

  Two behaviours change. **A release is cut, not pushed:**
  `technoproj release cut --tag vX.Y.Z` dispatches the workflow, which
  creates the tag itself, and the dispatch takes a `tag` input beside
  `ref` and `publish`. An existing tag is a re-run, updated in place,
  unless it names a different commit. And **PyPI is handed the tag**:
  a tag made by `GITHUB_TOKEN` starts no workflow run, so `publish.yml`
  now runs only on the dispatch the publish leg sends it, and no longer
  on a tag push, which would otherwise upload a hand-pushed tag twice.

  The shared leg hands `publish.yml` every tag it releases, dev builds
  included, so `publish.yml` refuses `v*-dev.*` itself now that a
  trigger filter no longer can -- a dev tag names a tree that still
  says `0.5.0`, and building it there would upload a final. It skips
  rather than fails. technoproj 0.3.1 also stops handing dev tags over,
  so this is the second lock, not the only one.

  Moving here found three bugs in technoproj's shared workflows, fixed
  in its 0.3.1 and the reason for that pin: a rehearsal with no tag
  failed in preflight, dev tags were handed to the registry workflow,
  and `BUILDINFO.txt`'s `branch` line had gone back to the first branch
  listed rather than the default one.
- **Releasing gates on the tests.** `release.yml`'s builds ran in
  parallel with `main.yml`'s matrix on the same commit -- two
  independent workflow runs with nothing connecting them -- so pushing
  a tag published whether or not the tests passed, and you found out
  afterwards. A `gate` job is now that connection: it waits for a
  successful `main.yml` run on the same SHA, and the two jobs that
  publish anything (`image`, which pushes to GHCR itself, and
  `publish`) wait for it.

  The build matrix does not, so the gate costs no wall clock on the
  slow half -- and usually none at all, since a commit is pushed to
  main and tested before it is tagged, which means a green run on that
  SHA already exists. A dry run no-ops it and a `-dev.<n>` build is
  exempt, which is what that suffix is for.
- **`.technoproj` says `pre` where it said `build`.** `null` for a
  release, `{"kind": "rc", "n": 1}` for a candidate. The old field
  meant three different things in three repositories and was typed two
  ways; this one has a single meaning and a defined spelling in each
  ecosystem.

  `script/version.mk` derives all three from it -- `0.5.0rc1` for
  PyPI, `0.5.0-rc.1` for Cargo, `v0.5.0-rc.1` for the tag -- so there
  is no second definition of any of them, and `make echo` prints what
  you are about to stamp. `make pre_set KIND=rc N=1`, `make pre_bump`
  and `make pre_clear` replace `make inc_build`. The Makefile's own
  second jq expression for the image tag is gone with it.

  `changelog.py consistency` now holds `pre` against `pyproject.toml`,
  so the field cannot drift from what it describes, and candidate tags
  resolve under both `vX.Y.Z-rc.N` and the legacy `vX.Y.ZrcN` -- new
  candidates use the first, already-pushed tags keep working.

  The **tag body** is the canonical spelling: it is what
  `CHANGELOG.yaml` and `rust/Cargo.toml` hold, and PEP 440 is derived
  from it for `pyproject.toml` and PyPI alone. `semver_to_pep440` is
  that derivation and round-trips against `pep440_to_semver` for all
  five kinds. `version.mk`'s `_sync_version` target is gone rather than
  fixed: it wrote `.package.version`, a Cargo path, so in this
  repository it would have added a bogus `[package]` table and left
  `[project].version` stale. What replaces it is the check that already
  exists -- stamping is a human edit a gate catches, not a target that
  rewrites a manifest.
- **New crate: `aloelite-api`, the Mount API dispatched by name.** It
  holds `OPS` (the spec's operations and their parameter names, as
  data), the coercions that turn named arguments into the engine's
  types, and `Handle` -- the engine plus its open streaming
  descriptors, with `call(op, args)` over both. Like `aloelite-core`
  it performs no I/O, names no platform and carries no `cfg`, so it
  compiles for native, `wasm32-wasip2` and `wasm32-unknown-unknown`
  alike; CI checks all three.

  A frontend supplies two traits over its own value type -- `Value`
  for an argument (six questions, each answered `Option`) and
  `Surface` for the pair of value types -- and gets every operation.
  It cannot get half of them, and two frontends cannot disagree about
  what `create_volume` takes.
- **`aloelite-wasm` is now only the browser's half of that.** The
  `Fs` class, the `postMessage` server and the OPFS pool are
  unchanged; what left is the 600 lines of dispatch and the 300 of
  argument reading. What stayed is what is genuinely about
  JavaScript: `JsSurface` (records as objects, every integer a
  `BigInt`, bytes as `Uint8Array`), `JsArg` (a `Number` or a `BigInt`
  is an integer; a `Uint8Array`, `ArrayBuffer` or string is bytes;
  `undefined` is absent and `null` is present-and-empty), and the
  `Error` with a `code` that a failure throws.

  The ES module's surface is identical, down to the error messages:
  the strings that named JavaScript's own vocabulary ("a safe Number
  or a BigInt") are associated constants on the trait, so they follow
  the frontend rather than the dispatch.
- **Exports are prefixed `fs_`, because a wasm export is a symbol.** An
  export named `open` collides with wasi-libc's and the linker refuses
  the module, which is the harmless case. An export named `close` wins
  instead: the linker never pulls libc's, SQLite reaches the platform
  through a table of function pointers, and the first directory sync
  calls `osClose(fd)` through a function that takes no arguments. What
  that produces is `wasm trap: indirect call type mismatch`, four
  frames inside SQLite, nowhere near the export that caused it.

  Nothing on the plug-in's own side of the ABI could have found this,
  which is why `aloelite-extism/harness/` exists and why CI runs it: a
  small Extism host that loads the built `.wasm` and drives a real
  workload through it. It is a separate workspace, since the host SDK
  brings wasmtime and `cargo test` on the engine should not have to
  build a WebAssembly runtime.
- **The projection test moved with the table it guards.** It holds
  `OPS` against `mount-api.yaml` in both directions -- every declared
  operation dispatched with exactly the spec's parameter names, and
  nothing dispatched the spec does not declare -- and now does it for
  every frontend at once rather than for the browser's copy. It still
  runs in headless Firefox as well as natively; the browser surface
  keeps its own test for the three error codes (`busy`, `opfs`, `io`)
  that are its alone.
- **A mount is `active` once `mount` returns.** The row was left in
  `new`, the spec's "under construction" state, for its whole life:
  nothing ever moved it on, in either engine. `mount` now sets
  `active` in the same transaction that creates the row, so `new` is
  never visible to another reader and a failed mount leaves no row at
  all. `new` and `active` both count as valid, so nothing that checks
  validity changes; a host that filtered `list_mounts` on `new` should
  look at `active`. (#8)
- **wasm-bindgen 0.2.127.** ego-platform's move to it is now the
  commit this workspace pins, and `.devcontainer/Dockerfile`'s
  `WASM_BINDGEN_VERSION` follows. 0.2.127 is what drt-web requires, so
  aloelite can be linked into it as a library rather than loaded as a
  separate module. The browser suite passes unchanged on it. (#8)

### Fixed

- **A FUSE mount on a host without FUSE answers 503.** `POST
  /volumes/<id>/mount` without `"mode": "direct"`, on a host with no
  `/dev/fuse`, `fusermount3` or `pyfuse3`, answered a bare HTML 500:
  the mount failed, and its rollback's call to `fusermount3` failed
  over it. Both mount routes now answer the 503 the API promises,
  with a JSON error that says what is missing, before anything is
  made on the host, and a rollback no longer needs `fusermount3`.
  ([#20](https://github.com/Aloecraft-org/aloelite/issues/20))
- **A WebDAV request no longer makes the drive manager forget a host
  mount.** A request on `/dav` for a volume mounted on the host (FUSE)
  was answered from a second, direct attachment, and rewrote the
  volume's record as attached, with no mountpoint, while the FUSE
  mount went on serving. Such a request is now refused with `409` and
  the record is left as it is.
- **An S3 request no longer makes the drive manager forget a host
  mount.** The S3 frontend did the same for a bucket whose volume was
  mounted on the host: it opened a direct attachment beside the mount
  and rewrote the volume's record as attached, after which the web UI
  could not unmount it. Such a request is now refused with `409
  InvalidBucketState`, and the Info card's S3 section says "Not
  served: Mounted on the host".
- **A drive manager that was killed no longer holds its volumes.**
  An attachment is an engine mount with no lease, so a drive manager
  that was killed (`SIGKILL`, or the kernel's out-of-memory killer)
  left its mounts valid for ever, and a FUSE daemon was then refused
  the volume: "an rw mount already covers this subtree". The drive
  manager now records itself as the holder of each mount it makes,
  as the FUSE daemons do, and the next attach of the volume, or the
  next FUSE daemon to mount it, retires the mounts whose holder is
  gone. A mount left behind by a drive manager older than this one
  names no holder, so nothing retires it; `aloelite -f <file> mounts`
  lists it.
- **A FUSE mount name stays inside the mount directory.** `POST
  /volumes/<id>/mount` took `mount_name` as a path, so `"../x"` made
  the drive manager create a directory outside its mount directory,
  open it to everyone and mount the volume over it. A mount name is
  now one directory name and anything else answers 400; a persisted
  mount with such a name is refused at start and logged.
- **A volume mounted on the host is not attached or mounted a second
  time.** A volume has one frontend, but `POST /volumes/<id>/mount`
  took a browser's attach, or a FUSE mount under another name, for a
  volume that was already FUSE-mounted. The volume's record then
  forgot the first mount, and nothing could unmount it until the drive
  manager stopped. Both now answer 409. The other way round, a FUSE
  mount of a volume that browsers are attached to ends their sessions
  once it is up, since every client then reads the volume through the
  mount.
- **`install.sh dev` and `install.ps1 dev` take the newest dev
  build.** They took the first dev build in the index, which need not
  list them in order: the mirror's put `dev.12` above `dev.9` above
  `dev.11`. They now take the highest number.
- **The Drive Manager can FUSE-mount more than one volume.** pyfuse3
  keeps one FUSE session per process, and the manager ran every mount
  as a thread of its own process, so a second mount took over the
  first one's session: the first mount stopped answering and the
  whole manager, API included, froze. Each mount now runs in a child
  process of its own (`manager/engine/mount_child.py`), so a crash in
  one volume also stays in that volume. A child gets its PIN on stdin,
  not in its command line, and unmounts and exits when the manager
  dies, however it dies. A child that dies on its own is logged and
  its dead mount detached; the volume then reads mounted but not
  ready until it is unmounted.
- **Two processes writing one file wait for each other.** Every
  engine transaction began deferred, as a reader, and became a writer
  at its first write. SQLite refuses that upgrade at once when another
  connection has committed since, without waiting `busy_timeout`, so
  two daemons writing different volumes of one file failed writes
  ("database is locked", EIO through FUSE). Both engines now begin
  every transaction with BEGIN IMMEDIATE: it takes the write lock at
  the start, where it can wait.
- **Two first opens of a new file do not race.** The schema install
  ran statement by statement, so a second process opening the same
  new file saw half of it and failed ("no such table: edge"). Both
  engines now gate, migrate, install and stamp under one write lock,
  reading the era again once the lock is held. `schema.sql` no longer
  holds a BEGIN and COMMIT of its own, since the engines run all of
  it in one transaction.
- **"Delete volume" in the drive manager deletes the volume.** In a
  drive that held other volumes it removed only the drive manager's
  record: the files stayed in the drive's file, counted toward the
  drive's size limit and could not be reached from the page, and
  creating a volume of that name again answered 500. It now calls
  `delete_volume`, so the room and the name are free again. It
  forces the delete, having detached every client first, because a
  mount a crashed session left behind has no lease and would
  otherwise make the volume impossible to delete from the page.
  `POST /volumes` answers 409 with a reason when the drive's file
  already holds a volume of that name that the drive manager has no
  record of. Volumes an earlier "Delete volume" left in a drive are
  still there; nothing removes them yet.
- **A write that fails for a full disk says so.** SQLite ends the
  transaction itself when it cannot grow the file, and the Python
  engine then issued a ROLLBACK with nothing to end, so the caller
  saw "cannot rollback - no transaction is active" in place of
  "database or disk is full". The engine now rolls back only a
  transaction that is still open.
- **A new file whose upload fails is not left behind empty.** The
  engine keeps a file's previous content when a write to it fails,
  and for a file that did not exist that was the empty entry made to
  write into. The web UI's upload, a WebDAV PUT and an S3 PUT now
  remove it again, so a failed transfer of a new file leaves no file.
- **S3 `HeadObject` reports the object's size.** It answered
  `Content-Length: 0` for every object, because the header set on a
  HEAD's empty body was recomputed from that body. A client that
  checks an upload by its size saw an empty object. The WebDAV
  frontend already restamped the header; the S3 frontend now does.
- **The web UI's New volume dialog opens every time.** It followed a
  flag that nothing set back, so after its first use in a page load
  "New volume" and a drive's "Add a volume" did nothing until the
  page was reloaded.
- **A volume file written in WAL mode opens as a memory image.** A
  native writer leaves header bytes 18-19 at 2 (WAL), and SQLite will
  not read such an image in memory, where there is no `-wal` to
  consult. `Db::open_image` rewrites them to rollback-journal mode
  first, which is exact for an exported or checkpointed file. This
  reaches the browser's `Fs.openMemory(bytes)`, the plug-in's
  `fs_open_image` and `aloelite_store::image::Image`. (#8)
- **A file SQLite cannot read is no longer reported as "host sqlite
  too old".** The open-time capability probe turned every failure
  into that message, the WAL image above included. Only a missing
  function or a NULL answer means too old now; anything else comes
  back as the `sqlite` error it is.
- **A file being extended on a mount keeps its size when it is opened
  again by path.** Both FUSE daemons answered LOOKUP with the committed
  size only, ignoring writes still buffered on an open handle. The
  kernel adopts the size in a lookup reply, so once the 1 s entry
  timeout had passed, opening the file by path shrank the kernel's view
  of it and a new reader stopped at the committed end. PostgreSQL 18's
  initdb copies template files this way and lost every block after the
  first. Every reply that carries attributes now reports the same size
  GETATTR does. (#14)
- **A node made through a mount is owned by whoever made it.** Both
  FUSE daemons recorded nothing on create, so every node reported the
  daemon's own uid. The Python daemon mounts with
  `default_permissions`, so a root daemon serving another user with
  `--allow-other` locked that user out of the directories it had just
  made, and `initdb` failed. Both daemons now record the caller's uid
  and gid, the group of a setgid parent (a new directory inherits the
  bit), and the mode asked for, less the umask. `create_container`,
  `create_entry` and `create_special` take optional `uid`, `gid` and
  `mode`, set in the same transaction as the create. The Rust daemon
  now also mounts with `default_permissions`, so the kernel enforces
  the modes both daemons report. Without it, `--allow-other` let any
  user read, write and chown every node. (#15)
- **A daemon killed with SIGKILL no longer blocks a remount for five
  minutes.** Its rw mount row stayed valid until the lease ran out,
  and the next daemon on the volume was refused. The mount row now
  records the process that holds it (`mount.holder`, schema era 4),
  and a daemon starting on the same machine retires any mount whose
  holder has exited. A holder on another machine, boot or pid
  namespace is still left to its lease. (#15)
- **`aloelite-fuse` exits 0 after an external `fusermount3 -u`.** The
  Rust daemon unmounted the path a second time during teardown and
  exited 1 with `Invalid argument`; it could also have unmounted a
  filesystem mounted there since. It also unmounted itself at once
  when given a relative mountpoint. fuser 0.19 fixes the first, and
  the daemon now waits for its FUSE session to end instead of
  scanning the mount table. (#15)

### Security

- **WebDAV asks for a drive manager user once sign-in is on.** An
  unencrypted volume was served on `/dav/<id>` with no credential
  even when the drive manager required sign-in, so anyone who could
  reach the port could read and write it. It now takes a drive
  manager username and password over Basic. An encrypted volume
  still takes its PIN. A WebDAV client that relied on no credential
  has to be given one.
- **The sign-in lockout is two settings.** `signin.lockout_attempts`
  (default 5) and `signin.lockout_seconds` (default 60), where -1
  means never pause and a pause with no end, which a restart or a
  new password set by an admin ends. The page and WebDAV keep
  separate counts, so a client retrying a stale saved password does
  not lock its user out of the page.

### Known issues

- **PostgreSQL on the Python FUSE daemon does not finish loading
  `pgbench` at scale 5.** In the benchmark job a server process
  crashes about ten minutes into the load, on plain and convergent
  volumes alike, and the job has failed for that reason on every push
  to `main` since the suite arrived. The Rust daemon runs the same
  load (about 146 tps). Use `aloelite-fuse` from the Rust build for a
  database.
- **Nothing restarts a FUSE mount whose process dies.** The drive
  manager detaches the dead session and the volume reads mounted but
  not ready until it is unmounted.

### Upgrading

**Era-5 files do not open on 0.4.x builds.** 0.4.0 wrote era 3.
Opening an era-3 or era-4 file with this build, in either engine,
migrates it in place and there is no way back: 0.4.0 then refuses it
as written by a newer aloelite. Export first if you need to keep
reading it with an older build.


## [0.4.0] - 2026-09-12

`v0.4.0` &middot; schema era `3`

Release candidates: `v0.4.0rc1` (2026-09-03), `v0.4.0rc2` (2026-09-12)

**Schema era 3: the break-once release.** A file written by this build
does not open on an older one, by design — `PRAGMA user_version` is 3
and a newer era is refused rather than half-read. The first open of an
older file migrates it in place, crash-idempotently, with no other
table data touched: era 1 -> 2 adds columns and rescales milliseconds
to nanoseconds, era 2 -> 3 materialises every placement's name.

This is where the POSIX surface became real (ownership, hardlinks,
xattrs, fifos), where id generation moved out of SQL and into the host,
and where the cross-implementation contract grew teeth: the conformance
suite, the id and format vectors, and a spec that is asserted against
the implementation rather than describing it. Alongside it, a second
implementation — `rust/`, six crates on three targets — and the
benchmark suite that measures the two against each other and against
ext4.

Era 3 itself is one change with one purpose: directory operations no
longer get slower as directories get larger. Lookup was linear and
listing quadratic; both are now flat and linear respectively, which
took a schema change (`edge.name`, below), a view rewrite, and a fix
in both FUSE daemons.

### Added

- **`bench/` — a measurement suite, and a CI job that publishes it.**
  Nineteen suites across four axes: frontend (`ext4` baseline, the
  library, both FUSE daemons, both `aloelite` binaries), volume mode
  (plain / convergent / random), cache state, and size. Every row
  carries all four labels, because a throughput number without them is
  unattributable. It covers throughput, small-file ops, random `pread`,
  append latency, on-disk-over-logical for three corpus shapes, dedup
  within and ACROSS volumes (which is where per-volume key separation
  gets confirmed rather than asserted), bytes per version, prune vs
  VACUUM, ingest against chunk-table depth, lookup and readdir against
  directory size, peak RSS, unlock/change_pin/verify/export/snapshot,
  reader-writer contention with SQLITE_BUSY accounting, and a `kill -9`
  loop. `gocryptfs` and `restic` appear as outside comparators, and
  `interop` writes a volume with one implementation and reads it back
  with the other. Nothing asserts: the job fails when a suite crashes,
  never on a slow number. `doc/BENCHMARKS.md` records the method, the
  findings, and what it deliberately does not measure.
- **Pack format v2 (D-8).** A pack now carries each node's uid, gid and
  mode, its xattrs, and its retention policy, so a pack/unpack cycle no
  longer silently strips the permissions FUSE set. v1 packs remain
  readable forever and a pack from a newer build is refused rather
  than half-read. Not carried, by decision: atime, ctime, and hardlink
  identity (each placement restores as its own node). The codec lives
  in `aloelite/pack.py` and is pinned byte-for-byte by
  `conformance/vectors/pack-v2.json` (writer) and `pack-v1.json`
  (reader), generated by `script/gen_pack_vectors.py` and run by the
  Python and Rust suites; `scenarios/pack.yaml` pins the round trip.
- **Spec: encryption parameters.** `mount-api.yaml` now declares
  `chunk_size`, `pin` and `enc_mode` on `create_volume`, `pin` on
  `mount`, and the `bad_key` / `encryption_required` outcomes on
  `mount` and `change_pin` — what the reference has taken since ENC-2
  shipped, and what a port needs to run the encryption harnesses.
- **`rust/` — the Rust workspace.** Six crates on three targets (native,
  `wasm32-wasip2`, `wasm32-unknown-unknown`). `aloelite-core` compiles to
  every target with zero `cfg`, and a CI job enforces that on every push
  — including running the conformance suite in a headless browser.
  `aloelite-core` implements the whole Mount API — schema and era
  migration, the sixty-four templates as compile-time constants, the id
  mint (D-1/D-2), the ENC-2 ladder, resolution, the streaming
  descriptor, and every operation function-for-function with
  `operations.py` — and passes all 94 conformance scenarios and every
  vector natively and in a headless browser. `doc/RUST_PORT.md` is the plan; D-7 is the storage
  decision.
- **`aloelite-store`: how a connection is opened, per target.** Three
  openers, each returning the same engine handle: a file path (native
  and WASI, durability per transaction), a memory image loaded from and
  checkpointed back to one `BlobStore` blob (every target; durability
  per explicit `checkpoint()` / `close()`, never on a timer, and a
  snapshot is refused inside a transaction), and the browser's OPFS
  pool from a Dedicated Worker, with export, import and delete. It is
  the one crate in the port where `cfg` is allowed. Tested natively, in
  a browser, and in a dedicated worker; D-7 records why there is no
  trait over the three.
- **`aloelite-wasm`: the browser surface.** `Fs.call(op, args)` runs
  any Mount API operation by its spec name with the spec's parameter
  names; `serve(fs, self)` turns that into the Worker protocol
  (`{id, op, args}` in, `{id, ok}` or `{id, error: {code, message}}`
  out); `Pool.install` / `Pool.open(name)` is the OPFS pool, and
  `open` takes the Web Lock that makes a volume file single-writer
  (`busy` when another Worker has it, never a silent wait). One
  dispatch table, held against `mount-api.yaml` in both directions by
  test. Integers cross as `BigInt` — timestamps are nanoseconds and do
  not fit a double — and bytes as `Uint8Array`. CI runs the tests
  under Firefox and packages the ES module with `wasm-bindgen`.
- **`aloelite-fuse`: the Linux FUSE daemon.** A port of
  `aloelite/fuse.py` over `fuser`, handler for handler, including the
  write-handle model that keeps a second fd coherent with unflushed
  writes (the shared per-inode dirty-extent overlay). `doc/COMPATIBILITY.md`
  is re-established against a live kernel mount by
  `rust/aloelite-fuse/tests/mount.rs`: hardlinks, symlinks, fifos,
  `user.*` xattrs, real ownership and nanosecond times, sparse writes,
  and device-node refusal (D-3). POSIX locks stay kernel-arbitrated per
  mount, as in the reference; the cross-mount upgrade is D-4. CI
  installs `fuse3` and runs the mount tests on every push.
- **`aloelite-cli`, and a contract for the command.** The `aloelite`
  command in Rust, verb for verb with `aloelite/cli.py`: the same
  fifteen verbs, globals, flags, output lines and exit codes, `put -r`
  / `get -r`, the three PIN sources with a terminal prompt. Porting it
  wrote the contract the CLI never had, `aloelite/config/cli.yaml`,
  which `tests/test_cli_contract.py` (Python argparse) and
  `rust/aloelite-cli/tests/contract.rs` (Rust verb table) now project
  onto in both directions — a verb or a flag cannot exist in one
  implementation alone; the file lists the few places the two
  legitimately read differently. The Rust command also builds for
  `wasm32-wasip2` and runs under wasmtime with the volume on a
  preopened host directory; CI drives it there. With this the six
  crates of the port are complete (D-7).
- **Releases are built by an action.** Pushing a `v*` tag now produces
  the GitHub release itself: the Python wheel and sdist, `aloelite`
  and `aloelite-fuse` for Linux (x86_64 glibc and musl, aarch64),
  `aloelite` for macOS (both architectures) and Windows, the WASI
  component, the browser package, a `SHA256SUMS`, and the container
  image on GHCR — with the release notes rendered from this file and
  the pre-release flag derived from it. A candidate tag (`v0.4.0rc1`)
  is recorded here under its entry's `candidates` rather than as an
  entry of its own. `doc/RELEASING.md` walks a release end to end; the
  existing PyPI publish is unchanged and still runs on the same tag.
- **Real POSIX metadata.** `uid`/`gid`/`mode` columns, `atime`/`ctime`,
  `link` (hardlinks, with `nlink` derived from active placements rather
  than stored), `mknod` for fifos and sockets, symlinks as a first-class
  node type, and `user.*` xattrs. Device nodes are refused by decision
  (D-3), not by omission.
- **Host-minted ids (D-1/D-2).** Node and edge ids come from a per-mount
  monotonic uuid7 mint fenced by the volume's high-water mark, replacing
  SQL trigger minting. This removes the `MAX(uuid7)` read-back and with
  it the single-owning-connection model, and it makes id generation one
  unit-testable function per language instead of one per SQL dialect.
- **Mount access policy (D-4).** Mounts carry `ro`/`rw` and an optional
  principal; by default at most one `rw` mount covers a subtree, with
  overlap an explicit opt-in. Authorization layered above correctness,
  not a correctness invariant.
- **The conformance suite is the port contract.** 94 language-agnostic
  scenarios plus byte vectors for the id mint and the encryption ladder.
  `tests/test_spec_projection.py` asserts the Python surface against
  `mount-api.yaml` in both directions, including each operation's
  `locks` flag, so an operation can no longer inherit a lock decision by
  omission.

### Changed

- **`edge.name` always holds the placement's name (era 3).** It arrived
  in era 2 as an override where NULL meant "use the node's name", so
  every lookup matched on `coalesce(edge.name, node.name)` — a
  predicate spanning two tables, which no index can serve. Finding a
  child by name therefore scanned the container and `stat` was linear
  in directory size. `create_edge` now materialises the node's name
  when the caller gives no override, moving that coalesce from every
  read onto one write, and `edge (from_id, name, to_id) WHERE
  archived = 0` answers the lookup from the index alone. At 10,000
  entries `stat` goes 6.32 ms -> 0.063 ms and stops growing; against
  ext4 on the same disk the gap falls from 1,170x to 12x. The index's
  write cost did not show above run-to-run noise. `migrate_to_era3`
  backfills, idempotent by its own WHERE; `edge_guard_name` keeps it
  true; a genuine D-5 override is left alone.
- **Listing visibility is a window, not a correlated subquery.** NODE-5
  makes the greatest `node_id` per effective name visible, and
  `directory_listing` derived that per row by re-reading the whole
  child set — O(N^2). As `max(...) OVER (PARTITION BY ...)` it is one
  pass: a 10,000-entry `readdir` goes 51.0 s -> 93 ms, and the shape
  changes rather than the constant, so the gap widens with N. Output is
  byte-identical, held to that against a row-for-row differential over
  hardlinked placements and hidden same-name siblings. A view is not an
  index, so writes are untouched.
- **All stored timestamps are nanoseconds** (see Upgrading). The era-1
  rescale is bounded by magnitude and is safe to re-run after a crash.
- **`pack`'s `ver` field is now a gate.** A blob from a newer build is
  refused with `unsupported` instead of being read with this build's
  field set and silently losing whatever the new version added; a blob
  with no usable version is `corrupt`. Older versions stay readable.
- **PI-1 narrowed to containers.** Non-container leaves may hold several
  active placements, which is what makes hardlinks possible; the
  container graph is still a tree.

### Fixed

- **Both FUSE daemons rebuilt the directory listing on every kernel
  `readdir` call.** The kernel reads a directory in buffer-sized
  instalments, so a scan cost one full listing per call — on top of a
  listing that was itself quadratic, which made a scan through a mount
  close to cubic. `opendir` now snapshots the listing, `readdir` serves
  every instalment from it, and `releasedir` drops it, in both the
  Python and Rust daemons. A 5,000-entry `readdir` went 328 s -> 12.8 s
  (Python) and 88 s -> 11.5 s (Rust) before the view rewrite above took
  both to tens of milliseconds. The snapshot also makes the offset
  cookies stable, which they never were: against a freshly built
  listing, an entry created or removed mid-scan shifted every cookie
  after it and the kernel could skip or repeat entries.
- `unpack` answers `corrupt` for a garbage or malformed pack blob (bad
  MsgPack, a top-level array, a node without a type) instead of
  escaping a raw decoder exception.
- Mounting or resolving a volume BY NAME with duplicates now picks the
  most recently created volume (`created_at`, then id). It picked the
  greatest id, and volume ids are stateless uuid7s (D-1: no ordering
  promise), so two same-named volumes created inside one millisecond
  resolved by their random bits — a coin flip `test_path.py` lost on a
  fast CI runner.
- **Locks guard placement, not just content (ACC-11, D-6).** `rename`
  and `link` were outside the excluded set, so a same-directory `mv`
  from another mount walked past a lock that a cross-directory `mv`
  honoured — and a WebDAV client holding a LOCK could have its next PUT
  land in a different node with no error anywhere. `pack` and `unpack`
  joined the set too. What a lock deliberately does NOT exclude —
  ownership, times, xattrs, `copy` — is now recorded and pinned as
  conformance data alongside what it does.
- **`copy` and `pack` name each placement, not each node.** A subtree
  walk enumerates placements, and a hardlinked node may be named
  differently at each one. Reading the node's own name gave every
  placement the same name, so the copies collided and NODE-5 hid all but
  one — a copy containing fewer visible files than its source, silently.

### Upgrading

**Timestamps are nanoseconds, not milliseconds** (NODE-4). Anything
that renders an engine timestamp must divide by 1e9. This is the one
change that breaks code which never mentions it: three frontends have
been caught dividing by 1000 and rendering the year 56,672,999.

**Era-3 files do not open on 0.3.x builds, nor on 0.4.0rc1**, which
shipped era 2. Opening an era-1 or era-2 file with this build migrates
it in place and there is no way back; export first if you need to keep
reading it with an older build.

**`edge.name` is now always populated** (era 3). It arrived in era 2 as
a D-5 placement-name override where NULL meant "use the node's name",
and anything reading the table directly matched on
`coalesce(edge.name, node.name)`. It now always holds the placement's
name, and `edge_guard_name` refuses a NULL on insert. Code that reads
`edge` through the templates or either implementation needs no change;
code that hand-wrote that coalesce can drop it.


## [0.3.7] - 2026-08-31

`v0.3.7` &middot; schema era `1`

**An S3 frontend, scoped to what a replication client actually calls.**
Enough of S3 for a backup tool to ship to an aloelite volume alongside
the AWS bucket it already uses, and no more. Off by default, like
WebDAV, and one step stricter: enabled without credentials is a startup
error rather than an endpoint that authenticates nobody.

The surface was derived by reading litestream 0.3.13's S3 replica
client rather than the S3 API docs, which is why it is small -- and why
two of its shapes are not the ones an API summary would suggest.

### Added

- **S3 frontend (`ALOELITE_S3`), bucket = volume.** ListObjects,
  GetObject, PutObject, multipart upload, and batch DeleteObjects,
  served at the application root so a client's `endpoint` needs no path
  component. Buckets are volumes created through the manager's own API;
  there is no CreateBucket, the same posture WebDAV takes toward
  volumes.
- **`ListObjects` is V1, not V2.** The target client paginates with
  `Marker`/`NextMarker`, not a continuation token, and groups
  generations through `CommonPrefixes` with `delimiter=/`. A V2-only
  implementation would leave it unable to enumerate a single
  generation. Listings are sorted lexicographically because S3 promises
  that and aloelite's own listing order is canonical (edge_id,
  node_id), not alphabetical.
- **Multipart upload, which is not optional.** Every write in that
  client goes through `s3manager.Uploader`, whose default part size is
  5 MiB: WAL segments land as a single PutObject, but any snapshot
  past that becomes a real multipart upload with up to five concurrent
  UploadPart requests. Parts stage in memory and are concatenated at
  Complete, with the staging cap enforced rather than discovered.
- **SigV4 verification (`manager/sigv4.py`)**, cross-checked against
  botocore's own signer rather than against vectors of our own: the
  tests sign with botocore and verify with this module, so a
  disagreement about canonical form fails the suite. Chunked upload
  signing (`STREAMING-AWS4-HMAC-SHA256-PAYLOAD`) is refused BY NAME
  rather than mis-parsed as a body, because treating the chunk framing
  as content would corrupt the object.
- **S3 credentials are separate from the volume PIN**, and scopable to
  a set of buckets, so one endpoint can serve several jobs without each
  holding the others' data -- and so a backup job's key cannot unlock
  the volume through every other frontend.
- `manager/test_s3.py` drives the frontend with a real botocore client over a real socket. A request signed by our own code would only test the verifier against its own canonicalisation.
- `script/s3_smoke.py`, which runs the same shape of check against a
  DEPLOYED endpoint rather than a fixture -- the question someone
  standing in front of a new install is actually asking. First run on a
  real Windows host passed all six: put/get, a deep key's implied
  prefixes, flat and delimited listing, a multipart upload past the
  5 MiB part size, and a batch delete."
- **`doc/WINDOWS.md`**, and the audit behind it. Windows is where the
  WebDAV frontend was aimed and where aloelite has still never run, so
  the manager's startup path was read for POSIX-only assumptions rather
  than assumed clean. `aloelite-web` defaults to direct-only mode, which
  skips every FUSE precondition (`/dev/fuse`, `CAP_SYS_ADMIN`,
  `/proc/self/mountinfo`, `fusermount3`), so those never execute there.

### Fixed

- **A WebDAV volume can be addressed by NAME, not just by its uuid.**
  `/dav/backups` now resolves as well as
  `/dav/ca678c06bfaa41928ea9d01d45234ee5`. The id is authoritative and
  still tried first, so nothing that worked before resolves differently.
  This was a real usability wall rather than a nicety: a DAV URL is
  typed once into a Map Network Drive dialog and has to be recognised
  later, a 32-hex uuid is neither memorable nor checkable, and the S3
  frontend on the SAME manager already addressed the same volumes by
  name -- the product disagreed with itself. Names are unique only
  within a filesystem, so an ambiguous name is refused with a 409 naming
  the candidate ids rather than resolved to whichever sorts first;
  silently mounting the wrong volume is the worse failure.
- **The too-old-sqlite message named a fix that does not exist on
  Windows.** It said `pip install 'aloelite[bundled-sqlite]'`, but that
  extra resolves to pysqlite3-binary, which pyproject markers to
  `platform_system == 'Linux'` because it publishes manylinux wheels
  only. On Windows the command installs nothing, reports no error, and
  the next run refuses in exactly the same way -- so the message sent a
  reader round a loop with no exit. The Windows branch now names the
  fixes that exist there (a newer CPython, or replacing `sqlite3.dll`)
  and says the extra will not help.
- `aloelite-web --webdav`'s help still described RFC 4918 class 1 and macOS Finder mounting read-only. Class 2 shipped in 0.3.6, and mounting read-write is the whole point of it.
- `manager/test_portability.py`'s guard against POSIX-only calls on the startup path did not cover the new `s3.py` and `sigv4.py`, which are on it. Both are now included, and the sqlite message's platform branches are pinned.
- **A fresh Windows install hit two dead ends in a row.** `pip install`
  puts the console scripts in the interpreter's `Scripts\` directory,
  which is routinely not on PATH, so `aloelite` is "not recognized" --
  and the obvious recovery, `python -m aloelite`, failed too with "'aloelite'
  is a package and cannot be directly executed". `aloelite/__main__.py`
  now makes `python -m aloelite` the console script, sub-tool dispatch
  included (`python -m aloelite web --webdav` starts the manager), and
  `manager/web.py` gains the `__main__` guard it was missing so
  `python -m manager.web` works too. Pinned as subprocess tests, since
  importing a module proves nothing about `-m` dispatch.
- **`script/windows/Install-AloeliteTasks.ps1`**, which registers the two
  scheduled tasks a rebootable Windows instance needs. Two rather than
  one because they answer to different owners: the manager runs at system
  startup as SYSTEM (backups arrive whether or not anyone is logged in,
  which is also why `-Root` is mandatory -- SYSTEM's profile is not
  yours), while the drive mapping is per-logon-session by construction
  and runs at logon, as the user, unelevated. The mapping waits for
  `/health` before it maps: a remembered mapping is restored at logon
  BEFORE the server is listening, which is exactly how Windows ends up
  with a dead drive marked disconnected. The S3 secret is passed by
  `ALOELITE_S3_SECRET_FILE` so it never enters the task definition.

### Known issues

- An ETag here is opaque (`"<id>-<version>"`), not the object's MD5.
  Aloelite's chunk addresses are taken over CIPHERTEXT, and storing a
  plaintext digest beside the ciphertext would hand anyone with file
  access an offline confirmation oracle -- exactly what a volume's
  `random` enc_mode gives up dedup to avoid. Real S3 also returns
  non-MD5 ETags for SSE-KMS and multipart objects, and multipart part
  ETags are round-tripped by the client, so nothing in the target
  client notices. A tool that verifies ETag == MD5 would.
- Litestream does NOT infer path-style addressing from `endpoint`
  alone: `s3.ParseHost` sets it only for hosts it recognises as a known
  provider, and a bare `s3://bucket/prefix` URL falls through to
  `forcePathStyle = false`. A deployment pointing litestream at this
  frontend must set `force-path-style: true` in its replica block, or
  configure `ALOELITE_S3_VHOST_SUFFIX` and provide wildcard DNS.
- Multipart parts stage in memory and are not persisted, so an upload interrupted by a manager restart is abandoned. The client retries the whole object, which is the same outcome it already handles.
- A key cannot be both an object and a prefix of other objects. S3's keyspace is flat and permits it; a tree cannot, so it is refused with InvalidRequest rather than resolved arbitrarily.


## [0.3.6] - 2026-08-31

`v0.3.6` &middot; schema era `1`

**WebDAV, promoted from an assessment to a working frontend.** The
protocol and engine work is verified here; the desktop-client behaviour
it targets is not, because CI has no Windows or macOS runner.

The frontend is off by default. It is a second, write-capable surface on
every volume, and the one feature that tempts a deployment past
loopback, so it does not appear by accident.

### Added

- **WebDAV frontend (`--webdav`), RFC 4918 compliance class 2.**
  LOCK/UNLOCK, Depth 0 and infinity, exclusive write locks, the `If:`
  header, and `lockdiscovery`/`supportedlock` reporting real state.
  Class 2 is what makes Finder mount read-write instead of read-only,
  and what stops the Windows redirector failing at first save.
- **TLS: `--tls-cert`/`--tls-key`, or `--tls-self-signed`** generated
  once and reused. Serving WebDAV off loopback without TLS is REFUSED,
  not warned about: the Basic password is the volume PIN.
- **Conditional requests on a strong ETag** built from
  `content.version`. A weak validator can never satisfy `If-Match` or
  `If-Range` (RFC 9110 8.8.3.2 requires strong comparison), so a weak
  etag would have reduced both headers to permanent no-ops.
- Engine: `lock`/`unlock`/`renew_lock` make a lock a first-class object that outlives any descriptor.
- Engine: `Descriptor.abort()`, plus abort-on-scope-exit, so a failed write discards its staging rather than committing a partial file.

### Changed

- Engine locks now guard placement, existence and metadata, not only content (ACC-11).
- `doc/WEBDAV.md` rewritten for class 2, including the correction that engine locks give no DAV-vs-DAV exclusion, because all DAV clients on a volume share one engine mount.

### Fixed

- **`If-Range` was splicing bytes across a change.** A resumed download
  of a file that had changed mid-transfer spliced the new bytes onto the
  prefix the client already held, producing a corrupt result that no
  error reported. A live corruption path, found by writing the
  conditional-request tests.
- `aloelite-web` died with `AttributeError` on Windows before binding a socket (`os.geteuid`) -- on the one platform where WebDAV is the only way in.

### Known issues

- No Windows or macOS runner in CI, so real Finder and Windows-redirector behaviour is untested here. That is what the rc was for.


## [0.3.5] - 2026-08-08

`v0.3.5` &middot; schema era `1`

**The manager learns to show you what is inside a file.** Rendering
rather than downloading, for the formats where a round trip to the
desktop was the only thing standing between a user and the content.

### Added

- Markdown rendering and syntax highlighting in the file viewer.
- Media preview for audio and video.
- A sketch pad: pointer/stylus input with pressure, colours, pen width, grid and dot backgrounds, undo, and SVG output.


## [0.3.4] - 2026-08-06

`v0.3.4` &middot; schema era `1`

**Path resolution stops paying per segment.** The change nobody notices
locally and everybody notices over a network, done before the language
ports so that nobody reimplements the slow version.

### Changed

- **One query per path, not one per segment.** `resolve()` and
  `resolve_parent()` folded `resolve_segment` over path components --
  one round trip each. Locally that is nearly free, which is exactly why
  it survived; over a network connection to a remote backend it is the
  difference between usable and unusable, and it is woven through every
  path-addressed operation. `resolution.resolve_path` is now a recursive
  CTE that walks the whole path in one statement.
- Web: explorer polished for phones, scale and consistency.
- CI: both workflows can be dispatched manually, so a tag whose run died for reasons unrelated to the code can be retried without deleting and re-pushing the tag.

### Fixed

- `..` containment is pinned by tests: a path may not escape its mount.


## [0.3.3] - 2026-08-06

`v0.3.3` &middot; schema era `1`

A polish and documentation release, cut the same day as 0.3.2 to get the
web-UI fixes out behind the incident hardening that preceded them.

### Added

- `script/browser_check.py`: the real-browser UI check, landed as a script rather than left as a manual procedure.
- `doc/HANDOFF-0.4.md`, recording what 0.4 needs and which decisions are still open.

### Changed

- Web: styled prompts, phone-size modals, and folders sorted first.


## [0.3.2] - 2026-08-06

`v0.3.2` &middot; schema era `1`

**Incident hardening.** On 2026-08-03, aloelite on stock Debian 12
(sqlite 3.40) failed mount with a `NOT NULL` IntegrityError, then failed
file creation with `no such function: jsonb`, surfacing through FUSE as
a bare `EIO`. Everything under Added and Fixed here exists because of
that, and the schema era stamp is what stops the same class of failure
recurring.

This release also carries the manager's authentication rework and the
four candidates tagged `v0.3.1rc1`..`v0.3.1rc4`.

### Added

- **A capability probe at open, the universal guard.** `Db.open` probes
  `jsonb()` AND `unixepoch('subsec')` -- not the version string -- and
  refuses with an actionable error naming the floor (>= 3.45).
  `'subsec'` needs its own probe because an unknown modifier RETURNS
  NULL rather than raising, which `printf` coerces to zero timestamps
  (so `new_uuid7` would silently mint ids in the 00000000 era) and
  `coalesce` turns into `NOT NULL` aborts.
- **Schema era stamped into `PRAGMA user_version`, with a
  derived-object refresh.** On open, an older or unstamped file has
  every trigger and view dropped and re-created from the CURRENT
  `schema.sql` -- they hold no data, so it is always safe -- and a
  newer-era file is refused with a clear "requires newer aloelite"
  error. Files no longer keep their creation-time derived-object text
  forever, which is the property that shipped `subsec` triggers to hosts
  that could not run them.
- **One sqlite import site (`aloelite/_sqlite.py`)**, preferring
  `pysqlite3` (the new `bundled-sqlite` extra: a statically linked
  modern sqlite, manylinux wheels only) and falling back to stdlib.
  Correctness rather than style: pysqlite3's exception classes are
  distinct from stdlib's, so an `except sqlite3.Error` against the wrong
  module never matches.
- Manager: cookie-auth mode with one engine mount per client; sessions are explicit bearer tokens.
- Web: a text editor and paste bin; UI assets vendored so the manager is self-contained.
- CLI: recursive `put`/`get` behind a single `-r` flag, following `cp -r` for destination semantics.
- CI: installs the `[fuse]` extra and runs the mounted-filesystem tests.
- Conformance: the spec is bound, the oracle shared, and the bytes pinned.

### Changed

- Host-supplied timestamps, rather than trusting sqlite to produce them.
- Manager: auth defaults off for 0.3.2; cookie mode stays opt-in until proven.

### Fixed

- Read descriptors track the committed pointer, so a read is coherent with what was committed rather than with what was staged. The bug was pinned as an xfail test first.
- FUSE: dirty state is keyed by inode, not by file handle, and `forget()` is implemented.
- Web: the 401 attach loop, and the stacked-modal PIN flow.
- Manager: detaching a client no longer strips the surviving clients' cipher.

### Security

- **ENC-3: a cipher/volume mismatch is refused instead of failing open.**
  The cipher lives on the CONNECTION and volumes live in the FILE, and
  nothing checked that the two agreed. They could disagree two ways --
  `attach()` binding a mount without installing any cipher, and mounting
  a second volume replacing the cipher connection-wide. Either way an
  encrypted volume was reachable with an identity cipher: reads returned
  stored ciphertext as though it were content, and writes put PLAINTEXT
  INTO AN ENCRYPTED VOLUME. Both silent, no error. This is the
  fail-closed fix; one cipher slot per connection is still the root
  cause, and per-mount ciphers are the real answer.


## [0.3.1] - 2026-07-25

`v0.3.1`

A CLI usability release.

### Changed

- CLI: PIN handling and convenience calls, with the docs updated to match.


## [0.3.0] - 2026-07-25

`v0.3.0`

**The web UI stops needing FUSE.** `aloelite-web` becomes an on-ramp
that runs anywhere Python does -- no Docker, no FUSE, no sudo -- which
is what makes a volume openable on a machine where a kernel mount is not
available or not permitted.

### Added

- `aloelite-web`: a FUSE-independent web UI, direct-only by default, with argparse, a `~/.aloelite` root and a `/` redirect.
- Web: upload progress, preview, rename/move/copy, and clean Ctrl-C port release.
- `--version` flag.
- `aloelite fuse ...` / `aloelite web ...` dispatch to the sub-tools before the main parser runs, with lazy imports so a missing FUSE dependency gives a clear message instead of a traceback.
- FUSE: permission bits persisted via the NODE-6 metadata map, which is what makes a git hook script executable and keeps it so across remounts.

### Changed

- Web UI binds localhost rather than 0.0.0.0 by default, and confirms the PIN.

### Fixed

- **FUSE committed streaming writes at RELEASE, which loses data.**
  FLUSH is delivered synchronously inside the app's `close()`; RELEASE
  arrives asynchronously afterward. Committing only at release left a
  window where an app had closed a file and renamed it into place while
  the bytes were still uncommitted staging, so a daemon death silently
  reverted the file. Found in the wild: git's ref update (write
  `main.lock`, close, rename over `main`) lost a commit's ref while the
  objects survived. Now committed at FLUSH, then converted to an rw
  handle, because a dup'd fd may legally write after FLUSH.
- Packaging: `config/` and `sql/` moved into the package and declared as package-data, so `sql-templates.yaml` and `schema.sql` ship in the wheel. Installed entry points previously resolved specs relative to site-packages and failed with `FileNotFoundError`.
