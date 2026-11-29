# ./manager/users.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
manager.users — who may use the drive manager.

Sign-in is off until the host configures an admin (manager/config.py). Once
it is on, every signed-in user may use everything; what a user may reach is
access control, which builds on this and is not here yet. What this gives
that work is a name for whoever is asking.

Two ways in, each with its own count of failures: the page's sign-in form
(a session cookie) and HTTP Basic on WebDAV (checked on every request, so a
correct pair is remembered for BASIC_CACHE_SECONDS rather than re-hashed).
A client that keeps retrying a wrong saved password pauses only its own way
in. How many failures pause a username, and for how long, is the host's
(signin.lockout_attempts, signin.lockout_seconds in manager/config.py).

Entry points:
  Users(db, admin=None, session_days=7, lockout=None)
  Users.enabled                       whether sign-in is on
  Users.sign_in(name, password)       -> (cookie token, User)
  Users.check_basic(name, password)   -> User, for a WebDAV request
  Users.user_for(token)               -> User | None
  Users.sign_out(token)
  Users.list() / get(name)
  Users.add(name, password, admin=False, by=None)
  Users.set_password(name, password) / set_admin(name, admin) / remove(name)
  hash_password(password) / verify_password(password, stored)
  normalise_username(name)

Configurable values:
  COOKIE                              the session cookie's name
  USERNAME_RE, PASSWORD_MIN           what a username and a password may be
  SCRYPT_LOG2_N, SCRYPT_R, SCRYPT_P   the cost of one password check
  THROTTLE_AFTER, THROTTLE_SECONDS    the defaults of the two lockout settings:
                                      failed sign-ins before a pause, and its
                                      length in seconds
  FOREVER                             either setting's "no end": never pause,
                                      or pause until the drive manager restarts
                                      or an admin sets a new password
  BASIC_CACHE_SECONDS                 how long a correct WebDAV pair is remembered
  SESSION_TOUCH_SECONDS               how often a session's expiry is pushed out

Fan-out: UserError's subclasses, one per answer a caller gives (the HTTP
status each maps to is on the class). The ways in, each a separate failure
count: PAGE and BASIC.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import math
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .statedb import StateDb

COOKIE = "aloe_u"

USERNAME_RE = re.compile(r"[a-z0-9][a-z0-9._@-]{0,63}")
PASSWORD_MIN = 8

SCRYPT_LOG2_N = 15
SCRYPT_R = 8
SCRYPT_P = 1
_SCRYPT_MAXMEM = 128 * 1024 * 1024
_HASH_PREFIX = "scrypt"

THROTTLE_AFTER = 5
THROTTLE_SECONDS = 60
FOREVER = -1

BASIC_CACHE_SECONDS = 300

# The ways in. A failure through one does not count against the other.
PAGE = "page"
BASIC = "basic"

SESSION_TOUCH_SECONDS = 300


class UserError(Exception):
    status = 400


class Invalid(UserError):
    status = 400


class NoSuchUser(UserError):
    status = 404


class Exists(UserError):
    status = 409


class Refused(UserError):
    """The request is well formed and the state forbids it."""

    status = 409


class BadCredentials(UserError):
    status = 401

    def __init__(self, message: str, paused: str | None = None) -> None:
        super().__init__(message)
        # The account this failure paused sign-in for: set only on the
        # failure that starts a pause, and only for an account that exists.
        self.paused = paused


class Throttled(UserError):
    status = 429

    def __init__(self, retry_after: int | None) -> None:
        # None: the pause has no end (signin.lockout_seconds is FOREVER)
        super().__init__(
            "too many failed sign-ins; sign-in is paused until the drive "
            "manager restarts or an admin sets a new password"
            if retry_after is None
            else f"too many failed sign-ins; try again in {retry_after} seconds"
        )
        self.retry_after = retry_after


@dataclass(frozen=True)
class User:
    name: str
    admin: bool
    builtin: bool = False  # the admin from the config file
    created_at: float | None = None
    created_by: str | None = None

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "admin": self.admin,
            "builtin": self.builtin,
            "created_at": self.created_at,
            "created_by": self.created_by,
        }


# depth: names and password hashes
def normalise_username(name: object) -> str:
    text = str(name or "").strip().lower()
    if not USERNAME_RE.fullmatch(text):
        raise Invalid(
            "a username is 1 to 64 characters: letters, digits, and . _ @ - "
            "(starting with a letter or digit)"
        )
    return text


def _check_password(password: object) -> str:
    if not isinstance(password, str) or len(password) < PASSWORD_MIN:
        raise Invalid(f"a password is at least {PASSWORD_MIN} characters")
    return password


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _scrypt(password: str, salt: bytes, log2_n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=1 << log2_n,
        r=r,
        p=p,
        maxmem=_SCRYPT_MAXMEM,
        dklen=32,
    )


def hash_password(password: str) -> str:
    """`scrypt$<log2 n>$<r>$<p>$<salt>$<hash>`: the cost travels with the
    hash, so raising it later leaves stored hashes checkable."""
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, SCRYPT_LOG2_N, SCRYPT_R, SCRYPT_P)
    return "$".join(
        (
            _HASH_PREFIX,
            str(SCRYPT_LOG2_N),
            str(SCRYPT_R),
            str(SCRYPT_P),
            _b64(salt),
            _b64(digest),
        )
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        prefix, log2_n, r, p, salt, digest = stored.split("$")
        if prefix != _HASH_PREFIX:
            return False
        want = _unb64(digest)
        got = _scrypt(password, _unb64(salt), int(log2_n), int(r), int(p))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


# What a sign-in for an unknown name is checked against, so that it costs the
# same as one for a real name and the answer's timing gives nothing away.
_DECOY = hash_password(secrets.token_urlsafe(16))


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Users:
    def __init__(
        self,
        db: StateDb,
        admin: tuple[str, str] | None = None,
        session_days: int = 7,
        lockout: Callable[[], tuple[int, int]] | None = None,
    ) -> None:
        self._db = db
        self._admin = admin  # (name, password hash) from the config file
        self._ttl = max(1, int(session_days)) * 86400
        # (attempts, seconds), asked for on every failure so that a runtime
        # change to either setting takes effect at once
        self._lockout = lockout or (lambda: (THROTTLE_AFTER, THROTTLE_SECONDS))
        self._lock = threading.Lock()
        # (way in, name) -> (failures so far, paused until)
        self._failures: dict[tuple[str, str], tuple[int, float]] = {}
        # keyed hash of (name, password) -> (name, remembered until)
        self._basic: dict[bytes, tuple[str, float]] = {}
        self._basic_key = secrets.token_bytes(32)

    @property
    def enabled(self) -> bool:
        return self._admin is not None

    # -- sign-in -----------------------------------------------------------
    def sign_in(self, name: object, password: object) -> tuple[str, User]:
        try:
            key = normalise_username(name)
        except Invalid:
            key = ""
        now = time.time()
        user = self._check(PAGE, key, password, now)
        token = secrets.token_urlsafe(32)
        self._db.run(
            "INSERT INTO session (token_hash, user, builtin, created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (_token_hash(token), user.name, int(user.builtin), now, now + self._ttl),
        )
        self._db.run("DELETE FROM session WHERE expires_at < ?", (now,))
        return token, user

    def check_basic(self, name: object, password: object) -> User:
        """The user a WebDAV request's Basic pair names, or BadCredentials /
        Throttled. A correct pair is remembered for BASIC_CACHE_SECONDS, as
        a keyed hash, so a directory listing does not cost one scrypt per
        request; a changed password or a removed user ends that at once."""
        try:
            key = normalise_username(name)
        except Invalid:
            key = ""
        secret = password if isinstance(password, str) else ""
        now = time.time()
        digest = hmac.new(
            self._basic_key, f"{key}\0{secret}".encode("utf-8"), hashlib.sha256
        ).digest()
        with self._lock:
            hit = self._basic.get(digest)
        if hit is not None and hit[1] > now:
            user = self._credentials(hit[0])[0]
            if user is not None:
                return user
        user = self._check(BASIC, key, secret, now)
        with self._lock:
            if len(self._basic) > 4096:
                self._basic = {k: v for k, v in self._basic.items() if v[1] > now}
            self._basic[digest] = (user.name, now + BASIC_CACHE_SECONDS)
        return user

    # depth: failure counts and pauses
    def _check(self, way: str, key: str, password: object, now: float) -> User:
        """Check one name and password through one way in, counting a
        failure against that way only."""
        with self._lock:
            until = self._failures.get((way, key), (0, 0.0))[1]
        if until > now:
            raise Throttled(None if until == math.inf else int(until - now) + 1)
        user, stored = self._credentials(key)
        ok = verify_password(password if isinstance(password, str) else "", stored)
        if user is None or not ok:
            attempts, seconds = self._lockout()
            with self._lock:
                if len(self._failures) > 4096:
                    # names nobody has, tried once each: keep only live pauses
                    self._failures = {
                        k: v for k, v in self._failures.items() if v[1] > now
                    }
                count = self._failures.get((way, key), (0, 0.0))[0] + 1
                paused = attempts != FOREVER and count >= attempts and seconds != 0
                until = (
                    0.0
                    if not paused
                    else math.inf
                    if seconds == FOREVER
                    else now + seconds
                )
                self._failures[(way, key)] = (0 if paused else count, until)
            raise BadCredentials(
                "wrong username or password",
                paused=user.name if user is not None and paused else None,
            )
        with self._lock:
            self._failures.pop((way, key), None)
        return user

    def _forget(self, name: str) -> None:
        """End every pause and every remembered WebDAV pair for one user."""
        with self._lock:
            self._failures = {k: v for k, v in self._failures.items() if k[1] != name}
            self._basic = {k: v for k, v in self._basic.items() if v[0] != name}

    def _credentials(self, key: str) -> tuple[User | None, str]:
        if self._admin and key == self._admin[0]:
            return User(key, admin=True, builtin=True), self._admin[1]
        row = self._db.one("SELECT * FROM user WHERE name = ?", (key,)) if key else None
        if row is None:
            return None, _DECOY
        return self._user(row), row["password_hash"]

    def user_for(self, token: str | None) -> User | None:
        if not token or not self.enabled:
            return None
        key = _token_hash(token)
        row = self._db.one("SELECT * FROM session WHERE token_hash = ?", (key,))
        now = time.time()
        if row is None or row["expires_at"] < now:
            return None
        if row["builtin"]:
            if not self._admin or row["user"] != self._admin[0]:
                return None  # the config's admin was renamed or removed
            user = User(row["user"], admin=True, builtin=True)
        else:
            found = self._db.one("SELECT * FROM user WHERE name = ?", (row["user"],))
            if found is None:
                return None
            user = self._user(found)
        if row["expires_at"] - now < self._ttl - SESSION_TOUCH_SECONDS:
            self._db.run(
                "UPDATE session SET expires_at = ? WHERE token_hash = ?",
                (now + self._ttl, key),
            )
        return user

    def sign_out(self, token: str | None) -> None:
        if token:
            self._db.run(
                "DELETE FROM session WHERE token_hash = ?", (_token_hash(token),)
            )

    # -- accounts ----------------------------------------------------------
    @staticmethod
    def _user(row) -> User:
        return User(
            row["name"],
            admin=bool(row["admin"]),
            created_at=row["created_at"],
            created_by=row["created_by"],
        )

    def list(self) -> list[User]:
        out = [User(self._admin[0], admin=True, builtin=True)] if self._admin else []
        out += [self._user(r) for r in self._db.all("SELECT * FROM user ORDER BY name")]
        return out

    def get(self, name: object) -> User:
        key = normalise_username(name)
        if self._admin and key == self._admin[0]:
            return User(key, admin=True, builtin=True)
        row = self._db.one("SELECT * FROM user WHERE name = ?", (key,))
        if row is None:
            raise NoSuchUser(f"no user named {key}")
        return self._user(row)

    def add(
        self, name: object, password: object, admin: bool = False, by: str | None = None
    ) -> User:
        key = normalise_username(name)
        secret = _check_password(password)
        if self._admin and key == self._admin[0]:
            raise Exists(f"{key} is the admin from the config file")
        if self._db.one("SELECT 1 FROM user WHERE name = ?", (key,)):
            raise Exists(f"a user named {key} already exists")
        self._db.run(
            "INSERT INTO user (name, password_hash, admin, created_at, created_by)"
            " VALUES (?, ?, ?, ?, ?)",
            (key, hash_password(secret), int(bool(admin)), time.time(), by),
        )
        return self.get(key)

    def _stored(self, name: object) -> User:
        user = self.get(name)
        if user.builtin:
            raise Refused(f"{user.name} is set in the config file; change it there")
        return user

    def set_password(self, name: object, password: object) -> User:
        user = self._stored(name)
        self._db.run(
            "UPDATE user SET password_hash = ? WHERE name = ?",
            (hash_password(_check_password(password)), user.name),
        )
        # a changed password ends every sign-in made with the old one, and
        # any pause on the name: an admin setting one is how a pause ends
        self._db.run("DELETE FROM session WHERE user = ? AND builtin = 0", (user.name,))
        self._forget(user.name)
        return user

    def check_password(self, name: object, password: object) -> bool:
        user, stored = self._credentials(normalise_username(name))
        ok = verify_password(password if isinstance(password, str) else "", stored)
        return user is not None and ok

    def set_admin(self, name: object, admin: bool) -> User:
        user = self._stored(name)
        self._db.run(
            "UPDATE user SET admin = ? WHERE name = ?", (int(bool(admin)), user.name)
        )
        return self.get(user.name)

    def remove(self, name: object) -> User:
        user = self._stored(name)
        self._db.run("DELETE FROM session WHERE user = ? AND builtin = 0", (user.name,))
        self._db.run("DELETE FROM user WHERE name = ?", (user.name,))
        self._forget(user.name)
        return user


__all__ = [
    "COOKIE",
    "BASIC",
    "BadCredentials",
    "Exists",
    "FOREVER",
    "Invalid",
    "NoSuchUser",
    "PAGE",
    "Refused",
    "Throttled",
    "User",
    "UserError",
    "Users",
    "hash_password",
    "normalise_username",
    "verify_password",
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
