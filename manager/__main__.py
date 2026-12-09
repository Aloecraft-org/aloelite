# ./manager/__main__.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
manager.__main__ — process entrypoint.

  python3 -m manager

Wires the store, supervisor, and API together; runs preflight before serving;
installs SIGTERM/SIGINT handlers that shut the supervisor down cleanly.
"""

from __future__ import annotations

import os
import signal
import sys

from .api import ALOELITE_ROOT, HOST_MNT_PREFIX, create_app
from .engine.preflight import (
    MANAGER_MNT,
    allow_other_usable,
    host_mount_dir,
    run_preflight,
)
from .engine.store import JsonVolumeStore
from .engine.supervisor import MountSupervisor

VOLUMES_JSON = os.path.join(ALOELITE_ROOT, "volumes.json")
# What the mount routes answer in direct-only mode, and the status bar shows.
MOUNTS_OFF = "FUSE mounts are off: start with --fuse"


def load_host_config():
    """The host's settings: $ALOELITE_CONFIG if set, else drive-manager.yaml
    in the data root if there is one, then the environment over either. A
    file that cannot be honoured stops the start rather than being half-read."""
    from .config import CONFIG_ENV, ConfigError, check, default_path, load

    path = os.environ.get(CONFIG_ENV) or None
    if path is None and os.path.exists(default_path(ALOELITE_ROOT)):
        path = default_path(ALOELITE_ROOT)
    try:
        config = load(path)
        check(config)  # now: a setting that cannot be honoured stops the start
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        raise SystemExit(2) from e
    return config


def build(store=None, supervisor=None, registry=None, config=None, state=None):
    """Construct the (store, supervisor, app) triple. Exposed for tests."""
    from .engine.direct import DirectSessionRegistry
    from .statedb import open_state, state_path

    config = config or load_host_config()
    state = state or open_state(state_path(ALOELITE_ROOT))

    store = store or JsonVolumeStore(VOLUMES_JSON)
    # On the host itself mounts are made under a folder of the user's, which
    # is also where a person finds them; allow_other only where the host
    # lets this user ask for it. In the container: /mnt, seen by the host
    # under HOST_MNT_PREFIX.
    host_mnt = host_mount_dir()
    direct_only = os.environ.get("ALOELITE_DIRECT_ONLY", "") not in ("", "0")
    supervisor = supervisor or MountSupervisor(
        store,
        aloelite_root=ALOELITE_ROOT,
        mnt_dir=host_mnt or MANAGER_MNT,
        allow_other=allow_other_usable() if host_mnt else True,
        # direct-only is the drive manager told not to mount: the mount
        # routes say so (503) instead of trying under the container's /mnt
        fuse_check=(lambda: MOUNTS_OFF) if direct_only else None,
    )
    registry = registry or DirectSessionRegistry()
    app = create_app(
        store,
        supervisor,
        registry=registry,
        aloelite_root=ALOELITE_ROOT,
        host_mnt_prefix=host_mnt or HOST_MNT_PREFIX,
        config=config,
        state=state,
    )
    return store, supervisor, app


_LOOPBACK = ("127.0.0.1", "localhost", "::1")


def _tls_kind() -> str:
    """Which certificate HTTPS is served with, for GET /health/status."""
    if os.environ.get("ALOELITE_TLS_CERT", ""):
        return "certificate"
    return "self-signed"


def _tls_not_after(ssl_context) -> float | None:
    """When the certificate of `ssl_context` (cert, key) expires, in Unix
    seconds; None for plain HTTP or a certificate that cannot be read."""
    if not ssl_context:
        return None
    from cryptography import x509

    try:
        with open(ssl_context[0], "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())
    except (OSError, ValueError):
        return None
    return cert.not_valid_after_utc.timestamp()


def _tls_context(host: str, users: bool = False):
    """Resolve TLS material, or refuse to serve credentials in the clear.

    `users` says sign-in is on. A password crosses the wire at each sign-in
    and the session cookie on every request after it, so sign-in off
    loopback is held to the same rule as WebDAV below.

    Returns an ssl_context for app.run, or None for plain HTTP.

    The refusal is narrow and deliberate. WebDAV authenticates with HTTP Basic
    where the password IS the volume PIN, so serving it unencrypted on a
    non-loopback address puts that PIN on the wire in base64 on every request
    -- and a single directory listing is dozens of requests. That is not a
    hardening nicety to warn about; it is handing out the key to the volume.
    Loopback is unaffected, plain HTTP without WebDAV is unaffected (the JSON
    API's own auth is a separate question, already warned about above), and
    ALOELITE_INSECURE=1 exists for someone terminating TLS in a reverse proxy,
    which is a legitimate and common deployment.
    """
    cert = os.environ.get("ALOELITE_TLS_CERT", "")
    key = os.environ.get("ALOELITE_TLS_KEY", "")
    self_signed = os.environ.get("ALOELITE_TLS_SELF_SIGNED", "") not in ("", "0")
    webdav = os.environ.get("ALOELITE_WEBDAV", "") not in ("", "0")
    insecure = os.environ.get("ALOELITE_INSECURE", "") not in ("", "0")

    if cert or key:
        if not (cert and key):
            print(
                "error: --tls-cert and --tls-key must be given together",
                file=sys.stderr,
            )
            raise SystemExit(2)
        for label, path in (("certificate", cert), ("private key", key)):
            if not os.path.exists(path):
                print(f"error: TLS {label} not found: {path}", file=sys.stderr)
                raise SystemExit(2)
        print(f"  tls: {cert}")
        return (cert, key)

    if self_signed:
        from .tls import ensure_self_signed, fingerprint

        cert, key = ensure_self_signed(ALOELITE_ROOT, host)
        print(f"  tls: self-signed {cert}")
        print(f"  sha256: {fingerprint(cert)}")
        print(
            "  self-signed: browsers warn, and the Windows WebDAV redirector "
            "refuses outright until this certificate is trusted on the client "
            "(compare the fingerprint above). See doc/WEBDAV.md."
        )
        return (cert, key)

    if webdav and host not in _LOOPBACK and not insecure:
        print(
            f"error: refusing to serve WebDAV on {host} without TLS.\n"
            "  WebDAV authenticates with HTTP Basic and the password is the "
            "volume PIN, so this would put the PIN on the wire in cleartext "
            "on every request.\n"
            "  Fix by one of:\n"
            "    --tls-self-signed          (encrypts; must be trusted per client)\n"
            "    --tls-cert C --tls-key K   (a certificate clients already trust)\n"
            "    --host 127.0.0.1           (keep it on loopback)\n"
            "    --insecure                 (you terminate TLS in front of this)",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if users and host not in _LOOPBACK and not insecure:
        print(
            f"error: refusing to serve sign-in on {host} without TLS.\n"
            "  Passwords and session cookies would cross the network in "
            "cleartext.\n"
            "  Fix by one of:\n"
            "    --tls-self-signed          (encrypts; must be trusted per client)\n"
            "    --tls-cert C --tls-key K   (a certificate clients already trust)\n"
            "    --host 127.0.0.1           (keep it on loopback)\n"
            "    --insecure                 (you terminate TLS in front of this)",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return None


def main() -> int:
    if any(a in ("-v", "--version") for a in sys.argv[1:]):
        from manager.web import _version

        print(f"aloelite {_version()}")
        return 0
    os.makedirs(ALOELITE_ROOT, exist_ok=True)
    store, supervisor, app = build()
    host_mnt = host_mount_dir()
    results = run_preflight(
        store,
        aloelite_root=ALOELITE_ROOT,
        mnt=host_mnt or MANAGER_MNT,
        host=host_mnt is not None,
    )
    app.config["PREFLIGHT_RESULTS"] = [
        {"name": r.name, "ok": r.ok, "fatal": r.fatal, "detail": r.detail}
        for r in results
    ]
    for mp in supervisor.auto_mount_all(log=app.logger.warning):
        app.logger.info("auto-mounted %s", mp)
    app.config["EVENTS"].note("manager.started")

    def _shutdown(signum, _frame):
        # Do NOT tear down here: blocking in a signal handler leaves the
        # process (and the port) alive. Just break out of app.run; the
        # finally below cleans up after the socket has closed.
        app.logger.info("signal %s received; shutting down", signum)
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    # Without a configured admin the manager has no authentication. On the
    # host itself (direct-only mode, or mounts in a folder of the user's)
    # bind loopback unless
    # explicitly overridden; the container/provisioner deployment keeps the
    # 0.0.0.0 default.
    users_on = app.config["USERS"].enabled
    direct_only = os.environ.get("ALOELITE_DIRECT_ONLY", "") not in ("", "0")
    # on the host itself (direct-only, or FUSE under a folder of the user's)
    local = direct_only or host_mnt is not None
    default_host = "127.0.0.1" if local else "0.0.0.0"
    host = os.environ.get("ALOELITE_API_HOST", default_host)
    if local and not users_on and host not in ("127.0.0.1", "localhost", "::1"):
        app.logger.warning(
            "binding %s: the manager API has no authentication — anyone who "
            "can reach this address can read and write every volume",
            host,
        )
    port = int(os.environ.get("ALOELITE_API_PORT", "8080"))

    ssl_context = _tls_context(host, users=users_on)
    scheme = "https" if ssl_context else "http"

    app.config["LISTEN"] = {
        "host": host,
        "port": port,
        "tls": _tls_kind() if ssl_context else None,
        "local": host in _LOOPBACK,
    }
    # when the certificate it serves expires, for GET /health/detail
    app.config["TLS_NOT_AFTER"] = _tls_not_after(ssl_context)
    display_host = "localhost" if host in ("127.0.0.1", "::1") else host
    print(f"aloelite drive manager: {scheme}://{display_host}:{port}/")
    print(f"  data root: {ALOELITE_ROOT}")
    config = app.config["CONFIG"]
    if config.source:
        print(f"  config: {config.source}")
    if users_on:
        print(f"  sign-in: on (admin: {config.admin[0]})")
    else:
        print("  sign-in: off (configure an admin to turn it on)")
    if direct_only:
        print("  mode: direct only (browser access; --fuse to also mount drives here)")
    elif host_mnt:
        print(f"  mounts: {host_mnt}")
    # threaded=True: mount/export endpoints block; serve them concurrently.
    try:
        app.run(host=host, port=port, threaded=True, ssl_context=ssl_context)
    finally:
        # Socket is closed by the time we get here. A second Ctrl-C during a
        # hung teardown raises KeyboardInterrupt and kills the process.
        try:
            supervisor.shutdown()
            app.config["DIRECT_REGISTRY"].shutdown()
        finally:
            store.close()
            app.config["STATE"].close()
    return 0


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
