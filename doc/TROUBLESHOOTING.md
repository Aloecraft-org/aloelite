# Troubleshooting

<div align="center">

<img src="https://raw.githubusercontent.com/Aloecraft-org/aloelite/refs/heads/main/doc/aloelite.png" style="height:96px; width:96px;"/>

**Aloelite SQLite Filesystem**

[Overview](/README.md) | [Getting Started](/doc/GETTING_STARTED.md) |  [Frequently Asked Questions](/doc/FAQ.md) 

**Troubleshooting (This Document)** | [Requirements Spec](/doc/REQUIREMENTS.md) | [Encryption Spec](/doc/ENCRYPTION.md) | [Benchmarks](/doc/BENCHMARKS.md) | [Roadmap](/doc/ROADMAP.md)
</div>

## Files and versions

### "file was written by a newer aloelite (schema era N; this build understands M)"

An older build is refusing a file a newer one has opened. The file is fine;
the build looking at it is behind.

Aloelite stamps a **schema era** into the file (`PRAGMA user_version`). Open
a file with a newer build and it migrates in place, once, to that build's
era — and there is no migration back. From then on, older builds refuse it
rather than half-read it, which is the point: a partial read of a schema
they do not understand is how data gets corrupted quietly.

Two things to know about the eras that exist:

- **era 2** arrived in 0.4.0rc1 (ownership columns, nanosecond timestamps,
  hardlinks). 0.3.x cannot open an era-2 file.
- **era 3** arrived in 0.4.0 (every placement carries its own name, which is
  what makes a child lookup an index seek). Neither 0.3.x nor 0.4.0rc1 can
  open an era-3 file.
- **era 4** and **era 5** arrived in 0.5.0 (a volume's default retention and
  what it keeps of a deleted entry; versions that record only the chunks they
  change). 0.4.x cannot open a file of either era.
- **era 6** arrived in 0.5.1 (the second copy of an encrypted volume's key
  record, and the guards on the first). 0.5.0 cannot open an era-6 file.

**To fix it**, install the newer build. That is the intended path and the
error says so.

**There is no way to turn a migrated file back into an older-era one.**
`aloelite-admin export` does not do it: the destination is opened by the
build running the export, so it is stamped with that build's era too. Worth
saying plainly, because export looks like the obvious escape hatch and is
not one.

What does work, if you need the DATA on an older build, is to take the
contents out as ordinary files with the new build and put them into a fresh
file with the old one:

```bash
# with the new build: everything under / lands in ./rescued
aloelite -f migrated.fs -v data get -r / ./rescued

# with the old build: put the CHILDREN back at the root, one per top-level
# entry. `put -r SRC /` places SRC *under* /, so passing ./rescued itself
# would give you /rescued/... instead of the tree you started with.
aloelite -f oldera.fs -v data put -r ./rescued/docs /
aloelite -f oldera.fs -v data put -r ./rescued/photos /
```

That carries the bytes and the tree, not the volume: mounts, lock state,
superseded versions and the key ladder do not come across, and an encrypted
volume has to be re-encrypted on the way in. Better, if you can: **copy the
`.fs` file before upgrading.** The migration is the first open, so a copy
taken beforehand is the only thing that preserves the original exactly.

## FUSE

### "Transport endpoint is not connected"

The FUSE session died or was detached while a consumer still held the
path. Clean up and remount:

```bash
fusermount3 -uz /path/to/mountpoint
```

Then mount again. If this happens under the manager, unmount and remount
the volume via the API or the web UI; the manager's next restart also
sweeps stale mounts automatically.

### "An rw mount already covers this subtree"

Another rw mount of the volume is still valid. Each daemon records itself
on its mount row, and the next daemon on the same machine retires the row
of one that has exited, so a remount after a crash or `kill -9` works at
once. A row it cannot judge, such as one held from another machine or
container, lasts until its five-minute lease runs out. `aloelite mounts`
lists the mounts that are still valid.

### Mount succeeds but another user/container sees an empty directory

FUSE mounts are private to the mounting user unless `allow_other` is
active, and `allow_other` requires this line, uncommented, in
`/etc/fuse.conf` **on the machine doing the mounting** (inside the
container, for the manager):

```
user_allow_other
```

This is the single most common silent failure.

### An operation returns "Operation not supported" (ENOTSUP)

A few access patterns aren't supported and are refused rather than
risking corruption — notably seeking backwards into already-written bytes
on a write-only streaming handle. Opening the file read-write (O_RDWR)
instead gives full random access.

### Running SQLite inside a mounted volume

WAL and rollback-journal mode both work, with several processes on one
database. Every process must open the database through the same mount:
locks and the `-shm` mapping are not shared between two mounts of one
volume.

```sql
PRAGMA journal_mode=WAL;       -- or PERSIST / TRUNCATE for a rollback journal
PRAGMA busy_timeout=5000;      -- a second writer waits instead of erroring
```

Every write SQLite syncs commits a content version, and a version
rewrites each chunk it touches. Make the volume with a small chunk size,
set retention, and let the mount prune:

```bash
aloelite-fuse -f file.fs -v vol --create --chunk-size 64K \
    --retention 1 --prune-every 60 /mnt/vol
```

The chunk size is fixed when the volume is made.

`--retention 1` keeps only the current bytes of each file, and an entry's
own `set_retention` still wins. Pruning frees pages inside the file;
`aloelite -f file.fs prune --vacuum` returns them to the host.

### "no volume named ..." from aloelite-fuse

`aloelite-fuse` no longer creates a volume for an unrecognized name (a
typo used to silently mint an empty volume). Pass `--create` to
bootstrap a genuinely new volume, or check the name with
`aloelite -f file.fs volumes`.

### Wrong PIN / "volume is encrypted but no PIN was given"

`aloelite-fuse` exits with a message naming the problem. Check which of
`--pin` / `--pin-file` / `--pin-env` you passed; precedence is in that
order, so a stray `--pin` flag wins over the file or env var you meant
to use.

### A file operation fails with "Input/output error" (EIO)

EIO is the one error that does not say what went wrong, so the daemon
writes a line to its stderr for each one: the operation, the inode and
name it was asked about, and the engine's error. `aloelite-fuse` prints
`aloelite-fuse: EIO mkdir ino=7 name="state": corrupt: ...`; the Python
daemon logs the same through `aloelite.fuse`. Read that line first.

---

## Manager in a container

The manager runs preflight checks at startup and refuses to start if the
environment can't support FUSE. Each failure prints a `[preflight] FAIL`
line naming the fix. The usual suspects:

| Preflight failure | Fix |
|---|---|
| `/dev/fuse missing` | add `--device /dev/fuse` to `docker run` |
| `CAP_SYS_ADMIN not in CapEff` | run with `--privileged` (or `--cap-add SYS_ADMIN`) |
| `/mnt has no shared propagation` | mount with `:rshared`: `-v /mnt/aloelite:/mnt:rshared` |
| `/aloelite-root missing or not writable` | add `-v /aloelite-root:/aloelite-root` |
| `fusermount3 not on PATH` | image problem — rebuild/update the image |

A `[preflight] WARN` about `user_allow_other` means consumer containers
may see empty mount directories — see the FUSE section above. Preflight
results are also available at `GET /health` and as a banner in the
web UI.

### Volume shows "mounted" but the directory is empty on the host

Propagation. The `/mnt` bind must be `:rshared` (see table above), and
the host directory must exist before the container starts. Check
readiness with:

```bash
curl -s localhost:8080/volumes/<id>/mount   # look for "ready": true
```

`mounted: true, ready: false` means the FUSE session is gone; unmount and
remount.

### Container restarted and everything shows unmounted

FUSE sessions can't survive a process restart, so the manager clears
mount state at startup and defensively unmounts any kernel-side residue.
Volumes mounted with `{"persist": true}` are remounted automatically
(encrypted ones re-read their PIN from the configured `pin_env` /
`pin_file`); others need a manual remount via the API or the web UI.
If a persisted volume didn't come back, check the container log for an
`auto-mount ... failed` line — a missing PIN env var is the usual cause.

---

## Web UI (`aloelite-web`)

### "Address already in use" on start

Another process holds port 8080 (possibly an earlier manager). Start on a
different port with `aloelite-web -p 9090`, or find and stop the holder.

### Data ended up in /root/.aloelite

`aloelite-web` was run with sudo. Direct mode needs no root; run it as
yourself and the data root defaults to `~/.aloelite` (or pass `--root`).
Move the `.sqlite` files and `volumes.json` across if anything was
already created.

### FUSE mount from the web UI fails in direct-only mode

`aloelite-web` runs direct-only by default: it makes no FUSE mounts, the
page offers none, and the mount routes answer 503. The status bar at the
foot of the side panel says "Mounts off" and why.
Start with `aloelite-web --fuse`, with fuse3 and the `[fuse]` extra
installed and no root: mounts are made under `mounts` in the data
directory, or under the folder `--mount-dir PATH` names. Inside the
container (`/dev/fuse`, CAP_SYS_ADMIN, rshared `/mnt`) `--fuse` mounts
under `/mnt`, as the Docker manager does.

### "CAP_SYS_ADMIN not in CapEff" or "/mnt rshared" at start

`python -m manager` is the container's entrypoint and was run on a host.
Use `aloelite-web --fuse` there.

### Only I can see a mount

Without `user_allow_other` in `/etc/fuse.conf`, a mount made by anyone
but root is visible to that user alone. Add the line to share it.

---

## CLI

### "multiple volumes; pick one with -v"

The file holds more than one volume and the CLI won't guess. It lists the
candidates in the error; pass `-v NAME` or `-v ID` (ids work with or
without dashes).

### "this volume is not encrypted; drop --pin ..."

Pin flags against an unencrypted volume are rejected up front (before
any prompt). Either drop the flag, or select the encrypted volume you
meant with `-v` — `aloelite -f file.fs volume ls` shows which is which.

### Bare `--pin` swallowed the next word

`--pin` with no value prompts interactively, but argparse consumes a
following bare word as the value: `--pin volume create x` parses
`volume` as the PIN. And because `--pin` belongs to the main parser, it
can't go **after** the subcommand either (`ls / --pin` is rejected).
Place bare `--pin` before the subcommand, immediately followed by
another flag: `aloelite --pin -f f.fs volume create x`.

### "wrong PIN: the PIN is empty"

The PIN that reached aloelite had no characters. The usual causes are an
empty `--pin-file`, a `--pin-file /dev/fd/N` pipe that something else has
already read, and an environment variable that is set and empty. Give the
PIN again from a source that holds it.

### "corrupt: key record damaged"

The PIN was not tried: the values the PIN opens (the volume's key record)
are not the ones the file wrote. The message ends by naming the way back.

```bash
aloelite -f file.fs -v vault key repair            # from the file's own copy
aloelite -f file.fs -v vault key import vault.key  # from a `key export`
```

Both ask for the PIN and change nothing unless it opens the record they
are about to write. `aloelite -f file.fs -v vault key log` lists every
write of the record, with the program, host and process that made it.

### "wrong PIN" on a volume you just created

Encryption is decided at volume **creation**. If the first-ever command
against that volume name ran without a PIN, the volume was created
unencrypted, and supplying a PIN afterward is rejected (and vice versa).
Check with:

```bash
aloelite -f file.fs volumes
```

If a volume was created with the wrong encryption state, create a new one
under a different name and copy the data across.

---

## Python

### Opening an aloelite file that lives on a FUSE mount (nesting)

An aloelite file stored *inside* a mounted volume can be opened live,
in WAL mode like any other aloelite file. Every inner commit also
commits a content version in the outer volume, growing the outer file.
For an inner file that sees real write traffic, set retention and prune
the outer file periodically:

```bash
# on the OUTER file
aloelite -f outer.fs -v vol --retention 1 volume set
aloelite -f outer.fs prune --vacuum
```

That is the volume's default. For one file only, use
`m.set_retention('/backups/inner.aloelite', keep=1)` from Python.

Storing an aloelite file as plain *content* (`put` / `get`, no live
access) has none of these caveats and dedups across repeated backups.

### `InvalidTag` on read

Almost always a wrong key reaching the decryptor. If this appears on a
file written by an old (pre-ciphertext-addressing) version with multiple
encrypted volumes, the file may hold cross-volume aliased chunks from a
fixed bug; data written after the fix is unaffected, but affected entries
from before it cannot be repaired — restore them from a snapshot.

### `MountInvalid` mid-script

The mount was unmounted or its TTL expired (possibly from another
connection). Mounts are durable records, but a retired or expired one no
longer grants access — open a fresh one with `fs.mount(...)`. If you're
using TTLs, `Mount.renew(ttl_ms)` extends a still-valid mount.

### `LockHeld`

Another mount holds an exclusive write lock on that entry (an open write
descriptor). Locks release when the descriptor closes; abandoned locks
(crashed writer, expired mount) are reclaimed by `fs.prune()`.

### File keeps growing even though content doesn't

Every write commits a new content version, and superseded versions are
kept until pruned. Set a retention policy, on the file or as the volume's
default, and prune periodically:

```python
m.set_retention("/hot.log", keep=3)       # one file
fs.set_default_retention(vol.id, 1)       # every file without its own
...
fs.prune_content()
```

A removed file is kept too: a prune leaves its last version, unless the
volume says otherwise (`fs.set_retention_on_delete(vol.id, 0)` keeps
nothing, `-1` everything). `m.purge(path)` destroys one file at once.

`fs.health_check()` returning `[]` confirms the file is structurally
consistent.