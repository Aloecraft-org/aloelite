# ./manager/test_s3.py
# License: Apache-2.0 (disclaimer at bottom of file)
"""
S3 frontend tests, driven by a REAL SDK client over a REAL socket.

The point of this frontend is that an SDK talks to it, so the tests use
botocore rather than hand-built requests: botocore signs, chunks, retries and
parses exactly as it does against AWS, which is the only thing that proves
compatibility. A hand-rolled request signed by our own sigv4 module would be
testing the verifier against itself.

A live server on an ephemeral port rather than werkzeug's test client, because
the test client bypasses the WSGI server and botocore has no way to speak to
it. The engine, the store and the registry are all real; only the supervisor
is absent, as in test_dav.py.
"""

from __future__ import annotations

import hashlib
import threading

import pytest

from manager.api import create_app
from manager.engine.direct import FRONTEND_DIRECT, DirectSessionRegistry
from manager.engine.store import JsonVolumeStore, VolumeRecord
from manager.sigv4 import Credentials

botocore = pytest.importorskip("botocore", reason="botocore drives the S3 tests")

from botocore.config import Config  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402
from botocore.session import get_session  # noqa: E402

KEY = "AKIAALOELITETEST"
SECRET = "s3cr3t-not-the-volume-pin"
BUCKET = "backups"


def _record(vid="v1", name=BUCKET, encrypted=False) -> VolumeRecord:
    return VolumeRecord(
        id=vid,
        name=name,
        fs_id=f"fs-{vid}",
        encrypted=encrypted,
        created_at=0.0,
        mounted=True,
        mountpoint=None,
        frontend=FRONTEND_DIRECT,
    )


# The host's limit on a drive's size (policy.max_drive_size) for the s3
# fixture, in bytes; a test sets it with @pytest.mark.parametrize("s3",
# [limit], indirect=True). Without that there is none.
@pytest.fixture
def s3(tmp_path, request):
    """A live manager with S3 enabled, plus a botocore client pointed at it."""
    from werkzeug.serving import make_server

    from manager.config import Config as HostConfig

    limit = getattr(request, "param", 0)
    store = JsonVolumeStore(str(tmp_path / "store.json"))
    registry = DirectSessionRegistry()
    registry.drive_limit = lambda: limit  # as create_app sets it, below
    rec = _record()
    registry.unlock(rec, None, str(tmp_path / "vol.sqlite"))  # creates the volume
    store.put(rec)

    app = create_app(
        store,
        supervisor=None,
        registry=registry,
        auth_mode="off",
        s3=True,
        s3_credentials={KEY: Credentials(SECRET)},
        config=HostConfig({"policy.max_drive_size": limit}),
    )
    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    client = get_session().create_client(
        "s3",
        endpoint_url=f"http://127.0.0.1:{port}",
        aws_access_key_id=KEY,
        aws_secret_access_key=SECRET,
        region_name="us-east-1",
        # Path style, because that is what a deployment must configure
        # litestream for; see the addressing note in manager/s3.py.
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}),
    )
    try:
        yield client
    finally:
        server.shutdown()
        thread.join(timeout=5)
        registry.lock(rec)
        store.close()


# -- objects ---------------------------------------------------------------


@pytest.mark.parametrize("s3", [4 << 20], indirect=True)
def test_a_put_the_drive_has_no_room_for_is_refused_whole(s3):
    """S3 has no code for a full store. The answer is a 4xx, so that a client
    does not retry what cannot succeed until something is removed, and the
    key is as it was: its previous object, or none. What the PUT had stored
    before it failed is given back, so a PUT that fits is taken."""
    import os

    s3.put_object(Bucket=BUCKET, Key="kept", Body=b"ORIGINAL")
    for key in ("six", "kept"):
        with pytest.raises(ClientError) as e:
            s3.put_object(Bucket=BUCKET, Key=key, Body=os.urandom(6 << 20))
        assert e.value.response["Error"]["Code"] == "QuotaExceeded"
        assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403
    listed = s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])
    assert [o["Key"] for o in listed] == ["kept"]
    assert s3.get_object(Bucket=BUCKET, Key="kept")["Body"].read() == b"ORIGINAL"
    s3.put_object(Bucket=BUCKET, Key="two", Body=os.urandom(2 << 20))
    assert len(s3.get_object(Bucket=BUCKET, Key="two")["Body"].read()) == 2 << 20


def test_head_reports_the_size_a_get_would_send(s3):
    """Werkzeug recomputes Content-Length from a HEAD's empty body, so the
    frontend has to restamp it. Left alone, every HeadObject answered 0 and
    a client that checks an upload by its size saw an empty object."""
    body = b"sized" * 2469
    s3.put_object(Bucket=BUCKET, Key="sized", Body=body)
    assert s3.head_object(Bucket=BUCKET, Key="sized")["ContentLength"] == len(body)
    s3.put_object(Bucket=BUCKET, Key="empty", Body=b"")
    assert s3.head_object(Bucket=BUCKET, Key="empty")["ContentLength"] == 0


def test_put_then_get_roundtrips(s3):
    body = b"the quick brown fox" * 100
    s3.put_object(Bucket=BUCKET, Key="generations/abc/snapshot", Body=body)
    got = s3.get_object(Bucket=BUCKET, Key="generations/abc/snapshot")
    assert got["Body"].read() == body


def test_last_modified_is_plausible_not_merely_well_formed(s3):
    """The third outing for one bug, so it gets the guard the others have.

    Era 2 moved timestamps from milliseconds to nanoseconds. Every frontend
    written before that change renders Last-Modified by dividing to seconds,
    and every one of them has divided by the wrong constant: operations.py
    (_now_ms), dav.py (_rfc1123/_iso8601), and now s3.py. The failure is loud
    here only because datetime overflows at year 56 million — divide too hard
    instead of too little and the answer is 1970-01-01, which is well-formed,
    parses cleanly, and passes every assertion that checks shape.

    So assert the VALUE. A unit error is never subtle in magnitude.
    """
    from datetime import datetime, timedelta, timezone

    floor = datetime.now(tz=timezone.utc) - timedelta(minutes=5)
    s3.put_object(Bucket=BUCKET, Key="fresh", Body=b"now")
    got = s3.get_object(Bucket=BUCKET, Key="fresh")

    stamp = got["ResponseMetadata"]["HTTPHeaders"]["last-modified"]
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    ceiling = datetime.now(tz=timezone.utc) + timedelta(minutes=5)
    assert floor <= parsed <= ceiling, (
        f"Last-Modified is {parsed.isoformat()}, which is not within minutes "
        "of now — the engine timestamp was scaled by the wrong unit"
    )


def test_put_creates_implied_parents(s3):
    """S3 has no directories; a deep key must not need its prefixes created."""
    s3.put_object(Bucket=BUCKET, Key="a/b/c/d/e.wal.lz4", Body=b"x")
    assert s3.get_object(Bucket=BUCKET, Key="a/b/c/d/e.wal.lz4")["Body"].read() == b"x"


def test_zero_length_object(s3):
    s3.put_object(Bucket=BUCKET, Key="empty", Body=b"")
    got = s3.get_object(Bucket=BUCKET, Key="empty")
    assert got["Body"].read() == b""
    assert got["ContentLength"] == 0


def test_get_missing_key_is_nosuchkey(s3):
    with pytest.raises(ClientError) as e:
        s3.get_object(Bucket=BUCKET, Key="nope")
    assert e.value.response["Error"]["Code"] == "NoSuchKey"


def test_unknown_bucket_is_nosuchbucket(s3):
    with pytest.raises(ClientError) as e:
        s3.get_object(Bucket="not-a-volume", Key="k")
    assert e.value.response["Error"]["Code"] == "NoSuchBucket"


def test_overwrite_replaces_and_moves_the_etag(s3):
    first = s3.put_object(Bucket=BUCKET, Key="k", Body=b"one")["ETag"]
    second = s3.put_object(Bucket=BUCKET, Key="k", Body=b"two")["ETag"]
    assert first != second, "the etag must track the committed version"
    assert s3.get_object(Bucket=BUCKET, Key="k")["Body"].read() == b"two"


# -- listing (V1, which is what litestream calls) ---------------------------


def test_list_objects_v1_returns_keys_sorted(s3):
    for k in ("b.txt", "a.txt", "c.txt"):
        s3.put_object(Bucket=BUCKET, Key=k, Body=b"x")
    out = s3.list_objects(Bucket=BUCKET)
    assert [c["Key"] for c in out["Contents"]] == ["a.txt", "b.txt", "c.txt"]


def test_list_with_prefix_and_delimiter_gives_common_prefixes(s3):
    """How litestream enumerates generations: prefix + delimiter, reading
    CommonPrefixes rather than keys."""
    for g in ("g1", "g2"):
        s3.put_object(Bucket=BUCKET, Key=f"generations/{g}/snapshot", Body=b"x")
        s3.put_object(Bucket=BUCKET, Key=f"generations/{g}/wal/0.wal", Body=b"y")
    out = s3.list_objects(Bucket=BUCKET, Prefix="generations/", Delimiter="/")
    assert sorted(p["Prefix"] for p in out["CommonPrefixes"]) == [
        "generations/g1/",
        "generations/g2/",
    ]


def test_list_without_delimiter_is_flat_and_recursive(s3):
    for g in ("g1", "g2"):
        s3.put_object(Bucket=BUCKET, Key=f"generations/{g}/wal/0.wal", Body=b"y")
    out = s3.list_objects(Bucket=BUCKET, Prefix="generations/")
    assert sorted(c["Key"] for c in out["Contents"]) == [
        "generations/g1/wal/0.wal",
        "generations/g2/wal/0.wal",
    ]


def test_list_prefix_excludes_siblings(s3):
    s3.put_object(Bucket=BUCKET, Key="keep/a", Body=b"x")
    s3.put_object(Bucket=BUCKET, Key="other/b", Body=b"x")
    out = s3.list_objects(Bucket=BUCKET, Prefix="keep/")
    assert [c["Key"] for c in out["Contents"]] == ["keep/a"]


def test_list_paginates_with_marker(s3):
    for i in range(5):
        s3.put_object(Bucket=BUCKET, Key=f"k{i}", Body=b"x")
    first = s3.list_objects(Bucket=BUCKET, MaxKeys=2)
    assert first["IsTruncated"] is True
    assert [c["Key"] for c in first["Contents"]] == ["k0", "k1"]
    second = s3.list_objects(Bucket=BUCKET, MaxKeys=2, Marker="k1")
    assert [c["Key"] for c in second["Contents"]] == ["k2", "k3"]


def test_list_of_empty_bucket_has_no_contents(s3):
    out = s3.list_objects(Bucket=BUCKET)
    assert out.get("Contents", []) == []
    assert out["IsTruncated"] is False


# -- deletion (batch is litestream's only delete path) ----------------------


def test_delete_objects_batch(s3):
    for i in range(3):
        s3.put_object(Bucket=BUCKET, Key=f"d{i}", Body=b"x")
    out = s3.delete_objects(
        Bucket=BUCKET, Delete={"Objects": [{"Key": f"d{i}"} for i in range(3)]}
    )
    assert sorted(d["Key"] for d in out["Deleted"]) == ["d0", "d1", "d2"]
    assert out.get("Errors", []) == []
    assert s3.list_objects(Bucket=BUCKET).get("Contents", []) == []


def test_delete_of_absent_key_reports_success(s3):
    """S3 treats deleting a missing key as success. Litestream sweeps
    generations it may only have partly written, so a 404 here would fail a
    retry that ought to be a no-op."""
    out = s3.delete_objects(Bucket=BUCKET, Delete={"Objects": [{"Key": "ghost"}]})
    assert [d["Key"] for d in out["Deleted"]] == ["ghost"]
    assert out.get("Errors", []) == []


# -- multipart (required: s3manager sends snapshots this way) ---------------


def test_multipart_roundtrip(s3):
    key = "generations/abc/snapshot.lz4"
    up = s3.create_multipart_upload(Bucket=BUCKET, Key=key)
    upload_id = up["UploadId"]
    part_a, part_b = b"A" * (1024 * 1024), b"B" * 4096
    tags = []
    for number, chunk in ((1, part_a), (2, part_b)):
        r = s3.upload_part(
            Bucket=BUCKET, Key=key, PartNumber=number, UploadId=upload_id, Body=chunk
        )
        tags.append({"ETag": r["ETag"], "PartNumber": number})
    s3.complete_multipart_upload(
        Bucket=BUCKET, Key=key, UploadId=upload_id, MultipartUpload={"Parts": tags}
    )
    got = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
    assert got == part_a + part_b
    assert (
        hashlib.sha256(got).hexdigest() == hashlib.sha256(part_a + part_b).hexdigest()
    )


def test_multipart_abort_leaves_no_object(s3):
    key = "aborted"
    up = s3.create_multipart_upload(Bucket=BUCKET, Key=key)
    s3.upload_part(
        Bucket=BUCKET, Key=key, PartNumber=1, UploadId=up["UploadId"], Body=b"x" * 16
    )
    s3.abort_multipart_upload(Bucket=BUCKET, Key=key, UploadId=up["UploadId"])
    with pytest.raises(ClientError) as e:
        s3.get_object(Bucket=BUCKET, Key=key)
    assert e.value.response["Error"]["Code"] == "NoSuchKey"


def test_complete_with_unknown_upload_id_is_refused(s3):
    with pytest.raises(ClientError) as e:
        s3.complete_multipart_upload(
            Bucket=BUCKET,
            Key="k",
            UploadId="does-not-exist",
            MultipartUpload={"Parts": [{"ETag": '"x"', "PartNumber": 1}]},
        )
    assert e.value.response["Error"]["Code"] == "NoSuchUpload"


# -- authentication ---------------------------------------------------------


def test_wrong_secret_is_rejected(tmp_path, s3):
    bad = get_session().create_client(
        "s3",
        endpoint_url=s3.meta.endpoint_url,
        aws_access_key_id=KEY,
        aws_secret_access_key="wrong-secret",
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}),
    )
    with pytest.raises(ClientError) as e:
        bad.list_objects(Bucket=BUCKET)
    assert e.value.response["Error"]["Code"] == "SignatureDoesNotMatch"


def test_unknown_access_key_is_rejected(s3):
    bad = get_session().create_client(
        "s3",
        endpoint_url=s3.meta.endpoint_url,
        aws_access_key_id="AKIANOBODY",
        aws_secret_access_key=SECRET,
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}),
    )
    with pytest.raises(ClientError) as e:
        bad.list_objects(Bucket=BUCKET)
    assert e.value.response["Error"]["Code"] == "InvalidAccessKeyId"


def test_credentials_can_be_scoped_to_buckets(tmp_path):
    """A key scoped to other buckets must not reach this one, so one endpoint
    can serve several jobs without each holding the others' data."""
    from werkzeug.serving import make_server

    store = JsonVolumeStore(str(tmp_path / "s.json"))
    registry = DirectSessionRegistry()
    rec = _record()
    registry.unlock(rec, None, str(tmp_path / "v.sqlite"))
    store.put(rec)
    app = create_app(
        store,
        supervisor=None,
        registry=registry,
        auth_mode="off",
        s3=True,
        s3_credentials={KEY: Credentials(SECRET, buckets={"somewhere-else"})},
    )
    server = make_server("127.0.0.1", 0, app, threaded=True)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        c = get_session().create_client(
            "s3",
            endpoint_url=f"http://127.0.0.1:{server.server_port}",
            aws_access_key_id=KEY,
            aws_secret_access_key=SECRET,
            region_name="us-east-1",
            config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}),
        )
        with pytest.raises(ClientError) as e:
            c.list_objects(Bucket=BUCKET)
        assert e.value.response["Error"]["Code"] == "AccessDenied"
    finally:
        server.shutdown()
        t.join(timeout=5)
        registry.lock(rec)
        store.close()


def test_s3_is_off_unless_asked_for(tmp_path):
    store = JsonVolumeStore(str(tmp_path / "s.json"))
    registry = DirectSessionRegistry()
    app = create_app(store, supervisor=None, registry=registry, auth_mode="off")
    try:
        assert app.config["S3"] is False
        # No S3 surface at all: the bucket route simply is not registered.
        assert not any(r.endpoint.startswith("s3.") for r in app.url_map.iter_rules())
    finally:
        store.close()


def test_enabled_without_credentials_refuses_to_start(tmp_path):
    """An S3 surface that authenticates nobody is worse than none."""
    store = JsonVolumeStore(str(tmp_path / "s.json"))
    try:
        with pytest.raises(RuntimeError, match="no credentials"):
            create_app(
                store,
                supervisor=None,
                registry=DirectSessionRegistry(),
                auth_mode="off",
                s3=True,
                s3_credentials={},
            )
    finally:
        store.close()


# -- status (GET /s3) ---------------------------------------------------------


def _status(client) -> dict:
    import json
    import urllib.request

    with urllib.request.urlopen(client.meta.endpoint_url + "/s3") as r:
        return json.load(r)


def test_status_counts_what_was_done_for_a_volume(s3):
    """What the page shows as replication status: the last write, and how
    much went each way, since the drive manager started."""
    before = _status(s3)
    assert before["enabled"] is True
    assert before["virtual_host_suffix"] is None  # path-style only
    assert before["multipart"] == {
        "limit_bytes": 16 * before["max_body_bytes"],
        "uploads": 0,
        "staged_bytes": 0,
    }
    assert before["volumes"]["v1"] == {
        "bucket": BUCKET,
        "served": True,
        "reason": None,
        "requests": 0,
        "writes": 0,
        "bytes_in": 0,
        "reads": 0,
        "bytes_out": 0,
        "errors": 0,
        "last_write": None,
        "last_read": None,
        "last_error": None,
    }

    s3.put_object(Bucket=BUCKET, Key="gen/0001.wal", Body=b"x" * 1000)
    s3.get_object(Bucket=BUCKET, Key="gen/0001.wal")["Body"].read()
    with pytest.raises(ClientError):
        s3.get_object(Bucket=BUCKET, Key="gen/absent")

    after = _status(s3)["volumes"]["v1"]
    assert (after["requests"], after["writes"], after["bytes_in"]) == (3, 1, 1000)
    assert (after["reads"], after["bytes_out"], after["errors"]) == (1, 1000, 1)
    assert before["since"] <= after["last_write"] <= after["last_read"]
    assert after["last_error"]["code"] == "NoSuchKey"
    assert after["last_error"]["at"] >= after["last_read"]


def test_status_counts_a_multipart_upload_once_it_is_complete(s3):
    up = s3.create_multipart_upload(Bucket=BUCKET, Key="snap")["UploadId"]
    part = s3.upload_part(
        Bucket=BUCKET, Key="snap", UploadId=up, PartNumber=1, Body=b"p" * 4096
    )

    held = _status(s3)
    assert held["multipart"]["uploads"] == 1
    assert held["multipart"]["staged_bytes"] == 4096
    assert held["volumes"]["v1"]["writes"] == 0

    s3.complete_multipart_upload(
        Bucket=BUCKET,
        Key="snap",
        UploadId=up,
        MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]},
    )

    done = _status(s3)
    assert done["multipart"]["uploads"] == 0
    assert done["volumes"]["v1"]["writes"] == 1
    assert done["volumes"]["v1"]["bytes_in"] == 4096


def test_a_refused_signature_is_counted_against_the_volume_it_named(s3):
    """Setting replication up with the wrong secret shows on the volume."""
    bad = get_session().create_client(
        "s3",
        endpoint_url=s3.meta.endpoint_url,
        aws_access_key_id=KEY,
        aws_secret_access_key="wrong-secret",
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}),
    )
    with pytest.raises(ClientError):
        bad.list_objects(Bucket=BUCKET)
    with pytest.raises(ClientError):
        bad.list_objects(Bucket="no-such-volume")

    status = _status(s3)
    row = status["volumes"]["v1"]
    assert (row["requests"], row["errors"]) == (1, 1)
    assert row["last_error"]["code"] == "SignatureDoesNotMatch"
    # a request that named no volume is counted, and makes no row of its own
    assert status["unresolved"]["errors"] == 1
    assert set(status["volumes"]) == {"v1"}


def _host(tmp_path, records, credentials, unlock=()):
    """An app that serves S3 over `records`; `unlock` names the ones with a
    session. Returns (test client, store, registry)."""
    store = JsonVolumeStore(str(tmp_path / "s.json"))
    registry = DirectSessionRegistry()
    for rec in records:
        if rec.id in unlock:
            registry.unlock(rec, None, str(tmp_path / f"{rec.id}.sqlite"))
        store.put(rec)
    app = create_app(
        store,
        supervisor=None,
        registry=registry,
        auth_mode="off",
        s3=True,
        s3_credentials=credentials,
    )
    return app.test_client(), store, registry


def test_status_says_why_a_volume_is_not_served(tmp_path):
    """Each reason a request would meet, asked without making one."""
    from manager.engine.direct import FRONTEND_FUSE

    mounted = _record("v-host", "on-the-host")
    mounted.frontend, mounted.mountpoint = FRONTEND_FUSE, "/mnt/aloelite/x"
    locked = _record("v-locked", "sealed", encrypted=True)
    locked.mounted, locked.frontend = False, None
    records = [
        _record("v-first", "backups"),
        _record("v-second", "backups"),  # the same name, in another drive
        _record("v-reserved", "volumes"),
        _record("v-other", "elsewhere"),
        mounted,
        locked,
    ]
    scope = {"backups", "volumes", "on-the-host", "sealed"}
    c, store, registry = _host(
        tmp_path, records, {KEY: Credentials(SECRET, buckets=scope)}
    )
    try:
        volumes = c.get("/s3").json["volumes"]
        assert {vid: v["reason"] for vid, v in volumes.items()} == {
            "v-first": None,
            "v-second": "shadowed",
            "v-reserved": "reserved",
            "v-other": "scope",
            "v-host": "host_mount",
            "v-locked": "locked",
        }
        assert [vid for vid, v in volumes.items() if v["served"]] == ["v-first"]
        assert volumes["v-second"]["bucket"] == "backups"
    finally:
        store.close()


def test_a_host_that_does_not_serve_s3_says_only_that(tmp_path):
    store = JsonVolumeStore(str(tmp_path / "s.json"))
    app = create_app(store, supervisor=None, auth_mode="off")
    try:
        r = app.test_client().get("/s3")
        assert (r.status_code, r.json) == (200, {"enabled": False})
    finally:
        store.close()


def test_status_needs_a_sign_in_where_sign_in_is_on(tmp_path):
    """It is the drive manager's own route, not a bucket: the session rules
    of the API hold, not the frontend's own credentials."""
    from manager.config import Config as HostConfig
    from manager.users import hash_password

    store = JsonVolumeStore(str(tmp_path / "s.json"))
    app = create_app(
        store,
        supervisor=None,
        aloelite_root=str(tmp_path),
        s3=True,
        s3_credentials={KEY: Credentials(SECRET)},
        config=HostConfig(
            {"admin.username": "root", "admin.password_hash": hash_password("pw pw pw")}
        ),
    )
    try:
        r = app.test_client().get("/s3")
        assert (r.status_code, r.json) == (401, {"error": "sign in required"})
    finally:
        store.close()


# -- a volume mounted on the host -------------------------------------------------


def test_a_volume_mounted_on_the_host_is_not_served_and_keeps_its_record(tmp_path):
    """A volume has one frontend. A request for one that is mounted on the
    host opens no session beside the mount and leaves the record that says
    where it is mounted, which an unmount needs."""
    from werkzeug.serving import make_server

    from manager.engine.direct import FRONTEND_FUSE

    rec = _record()
    rec.frontend, rec.mountpoint = FRONTEND_FUSE, "/mnt/aloelite/backups"
    c, store, registry = _host(tmp_path, [rec], {KEY: Credentials(SECRET)})
    server = make_server("127.0.0.1", 0, c.application, threaded=True)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        client = get_session().create_client(
            "s3",
            endpoint_url=f"http://127.0.0.1:{server.server_port}",
            aws_access_key_id=KEY,
            aws_secret_access_key=SECRET,
            region_name="us-east-1",
            config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}),
        )
        with pytest.raises(ClientError) as e:
            client.put_object(Bucket=BUCKET, Key="a", Body=b"x")

        assert e.value.response["Error"]["Code"] == "InvalidBucketState"
        assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == 409
        kept = store.get(rec.id)
        assert (kept.frontend, kept.mountpoint) == (FRONTEND_FUSE, rec.mountpoint)
        assert not registry.is_unlocked(rec.id)
        row = c.get("/s3").json["volumes"][rec.id]
        assert (row["served"], row["reason"]) == (False, "host_mount")
        assert row["last_error"]["code"] == "InvalidBucketState"
    finally:
        server.shutdown()
        t.join(timeout=5)
        store.close()


# -- reserved names ---------------------------------------------------------


def test_manager_routes_are_not_shadowed_by_the_s3_blueprint(s3):
    """The frontend mounts at the root; the manager's own paths must still
    win, and a volume named one of them must say so rather than 404."""
    import urllib.request

    with urllib.request.urlopen(s3.meta.endpoint_url + "/health") as r:
        assert r.status in (200, 503)  # the manager's health endpoint, not S3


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
