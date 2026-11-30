# ./conformance/manager/test_users.py
# License: Apache-2.0
"""Sign-in and users: off until the host configures an admin; once on,
every route but the page, health and /session needs a signed-in user, a
state change needs the X-Aloelite header, admins manage users, failures
pause a name, and password hashes are the scrypt format both drive
managers read and write."""

import base64
import hashlib
import os
import secrets
import subprocess

import pytest

from .conftest import new_drive
from .server import command

ADMIN, PASSWORD = "root", "correct horse battery"
ADMIN_ENV = {"ALOELITE_ADMIN_USER": ADMIN, "ALOELITE_ADMIN_PASSWORD": PASSWORD}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def scrypt_hash(password: str, log2_n: int = 14) -> str:
    """`scrypt$<log2 n>$<r>$<p>$<salt>$<hash>`, made here, not by a server."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=1 << log2_n, r=8, p=1, dklen=32
    )
    return "$".join(("scrypt", str(log2_n), "8", "1", _b64(salt), _b64(digest)))


def scrypt_check(password: str, stored: str) -> bool:
    prefix, log2_n, r, p, salt, digest = stored.split("$")
    got = hashlib.scrypt(
        password.encode(),
        salt=_unb64(salt),
        n=1 << int(log2_n),
        r=int(r),
        p=int(p),
        maxmem=128 * 1024 * 1024,
        dklen=32,
    )
    return prefix == "scrypt" and got == _unb64(digest)


@pytest.fixture
def signin(start_server):
    return start_server(env=ADMIN_ENV)


def sign_in(server, name=ADMIN, password=PASSWORD):
    client = server.client()
    r = client.post("/session", json_body={"username": name, "password": password})
    assert r.status == 200, r
    return client


# depth: off


def test_sign_in_is_off_without_an_admin(client):
    assert client.get("/session").json() == {"users": False, "user": None}
    r = client.post("/session", json_body={"username": "a", "password": "b"})
    assert r.status == 409
    assert r.json()["error"] == "sign-in is not enabled on this drive manager"
    assert client.get("/users").status == 409
    assert client.get("/health/status").json()["sign_in"] == {"on": False}


# depth: the gate


def test_everything_but_the_page_needs_a_signed_in_user(signin):
    anon = signin.client()
    for path in ["/", "/static/admin.js", "/health", "/session"]:
        assert anon.get(path).status in (200, 302), path
    assert anon.get("/session").json() == {"users": True, "user": None}
    for path in ["/filesystems", "/volumes", "/policy", "/events", "/shortcuts"]:
        r = anon.get(path)
        assert r.status == 401, path
        assert r.json()["error"] == "sign in required"
    assert anon.get("/health/status").status == 401


def test_signing_in_and_out(signin):
    client = signin.client()
    r = client.post("/session", json_body={"username": ADMIN, "password": "wrong one"})
    assert r.status == 401
    assert r.json()["error"] == "wrong username or password"
    r = client.post("/session", json_body={"username": "ROOT ", "password": PASSWORD})
    assert r.status == 200, r
    assert r.json() == {
        "users": True,
        "user": {
            "name": ADMIN,
            "admin": True,
            "builtin": True,
            "created_at": None,
            "created_by": None,
        },
    }
    cookie = next(c for c in r.headers.get_all("Set-Cookie") if c.startswith("aloe_u="))
    attrs = [a.strip().lower() for a in cookie.split(";")]
    assert "path=/" in attrs and "httponly" in attrs and "samesite=lax" in attrs
    assert f"max-age={7 * 86400}" in attrs
    assert client.get("/session").json()["user"]["name"] == ADMIN
    assert client.get("/filesystems").status == 200
    assert client.get("/health/status").json()["sign_in"] == {"on": True}

    r = client.delete("/session")
    assert r.status == 200
    assert r.json() == {"users": True, "user": None}
    assert "aloe_u" not in client.cookies
    assert client.get("/filesystems").status == 401


def test_a_signed_in_change_needs_the_header(signin):
    client = sign_in(signin)
    bare = signin.client(page=False)
    bare.cookies.update(client.cookies)
    assert bare.get("/filesystems").status == 200
    r = bare.post(
        "/filesystems", json_body={"display_name": "X", "volumes": [{"name": "v"}]}
    )
    assert r.status == 403
    assert r.json()["error"] == "missing X-Aloelite header"
    r = signin.client(page=False).post(
        "/session", json_body={"username": ADMIN, "password": PASSWORD}
    )
    assert r.status == 403


def test_the_history_names_who_did_it(signin):
    client = sign_in(signin)
    new_drive(client, "v", name="Mine")
    events = client.get("/events").json()["events"]
    made = next(e for e in events if e["kind"] == "drive.created")
    assert made["user"] == ADMIN
    assert any(e["kind"] == "user.signed_in" and e["user"] == ADMIN for e in events)


# depth: users


def test_admins_manage_users(signin):
    admin = sign_in(signin)
    r = admin.post(
        "/users", json_body={"username": "Ann", "password": "ann's password"}
    )
    assert r.status == 201, r
    ann = r.json()
    assert (ann["name"], ann["admin"], ann["builtin"], ann["created_by"]) == (
        "ann",
        False,
        False,
        ADMIN,
    )
    for body, status, said in [
        (
            {"username": "ann", "password": "another one"},
            409,
            "a user named ann already exists",
        ),
        (
            {"username": ADMIN, "password": "another one"},
            409,
            f"{ADMIN} is the admin from the config file",
        ),
        ({"username": "-x", "password": "long enough"}, 400, None),
        (
            {"username": "bob", "password": "short"},
            400,
            "a password is at least 8 characters",
        ),
    ]:
        r = admin.post("/users", json_body=body)
        assert r.status == status, (body, r)
        if said:
            assert r.json()["error"] == said
    listed = admin.get("/users").json()
    assert [(u["name"], u["builtin"]) for u in listed] == [
        (ADMIN, True),
        ("ann", False),
    ]

    ann_client = sign_in(signin, "ann", "ann's password")
    assert ann_client.get("/users").status == 403
    assert ann_client.get("/users").json()["error"] == "admins only"
    r = ann_client.post(
        "/users", json_body={"username": "bob", "password": "bob's password"}
    )
    assert r.status == 403
    assert (
        ann_client.request("PATCH", "/users/ann", json_body={"admin": True}).status
        == 403
    )

    # an admin's own role is another admin's to change; removing oneself is refused
    r = admin.request("PATCH", f"/users/{ADMIN}", json_body={"admin": False})
    assert r.status == 409
    r = admin.delete(f"/users/{ADMIN}")
    assert r.status == 409 and r.json()["error"] == "you cannot remove yourself"
    r = admin.request("PATCH", "/users/ann", json_body={"admin": True})
    assert r.status == 200 and r.json()["admin"] is True
    assert ann_client.get("/users").status == 200
    r = admin.request("PATCH", "/users/nobody", json_body={"admin": True})
    assert r.status == 404

    r = admin.delete("/users/ann")
    assert r.status == 200 and r.json() == {"removed": "ann"}
    # removing a user ends their sessions
    assert ann_client.get("/filesystems").status == 401
    kinds = [e["kind"] for e in admin.get("/events").json()["events"]]
    for kind in ["user.added", "user.admin_granted", "user.removed"]:
        assert kind in kinds


def test_changing_ones_own_password(signin):
    admin = sign_in(signin)
    admin.post("/users", json_body={"username": "ann", "password": "ann's password"})
    ann = sign_in(signin, "ann", "ann's password")
    other = sign_in(signin, "ann", "ann's password")
    r = ann.request(
        "PATCH",
        "/users/ann",
        json_body={"password": "new password!", "current_password": "nope"},
    )
    assert r.status == 403 and r.json()["error"] == "the current password is wrong"
    r = ann.request(
        "PATCH",
        "/users/ann",
        json_body={"password": "new password!", "current_password": "ann's password"},
    )
    assert r.status == 200, r
    # this client signed in again with it; every other sign-in ended
    assert ann.get("/filesystems").status == 200
    assert other.get("/filesystems").status == 401
    assert (
        signin.client()
        .post("/session", json_body={"username": "ann", "password": "ann's password"})
        .status
        == 401
    )
    sign_in(signin, "ann", "new password!")
    # an admin sets another's password without the current one
    r = admin.request("PATCH", "/users/ann", json_body={"password": "admin set it"})
    assert r.status == 200
    sign_in(signin, "ann", "admin set it")
    # the config file's admin is changed there, not here
    r = admin.request(
        "PATCH",
        f"/users/{ADMIN}",
        json_body={"password": "x" * 10, "current_password": PASSWORD},
    )
    assert r.status == 409


# depth: pauses


def test_failures_pause_a_name(start_server):
    server = start_server(
        env={
            **ADMIN_ENV,
            "ALOELITE_SIGNIN_LOCKOUT_ATTEMPTS": "2",
            "ALOELITE_SIGNIN_LOCKOUT_SECONDS": "60",
        }
    )
    client = server.client()
    for _ in range(2):
        r = client.post(
            "/session", json_body={"username": ADMIN, "password": "wrong guess"}
        )
        assert r.status == 401
    r = client.post("/session", json_body={"username": ADMIN, "password": PASSWORD})
    assert r.status == 429
    assert r.json()["error"].startswith("too many failed sign-ins; try again in ")
    assert 0 < int(r.headers["Retry-After"]) <= 60
    # another name is not paused
    r = client.post(
        "/session", json_body={"username": "someone", "password": "anything"}
    )
    assert r.status == 401


# depth: password hashes


def test_a_hash_made_elsewhere_signs_in(start_server):
    stored = scrypt_hash("from the hash")
    server = start_server(
        env={"ALOELITE_ADMIN_USER": "keeper", "ALOELITE_ADMIN_PASSWORD_HASH": stored}
    )
    sign_in(server, "keeper", "from the hash")
    r = server.client().post(
        "/session", json_body={"username": "keeper", "password": "not it"}
    )
    assert r.status == 401


def test_hash_password_prints_a_hash_anyone_can_check(tmp_path):
    out = subprocess.run(
        [*command(), "--hash-password"],
        input="a fine password\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode == 0, out.stderr
    stored = out.stdout.strip()
    assert stored.startswith("scrypt$15$8$1$")
    assert scrypt_check("a fine password", stored)
    assert not scrypt_check("another password", stored)
    short = subprocess.run(
        [*command(), "--hash-password"],
        input="short\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert short.returncode == 2
    assert "a password is at least 8 characters" in short.stderr


def test_sign_in_off_loopback_needs_tls(tmp_path):
    out = subprocess.run(
        [*command(), "--host", "0.0.0.0", "--port", "1", "--root", str(tmp_path)],
        # none of the caller's ALOELITE_ settings: a TLS or --insecure one
        # left in the environment by an in-process test would lift the refusal
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("ALOELITE_")},
            **ADMIN_ENV,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode == 2
    assert "refusing to serve sign-in on 0.0.0.0 without TLS" in out.stderr
