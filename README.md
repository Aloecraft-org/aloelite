<div align="center">

<img src="https://raw.githubusercontent.com/Aloecraft-org/aloelite/refs/heads/main/doc/aloelite.png" height="96" width="96" alt="Aloelite logo"/>

# Aloelite

**An encrypted, deduplicating filesystem in one SQLite file.**

Mount it as a directory, serve it over WebDAV or S3, or open it in a browser.

[Getting Started][start] · [Reference][reference] · [FAQ][faq] · [Troubleshooting][trouble] · [Changelog][changelog]

[![PyPI Version](https://img.shields.io/pypi/v/aloelite.svg)](https://pypi.org/project/aloelite/)
[![CI Status](https://github.com/Aloecraft-org/aloelite/actions/workflows/main.yml/badge.svg)](https://github.com/Aloecraft-org/aloelite/actions/workflows/main.yml)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

</div>

![The drive manager showing a folder of photos in a volume][screenshot]

Files, directories, metadata and content all live in one file. Copy that
file, back it up or move it to another machine, and the whole filesystem
goes with it.

## Install

| Install | Command | What you get |
| --- | --- | --- |
| Python package | `pip install aloelite` | The `aloelite` command, the Python API, and the drive manager with WebDAV and S3 |
| Python package with FUSE (Linux) | `pip install "aloelite[fuse]"` | The same, plus `aloelite-fuse`. Needs `fuse3` and `libfuse3-dev` |
| Single binary, no Python | `curl -fsSL https://raw.githubusercontent.com/Aloecraft-org/aloelite/main/install.sh \| sh` | The Rust `aloelite` command, and `aloelite-fuse` on Linux. No drive manager |
| Container | `docker pull ghcr.io/aloecraft-org/aloelite` | The drive manager, set up to mount volumes for other containers |

On Windows the single binary installs with
`irm https://raw.githubusercontent.com/Aloecraft-org/aloelite/main/install.ps1 | iex`.
The Python and Rust builds read and write the same file format.

## Quick start

```console
$ aloelite -f notebook.fs
notebook.fs: created
  volume 'main' created (default, unencrypted)

$ aloelite -f notebook.fs mkdir /docs
$ aloelite -f notebook.fs put report.pdf /docs/report.pdf
$ aloelite -f notebook.fs cp /docs/report.pdf /docs/copy.pdf
$ aloelite -f notebook.fs tree /
/
└── docs/
    ├── report.pdf
    └── copy.pdf
```

The copy stores no second set of bytes. An encrypted volume asks for its
PIN when it is created, and again whenever it is opened:

```console
$ aloelite --pin -f notebook.fs volume create vault
PIN:
Confirm PIN:
created volume 'vault' (encrypted)  01a229f7-946d-7bc1-8585-aec11193a2c7
```

Mount a volume as a directory (Linux), or open the drive manager:

```console
$ aloelite-fuse notebook.fs main ~/notebook
$ aloelite-web
aloelite drive manager: http://localhost:8080/
```

From Python:

```python
from aloelite import Aloelite

with Aloelite("notebook.fs") as fs, fs.mount("main") as m:
    m.put("/hello.txt", b"hello world")
    print(m.read_all("/hello.txt"))   # b'hello world'
```

## What you get

- **One portable file.** Opens anywhere SQLite 3.45 or later runs. A live
  volume can be exported to a consistent copy while it is in use.
- **Encryption per volume.** ChaCha20-Poly1305 with an Argon2id-derived key.
  The PIN is never stored. File content is encrypted; names and the
  directory tree are not. See [Encryption][encryption].
- **Deduplication.** Identical data is stored once per volume, so copies and
  repeated backups cost almost nothing. See [Backup Target][backup].
- **Atomic writes.** A write commits fully or not at all, and a one-byte
  edit to a large file stores one chunk. Earlier versions are kept until
  pruned.
- **FUSE.** Unmodified applications run on a mounted volume, including git,
  a mail server and SQLite databases. See [Compatibility][compat].
- **WebDAV and S3.** A network drive for Windows, macOS and Linux with no
  kernel module, and an S3 endpoint for backup tools. See [WebDAV][webdav],
  [Windows][windows] and [S3][s3].
- **Drive manager.** A web page for creating drives, browsing, uploading and
  editing files, with sign-in and host policy. See [Drive Manager][manager].
- **Two engines.** Python is the reference; Rust runs natively, in the
  browser and under WASI. One conformance suite holds both to the same
  behaviour. See [Rust Port][rust] and [Benchmarks][bench].

## Status

Version 0.5.0, beta. Sequential throughput is a multiple of raw file I/O;
[Benchmarks][bench] has the numbers. File locks and shared mappings are
arbitrated per mount. Not built yet: key rotation, metadata encryption,
content-defined chunking and Merkle verification of the tree.

## Documentation

| To | Read |
| --- | --- |
| Take the tour | [Getting Started][start], [FAQ][faq] |
| Fix a problem | [Troubleshooting][trouble] |
| Look up a command, a call or a route | [Reference][reference], [Compatibility][compat], [Benchmarks][bench] |
| Use a volume from another machine | [WebDAV][webdav], [Windows][windows], [S3][s3] |
| Run the drive manager | [Drive Manager][manager], [Container][container] |
| Back up into Aloelite | [Backup Target][backup] |
| Understand the design | [Requirements][requirements], [Decisions][decisions], [Encryption][encryption] |

## License

Apache 2.0.

[screenshot]: https://raw.githubusercontent.com/Aloecraft-org/aloelite/refs/heads/main/doc/drive-manager.png
[start]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/GETTING_STARTED.md
[reference]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/REFERENCE.md
[faq]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/FAQ.md
[trouble]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/TROUBLESHOOTING.md
[changelog]: https://github.com/Aloecraft-org/aloelite/blob/main/CHANGELOG.md
[encryption]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/ENCRYPTION.md
[backup]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/BACKUP_TARGET.md
[compat]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/COMPATIBILITY.md
[webdav]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/WEBDAV.md
[windows]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/WINDOWS.md
[s3]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/S3.md
[manager]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/volume_manager.md
[container]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/manager_container.md
[rust]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/RUST_PORT.md
[bench]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/BENCHMARKS.md
[requirements]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/REQUIREMENTS.md
[decisions]: https://github.com/Aloecraft-org/aloelite/blob/main/doc/DECISIONS.md
