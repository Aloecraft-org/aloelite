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
  default_path(root)                    where the file is looked for

Configurable values:
  CONFIG_ENV, CONFIG_NAME               how the file is found
  SETTINGS                              every setting: name, type, default,
                                        environment variable, whether it is a
                                        secret, and whether it may be changed
                                        while the drive manager runs

Fan-out: none. A new setting is one line in SETTINGS.

The file is YAML. Dotted names are nested keys:

    admin:
      username: admin
      password_hash: "scrypt$15$8$1$...$..."   # aloelite-web --hash-password
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import cached_property
from typing import Any, Mapping

CONFIG_ENV = "ALOELITE_CONFIG"
CONFIG_NAME = "drive-manager.yaml"


@dataclass(frozen=True)
class Setting:
    name: str  # dotted: "admin.username" is `admin: {username: ...}` in the file
    type: type
    default: Any
    env: str  # environment variable that overrides the file
    help: str
    secret: bool = False  # never echoed back by anything that lists settings
    runtime: bool = False  # may be offered as a runtime admin setting later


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
        "events.keep",
        int,
        100_000,
        "ALOELITE_EVENTS_KEEP",
        "How many events the history keeps; the oldest go first.",
        runtime=True,
    ),
)

_BY_NAME = {s.name: s for s in SETTINGS}


class ConfigError(ValueError):
    """The file or the environment says something this build cannot honour.
    Refusing to start beats running with a security setting half-read."""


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
        return setting.type(raw)
    except (TypeError, ValueError) as e:
        raise ConfigError(
            f"{where}: {setting.name} must be {setting.type.__name__}, got {raw!r}"
        ) from e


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
    "CONFIG_ENV",
    "CONFIG_NAME",
    "SETTINGS",
    "Config",
    "ConfigError",
    "Setting",
    "default_path",
    "load",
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
