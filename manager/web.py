# ./manager/web.py
# License: Apache-2.0
"""
manager.web — the `aloelite-web` console entrypoint.

`aloelite-web` with no arguments is the lowest-commitment path: direct
(browser) mode, loopback bind, ~/.aloelite root, no sudo, no FUSE
preflight. FUSE mounts on the host itself are opt-in with --fuse
(ALOELITE_DIRECT_ONLY=0), which makes them under `mounts` in the data
directory, or --mount-dir (ALOELITE_MNT), which names the folder: the same
loopback bind and root, no sudo. Where --fuse finds the container's layout
(a shared /mnt and CAP_SYS_ADMIN) it keeps it, which is also what `python3
-m manager` defaults to as before.

The env default must land before manager.api is imported, because
ALOELITE_ROOT is resolved at import time — hence this wrapper module
with its deferred import.
"""

import argparse
import os


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("aloelite")
    except PackageNotFoundError:
        return "unknown (not installed)"


def _checkout() -> dict | None:
    """The branch and commit the drive manager runs from, when it runs from
    a git checkout (an editable install), else None. Asked once at start."""
    import subprocess

    top = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if not os.path.exists(os.path.join(top, ".git")):
        return None
    found = {}
    for key, args in (
        ("commit", ["rev-parse", "--short", "HEAD"]),
        ("branch", ["rev-parse", "--abbrev-ref", "HEAD"]),
    ):
        try:
            out = subprocess.run(
                ["git", "-C", top, *args], capture_output=True, text=True, timeout=5
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if out.returncode != 0 or not out.stdout.strip():
            return None
        found[key] = out.stdout.strip()
    return found


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="aloelite-web",
        description="Aloelite web manager — browse, upload, and download "
        "files in aloelite filesystems from a browser.",
        epilog="Environment variables ALOELITE_API_PORT, ALOELITE_API_HOST, "
        "ALOELITE_ROOT, ALOELITE_DIRECT_ONLY, ALOELITE_MNT, ALOELITE_WEBDAV, "
        "ALOELITE_CONFIG, ALOELITE_TLS_CERT, ALOELITE_TLS_KEY, "
        "ALOELITE_TLS_SELF_SIGNED, and ALOELITE_INSECURE are honored when the "
        "corresponding flag is absent.",
    )
    ap.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"%(prog)s {_version()}",
    )
    ap.add_argument("-p", "--port", type=int, help="listen port (default 8080)")
    ap.add_argument(
        "--host",
        help="bind address (default 127.0.0.1; without a configured admin "
        "the API has no authentication, so binding wider exposes every "
        "volume)",
    )
    ap.add_argument("--root", help="data directory (default ~/.aloelite)")
    ap.add_argument(
        "--config",
        metavar="PATH",
        help="the host's settings file (default: drive-manager.yaml in the "
        "data directory, if it exists). Naming an admin there turns sign-in "
        "on; see manager/config.py for every setting.",
    )
    ap.add_argument(
        "--hash-password",
        action="store_true",
        help="read a password (prompted, or from stdin when piped), print "
        "its hash for admin.password_hash in the settings file, and exit",
    )
    ap.add_argument(
        "--auth",
        choices=["cookie", "off"],
        help="client auth for encrypted volume content (default cookie: "
        "each browser/device proves the PIN once and holds its own "
        "session; without one, encrypted content answers 401). 'off': any "
        "client may use an unlocked volume (trusted networks).",
    )
    ap.add_argument(
        "--fuse",
        action="store_true",
        help="make FUSE mounts. On a host: under 'mounts' in the data "
        "directory, as --mount-dir would with that folder. In the "
        "container (a shared /mnt and CAP_SYS_ADMIN): under /mnt.",
    )
    ap.add_argument(
        "--mount-dir",
        metavar="PATH",
        help="make FUSE mounts on this host under PATH, not where --fuse "
        "would: a folder the user "
        "running this can write, made if it is not there. Needs fuse3 and "
        "the [fuse] extra, and no root. A drive is mounted at PATH/<name>. "
        "Other users see a mount only where /etc/fuse.conf has "
        "user_allow_other.",
    )
    ap.add_argument(
        "--webdav",
        action="store_true",
        help="serve WebDAV at /dav/<volume-id> (RFC 4918 "
        "class 2: LOCK/UNLOCK, so macOS Finder mounts read-write and the "
        "Windows redirector survives its first save) for each drive or "
        "volume it is then turned on for, in the page or with PUT "
        "/filesystems/<id>/webdav. Off by default; "
        "encrypted volumes authenticate with HTTP Basic where the password "
        "is the PIN, so serving this off loopback requires TLS "
        "(--tls-self-signed or --tls-cert/--tls-key).",
    )
    ap.add_argument(
        "--tls-cert",
        metavar="PATH",
        help="PEM certificate to serve HTTPS with (requires --tls-key). Use a "
        "certificate your clients already trust; the Windows WebDAV "
        "redirector refuses untrusted ones outright.",
    )
    ap.add_argument(
        "--tls-key",
        metavar="PATH",
        help="PEM private key matching --tls-cert",
    )
    ap.add_argument(
        "--tls-self-signed",
        action="store_true",
        help="serve HTTPS with a self-signed certificate, generated once into "
        "<root>/tls and reused. Encrypts the PIN, but every client must be "
        "told to trust it (the SHA-256 fingerprint is printed at startup).",
    )
    ap.add_argument(
        "--insecure",
        action="store_true",
        help="permit WebDAV, or sign-in, on a non-loopback address without "
        "TLS. Only for when something in front of this terminates TLS: "
        "otherwise the Basic-auth PIN, passwords and session cookies cross "
        "the network in cleartext.",
    )
    args = ap.parse_args()

    if args.hash_password:
        import getpass
        import sys

        from .users import PASSWORD_MIN, hash_password

        if sys.stdin.isatty():
            secret = getpass.getpass("Password: ")
            if secret != getpass.getpass("Again: "):
                print("error: the two entries differ", file=sys.stderr)
                return 2
        else:
            secret = sys.stdin.readline().rstrip("\r\n")
        if len(secret) < PASSWORD_MIN:
            print(
                f"error: a password is at least {PASSWORD_MIN} characters",
                file=sys.stderr,
            )
            return 2
        print(hash_password(secret))
        return 0
    if args.config:
        os.environ["ALOELITE_CONFIG"] = args.config

    if args.tls_cert:
        os.environ["ALOELITE_TLS_CERT"] = args.tls_cert
    if args.tls_key:
        os.environ["ALOELITE_TLS_KEY"] = args.tls_key
    if args.tls_self_signed:
        os.environ["ALOELITE_TLS_SELF_SIGNED"] = "1"
    if args.insecure:
        os.environ["ALOELITE_INSECURE"] = "1"

    if args.port is not None:
        os.environ["ALOELITE_API_PORT"] = str(args.port)
    if args.host:
        os.environ["ALOELITE_API_HOST"] = args.host
    if args.root:
        os.environ["ALOELITE_ROOT"] = args.root
    if args.auth:
        os.environ["ALOELITE_AUTH"] = args.auth
    if args.fuse:
        os.environ["ALOELITE_DIRECT_ONLY"] = "0"
    if args.mount_dir:
        os.environ["ALOELITE_MNT"] = os.path.abspath(os.path.expanduser(args.mount_dir))
    if os.environ.get("ALOELITE_MNT"):
        # mounting is what the folder is for
        os.environ["ALOELITE_DIRECT_ONLY"] = "0"
    if args.webdav:
        os.environ["ALOELITE_WEBDAV"] = "1"
    os.environ.setdefault("ALOELITE_DIRECT_ONLY", "1")
    if os.environ["ALOELITE_DIRECT_ONLY"] in ("", "0") and not os.environ.get(
        "ALOELITE_MNT"
    ):
        # Asked to mount, with no folder named. In the container that is
        # /mnt, as it always was. Anywhere else the container's layout
        # cannot start, so the mounts get a folder inside the data folder.
        from .engine.preflight import default_host_mount_dir, in_container_layout

        if not in_container_layout():
            os.environ["ALOELITE_MNT"] = default_host_mount_dir(
                os.environ.get("ALOELITE_ROOT") or "~/.aloelite"
            )

    # os.geteuid does not exist on Windows, and this note is a POSIX-only
    # courtesy about /root/.aloelite. Guarding it rather than calling it
    # unconditionally is the difference between the manager starting on Windows
    # and dying with AttributeError before it binds a socket -- which matters
    # because Windows is precisely where the WebDAV frontend is the only way in
    # (no FUSE) and the manager is expected to run on the same machine.
    if (
        hasattr(os, "geteuid")
        and os.geteuid() == 0
        and not args.root
        and not os.environ.get("ALOELITE_ROOT")
    ):
        print(
            "note: running as root — data will live in /root/.aloelite. "
            "sudo is not required for direct mode."
        )

    from .__main__ import main as _main

    return _main()


if __name__ == "__main__":  # pragma: no cover - exercised as a subprocess
    # `python -m manager.web`, for the same reason aloelite/__main__.py
    # exists: on Windows the console scripts land in a Scripts\ directory
    # that is often not on PATH, and this is the server people actually
    # need to start.
    import sys

    sys.exit(main())
