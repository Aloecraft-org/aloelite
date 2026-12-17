# ./manager/api.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
manager.api — the drive manager's HTTP API.

`create_app(store, supervisor, ...)` returns a Flask app. The app talks to the
metadata store and the mount supervisor through their interfaces only; volume
creation uses Aloelite (imported lazily so this module imports without the
aloelite package, e.g. for unit tests with fakes). Checkpoint/export open the
backing SQLite file *directly* (via aloelite._sqlite), independent of any live FUSE
mount — that is what lets a backup run while the volume is mounted.

Endpoints:
  POST   /volumes                 create (no mount)
  DELETE /volumes/<id>            delete (unmount first if needed)
  GET    /volumes                 list with mount status
  POST   /volumes/<id>/mount      mount
  DELETE /volumes/<id>/mount      unmount
  GET    /volumes/<id>/mount      mount status
  GET    /volumes/<id>/stat       backing-file metadata (cheap poll target)
  GET    /volumes/<id>/export     checkpoint + stream the .sqlite
  GET    /volumes/<id>/info       what a volume is and what it keeps
  PATCH  /volumes/<id>/info       change what it keeps (retention)
  POST   /volumes/<id>/prune      free up space: remove what it no longer keeps
  POST   /volumes/<id>/pin        change an encrypted volume's PIN
  POST   /volumes/<id>/checkpoint wal_checkpoint(TRUNCATE)
  POST   /filesystems            create a drive, with the volumes it starts with
  DELETE /filesystems/<id>        delete a drive and every volume in it
  POST   /filesystems/<id>/mount  mount a drive: one directory, a volume each
  DELETE /filesystems/<id>/mount  unmount a drive and the volumes under it
  PUT    /filesystems/<id>/webdav whether WebDAV serves a drive's volumes
  PUT    /volumes/<id>/webdav     whether WebDAV serves a volume
  GET    /events                  what was done here, and by whom (events.py)
  GET    /policy                  what the host lets the caller do (config.py)
  GET    /s3                      what the S3 frontend serves and did (s3.py)
  GET    /shortcuts               the caller's pinned and recent items
  PUT    /shortcuts/pinned        pin a file or a folder
  DELETE /shortcuts/pinned        unpin it
  POST   /shortcuts/recent        a file was opened: one more recent item
  GET    /                        the Drive Manager web UI (manager/ui)
  GET    /admin                   where the UI used to live; redirects to /

manager/api-spec.yaml lists every route, and manager/test_api_spec.py holds
the two to each other.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import re
import shutil
import time
import uuid
from contextlib import ExitStack, contextmanager

from flask import (
    Flask,
    Response,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
)

from aloelite._sqlite import sqlite3

from . import errors as merr
from . import health as health_probes
from . import httprange
from .config import Config, chunk_size_range, human_size
from .config import check as check_config
from .config import load as load_config
from .engine import limits
from .engine.direct import (
    FRONTEND_DIRECT,
    FRONTEND_FUSE,
    DirectSessionRegistry,
    drop_unwritten,
    mounts_of_others,
)
from .engine.preflight import MNT_ENV
from .engine.store import (
    FilesystemRecord,
    VolumeRecord,
    VolumeStore,
    drive_webdav_on,
    webdav_on,
)
from .engine.supervisor import MOUNT_NAME_RE
from .events import KINDS as EVENT_KINDS
from .events import PAGE_DEFAULT as EVENTS_PAGE
from .events import Events
from .events import labels as event_labels
from .shortcuts import Shortcuts, TooManyPins, norm_path
from .statedb import StateDb, open_state
from .users import COOKIE as USER_COOKIE
from .users import BadCredentials, Throttled, UserError, Users


def _default_root() -> str:
    if os.environ.get("ALOELITE_ROOT"):
        return os.environ["ALOELITE_ROOT"]
    if os.environ.get("ALOELITE_DIRECT_ONLY", "") not in ("", "0"):
        return os.path.expanduser("~/.aloelite")
    if os.environ.get(MNT_ENV):  # on the host itself, with FUSE
        return os.path.expanduser("~/.aloelite")
    return "/aloelite-root"


ALOELITE_ROOT = _default_root()
HOST_MNT_PREFIX = "/mnt/aloelite"  # host-visible path consumers bind-mount
# A drive's or a volume's name as a directory name (supervisor.MOUNT_NAME_RE):
# each run of other characters becomes one of these.
_DIR_NAME_FILL = "-"
# Why a volume was left out of its drive's mount without anything having gone
# wrong: it can be mounted to the drive afterwards. Any other reason is a
# mount that failed.
_NOT_MOUNTED_YET = ("PIN required", "wrong PIN", "mounted elsewhere")
# Where the WebDAV frontend (manager/dav.py) is served, when the host serves
# it: a volume's address is this, its id and a slash.
DAV_PREFIX = "/dav"
# A WebDAV setting in the words of the history: a drive's, then a volume's.
_WEBDAV_SET_DRIVE = {True: "on", False: "off", None: "to the default"}
_WEBDAV_SET_VOLUME = {True: "on", False: "off", None: "to its drive's setting"}
_STREAM_CHUNK = 1 << 20
_LOG = logging.getLogger(__name__)

# The host's "who may do this" settings (manager/config.py), each with the
# words its refusal ends in. GET /policy reports them under the name after
# the dot. What each one guards:
#   policy.create_drive    POST /filesystems, POST /volumes without fs_id
#   policy.import_drive    POST /filesystems/import
#   policy.download_drive  GET /filesystems/<fid>/export, GET /volumes/<vid>/export
#   policy.volume_settings PATCH /volumes/<vid>/info, POST /volumes/<vid>/pin
#   policy.webdav          PUT /filesystems/<fid>/webdav, PUT /volumes/<vid>/webdav
# policy.max_upload_size guards POST /volumes/<vid>/files/upload and the import.
# policy.max_drive_size is held by SQLite on every connection opened here and
# by the session registry (manager/engine/limits.py); a write it stops is a 507.
# policy.chunk_size_min and policy.chunk_size_max bound `chunk_size` on
# POST /volumes.
_POLICY_WHO = {
    "policy.create_drive": "create a drive",
    "policy.import_drive": "import a drive",
    "policy.download_drive": "download a drive",
    "policy.volume_settings": "change a volume's settings",
    "policy.webdav": "change WebDAV settings",
}
# GET /policy's `host_mount` when the app was built without a mount supervisor
# (create_app(store, None)): the mount routes have nothing to mount with.
_NO_SUPERVISOR = "this drive manager makes no host mounts"

# Text-ish extensions that an inline (preview) download must serve as
# text/plain. mimetypes.guess_type is actively wrong for a preview here: it
# maps .md to text/markdown and .csv to text/csv (browsers download both
# rather than display them), returns None for .toml/.ini/.go/.log/.env (so
# they fell through to octet-stream, i.e. a download prompt), and maps .rs to
# application/rls-services+xml, which renders as an XML parse error. A
# preview is a text view in every one of these cases, so say so.
#
# .html/.htm and .svg are deliberately absent: those have real renderable
# types and the preview already displays them (HTML inside the sandboxed
# iframe, SVG through the image path).
_TEXT_EXTS = frozenset(
    """
    txt text md markdown rst log out err json jsonl ndjson csv tsv
    yaml yml toml ini cfg conf config env properties xml plist
    py pyi js mjs cjs ts tsx jsx css scss sass less
    sh bash zsh fish ps1 bat rs go c h cc cpp hpp cs java kt kts swift
    rb php pl pm lua r jl sql graphql proto tf hcl
    diff patch srt vtt sub gitignore gitattributes dockerignore editorconfig
    """.split()
)


def _upload_name(raw: str) -> str | None:
    """The name an uploaded file is stored under: the last part of the name
    the client sent. None for a name that is not one."""
    name = os.path.basename(raw.replace("\\", "/"))
    return None if not name or name in (".", "..") else name


def _inline_mimetype(name: str) -> str:
    """Content-Type for an inline (preview) download of `name`.

    Text-ish content is forced to text/plain so the browser renders it in the
    preview iframe instead of offering a download. Bare type only, no
    parameters: werkzeug appends `; charset=utf-8` to any text/* mimetype
    itself, and passing a charset here gets it stamped on twice.

    A file with no extension at all (Makefile, LICENSE, .bashrc) counts as
    text -- the same rule the UI's canEdit() applies, so the Edit button and
    the preview link agree about what a file is.
    """
    base = os.path.basename(name).lower()
    # base[1:] so a leading dot (".bashrc", ".gitignore") is not read as an
    # extension separator.
    has_ext = "." in base[1:]
    if not has_ext:
        return "text/plain"
    if base.rsplit(".", 1)[-1] in _TEXT_EXTS:
        return "text/plain"
    return mimetypes.guess_type(base)[0] or "application/octet-stream"


# --- direct-SQLite helpers (independent of FUSE) ---------------------------
def _wal_checkpoint_truncate(sqlite_path: str) -> tuple[int, int]:
    """Run PRAGMA wal_checkpoint(TRUNCATE) on the backing file directly.
    Returns (frames_checkpointed, frames_remaining)."""
    con = sqlite3.connect(sqlite_path, timeout=5.0)
    try:
        con.execute("PRAGMA busy_timeout=5000")
        busy, log, checkpointed = con.execute(
            "PRAGMA wal_checkpoint(TRUNCATE)"
        ).fetchone()
        remaining = max(int(log) - int(checkpointed), 0) if busy == 0 else int(log)
        return int(checkpointed), remaining
    finally:
        con.close()


def _s3_credentials_from_env() -> dict:
    """One access key from the environment, for the common single-job case.

    The secret is read from ALOELITE_S3_SECRET_KEY, or from the file named by
    ALOELITE_S3_SECRET_FILE -- the file form exists so a deployment can hand
    the secret over without it appearing in the process environment, where
    anything that can read /proc can see it.
    """
    from .sigv4 import Credentials

    key = os.environ.get("ALOELITE_S3_ACCESS_KEY", "").strip()
    secret = os.environ.get("ALOELITE_S3_SECRET_KEY", "")
    secret_file = os.environ.get("ALOELITE_S3_SECRET_FILE", "").strip()
    if secret_file and not secret:
        try:
            with open(secret_file) as f:
                secret = f.read().strip()
        except OSError as e:
            raise RuntimeError(
                "ALOELITE_S3_SECRET_FILE %r could not be read: %s" % (secret_file, e)
            ) from e
    if not key or not secret:
        return {}
    scope = [b.strip() for b in os.environ.get("ALOELITE_S3_BUCKETS", "").split(",")]
    buckets = {b for b in scope if b} or None
    return {key: Credentials(secret, buckets)}


def create_app(
    store: VolumeStore,
    supervisor,
    *,
    registry: DirectSessionRegistry | None = None,
    aloelite_root: str = ALOELITE_ROOT,
    host_mnt_prefix: str = HOST_MNT_PREFIX,
    auth_mode: str | None = None,
    webdav: bool | None = None,
    s3: bool | None = None,
    s3_credentials: dict | None = None,
    config: Config | None = None,
    state: StateDb | None = None,
) -> Flask:
    from .ui import STATIC_DIR, TEMPLATES_DIR

    # The UI is a self-contained bundle (manager.ui) served verbatim; the
    # Flask wiring here is this implementation's way of doing what any
    # other language's server does with the same directory.
    app = Flask(
        __name__,
        template_folder=str(TEMPLATES_DIR),
        static_folder=str(STATIC_DIR),
    )
    registry = registry or DirectSessionRegistry()
    app.config["DIRECT_REGISTRY"] = registry  # reachable for shutdown/tests
    # The host's switch for the WebDAV frontend, which is registered at the
    # end of this function. The WebDAV settings below ask for it.
    if webdav is None:
        webdav = os.environ.get("ALOELITE_WEBDAV", "") not in ("", "0")
    app.config["WEBDAV"] = bool(webdav)
    # What GET /health/status says of this process: when it started (a page that
    # sees another time has outlived a restart), what it runs, and where it
    # listens, which only the entrypoint knows (manager/__main__.py).
    from .web import _checkout, _version

    app.config["STARTED"] = time.time()
    app.config["VERSION"] = _version()
    app.config["CHECKOUT"] = _checkout()
    app.config.setdefault("LISTEN", None)
    # "cookie" (default): the auth gate IS encryption. An unencrypted volume
    # is open to every client exactly as before -- no cookie, no CSRF header,
    # existing scripts and workflows unchanged. An ENCRYPTED volume is
    # per-client: each browser/device proves the PIN once, gets an HttpOnly
    # session cookie backed by ITS OWN engine mount row (per-client token,
    # lock attribution; the mounts listing reads as an audit of who is
    # attached), and content routes (files, export, checkpoint) answer 401
    # without one. Mounting/unlocking itself stays open to everyone -- the
    # PIN, not reachability, is what admits a device. Applies to the direct
    # frontend; a FUSE-frontend mountpoint is served by the kernel to local
    # processes and has no per-HTTP-client identity to check.
    # "off": legacy behavior -- even encrypted volumes, once unlocked by
    # anyone, are usable by any client that can reach the manager.
    auth_mode = auth_mode or os.environ.get("ALOELITE_AUTH", "cookie")
    if auth_mode not in ("off", "cookie"):
        raise ValueError(f"ALOELITE_AUTH must be 'off' or 'cookie', not {auth_mode!r}")
    cookie_auth = auth_mode == "cookie"

    # -- who is asking -------------------------------------------------------
    # Sign-in is off until the host configures an admin (manager/config.py),
    # and then it gates everything below except the routes a person needs in
    # order to sign in. `state` is the drive manager's own database; left out,
    # it lives in memory, which is what a test wants and never what
    # manager/__main__.py passes.
    config = config or load_config()
    check_config(config)  # ConfigError: a setting this start cannot honour
    state = state or open_state(":memory:")
    users = Users(
        state,
        admin=config.admin,
        session_days=config.get("session.days"),
        lockout=lambda: (
            config.get("signin.lockout_attempts"),
            config.get("signin.lockout_seconds"),
        ),
    )
    app.config["USERS"] = users
    app.config["STATE"] = state
    app.config["CONFIG"] = config
    session_seconds = int(config.get("session.days")) * 86400
    events = Events(state, keep=config.get("events.keep"))
    app.config["EVENTS"] = events
    shortcuts = Shortcuts(state)

    # -- what the host allows --------------------------------------------------
    # The policy.* settings are asked for on each request, never copied here,
    # so one that is flagged `runtime` can change under a running drive
    # manager once there is a page for it.
    def _may(name: str) -> bool:
        who = config.get(name)
        if who == "everyone":
            return True
        return who == "admins" and bool(g.get("user") and g.user.admin)

    def _refused(name: str):
        """The 403 for something the host does not let this caller do, or
        None when it does."""
        if _may(name):
            return None
        only = "lets only admins" if config.get(name) == "admins" else "lets nobody"
        return jsonify(error=f"this host {only} {_POLICY_WHO[name]}"), 403

    # The drive size limit is not checked here: SQLite holds it, on every
    # connection the registry opens for the page, WebDAV and S3.
    registry.drive_limit = lambda: config.get("policy.max_drive_size")

    def _drive_full():
        """The 507 for a write SQLite would not grow the file for."""
        limit = config.get("policy.max_drive_size")
        why = (
            f"this host limits a drive to {human_size(limit)}"
            if limit
            else "the host's disk is full"
        )
        return jsonify(error=f"the drive is full: {why}"), 507

    def _drive_too_large(size: int | None):
        """The 413 for a drive file of `size` bytes that is past the limit,
        or None. An import is a whole drive arriving at once."""
        limit = config.get("policy.max_drive_size")
        if not limit or size is None or size <= limit:
            return None
        return jsonify(
            error=f"larger than a drive may be on this host ({human_size(limit)})"
        ), 413

    def _upload_too_large():
        """The refusal for a request body past policy.max_upload_size, or
        None. It reads the request's own Content-Length, so nothing of an
        oversized body is read; a request that does not say how large it is
        cannot be held to the limit and is refused for that."""
        limit = config.get("policy.max_upload_size")
        if not limit:
            return None
        length = request.content_length
        if length is None:
            return jsonify(
                error="this host limits uploads, so a request has to say how "
                "large it is (Content-Length)"
            ), 411
        if length > limit:
            return jsonify(
                error=f"larger than this host takes in one upload ({human_size(limit)})"
            ), 413
        return None

    # Endpoints reachable without a session: the page (it holds the sign-in
    # form), its assets, liveness, and the session routes themselves.
    # Of the probes, detail and metrics decide for themselves who may read
    # them: an admin, or a monitoring service with health.token.
    open_endpoints = frozenset(
        {"static", "index", "admin", "health", "session_state", "sign_in", "sign_out"}
        | health_probes.OPEN_ENDPOINTS
    )
    # Frontends that carry their own credentials on every request and whose
    # clients (Finder, litestream) cannot hold a session cookie.
    own_credentials = frozenset({"dav", "s3"})

    def _has_custom_header() -> bool:
        # A cross-site form cannot set either header, so one of them proves
        # the request came from this origin's script (or a deliberate client).
        return request.headers.get("X-Aloelite") == "1" or bool(
            request.headers.get("X-Aloelite-Token")
        )

    @app.before_request
    def _who_is_asking():
        g.user = None
        if not users.enabled:
            return None
        g.user = users.user_for(request.cookies.get(USER_COOKIE))
        if request.blueprint in own_credentials or request.endpoint is None:
            return None
        if request.endpoint in open_endpoints:
            return None
        if g.user is None:
            return jsonify(error="sign in required"), 401
        if (
            request.method not in ("GET", "HEAD", "OPTIONS")
            and not _has_custom_header()
        ):
            # the session cookie is ambient, so a state change must prove it
            # was not triggered from another site
            return jsonify(error="missing X-Aloelite header"), 403
        return None

    def _principal() -> str | None:
        """The signed-in user's name, which the engine records on a mount."""
        return g.user.name if g.get("user") else None

    def _note(
        kind: str,
        *,
        rec: VolumeRecord | None = None,
        fsr: FilesystemRecord | None = None,
        user: str | None = None,
        subject: str | None = None,
        detail: dict | None = None,
    ) -> None:
        """Add one event to the history, after the thing it names has
        happened (Events.note: a history that cannot be written is logged,
        and does not fail a request whose work is done). `rec` and `fsr` say
        which volume and drive; a volume brings its drive along. The user is
        whoever is signed in unless given."""
        if rec is not None and fsr is None:
            fsr = store.get_fs(rec.fs_id)
        events.note(
            kind,
            user=user or _principal(),
            volume=rec.id if rec else None,
            volume_name=rec.name if rec else None,
            drive=fsr.id if fsr else None,
            drive_name=fsr.display_name if fsr else None,
            subject=subject,
            detail=detail,
        )

    def _gated(rec: VolumeRecord) -> bool:
        return cookie_auth and rec.encrypted

    def _cookie_name(vid: str) -> str:
        return f"aloe_m_{vid}"

    def _client_token(vid: str) -> str | None:
        # Bearer header first (the UI's path: explicit, immune to browser
        # cookie policy -- ENCRYPTION.md's "client holds only T" shape), then
        # the cookie (curl-with-jar and older clients).
        return request.headers.get("X-Aloelite-Token") or request.cookies.get(
            _cookie_name(vid)
        )

    def _set_session_cookie(resp, vid: str, token: str):
        resp.set_cookie(
            _cookie_name(vid),
            token,
            # /volumes (not /volumes/<vid>): the listing endpoint must see the
            # cookie so it can answer "attached" truthfully per client
            path="/volumes",
            httponly=True,
            samesite="Lax",
            secure=request.is_secure,
        )
        return resp

    def _csrf_check() -> None:
        # Cookie auth resurrects CSRF (bearer-in-JS never had it). SameSite=Lax
        # covers modern browsers; requiring a custom header the same-origin UI
        # always sends closes it entirely -- a cross-site form can't set one.
        if request.headers.get("X-Aloelite-Token"):
            return  # explicit bearer credential: nothing ambient to ride
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.headers.get("X-Aloelite") != "1":
                raise merr.CsrfRejected("missing X-Aloelite header")

    def _host_path(volume_id: str) -> str:
        return f"{host_mnt_prefix.rstrip('/')}/{volume_id}"

    # -- a drive's mount -------------------------------------------------------
    # One directory on the host per mounted drive, and each of its volumes
    # mounted under it as a subdirectory (supervisor.mount_drive, and
    # mount(..., under=)). The drive's record says where; a volume's record
    # says where it is, as for any other FUSE mount.
    def _dir_name(text: str, fallback: str) -> str:
        """`text` as one directory name, or `fallback` when nothing of it
        is left ("My photos" -> "My-photos", "..": the fallback)."""
        name = re.sub(r"[^A-Za-z0-9._-]+", _DIR_NAME_FILL, text or "")
        name = name.lstrip(".-")[:128].rstrip(_DIR_NAME_FILL)
        return name if MOUNT_NAME_RE.fullmatch(name) else fallback

    def _volume_dir(rec: VolumeRecord) -> str:
        """The subdirectory a volume takes under its drive's mount: its name,
        or its id when another volume of the drive would take the same one,
        or holds it already (mounted under the name it had before a rename)."""
        mine = _dir_name(rec.name, rec.id)
        for other in store.volumes_of(rec.fs_id):
            if other.id == rec.id:
                continue
            held = os.path.basename((other.mountpoint or "").rstrip("/"))
            if mine in (_dir_name(other.name, other.id), held):
                return rec.id
        return mine

    def _under_drive(rec: VolumeRecord, fsr: FilesystemRecord | None) -> bool:
        return bool(
            fsr is not None
            and fsr.mountpoint
            and rec.mountpoint
            and rec.mountpoint.startswith(fsr.mountpoint.rstrip("/") + "/")
        )

    def _volume_host_path(rec: VolumeRecord) -> str | None:
        """Where the host sees a FUSE-mounted volume."""
        if not rec.mounted or rec.frontend == FRONTEND_DIRECT or not rec.mountpoint:
            return None
        fsr = store.get_fs(rec.fs_id)
        leaf = os.path.basename(rec.mountpoint.rstrip("/"))
        if _under_drive(rec, fsr):
            return _host_path(f"{fsr.mount_name}/{leaf}")
        return _host_path(leaf)

    def _drive_mount(fsr: FilesystemRecord) -> dict | None:
        if not fsr.mountpoint:
            return None
        return {
            "name": fsr.mount_name,
            "mountpoint": fsr.mountpoint,
            "host_path": _host_path(fsr.mount_name),
        }

    # -- WebDAV settings -----------------------------------------------------
    # The host's switch is the gate: without it a drive and a volume report
    # null and nothing can be set. Under it, store.webdav_on is the rule.
    def _drive_webdav(fsr: FilesystemRecord) -> dict | None:
        if not app.config["WEBDAV"]:
            return None
        return {"setting": fsr.webdav, "on": drive_webdav_on(fsr)}

    def _volume_webdav(rec: VolumeRecord) -> dict | None:
        """A volume's setting, what is in force for it (`on`), whether a
        client gets it right now (`served`: a volume mounted on the host is
        not, while it is), and the path of its address."""
        if not app.config["WEBDAV"]:
            return None
        on = webdav_on(rec, store.get_fs(rec.fs_id))
        return {
            "setting": rec.webdav,
            "on": on,
            "served": on and _volume_host_path(rec) is None,
            "path": f"{DAV_PREFIX}/{rec.id}/",
        }

    def _webdav_refused():
        """Why nobody, or not this caller, sets WebDAV here; None to proceed."""
        if not app.config["WEBDAV"]:
            return jsonify(error="this host does not serve WebDAV"), 409
        return _refused("policy.webdav")

    def _webdav_wanted():
        """The request's `enabled` as (value, None), or (None, the 400)."""
        body = request.get_json(silent=True)
        enabled = body.get("enabled", "") if isinstance(body, dict) else ""
        if enabled is not None and not isinstance(enabled, bool):
            return None, (jsonify(error="enabled must be true, false or null"), 400)
        return enabled, None

    def _end_attachments(rec: VolumeRecord) -> None:
        """A volume has one frontend. Mounted on the host, every client
        reads it through that mount, so the sessions browsers and WebDAV
        hold are closed."""
        try:
            registry.lock(rec)
        except merr.NotMounted:
            return
        _note("volume.detached", rec=rec)

    def _fuse_mount(rec: VolumeRecord, pin: bytes | None, directory, **where) -> str:
        """Mount a volume on the host: supervisor.mount, its result and its
        errors, after the sessions the volume has are ended. They are ended
        first because the engine refuses a host mount of a volume a session
        still holds (MountConflict: the mount takes no overlap). What can be
        known to fail is asked before that, so that it costs nobody a
        session: the directory's name, whether the host has FUSE, and an
        encrypted volume's PIN. A mount that fails after it leaves the
        volume detached, and the record says so."""
        attached = rec.mounted and rec.frontend == FRONTEND_DIRECT
        if attached and MOUNT_NAME_RE.fullmatch(directory or ""):
            supervisor.require_fuse()  # FuseUnavailable, as the mount would raise
            if rec.encrypted and registry.is_unlocked(rec.id):
                try:
                    # BadPin or EncryptionMismatch, as the mount would raise
                    registry.detach(rec, registry.attach(rec, pin))
                except merr.NotMounted:
                    pass  # its last session ended meanwhile
            _end_attachments(rec)
            rec.mounted = False
            rec.mountpoint = None
            rec.frontend = None
            store.put(rec)
        return supervisor.mount(rec, pin, mp_path=directory, **where)

    def _mount_to_drive(rec: VolumeRecord, fsr: FilesystemRecord, pin) -> dict:
        """Mount one volume under its drive's directory, and say how it went.
        One volume's failure is reported, never raised: the others are still
        mounted."""
        out = {"id": rec.id, "name": rec.name, "mounted": False}
        if rec.mounted and rec.frontend != FRONTEND_DIRECT:
            out["reason"] = "mounted elsewhere"
            return out
        if rec.encrypted and not pin:
            out["reason"] = "PIN required"
            return out
        directory = _volume_dir(rec)
        try:
            mountpoint = _fuse_mount(
                rec, pin.encode() if pin else None, directory, under=fsr.mount_name
            )
        except (merr.BadPin, merr.EncryptionMismatch):
            out["reason"] = "wrong PIN"
            return out
        except merr.MountTimeout:
            out["reason"] = "not ready in time"
            return out
        except (
            merr.AlreadyMounted,
            merr.BadMountName,
            merr.FuseUnavailable,
            merr.MountFailed,
        ) as e:
            out["reason"] = str(e) or "mount failed"
            return out
        rec.mounted = True
        rec.mountpoint = mountpoint
        rec.frontend = "fuse"
        store.put(rec)
        host_path = _host_path(f"{fsr.mount_name}/{directory}")
        _note(
            "volume.mounted",
            rec=rec,
            subject=mountpoint,
            detail={"host_path": host_path},
        )
        out.update(mounted=True, mountpoint=mountpoint, host_path=host_path)
        return out

    def _unmount_drive(fsr: FilesystemRecord) -> None:
        """Unmount the volumes under a drive's directory, then remove it."""
        for rec in store.volumes_of(fsr.id):
            if not (rec.mounted and _under_drive(rec, fsr)):
                continue
            try:
                supervisor.unmount(rec)
            except merr.NotMounted:
                pass  # its process is already gone
            rec.mounted = False
            rec.mountpoint = None
            rec.frontend = None
            store.put(rec)
            _note("volume.unmounted", rec=rec)
        supervisor.unmount_drive(fsr.mountpoint)
        fsr.mount_name = None
        fsr.mountpoint = None
        store.put_fs(fsr)

    def _sqlite_path(fs_id: str) -> str:
        return os.path.join(aloelite_root, f"{fs_id}.sqlite")

    def _require(volume_id: str) -> VolumeRecord | None:
        return store.get(volume_id)

    def _client_guard(rec: VolumeRecord):
        """Gated volumes only: the request must hold a valid client session.
        Guards whole-file surfaces (export, checkpoint) that bypass the
        per-mount path. Returns an error response, or None to proceed."""
        if not _gated(rec):
            return None
        try:
            with registry.session(rec.id, token=_client_token(rec.id)):
                return None
        except (merr.NotMounted, merr.NotAuthorized):
            return jsonify(error="attach required (no session for this client)"), 401

    # -- creating volumes, alone or with their drive ---------------------------
    def _volume_wanted(spec) -> tuple[tuple | None, tuple | None]:
        """One volume as a request describes it: ((name, encrypted, pin),
        None), or (None, the 400)."""
        if not isinstance(spec, dict):
            return None, (jsonify(error="a volume is {name, encrypted, pin}"), 400)
        name = spec.get("name")
        encrypted = bool(spec.get("encrypted", False))
        pin = spec.get("pin")
        if not name or not isinstance(name, str):
            return None, (jsonify(error="name is required"), 400)
        if encrypted and not pin:
            return None, (
                jsonify(error="pin is required when encrypted is true"),
                400,
            )
        if not encrypted and pin:
            return None, (
                jsonify(error="pin must be omitted when encrypted is false"),
                400,
            )
        return (name, encrypted, pin), None

    def _chunk_size_wanted(body: dict) -> tuple[int, tuple | None]:
        """The chunk size a request asks for, or the host's usual one. A
        volume's chunk size is fixed when it is made (CV-1), so the host's
        range is held here and nowhere else."""
        low, high, chunk_size = chunk_size_range(config)
        if body.get("chunk_size") is not None:
            chunk_size = body["chunk_size"]
            if isinstance(chunk_size, bool) or not isinstance(chunk_size, int):
                return 0, (
                    jsonify(error="chunk_size must be a number of bytes"),
                    400,
                )
            if not low <= chunk_size <= high:
                return 0, (
                    jsonify(
                        error=f"chunk_size must be between {human_size(low)} and "
                        f"{human_size(high)} on this host"
                    ),
                    400,
                )
        return chunk_size, None

    def _unlink_drive(sqlite_path: str) -> None:
        for path in (sqlite_path, sqlite_path + "-wal", sqlite_path + "-shm"):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass

    def _record_volume(fsr: FilesystemRecord, name: str, encrypted: bool) -> dict:
        rec = VolumeRecord(
            id=uuid.uuid4().hex,
            name=name,
            fs_id=fsr.id,
            encrypted=encrypted,
            created_at=time.time(),
            mounted=False,
            mountpoint=None,
        )
        store.put(rec)
        _note("volume.created", rec=rec, fsr=fsr, detail={"encrypted": encrypted})
        return {"id": rec.id, "name": name, "encrypted": encrypted, "mounted": False}

    # -- POST /filesystems ---------------------------------------------------
    @app.post("/filesystems")
    def create_filesystem():
        """Create a drive: {"display_name", "volumes": [{name, encrypted,
        pin}, ...], "chunk_size"}. The volumes are made with it, all or
        none; the list may be empty, and a drive may be left with none."""
        if (err := _refused("policy.create_drive")) is not None:
            return err
        body = request.get_json(silent=True) or {}
        display = body.get("display_name")
        display = display.strip() if isinstance(display, str) else ""
        if not display:
            return jsonify(error="display_name is required"), 400
        specs = body.get("volumes") or []
        if not isinstance(specs, list):
            return jsonify(error="volumes is a list"), 400
        wanted = []
        for spec in specs:
            volume, err = _volume_wanted(spec)
            if err is not None:
                return err
            if any(volume[0] == other[0] for other in wanted):
                return jsonify(error=f"two volumes are named {volume[0]}"), 400
            wanted.append(volume)
        chunk_size, err = _chunk_size_wanted(body)
        if err is not None:
            return err

        from aloelite.aloelite import Aloelite  # lazy

        fs_id = uuid.uuid4().hex
        sqlite_path = _sqlite_path(fs_id)
        try:
            with Aloelite(sqlite_path) as fs:
                limits.cap(fs, config.get("policy.max_drive_size"))
                for name, _encrypted, pin in wanted:
                    fs.create_volume(
                        name,
                        chunk_size,
                        pin=pin.encode() if pin else None,
                        ensure_unique=True,
                    )
        except sqlite3.Error as e:
            # nothing of a drive that could not be made is kept
            _unlink_drive(sqlite_path)
            if not limits.is_full(e):
                raise
            return _drive_full()
        except Exception:
            _unlink_drive(sqlite_path)
            raise
        fsr = FilesystemRecord(
            id=fs_id,
            display_name=display,
            sqlite_path=sqlite_path,
            created_at=time.time(),
        )
        store.put_fs(fsr)
        _note("drive.created", fsr=fsr)
        volumes = [
            _record_volume(fsr, name, encrypted) for name, encrypted, _pin in wanted
        ]
        return jsonify(id=fs_id, display_name=display, volumes=volumes), 201

    # -- POST /volumes ------------------------------------------------------
    @app.post("/volumes")
    def create_volume():
        body = request.get_json(silent=True) or {}
        if body.get("fs_id") is None:
            # no drive named: this volume would get a new one
            if (err := _refused("policy.create_drive")) is not None:
                return err
        volume, err = _volume_wanted(body)
        if err is not None:
            return err
        name, encrypted, pin = volume
        chunk_size, err = _chunk_size_wanted(body)
        if err is not None:
            return err

        fs_id = body.get("fs_id")
        new_fs = fs_id is None
        if new_fs:
            fs_id = uuid.uuid4().hex
            sqlite_path = _sqlite_path(fs_id)
        else:
            fsr = store.get_fs(fs_id)
            if fsr is None:
                return jsonify(error="no such filesystem"), 404
            if any(v.name == name for v in store.volumes_of(fs_id)):
                return jsonify(error="a volume with that name exists here"), 409
            sqlite_path = fsr.sqlite_path

        from aloelite.aloelite import Aloelite  # lazy

        try:
            with Aloelite(sqlite_path) as fs:
                limits.cap(fs, config.get("policy.max_drive_size"))
                if fs.resolve_volume_name(name) is not None:
                    # the drive holds one this drive manager has no record
                    # of: made outside it, or left by a "Delete volume" from
                    # before the engine could delete one
                    return jsonify(
                        error="the drive already holds a volume of that name"
                    ), 409
                fs.create_volume(
                    name,
                    chunk_size,
                    pin=pin.encode() if pin else None,
                    ensure_unique=True,
                )
        except sqlite3.Error as e:
            if not limits.is_full(e):
                raise
            if new_fs:  # nothing of a drive that could not be made is kept
                _unlink_drive(sqlite_path)
            return _drive_full()

        if new_fs:
            fsr = FilesystemRecord(
                id=fs_id,
                display_name=name,
                sqlite_path=sqlite_path,
                created_at=time.time(),
            )
            store.put_fs(fsr)
            _note("drive.created", fsr=fsr)
        return jsonify(_record_volume(fsr, name, encrypted)), 201

    # -- DELETE /volumes/<id> ----------------------------------------------
    def _end_use(rec: VolumeRecord) -> VolumeRecord:
        """End what this drive manager holds of a volume that is about to
        go: its sessions, or its mount on the host."""
        if not rec.mounted:
            return rec
        try:
            if rec.frontend == FRONTEND_DIRECT:
                registry.lock(rec)
            else:
                supervisor.unmount(rec)
        except merr.NotMounted:
            pass  # store said mounted but session already gone; proceed
        return _require(rec.id) or rec

    @app.delete("/volumes/<vid>")
    def delete_volume(vid):
        """Delete a volume. Its drive stays, also when this was its last
        volume: a drive goes only by DELETE /filesystems/<fid>."""
        rec = _require(vid)
        if rec is None:
            return jsonify(error="no such volume"), 404
        rec = _end_use(rec)
        sqlite_path = store.sqlite_path_of(rec)
        fsr = store.get_fs(rec.fs_id)
        # The engine takes the volume out of the drive. Forced: this drive
        # manager's own sessions ended above, and a mount row a crashed
        # session left behind has no lease, so refusing would leave a volume
        # the page could never delete.
        from aloelite import errors as aerr  # lazy
        from aloelite.aloelite import Aloelite  # lazy

        try:
            with Aloelite(sqlite_path) as fs:
                volume = fs.resolve_volume_name(rec.name)
                if volume is not None:
                    fs.delete_volume(volume, force=True)
        except aerr.Corrupt:
            return jsonify(
                error="the drive is damaged; the volume was not deleted"
            ), 500
        store.delete(vid)
        shortcuts.forget_volume(vid)
        _note("volume.deleted", rec=rec, fsr=fsr)
        return "", 204

    # -- DELETE /filesystems/<id> --------------------------------------------
    @app.delete("/filesystems/<fid>")
    def delete_filesystem(fid):
        """Delete a drive: every volume in it, its record and its file."""
        fsr = store.get_fs(fid)
        if fsr is None:
            return jsonify(error="no such filesystem"), 404
        for rec in store.volumes_of(fid):
            rec = _end_use(rec)
            store.delete(rec.id)
            shortcuts.forget_volume(rec.id)
            _note("volume.deleted", rec=rec, fsr=fsr)
        if fsr.mountpoint:
            supervisor.unmount_drive(fsr.mountpoint)
        store.delete_fs(fid)
        _unlink_drive(fsr.sqlite_path)
        _note("drive.deleted", fsr=fsr)
        return "", 204

    # -- GET /volumes -------------------------------------------------------
    def _attached(rec: VolumeRecord) -> bool:
        """Whether THIS request's client may use the volume as-is. Ungated
        (plain, or auth off): attached == mounted. Gated: the cookie is
        HttpOnly so the browser can't tell -- the server answers, and the UI
        renders 'open' vs 'open elsewhere' truthfully."""
        if not rec.mounted:
            return False
        if not _gated(rec):
            return True
        try:
            with registry.session(rec.id, token=_client_token(rec.id)):
                return True
        except (merr.NotMounted, merr.NotAuthorized):
            return False

    def _others(fsr: FilesystemRecord | None) -> dict[str, int]:
        """volume name -> the valid engine mounts in a drive that this drive
        manager's sessions do not hold (direct.mounts_of_others): a FUSE
        daemon it did not start, another program. One look per drive."""
        if fsr is None:
            return {}
        return mounts_of_others(fsr.sqlite_path, registry.mount_ids())

    def _volume_item(rec: VolumeRecord, others: dict[str, int] | None = None) -> dict:
        """A volume as the lists give it. `others` is its drive's _others,
        for a caller that lists several volumes of one drive."""
        if others is None:
            others = _others(store.get_fs(rec.fs_id))
        item = {
            "id": rec.id,
            "name": rec.name,
            "fs_id": rec.fs_id,
            "encrypted": rec.encrypted,
            "mounted": rec.mounted,
            "frontend": rec.frontend,
            "attached": _attached(rec),
            # mounts somebody else holds. A volume this drive manager mounted
            # on the host has its own mount child's, which is not one.
            "other_mounts": 0
            if rec.mounted and rec.frontend == FRONTEND_FUSE
            else others.get(rec.name, 0),
        }
        if rec.mounted:
            item["mountpoint"] = rec.mountpoint
            host_path = _volume_host_path(rec)
            if host_path is not None:
                item["host_path"] = host_path
        item["auto_mount"] = rec.auto_mount
        # {setting, on, served, path}, or null: the host does not serve WebDAV
        item["webdav"] = _volume_webdav(rec)
        return item

    @app.get("/volumes")
    def list_volumes():
        others = {fsr.id: _others(fsr) for fsr in store.list_fs()}
        return jsonify(
            [_volume_item(rec, others.get(rec.fs_id, {})) for rec in store.list()]
        ), 200

    # -- POST /volumes/<id>/mount ------------------------------------------
    @app.post("/volumes/<vid>/mount")
    def mount_volume(vid):
        rec = _require(vid)
        if rec is None:
            return jsonify(error="no such volume"), 404
        body = request.get_json(silent=True) or {}
        pin = body.get("pin")
        pin_bytes = pin.encode() if pin else None

        if body.get("mode") == "direct":
            if body.get("persist"):
                return jsonify(
                    error="persist is not supported for direct sessions "
                    "(they end with the manager process)"
                ), 400
            if rec.mounted and rec.frontend != FRONTEND_DIRECT:
                # one frontend per volume: attaching would make the record
                # forget the mount, and nothing could unmount it afterwards
                return jsonify(error="mounted on the host; unmount it first"), 409
            try:
                if _gated(rec) and registry.is_unlocked(rec.id):
                    # additional client on an unlocked encrypted volume: its
                    # own engine mount row, and the PIN is re-proven here
                    token = registry.attach(rec, pin_bytes, principal=_principal())
                else:
                    token = registry.unlock(
                        rec,
                        pin_bytes,
                        store.sqlite_path_of(rec),
                        principal=_principal(),
                    )
            except merr.AlreadyMounted:
                return jsonify(error="already mounted"), 409
            except merr.NotMounted:
                return jsonify(error="volume is not attached"), 409
            except (merr.BadPin, merr.EncryptionMismatch) as e:
                return jsonify(error=str(e) or e.__class__.__name__), 400
            except merr.MountFailed as e:
                return jsonify(error=str(e) or "attach failed"), 500
            rec.mounted = True
            rec.mountpoint = None
            rec.frontend = FRONTEND_DIRECT
            store.put(rec)
            _note("volume.attached", rec=rec)
            body = {"id": vid, "frontend": FRONTEND_DIRECT}
            if _gated(rec):
                # the token IS the session: returned in-body so the UI can
                # hold it explicitly (localStorage + X-Aloelite-Token); the
                # cookie is a compatibility duplicate for jar-based clients
                body["token"] = token
            resp = jsonify(**body)
            if _gated(rec):
                _set_session_cookie(resp, vid, token)
            return resp, 200

        if rec.mounted and rec.frontend != FRONTEND_DIRECT:
            return jsonify(error="already mounted"), 409
        fsr = store.get_fs(rec.fs_id)
        if fsr is not None and fsr.mountpoint:
            # its drive is mounted: the volume goes under the drive's
            # directory, at its own name, and nowhere else
            if body.get("mount_name"):
                return jsonify(
                    error="the drive is mounted; its volumes are mounted under it"
                ), 400
            if body.get("persist"):
                return jsonify(
                    error="persist is not supported under a drive's mount"
                ), 400
            mount_name = _volume_dir(rec)
            host_path = _host_path(f"{fsr.mount_name}/{mount_name}")
            where = {"under": fsr.mount_name}
        else:
            mount_name = body.get("mount_name") or rec.id
            if any(other.mount_name == mount_name for other in store.list_fs()):
                return jsonify(error="mount name is taken"), 409
            host_path = _host_path(mount_name)
            where = {}
        try:
            mountpoint = _fuse_mount(rec, pin_bytes, mount_name, **where)
        except merr.AlreadyMounted:
            return jsonify(error="already mounted"), 409
        except merr.BadMountName as e:
            return jsonify(error=str(e)), 400
        except merr.FuseUnavailable as e:
            return jsonify(error=str(e)), 503
        except merr.MountTimeout:
            return jsonify(error="mount readiness check timed out"), 503
        except (merr.BadPin, merr.EncryptionMismatch) as e:
            return jsonify(error=str(e) or e.__class__.__name__), 400
        except merr.MountFailed as e:
            return jsonify(error=str(e) or "mount failed"), 500

        rec.mounted = True
        rec.mountpoint = mountpoint
        rec.frontend = "fuse"
        _note(
            "volume.mounted",
            rec=rec,
            subject=mountpoint,
            detail={"host_path": host_path},
        )
        if body.get("persist"):
            if rec.encrypted and not (body.get("pin_env") or body.get("pin_file")):
                # roll back nothing: the mount succeeded; just refuse to persist
                store.put(rec)
                return jsonify(
                    error="persist on an encrypted volume needs pin_env or pin_file"
                ), 400
            rec.auto_mount = True
            rec.mount_name = body.get("mount_name")
            rec.pin_env = body.get("pin_env")
            rec.pin_file = body.get("pin_file")
        store.put(rec)
        return jsonify(id=vid, mountpoint=mountpoint, host_path=host_path), 200

    # -- DELETE /volumes/<id>/mount ----------------------------------------
    @app.delete("/volumes/<vid>/mount")
    def unmount_volume(vid):
        rec = _require(vid)
        if rec is None:
            return jsonify(error="no such volume"), 404
        was_fuse = rec.frontend != FRONTEND_DIRECT
        try:
            if rec.frontend == FRONTEND_DIRECT:
                token = _client_token(vid) if _gated(rec) else None
                if token is not None and request.args.get("all") not in ("1", "true"):
                    # detach THIS client only; the volume stays unlocked for
                    # the others (?all=1 forces the full teardown). When the
                    # cookie is the credential the CSRF header applies; a
                    # bearer header is its own proof.
                    if not request.headers.get("X-Aloelite-Token"):
                        if request.headers.get("X-Aloelite") != "1":
                            return jsonify(error="missing X-Aloelite header"), 403
                    try:
                        last = registry.detach(rec, token)
                    except merr.NotAuthorized:
                        return jsonify(error="no session for this client"), 401
                    if not last:
                        _note("volume.detached", rec=rec)
                        resp = jsonify(locked=False)
                        resp.delete_cookie(_cookie_name(vid), path="/volumes")
                        return resp, 200
                else:
                    registry.lock(rec)
            else:
                supervisor.unmount(rec)
        except merr.NotMounted:
            return jsonify(error="not mounted"), 404
        rec.mounted = False
        rec.mountpoint = None
        rec.frontend = None
        rec.auto_mount = False
        store.put(rec)
        _note("volume.unmounted" if was_fuse else "volume.detached", rec=rec)
        return "", 204

    # -- GET /volumes/<id>/mount -------------------------------------------
    @app.get("/volumes/<vid>/mount")
    def mount_status(vid):
        rec = _require(vid)
        if rec is None:
            return jsonify(error="no such volume"), 404
        if rec.frontend == FRONTEND_DIRECT:
            ready = registry.is_unlocked(rec.id)
        else:
            ready = bool(rec.mounted and supervisor.is_active(rec.mountpoint))
        return jsonify(
            id=vid,
            mounted=rec.mounted,
            mountpoint=rec.mountpoint,
            frontend=rec.frontend,
            ready=ready,
        ), 200

    # -- GET /volumes/<id>/stat --------------------------------------------
    @app.get("/volumes/<vid>/stat")
    def stat_volume(vid):
        rec = _require(vid)
        if rec is None:
            return jsonify(error="no such volume"), 404
        try:
            st = os.stat(store.sqlite_path_of(rec))
        except OSError as e:
            return jsonify(error=f"cannot stat backing file: {e}"), 500
        return jsonify(
            id=vid,
            name=rec.name,
            size_bytes=st.st_size,
            mtime=st.st_mtime,
            mounted=rec.mounted,
        ), 200

    # -- POST /volumes/<id>/checkpoint -------------------------------------
    @app.post("/volumes/<vid>/checkpoint")
    def checkpoint_volume(vid):
        rec = _require(vid)
        if rec is None:
            return jsonify(error="no such volume"), 404
        if (err := _client_guard(rec)) is not None:
            return err
        checkpointed, remaining = _wal_checkpoint_truncate(store.sqlite_path_of(rec))
        if remaining:
            app.logger.warning("checkpoint %s left %d WAL frames", vid, remaining)
        return jsonify(
            id=vid, wal_frames_checkpointed=checkpointed, wal_frames_remaining=remaining
        ), 200

    # -- export (shared streamer) ------------------------------------------
    def _export_response(sqlite_path: str, filename: str, log_key: str):
        _checkpointed, remaining = _wal_checkpoint_truncate(sqlite_path)
        if remaining:
            app.logger.warning(
                "export %s checkpoint left %d WAL frames", log_key, remaining
            )
        # Open + fstat the fd so Content-Length matches exactly what we stream,
        # even if writers append a new WAL after the checkpoint (WAL mode does
        # not touch the main file until the next checkpoint, so the first
        # `size` bytes remain a coherent snapshot).
        fd = os.open(sqlite_path, os.O_RDONLY)
        size = os.fstat(fd).st_size

        def generate():
            try:
                remaining_bytes = size
                while remaining_bytes > 0:
                    chunk = os.read(fd, min(_STREAM_CHUNK, remaining_bytes))
                    if not chunk:
                        break
                    remaining_bytes -= len(chunk)
                    yield chunk
            finally:
                os.close(fd)

        return Response(
            generate(),
            mimetype="application/octet-stream",
            headers={
                "Content-Length": str(size),
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    def _export_name(display_name: str) -> str:
        # display_name is the "take it with you" name; ensure an extension and
        # strip anything path-like or quote-breaking.
        name = os.path.basename(display_name.replace("\\", "/")).replace('"', "")
        if not name:
            name = "aloelite"
        if "." not in name:
            name += ".sqlite"
        return name

    # -- GET /volumes/<id>/export (kept as an alias of the filesystem export)
    @app.get("/volumes/<vid>/export")
    def export_volume(vid):
        rec = _require(vid)
        if rec is None:
            return jsonify(error="no such volume"), 404
        if (err := _refused("policy.download_drive")) is not None:
            return err
        if (err := _client_guard(rec)) is not None:
            return err
        fsr = store.get_fs(rec.fs_id)
        resp = _export_response(
            store.sqlite_path_of(rec), _export_name(fsr.display_name), vid
        )
        _note("drive.downloaded", fsr=fsr)
        return resp

    # -- GET /volumes/<id>/mounts --------------------------------------------
    @app.get("/volumes/<vid>/mounts")
    def list_engine_mounts(vid):
        """Durable engine mounts inside the backing file (ACC-1a), distinct
        from the manager's FUSE session state. Opens its own connection, so it
        works whether or not the volume is FUSE-mounted, and needs no PIN
        (mount rows are metadata, not encrypted content). ?all=1 includes
        retired rows."""
        rec = _require(vid)
        if rec is None:
            return jsonify(error="no such volume"), 404
        include = request.args.get("all") in ("1", "true")

        from aloelite.aloelite import Aloelite  # lazy

        with Aloelite(store.sqlite_path_of(rec)) as fs:
            names = {v.id: v.name for v in fs.list_volumes()}
            mounts = fs.list_mounts(include_unmounted=include)
        who = registry.principals(rec.id)
        out = [
            {
                "id": m.id,
                "volume": m.volume,
                "label": f"{names.get(m.volume) or m.volume[:8]}:{m.mount_path or '?'}",
                "mount_path": m.mount_path,
                "state": m.state.value,
                "expires_at": m.expires_at,
                "created_at": m.created_at,
                # who attached it, for a mount this manager holds; None for
                # one it does not (a FUSE daemon's, another process's) and
                # whenever sign-in is off
                "principal": who.get(m.id),
            }
            for m in mounts
        ]
        return jsonify(out), 200

    # -- a volume itself: what it is, what it keeps, its PIN -------------------
    #
    # These act on the volume and not on a path in it, so they need no mount
    # of their own: the attached session's engine handle when this drive
    # manager holds one for the volume (its lock keeps them in step with the
    # file operations), and a short-lived connection when it does not, held
    # to the drive size limit like every connection opened here.
    #
    # Changing what a volume keeps destroys nothing: retention is enforced
    # only by a prune (CV-6r1). The prune is its own route, so removing
    # what is no longer kept is always something a person asked for.
    @contextmanager
    def _engine(rec: VolumeRecord):
        """(engine handle, the volume's id in its drive). The drive manager
        knows a volume by its name in the drive, as an attach does."""
        from aloelite import errors as aerr  # lazy
        from aloelite.aloelite import Aloelite  # lazy

        with ExitStack() as stack:
            fs = stack.enter_context(registry.handle(rec.id))
            if fs is None:
                fs = stack.enter_context(Aloelite(store.sqlite_path_of(rec)))
                limits.cap(fs, config.get("policy.max_drive_size"))
            volume = fs.resolve_volume_name(rec.name)
            if volume is None:
                raise aerr.NotFound("the drive holds no volume of this name")
            yield fs, volume

    def _volume_call(rec: VolumeRecord, fn):
        """fn(fs, volume) on the volume itself. What can go wrong comes back
        as its response (a tuple); anything else is fn's own result."""
        from aloelite import errors as aerr  # lazy

        try:
            with _engine(rec) as (fs, volume):
                return fn(fs, volume)
        except aerr.NotFound:
            return jsonify(error="the drive holds no volume of this name"), 404
        except aerr.BadKey:
            return jsonify(error="the current PIN is wrong"), 400
        except aerr.EncryptionRequired:
            return jsonify(error="this volume is not encrypted, so it has no PIN"), 400
        except sqlite3.Error as e:
            if not limits.is_full(e):
                raise
            return _drive_full()

    def _change_guard(rec: VolumeRecord):
        """For a route that changes a volume itself: a gated volume must be
        attached by this client, as for its files, and a cookie alone must
        come with the header a cross-site form cannot set. Returns an error
        response, or None to proceed."""
        if not _gated(rec):
            return None
        try:
            _csrf_check()
        except merr.CsrfRejected:
            return jsonify(error="missing X-Aloelite header"), 403
        return _client_guard(rec)

    def _volume_info(rec: VolumeRecord, fs, volume) -> dict:
        info = next(v for v in fs.list_volumes() if v.id == volume)
        # the engine's facade does not report the mode; the volume row does
        # (metadata, never encrypted)
        crypto = fs.db.one("resolution.get_volume_crypto", {"volume": volume})
        fsr = store.get_fs(rec.fs_id)
        return {
            "id": rec.id,
            "name": rec.name,
            "drive": {"id": rec.fs_id, "name": fsr.display_name if fsr else None},
            "created_at": info.created_at / 1e9,  # the engine keeps nanoseconds
            "encryption": crypto["enc_mode"],
            "chunk_size": fs.db.chunk_size_of(volume),
            # as the engine spells them: null keeps every earlier version;
            # -1 keeps every version of a deleted file, 0 nothing of it
            "retention": info.retention,
            "retention_on_delete": info.retention_on_delete,
            "can_change": _may("policy.volume_settings"),
        }

    @app.get("/volumes/<vid>/info")
    def volume_info(vid):
        """What a volume is and what it keeps. Like the mounts listing it
        needs neither an attach nor a PIN: none of it is content."""
        rec = _require(vid)
        if rec is None:
            return jsonify(error="no such volume"), 404
        out = _volume_call(rec, lambda fs, volume: _volume_info(rec, fs, volume))
        return (jsonify(out), 200) if isinstance(out, dict) else out

    @app.patch("/volumes/<vid>/info")
    def change_volume_info(vid):
        rec = _require(vid)
        if rec is None:
            return jsonify(error="no such volume"), 404
        if (err := _refused("policy.volume_settings")) is not None:
            return err
        if (err := _change_guard(rec)) is not None:
            return err
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not body:
            return jsonify(error="give retention, retention_on_delete or both"), 400
        if unknown := sorted(set(body) - {"retention", "retention_on_delete"}):
            return jsonify(
                error=f"{unknown[0]} cannot be changed: only retention and "
                "retention_on_delete can"
            ), 400

        def whole(value) -> bool:
            return isinstance(value, int) and not isinstance(value, bool)

        keep = body.get("retention")
        if keep is not None and not (whole(keep) and keep >= 1):
            return jsonify(
                error="retention must be a number of versions, 1 or more, or "
                "null to keep every version"
            ), 400
        gone = body.get("retention_on_delete")
        if "retention_on_delete" in body and not (whole(gone) and gone >= -1):
            return jsonify(
                error="retention_on_delete must be -1 (every version), 0 "
                "(nothing) or a number of versions"
            ), 400

        def run(fs, volume):
            if "retention" in body:
                fs.set_default_retention(volume, keep)
            if "retention_on_delete" in body:
                fs.set_retention_on_delete(volume, gone)
            return _volume_info(rec, fs, volume)

        out = _volume_call(rec, run)
        if not isinstance(out, dict):
            return out
        _note("volume.settings_changed", rec=rec, detail=dict(body))
        return jsonify(out), 200

    @app.put("/volumes/<vid>/webdav")
    def set_volume_webdav(vid):
        """Whether WebDAV serves the volume: true, false, or null for "as
        its drive". Like the volume's other settings, a gated volume's is
        changed by a client that has attached it."""
        rec = _require(vid)
        if rec is None:
            return jsonify(error="no such volume"), 404
        if (err := _webdav_refused()) is not None:
            return err
        if (err := _change_guard(rec)) is not None:
            return err
        enabled, err = _webdav_wanted()
        if err is not None:
            return err
        was = rec.webdav
        rec.webdav = enabled
        store.put(rec)
        if enabled is not was:
            _note("volume.webdav_changed", rec=rec, subject=_WEBDAV_SET_VOLUME[enabled])
        return jsonify(id=vid, webdav=_volume_webdav(rec)), 200

    @app.post("/volumes/<vid>/prune")
    def prune_volume(vid):
        """Free up space: remove what the volume no longer keeps. The node
        prune first (deleted files the volume keeps nothing of), then the
        content prune (versions past the retention, what unfinished writes
        left, and the chunks nothing refers to any more). Not under
        policy.volume_settings: it removes only what the retention in force
        gave up, which a full drive already has done to it by the registry."""
        rec = _require(vid)
        if rec is None:
            return jsonify(error="no such volume"), 404
        if (err := _change_guard(rec)) is not None:
            return err

        def run(fs, volume):
            before = limits.free_bytes(fs)
            nodes = fs.prune(volume)
            content = fs.prune_content(volume)
            return {
                "entries": nodes.nodes_pruned,
                "versions": content.versions_pruned,
                "chunks": content.chunks_pruned,
                # the drive's file does not shrink; this much of it is free
                # to be written again
                "freed_bytes": max(limits.free_bytes(fs) - before, 0),
            }

        out = _volume_call(rec, run)
        if not isinstance(out, dict):
            return out
        _note("volume.pruned", rec=rec, detail=out)
        return jsonify(out), 200

    @app.post("/volumes/<vid>/pin")
    def change_volume_pin(vid):
        """Change an encrypted volume's PIN. The current PIN is the proof,
        as it is for an attach, so this needs no attach of its own. The
        volume's key does not change: whoever is attached stays attached,
        and the next attach needs the new PIN."""
        rec = _require(vid)
        if rec is None:
            return jsonify(error="no such volume"), 404
        if (err := _refused("policy.volume_settings")) is not None:
            return err
        if not rec.encrypted:
            return jsonify(error="this volume is not encrypted, so it has no PIN"), 400
        body = request.get_json(silent=True) or {}
        pin, new_pin = body.get("pin"), body.get("new_pin")
        if not (isinstance(pin, str) and pin and isinstance(new_pin, str) and new_pin):
            return jsonify(error="pin (the current one) and new_pin are required"), 400
        if rec.auto_mount and (rec.pin_env or rec.pin_file):
            # the host's copy would go stale and the next start could not
            # mount the volume
            return jsonify(
                error="the host mounts this volume at start with a PIN it "
                "holds (pin_env or pin_file): unmount it first, then change "
                "the PIN and the host's copy"
            ), 409

        def run(fs, volume):
            fs.change_pin(volume, pin.encode(), new_pin.encode())
            return {}

        out = _volume_call(rec, run)
        if not isinstance(out, dict):
            return out
        _note("volume.pin_changed", rec=rec)
        return "", 204

    # -- file explorer (over the live FUSE mountpoint) -----------------------
    #
    # These operate on the volume's *mounted* directory tree, so they work for
    # plain and encrypted volumes alike (the FUSE session already holds the
    # key) and exercise exactly the path consumers see. A volume must be
    # mounted to browse it.
    def _files_root(rec: VolumeRecord) -> str | None:
        if not rec.mounted or not rec.mountpoint:
            return None
        return rec.mountpoint.rstrip("/") or "/"

    def _safe_join(root: str, rel: str | None) -> str | None:
        """Join a client-supplied volume-relative path under root; refuse any
        traversal escape ('..')."""
        parts = [
            p for p in (rel or "/").replace("\\", "/").split("/") if p and p != "."
        ]
        if ".." in parts:
            return None
        return os.path.join(root, *parts) if parts else root

    # -- direct-mode file explorer (over the held Mount session) -------------
    #
    # Same URL surface and response shapes as the FUSE branch, but every op
    # goes through registry.session(...) -> the Mount API. Paths are the
    # volume-relative strings the UI already sends; resolve() treats '..' as
    # an ordinary (missing) name, so traversal safety is inherent. Engine
    # mtimes are ms epoch; the UI expects seconds.
    def _session(rec: VolumeRecord):
        """The engine Mount this request may use: for a gated (encrypted,
        cookie-mode) volume the client's own mount, CSRF-checked; otherwise
        the shared primary -- plain volumes never need a cookie."""
        if not _gated(rec):
            return registry.session(rec.id)
        _csrf_check()
        return registry.session(rec.id, token=_client_token(rec.id))

    def _direct_call(rec: VolumeRecord, fn):
        from aloelite import errors as aerr  # lazy (mirrors other aloelite use)

        try:
            return fn()
        except merr.NotAuthorized:
            return jsonify(error="attach required (no session for this client)"), 401
        except merr.CsrfRejected:
            return jsonify(error="missing X-Aloelite header"), 403
        except aerr.MountInvalid:
            # this client's mount expired mid-session; re-attach to continue
            return jsonify(error="session expired; attach again"), 401
        except merr.NotMounted:
            return jsonify(error="volume is not attached"), 409
        except aerr.NotFound:
            return jsonify(error="not found"), 404
        except aerr.ContainerExists:
            return jsonify(error="already exists"), 409
        except aerr.NotAContainer:
            return jsonify(error="not a directory"), 404
        except aerr.NotAnEntry:
            return jsonify(error="not a file"), 404
        except aerr.LockHeld:
            return jsonify(error="file is locked by another writer"), 423
        except aerr.FsError as e:
            return jsonify(error=f"{e.code}: {e}"), 500
        except sqlite3.Error as e:
            if not limits.is_full(e):
                raise
            # fn has left its session; what the write stored before it
            # failed is given back before the next one is tried
            registry.reclaim(rec.id)
            return _drive_full()

    def _req_path() -> str:
        return request.args.get("path") or "/"

    def _direct_list(rec: VolumeRecord):
        def run():
            with _session(rec) as m:
                out = []
                for e in m.list(_req_path()):
                    if not e.visible:
                        continue
                    st = m.stat_by_id(e.node)
                    is_dir = e.type.value == "container"
                    out.append(
                        {
                            "name": e.name,
                            "type": "dir" if is_dir else "file",
                            "size": 0 if is_dir else (st.size or 0),
                            "mtime": st.modified_at / 1e9,
                        }
                    )
                return jsonify(out), 200

        return _direct_call(rec, run)

    def _direct_download(rec: VolumeRecord):
        from contextlib import ExitStack

        path = _req_path()

        def run():
            # Hold the session for the whole transfer: size, validator and
            # descriptor are taken under one lock acquisition, so the headers
            # match the bytes. (Serializes other ops on this volume for the
            # duration -- known cost for now.)
            stack = ExitStack()
            m = stack.enter_context(_session(rec))
            try:
                info = m.stat(path)
                size = info.size or 0
                tag = httprange.etag(info)
                # One byte range, or the whole file: media seeking, resumed
                # downloads and `curl -C -` all ask this way. If-Range keeps
                # a resume from splicing two versions together.
                rng = httprange.byte_range(request.headers.get("Range"), size)
                if rng is not None and not httprange.if_range_holds(
                    request.headers.get("If-Range"), tag
                ):
                    rng = None
                r = stack.enter_context(m.open_read(path))
                start, end = rng if rng is not None else (0, size - 1)
                if start:
                    r.seek(start)
            except httprange.Unsatisfiable as e:
                stack.close()
                resp = jsonify(error="unsatisfiable range")
                resp.headers["Content-Range"] = e.content_range
                return resp, 416
            except BaseException:
                stack.close()
                raise
            length = end - start + 1

            def generate():
                try:
                    remaining = length
                    while remaining > 0:
                        chunk = r.read(min(_STREAM_CHUNK, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk
                finally:
                    stack.close()

            name = path.rstrip("/").rsplit("/", 1)[-1] or rec.id
            inline = request.args.get("inline") in ("1", "true")
            mt = _inline_mimetype(name) if inline else "application/octet-stream"
            disp = "inline" if inline else "attachment"
            headers = {
                "Content-Length": str(length),
                "Content-Disposition": f'{disp}; filename="{name}"',
                "Accept-Ranges": "bytes",
                "ETag": tag,
                # volume content (pastes may hold secrets) must never
                # persist in a browser/proxy cache
                "Cache-Control": "no-store",
            }
            if rng is not None:
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            resp = Response(
                generate(),
                status=206 if rng is not None else 200,
                mimetype=mt,
                headers=headers,
            )
            # The generator's `finally` covers a body that is consumed or
            # abandoned part-way. This covers the body that is never iterated
            # at all (a HEAD, or a client gone between headers and first
            # chunk), which would otherwise hold the volume's session lock for
            # the life of the process. ExitStack.close is idempotent.
            resp.call_on_close(stack.close)
            return resp

        return _direct_call(rec, run)

    def _upload_files():
        """The upload's file fields in the order sent. Several are one
        upload."""
        return [f for f in request.files.getlist("file") if f.filename]

    def _uploaded(rec: VolumeRecord | None, stored: list[str]) -> None:
        """One event for an upload, however many files it stored."""
        if not stored:
            return
        n = len(stored)
        _note(
            "volume.files_uploaded",
            rec=rec,
            subject="1 file" if n == 1 else f"{n} files",
            detail={"path": _req_path(), "files": n},
        )

    def _upload_stopped(vid: str, why: object, stored: list[str]) -> None:
        # the page's toast is gone in seconds; the host keeps a line
        _LOG.warning(
            "upload into volume %s stopped (%s) after %d stored file(s)",
            vid,
            why,
            len(stored),
        )

    def _direct_upload(rec: VolumeRecord):
        files = _upload_files()
        if not files:
            return jsonify(error="multipart field 'file' is required"), 400
        base = _req_path().rstrip("/")
        stored: list[str] = []

        def run():
            with _session(rec) as m:
                for f in files:
                    name = _upload_name(f.filename)
                    if name is None:
                        return jsonify(error="bad filename"), 400
                    dst = f"{base}/{name}"
                    is_new = not m.exists(dst)
                    try:
                        # TRUNCATE creates a missing entry; sequential writes
                        # ride the engine's bounded-memory streaming path.
                        with m.open_write(dst) as w:
                            while chunk := f.stream.read(_STREAM_CHUNK):
                                w.write(chunk)
                    except BaseException:
                        if is_new:
                            drop_unwritten(m, dst)
                        raise
                    stored.append(name)
            return jsonify(name=stored[0], names=stored), 201

        try:
            resp = _direct_call(rec, run)
        except BaseException as e:
            _upload_stopped(rec.id, type(e).__name__, stored)
            raise
        finally:
            _uploaded(rec, stored)
        status = resp[1] if isinstance(resp, tuple) else resp.status_code
        if status != 201:
            _upload_stopped(rec.id, status, stored)
        return resp

    def _direct_mkdir(rec: VolumeRecord):
        path = _req_path()
        if path == "/":
            return jsonify(error="path is required"), 400

        def run():
            with _session(rec) as m:
                m.mkdir(path, parents=True)  # parents matches os.makedirs
            return jsonify(path=path), 201

        return _direct_call(rec, run)

    def _direct_delete(rec: VolumeRecord):
        path = _req_path()
        if path == "/":
            return jsonify(error="refusing to delete the volume root"), 400

        def run():
            with _session(rec) as m:
                if m.stat(path).type.value == "container":
                    m.remove_recursive(path)
                else:
                    m.remove(path)
            return "", 204

        return _direct_call(rec, run)

    def _files_ctx(vid: str, *, want: str | None = None):
        """Resolve (record, root, abs-path) for a files request, or an error
        response tuple. `want` = 'dir'|'file' adds an existence/type check."""
        rec = _require(vid)
        if rec is None:
            return None, (jsonify(error="no such volume"), 404)
        root = _files_root(rec)
        if root is None:
            return None, (jsonify(error="volume is not mounted"), 409)
        p = _safe_join(root, request.args.get("path"))
        if p is None:
            return None, (jsonify(error="bad path"), 400)
        if want == "dir" and not os.path.isdir(p):
            return None, (jsonify(error="not a directory"), 404)
        if want == "file" and not os.path.isfile(p):
            return None, (jsonify(error="not a file"), 404)
        return (rec, root, p), None

    @app.get("/volumes/<vid>/files")
    def list_files(vid):
        rec = _require(vid)
        if rec is not None and rec.frontend == FRONTEND_DIRECT:
            return _direct_list(rec)
        ctx, err = _files_ctx(vid, want="dir")
        if err:
            return err
        _rec, _root, p = ctx
        out = []
        for name in sorted(os.listdir(p)):
            fp = os.path.join(p, name)
            try:
                st = os.stat(fp)
            except OSError:
                continue  # raced with a concurrent delete
            out.append(
                {
                    "name": name,
                    "type": "dir" if os.path.isdir(fp) else "file",
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                }
            )
        return jsonify(out), 200

    @app.get("/volumes/<vid>/files/download")
    def download_file(vid):
        rec = _require(vid)
        if rec is not None and rec.frontend == FRONTEND_DIRECT:
            return _direct_download(rec)
        ctx, err = _files_ctx(vid, want="file")
        if err:
            return err
        _rec, _root, p = ctx
        inline = request.args.get("inline") in ("1", "true")
        name = os.path.basename(p)
        # same inline-preview typing as the direct path, so a volume previews
        # identically whichever frontend is serving it. send_file answers a
        # Range (and If-Range) itself: conditional responses are its default.
        resp = send_file(
            p,
            as_attachment=not inline,
            download_name=name,
            mimetype=_inline_mimetype(name) if inline else None,
        )
        # volume content (pastes may hold secrets) must never persist in a
        # browser/proxy cache
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/volumes/<vid>/files/upload")
    def upload_file(vid):
        # multipart form: field 'file'; ?path= is the target directory
        if (err := _upload_too_large()) is not None:
            return err
        rec = _require(vid)
        if rec is not None and rec.frontend == FRONTEND_DIRECT:
            return _direct_upload(rec)
        ctx, err = _files_ctx(vid, want="dir")
        if err:
            return err
        rec, _root, p = ctx
        files = _upload_files()
        if not files:
            return jsonify(error="multipart field 'file' is required"), 400
        stored: list[str] = []
        try:
            for f in files:
                name = _upload_name(f.filename)
                if name is None:
                    _upload_stopped(vid, 400, stored)
                    return jsonify(error="bad filename"), 400
                # werkzeug streams to disk in chunks; the sequential write
                # rides the FUSE streaming fast path (bounded memory)
                f.save(os.path.join(p, name))
                stored.append(name)
        except BaseException as e:
            _upload_stopped(vid, type(e).__name__, stored)
            raise
        finally:
            _uploaded(rec, stored)
        return jsonify(name=stored[0], names=stored), 201

    @app.post("/volumes/<vid>/files/mkdir")
    def mkdir_files(vid):
        rec = _require(vid)
        if rec is not None and rec.frontend == FRONTEND_DIRECT:
            return _direct_mkdir(rec)
        ctx, err = _files_ctx(vid)
        if err:
            return err
        _rec, root, p = ctx
        if p == root:
            return jsonify(error="path is required"), 400
        if os.path.exists(p):
            return jsonify(error="already exists"), 409
        os.makedirs(p)
        return jsonify(path=p[len(root) :] or "/"), 201

    @app.delete("/volumes/<vid>/files")
    def delete_files(vid):
        rec = _require(vid)
        if rec is not None and rec.frontend == FRONTEND_DIRECT:
            return _direct_delete(rec)
        ctx, err = _files_ctx(vid)
        if err:
            return err
        _rec, root, p = ctx
        if p == root:
            return jsonify(error="refusing to delete the volume root"), 400
        if os.path.isdir(p):
            shutil.rmtree(p)
        elif os.path.isfile(p):
            os.remove(p)
        else:
            return jsonify(error="no such file"), 404
        return "", 204

    @app.post("/volumes/<vid>/files/transfer")
    def transfer_files(vid):
        """{"op": "move"|"copy", "src": "/a", "dst": "/b"} — rename is a move
        within the same directory."""
        body = request.get_json(silent=True) or {}
        op, src, dst = body.get("op"), body.get("src"), body.get("dst")
        if op not in ("move", "copy") or not src or not dst or dst == "/":
            return jsonify(error="op (move|copy), src, dst are required"), 400
        rec = _require(vid)
        if rec is None:
            return jsonify(error="no such volume"), 404
        if rec.frontend == FRONTEND_DIRECT:

            def run():
                with _session(rec) as m:
                    m.stat(src)  # NotFound, a 404, before the 409 below
                    if m.exists(dst):
                        # the engine's move and copy put a second entry of
                        # that name beside the first, and the one moved is
                        # the one that cannot be seen; the FUSE branch below
                        # refuses the same way
                        return jsonify(error="destination exists"), 409
                    if op == "copy":
                        m.copy(src, dst)
                    else:
                        m.move(src, dst)
                return jsonify(src=src, dst=dst), 200

            return _direct_call(rec, run)
        root = _files_root(rec)
        if root is None:
            return jsonify(error="volume is not mounted"), 409
        ps, pd = _safe_join(root, src), _safe_join(root, dst)
        if ps is None or pd is None or ps == root:
            return jsonify(error="bad path"), 400
        if not os.path.exists(ps):
            return jsonify(error="no such file"), 404
        if os.path.exists(pd):
            return jsonify(error="destination exists"), 409
        if op == "copy":
            (shutil.copytree if os.path.isdir(ps) else shutil.copy2)(ps, pd)
        else:
            os.replace(ps, pd)
        return jsonify(src=src, dst=dst), 200

    # -- filesystems (the unit of portability) -------------------------------
    @app.get("/filesystems")
    def list_filesystems():
        out = []
        for fsr in store.list_fs():
            others = _others(fsr)
            out.append(
                {
                    "id": fsr.id,
                    "display_name": fsr.display_name,
                    "created_at": fsr.created_at,
                    # as SQLite counts it, which is what the limit is held
                    # against; the file alone lags while the drive is in use
                    "size_bytes": limits.size_of(fsr.sqlite_path),
                    # {name, mountpoint, host_path}, or null: not mounted
                    "mount": _drive_mount(fsr),
                    # {setting, on}, or null: the host does not serve WebDAV
                    "webdav": _drive_webdav(fsr),
                    "volumes": [
                        _volume_item(v, others) for v in store.volumes_of(fsr.id)
                    ],
                }
            )
        return jsonify(out), 200

    @app.patch("/filesystems/<fid>")
    def rename_filesystem(fid):
        fsr = store.get_fs(fid)
        if fsr is None:
            return jsonify(error="no such filesystem"), 404
        body = request.get_json(silent=True) or {}
        name = (body.get("display_name") or "").strip()
        if not name:
            return jsonify(error="display_name is required"), 400
        was = fsr.display_name
        fsr.display_name = name
        store.put_fs(fsr)
        if name != was:
            _note("drive.renamed", fsr=fsr, subject=was)
        return jsonify(id=fid, display_name=name), 200

    @app.post("/filesystems/<fid>/mount")
    def mount_filesystem(fid):
        """Mount a drive: one directory on the host, with each of its volumes
        that needs no PIN mounted under it. An encrypted volume is mounted
        with a PIN from `pins`, or afterwards by POST /volumes/<vid>/mount."""
        fsr = store.get_fs(fid)
        if fsr is None:
            return jsonify(error="no such filesystem"), 404
        if fsr.mountpoint:
            return jsonify(error="already mounted"), 409
        body = request.get_json(silent=True) or {}
        pins = body.get("pins") or {}
        if not isinstance(pins, dict):
            return jsonify(error="pins maps a volume's id to its PIN"), 400
        name = body.get("name") or _dir_name(fsr.display_name, fsr.id)
        if any(other.mount_name == name for other in store.list_fs()):
            return jsonify(error="mount name is taken"), 409
        try:
            mountpoint = supervisor.mount_drive(name)
        except merr.BadMountName as e:
            return jsonify(error=str(e)), 400
        except merr.FuseUnavailable as e:
            return jsonify(error=str(e)), 503
        except merr.AlreadyMounted:
            return jsonify(error="mount name is taken"), 409
        except merr.MountFailed as e:
            return jsonify(error=str(e) or "mount failed"), 500
        fsr.mount_name = name
        fsr.mountpoint = mountpoint
        store.put_fs(fsr)
        _note(
            "drive.mounted",
            fsr=fsr,
            subject=mountpoint,
            detail={"host_path": _host_path(name)},
        )
        volumes = [
            _mount_to_drive(rec, fsr, pins.get(rec.id)) for rec in store.volumes_of(fid)
        ]
        failed = [
            v["reason"]
            for v in volumes
            if not v["mounted"] and v["reason"] not in _NOT_MOUNTED_YET
        ]
        if failed and not any(v["mounted"] for v in volumes):
            # No volume could be mounted (a host without FUSE, say). An empty
            # directory that reads as a mounted drive would be a lie, so the
            # directory goes again and the request says what went wrong.
            _unmount_drive(fsr)
            _note("drive.unmounted", fsr=fsr)
            return jsonify(error=failed[0]), 500
        return jsonify(id=fid, mount=_drive_mount(fsr), volumes=volumes), 200

    @app.delete("/filesystems/<fid>/mount")
    def unmount_filesystem(fid):
        fsr = store.get_fs(fid)
        if fsr is None:
            return jsonify(error="no such filesystem"), 404
        if not fsr.mountpoint:
            return jsonify(error="not mounted"), 404
        _unmount_drive(fsr)
        _note("drive.unmounted", fsr=fsr)
        return "", 204

    @app.put("/filesystems/<fid>/webdav")
    def set_drive_webdav(fid):
        """Whether WebDAV serves the drive's volumes: true, false, or null
        for not set, which is on. A volume's own setting wins over it."""
        fsr = store.get_fs(fid)
        if fsr is None:
            return jsonify(error="no such filesystem"), 404
        if (err := _webdav_refused()) is not None:
            return err
        enabled, err = _webdav_wanted()
        if err is not None:
            return err
        was = fsr.webdav
        fsr.webdav = enabled
        store.put_fs(fsr)
        if enabled is not was:
            _note("drive.webdav_changed", fsr=fsr, subject=_WEBDAV_SET_DRIVE[enabled])
        return jsonify(id=fid, webdav=_drive_webdav(fsr)), 200

    @app.get("/filesystems/<fid>/export")
    def export_filesystem(fid):
        fsr = store.get_fs(fid)
        if fsr is None:
            return jsonify(error="no such filesystem"), 404
        if (err := _refused("policy.download_drive")) is not None:
            return err
        resp = _export_response(fsr.sqlite_path, _export_name(fsr.display_name), fid)
        _note("drive.downloaded", fsr=fsr)
        return resp

    @app.post("/filesystems/import")
    def import_filesystem():
        """Accept an aloelite .sqlite upload, register its volumes. Encrypted
        volumes are labeled from enc_mode (readable without a PIN); unlocking
        happens later. The file lands under a fresh fs_id; display_name comes
        from the upload filename."""
        if (err := _refused("policy.import_drive")) is not None:
            return err
        if (err := _upload_too_large()) is not None:
            return err
        # the body is the drive plus a few hundred bytes of form framing, so
        # one clearly past the limit is refused before it is read
        if (err := _drive_too_large(request.content_length)) is not None:
            return err
        f = request.files.get("file")
        if f is None or not f.filename:
            return jsonify(error="multipart field 'file' is required"), 400
        head = f.stream.read(16)
        f.stream.seek(0)
        if head != b"SQLite format 3\x00":
            return jsonify(error="not an SQLite file"), 400

        fs_id = uuid.uuid4().hex
        sqlite_path = _sqlite_path(fs_id)
        f.save(sqlite_path)  # werkzeug streams to disk in chunks
        # the exact size, now that it is known (and the only check there is
        # for a request that did not give its length)
        if (err := _drive_too_large(os.path.getsize(sqlite_path))) is not None:
            os.unlink(sqlite_path)
            return err

        # Read volume rows directly (metadata is never encrypted); a file
        # without the aloelite schema is rejected and removed.
        try:
            con = sqlite3.connect(sqlite_path, timeout=5.0)
            try:
                rows = con.execute(
                    "SELECT volume_id, name, enc_mode, created_at FROM volume "
                    "ORDER BY volume_id"
                ).fetchall()
            finally:
                con.close()
        except sqlite3.Error as e:
            try:
                os.unlink(sqlite_path)
            except FileNotFoundError:
                pass
            return jsonify(error=f"not an aloelite filesystem: {e}"), 400

        display = os.path.basename(f.filename.replace("\\", "/")) or fs_id
        fsr = FilesystemRecord(
            id=fs_id,
            display_name=display,
            sqlite_path=sqlite_path,
            created_at=time.time(),
        )
        store.put_fs(fsr)
        vols = []
        for volume_id, vname, enc_mode, created_at in rows:
            rec = VolumeRecord(
                id=uuid.uuid4().hex,
                name=vname or volume_id[:8],
                fs_id=fs_id,
                encrypted=(enc_mode != "none"),
                created_at=(created_at or 0) / 1e9,
                mounted=False,
                mountpoint=None,
            )
            store.put(rec)
            vols.append(_volume_item(rec))
        _note("drive.imported", fsr=fsr, detail={"volumes": len(vols)})
        return jsonify(id=fs_id, display_name=display, volumes=vols), 201

    # -- users and sessions ---------------------------------------------------
    def _users_off():
        return jsonify(error="sign-in is not enabled on this drive manager"), 409

    def _session_cookie(resp, token: str):
        resp.set_cookie(
            USER_COOKIE,
            token,
            path="/",
            httponly=True,
            samesite="Lax",
            secure=request.is_secure,
            max_age=session_seconds,
        )
        return resp

    @app.get("/session")
    def session_state():
        return jsonify(
            users=users.enabled, user=g.user.to_dict() if g.user else None
        ), 200

    @app.post("/session")
    def sign_in():
        if not users.enabled:
            return _users_off()
        if not _has_custom_header():
            return jsonify(error="missing X-Aloelite header"), 403
        body = request.get_json(silent=True) or {}
        try:
            token, user = users.sign_in(body.get("username"), body.get("password"))
        except Throttled as e:
            resp = jsonify(error=str(e))
            if e.retry_after is not None:
                resp.headers["Retry-After"] = str(e.retry_after)
            return resp, 429
        except BadCredentials as e:
            if e.paused:
                _note("user.sign_in_paused", subject=e.paused)
            return jsonify(error=str(e)), e.status
        except UserError as e:
            return jsonify(error=str(e)), e.status
        _note("user.signed_in", user=user.name)
        return _session_cookie(jsonify(users=True, user=user.to_dict()), token), 200

    @app.delete("/session")
    def sign_out():
        if not _has_custom_header():
            return jsonify(error="missing X-Aloelite header"), 403
        users.sign_out(request.cookies.get(USER_COOKIE))
        if g.user is not None:
            _note("user.signed_out")
        resp = jsonify(users=users.enabled, user=None)
        resp.delete_cookie(USER_COOKIE, path="/")
        return resp, 200

    def _admin_only():
        """An error response unless the caller is a signed-in admin."""
        if not users.enabled:
            return _users_off()
        if g.user is None or not g.user.admin:
            return jsonify(error="admins only"), 403
        return None

    @app.get("/users")
    def list_users():
        if (err := _admin_only()) is not None:
            return err
        return jsonify([u.to_dict() for u in users.list()]), 200

    @app.post("/users")
    def add_user():
        if (err := _admin_only()) is not None:
            return err
        body = request.get_json(silent=True) or {}
        try:
            user = users.add(
                body.get("username"),
                body.get("password"),
                admin=bool(body.get("admin", False)),
                by=g.user.name,
            )
        except UserError as e:
            return jsonify(error=str(e)), e.status
        _note("user.added", subject=user.name, detail={"admin": user.admin})
        return jsonify(user.to_dict()), 201

    @app.patch("/users/<name>")
    def change_user(name):
        if not users.enabled:
            return _users_off()
        body = request.get_json(silent=True) or {}
        try:
            target = users.get(name)
            own = target.name == g.user.name
            if not g.user.admin and not own:
                return jsonify(error="admins only"), 403
            if "admin" in body:
                if not g.user.admin:
                    return jsonify(error="admins only"), 403
                if own:
                    return jsonify(
                        error="another admin has to change your own admin role"
                    ), 409
                was_admin = target.admin
                target = users.set_admin(target.name, bool(body["admin"]))
                if target.admin != was_admin:
                    _note(
                        "user.admin_granted" if target.admin else "user.admin_revoked",
                        subject=target.name,
                    )
            resp_token = None
            if "password" in body:
                if own and not users.check_password(
                    target.name, body.get("current_password")
                ):
                    return jsonify(error="the current password is wrong"), 403
                users.set_password(target.name, body["password"])
                _note("user.password_changed", subject=target.name)
                if own:
                    # the change ended every sign-in made with the old
                    # password, this one included: start a new one
                    resp_token, _ = users.sign_in(target.name, body["password"])
        except UserError as e:
            return jsonify(error=str(e)), e.status
        resp = jsonify(target.to_dict())
        if resp_token:
            _session_cookie(resp, resp_token)
        return resp, 200

    @app.delete("/users/<name>")
    def remove_user(name):
        if (err := _admin_only()) is not None:
            return err
        try:
            target = users.get(name)
            if target.name == g.user.name:
                return jsonify(error="you cannot remove yourself"), 409
            users.remove(target.name)
        except UserError as e:
            return jsonify(error=str(e)), e.status
        _note("user.removed", subject=target.name)
        return jsonify(removed=target.name), 200

    # -- events ---------------------------------------------------------------
    @app.get("/events")
    def list_events():
        """The history, newest first, a page at a time. `next` is the
        `before` that fetches the following page, null on the last one."""
        args = request.args
        try:
            before = int(args["before"]) if args.get("before") else None
            limit = int(args["limit"]) if args.get("limit") else EVENTS_PAGE
        except ValueError:
            return jsonify(error="before and limit must be whole numbers"), 400
        kind = args.get("kind") or None
        if kind is not None and kind not in EVENT_KINDS:
            return jsonify(error=f"unknown kind {kind!r}"), 400
        rows, nxt = events.page(
            before=before,
            limit=limit,
            kind=kind,
            volume=args.get("volume") or None,
            drive=args.get("drive") or None,
            user=args.get("user") or None,
        )
        return jsonify(events=rows, next=nxt, kinds=event_labels()), 200

    # -- pinned and recent (manager/shortcuts.py) -------------------------------
    # A person's own two lists. An item is a volume and a path in it; the
    # names beside it are looked up when the lists are read, so a rename
    # shows. An item in an encrypted volume this client is not attached to
    # is left out: the lists must not say what such a volume holds.
    def _shortcut_user() -> str:
        return _principal() or ""

    def _shortcut_item(row: dict) -> dict | None:
        rec = store.get(row["volume"])
        if rec is None or (_gated(rec) and not _attached(rec)):
            return None
        fsr = store.get_fs(rec.fs_id)
        return {
            **row,
            "name": row["path"].rstrip("/").rsplit("/", 1)[-1] or rec.name,
            "volume_name": rec.name,
            "drive": rec.fs_id,
            "drive_name": fsr.display_name if fsr else None,
        }

    def _shortcuts_body() -> dict:
        return {
            kind: [item for row in rows if (item := _shortcut_item(row)) is not None]
            for kind, rows in shortcuts.listing(_shortcut_user()).items()
        }

    def _shortcut_wanted(source) -> tuple[tuple | None, tuple | None]:
        """The volume and path a request names, as ((record, path), None)
        or (None, the error). A volume this client may not read is refused
        as its files would be."""
        rec = store.get(source.get("volume") or "")
        if rec is None:
            return None, (jsonify(error="no such volume"), 404)
        path = norm_path(source.get("path"))
        if path is None:
            return None, (jsonify(error="path is a path in the volume"), 400)
        if _gated(rec) and not _attached(rec):
            return None, (
                jsonify(error="attach required (no session for this client)"),
                401,
            )
        return (rec, path), None

    @app.get("/shortcuts")
    def list_shortcuts():
        return jsonify(_shortcuts_body()), 200

    @app.put("/shortcuts/pinned")
    def pin_shortcut():
        body = request.get_json(silent=True) or {}
        wanted, err = _shortcut_wanted(body)
        if err is not None:
            return err
        rec, path = wanted
        try:
            shortcuts.pin(_shortcut_user(), rec.id, path, body.get("type") == "dir")
        except TooManyPins as e:
            return jsonify(error=str(e)), 409
        return jsonify(_shortcuts_body()), 200

    @app.delete("/shortcuts/pinned")
    def unpin_shortcut():
        path = norm_path(request.args.get("path"))
        if path is None:
            return jsonify(error="path is a path in the volume"), 400
        # no look at the volume: a pin on one that is gone can still go
        shortcuts.unpin(_shortcut_user(), request.args.get("volume") or "", path)
        return jsonify(_shortcuts_body()), 200

    @app.post("/shortcuts/recent")
    def note_recent():
        body = request.get_json(silent=True) or {}
        wanted, err = _shortcut_wanted(body)
        if err is not None:
            return err
        rec, path = wanted
        shortcuts.opened(_shortcut_user(), rec.id, path, body.get("type") == "dir")
        return jsonify(_shortcuts_body()), 200

    @app.after_request
    def _shortcuts_follow_files(resp):
        """A path that was deleted or moved through the files routes takes
        its pins and recent items with it."""
        if resp.status_code >= 300:
            return resp
        vid = (request.view_args or {}).get("vid")
        if request.endpoint == "delete_files":
            path = norm_path(request.args.get("path"))
            if path is not None:
                shortcuts.forget_path(vid, path)
        elif request.endpoint == "transfer_files":
            body = request.get_json(silent=True) or {}
            src, dst = norm_path(body.get("src")), norm_path(body.get("dst"))
            if body.get("op") == "move" and src is not None and dst is not None:
                shortcuts.moved(vid, src, dst)
        return resp

    # -- host policy -----------------------------------------------------------
    @app.get("/policy")
    def policy():
        """What the host lets the caller do, so a client need not offer what
        would be refused. `allowed` is the answer for whoever is asking;
        `who` is the host's setting. A limit that is not set is null.
        `chunk_size` is what a new volume may be given, and what it gets
        when nothing is chosen. `host_mount` is whether this host can make
        a FUSE mount at all, and what it lacks when it cannot."""
        out: dict = {
            name.split(".", 1)[1]: {"who": config.get(name), "allowed": _may(name)}
            for name in _POLICY_WHO
        }
        out["max_upload_size"] = config.get("policy.max_upload_size") or None
        out["max_drive_size"] = config.get("policy.max_drive_size") or None
        low, high, default = chunk_size_range(config)
        out["chunk_size"] = {"min": low, "max": high, "default": default}
        # Not a setting: what the host can do, asked each time. A mount it
        # cannot make is refused with 503 and the same reason (the mount
        # routes), so a client need not offer one.
        missing = _NO_SUPERVISOR if supervisor is None else supervisor.fuse_missing()
        out["host_mount"] = {"allowed": missing is None, "missing": missing}
        return jsonify(out), 200

    @app.get("/health/status")
    def status():
        """The drive manager's running state, for a person to read: what
        runs, since when, and which of its ways in are on. Nothing is set
        here. Where things are on the host (`data_dir`, `mounts.dir`,
        `address`) is for an admin once sign-in is on, and null for anyone
        else. `started` changes when the drive manager is started again."""
        missing = _NO_SUPERVISOR if supervisor is None else supervisor.fuse_missing()
        admin = not users.enabled or bool(g.get("user") and g.user.admin)
        return jsonify(
            version=app.config["VERSION"],
            overall=health_probes.overall(app),
            checkout=app.config["CHECKOUT"],
            started=app.config["STARTED"],
            mounts={
                "on": missing is None,
                "missing": missing,
                "dir": host_mnt_prefix if missing is None and admin else None,
            },
            webdav={"on": app.config["WEBDAV"]},
            s3={"on": s3_frontend is not None},
            sign_in={"on": users.enabled},
            address=app.config["LISTEN"] if admin else None,
            data_dir=os.path.abspath(aloelite_root) if admin else None,
        ), 200

    # -- the probes: /health/live, /ready, /detail, /metrics (manager/health.py)
    health_probes.register(
        app,
        health_probes.Host(
            store=store,
            registry=registry,
            supervisor=supervisor,
            state=state,
            users=users,
            config=config,
            root=aloelite_root,
            mounts_missing=lambda: (
                _NO_SUPERVISOR if supervisor is None else supervisor.fuse_missing()
            ),
            mounts_dir=host_mnt_prefix,
            volume_webdav=_volume_webdav,
            volume_host_path=_volume_host_path,
            drive_mount=_drive_mount,
            s3=lambda: s3_frontend,
        ),
    )

    @app.get("/health")
    def health():
        """Liveness + minimal readiness.

        This used to return 200 unconditionally, which meant a wheel missing
        manager/ui/templates/ reported healthy while every page 500'd. Anything
        checked here must be something whose absence makes the app useless:
        the admin template (packaging), and any fatal preflight result.
        Jinja caches templates, so the get_template call is cheap after the
        first request.
        """
        results = app.config.get("PREFLIGHT_RESULTS", [])
        warnings = [r for r in results if not r["ok"] and not r["fatal"]]
        fatal = [r for r in results if not r["ok"] and r["fatal"]]

        checks = {}
        try:
            app.jinja_env.get_template("admin.html")
            checks["templates"] = True
        except Exception as e:  # TemplateNotFound, or a broken loader
            checks["templates"] = False
            app.logger.error("health: admin template unavailable: %r", e)

        try:
            store.list()
            checks["store"] = True
        except Exception as e:
            checks["store"] = False
            app.logger.error("health: store unreadable: %r", e)

        ok = all(checks.values()) and not fatal
        return jsonify(
            ok=ok,
            checks=checks,
            preflight=results,
            warnings=warnings,
        ), (200 if ok else 503)

    @app.get("/")
    def index():
        return render_template("admin.html")

    # -- WebDAV (opt-in) ----------------------------------------------------
    # Off unless asked for, twice: by the host at start-up, and then for a
    # drive or a volume (PUT .../webdav above). It is a second, write-capable
    # surface on each volume it is turned on for, and unlike the JSON API it
    # is the feature that tempts people to bind past loopback -- so it does
    # not appear by accident.
    if webdav:
        from .dav import create_dav_blueprint

        app.register_blueprint(
            create_dav_blueprint(
                store,
                registry,
                url_prefix=DAV_PREFIX,
                users=users,
                on_paused=lambda name: _note("user.sign_in_paused", subject=name),
            )
        )

    # -- S3 (opt-in) --------------------------------------------------------
    # Same posture as WebDAV, and one step stricter: it needs credentials to
    # mean anything, so an enabled-but-unconfigured S3 surface is a startup
    # error rather than an endpoint that authenticates nobody.
    s3_frontend = None
    if s3 is None:
        s3 = os.environ.get("ALOELITE_S3", "") not in ("", "0")
    if s3:
        from .s3 import S3Frontend
        from .sigv4 import Credentials

        creds = s3_credentials
        if creds is None:
            creds = _s3_credentials_from_env()
        if not creds:
            raise RuntimeError(
                "S3 is enabled but no credentials are configured. Set "
                "ALOELITE_S3_ACCESS_KEY and ALOELITE_S3_SECRET_KEY (optionally "
                "ALOELITE_S3_BUCKETS as a comma-separated scope), or pass "
                "s3_credentials= to create_app."
            )
        creds = {
            k: (v if isinstance(v, Credentials) else Credentials(**v))
            for k, v in creds.items()
        }
        s3_frontend = S3Frontend(
            store,
            registry,
            credentials=creds,
            virtual_host_suffix=os.environ.get("ALOELITE_S3_VHOST_SUFFIX") or None,
        )
        app.register_blueprint(s3_frontend.blueprint)
    app.config["S3"] = bool(s3)

    @app.get("/s3")
    def s3_status():
        """What the S3 frontend serves and what it did since this process
        started, for the page to show: nothing about it is set here. A host
        that does not serve S3 says only that. The path is this app's, not
        a bucket's: `s3` is a name the frontend reserves."""
        if s3_frontend is None:
            return jsonify(enabled=False), 200
        return jsonify(s3_frontend.status()), 200

    @app.get("/admin")
    def admin():
        # The UI lived here until it moved to /. Bookmarks keep working: a
        # browser carries the #/v/<volume>/<path> fragment across a redirect.
        return redirect("/")

    return app


__all__ = ["create_app"]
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
