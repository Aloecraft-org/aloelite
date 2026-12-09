# ./conformance/manager/test_encrypted.py
# License: Apache-2.0
"""Encrypted volumes and their sessions: the PIN admits a client, each
client holds its own session (a token, also sent as a cookie), content
routes answer 401 without one, a cookie alone needs the X-Aloelite
header, and detaching ends one client's session or, last or with ?all=1,
locks the volume. --auth off makes an unlocked volume everyone's."""

import pytest

from .conftest import attach, new_drive

PIN = "s3cret"


def _vault(client, name=None):
    made = new_drive(
        client, {"name": "vault", "encrypted": True, "pin": PIN}, name=name
    )
    return made["volumes"][0]["id"]


def _listed(client, vid):
    r = client.get("/volumes")
    assert r.status == 200
    return next(v for v in r.json() if v["id"] == vid)


# depth: making and attaching


def test_a_pin_is_needed_with_encryption_and_refused_without(client):
    for spec, said in [
        ({"name": "v", "encrypted": True}, "pin is required when encrypted is true"),
        ({"name": "v", "pin": PIN}, "pin must be omitted when encrypted is false"),
    ]:
        r = client.post(
            "/filesystems", json_body={"display_name": "Bad", "volumes": [spec]}
        )
        assert r.status == 400
        assert r.json()["error"] == said


def test_the_pin_admits_a_client_and_its_session_is_a_token_and_a_cookie(client):
    vid = _vault(client)
    assert (
        client.post(f"/volumes/{vid}/mount", json_body={"mode": "direct"}).status == 400
    )
    r = client.post(
        f"/volumes/{vid}/mount", json_body={"mode": "direct", "pin": "nope"}
    )
    assert r.status == 400
    assert r.json()["error"]
    r = client.post(f"/volumes/{vid}/mount", json_body={"mode": "direct", "pin": PIN})
    assert r.status == 200
    body = r.json()
    assert body["id"] == vid and body["frontend"] == "direct"
    token = body["token"]
    assert len(token) >= 32
    cookie = next(
        c for c in r.headers.get_all("Set-Cookie") if c.startswith(f"aloe_m_{vid}=")
    )
    attrs = [a.strip().lower() for a in cookie.split(";")]
    assert f"aloe_m_{vid}={token}".lower() == attrs[0]
    assert "path=/volumes" in attrs and "httponly" in attrs and "samesite=lax" in attrs
    assert _listed(client, vid)["attached"] is True
    status = client.get(f"/volumes/{vid}/mount").json()
    assert status["mounted"] is True and status["ready"] is True


def test_a_damaged_key_record_is_not_called_a_wrong_pin(start_server):
    """Issue #91: with the key record changed on disk the right PIN cannot
    open the volume, and the answer has to say why. "Wrong PIN" sends
    someone to look for a PIN they already have."""
    import pathlib
    import sqlite3

    server = start_server()
    client = server.client()
    vid = _vault(client)
    damaged = 0
    for path in pathlib.Path(server.root).rglob("*"):
        if not (path.is_file() and _is_sqlite(path)):
            continue
        conn = sqlite3.connect(path)
        try:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'volume_key'"
            ).fetchone():
                continue  # the drive manager's own records, not a drive
            for guard in ("volume_guard_id", "volume_guard_key"):
                conn.execute(f"DROP TRIGGER IF EXISTS {guard}")
            damaged += conn.execute(
                "UPDATE volume SET wrap_nonce = zeroblob(12)"
            ).rowcount
            conn.commit()
        finally:
            conn.close()
    assert damaged == 1
    r = client.post(f"/volumes/{vid}/mount", json_body={"mode": "direct", "pin": PIN})
    assert r.status != 200
    said = r.json()["error"]
    assert "key record damaged" in said and "wrong" not in said.lower()


def _is_sqlite(path) -> bool:
    with open(path, "rb") as f:
        return f.read(16) == b"SQLite format 3\x00"


def test_a_plain_volume_has_no_token(client):
    vid = new_drive(client, "open")["volumes"][0]["id"]
    body = attach(client, vid)
    assert "token" not in body
    assert not any(c.startswith("aloe_m_") for c in client.cookies)


# depth: who may use it


def test_content_needs_a_session(server, client):
    vid = _vault(client)
    token = attach(client, vid, PIN)["token"]
    stranger = server.client()
    for method, path in [
        ("GET", f"/volumes/{vid}/files"),
        ("GET", f"/volumes/{vid}/files/download?path=/x"),
        ("POST", f"/volumes/{vid}/files/mkdir?path=/d"),
        ("POST", f"/volumes/{vid}/checkpoint"),
        ("GET", f"/volumes/{vid}/export"),
    ]:
        r = stranger.request(method, path)
        assert r.status == 401, (method, path, r)
        assert r.json()["error"] == "attach required (no session for this client)"
    assert _listed(stranger, vid)["attached"] is False
    # a wrong token is no session either
    r = stranger.get(
        f"/volumes/{vid}/files", headers={"X-Aloelite-Token": "0" * len(token)}
    )
    assert r.status == 401
    # the right one, as a bearer header, is
    r = stranger.get(f"/volumes/{vid}/files", headers={"X-Aloelite-Token": token})
    assert r.status == 200


def test_a_cookie_alone_needs_the_header_and_a_bearer_does_not(server, client):
    vid = _vault(client)
    token = attach(client, vid, PIN)["token"]
    jar = server.client(page=False)  # sends no X-Aloelite
    jar.cookies[f"aloe_m_{vid}"] = token
    assert jar.get(f"/volumes/{vid}/files").status == 200
    r = jar.post(f"/volumes/{vid}/files/mkdir", query={"path": "/d"})
    assert r.status == 403
    assert r.json()["error"] == "missing X-Aloelite header"
    r = jar.post(
        f"/volumes/{vid}/files/mkdir", query={"path": "/d"}, headers={"X-Aloelite": "1"}
    )
    assert r.status in (200, 201)
    bearer = server.client(page=False)
    r = bearer.post(
        f"/volumes/{vid}/files/mkdir",
        query={"path": "/e"},
        headers={"X-Aloelite-Token": token},
    )
    assert r.status in (200, 201)
    # a volume's own settings are guarded the same way
    r = jar.request("PATCH", f"/volumes/{vid}/info", json_body={"retention": 2})
    assert r.status == 403
    r = server.client().request(
        "PATCH", f"/volumes/{vid}/info", json_body={"retention": 2}
    )
    assert r.status == 401


def test_two_clients_each_hold_a_session_and_see_the_same_files(server, client):
    vid = _vault(client)
    attach(client, vid, PIN)
    other = server.client()
    # the second client proves the PIN too
    r = other.post(f"/volumes/{vid}/mount", json_body={"mode": "direct", "pin": "nope"})
    assert r.status == 400
    attach(other, vid, PIN)
    r = client.upload(
        f"/volumes/{vid}/files/upload", "a.txt", b"from a", query={"path": "/"}
    )
    assert r.status == 201
    r = other.get(f"/volumes/{vid}/files/download", query={"path": "/a.txt"})
    assert r.status == 200 and r.body == b"from a"
    mounts = client.get(f"/volumes/{vid}/mounts").json()
    active = [m for m in mounts if m["state"] == "active"]
    assert len(active) >= 2


# depth: detaching


def test_detach_ends_one_session_then_the_last_locks(server, client):
    vid = _vault(client)
    attach(client, vid, PIN)
    other = server.client()
    attach(other, vid, PIN)

    r = client.delete(f"/volumes/{vid}/mount")
    assert r.status == 200
    assert r.json() == {"locked": False}
    assert f"aloe_m_{vid}" not in client.cookies
    assert client.get(f"/volumes/{vid}/files").status == 401
    assert other.get(f"/volumes/{vid}/files").status == 200
    # a client with no session cannot detach anyone
    stranger = server.client()
    stranger.cookies[f"aloe_m_{vid}"] = "0" * 32
    r = stranger.delete(f"/volumes/{vid}/mount")
    assert r.status == 401
    assert r.json()["error"] == "no session for this client"

    r = other.delete(f"/volumes/{vid}/mount")
    assert r.status == 204
    status = other.get(f"/volumes/{vid}/mount").json()
    assert status["mounted"] is False and status["ready"] is False
    # locked: nobody's session is left, so the volume is not attached at all
    assert other.get(f"/volumes/{vid}/files").status == 409


def test_detach_with_a_cookie_needs_the_header(server, client):
    vid = _vault(client)
    token = attach(client, vid, PIN)["token"]
    jar = server.client(page=False)
    jar.cookies[f"aloe_m_{vid}"] = token
    r = jar.delete(f"/volumes/{vid}/mount")
    assert r.status == 403
    assert client.get(f"/volumes/{vid}/files").status == 200


def test_detach_all_locks_for_everyone(server, client):
    vid = _vault(client)
    attach(client, vid, PIN)
    other = server.client()
    attach(other, vid, PIN)
    assert client.delete(f"/volumes/{vid}/mount", query={"all": "1"}).status == 204
    assert client.get(f"/volumes/{vid}/files").status == 409
    assert other.get(f"/volumes/{vid}/files").status == 409
    assert client.get(f"/volumes/{vid}/mount").json()["mounted"] is False
    # and it opens again with the PIN
    attach(other, vid, PIN)
    assert other.get(f"/volumes/{vid}/files").status == 200


# depth: the PIN


def test_changing_the_pin(server, client):
    vid = _vault(client)
    plain = new_drive(client, "open")["volumes"][0]["id"]
    r = client.post(f"/volumes/{plain}/pin", json_body={"pin": "a", "new_pin": "b"})
    assert r.status == 400
    assert r.json()["error"] == "this volume is not encrypted, so it has no PIN"
    r = client.post(f"/volumes/{vid}/pin", json_body={"pin": PIN})
    assert r.status == 400
    assert r.json()["error"] == "pin (the current one) and new_pin are required"
    r = client.post(f"/volumes/{vid}/pin", json_body={"pin": "nope", "new_pin": "b"})
    assert r.status == 400
    assert r.json()["error"] == "the current PIN is wrong"

    attach(client, vid, PIN)
    assert (
        client.post(
            f"/volumes/{vid}/pin", json_body={"pin": PIN, "new_pin": "fresh"}
        ).status
        == 204
    )
    # whoever is attached stays attached
    assert client.get(f"/volumes/{vid}/files").status == 200
    # the next attach needs the new PIN
    other = server.client()
    r = other.post(f"/volumes/{vid}/mount", json_body={"mode": "direct", "pin": PIN})
    assert r.status == 400
    attach(other, vid, "fresh")
    events = client.get(
        "/events", query={"volume": vid, "kind": "volume.pin_changed"}
    ).json()
    assert len(events["events"]) == 1


# depth: --auth off


@pytest.fixture
def auth_off(start_server):
    return start_server(args=("--auth", "off"))


def test_with_auth_off_an_unlocked_volume_is_everyones(auth_off):
    client = auth_off.client()
    vid = _vault(client)
    body = attach(client, vid, PIN)
    assert "token" not in body
    assert not any(c.startswith("aloe_m_") for c in client.cookies)
    stranger = auth_off.client(page=False)
    assert stranger.get(f"/volumes/{vid}/files").status == 200
    assert _listed(stranger, vid)["attached"] is True
    assert stranger.delete(f"/volumes/{vid}/mount").status == 204
    assert client.get(f"/volumes/{vid}/files").status == 409
