# Reference

<div align="center">

<img src="https://raw.githubusercontent.com/Aloecraft-org/aloelite/refs/heads/main/doc/aloelite.png" style="height:96px; width:96px;"/>

**Aloelite SQLite Filesystem**

[Overview](/README.md) | [Getting Started](/doc/GETTING_STARTED.md) | [Frequently Asked Questions](/doc/FAQ.md)

[Troubleshooting](/doc/TROUBLESHOOTING.md) | [Requirements Spec](/doc/REQUIREMENTS.md) | [Encryption Spec](/doc/ENCRYPTION.md) | [Benchmarks](/doc/BENCHMARKS.md)
</div>

What each interface does, in full: the Python API, the Mount API, the
commands, FUSE, WebDAV and the drive manager, with the security notes and
the design background. [Getting Started](/doc/GETTING_STARTED.md) is the
tour.

## Contents
- [Implementation Status](#implementation-status)
- [Python API](#python-api)
    + [Encryption](#encryption)
    + [Pathlib-Style Interface](#pathlib-style-interface)
- [Mount API](#mount-api)
- [Command Line](#command-line)
- [FUSE](#fuse)
- [PostgreSQL](#postgresql)
- [MariaDB](#mariadb)
- [SQL Server](#sql-server)
- [WebDAV](#webdav)
- [Drive Manager](#drive-manager)
    + [API](#api)
    + [Backup Sync Pattern](#backup-sync-pattern)
- [Security Notes](#security-notes)
- [Performance](#performance)
- [Design Background](#design-background)

## Implementation Status


- **Core model** — nodes, edges, volumes, and mounts are fully realized: path resolution, structural operations (create, move, rename, copy, remove, pack/unpack), advisory locking, and mount-scoped sessions.
- **Content storage** — content-addressed chunk pool with deduplication, per-version manifests, configurable retention, and bounded-memory streaming I/O; production-validated against files in the tens of gigabytes.
- **Random access** — `write_range` and `truncate` are first-class engine operations: a new version records only the chunks it changes, so a partial overwrite costs what it touches whatever the size of the file, in bounded memory.
- **Encryption** — at-rest at the storage boundary (ChaCha20-Poly1305, Argon2id, per-volume wrapped key), with convergent and random nonce modes.
- **FUSE** — O_RDWR access through a dirty-extent handle (memory bounded by dirty bytes, flushed atomically on fsync/release); symlinks and permission bits (chmod, executables) persist across remounts; honors utimens; streaming writes commit at flush time, synchronously with the application's `close()`, so a crashed daemon loses only truly in-flight data; hardened handlers return EIO rather than detaching the mount. Hard links are first-class (a leaf may be placed many times, each placement carrying its own name). Shared-writable mmap works within one mount, which is what WAL-mode SQLite needs. Shared mappings and byte-range locks are not coordinated across separate mounts of one volume.
- **CLI** — covers the library verbs for scripting.
- **Rust** (`rust/`) — nine crates on four targets. `aloelite-core` is the engine and compiles unchanged for native, WASI and the browser; `aloelite-api` is the Mount API dispatched by name, which every frontend shares; `aloelite-cli` and `aloelite-fuse` are the native frontends, parsed from the same verb contract as the Python ones; `aloelite-web` is the drive manager's server, held to the same HTTP suite as the Python one (`conformance/manager/`); `aloelite-wasm` is the browser surface, and `aloelite-extism` is an Extism plug-in that puts the engine in a sandbox any language can call. The conformance suite is what holds the two implementations to one behaviour, and `doc/BENCHMARKS.md` measures them against each other.
- **Drive manager** (`manager/`) — an HTTP API + web UI with two frontends per volume: **direct** (a held engine session serving the browser file explorer — no FUSE, no privileges, runs anywhere Python does) and **FUSE** (volumes exposed as directories for Docker/Podman consumers). Filesystem files can be imported and exported through the WebUI.

Reserved but not yet realized:
- cryptographic verification of the node tree (Merkle structure over content and placement)
- content-defined chunking
- key rotation
- graph-shaped namespaces beyond the default hierarchical tree
- and node metadata encryption (currently plaintext in the SQLite schema. (see [Security Notes](#security-notes)))

## Python API

```python
from aloelite.aloelite import Aloelite
from aloelite.types import WriteMode, Whence

with Aloelite("photos.sqlite") as fs:
    # Mount by name; create=True bootstraps the volume on first run.
    # (Volumes can also be managed explicitly: create_volume / list_volumes /
    #  resolve_volume_name, then mount by id.)
    with fs.mount("photos", create=True) as m:
        m.put("/hello.txt", b"hi")          # create-or-replace, one atomic op
        m.put("/hello.txt", b"hi again")    # replace
        m.put("/log.txt", b"x\n", append=True)  # append (creates if missing)

        m.mkdir("/2024/trip", parents=True, exist_ok=True)  # mkdir -p

        for e in m.list("/"):
            print(e.path)                   # full path, stamped at fetch time

        m.create_container("/2024")
        m.set_metadata("/2024", {"year": "2024", "album": "trip"})
        m.create_entry("/2024/caption.txt", b"a sunset")

        with m.open_write("/note.txt") as w:
            w.write(b"hello ")
            w.write(b"world")

        print(m.read_all("/note.txt"))   # -> b"hello world"

        with m.open_read("/note.txt") as r:
            head = r.read(5)
            r.seek(-5, Whence.END)
            tail = r.read()

        m.write_range("/note.txt", 6, b"WORLD")  # atomic in-place overwrite
        m.truncate("/note.txt", 5)               # -> b"hello"

        m.rename("/note.txt", "readme.txt")
        m.move("/readme.txt", "/2024/readme.txt")
        m.copy("/2024", "/backup")
        m.remove_recursive("/backup")

    fs.prune()
    print(fs.health_check())   # -> [] when consistent
```

### Encryption

```python
PIN = b"correct-horse-battery-staple"

with Aloelite("vault.sqlite") as fs:
    # create=True with a pin creates the volume encrypted; encryption is
    # decided once, at creation (Argon2id key derivation, ChaCha20-Poly1305).
    with fs.mount("vault", pin=PIN, create=True) as m:
        m.create_entry("/secret.txt", b"eyes only")
        print(m.read_all("/secret.txt"))   # -> b"eyes only"

    # Wrong PIN is rejected at mount time (not at read time)
    from aloelite import errors
    try:
        fs.mount("vault", pin=b"wrong")
    except errors.BadKey:
        print("wrong PIN rejected ✓")

    # Durable mounts (records, not sessions) are listable and re-attachable:
    for info in fs.list_mounts():
        print(info.id, info.mount_path, info.state.value)
```

Encryption is invisible at the `Mount` API level. Use `enc_mode="random"` to trade chunk deduplication for zero equality leakage.

### Pathlib-Style Interface

The easiest way to work with files inside a volume. No FUSE required. Any `Mount` doubles as a path root:

```python
from aloelite.aloelite import Aloelite

with Aloelite("photos.sqlite") as fs:
    vol = fs.create_volume("photos")

    with fs.mount(vol.id) as m:
        docs = m / "docs"                        # Mount / str -> AloelitePath
        docs.mkdir(parents=True, exist_ok=True)

        note = docs / "note.txt"
        note.write_text("hello world")
        print(note.read_text())                  # -> "hello world"

        with (docs / "big.bin").open("wb") as w: # bounded-memory streaming
            w.write(b"chunk " * 100_000)

        for child in docs.iterdir():
            print(child, child.stat().size)

        for txt in m.path("/").rglob("*.txt"):   # '*' and '**' globbing
            print(txt)

        note.set_metadata({"author": "mg"})      # NODE-6 metadata
        note.copy("/docs/note.bak")
        note.rename("/docs/renamed.txt")         # full move, returns new path
```

`AloelitePath` is pure sugar over the `Mount` API — it adds nothing to the contract, so everything above is atomic, deduplicated, and encryption-transparent exactly like the underlying operations.

## Mount API

Everything in Aloelite goes through one interface: the **Mount API**.
It is defined once, language-neutrally, in `config/mount-api.yaml`, and
implemented in `aloelite/operations.py` (the Python reference). The CLI,
FUSE driver, drive manager, and pathlib wrapper are all thin consumers
of the same operations — there is no second path into the file.

The mental model is four nouns:

- A **volume** is a filesystem tree inside the file (one file can hold many).
- A **mount** is a durable access point into a volume — all reads and
  writes are brokered through one.
- Below that, a volume is made of **nodes** (files and directories) and
  **edges** (placements) — you rarely touch these directly, but they are
  why moves are cheap and history is recoverable.

Every operation you see in the Python examples below (`put`, `list`,
`move`, `open_write`, ...) is a Mount API operation. The CLI exposes the
same verbs; FUSE translates kernel calls into them. Learn the API once
and every interface is familiar.

`config/mount-api.yaml` is not documentation that can drift: the error
set, enums, records, and operation list are asserted against the Python
projection by `tests/test_spec_projection.py`, so adding an operation
without declaring it fails the build.

The contract a *second* implementation needs lives in `conformance/`:

- `conformance/scenarios/` — operation sequences and the state they must
  produce, as data. Every implementation runs the same scenarios from
  its own runner instead of hand-translating another language's tests.
- `conformance/vectors/` — fixed inputs to exact bytes, pinning content
  addressing, chunking, and the ENC-2 key ladder. This is what lets a
  port be written independently and still be known to interoperate.

Python's runners are `tests/test_conformance_suite.py` and
`tests/test_format_vectors.py`. See `conformance/README.md` for the
scenario format.

## Command line

Mount API usage from the command line

```bash
# installed with `pip install aloelite`

aloelite -f notebook.fs volumes
aloelite -f notebook.fs ls -l /
aloelite -f notebook.fs put report.pdf /docs/report.pdf
cat log | aloelite -f notebook.fs put - /logs/today --append
aloelite -f notebook.fs get /docs/report.pdf -   # to stdout
aloelite -f notebook.fs put -r ./project /code   # a whole tree in
aloelite -f notebook.fs get -r /code ./restored  # a whole tree out
aloelite -f notebook.fs mkdir -p /a/b/c
aloelite -f notebook.fs mv /a.txt /docs/a.txt
aloelite -f notebook.fs rm -r /old
aloelite -f notebook.fs cat /docs/report.pdf
aloelite -f notebook.fs cp /docs/report.pdf /backup/report.pdf   # dedup: near-free
aloelite -f notebook.fs stat /docs/report.pdf
aloelite -f notebook.fs tree /
aloelite -f notebook.fs prune --vacuum
aloelite -f notebook.fs mounts # List Mounts (ACC-1a)
aloelite -f notebook.fs status # The store's state, for a monitoring service
aloelite --pin -f notebook.fs volume create vault   # explicit (encrypted) volume
aloelite -f notebook.fs volume ls                   # alias of `volumes`
aloelite -f notebook.fs volume delete vault         # destroy a volume and everything in it
aloelite --version
```

`volume delete NAME` has no undo. The other volumes of the file are
untouched. A volume that is still mounted is refused; `--force` deletes
it anyway and ends its mounts. `prune --vacuum` then returns the space
to the file system.

`status` is for a host that runs no drive manager, such as one with
`aloelite-fuse` alone. It prints each volume and the sessions on it, and
its exit code is the state: 0 ok, 3 degraded (a session is held by a
process that is gone, or its lease has run out), 1 down (the store is
missing or does not open). `--json` prints the same as one line of JSON,
and `--prom` as Prometheus text for node_exporter's textfile collector.
It works on a database server's URL as on a file.
`aloelite/config/cli.yaml` (`status`) has both formats.

Running `aloelite -f FILE` with no command creates the file on first
run (bootstrapping a default volume named `main` — encrypted if a
`--pin*` flag is given, plain otherwise) and prints a status summary on
later runs.

Quick one-liners write stdin without a subcommand:

```bash
echo "hello" | aloelite -f notebook.fs --in /file.txt       # create/overwrite
echo "more"  | aloelite -f notebook.fs --append /file.txt   # append (creates)
```

`put -r` and `get -r` move whole trees, one file at a time (bounded
memory — nothing is staged). The destination follows `cp -r`: an
existing container (`put`) or directory (`get`) receives the source
*inside* it as `DST/<name>`; anything else becomes the tree's new root.

```bash
aloelite -f notebook.fs put -r ./project /code    # /code is the tree
aloelite -f notebook.fs mkdir /backup
aloelite -f notebook.fs put -r ./project /backup  # /backup/project
aloelite -f notebook.fs get -r /code ./restored
```

Empty directories survive the round trip. Symlinked files are copied by
content; symlinked directories are skipped (never descended, so a cycle
cannot hang the transfer), as is anything that is not a regular file —
each skip is named on stderr and counted in the one-line summary. These
are CLI conveniences: the loop lives in the CLI, and every step is an
ordinary single-node Mount API call.

`aloelite fuse ...` and `aloelite web ...` delegate to `aloelite-fuse`
and `aloelite-web`, so one command covers every interface (a helpful
message appears if the FUSE extra isn't installed).

Maintenance lives in `aloelite-admin` (alias: `aloelite admin`) — it
operates on volumes, keys, and the file itself, where the main CLI
operates on files inside volumes:

```bash
aloelite-admin -f notebook.fs pin change     # rotate a PIN (data untouched)
aloelite-admin -f notebook.fs snapshot friday          # in-place fork
aloelite-admin -f notebook.fs export backup.fs         # volume -> another file
aloelite-admin -f backup.fs import notebook.fs         # the same, other way
aloelite-admin -f notebook.fs verify --deep  # integrity-check every chunk
aloelite-admin -f notebook.fs health         # structural consistency check
aloelite-admin -f notebook.fs info           # one-screen file dossier
```

An encrypted volume's content is readable only through its key record:
five values in the file that, with the PIN, give the volume's key. The file
keeps the record twice and checks one against the other, and `key` keeps a
third copy outside the file. An export is useless without the PIN.

```bash
aloelite -f notebook.fs -v vault key export vault.key  # the key record, to a file (0600)
aloelite -f notebook.fs -v vault key repair            # put the file's own copy back
aloelite -f notebook.fs -v vault key import vault.key  # put an export back
aloelite -f notebook.fs -v vault key log               # every write of the key record
```

`key repair` and `key import` ask for the PIN and change nothing unless it
opens the record they are about to write. An export taken before a PIN
change opens with the PIN of that time.

note: Set `ALOELITE_FILE` env var to skip `-f` entirely (`export ALOELITE_FILE=notebook.fs`).


`-v NAME_OR_ID` selects a volume (name, or uuid7 with/without dashes);
omit it when the file holds exactly one. Encrypted volumes take the same
`--pin` / `--pin-file` / `--pin-env` flags as `aloelite-fuse`; a bare
`--pin` (no value; place it before the subcommand, followed by another
flag, e.g. `aloelite --pin -f file.fs ls /`) prompts via getpass, and an
encrypted volume with no pin flag prompts interactively too. Pin flags
against an unencrypted volume are rejected up front with a pointed
error. When a prompted PIN *creates* a volume, it is asked for twice
(confirmation), since a mistyped creation PIN is unrecoverable. A new PIN
that is empty is refused, whichever flag it came from.


## FUSE

Mount an Aloelite volume as a regular directory (Linux, requires `fuse3`):

```bash
# Plain volume (--create bootstraps a missing volume; a typo'd name errors instead)
aloelite-fuse photos.sqlite photos /mnt/photos --create

# Encrypted volume — three ways to supply the PIN
aloelite-fuse vault.sqlite vault /mnt/vault --pin "my secret"
aloelite-fuse vault.sqlite vault /mnt/vault --pin-file ~/.vaultpin
aloelite-fuse vault.sqlite vault /mnt/vault --pin-env VAULT_PIN

# Unmount
fusermount3 -u /mnt/photos
```

The FUSE driver uses bounded-memory I/O throughout — a 15 GB copy does not buffer in RAM. Sequential writes stream one chunk at a time; random access (O_RDWR, partial overwrites, truncation) buffers only the dirty byte ranges and commits them as atomic in-place writes on fsync/release. Handlers are hardened: an unexpected error returns EIO to the caller rather than detaching the mount.

### Running applications on a mounted volume

Ordinary applications work on a mounted volume unmodified. Aloelite has
been validated backing a mail server (docker-mailserver) and a full git
workflow — clone, push, gc, packfile reads, executable hooks — directly
on a mount. SQLite databases run in WAL mode and in rollback-journal
mode, with several processes on one database (see Troubleshooting for
the settings a database wants). Hard links and shared-writable mmap
work; `doc/COMPATIBILITY.md` has the full table and the tests behind it.

One limit remains: file locks and shared mappings are arbitrated per
mount. Programs that share a database, or any other file they lock or
map, must all reach it through the same mount.

## PostgreSQL

Either engine can keep a volume store in a PostgreSQL database
(14 or later) instead of a file. Give a `postgresql://` URL wherever a
file path goes:

```bash
pip install 'aloelite[postgres]'
aloelite -f postgresql://user@host/dbname volume create photos
aloelite-admin -f photos.sqlite -v photos export postgresql://user@host/dbname
```

```python
with Aloelite("postgresql://user@host/dbname") as fs:
    ...
```

The store is the same tables in the same schema era, so `export` moves a
volume between a file and a database in either direction. Writers take
turns, as they do on a file, and both engines can work on one store.

The Python engine needs the `postgres` extra. The Rust `aloelite` takes
the URL as it is, and connects without TLS. The drive manager and
`aloelite-fuse` work on files only.

## MariaDB

Either engine can also keep a volume store in a MariaDB database
(10.6 or later; MySQL is not supported). One database holds one store:

```bash
pip install 'aloelite[mariadb]'
aloelite -f mariadb://user:password@host/dbname volume create photos
aloelite-admin -f photos.sqlite -v photos export mariadb://user:password@host/dbname
```

A server on a unix socket is `mariadb://user@/dbname?unix_socket=/path`.
The Python engine needs the `mariadb` extra. Everything said of a
PostgreSQL store holds here, with two limits of its own: a name is at
most 255 characters, and a chunk must fit the server's
`max_allowed_packet`.

## SQL Server

Either engine can also keep a volume store in a SQL Server 2025
database, and the Python engine in an Azure SQL database. One database
holds one store:

```bash
pip install 'aloelite[mssql]'
aloelite -f mssql://user:password@host/dbname volume create photos
aloelite -f 'mssql://user:password@name.database.windows.net/dbname?ssl_ca=system' ls /
```

`?ssl_ca=system` encrypts the connection and verifies the server against
the authorities the host trusts, which Azure SQL requires;
`?ssl_ca=/path/ca.pem` verifies against a CA of your own. Without either,
nothing on the connection is encrypted, the password included. Everything said
of a PostgreSQL store holds here, with limits of its own: a name is at
most 1020 bytes, and two extended attributes of one file may not differ
only in trailing spaces. The Rust `aloelite` connects without TLS and
refuses `?ssl_ca=`, so it does not reach Azure SQL.

## WebDAV

Mount a volume as a network drive from any OS — no FUSE, no privileges, no
kernel module. The WebDAV frontend is a **peer of FUSE**, not a layer on it: it
consumes the same ops API the browser UI does, so it runs anywhere the manager
runs, including Windows and macOS hosts where FUSE was never an option.

It is off by default — a second write-capable surface on a volume does not
appear by accident. The host asks for it at start-up, and it is then turned on
for a drive (the drive's menu in the web UI) or for one volume (its Info card):

```bash
aloelite-web --webdav                  # or ALOELITE_WEBDAV=1

# Linux
sudo mount -t davfs http://127.0.0.1:8080/dav/<volume-id> /mnt/vault

# Anywhere, and the best experience today (no locking required)
rclone mount :webdav:/ /mnt/vault --webdav-url http://127.0.0.1:8080/dav/<volume-id>

# Windows (off loopback this needs TLS and a machine-trusted certificate)
net use Z: http://127.0.0.1:8080/dav/<volume-id>
```

Encrypted volumes authenticate with HTTP Basic where **the password is the
PIN** — proving it also unlocks the volume. Basic sends that PIN on every
request, so serving WebDAV off loopback **requires TLS** (`--tls-self-signed`,
or `--tls-cert`/`--tls-key` for a certificate your clients already trust); the
manager refuses rather than putting the PIN on the wire in the clear.

**RFC 4918 compliance class 2** — `LOCK`/`UNLOCK`, Depth 0 and infinity,
exclusive write locks — so Finder and Explorer mount read-write rather than
read-only or failing at first save. Ranged `GET`, `If-Match`/`If-None-Match`
and `If-Range` are supported, so clients can seek, resume safely, and avoid
lost updates.

See [doc/WEBDAV.md](https://github.com/Aloecraft-org/aloelite/blob/main/doc/WEBDAV.md)
for per-client detail, the TLS story, and how locking is built. Note the
desktop-client behaviour there is derived from vendor documentation, not from
a Windows or macOS runner in CI.

## Drive Manager

The drive manager serves Aloelite volumes over an HTTP API, with a web UI
at `/`. Each volume is served by one of two frontends:

- **Direct** — the manager holds a live engine session and the browser file
  explorer talks straight to the Mount API. No FUSE, no privileges, no
  container; runs anywhere Python does (including WSL). This is the
  lowest-commitment way to use Aloelite: install, run, open a browser.
- **FUSE** — the volume is exposed as a plain directory that other containers
  bind-mount (Linux; typically run as the privileged container below).

### Run (direct only — no FUSE, no container)

```bash
aloelite-web
```

That's the whole setup: direct mode, bound to `127.0.0.1:8080`, data in
`~/.aloelite`. No sudo, no directories to prepare. Flags (see
`aloelite-web --help`): `-p/--port`, `--host`, `--root`, `--webdav`,
`--tls-self-signed` / `--tls-cert` + `--tls-key`, and `--fuse` to also
mount drives on this host (needs fuse3 and `pip install 'aloelite[fuse]'`,
no root; mounts go under `mounts` in the data directory, or under the
folder `--mount-dir PATH` names); the matching `ALOELITE_*` environment
variables are honored when a flag is absent.
The manager API has no authentication — keep the default loopback bind
and put a reverse proxy with auth in front if you need remote access.

Open `http://localhost:8080`: **New drive** creates a filesystem file
with the volumes you list (one, `main`, unless you change it) and opens
it. Drag files
in (with upload progress), preview images, PDFs, and text in place,
rename/move/copy from each row, **Export drive** from a drive's menu to
take its `.sqlite` file with you, and **Import** any Aloelite file to pick up
where you left off. Encrypted volumes prompt for their PIN when opened.

### Run (container, with FUSE provisioning)

```bash
# Host directories (once)
sudo mkdir -p /aloelite-root /mnt/aloelite

docker run -d --privileged \
  -v /aloelite-root:/aloelite-root \
  -v /mnt/aloelite:/mnt:rshared \
  --device /dev/fuse \
  -p 8080:8080 \
  ghcr.io/aloecraft-org/aloelite
```

`/aloelite-root` holds the backing SQLite files and persists across restarts. `/mnt/aloelite` is the host-visible mount root; FUSE mounts inside the container propagate here via `rshared`. `--privileged` (or at minimum `CAP_SYS_ADMIN`) is required for FUSE mounts; direct-mode volumes work in this container too.



### API

| Method | Path | Description |
|---|---|---|
| `POST` | `/volumes` | Create a volume (`fs_id` adds it to an existing file; omitted creates a new file) |
| `GET` | `/volumes` | List all volumes |
| `DELETE` | `/volumes/<id>` | Delete a volume and everything in it (detaches and unmounts first; the drive stays, also without volumes) |
| `POST` | `/volumes/<id>/mount` | Mount a volume (`{"mode": "direct"}` opens a direct session instead of FUSE) |
| `DELETE` | `/volumes/<id>/mount` | Unmount a volume |
| `GET` | `/volumes/<id>/mount` | Mount status |
| `GET` | `/volumes/<id>/mounts` | List durable engine mounts in the volume file (`?all=1` includes retired) |
| `GET` | `/volumes/<id>/info` | A volume's properties: drive, encryption, chunk size, retention |
| `PATCH` | `/volumes/<id>/info` | Change its retention (`retention`, `retention_on_delete`); removes nothing |
| `POST` | `/volumes/<id>/prune` | Free up space: remove what is beyond the volume's retention |
| `POST` | `/volumes/<id>/pin` | Change an encrypted volume's PIN (`pin`, `new_pin`) |
| `GET` | `/volumes/<id>/stat` | Backing file metadata (size, mtime) |
| `GET` | `/volumes/<id>/export` | Checkpoint + stream the SQLite file |
| `POST` | `/volumes/<id>/checkpoint` | Run `WAL_CHECKPOINT(TRUNCATE)` |
| `GET` | `/volumes/<id>/files?path=/` | List a directory in a mounted volume |
| `GET` | `/volumes/<id>/files/download?path=/f` | Download a file, whole or one byte `Range` of it |
| `POST` | `/volumes/<id>/files/upload?path=/dir` | Upload a file (multipart field `file`) |
| `POST` | `/volumes/<id>/files/mkdir?path=/dir` | Create a directory |
| `DELETE` | `/volumes/<id>/files?path=/f` | Delete a file or directory (recursive) |
| `POST` | `/volumes/<id>/files/transfer` | Rename, move, or copy (`{"op": "move"\|"copy", "src", "dst"}`) |
| `GET` | `/filesystems` | List filesystem files with their volumes (nested) |
| `POST` | `/filesystems` | Create a filesystem file with the volumes it starts with (`display_name`, `volumes`, `chunk_size`) |
| `DELETE` | `/filesystems/<id>` | Delete a filesystem file and every volume in it |
| `PATCH` | `/filesystems/<id>` | Rename a filesystem file (`display_name`) |
| `GET` | `/filesystems/<id>/export` | Checkpoint + stream the file, named by `display_name` |
| `POST` | `/filesystems/import` | Upload an Aloelite `.sqlite` file and register its volumes (multipart field `file`) |
| `GET` | `/session` | Whether sign-in is on, and who this client is signed in as |
| `POST` | `/session` | Sign in (`username`, `password`) |
| `DELETE` | `/session` | Sign out |
| `GET` | `/users` | List users (admins) |
| `POST` | `/users` | Add a user (admins) |
| `PATCH` | `/users/<name>` | Change a password or the admin role |
| `DELETE` | `/users/<name>` | Remove a user (admins) |
| `GET` | `/events` | What was done through the manager and by whom, newest first (`?before=`, `?kind=`, `?volume=`) |
| `GET` | `/policy` | What the host lets the caller do, and whether it can make a FUSE mount (`host_mount`) |
| `GET` | `/s3` | What the S3 frontend serves, and what it did for each volume since the manager started |
| `GET` | `/health` | Preflight results and warnings |
| `GET` | `/health/live` | Probe: the drive manager answers |
| `GET` | `/health/ready` | Probe: it can do its job (200, or 503 when down) |
| `GET` | `/health/detail` | Probe: the state of drives, volumes, mounts, frontends, disk and replication |
| `GET` | `/health/metrics` | The same as Prometheus text (with `metrics.enabled`) |
| `GET` | `/` | The Drive Manager web UI |
| `GET` | `/admin` | Redirects to `/` (where the UI used to live) |

Mounting with `{"persist": true}` makes a FUSE mount survive container
restarts (auto-mount at startup). Encrypted volumes additionally need
`"pin_env"` or `"pin_file"` naming where the PIN is read from at each
startup — the PIN itself is never stored. An explicit unmount revokes
the persist flag. Direct sessions end with the manager process, so
`persist` with `"mode": "direct"` is rejected; attach the volume again
from the web UI after a restart.

```bash
# Create and mount
curl -s -X POST http://localhost:8080/volumes \
  -H 'Content-Type: application/json' \
  -d '{"name": "myphotos"}' | tee /tmp/vol.json

VID=$(jq -r .id /tmp/vol.json)
curl -s -X POST http://localhost:8080/volumes/$VID/mount \
  -H 'Content-Type: application/json' -d '{}'

# The volume is now a plain directory on the host
ls /mnt/aloelite/$VID

# Consume from another container
docker run --rm -v /mnt/aloelite/$VID:/data alpine ls /data

# Backup: poll stat, export on change
curl -s http://localhost:8080/volumes/$VID/stat | jq
curl -s http://localhost:8080/volumes/$VID/export -o snapshot.sqlite

# Encrypted volume
curl -s -X POST http://localhost:8080/volumes \
  -H 'Content-Type: application/json' \
  -d '{"name": "vault", "encrypted": true, "pin": "correct-horse"}'
# Mount with: -d '{"pin": "correct-horse"}'
```

The export endpoint runs `WAL_CHECKPOINT(TRUNCATE)` before streaming, producing a complete self-contained SQLite file with no accompanying WAL. The volume does not need to be unmounted to export — SQLite's read consistency guarantees a coherent snapshot regardless of active writes.

The web UI at `/` calls a filesystem file a **drive**. The rail on the left
lists each drive with its volumes, and the rest of the page is the **file
explorer** for the open folder: breadcrumbs, a list or a grid,
drag-and-drop upload (folders included), download, create, rename, move and
delete. Choosing a volume **attaches** it, which is this browser's own
connection to the volume, asking for the PIN first when it is encrypted.
**+ New** creates a volume or imports any Aloelite file; a drive's
three-dot menu renames it or downloads the `.sqlite`. Operator features
(FUSE mount, checkpoint, stat, and the list of who is attached) are in each
volume's three-dot menu. Explorer operations go through the direct engine
session (or the live FUSE mountpoint for FUSE-fronted volumes), so plain
and encrypted volumes behave identically once attached.
`manager/ui-spec.yaml` is the page's spec.

### Backup Sync Pattern

```
loop:
    poll GET /volumes/<id>/stat
    if mtime > last_known_mtime:
        GET /volumes/<id>/export  →  write to temp file  →  rename into place
        last_known_mtime = mtime
    sleep(interval)
```

The rename into place is atomic; a failed export leaves the previous replica intact.

## Security Notes

**Chunk data** is encrypted at the storage boundary (ChaCha20-Poly1305, Argon2id key derivation). The SQLite file is opaque without the PIN.

**Node metadata** (paths, timestamps, node IDs, directory structure) is stored in plaintext in the SQLite schema. An observer with access to the file can read the filesystem tree even without the PIN. For sensitive deployments, place the backing file on an encrypted volume (LUKS, encrypted home directory, etc.) or use the `pack` primitive to seal a subtree before transport.

Without a configured admin the drive manager has no sign-in and is intended for trusted networks. PINs are transmitted in request bodies and never logged or persisted; the derived key is held only for the duration of the mount session.

**Sign-in.** Naming an admin turns sign-in on for the web UI and the JSON API:

```yaml
# drive-manager.yaml in the data directory, or --config PATH
admin:
  username: admin
  password_hash: "scrypt$15$8$1$..."   # printed by: aloelite-web --hash-password
```

The admin adds and removes users in the web UI. Every signed-in user can use every volume (an encrypted one still asks each browser for its PIN), and the username is recorded on each engine mount as its principal. Sign-in off loopback requires TLS, for the reason WebDAV does. WebDAV and S3 keep their own credentials. `manager/config.py` lists every setting and its environment variable.

**Host policy.** Whoever runs the drive manager decides what its clients may do, in the same file:

```yaml
policy:
  create_drive: admins     # everyone (the default), admins or nobody
  import_drive: admins
  download_drive: nobody
  max_upload_size: 2G      # one upload: a file into a volume, or a drive being imported
  max_drive_size: 50G      # the largest a drive's file may grow
  volume_settings: admins  # who may change a volume's retention, and its PIN
  chunk_size_max: 4M       # the largest chunk size a new volume may be given
```

The API refuses what the policy rules out, and the web UI does not offer it. Adding a volume to a drive that exists is not creating a drive. `admins` needs sign-in. The upload limit does not cover WebDAV, S3 or a FUSE mount. The drive limit covers the web UI, WebDAV and S3, and not a FUSE mount: a write the drive has no room for is refused and undone. Deleted files and earlier versions count toward it until the volume is pruned.

**A volume's settings.** "Info" in a volume's menu shows what the volume is (its drive, encryption and chunk size, which are fixed) and its retention: how many versions are kept per file, and per deleted file. Changing retention removes nothing. "Free up space" on the same card prunes the volume, which is what removes the versions and deleted files beyond retention and gives their room back. An encrypted volume's PIN is changed there too, with the current PIN. A new volume's chunk size is chosen when it is created, from 4 KiB to 16 MiB unless `policy.chunk_size_min` and `policy.chunk_size_max` say otherwise.

**Monitoring.** `GET /health/live` says the drive manager answers and `GET /health/ready` that it can do its job; both are open to anyone and name no path. `GET /health/detail` lists every drive, volume, mount and frontend, the disk, and replication, with a reason for each thing wrong. The drive manager is `down` (ready answers 503) when it cannot work at all, and `degraded` (ready stays 200) when something a person set up is not working: a drive's file is missing or unreadable, a mount's process died, a session is held by a process that is gone, the disk is nearly full, the TLS certificate is about to expire, or a watched bucket has gone too long without a write. A detached volume is neither. `manager/api-spec.yaml` has every field and reason.

```yaml
health:
  token: "a-long-random-string"   # with sign-in on, a monitor sends it as Authorization: Bearer
  cache_seconds: 10               # how long one picture of the drives is reused
  disk_free_min: 10               # percent free under the data directory; 0: never degraded
  tls_days: 14                    # days of notice before the certificate expires; 0: none
metrics:
  enabled: true                   # serve Prometheus text at /health/metrics
  per_volume: false               # one series per volume as well
replication:
  watch: "backups=1h, logs=15m"   # buckets a replica writes to, and the longest each may be quiet
  litestream_metrics: http://127.0.0.1:9090/metrics   # a litestream on this host that replicates drive files
```

With sign-in on, detail and metrics are for an admin or for whoever sends `health.token`. Aloelite does not replicate anything itself: `replication.watch` notices when a replica that writes to it through S3 has stopped, and `replication.litestream_metrics` reports what a litestream beside it says of each drive file, which is its sync errors and sizes and not its lag. On a host with no drive manager, `aloelite status` (above) gives the same states for one store.

**Events.** The drive manager records what is done through it (sign-ins, and drives and volumes being created, attached, mounted, renamed, downloaded or deleted) with the signed-in user's name, and shows it on the Events page. It does not see changes to single files, or anything done through a FUSE mount, WebDAV or S3.

## Performance

Measured by `python -m bench`, which CI runs on every push and publishes to
the job summary. Every row is reported per frontend — the library API, both
FUSE daemons, both `aloelite` binaries — and per volume mode. Full method,
caveats and the rows themselves are in
[Benchmarks](https://github.com/Aloecraft-org/aloelite/blob/main/doc/BENCHMARKS.md);
the shape of the answer is:

**Good at** repeated data (a template-cloned tree stores one copy), cheap
versions (a one-byte edit to a large file costs one chunk, not a file),
surviving `kill -9` (6,993 confirmed files across 48 crash rounds, none lost
or corrupt — through the library and through either killed FUSE daemon), and maintenance that does not grow
with the volume (unlock and `change_pin` are flat).

**Costs** a multiple of raw file I/O on sequential throughput and per-operation
on small files — the price of a content-addressed pool inside a transactional
database. Encryption is close to free on top of that.

**Costs** on directory operations are what a path resolved through SQL costs,
and no longer grow with directory size: at 10,000 entries a `stat` is 12x
ext4 and a full listing 29x, both flat or linear. Getting there took a
schema era — era 3 materialises `edge.name` so a child lookup is a covering
index seek — and a rewrite of the listing view's visibility rule as a window
function.

**Two implementations, one format.** A volume written by either `aloelite`
binary reads correctly in the other, plain and encrypted. The Rust CLI starts
in 1.6 ms against Python's 173 ms, which is most of the difference for
one-shot commands.

Opening a file written by an older build migrates it to schema era 6 in
place; a file it has touched is not readable by an era-5 build.

## Design Background

The original design abstract and discussion, from which doc/requirements.md was authored.

### Abstract

This document specifies the design of a portable filesystem implemented on top of SQLite. The system models a filesystem as a small set of relational primitives (i.e. nodes, edges, volumes, and mounts) rather than as a fixed on-disk layout, deferring byte packing, page management, and durability to SQLite's mature storage engine. It is deliberately interface-agnostic: it presents a coherent internal model of files, directories, placement, and access without committing to any single external protocol, while remaining structurally amenable to exposing one (WebDAV, FUSE, or others) in the future. The design favors a hierarchical tree as its default arrangement but encodes that hierarchy as a relaxable constraint rather than a structural assumption, leaving a clear path toward a more general graph-shaped namespace. Supporting concerns (e.g. content storage, archival, and verifiable modification) are accommodated as first-class parts of the model even where their full implementation is staged for later.

### Discussion

The motivation for building on SQLite is portability and reach. A filesystem expressed as a SQLite database is a single, self-describing file that can be opened, moved, and inspected anywhere SQLite runs, which is nearly everywhere, and it inherits decades of work on storage layout and transactional integrity for free. The cost of that choice is that the filesystem's structure must be expressed relationally; the contribution of this design is a set of primitives that do so cleanly while keeping future capabilities reachable rather than precluded.

The model separates four concerns that filesystems often conflate. A *node* is an identity: a file (Entry) or a directory (Container), bearing a stable time-ordered identifier and its own name. An *edge* is a placement: a directed, immutable relationship that situates a node beneath a container within a particular volume. A *volume* is an origin: the root to which a coherent tree of placements ultimately refers. A *mount* is an access context: a durable, volume-bound access point, anchored at an explicit node, through which operation on the filesystem is brokered. Holding these four apart is what gives the design its flexibility. Because a node's name and existence are independent of where it sits, the same node can in principle be reachable from more than one place, which is the seam through which links, mounts, and an eventual graph layout enter without disturbing the core. Because placement lives in immutable edges, every structural change is expressed as the creation of a new edge rather than the mutation of an existing one, which keeps the history of where things have been available and gives later features (e.g. ordering, verification, recovery) a stable substrate to build on. Because origins are modeled explicitly rather than inferred, the boundary of a volume is a real, referenceable thing rather than a convention. And because access is brokered through mounts rather than ambient, the system has a concrete answer to a question filesystems usually answer with the operating system: who holds a handle, who holds a lock, and what to reclaim when a session ends.

File contents are held apart from node metadata, so that traversing and resolving the namespace touches only small, frequently-accessed rows and never drags large payloads along. Reading and writing a whole file is an atomic operation in the ordinary case, with a streaming, descriptor-like access path for large or incremental I/O. That access path is mediated by mounts: because the filesystem has no native notion of a process, a mount stands in as the session identity that holds open handles and locks, and locks are scoped to the mount that acquired them, so that ending a session has a well-defined effect on everything it held. This advisory locking coexists with rather than commandeers SQLite's own transactional concurrency. Archival packs a subtree into a portable serialized form within the safety of a single transaction, so that the act of consolidating data cannot lose it. And the design reserves room for cryptographic verification of modification (e.g. a Merkle structure over the tree) by ensuring that mutations flow through a single, well-defined path where such bookkeeping can later be attached. None of these later-stage capabilities is fully realized in the first iteration; the purpose of the model described here is to make each of them an addition rather than a redesign.
