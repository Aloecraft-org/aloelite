# ./manager/config.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
manager.config — what the host allows, read once when the drive manager starts.

The person running the drive manager decides what its clients may do. This
module is the one place a setting is declared, so the config file, the
environment and (later) a runtime settings page are three ways to set the
same table and cannot disagree about what exists.

Entry points:
  load(path=None, environ=os.environ)   read the file, apply the environment
  Config.get(name)                      a setting's value, or its default
  Config.admin                          the configured admin's (name, hash), or None
  check(config)                         the rules that span settings
  watch(raw), duration(raw)             replication.watch as (bucket, seconds)
                                        pairs, and one of its durations
  chunk_size_range(config)              the chunk sizes a new volume may have
  default_path(root)                    where the file is looked for
  size(raw), human_size(n)              a byte count as the file spells it,
                                        and as a person reads it

Configurable values:
  CONFIG_ENV, CONFIG_NAME               how the file is found
  WHO                                   the answers to "who may do this"
  SIZE_SUFFIXES                         the suffixes a size may carry
  MIN_DRIVE_SIZE                        the smallest limit on a drive's size
  DEFAULT_CHUNK_SIZE                    a new volume's chunk size, unless chosen
  CHUNK_SIZE_CEILING                    the largest chunk size any host may allow
  DURATION_SUFFIXES                     the suffixes a duration may carry
  HEALTH_CACHE_SECONDS, DISK_FREE_MIN, TLS_DAYS   the probes' defaults
  SETTINGS                              every setting: name, type, default,
                                        environment variable, the values it
                                        may take, whether it is a secret, and
                                        whether it may be changed while the
                                        drive manager runs

Fan-out: none. A new setting is one line in SETTINGS. The `policy.*`
settings are what the host lets a client do; manager/api.py enforces them
and reports them at GET /policy.

The file is YAML. Dotted names are nested keys:

    admin:
      username: admin
      password_hash: "scrypt$15$8$1$...$..."   # aloelite-web --hash-password
    policy:
      create_drive: admins
      max_upload_size: 2G
      max_drive_size: 50G
      volume_settings: admins
      chunk_size_max: 4M
    signin:
      lockout_attempts: 5       # -1: never pause
      lockout_seconds: 60       # -1: until restart or a new password
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import cached_property
from typing import Any, Mapping

from .users import FOREVER, THROTTLE_AFTER, THROTTLE_SECONDS

CONFIG_ENV = "ALOELITE_CONFIG"
CONFIG_NAME = "drive-manager.yaml"

# The answers a "who may do this" setting can give. "admins" needs sign-in,
# so manager/api.py refuses to start with it while no admin is configured.
WHO = ("everyone", "admins", "nobody")

# Binary multiples, as --chunk-size reads K and M (aloelite/sizes.py). G and
# T exist here because a drive is measured in them and a chunk is not.
SIZE_SUFFIXES = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}

# policy.max_drive_size is 0 (no limit) or at least this. An empty drive is
# already 144 KiB and a volume stores a file in chunks of 1 MiB unless told
# otherwise, so a smaller limit is a drive nothing can be written to.
MIN_DRIVE_SIZE = 1 << 20

# The chunk size of a volume made without choosing one: the engine's own
# default (aloelite/operations.py, create_volume).
DEFAULT_CHUNK_SIZE = 1 << 20

# policy.chunk_size_max may not pass this on any host. A chunk is stored as
# one SQLite value, and SQLite takes none of 1,000,000,000 bytes or more;
# this is the largest power of two below that.
CHUNK_SIZE_CEILING = 1 << 29

DURATION_SUFFIXES = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}

HEALTH_CACHE_SECONDS = 10
DISK_FREE_MIN = 10
TLS_DAYS = 14


class ConfigError(ValueError):
    """The file or the environment says something this build cannot honour.
    Refusing to start beats running with a security setting half-read."""


def size(raw: Any) -> int:
    """A byte count as the file spells it: `1048576`, `64K`, `2G`. Zero is a
    size too; the settings that are limits read it as "no limit"."""
    text = str(raw).strip()
    digits = text.rstrip("".join(SIZE_SUFFIXES) + "".join(SIZE_SUFFIXES).lower())
    suffix = text[len(digits) :].upper()
    if isinstance(raw, bool) or not digits.isascii() or not digits.isdigit():
        raise ValueError(text)
    if suffix not in SIZE_SUFFIXES:
        raise ValueError(text)
    return int(digits) * SIZE_SUFFIXES[suffix]


def duration(raw: Any) -> int:
    """A duration as the file spells it: seconds, or a count with s, m, h
    or d (`900`, `15m`, `1h`)."""
    text = str(raw).strip()
    digits = text.rstrip("smhdSMHD")
    suffix = text[len(digits) :].lower()
    if not digits.isascii() or not digits.isdigit() or suffix not in DURATION_SUFFIXES:
        raise ValueError(text)
    return int(digits) * DURATION_SUFFIXES[suffix]


def watch(raw: str) -> list[tuple[str, int]]:
    """replication.watch as (bucket, the longest it may go without a write,
    in seconds), in the order written: `backups=1h, logs=900`."""
    out: list[tuple[str, int]] = []
    for part in (p.strip() for p in (raw or "").split(",")):
        if not part:
            continue
        bucket, eq, age = part.partition("=")
        bucket = bucket.strip()
        try:
            seconds = duration(age) if eq else 0
        except ValueError:
            seconds = 0
        if not bucket or seconds < 1 or any(b == bucket for b, _ in out):
            raise ConfigError(
                f"replication.watch: '{part}' must be BUCKET=AGE, where AGE is "
                "seconds or a count with s, m, h or d (backups=1h)"
            )
        out.append((bucket, seconds))
    return out


def human_size(n: int) -> str:
    """`2 GiB` for 2147483648: a limit as an error message says it."""
    for suffix, unit in sorted(SIZE_SUFFIXES.items(), key=lambda kv: -kv[1]):
        if suffix and n >= unit:
            return f"{n / unit:.3g} {suffix}iB"
    return f"{n} bytes"


@dataclass(frozen=True)
class Setting:
    name: str  # dotted: "admin.username" is `admin: {username: ...}` in the file
    type: Any  # str, int, bool, or `size` above
    default: Any
    env: str  # environment variable that overrides the file
    help: str
    secret: bool = False  # never echoed back by anything that lists settings
    runtime: bool = False  # may be offered as a runtime admin setting later
    choices: tuple[str, ...] = ()  # the only values it takes; empty: any


SETTINGS: tuple[Setting, ...] = (
    Setting(
        "admin.username",
        str,
        None,
        "ALOELITE_ADMIN_USER",
        "The built-in admin. Setting it (with one password source below) "
        "turns sign-in on for everyone.",
    ),
    Setting(
        "admin.password_hash",
        str,
        None,
        "ALOELITE_ADMIN_PASSWORD_HASH",
        "The admin's password as printed by `aloelite-web --hash-password`.",
        secret=True,
    ),
    Setting(
        "admin.password_file",
        str,
        None,
        "ALOELITE_ADMIN_PASSWORD_FILE",
        "A file holding the admin's password (a container secret).",
    ),
    Setting(
        "admin.password",
        str,
        None,
        "ALOELITE_ADMIN_PASSWORD",
        "The admin's password in the clear. Prefer the hash or the file.",
        secret=True,
    ),
    Setting(
        "session.days",
        int,
        7,
        "ALOELITE_SESSION_DAYS",
        "Days a sign-in lasts without being used.",
        runtime=True,
    ),
    Setting(
        "signin.lockout_attempts",
        int,
        THROTTLE_AFTER,
        "ALOELITE_SIGNIN_LOCKOUT_ATTEMPTS",
        "Failed sign-ins in a row that pause a username. The page and "
        "WebDAV count separately. -1: never pause.",
        runtime=True,
    ),
    Setting(
        "signin.lockout_seconds",
        int,
        THROTTLE_SECONDS,
        "ALOELITE_SIGNIN_LOCKOUT_SECONDS",
        "How long a paused username stays paused. -1: until the drive "
        "manager restarts or an admin sets the user a new password.",
        runtime=True,
    ),
    Setting(
        "events.keep",
        int,
        100_000,
        "ALOELITE_EVENTS_KEEP",
        "How many events the history keeps; the oldest go first.",
        runtime=True,
    ),
    # policy.*: what the host lets a client do. Each default is what the
    # drive manager did before the setting existed. The chunk size range is
    # the one new freedom: a volume made without choosing still gets 1 MiB.
    Setting(
        "policy.create_drive",
        str,
        "everyone",
        "ALOELITE_POLICY_CREATE_DRIVE",
        "Who may create a drive. Adding a volume to a drive that exists "
        "is not creating one.",
        runtime=True,
        choices=WHO,
    ),
    Setting(
        "policy.import_drive",
        str,
        "everyone",
        "ALOELITE_POLICY_IMPORT_DRIVE",
        "Who may import a drive: upload an aloelite file to this host.",
        runtime=True,
        choices=WHO,
    ),
    Setting(
        "policy.download_drive",
        str,
        "everyone",
        "ALOELITE_POLICY_DOWNLOAD_DRIVE",
        "Who may download a whole drive as one file.",
        runtime=True,
        choices=WHO,
    ),
    Setting(
        "policy.max_upload_size",
        size,
        0,
        "ALOELITE_POLICY_MAX_UPLOAD_SIZE",
        "The largest single upload, a file into a volume or a drive being "
        "imported: bytes, or with a K, M, G or T suffix. 0: no limit.",
        runtime=True,
    ),
    Setting(
        "policy.max_drive_size",
        size,
        0,
        "ALOELITE_POLICY_MAX_DRIVE_SIZE",
        "The largest a drive's file may grow, written like the upload "
        "limit: at least 1M, or 0 for no limit. It holds for the page, "
        "WebDAV and S3, and takes effect for a volume the next time it is "
        "attached. A FUSE mount is the host's own path and is not limited. "
        "Deleted files and earlier versions count until the volume is "
        "pruned.",
        runtime=True,
    ),
    Setting(
        "policy.volume_settings",
        str,
        "everyone",
        "ALOELITE_POLICY_VOLUME_SETTINGS",
        "Who may change a volume's settings: its retention and its PIN.",
        runtime=True,
        choices=WHO,
    ),
    Setting(
        "policy.webdav",
        str,
        "everyone",
        "ALOELITE_POLICY_WEBDAV",
        "Who may turn WebDAV on or off for a drive or a volume, where the "
        "host serves WebDAV.",
        runtime=True,
        choices=WHO,
    ),
    Setting(
        "policy.chunk_size_min",
        size,
        4 << 10,
        "ALOELITE_POLICY_CHUNK_SIZE_MIN",
        "The smallest chunk size a new volume may be given, written like "
        "the upload limit. A volume's chunk size is fixed when it is made.",
        runtime=True,
    ),
    Setting(
        "policy.chunk_size_max",
        size,
        16 << 20,
        "ALOELITE_POLICY_CHUNK_SIZE_MAX",
        "The largest chunk size a new volume may be given. A write holds a "
        "whole chunk in memory and a read fetches a whole one, so this is "
        "what one client can make each of them cost.",
        runtime=True,
    ),
    Setting(
        "health.cache_seconds",
        int,
        HEALTH_CACHE_SECONDS,
        "ALOELITE_HEALTH_CACHE_SECONDS",
        "How long the probes under /health keep the picture they took of the "
        "drives, so that a probe in a loop does not open every drive each "
        "time. 0 takes it afresh on every request.",
    ),
    Setting(
        "health.disk_free_min",
        int,
        DISK_FREE_MIN,
        "ALOELITE_HEALTH_DISK_FREE_MIN",
        "The share of the data folder's disk, in percent, that has to be "
        "free; below it the drive manager reports degraded. 0: never.",
    ),
    Setting(
        "health.tls_days",
        int,
        TLS_DAYS,
        "ALOELITE_HEALTH_TLS_DAYS",
        "How many days before its TLS certificate expires the drive manager "
        "reports degraded. 0: never.",
    ),
    Setting(
        "health.token",
        str,
        None,
        "ALOELITE_HEALTH_TOKEN",
        "With sign-in on, a monitoring service reads /health/detail and "
        "/health/metrics by sending this as `Authorization: Bearer ...`, "
        "since it holds no session.",
        secret=True,
    ),
    Setting(
        "metrics.enabled",
        bool,
        False,
        "ALOELITE_METRICS",
        "Serve Prometheus metrics at /health/metrics.",
    ),
    Setting(
        "metrics.per_volume",
        bool,
        False,
        "ALOELITE_METRICS_PER_VOLUME",
        "Also report one series per volume. Off by default: a host with "
        "many volumes makes many series.",
    ),
    Setting(
        "replication.watch",
        str,
        None,
        "ALOELITE_REPLICATION_WATCH",
        "Buckets a replica writes to through S3, and the longest each may go "
        "without a write before the drive manager reports degraded: "
        "`backups=1h, logs=15m`.",
    ),
    Setting(
        "replication.litestream_metrics",
        str,
        None,
        "ALOELITE_REPLICATION_LITESTREAM_METRICS",
        "Where a litestream on this host that replicates drive files serves "
        "its metrics (its `addr`): http://127.0.0.1:9090/metrics. The drive "
        "manager reports what it says of each drive.",
    ),
)

_BY_NAME = {s.name: s for s in SETTINGS}


def default_path(root: str) -> str:
    return os.path.join(root, CONFIG_NAME)


# depth: reading and coercion
def _flatten(node: Any, prefix: str = "") -> dict[str, Any]:
    if not isinstance(node, dict):
        raise ConfigError(f"{prefix or 'the file'} must be a mapping")
    out: dict[str, Any] = {}
    for key, value in node.items():
        name = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            out.update(_flatten(value, name))
        else:
            out[name] = value
    return out


def _coerce(setting: Setting, raw: Any, where: str) -> Any:
    if raw is None:
        return None
    try:
        if setting.type is bool:
            if isinstance(raw, bool):
                return raw
            text = str(raw).strip().lower()
            if text in ("1", "true", "yes", "on"):
                return True
            if text in ("0", "false", "no", "off", ""):
                return False
            raise ValueError(text)
        if setting.type is int and isinstance(raw, bool):
            raise ValueError("a yes/no value")
        value = setting.type(raw)
    except (TypeError, ValueError) as e:
        kind = "a size (bytes, or 64K, 2G)" if setting.type is size else None
        raise ConfigError(
            f"{where}: {setting.name} must be {kind or setting.type.__name__}, "
            f"got {raw!r}"
        ) from e
    if setting.choices:
        value = value.strip().lower()
        if value not in setting.choices:
            raise ConfigError(
                f"{where}: {setting.name} must be one of "
                f"{', '.join(setting.choices)}, got {raw!r}"
            )
    return value


class Config:
    """Settings as resolved at start: environment over file over default."""

    def __init__(self, values: Mapping[str, Any] | None = None, source: str = ""):
        self._values = dict(values or {})
        self.source = source  # the file read, or "" when there was none

    def get(self, name: str) -> Any:
        setting = _BY_NAME[name]  # KeyError: an undeclared setting is a bug
        value = self._values.get(name)
        return setting.default if value is None else value

    @cached_property
    def admin(self) -> tuple[str, str] | None:
        """(username, password hash) of the built-in admin, or None when no
        admin is configured -- which is what leaves sign-in off. Resolved
        once: a password given in the clear or in a file is hashed here."""
        from .users import hash_password, normalise_username  # lazy: no cycle

        name = self.get("admin.username")
        if not name:
            if any(
                self.get(k)
                for k in (
                    "admin.password_hash",
                    "admin.password_file",
                    "admin.password",
                )
            ):
                raise ConfigError("an admin password is set without admin.username")
            return None
        name = normalise_username(name)
        if self.get("admin.password_hash"):
            return name, self.get("admin.password_hash")
        if self.get("admin.password_file"):
            path = self.get("admin.password_file")
            try:
                with open(path, encoding="utf-8") as f:
                    secret = f.read().strip("\r\n")
            except OSError as e:
                raise ConfigError(
                    f"admin.password_file: cannot read {path}: {e}"
                ) from e
            if not secret:
                raise ConfigError(f"admin.password_file: {path} is empty")
            return name, hash_password(secret)
        if self.get("admin.password"):
            return name, hash_password(self.get("admin.password"))
        raise ConfigError(
            "admin.username is set without a password: give admin.password_hash, "
            "admin.password_file or admin.password"
        )


def check(config: Config) -> None:
    """The rules that span settings, as a ConfigError. Run at start: by the
    launcher, so that the message is all a person sees, and by create_app."""
    admin = config.admin  # a bad admin entry is a start-up error too
    for setting in SETTINGS:
        if setting.choices == WHO and config.get(setting.name) == "admins":
            if admin is None:
                raise ConfigError(
                    f"{setting.name} is 'admins', which needs sign-in: set "
                    "admin.username, or use 'everyone' or 'nobody'"
                )
    attempts = config.get("signin.lockout_attempts")
    if attempts != FOREVER and attempts < 1:
        raise ConfigError(
            f"signin.lockout_attempts is {attempts}: use 1 or more, or "
            f"{FOREVER} to never pause"
        )
    seconds = config.get("signin.lockout_seconds")
    if seconds != FOREVER and seconds < 0:
        raise ConfigError(
            f"signin.lockout_seconds is {seconds}: use 0 or more, or "
            f"{FOREVER} for a pause with no end"
        )
    limit = config.get("policy.max_drive_size")
    if 0 < limit < MIN_DRIVE_SIZE:
        raise ConfigError(
            f"policy.max_drive_size is {human_size(limit)}, and a drive "
            f"needs at least {human_size(MIN_DRIVE_SIZE)}: raise it, or use "
            "0 for no limit"
        )
    low = config.get("policy.chunk_size_min")
    high = config.get("policy.chunk_size_max")
    if not 0 < low <= high <= CHUNK_SIZE_CEILING:
        raise ConfigError(
            f"policy.chunk_size_min is {human_size(low)} and "
            f"policy.chunk_size_max is {human_size(high)}: the smallest must "
            "be at least 1 byte and no more than the largest, and the "
            f"largest no more than {human_size(CHUNK_SIZE_CEILING)}"
        )
    cache = config.get("health.cache_seconds")
    if cache < 0:
        raise ConfigError(f"health.cache_seconds is {cache}: use 0 or more")
    free = config.get("health.disk_free_min")
    if not 0 <= free <= 100:
        raise ConfigError(
            f"health.disk_free_min is {free}: it is a percentage, 0 (never) to 100"
        )
    days = config.get("health.tls_days")
    if days < 0:
        raise ConfigError(f"health.tls_days is {days}: use 0 (never) or more")
    watch(config.get("replication.watch") or "")
    scrape = config.get("replication.litestream_metrics") or ""
    if scrape and not scrape.startswith("http://"):
        raise ConfigError(
            f"replication.litestream_metrics is '{scrape}': give an http:// "
            "address, as litestream's `addr` serves it "
            "(http://127.0.0.1:9090/metrics)"
        )


def chunk_size_range(config: Config) -> tuple[int, int, int]:
    """(smallest, largest, default) chunk size of a new volume on this host.
    The default is the engine's own, moved to the nearest end of the host's
    range when it lies outside it."""
    low = config.get("policy.chunk_size_min")
    high = config.get("policy.chunk_size_max")
    return low, high, min(max(DEFAULT_CHUNK_SIZE, low), high)


def load(path: str | None = None, environ: Mapping[str, str] = os.environ) -> Config:
    """Read `path` (or $ALOELITE_CONFIG) if there is one, then let the
    environment override it. A missing default file is not an error; a file
    that was asked for by name and is missing is."""
    asked = path or environ.get(CONFIG_ENV) or ""
    values: dict[str, Any] = {}
    source = ""
    if asked:
        import yaml

        try:
            with open(asked, encoding="utf-8") as f:
                doc = yaml.safe_load(f) or {}
        except OSError as e:
            raise ConfigError(f"cannot read config file {asked}: {e}") from e
        except yaml.YAMLError as e:
            raise ConfigError(f"{asked} is not valid YAML: {e}") from e
        for name, raw in _flatten(doc).items():
            if name not in _BY_NAME:
                raise ConfigError(
                    f"{asked}: unknown setting {name!r} "
                    f"(known: {', '.join(sorted(_BY_NAME))})"
                )
            values[name] = _coerce(_BY_NAME[name], raw, asked)
        source = asked
    for setting in SETTINGS:
        raw = environ.get(setting.env)
        if raw not in (None, ""):
            values[setting.name] = _coerce(setting, raw, f"${setting.env}")
    return Config(values, source)


__all__ = [
    "CHUNK_SIZE_CEILING",
    "CONFIG_ENV",
    "CONFIG_NAME",
    "DEFAULT_CHUNK_SIZE",
    "DISK_FREE_MIN",
    "DURATION_SUFFIXES",
    "HEALTH_CACHE_SECONDS",
    "MIN_DRIVE_SIZE",
    "SETTINGS",
    "SIZE_SUFFIXES",
    "TLS_DAYS",
    "WHO",
    "Config",
    "ConfigError",
    "Setting",
    "check",
    "chunk_size_range",
    "default_path",
    "duration",
    "human_size",
    "load",
    "size",
    "watch",
]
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
