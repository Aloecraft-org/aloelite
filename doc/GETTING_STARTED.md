# Getting Started

<div align="center">

<img src="https://raw.githubusercontent.com/Aloecraft-org/aloelite/refs/heads/main/doc/aloelite.png" style="height:96px; width:96px;"/>

**Aloelite SQLite Filesystem**

[Overview](/README.md) | **Getting Started (This Document)** |  [Frequently Asked Questions](/doc/FAQ.md) 

[Troubleshooting](/doc/TROUBLESHOOTING.md) | [Requirements Spec](/doc/REQUIREMENTS.md) | [Encryption Spec](/doc/ENCRYPTION.md) | [Benchmarks](/doc/BENCHMARKS.md) | [Roadmap](/doc/ROADMAP.md)
</div>

## Getting Started with Aloelite

Aloelite is a filesystem inside a single SQLite file. Files, folders,
metadata, and content all live in one portable file you can copy, back up,
or open anywhere.

Here's the whole idea in a few lines of Python:

```python
from aloelite import Aloelite

with Aloelite("notebook.fs") as fs:
    with fs.mount("myfiles", create=True) as m:
        m.put("/hello.txt", b"hello world")
        print(m.read_all("/hello.txt"))
```

That's it — `notebook.fs` is now a real filesystem with one file in it.
You don't need to touch Python again after this page if you don't want to.

---

## Pick your way in

There are several ways to use Aloelite. They all operate on the same file
format, so you can mix them freely — create a volume in Python, browse it
from the command line, mount it with FUSE for another app.

| You want to... | Use | Jump to |
|---|---|---|
| Script it, or use it inside an app | **Python API** | [Python](#python) |
| Work with files from the shell | **CLI** (`aloelite`) | [CLI](#cli) |
| Let *any* program use it as a normal folder | **FUSE** (`aloelite-fuse`) | [FUSE](#fuse) |
| Provide persistent volumes to Docker/Podman containers | **Drive Manager** in a container | [Drive manager](#drive-manager) |
| Manage volumes and browse files from a browser | **Drive Manager** web UI (`aloelite-web`) | [Web UI](#web-ui) |

**Two words you'll see everywhere:**

- A **volume** is a filesystem tree inside the file. One file can hold
  several volumes, each with its own root (and optionally its own
  encryption).
- A **mount** is your access point into a volume. All reading and writing
  goes through a mount.


---

## Python

Install:

```bash
pip install aloelite
```

Create, write, read:

```python
from aloelite import Aloelite

with Aloelite("notebook.fs") as fs:
    # create=True makes the volume on first run; later runs just open it
    with fs.mount("myfiles", create=True) as m:
        m.mkdir("/docs/2026", parents=True, exist_ok=True)
        m.put("/docs/2026/notes.txt", b"first note\n")
        m.put("/docs/2026/notes.txt", b"more\n", append=True)

        for entry in m.list("/docs/2026"):
            print(entry.path)

        print(m.read_all("/docs/2026/notes.txt"))
```

If you prefer pathlib style, any mount doubles as a path root:

```python
        note = m / "docs" / "2026" / "notes.txt"
        print(note.read_text())
        for txt in m.path("/").rglob("*.txt"):
            print(txt)
```

Large files stream with bounded memory:

```python
        with m.open_write("/big.bin") as w:
            for chunk in produce_chunks():
                w.write(chunk)
```

### Encryption

Pass a PIN when the volume is created, and again whenever you mount it:

```python
PIN = b"correct-horse-battery-staple"

with Aloelite("vault.fs") as fs:
    with fs.mount("vault", pin=PIN, create=True) as m:
        m.put("/secret.txt", b"eyes only")
```

The PIN is only used at mount time and never stored. Encryption is
decided once, at creation — make sure the PIN is there on the *first* run.

---

## CLI

The `aloelite` command works on any Aloelite file. The fastest possible
start is the bare command:

```bash
aloelite -f notebook.fs        # first run: creates the file + a default
                               # volume named 'main'; later runs: status
aloelite -f notebook.fs --pin  # same, but encrypted (prompts twice)
```

Then one command, one operation:

```bash
aloelite -f notebook.fs volumes              # what's inside?
aloelite -f notebook.fs ls /
aloelite -f notebook.fs mkdir -p /docs/2026
aloelite -f notebook.fs put report.pdf /docs/report.pdf
aloelite -f notebook.fs get /docs/report.pdf ./copy.pdf
aloelite -f notebook.fs put -r ./project /code    # -r: a whole tree
aloelite -f notebook.fs get -r /code ./restored
aloelite -f notebook.fs mv /docs/report.pdf /archive/report.pdf
aloelite -f notebook.fs cat /docs/report.pdf
aloelite -f notebook.fs tree /
aloelite -f notebook.fs rm -r /archive
```

`-r` on `put`/`get` follows `cp -r`: if the destination already exists
as a container (or a local directory), the source lands *inside* it as
`DST/<name>`; otherwise the destination becomes the tree itself.

Pipes work — `-` means stdin or stdout:

```bash
cat access.log | aloelite -f logs.fs put - /today.log --append
aloelite -f logs.fs get /today.log - | grep ERROR
```

Or skip the subcommand entirely for quick writes:

```bash
echo "hello" | aloelite -f logs.fs --in /note.txt       # create/overwrite
echo "more"  | aloelite -f logs.fs --append /note.txt   # append (creates)
```

If the file has exactly one volume, you're done. If it has several, pick
one with `-v` (by name or id):

```bash
aloelite -f notebook.fs -v vault ls /
```

For an encrypted volume, supply the PIN one of three ways (or just run
interactively and you'll be prompted):

```bash
aloelite -f vault.fs --pin-env VAULT_PIN ls /
aloelite -f vault.fs --pin-file ~/.vaultpin ls /
aloelite -f vault.fs --pin "my secret" ls /      # avoid on shared hosts
aloelite --pin -f vault.fs ls /                  # bare --pin: getpass prompt
```

Extra volumes are created explicitly (encryption is decided here, once):

```bash
aloelite --pin -f notebook.fs volume create vault   # prompts twice to confirm
aloelite -f notebook.fs volume ls
```

---

## FUSE

FUSE mounts a volume as a normal directory, so any program — editors,
rsync, your mail server — can use it without knowing Aloelite exists.
Linux only:

```bash
sudo apt install fuse3 libfuse3-dev
pip install aloelite[fuse]
```

Mount and use:

```bash
mkdir -p ~/photos
aloelite-fuse -f photos.fs -v photos ~/photos --create
# equivalently: aloelite fuse -f photos.fs -v photos ~/photos --create
# single-volume file? -v is optional: aloelite fuse -f photos.fs ~/photos
```

`--create` bootstraps the volume on first run; without it, a missing
(or typo'd) volume name is an error rather than a silent empty volume.

```bash
cp ~/Pictures/*.jpg ~/photos/               # just a directory now
ls ~/photos
```

Unmount:

```bash
fusermount3 -u ~/photos
```

Encrypted volumes take the same PIN flags as the CLI:

```bash
aloelite-fuse -f vault.fs ~/vault --pin-env VAULT_PIN
aloelite-fuse -f vault.fs ~/vault --pin          # bare --pin: prompts
```

Large sequential copies stream with bounded memory, and random-access
programs work too — writes are committed in atomic batches. Symlinks
are supported, and SQLite databases run in WAL and rollback-journal
mode (see Troubleshooting for the settings a database wants).

---

## Web UI

The quickest way to *see* Aloelite: a browser file manager over your
filesystem files.

```bash
pip install aloelite
aloelite-web          # or: aloelite web
```

---

## Maintenance & backup

`aloelite-admin` (alias: `aloelite admin`) operates on volumes, keys,
and the file itself:

```bash
aloelite-admin -f vault.fs pin change            # rotate the PIN; data untouched
aloelite -f vault.fs -v vault key export vault.key  # keep the key record outside the file
aloelite-admin -f vault.fs snapshot before-upgrade
aloelite-admin -f vault.fs export offsite.fs --dest-pin-env BACKUP_PIN
aloelite-admin -f vault.fs verify --deep         # prove every chunk is intact
aloelite-admin -f vault.fs health                # structural consistency
aloelite-admin -f vault.fs info                  # sizes, volumes, mounts
```

Transfers copy the volume's **current committed state** with metadata
and mtimes; the destination volume gets its own fresh key ladder, so an
export is also a re-encryption (encrypted iff a destination pin is
given via `--encrypt`, `--dest-pin-env`, or `--dest-pin-file`). On
`import`, `-f` is the destination file and the positional argument is
the source. Snapshots of unencrypted volumes are near-free (shared
chunks dedup); snapshots of encrypted volumes are a full copy, because
chunk encryption is domain-separated per volume.

Open `http://localhost:8080`. **New drive** creates a file with a volume
inside it and opens the explorer — drag files in, preview
them, and **Export drive** from the drive's menu whenever you want to
take its `.sqlite` file with you. Data lives in `~/.aloelite` by default; run
`aloelite-web --help` for port, bind, and root options. The server binds
loopback and has no authentication — front it with a reverse proxy if it
must be reachable remotely.

---

## Drive manager

The drive manager is a container that hosts multiple volumes and exposes each
as a directory other containers can bind-mount. Use it when you want
Aloelite as a storage backend for services.

One-time host setup, then run:

```bash
sudo mkdir -p /aloelite-root /mnt/aloelite

docker run -d --privileged \
  -v /aloelite-root:/aloelite-root \
  -v /mnt/aloelite:/mnt:rshared \
  --device /dev/fuse \
  -p 8080:8080 \
  ghcr.io/aloecraft-org/aloelite
```

- `/aloelite-root` holds the backing `.sqlite` files (this is what you
  back up).
- `/mnt/aloelite` is where mounted volumes appear on the host.

Create and mount a volume over HTTP:

```bash
curl -s -X POST localhost:8080/volumes \
  -H 'Content-Type: application/json' -d '{"name": "mail"}'
# → {"id": "abc123...", ...}

curl -s -X POST localhost:8080/volumes/<id>/mount \
  -H 'Content-Type: application/json' \
  -d '{"persist": true}'          # survives container restarts

ls /mnt/aloelite/<id>              # it's a directory now
```

Consume it from another container like any host path:

```bash
docker run -d -v /mnt/aloelite/<id>:/var/mail my-mail-server
```

### In a browser

Open `http://localhost:8080` in a browser (the same UI `aloelite-web`
serves). The web UI covers the whole drive manager without touching the API:
create, mount, and delete volumes, browse/upload/download/preview files
with a built-in file explorer (rename, move, copy, drag-and-drop with
progress), inspect each file's durable mounts, and download a live
snapshot of any volume.

### Backups

Snapshots work while the volume is mounted and in use:

```bash
curl -s localhost:8080/volumes/<id>/export -o snapshot.sqlite
```

The export is a complete, self-contained SQLite file. A simple sync loop:
poll `GET /volumes/<id>/stat`, and export when `mtime` changes.

---

## Where to go next

- **REFERENCE.md** — the full API surface, design discussion, and security
  notes (what's encrypted and what isn't).
- **TROUBLESHOOTING.md** — FUSE-in-container checklists, common errors,
  and what to do when a mount misbehaves.