# ./conformance/manager/test_dav.py
# License: Apache-2.0
"""WebDAV (--webdav): which volumes it serves (a volume's setting, else
its drive's, else off), class 1 and 2 verbs at /dav/<id or name>/<path>,
properties, conditional requests, locks, and Basic credentials: the PIN
for an encrypted volume, a drive manager user once sign-in is on.

XML is read with xml.etree, so a prefix or attribute order is not part
of what is held."""

import base64
import socket
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import pytest

from .conftest import new_drive

D = "{DAV:}"
PIN = "correct horse"
ADMIN, PASSWORD = "root", "correct horse battery"


@pytest.fixture(scope="module")
def dav_server(tmp_path_factory):
    from .server import start

    s = start(tmp_path_factory.mktemp("dav-root"), args=("--webdav",))
    yield s
    s.stop()


class Vol:
    """One volume WebDAV serves, and what a client sends it."""

    def __init__(self, server, vid, name, fid):
        self.server, self.id, self.name, self.fid = server, vid, name, fid
        self.client = server.client()

    def req(self, method, path="/", body=None, headers=None, volume=None):
        return self.client.request(
            method,
            f"/dav/{volume or self.id}{path}",
            body=body,
            headers=headers,
        )

    def put(self, path, data, **headers):
        return self.req("PUT", path, data, headers)

    def get(self, path, **headers):
        return self.req("GET", path, headers=headers)

    def propfind(self, path="/", depth="1", body=None, headers=None):
        sent = dict(headers or {})
        if depth is not None:
            sent["Depth"] = depth
        return self.req("PROPFIND", path, body, sent)

    def etag(self, path="/a.txt"):
        return self.req("HEAD", path).headers["ETag"]

    def href(self, path=""):
        return f"/dav/{self.id}{path}"


def served(server, *specs, name=None):
    """A new drive whose volumes WebDAV serves (the drive turned on)."""
    client = server.client()
    made = new_drive(client, *(specs or ("vol",)), name=name)
    r = client.put(f"/filesystems/{made['id']}/webdav", json_body={"enabled": True})
    assert r.status == 200, r
    return [Vol(server, v["id"], v["name"], made["id"]) for v in made["volumes"]]


@pytest.fixture
def v(dav_server):
    (vol,) = served(dav_server, f"v-{uuid.uuid4().hex[:8]}")
    return vol


def responses(r):
    """href -> <response>."""
    root = ET.fromstring(r.body)
    assert root.tag == f"{D}multistatus"
    return {x.find(f"{D}href").text: x for x in root.findall(f"{D}response")}


def prop(response, name):
    """The 200-status value of one property, or None."""
    for ps in response.findall(f"{D}propstat"):
        if "200" not in ps.find(f"{D}status").text:
            continue
        found = ps.find(f"{D}prop").find(f"{D}{name}")
        if found is not None:
            return found
    return None


def listed(client, vid):
    """The volume as GET /volumes lists it."""
    return next(x for x in client.get("/volumes").json() if x["id"] == vid)


def basic(name, password):
    raw = base64.b64encode(f"{name}:{password}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


# depth: discovery


def test_options_advertises_class_2(v):
    r = v.req("OPTIONS")
    assert r.status == 200
    assert r.headers["DAV"] == "1, 2"
    assert r.headers["MS-Author-Via"] == "DAV"
    assert r.headers["Accept-Ranges"] == "bytes"
    allow = {m.strip() for m in r.headers["Allow"].split(",")}
    assert {"PROPFIND", "MKCOL", "COPY", "MOVE", "PUT", "DELETE"} <= allow
    assert {"LOCK", "UNLOCK", "PROPPATCH", "HEAD", "GET", "OPTIONS"} <= allow


def test_webdav_is_off_without_the_switch(client, drive):
    _fid, vid = drive
    assert client.request("OPTIONS", f"/dav/{vid}/").status == 404


# depth: PROPFIND


def test_propfind_depth_1_lists_children_with_live_properties(v):
    v.put("/note.txt", b"hello dav")
    assert v.req("MKCOL", "/sub").status == 201
    r = v.propfind("/")
    assert r.status == 207
    assert r.headers["Content-Type"].startswith("application/xml")
    by = responses(r)
    assert set(by) == {v.href("/"), v.href("/note.txt"), v.href("/sub/")}
    entry = by[v.href("/note.txt")]
    assert prop(entry, "getcontentlength").text == "9"
    assert prop(entry, "resourcetype").find(f"{D}collection") is None
    assert prop(entry, "getetag").text.startswith('"')
    assert prop(entry, "displayname").text == "note.txt"
    assert prop(entry, "getcontenttype").text == "text/plain"
    coll = by[v.href("/sub/")]
    assert prop(coll, "resourcetype").find(f"{D}collection") is not None
    assert prop(coll, "getcontentlength") is None
    assert prop(coll, "getcontenttype").text == "httpd/unix-directory"


def test_propfind_dates_are_now(v):
    floor = datetime.now(tz=timezone.utc) - timedelta(minutes=5)
    v.put("/fresh.txt", b"now")
    entry = responses(v.propfind("/"))[v.href("/fresh.txt")]
    modified_text = prop(entry, "getlastmodified").text
    created_text = prop(entry, "creationdate").text
    assert modified_text.endswith(" GMT") and created_text.endswith("Z")
    modified = parsedate_to_datetime(modified_text)
    created = datetime.fromisoformat(created_text.replace("Z", "+00:00"))
    ceiling = datetime.now(tz=timezone.utc) + timedelta(minutes=5)
    assert floor <= modified <= ceiling and floor <= created <= ceiling


def test_hrefs_are_percent_encoded_and_collections_end_in_slash(v):
    assert v.req("MKCOL", "/a%20b").status == 201
    v.put("/caf%C3%A9.txt", "café".encode())
    hrefs = set(responses(v.propfind("/")))
    assert v.href("/a%20b/") in hrefs
    assert v.href("/caf%C3%A9.txt") in hrefs


def test_named_props_report_absent_ones_as_404(v):
    v.put("/f.txt", b"x")
    body = (
        b'<?xml version="1.0"?><D:propfind xmlns:D="DAV:"><D:prop>'
        b"<D:getcontentlength/><D:nosuchprop/></D:prop></D:propfind>"
    )
    entry = responses(v.propfind("/f.txt", "0", body))[v.href("/f.txt")]
    statuses = [ps.find(f"{D}status").text for ps in entry.findall(f"{D}propstat")]
    assert statuses == ["HTTP/1.1 200 OK", "HTTP/1.1 404 Not Found"]
    assert prop(entry, "getcontentlength").text == "1"


def test_propname_lists_names_without_values(v):
    v.put("/f.txt", b"x")
    body = b'<D:propfind xmlns:D="DAV:"><D:propname/></D:propfind>'
    entry = responses(v.propfind("/f.txt", "0", body))[v.href("/f.txt")]
    length = prop(entry, "getcontentlength")
    assert length is not None and not (length.text or "")


def test_depth_infinity_is_refused_and_is_the_default(v):
    r = v.propfind("/", "infinity")
    assert r.status == 403
    assert ET.fromstring(r.body).find(f"{D}propfind-finite-depth") is not None
    assert v.propfind("/", None).status == 403


def test_a_body_with_a_dtd_is_refused(v):
    bomb = (
        b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]>'
        b'<D:propfind xmlns:D="DAV:"><D:allprop/></D:propfind>'
    )
    r = v.propfind("/", "0", bomb)
    assert r.status == 400 and b"DTD" in r.body
    assert v.propfind("/", "0", b"<not xml").status == 400
    assert v.propfind("/", "0", b'<D:other xmlns:D="DAV:"/>').status == 400


def test_propfind_on_a_missing_path_is_404(v):
    assert v.propfind("/nope", "0").status == 404


# depth: GET, HEAD and ranges


def test_get_returns_content_and_validators(v):
    v.put("/a.txt", b"0123456789")
    r = v.get("/a.txt")
    assert (r.status, r.body) == (200, b"0123456789")
    assert r.headers["Accept-Ranges"] == "bytes"
    assert r.headers["Cache-Control"] == "no-store"
    assert r.headers["Content-Type"] == "text/plain"
    assert r.headers["ETag"].startswith('"')
    assert r.headers["Last-Modified"].endswith(" GMT")


def test_head_has_the_length_and_no_body(v):
    v.put("/a.txt", b"0123456789")
    r = v.req("HEAD", "/a.txt")
    assert r.status == 200 and r.headers["Content-Length"] == "10" and r.body == b""


@pytest.mark.parametrize(
    "header,expected,content_range",
    [
        ("bytes=0-3", b"0123", "bytes 0-3/10"),
        ("bytes=4-", b"456789", "bytes 4-9/10"),
        ("bytes=-3", b"789", "bytes 7-9/10"),
        ("bytes=8-99", b"89", "bytes 8-9/10"),
    ],
)
def test_ranged_get(v, header, expected, content_range):
    v.put("/a.txt", b"0123456789")
    r = v.get("/a.txt", Range=header)
    assert (r.status, r.body) == (206, expected)
    assert r.headers["Content-Range"] == content_range
    assert r.headers["Content-Length"] == str(len(expected))


def test_an_unsatisfiable_range_is_416(v):
    v.put("/a.txt", b"0123456789")
    r = v.get("/a.txt", Range="bytes=99-")
    assert r.status == 416 and r.headers["Content-Range"] == "bytes */10"


def test_a_multi_range_gets_the_whole_body(v):
    v.put("/a.txt", b"0123456789")
    r = v.get("/a.txt", Range="bytes=0-1,4-5")
    assert (r.status, r.body) == (200, b"0123456789")


def test_get_on_a_collection_is_405(v):
    assert v.get("/").status == 405


# depth: PUT, MKCOL, DELETE


def test_put_creates_then_overwrites(v):
    r = v.put("/n.txt", b"first")
    assert r.status == 201 and r.headers["ETag"]
    assert v.put("/n.txt", b"second").status == 204
    assert v.get("/n.txt").body == b"second"


def test_put_refusals(v):
    assert v.put("/nope/deep/f.txt", b"x").status == 409
    v.put("/a.txt", b"0123456789")
    r = v.put("/a.txt", b"XX", **{"Content-Range": "bytes 0-1/10"})
    assert r.status == 400
    v.req("MKCOL", "/dir")
    assert v.put("/dir", b"x").status == 405
    assert v.put("/", b"x").status == 405


def test_an_empty_put(v):
    assert v.put("/empty.txt", b"").status == 201
    r = v.get("/empty.txt")
    assert (r.status, r.body) == (200, b"")


def _cut_off_put(server, path, sent, declared):
    """A PUT whose client goes away after `sent` of `declared` bytes."""
    s = socket.create_connection(("127.0.0.1", server.port), timeout=10)
    s.sendall(
        f"PUT {path} HTTP/1.1\r\nHost: localhost\r\n"
        f"Content-Length: {declared}\r\n\r\n".encode()
        + sent
    )
    time.sleep(0.3)
    s.close()
    time.sleep(0.5)


def test_a_put_cut_off_keeps_what_was_there(v):
    v.put("/b.txt", b"ORIGINAL")
    _cut_off_put(v.server, v.href("/b.txt"), b"AAAA", 8)
    assert v.get("/b.txt").body == b"ORIGINAL"
    assert v.propfind("/").status == 207
    assert v.put("/b.txt", b"AFTER").status == 204
    _cut_off_put(v.server, v.href("/new.txt"), b"AA", 4)
    assert v.get("/new.txt").status == 404
    assert v.put("/new.txt", b"AFTER").status == 201


def test_a_put_the_drive_has_no_room_for_is_507(start_server):
    import os

    server = start_server(args=("--webdav",), config="policy:\n  max_drive_size: 4M\n")
    (vol,) = served(server, "small")
    assert vol.put("/kept.bin", b"ORIGINAL").status == 201
    r = vol.put("/six.bin", os.urandom(6 << 20))
    assert (r.status, r.body) == (507, b"the drive is full")
    assert vol.get("/six.bin").status == 404
    assert vol.put("/kept.bin", os.urandom(6 << 20)).status == 507
    assert vol.get("/kept.bin").body == b"ORIGINAL"
    assert vol.put("/two.bin", os.urandom(2 << 20)).status == 201


def test_mkcol(v):
    assert v.req("MKCOL", "/d").status == 201
    assert v.req("MKCOL", "/d").status == 405
    assert v.req("MKCOL", "/miss/d").status == 409
    assert v.req("MKCOL", "/withbody", b"<x/>").status == 415
    assert v.req("MKCOL", "/").status == 405


def test_delete(v):
    v.req("MKCOL", "/d")
    v.put("/d/f.txt", b"x")
    assert v.req("DELETE", "/d").status == 204
    assert v.propfind("/d", "0").status == 404
    assert v.req("DELETE", "/").status == 403
    assert v.req("DELETE", "/gone").status == 404


# depth: COPY and MOVE


def dest(v, path):
    return {"Destination": f"http://127.0.0.1:{v.server.port}{v.href(path)}"}


def test_move_renames(v):
    v.put("/a.txt", b"payload")
    assert v.req("MOVE", "/a.txt", headers=dest(v, "/b.txt")).status == 201
    assert v.get("/b.txt").body == b"payload"
    assert v.get("/a.txt").status == 404


def test_move_onto_a_name_replaces_it(v):
    v.put("/a.txt", b"new")
    v.put("/b.txt", b"old")
    assert v.req("MOVE", "/a.txt", headers=dest(v, "/b.txt")).status == 204
    assert v.get("/b.txt").body == b"new"
    names = list(responses(v.propfind("/")))
    assert names.count(v.href("/b.txt")) == 1 and v.href("/a.txt") not in names


def test_overwrite_f_onto_a_name_is_412(v):
    v.put("/a.txt", b"a")
    v.put("/b.txt", b"b")
    r = v.req("MOVE", "/a.txt", headers={**dest(v, "/b.txt"), "Overwrite": "F"})
    assert r.status == 412
    assert v.get("/b.txt").body == b"b"


def test_copy_is_deep(v):
    v.req("MKCOL", "/src")
    v.put("/src/f.txt", b"deep")
    assert v.req("COPY", "/src", headers=dest(v, "/dst")).status == 201
    assert v.get("/dst/f.txt").body == b"deep"
    assert v.get("/src/f.txt").body == b"deep"
    r = v.req("COPY", "/src", headers={**dest(v, "/d0"), "Depth": "0"})
    assert r.status == 400


def test_copy_and_move_refusals(v):
    v.put("/a.txt", b"x")
    other = {"Destination": "/dav/OTHER/a.txt"}
    assert v.req("MOVE", "/a.txt", headers=other).status == 502
    away = {"Destination": f"http://elsewhere.example{v.href('/b.txt')}"}
    assert v.req("MOVE", "/a.txt", headers=away).status == 502
    assert v.req("MOVE", "/a.txt").status == 400
    assert v.req("MOVE", "/a.txt", headers=dest(v, "/a.txt")).status == 403
    assert v.req("MOVE", "/a.txt", headers=dest(v, "/")).status == 403
    assert v.req("MOVE", "/", headers=dest(v, "/x")).status == 403
    assert v.req("COPY", "/a.txt", headers=dest(v, "/no/b.txt")).status == 409


def test_a_destination_path_is_enough(v):
    v.put("/a.txt", b"x")
    r = v.req("MOVE", "/a.txt", headers={"Destination": v.href("/c.txt")})
    assert r.status == 201
    assert v.get("/c.txt").body == b"x"


# depth: PROPPATCH

SET_BODY = (
    b'<?xml version="1.0"?><D:propertyupdate xmlns:D="DAV:" xmlns:Z="urn:schemas-'
    b'microsoft-com:"><D:set><D:prop><Z:Win32FileAttributes>00000020'
    b"</Z:Win32FileAttributes></D:prop></D:set></D:propertyupdate>"
)


def test_proppatch_stores_a_dead_property(v):
    v.put("/a.txt", b"x")
    r = v.req("PROPPATCH", "/a.txt", SET_BODY)
    assert r.status == 207
    entry = responses(r)[v.href("/a.txt")]
    assert "200" in entry.find(f"{D}propstat").find(f"{D}status").text
    body = (
        b'<?xml version="1.0"?><D:propfind xmlns:D="DAV:" xmlns:Z="urn:schemas-'
        b'microsoft-com:"><D:prop><Z:Win32FileAttributes/></D:prop></D:propfind>'
    )
    got = responses(v.propfind("/a.txt", "0", body))[v.href("/a.txt")]
    assert got.find(f"{D}propstat").find(f"{D}prop")[0].text == "00000020"
    # allprop shows it too, and a remove takes it away
    win32 = ".//{urn:schemas-microsoft-com:}Win32FileAttributes"
    assert ET.fromstring(v.propfind("/a.txt", "0").body).find(win32) is not None
    remove = SET_BODY.replace(b"D:set>", b"D:remove>")
    assert v.req("PROPPATCH", "/a.txt", remove).status == 207
    assert ET.fromstring(v.propfind("/a.txt", "0").body).find(win32) is None


@pytest.mark.parametrize("ns", ['urn:z"/><pwn', "urn:amp&x"])
def test_a_hostile_namespace_cannot_break_the_listing(v, ns):
    v.put("/a.txt", b"x")
    quoted = ns.replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;")
    body = (
        f'<?xml version="1.0"?><D:propertyupdate xmlns:D="DAV:" xmlns:E="{quoted}">'
        "<D:set><D:prop><E:p>v</E:p></D:prop></D:set></D:propertyupdate>"
    ).encode()
    assert v.req("PROPPATCH", "/a.txt", body).status == 207
    r = v.propfind("/a.txt", "0")
    assert r.status == 207
    stored = ET.fromstring(r.body).find(f".//{{{ns}}}p")
    assert stored is not None and stored.text == "v"


def test_a_dead_value_with_markup_round_trips(v):
    v.put("/a.txt", b"x")
    body = (
        '<?xml version="1.0"?><D:propertyupdate xmlns:D="DAV:" xmlns:E="urn:t">'
        "<D:set><D:prop><E:p>&lt;b&gt;&amp;&quot;café&quot;&lt;/b&gt;</E:p>"
        "</D:prop></D:set></D:propertyupdate>"
    ).encode()
    assert v.req("PROPPATCH", "/a.txt", body).status == 207
    root = ET.fromstring(v.propfind("/a.txt", "0").body)
    assert root.find(".//{urn:t}p").text == '<b>&"café"</b>'


def test_proppatch_on_a_live_property_is_403_and_changes_nothing(v):
    v.put("/a.txt", b"x")
    body = (
        b'<?xml version="1.0"?><D:propertyupdate xmlns:D="DAV:" xmlns:Z="u:">'
        b"<D:set><D:prop><D:getetag>forged</D:getetag><Z:mine>v</Z:mine>"
        b"</D:prop></D:set></D:propertyupdate>"
    )
    r = v.req("PROPPATCH", "/a.txt", body)
    assert r.status == 207
    statuses = [
        ps.find(f"{D}status").text
        for ps in responses(r)[v.href("/a.txt")].findall(f"{D}propstat")
    ]
    assert statuses == [
        "HTTP/1.1 403 Forbidden",
        "HTTP/1.1 424 Failed Dependency",
    ]
    assert ET.fromstring(v.propfind("/a.txt", "0").body).find(".//{u:}mine") is None


def test_proppatch_needs_a_propertyupdate(v):
    v.put("/a.txt", b"x")
    assert v.req("PROPPATCH", "/a.txt").status == 400
    assert v.req("PROPPATCH", "/a.txt", b'<D:x xmlns:D="DAV:"/>').status == 400


# depth: paths and addressing


def test_dot_dot_cannot_climb_out(v):
    v.put("/secret.txt", b"s")
    v.req("MKCOL", "/d")
    r = v.get("/d/../secret.txt")
    assert (r.status, r.body) == (200, b"s")


def test_a_percent_in_a_name_is_decoded_once(v):
    v.put("/a%2520b.txt", b"literal-percent")
    v.put("/a%20b.txt", b"real-space")
    assert v.get("/a%2520b.txt").body == b"literal-percent"
    assert v.get("/a%20b.txt").body == b"real-space"
    hrefs = set(responses(v.propfind("/")))
    assert {v.href("/a%2520b.txt"), v.href("/a%20b.txt")} <= hrefs
    v.put("/src.txt", b"x")
    assert v.req("MOVE", "/src.txt", headers=dest(v, "/c%2520d.txt")).status == 201
    assert v.get("/c%2520d.txt").body == b"x"


def test_a_trailing_slash_on_a_file_still_resolves(v):
    v.put("/a.txt", b"x")
    assert v.propfind("/a.txt/", "0").status == 207


def test_a_volume_by_id_or_by_name(v, dav_server):
    assert v.propfind("", "0").status == 207
    by_name = v.client.request("PROPFIND", f"/dav/{v.name}", headers={"Depth": "0"})
    assert by_name.status == 207
    assert v.client.request("PROPFIND", "/dav/nosuch/").status == 404


def test_an_ambiguous_name_is_refused_with_the_ids(dav_server):
    name = f"shared-{uuid.uuid4().hex[:6]}"
    (a,) = served(dav_server, name)
    (b,) = served(dav_server, name)
    r = a.client.request("PROPFIND", f"/dav/{name}", headers={"Depth": "0"})
    assert r.status == 409
    assert a.id.encode() in r.body and b.id.encode() in r.body


# depth: conditional requests


def test_a_file_etag_is_strong_and_a_collection_etag_is_weak(v):
    v.put("/a.txt", b"x")
    assert not v.etag().startswith("W/")
    v.req("MKCOL", "/sub")
    coll = prop(responses(v.propfind("/sub/", "0"))[v.href("/sub/")], "getetag")
    assert coll.text.startswith('W/"')


def test_every_write_has_its_own_etag(v):
    v.put("/a.txt", b"seed")
    tags = []
    for i in range(6):
        v.put("/a.txt", f"body-{i}".encode())
        tags.append(v.etag())
    assert len(set(tags)) == len(tags)


def test_if_none_match(v):
    v.put("/a.txt", b"hello")
    tag = v.etag()
    r = v.get("/a.txt", **{"If-None-Match": tag})
    assert (r.status, r.body, r.headers["ETag"]) == (304, b"", tag)
    r = v.get("/a.txt", **{"If-None-Match": '"nope-1"'})
    assert (r.status, r.body) == (200, b"hello")
    assert v.put("/new.txt", b"first", **{"If-None-Match": "*"}).status == 201
    assert v.put("/new.txt", b"second", **{"If-None-Match": "*"}).status == 412
    assert v.get("/new.txt").body == b"first"


def test_if_match_prevents_a_lost_update(v):
    v.put("/a.txt", b"original")
    stale = v.etag()
    v.put("/a.txt", b"someone else's edit")
    assert v.put("/a.txt", b"mine", **{"If-Match": stale}).status == 412
    assert v.get("/a.txt").body == b"someone else's edit"
    assert v.put("/a.txt", b"mine", **{"If-Match": v.etag()}).status == 204
    assert v.put("/ghost.txt", b"x", **{"If-Match": '"any-1"'}).status == 412
    weak = "W/" + v.etag()
    assert v.put("/a.txt", b"y", **{"If-Match": weak}).status == 412
    either = f'"other-1", {v.etag()}'
    assert v.put("/a.txt", b"y", **{"If-Match": either}).status == 204


def test_if_range(v):
    v.put("/a.txt", b"AAAAAAAAAA")
    stale = v.etag()
    v.put("/a.txt", b"BBBBBBBBBBBBBBBBBBBB")
    r = v.get("/a.txt", Range="bytes=5-9", **{"If-Range": stale})
    assert (r.status, r.body) == (200, b"BBBBBBBBBBBBBBBBBBBB")
    r = v.get("/a.txt", Range="bytes=5-9", **{"If-Range": v.etag()})
    assert (r.status, r.body) == (206, b"BBBBB")
    r = v.get("/a.txt", **{"If-Range": '"stale-1"'})
    assert r.status == 200


def test_a_failed_precondition_on_move_leaves_both(v):
    v.put("/src.txt", b"source")
    v.put("/dst.txt", b"destination")
    headers = {**dest(v, "/dst.txt"), "If-Match": '"stale-1"'}
    assert v.req("MOVE", "/src.txt", headers=headers).status == 412
    assert v.get("/dst.txt").body == b"destination"
    assert v.get("/src.txt").body == b"source"


def test_if_match_guards_delete(v):
    v.put("/a.txt", b"x")
    assert v.req("DELETE", "/a.txt", headers={"If-Match": '"stale-1"'}).status == 412
    assert v.get("/a.txt").status == 200
    assert v.req("DELETE", "/a.txt", headers={"If-Match": v.etag()}).status == 204


# depth: locks

LOCKINFO = (
    b'<?xml version="1.0"?><D:lockinfo xmlns:D="DAV:">'
    b"<D:lockscope><D:exclusive/></D:lockscope>"
    b"<D:locktype><D:write/></D:locktype>"
    b"<D:owner><D:href>mailto:me@example.org</D:href></D:owner>"
    b"</D:lockinfo>"
)


def lock(v, path="/f.txt", depth="0", body=LOCKINFO, **headers):
    return v.req("LOCK", path, body, {"Depth": depth, **headers})


def token(r):
    return ET.fromstring(r.body).find(f".//{D}locktoken/{D}href").text


def holding(t):
    return {"If": f"(<{t}>)"}


def test_a_lock_and_what_it_says(v):
    v.put("/f.txt", b"original")
    r = lock(v, Timeout="Second-300")
    assert r.status == 200
    t = token(r)
    assert t.startswith("opaquelocktoken:")
    assert r.headers["Lock-Token"] == f"<{t}>"
    active = ET.fromstring(r.body).find(f".//{D}activelock")
    assert active.find(f"{D}depth").text == "0"
    assert active.find(f"{D}timeout").text == "Second-300"
    assert active.find(f"{D}lockroot/{D}href").text == v.href("/f.txt")
    assert active.find(f"{D}lockscope/{D}exclusive") is not None
    owner = ET.tostring(active.find(f"{D}owner"), encoding="unicode")
    assert "mailto:me@example.org" in owner


def test_a_lock_blocks_writes_without_its_token(v):
    v.put("/f.txt", b"original")
    t = token(lock(v))
    assert v.put("/f.txt", b"stolen").status == 423
    assert v.get("/f.txt").body == b"original"
    assert v.put("/f.txt", b"mine", **holding(t)).status == 204
    assert v.get("/f.txt").body == b"mine"
    patch = (
        b'<?xml version="1.0"?><D:propertyupdate xmlns:D="DAV:">'
        b"<D:set><D:prop><E:p xmlns:E='urn:x'>v</E:p></D:prop>"
        b"</D:set></D:propertyupdate>"
    )
    assert v.req("PROPPATCH", "/f.txt", patch).status == 423
    assert v.req("MOVE", "/f.txt", headers=dest(v, "/moved.txt")).status == 423
    assert v.req("DELETE", "/f.txt").status == 423
    # a write lock is not a read lock
    assert v.get("/f.txt").status == 200
    assert v.propfind("/").status == 207


def test_unlock_is_by_token(v):
    v.put("/f.txt", b"original")
    t = token(lock(v))
    r = v.req("UNLOCK", "/f.txt", headers={"Lock-Token": "<opaquelocktoken:x>"})
    assert r.status == 409
    assert v.req("UNLOCK", "/f.txt").status == 400
    assert v.put("/f.txt", b"blocked").status == 423
    assert v.req("UNLOCK", "/f.txt", headers={"Lock-Token": f"<{t}>"}).status == 204
    assert v.put("/f.txt", b"free").status == 204


def test_a_lock_without_a_body_refreshes(v):
    assert v.req("LOCK", "/").status == 412
    v.put("/f.txt", b"original")
    t = token(lock(v, Timeout="Second-300"))
    r = v.req("LOCK", "/f.txt", headers={**holding(t), "Timeout": "Second-60"})
    assert r.status == 200
    assert token(r) == t
    assert ET.fromstring(r.body).find(f".//{D}timeout").text == "Second-60"


def test_locking_an_unmapped_url_makes_an_empty_file(v):
    assert lock(v, "/brand-new.txt").status == 201
    assert v.req("HEAD", "/brand-new.txt").status == 200
    assert v.get("/brand-new.txt").body == b""
    assert lock(v, "/no/such.txt").status == 409


def test_a_collection_lock_governs_its_subtree(v):
    v.req("MKCOL", "/dir")
    v.put("/dir/child.txt", b"c")
    t = token(lock(v, "/dir", "infinity"))
    assert v.put("/dir/child.txt", b"x").status == 423
    assert v.put("/dir/child.txt", b"x", **holding(t)).status == 204
    assert v.put("/outside.txt", b"x").status == 201


def test_a_lock_below_blocks_deleting_the_collection(v):
    v.req("MKCOL", "/dir")
    v.req("MKCOL", "/dir/sub")
    v.put("/dir/sub/deep.txt", b"d")
    lock(v, "/dir/sub/deep.txt")
    assert v.req("DELETE", "/dir").status == 423
    assert v.get("/dir/sub/deep.txt").status == 200


def test_conflicting_locks_are_refused_both_ways(v):
    v.req("MKCOL", "/dir")
    v.put("/dir/child.txt", b"c")
    lock(v, "/dir/child.txt")
    assert lock(v, "/dir", "infinity").status == 423
    v.req("MKCOL", "/other")
    v.put("/other/child.txt", b"c")
    lock(v, "/other", "infinity")
    assert lock(v, "/other/child.txt").status == 423
    assert lock(v, "/dir/child.txt").status == 423


def test_shared_locks_are_refused(v):
    v.put("/f.txt", b"x")
    body = LOCKINFO.replace(b"<D:exclusive/>", b"<D:shared/>")
    assert lock(v, body=body).status == 409


def test_lockdiscovery_and_supportedlock(v):
    v.put("/f.txt", b"x")
    before = responses(v.propfind("/f.txt", "0"))[v.href("/f.txt")]
    assert prop(before, "lockdiscovery") is not None
    assert list(prop(before, "lockdiscovery")) == []
    entries = prop(before, "supportedlock").findall(f"{D}lockentry")
    assert len(entries) == 1
    assert entries[0].find(f"{D}lockscope/{D}exclusive") is not None
    t = token(lock(v))
    after = responses(v.propfind("/f.txt", "0"))[v.href("/f.txt")]
    found = prop(after, "lockdiscovery")
    assert found.find(f"{D}activelock/{D}locktoken/{D}href").text == t


def test_an_expired_lock_stops_blocking(v):
    v.put("/f.txt", b"original")
    lock(v, Timeout="Second-1")
    assert v.put("/f.txt", b"x").status == 423
    time.sleep(1.3)
    assert v.put("/f.txt", b"x").status == 204


# depth: encrypted volumes


@pytest.fixture
def vault(dav_server):
    (vol,) = served(
        dav_server,
        {"name": f"e-{uuid.uuid4().hex[:6]}", "encrypted": True, "pin": PIN},
    )
    vol.client.delete(f"/volumes/{vol.id}/mount")
    return vol


def test_options_needs_no_pin(vault):
    r = vault.req("OPTIONS")
    assert r.status == 200 and r.headers["DAV"] == "1, 2"


def test_the_pin_is_the_password_and_attaches_the_volume(vault):
    r = vault.propfind("/", "0")
    assert r.status == 401
    assert r.headers["WWW-Authenticate"].startswith("Basic ")
    assert vault.propfind("/", "0", headers=basic("x", "wrong")).status == 401
    pin = basic("anyone", PIN)
    assert vault.propfind("/", "0", headers=pin).status == 207
    assert vault.put("/s.txt", b"secret", **pin).status == 201
    assert vault.get("/s.txt", **pin).body == b"secret"
    row = listed(vault.client, vault.id)
    assert row["mounted"] is True
    # the page's cookie is no credential here
    assert vault.propfind("/", "0").status == 401


# depth: which volumes


def test_a_volume_not_served_is_not_there(dav_server):
    client = dav_server.client()
    name = f"n-{uuid.uuid4().hex[:6]}"
    made = new_drive(client, name, "other")
    a = made["volumes"][0]["id"]
    for method in ("OPTIONS", "PROPFIND", "GET", "PUT", "MKCOL", "DELETE", "LOCK"):
        assert client.request(method, f"/dav/{a}/x", body=b"").status == 404, method
    assert client.request("PROPFIND", f"/dav/{name}/").status == 404
    assert listed(client, a)["webdav"] == {
        "setting": None,
        "on": False,
        "served": False,
        "path": f"/dav/{a}/",
    }
    assert listed(client, a)["mounted"] is False


def test_a_volume_s_setting_wins_over_its_drive_s(dav_server):
    client = dav_server.client()
    made = new_drive(client, "x1", "x2")
    fid = made["id"]
    a, b = (Vol(dav_server, x["id"], x["name"], fid) for x in made["volumes"])

    def put(path, enabled):
        return client.put(path, json_body={"enabled": enabled})

    r = put(f"/volumes/{a.id}/webdav", True)
    assert r.json() == {
        "id": a.id,
        "webdav": {"setting": True, "on": True, "served": True, "path": a.href("/")},
    }
    assert (a.propfind("/", "0").status, b.propfind("/", "0").status) == (207, 404)
    put(f"/filesystems/{fid}/webdav", True)
    put(f"/volumes/{a.id}/webdav", False)
    assert (a.propfind("/", "0").status, b.propfind("/", "0").status) == (404, 207)
    assert put(f"/volumes/{a.id}/webdav", None).json()["webdav"]["on"] is True
    assert a.propfind("/", "0").status == 207
    assert put(f"/filesystems/{fid}/webdav", None).json()["webdav"] == {
        "setting": None,
        "on": False,
    }
    assert a.propfind("/", "0").status == 404


def test_a_name_not_served_is_free(dav_server):
    name = f"backups-{uuid.uuid4().hex[:6]}"
    (mine,) = served(dav_server, name)
    (theirs,) = served(dav_server, name)
    client = mine.client
    assert client.request("PROPFIND", f"/dav/{name}/").status == 409
    client.put(f"/volumes/{theirs.id}/webdav", json_body={"enabled": False})
    assert mine.put("/note.txt", b"kept").status == 201
    r = client.request("GET", f"/dav/{name}/note.txt")
    assert (r.status, r.body) == (200, b"kept")


# depth: sign-in


@pytest.fixture
def signed_in(start_server):
    server = start_server(
        args=("--webdav",),
        env={
            "ALOELITE_ADMIN_USER": ADMIN,
            "ALOELITE_ADMIN_PASSWORD": PASSWORD,
            "ALOELITE_SIGNIN_LOCKOUT_ATTEMPTS": "3",
        },
    )
    admin = server.client()
    r = admin.post("/session", json_body={"username": ADMIN, "password": PASSWORD})
    assert r.status == 200, r
    made = new_drive(admin, "plain")
    admin.put(f"/filesystems/{made['id']}/webdav", json_body={"enabled": True})
    vol = Vol(server, made["volumes"][0]["id"], "plain", made["id"])
    vol.client = server.client()  # not signed in: Basic only
    return vol, admin


def test_with_sign_in_on_a_plain_volume_needs_a_user(signed_in):
    v, _admin = signed_in
    r = v.propfind("/", "0")
    assert r.status == 401 and r.headers["WWW-Authenticate"].startswith("Basic")
    assert v.propfind("/", "0", headers=basic(ADMIN, "wrong")).status == 401
    good = basic(ADMIN, PASSWORD)
    assert v.put("/a.txt", b"hi", **good).status == 201
    assert v.propfind("/", "0", headers=good).status == 207
    assert v.req("OPTIONS").status == 200


def test_webdav_failures_pause_webdav_only(signed_in):
    v, admin = signed_in
    for _ in range(3):
        assert v.propfind("/", "0", headers=basic(ADMIN, "wrong")).status == 401
    r = v.propfind("/", "0", headers=basic(ADMIN, PASSWORD))
    assert r.status == 429 and int(r.headers["Retry-After"]) > 0
    page = v.server.client()
    r = page.post("/session", json_body={"username": ADMIN, "password": PASSWORD})
    assert r.status == 200
    kinds = [e["kind"] for e in admin.get("/events").json()["events"]]
    assert "user.sign_in_paused" in kinds


# depth: a volume mounted on the host


@pytest.fixture
def host(start_server, tmp_path):
    server = start_server(args=("--webdav", "--mount-dir", str(tmp_path / "mnt")))
    mounts = server.client().get("/health/status").json()["mounts"]
    if not mounts["on"]:
        pytest.skip(f"mounts are off on this host: {mounts['missing']}")
    return server


def test_a_volume_mounted_on_the_host_is_not_served(host):
    (v,) = served(host, "2024", name="Family photos")
    assert v.put("/kept.txt", b"kept").status == 201
    r = v.client.post(f"/filesystems/{v.fid}/mount", json_body={})
    assert r.status == 200 and r.json()["volumes"][0]["mounted"], r
    mountpoint = r.json()["volumes"][0]["mountpoint"]
    with open(f"{mountpoint}/kept.txt", "rb") as f:
        assert f.read() == b"kept"
    for method in ("OPTIONS", "PROPFIND", "GET", "PUT"):
        assert v.req(method, "/x", b"").status == 409, method
    assert v.client.request("PROPFIND", "/dav/2024/").status == 409
    row = listed(v.client, v.id)
    assert (row["mounted"], row["mountpoint"]) == (True, mountpoint)
    assert row["webdav"]["served"] is False
    assert v.client.delete(f"/filesystems/{v.fid}/mount").status == 204
    assert v.get("/kept.txt").body == b"kept"
    assert listed(v.client, v.id)["webdav"]["served"] is True
