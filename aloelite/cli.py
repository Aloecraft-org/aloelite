# ./aloelite/cli.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
aloelite — command-line front-end over the Aloelite wrapper.

    aloelite -f notebook.fs ls /
    aloelite -f notebook.fs -v vault put local.txt /docs/remote.txt
    cat data | aloelite -f notebook.fs put - /stdin.bin
    aloelite -f notebook.fs get /docs/remote.txt -            # to stdout
    aloelite -f notebook.fs put -r ./project /code            # whole tree in
    aloelite -f notebook.fs get -r /code ./restored           # whole tree out
    aloelite -f notebook.fs mkdir -p /a/b/c
    aloelite -f notebook.fs volumes
    aloelite -f notebook.fs mounts

Session-per-invocation: each command opens the file, mounts, operates,
unmounts, closes. Volume selection (-v) accepts a name or a volume id
(canonical uuid7 with dashes, or bare hex — dashes stripped, lowercase).
With no -v: a file containing exactly one volume uses it; several volumes
is a refusal-to-guess, listing the candidates. PIN comes from the standard
--pin/--pin-file/--pin-env flags; interactively, an encrypted volume with
no flag prompts via getpass.

put -r / get -r walk a whole tree, one file at a time (bounded memory, no
staging). Destination follows cp -r: when DST already exists as a container
(put) or a directory (get), SRC lands INSIDE it as DST/<basename>; otherwise
DST becomes the tree's new root. Both are pure CLI conveniences — the loop
lives here, the Mount API is untouched.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import sys

from . import errors
from .aloelite import Aloelite, Mount
from .backends import is_file, printable
from .pin import EMPTY_PIN, PinError, add_pin_arguments, read_pin
from .sizes import parse_keep, parse_size
from .types import VolumeId


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("aloelite")
    except PackageNotFoundError:
        return "unknown (not installed)"


_CHUNK = 1 << 20
_HEX32 = re.compile(r"^[0-9a-fA-F]{32}$")


def _fail(msg: str, code: int = 1) -> "int":
    print(f"aloelite: {msg}", file=sys.stderr)
    return code


def _note(msg: str) -> None:
    """A non-fatal remark (a skipped node) — stderr, so stdout stays clean."""
    print(f"aloelite: {msg}", file=sys.stderr)


def _normalize_volume_ref(ref: str) -> str:
    """Accept a volume id as canonical uuid7 or bare hex: strip dashes,
    and if 32 hex chars remain, re-dash into canonical lowercase form.
    Anything else is returned untouched (it may be a name)."""
    bare = ref.replace("-", "")
    if _HEX32.match(bare):
        b = bare.lower()
        return f"{b[0:8]}-{b[8:12]}-{b[12:16]}-{b[16:20]}-{b[20:32]}"
    return ref


def _select_volume(fs: Aloelite, ref: str | None) -> VolumeId:
    vols = fs.list_volumes()
    if ref is None:
        if len(vols) == 1:
            return vols[0].id
        if not vols:
            raise SystemExit(_fail("file contains no volumes"))
        names = ", ".join(f"{v.name or '(unnamed)'} ({v.id[:8]}…)" for v in vols)
        raise SystemExit(_fail(f"multiple volumes; pick one with -v: {names}"))
    ref = _normalize_volume_ref(ref)
    # name-first, id-fallback — same contract as Aloelite.mount
    resolved = fs.resolve_volume_name(ref)
    if resolved is not None:
        return resolved
    for v in vols:
        if v.id == ref:
            return v.id
    raise SystemExit(_fail(f"no volume named or identified by {ref!r}"))


def _mount(fs: Aloelite, args) -> Mount:
    vol = _select_volume(fs, args.volume)
    crow = fs.db.one("resolution.get_volume_crypto", {"volume": vol})
    encrypted = crow is not None and crow["enc_mode"] != "none"
    if not encrypted and (args.pin is not None or args.pin_file or args.pin_env):
        raise SystemExit(
            _fail(
                "this volume is not encrypted; drop --pin / --pin-file / "
                "--pin-env (or pick an encrypted volume with -v)"
            )
        )
    try:
        pin = read_pin(args.pin, args.pin_file, args.pin_env)
    except PinError as e:
        raise SystemExit(_fail(str(e)))
    if encrypted and pin is None:
        try:
            open("/dev/tty", "r").close()  # probe: can we prompt at all?
        except OSError:
            raise SystemExit(
                _fail(
                    "volume is encrypted; supply --pin-file or --pin-env "
                    "(no controlling terminal to prompt)"
                )
            )
        pin = getpass.getpass("PIN: ").encode()
    try:
        return fs.mount(vol, pin=pin)
    except errors.BadKey:
        raise SystemExit(_fail(_wrong_pin(pin)))


def _wrong_pin(pin: bytes | None) -> str:
    """A wrong PIN that was empty was most likely never read at all."""
    return f"wrong PIN: {EMPTY_PIN}" if pin == b"" else "wrong PIN"


# -- recursive transfer (CLI-level: a walk over single-node operations) -------
def _join(base: str, *parts: str) -> str:
    """Join mount-relative path segments, collapsing empties. Always absolute."""
    segs = [s for s in base.split("/") if s]
    for p in parts:
        segs += [s for s in p.split("/") if s]
    return "/" + "/".join(segs)


def _put_file(m: Mount, local: str, dst: str) -> None:
    """One local file -> one entry, streamed (bounded memory)."""
    with open(local, "rb") as f, m.open_write(dst) as w:
        while chunk := f.read(_CHUNK):
            w.write(chunk)


def _get_file(m: Mount, src: str, local: str) -> None:
    """One entry -> one local file, streamed (bounded memory)."""
    with m.open_read(src) as r, open(local, "wb") as out:
        while chunk := r.read(_CHUNK):
            out.write(chunk)


def _local_walk(root: str):
    """(relpath, localpath, is_dir) for everything under a local directory,
    parents before children. Directory symlinks are listed but NOT descended
    into (os.walk's default), so a cycle can never hang the transfer."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        base = os.path.relpath(dirpath, root)
        base = "" if base == "." else base
        for name in dirnames:
            yield os.path.join(base, name), os.path.join(dirpath, name), True
        for name in filenames:
            yield os.path.join(base, name), os.path.join(dirpath, name), False


def _remote_walk(m: Mount, root: str):
    """(relpath, path, is_dir) for everything under a container, parents
    before children (breadth-first, so a container is always created before
    anything it holds)."""
    queue = [("", root)]
    while queue:
        rel, cur = queue.pop(0)
        for e in m.list(cur):
            if not e.visible:
                continue
            is_dir = e.type.value == "container"
            child = f"{rel}/{e.name}" if rel else e.name
            yield child, e.path, is_dir
            if is_dir:
                queue.append((child, e.path))


def _tree_root_remote(m: Mount, dst: str, name: str) -> str:
    """cp -r's destination rule, remote side: an existing container receives
    the tree as a child; a missing path becomes the tree's root itself."""
    if not name:
        return dst
    try:
        st = m.stat(dst)
    except errors.NotFound:
        return dst
    except errors.NotAContainer:
        raise SystemExit(_fail(f"{dst}: path descends through an entry"))
    if st.type.value != "container":
        raise SystemExit(_fail(f"{dst}: exists and is not a container"))
    return _join(dst, name)


def _tree_root_local(dst: str, name: str) -> str:
    """cp -r's destination rule, local side."""
    if not name:
        return dst
    if os.path.isdir(dst):
        return os.path.join(dst, name)
    if os.path.exists(dst):
        raise SystemExit(_fail(f"{dst}: exists and is not a directory"))
    return dst


def _n(count: int, noun: str, plural: str | None = None) -> str:
    return f"{count} {noun if count == 1 else (plural or noun + 's')}"


def _summary(
    verb: str, files: int, dirs: int, skipped: int, unit: str, units: str | None = None
) -> int:
    tail = f", {skipped} skipped" if skipped else ""
    print(f"{verb}: {_n(files, 'file')}, {_n(dirs, unit, units)}{tail}")
    return 0


def _put_tree(m: Mount, args) -> int:
    if args.src == "-":
        return _fail("put -r: stdin is not a directory")
    if args.append:
        return _fail("put -r: --append does not apply to a tree")
    if not os.path.isdir(args.src):
        return _fail(f"{args.src}: not a directory (drop -r)")
    src = args.src
    root = _tree_root_remote(m, args.dst, os.path.basename(os.path.abspath(src)))
    m.mkdir(root, parents=True, exist_ok=True)
    files = dirs = skipped = 0
    for rel, local, is_dir in _local_walk(src):
        dst = _join(root, rel.replace(os.sep, "/"))
        if is_dir:
            if os.path.islink(local):
                _note(f"{local}: symlinked directory, skipped")
                skipped += 1
                continue
            m.mkdir(dst, parents=True, exist_ok=True)
            dirs += 1
        elif os.path.isfile(local):  # follows symlinks: copy what they point at
            _put_file(m, local, dst)
            files += 1
        else:
            _note(f"{local}: not a regular file, skipped")
            skipped += 1
    return _summary("put", files, dirs, skipped, "container")


def _get_tree(m: Mount, args) -> int:
    if args.dst in (None, "-"):
        return _fail("get -r: needs a local directory destination, not stdout")
    try:
        st = m.stat(args.src)
    except errors.NotFound:
        return _fail(f"{args.src}: no such path")
    if st.type.value != "container":
        return _fail(f"{args.src}: not a container (drop -r)")
    segs = [s for s in args.src.split("/") if s]
    root = _tree_root_local(args.dst, segs[-1] if segs else "")
    os.makedirs(root, exist_ok=True)
    files = dirs = skipped = 0
    pruned: set[str] = set()  # containers refused; their subtrees go with them
    for rel, path, is_dir in _remote_walk(m, args.src):
        head, _, name = rel.rpartition("/")
        if head in pruned:
            skipped += 1
            if is_dir:
                pruned.add(rel)
            continue
        # Names are opaque segments in the store — '..' and separators are legal
        # there and would escape `root` here, so they never reach the local fs.
        if name in (".", "..") or os.sep in name or (os.altsep and os.altsep in name):
            _note(f"{path}: unsafe local name {name!r}, skipped")
            skipped += 1
            if is_dir:
                pruned.add(rel)
            continue
        local = os.path.join(root, *rel.split("/"))
        if is_dir:
            os.makedirs(local, exist_ok=True)
            dirs += 1
        else:
            _get_file(m, path, local)
            files += 1
    return _summary("get", files, dirs, skipped, "directory", "directories")


# -- verbs -------------------------------------------------------------------
def _cmd_ls(m: Mount, args) -> int:
    for e in m.list(args.path):
        if not e.visible:
            continue
        if args.long:
            size = m.stat_by_id(e.node).size if e.type.value == "entry" else "-"
            print(f"{e.type.value[0]}  {size!s:>10}  {e.path}")
        else:
            print(e.path + ("/" if e.type.value == "container" else ""))
    return 0


def _cmd_put(m: Mount, args) -> int:
    if args.recursive:
        return _put_tree(m, args)
    if args.src == "-":
        m.put(args.dst, sys.stdin.buffer.read(), append=args.append)
        return 0
    if os.path.isdir(args.src):
        return _fail(f"{args.src}: is a directory (use -r)")
    # file source: stream through a descriptor (bounded memory)
    if args.append:
        with open(args.src, "rb") as f:
            m.put(args.dst, f.read(), append=True)  # atomic append per call
        return 0
    _put_file(m, args.src, args.dst)
    return 0


def _cmd_get(m: Mount, args) -> int:
    if args.recursive:
        return _get_tree(m, args)
    try:
        r = m.open_read(args.src)
    except errors.NotAnEntry:
        return _fail(f"{args.src}: is a container (use -r)")
    out = sys.stdout.buffer if args.dst in (None, "-") else open(args.dst, "wb")
    try:
        with r:
            while chunk := r.read(_CHUNK):
                out.write(chunk)
    finally:
        if out is not sys.stdout.buffer:
            out.close()
    return 0


def _cmd_mkdir(m: Mount, args) -> int:
    m.mkdir(args.path, parents=args.parents, exist_ok=args.parents)
    return 0


def _cmd_rm(m: Mount, args) -> int:
    if args.purge:
        if args.recursive:
            return _fail("--purge takes one entry or empty container, not -r")
        m.purge(args.path)
    elif args.recursive:
        m.remove_recursive(args.path)
    else:
        m.remove(args.path)
    return 0


def _cmd_cat(m: Mount, args) -> int:
    with m.open_read(args.path) as r:
        while chunk := r.read(_CHUNK):
            sys.stdout.buffer.write(chunk)
    return 0


def _cmd_cp(m: Mount, args) -> int:
    # engine copy: dedup-preserving, near-free (chunks re-referenced)
    m.copy(args.src, args.dst)
    return 0


def _cmd_stat(m: Mount, args) -> int:
    st = m.stat(args.path)
    print(f"path:     {args.path}")
    print(f"id:       {st.id}")
    print(f"type:     {st.type.value}")
    print(f"size:     {st.size if st.size is not None else '-'}")
    print(f"created:  {st.created_at}")
    print(f"modified: {st.modified_at}")
    if st.metadata:
        print(f"metadata: {st.metadata}")
    return 0


def _cmd_tree(m: Mount, args) -> int:
    def walk(path: str, prefix: str) -> None:
        entries = [e for e in m.list(path) if e.visible]
        for i, e in enumerate(entries):
            last = i == len(entries) - 1
            branch = "└── " if last else "├── "
            is_dir = e.type.value == "container"
            print(prefix + branch + e.name + ("/" if is_dir else ""))
            if is_dir:
                walk(e.path, prefix + ("    " if last else "│   "))

    root = args.path or "/"
    print(root)
    walk(root, "")
    return 0


def _cmd_mv(m: Mount, args) -> int:
    # mv(1) replaces an existing dst, as rename(2) does (issue #98)
    m.move(args.src, args.dst, replace=True)
    return 0


def _cmd_prune(fs: Aloelite, args) -> int:
    """Reclaim unreferenced state: retired locks and volatile nodes, then
    superseded/aborted content versions and unreferenced pool chunks.
    Scoped to -v when given, whole file otherwise. --vacuum compacts the
    file afterward (returns freed pages to the OS)."""
    vol = _select_volume(fs, args.volume) if args.volume else None
    r1 = fs.prune(vol)
    r2 = fs.prune_content(vol)
    print(
        f"pruned: {r1.nodes_pruned} nodes, {r1.locks_pruned} locks, "
        f"{r2.versions_pruned} versions, {r2.chunks_pruned} chunks"
    )
    if args.vacuum:
        fs.db.compact()
        print("vacuumed")
    return 0


_DEFAULT_CHUNK_SIZE = 1 << 20  # the spec default (mount-api.yaml create_volume)
_CHUNK_SIZE_SCOPE = (
    "--chunk-size only applies where a volume is created: "
    "'volume create', or 'aloelite -f FILE' on a new file"
)


def _chunk_size(args) -> int:
    """The chunk size for a volume this command creates (CV-1). main() has
    already checked the spelling and that the command creates one."""
    if args.chunk_size is None:
        return _DEFAULT_CHUNK_SIZE
    return parse_size(args.chunk_size)


_RETENTION_SCOPE = (
    "--retention and --retention-on-delete only apply to a volume command: "
    "'volume create', 'volume set', or 'aloelite -f FILE' on a new file"
)


def _retention_flags(args) -> tuple[int | None, int | None]:
    """(--retention, --retention-on-delete) as counts, -1 for `all`, None for
    a flag that was not given. Exits on a bad spelling."""
    out = []
    for flag, text, least in [
        ("--retention", args.retention, 1),
        ("--retention-on-delete", args.retention_on_delete, 0),
    ]:
        if text is None:
            out.append(None)
            continue
        try:
            keep = parse_keep(text)
        except ValueError as e:
            raise SystemExit(_fail(f"{flag}: {e}"))
        if -1 < keep < least:
            raise SystemExit(_fail(f"{flag}: must be at least {least}, or 'all'"))
        out.append(keep)
    return out[0], out[1]


def _apply_retention(fs: Aloelite, vol, args) -> None:
    """Set whichever of the two volume retention settings the flags name."""
    keep, on_delete = _retention_flags(args)
    if keep is not None:
        fs.set_default_retention(vol, None if keep == -1 else keep)
    if on_delete is not None:
        fs.set_retention_on_delete(vol, on_delete)


def _keep_label(keep: int | None) -> str:
    return "all" if keep is None or keep == -1 else str(keep)


def _cmd_status(fs: Aloelite, args) -> int:
    vols = fs.list_volumes()
    fresh = not vols
    if fresh:
        try:
            pin = read_pin(args.pin, args.pin_file, args.pin_env, confirm=True)
        except PinError as e:
            raise SystemExit(_fail(str(e)))
        v = fs.create_volume("main", _chunk_size(args), pin=pin)
        _apply_retention(fs, v.id, args)
        vols = fs.list_volumes()
        enc = "encrypted" if pin is not None else "unencrypted"
        shown = printable(args.file)
        print(f"{shown}: created")
        print(f"  volume 'main' created (default, {enc})")
        if pin is None:
            print(
                "  for an encrypted volume: "
                f"aloelite --pin -f {shown} volume create NAME"
            )
        print(f"try: aloelite -f {shown} ls /")
    else:
        if is_file(args.file):
            size = os.path.getsize(args.file)
            print(f"{args.file}: {size} bytes, {len(vols)} volume(s)")
        else:
            print(f"{printable(args.file)}: {len(vols)} volume(s)")
        for v in vols:
            print("  " + _volume_line(fs, v))
    return 0


def _given_pin(args) -> bytes:
    """The PIN a file-scope verb needs: the flags, else a prompt."""
    try:
        pin = read_pin(args.pin, args.pin_file, args.pin_env)
    except PinError as e:
        raise SystemExit(_fail(str(e)))
    if pin is None:
        try:
            open("/dev/tty", "r").close()
        except OSError:
            raise SystemExit(_fail("no PIN given and no terminal to prompt"))
        pin = getpass.getpass("PIN: ").encode()
    return pin


def _cmd_pin(fs: Aloelite, args) -> int:
    if args.pin_cmd == "check":
        vol = _select_volume(fs, args.volume)
        crow = fs.db.one("resolution.get_volume_crypto", {"volume": vol})
        if crow is None or crow["enc_mode"] == "none":
            return _fail("volume is not encrypted; nothing to check")
        pin = _given_pin(args)
        try:
            with fs.mount(vol, pin=pin):
                pass  # mount+unmount: full Argon2id verification
        except errors.BadKey:
            return _fail(_wrong_pin(pin))
        print("ok")
        return 0
    return _fail("unknown pin command")


def _cmd_key(fs: Aloelite, args) -> int:
    """The key record of the -v volume: export it to keep away from the
    file, import an export or repair from the file's own copy (both ask for
    the PIN, and write nothing the PIN does not open), log its history."""
    vol = _select_volume(fs, args.volume)
    if args.key_cmd == "export":
        doc = fs.export_key_record(vol)
        if args.out in (None, "-"):
            sys.stdout.buffer.write(doc)
            sys.stdout.buffer.flush()
            return 0
        # 0600: useless without the PIN, but nobody else's business either
        fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(doc)
        print(f"key record of volume {vol} -> {args.out}")
        return 0
    if args.key_cmd in ("import", "repair"):
        doc = None
        if args.key_cmd == "import":
            with open(args.src, "rb") as f:
                doc = f.read()
        pin = _given_pin(args)
        try:
            fs.restore_key_record(vol, pin, doc)
        except errors.BadKey:
            return _fail(f"{_wrong_pin(pin)}; nothing was changed")
        print(f"key record of volume {vol} restored")
        return 0
    if args.key_cmd == "log":
        for e in fs.list_key_events(vol):
            print(
                f"{_ts(e.created_at)}  {e.op:<10}  {e.checksum[:16]}  {e.actor or '-'}"
            )
        return 0
    return _fail("unknown key command")


def _cmd_volume(fs: Aloelite, args) -> int:
    if args.volume_cmd == "ls":
        return _cmd_volumes(fs, args)
    if args.volume_cmd == "create":
        try:
            pin = read_pin(args.pin, args.pin_file, args.pin_env, confirm=True)
        except PinError as e:
            raise SystemExit(_fail(str(e)))
        try:
            v = fs.create_volume(
                args.name, _chunk_size(args), pin=pin, ensure_unique=True
            )
        except errors.FsError as e:
            return _fail(str(e))
        _apply_retention(fs, v.id, args)
        enc = "encrypted" if pin is not None else "unencrypted"
        print(f"created volume '{v.name}' ({enc})  {v.id}")
        return 0
    if args.volume_cmd == "set":
        if args.retention is None and args.retention_on_delete is None:
            return _fail("volume set: pass --retention and/or --retention-on-delete")
        vol = _select_volume(fs, args.volume)
        _apply_retention(fs, vol, args)
        v = next(v for v in fs.list_volumes() if v.id == vol)
        print(
            f"volume '{v.name or v.id}': retention {_keep_label(v.retention)}, "
            f"on delete {_keep_label(v.retention_on_delete)}"
        )
        return 0
    if args.volume_cmd == "delete":
        return _cmd_volume_delete(fs, args)
    return _fail("unknown volume command")


def _cmd_volume_delete(fs: Aloelite, args) -> int:
    """`volume delete NAME`: NAME is never defaulted, and a name two volumes
    share is refused, because this is the one volume command with no undo."""
    ref = _normalize_volume_ref(args.name)
    vols = fs.list_volumes()
    named = [v for v in vols if v.name == args.name]
    if len(named) > 1:
        ids = ", ".join(v.id for v in named)
        return _fail(f"{len(named)} volumes are named {args.name!r}; pass an id: {ids}")
    match = named or [v for v in vols if v.id == ref]
    if not match:
        return _fail(f"no volume named or identified by {args.name!r}")
    v = match[0]
    try:
        fs.delete_volume(v.id, force=args.force)
    except errors.MountConflict:
        return _fail(
            f"volume '{v.name or v.id}' is mounted; unmount it, or pass --force "
            "to end its mounts with it"
        )
    except errors.FsError as e:
        return _fail(str(e))
    print(f"deleted volume '{v.name or v.id}'  {v.id}")
    return 0


def _enc_label(fs: Aloelite, vol_id) -> str:
    crow = fs.db.one("resolution.get_volume_crypto", {"volume": vol_id})
    return "encrypted" if crow and crow["enc_mode"] != "none" else "plain"


def _ts(ns) -> str:
    import datetime

    if ns is None:
        return "-"
    return datetime.datetime.fromtimestamp(ns / 1e9).strftime("%Y-%m-%d %H:%M")


def _volume_line(fs: Aloelite, v) -> str:
    return (
        f"{v.id}  {_enc_label(fs, v.id):<9}  "
        f"{_ts(getattr(v, 'created_at', None))}  {v.name or '(unnamed)'}"
        f"  retention={_keep_label(v.retention)}"
        f" on-delete={_keep_label(v.retention_on_delete)}"
    )


def _cmd_volumes(fs: Aloelite, args) -> int:
    for v in fs.list_volumes():
        print(_volume_line(fs, v))
    return 0


def _cmd_mounts(fs: Aloelite, args) -> int:
    names = {v.id: v.name for v in fs.list_volumes()}
    for i in fs.list_mounts(include_unmounted=args.all):
        label = f"{names.get(i.volume) or i.volume[:8]}:{i.mount_path or '?'}"
        print(
            f"{i.id}  {i.state.value:<9}  "
            f"{_ts(getattr(i, 'created_at', None))}  {label}"
        )
    return 0


def _cmd_store_status(fs: Aloelite | None, args) -> int:
    """`status`: the store's state for a monitoring service. It opens the
    store itself (aloelite/status.py), because a store that is missing or
    does not answer is an answer here, not a failure: `fs` is not used."""
    from . import status

    if args.json and args.prom:
        return _fail("--json and --prom are mutually exclusive")
    picture = status.take(args.file)
    if args.json:
        print(status.to_json(picture))
    elif args.prom:
        print(status.prometheus(picture), end="")
    else:
        print(status.text(picture))
    return status.exit_code(picture)


# -- wiring ------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="aloelite",
        description="Operate on an Aloelite filesystem file.",
        epilog="Bare --pin (no SECRET) prompts interactively; place it "
        "before the subcommand, followed by another flag: "
        "aloelite --pin -f FILE ls. Also: 'aloelite fuse ...', "
        "'aloelite web ...', and 'aloelite admin ...' delegate to "
        "aloelite-fuse / aloelite-web / aloelite-admin.",
    )
    ap.add_argument("--version", action="version", version=f"%(prog)s {_version()}")
    ap.add_argument(
        "-f",
        "--file",
        default=os.environ.get("ALOELITE_FILE"),
        help="path to the .sqlite/.fs file (default: $ALOELITE_FILE)",
    )
    ap.add_argument(
        "-v",
        "--volume",
        metavar="NAME_OR_ID",
        help="volume name or id (optional if the file has exactly one)",
    )
    ap.add_argument(
        "-i",
        "--in",
        dest="in_path",
        metavar="PATH",
        help="write stdin to PATH (create/overwrite); with no piped "
        "stdin, touch-like create",
    )
    ap.add_argument(
        "-a",
        "--append",
        dest="append_path",
        metavar="PATH",
        help="append stdin to PATH (creates it); with no piped stdin, "
        "touch-like create",
    )
    ap.add_argument(
        "--chunk-size",
        metavar="SIZE",
        help="chunk size of a volume this command creates: bytes, or with a "
        "K or M suffix (64K). Default 1M; fixed for the life of the volume",
    )
    ap.add_argument(
        "--retention",
        metavar="KEEP",
        help="with 'volume create' or 'volume set': the volume's default "
        "content retention, the last KEEP versions of each entry, or 'all' "
        "(the default). An entry's own policy wins. Applied by 'prune'",
    )
    ap.add_argument(
        "--retention-on-delete",
        metavar="KEEP",
        help="with 'volume create' or 'volume set': what 'prune' keeps of a "
        "deleted entry: its last KEEP versions (default 1), 0 for nothing, "
        "or 'all'",
    )
    add_pin_arguments(ap)
    sub = ap.add_subparsers(dest="cmd", required=False)

    p = sub.add_parser("ls", help="list a directory")
    p.add_argument("path", nargs="?", default="/")
    p.add_argument("-l", "--long", action="store_true", help="show type and size")

    p = sub.add_parser("put", help="write a local file (or '-' = stdin) to a path")
    p.add_argument("src")
    p.add_argument("dst")
    p.add_argument("--append", action="store_true")
    p.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help="copy a local directory tree; an existing DST container "
        "receives it as DST/<name> (cp -r)",
    )

    p = sub.add_parser("get", help="read a path to a local file (or '-' = stdout)")
    p.add_argument("src")
    p.add_argument("dst", nargs="?")
    p.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help="copy a container tree out; an existing DST directory "
        "receives it as DST/<name> (cp -r)",
    )

    p = sub.add_parser("mkdir", help="create a container")
    p.add_argument("path")
    p.add_argument(
        "-p",
        "--parents",
        action="store_true",
        help="create parents; no error if it exists (mkdir -p)",
    )

    p = sub.add_parser("rm", help="remove an entry or empty container")
    p.add_argument("path")
    p.add_argument("-r", "--recursive", action="store_true")
    p.add_argument(
        "--purge",
        action="store_true",
        help="destroy it now, with its history, whatever the volume retains",
    )

    p = sub.add_parser("mv", help="move/rename")
    p.add_argument("src")
    p.add_argument("dst")

    p = sub.add_parser("cat", help="print a file to stdout")
    p.add_argument("path")

    p = sub.add_parser("cp", help="copy (dedup-preserving, near-free)")
    p.add_argument("src")
    p.add_argument("dst")

    p = sub.add_parser("stat", help="show a node's details")
    p.add_argument("path")

    p = sub.add_parser("tree", help="print a directory tree")
    p.add_argument("path", nargs="?", default="/")

    p = sub.add_parser("prune", help="reclaim unreferenced nodes, locks, and content")
    p.add_argument(
        "--vacuum", action="store_true", help="compact the file afterward (VACUUM)"
    )

    p = sub.add_parser("pin", help="PIN utilities (check)")
    psub = p.add_subparsers(dest="pin_cmd", required=True)
    psub.add_parser("check", help="verify a PIN against the volume (exit 0/1)")

    p = sub.add_parser("volume", help="manage volumes (create ...)")
    vsub = p.add_subparsers(dest="volume_cmd", required=True)
    vsub.add_parser("ls", help="list volumes (same as 'volumes')")
    vc = vsub.add_parser(
        "create",
        help="create a volume (encrypted iff a --pin* flag is given)",
    )
    vc.add_argument("name")
    vsub.add_parser(
        "set",
        help="change the -v volume's --retention / --retention-on-delete",
    )
    vd = vsub.add_parser(
        "delete",
        help="destroy a volume and everything in it (no undo)",
    )
    vd.add_argument("name")
    vd.add_argument(
        "--force",
        action="store_true",
        help="delete even while the volume is mounted, ending its mounts",
    )

    p = sub.add_parser(
        "key", help="an encrypted volume's key record (export, import, repair, log)"
    )
    ksub = p.add_subparsers(dest="key_cmd", required=True)
    ke = ksub.add_parser(
        "export",
        help="write the key record to OUT (or stdout): keep it away from "
        "the file; it is useless without the PIN",
    )
    ke.add_argument("out", nargs="?")
    ki = ksub.add_parser(
        "import", help="put an exported key record back (asks for the PIN)"
    )
    ki.add_argument("src")
    ksub.add_parser(
        "repair",
        help="put the key record back from the copy the file keeps (asks for the PIN)",
    )
    ksub.add_parser("log", help="list every write of the key record")

    p = sub.add_parser("volumes", help="list volumes in the file")

    p = sub.add_parser("mounts", help="list durable mounts in the file")
    p.add_argument("--all", action="store_true", help="include retired mounts")

    p = sub.add_parser(
        "status",
        help="the store's state for a monitoring service: its volumes and the "
        "sessions on them (exit 0 ok, 3 degraded, 1 down)",
    )
    p.add_argument("--json", action="store_true", help="print it as JSON")
    p.add_argument(
        "--prom",
        action="store_true",
        help="print it as Prometheus text, for node_exporter's textfile collector",
    )

    return ap


_MOUNT_VERBS = {
    "ls": _cmd_ls,
    "put": _cmd_put,
    "get": _cmd_get,
    "cat": _cmd_cat,
    "cp": _cmd_cp,
    "stat": _cmd_stat,
    "tree": _cmd_tree,
    "mkdir": _cmd_mkdir,
    "rm": _cmd_rm,
    "mv": _cmd_mv,
}
_FS_VERBS = {
    "volumes": _cmd_volumes,
    "mounts": _cmd_mounts,
    "status": _cmd_store_status,
    "prune": _cmd_prune,
    "volume": _cmd_volume,
    "pin": _cmd_pin,
    "key": _cmd_key,
}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["fuse"]:
        try:
            from .fuse import main as fuse_main
        except ImportError:
            return _fail(
                "FUSE support is not installed; run: pip install aloelite[fuse]"
            )
        sys.argv = ["aloelite-fuse"] + argv[1:]
        return fuse_main() or 0
    if argv[:1] == ["admin"]:
        from .admin import main as admin_main

        return admin_main(argv[1:])
    if argv[:1] == ["web"]:
        from manager.web import main as web_main

        sys.argv = ["aloelite-web"] + argv[1:]
        return web_main()
    args = _build_parser().parse_args(argv)
    if not args.file:
        return _fail("no file given: pass -f or set ALOELITE_FILE")
    bare = args.cmd is None and not (args.in_path or args.append_path)
    if args.chunk_size is not None:
        try:
            parse_size(args.chunk_size)
        except ValueError as e:
            return _fail(f"--chunk-size: {e}")
        creates = args.cmd == "volume" and args.volume_cmd == "create"
        if not (bare or creates):
            return _fail(_CHUNK_SIZE_SCOPE)
    if args.retention is not None or args.retention_on_delete is not None:
        try:
            _retention_flags(args)
        except SystemExit as e:
            return int(e.code or 0)
        volume_cmd = args.cmd == "volume" and args.volume_cmd in ("create", "set")
        if not (bare or volume_cmd):
            return _fail(_RETENTION_SCOPE)
    if args.cmd == "status":
        return _cmd_store_status(None, args)
    if not bare and is_file(args.file) and not os.path.exists(args.file):
        return _fail(
            f"{args.file}: no such file (run 'aloelite -f {args.file}' to create it)"
        )
    try:
        with Aloelite(args.file) as fs:
            if args.cmd is None and (args.in_path or args.append_path):
                if args.in_path and args.append_path:
                    return _fail("--in and --append are mutually exclusive")
                data = b"" if sys.stdin.isatty() else sys.stdin.buffer.read()
                with _mount(fs, args) as m:
                    if args.append_path:
                        m.put(args.append_path, data, append=True)
                    else:
                        m.put(args.in_path, data)
                return 0
            if args.cmd is None:
                if fs.list_volumes() and args.chunk_size is not None:
                    return _fail(_CHUNK_SIZE_SCOPE)
                if fs.list_volumes() and (
                    args.retention is not None or args.retention_on_delete is not None
                ):
                    return _fail(_RETENTION_SCOPE)
                if fs.list_volumes() and (
                    args.pin is not None or args.pin_file or args.pin_env
                ):
                    print(
                        "aloelite: note: this file already exists; pin flags "
                        "have no effect on the status view",
                        file=sys.stderr,
                    )
                return _cmd_status(fs, args)
            if args.cmd in _FS_VERBS:
                return _FS_VERBS[args.cmd](fs, args)
            with _mount(fs, args) as m:
                return _MOUNT_VERBS[args.cmd](m, args)
    except SystemExit as e:
        return int(e.code or 0)
    except errors.BadKey:
        return _fail("wrong PIN")
    except errors.EncryptionRequired as e:
        return _fail(str(e))
    except errors.ContainerExists:
        return _fail("already exists (use mkdir -p to tolerate)")
    except errors.FsError as e:
        return _fail(f"{e.code}: {e}")
    except ValueError as e:  # the engine's word for a caller's mistake
        return _fail(str(e))
    except OSError as e:
        return _fail(f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    sys.exit(main())
# Copyright Michael Godfrey 2026 | aloecraft.org <michael@aloecraft.org>
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
