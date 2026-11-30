# ./conformance/manager/test_s3.py
# License: Apache-2.0
"""S3 (ALOELITE_S3=1 with an access key): a volume's name is a bucket at
the server's root, path-style; SigV4 signatures; the calls a replication
client makes (ListObjects V1, Get, Head, Put, multipart, DeleteObjects);
and GET /s3, which says what is served and what was done.

Driven by botocore over a real socket, so the signing and the parsing are
an SDK's, not this suite's."""

import os
import subprocess
import uuid

import pytest

from .conftest import new_drive
from .server import command

botocore = pytest.importorskip("botocore", reason="botocore drives the S3 tests")

from botocore.config import Config  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402
from botocore.session import get_session  # noqa: E402

KEY = "AKIAALOELITETEST"
SECRET = "s3cr3t-not-the-volume-pin"
S3_ENV = {
    "ALOELITE_S3": "1",
    "ALOELITE_S3_ACCESS_KEY": KEY,
    "ALOELITE_S3_SECRET_KEY": SECRET,
}


def sdk(server, key=KEY, secret=SECRET):
    return get_session().create_client(
        "s3",
        endpoint_url=f"http://127.0.0.1:{server.port}",
        aws_access_key_id=key,
        aws_secret_access_key=secret,
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 1}),
    )


@pytest.fixture(scope="module")
def s3_server(tmp_path_factory):
    from .server import start

    s = start(tmp_path_factory.mktemp("s3-root"), env=S3_ENV)
    yield s
    s.stop()


class Bucket:
    def __init__(self, server, name=None, **spec):
        self.server = server
        self.name = name or f"b-{uuid.uuid4().hex[:10]}"
        made = new_drive(server.client(), {"name": self.name, **spec})
        self.fid = made["id"]
        self.id = made["volumes"][0]["id"]
        self.s3 = sdk(server)

    def put(self, key, body):
        return self.s3.put_object(Bucket=self.name, Key=key, Body=body)

    def get(self, key):
        return self.s3.get_object(Bucket=self.name, Key=key)

    def body(self, key):
        return self.get(key)["Body"].read()

    def keys(self, **kw):
        out = self.s3.list_objects(Bucket=self.name, **kw)
        return [c["Key"] for c in out.get("Contents", [])]

    def status(self):
        return self.server.client().get("/s3").json()["volumes"][self.id]


@pytest.fixture
def b(s3_server):
    return Bucket(s3_server)


def code(e):
    return e.value.response["Error"]["Code"]


# depth: objects


def test_put_then_get(b):
    body = b"the quick brown fox" * 100
    b.put("generations/abc/snapshot", body)
    assert b.body("generations/abc/snapshot") == body


def test_head_reports_the_size(b):
    body = b"sized" * 2469
    b.put("sized", body)
    assert b.s3.head_object(Bucket=b.name, Key="sized")["ContentLength"] == len(body)
    b.put("empty", b"")
    assert b.s3.head_object(Bucket=b.name, Key="empty")["ContentLength"] == 0


def test_an_empty_object(b):
    b.put("empty", b"")
    got = b.get("empty")
    assert got["Body"].read() == b"" and got["ContentLength"] == 0


def test_last_modified_is_now(b):
    from datetime import datetime, timedelta, timezone

    floor = datetime.now(tz=timezone.utc) - timedelta(minutes=5)
    b.put("fresh", b"now")
    stamp = b.get("fresh")["ResponseMetadata"]["HTTPHeaders"]["last-modified"]
    assert stamp.endswith("Z") and len(stamp) == len("2026-01-01T00:00:00.000Z")
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert floor <= parsed <= datetime.now(tz=timezone.utc) + timedelta(minutes=5)


def test_a_deep_key_makes_its_parents(b):
    b.put("a/b/c/d/e.wal.lz4", b"x")
    assert b.body("a/b/c/d/e.wal.lz4") == b"x"


def test_content_type_and_metadata_come_back(b):
    b.s3.put_object(
        Bucket=b.name,
        Key="typed",
        Body=b"{}",
        ContentType="application/json",
        Metadata={"origin": "test"},
    )
    got = b.get("typed")
    assert got["ContentType"] == "application/json"
    assert got["Metadata"] == {"origin": "test"}


def test_missing_key_and_bucket(b):
    with pytest.raises(ClientError) as e:
        b.get("nope")
    assert code(e) == "NoSuchKey"
    with pytest.raises(ClientError) as e:
        b.s3.get_object(Bucket="not-a-volume-" + uuid.uuid4().hex[:6], Key="k")
    assert code(e) == "NoSuchBucket"


def test_overwrite_moves_the_etag(b):
    first = b.put("k", b"one")["ETag"]
    second = b.put("k", b"two")["ETag"]
    assert first != second and first.startswith('"')
    assert b.body("k") == b"two"


def test_a_put_the_drive_has_no_room_for_is_refused_whole(start_server):
    server = start_server(env=S3_ENV, config="policy:\n  max_drive_size: 4M\n")
    bk = Bucket(server)
    bk.put("kept", b"ORIGINAL")
    for key in ("six", "kept"):
        with pytest.raises(ClientError) as e:
            bk.put(key, os.urandom(6 << 20))
        assert code(e) == "QuotaExceeded"
        assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403
    assert bk.body("kept") == b"ORIGINAL"
    with pytest.raises(ClientError) as e:
        bk.get("six")
    assert code(e) == "NoSuchKey"
    bk.put("two", os.urandom(2 << 20))
    assert len(bk.body("two")) == 2 << 20


# depth: listing (V1)


def test_list_is_sorted(b):
    for k in ("b.txt", "a.txt", "c.txt"):
        b.put(k, b"x")
    assert b.keys() == ["a.txt", "b.txt", "c.txt"]


def test_list_with_prefix_and_delimiter(b):
    for g in ("g1", "g2"):
        b.put(f"generations/{g}/snapshot", b"x")
        b.put(f"generations/{g}/wal/0.wal", b"y")
    out = b.s3.list_objects(Bucket=b.name, Prefix="generations/", Delimiter="/")
    assert sorted(p["Prefix"] for p in out["CommonPrefixes"]) == [
        "generations/g1/",
        "generations/g2/",
    ]
    assert out.get("Contents", []) == []
    flat = b.keys(Prefix="generations/")
    assert flat == [
        "generations/g1/snapshot",
        "generations/g1/wal/0.wal",
        "generations/g2/snapshot",
        "generations/g2/wal/0.wal",
    ]


def test_a_prefix_leaves_out_siblings(b):
    b.put("keep/a", b"x")
    b.put("other/b", b"x")
    b.put("keeper", b"x")
    assert b.keys(Prefix="keep/") == ["keep/a"]
    assert b.keys(Prefix="keep") == ["keep/a", "keeper"]


def test_list_pages_with_a_marker(b):
    for i in range(5):
        b.put(f"k{i}", b"x")
    first = b.s3.list_objects(Bucket=b.name, MaxKeys=2)
    assert first["IsTruncated"] is True
    assert [c["Key"] for c in first["Contents"]] == ["k0", "k1"]
    assert b.keys(MaxKeys=2, Marker="k1") == ["k2", "k3"]
    last = b.s3.list_objects(Bucket=b.name, Marker="k3")
    assert [c["Key"] for c in last["Contents"]] == ["k4"]
    assert last["IsTruncated"] is False


def test_an_empty_bucket(b):
    out = b.s3.list_objects(Bucket=b.name)
    assert out.get("Contents", []) == [] and out["IsTruncated"] is False
    assert out["Name"] == b.name


def test_a_listed_object_says_its_size_and_etag(b):
    tag = b.put("one", b"12345")["ETag"]
    (c,) = b.s3.list_objects(Bucket=b.name)["Contents"]
    assert (c["Key"], c["Size"], c["ETag"]) == ("one", 5, tag)
    assert c["StorageClass"] == "STANDARD"


# depth: deleting


def test_delete_objects(b):
    for i in range(3):
        b.put(f"d{i}", b"x")
    out = b.s3.delete_objects(
        Bucket=b.name, Delete={"Objects": [{"Key": f"d{i}"} for i in range(3)]}
    )
    assert sorted(d["Key"] for d in out["Deleted"]) == ["d0", "d1", "d2"]
    assert out.get("Errors", []) == []
    assert b.keys() == []


def test_deleting_an_absent_key_succeeds(b):
    out = b.s3.delete_objects(Bucket=b.name, Delete={"Objects": [{"Key": "ghost"}]})
    assert [d["Key"] for d in out["Deleted"]] == ["ghost"]
    b.put("one", b"x")
    b.s3.delete_object(Bucket=b.name, Key="one")
    b.s3.delete_object(Bucket=b.name, Key="one")
    assert b.keys() == []


def test_quiet_delete_lists_nothing(b):
    b.put("q", b"x")
    out = b.s3.delete_objects(
        Bucket=b.name, Delete={"Objects": [{"Key": "q"}], "Quiet": True}
    )
    assert out.get("Deleted", []) == []
    assert b.keys() == []


# depth: multipart


def test_multipart(b):
    key = "generations/abc/snapshot.lz4"
    upload = b.s3.create_multipart_upload(Bucket=b.name, Key=key)["UploadId"]
    part_a, part_b = b"A" * (1024 * 1024), b"B" * 4096
    tags = []
    for number, chunk in ((1, part_a), (2, part_b)):
        r = b.s3.upload_part(
            Bucket=b.name, Key=key, PartNumber=number, UploadId=upload, Body=chunk
        )
        tags.append({"ETag": r["ETag"], "PartNumber": number})
    done = b.s3.complete_multipart_upload(
        Bucket=b.name, Key=key, UploadId=upload, MultipartUpload={"Parts": tags}
    )
    assert done["Key"] == key and done["Bucket"] == b.name
    assert b.body(key) == part_a + part_b


def test_multipart_refusals(b):
    key = "parts"
    upload = b.s3.create_multipart_upload(Bucket=b.name, Key=key)["UploadId"]
    one = b.s3.upload_part(
        Bucket=b.name, Key=key, PartNumber=1, UploadId=upload, Body=b"1" * 16
    )["ETag"]
    two = b.s3.upload_part(
        Bucket=b.name, Key=key, PartNumber=2, UploadId=upload, Body=b"2" * 16
    )["ETag"]
    for parts, want in [
        (
            [{"ETag": two, "PartNumber": 2}, {"ETag": one, "PartNumber": 1}],
            "InvalidPartOrder",
        ),
        ([{"ETag": one, "PartNumber": 3}], "InvalidPart"),
        ([{"ETag": '"0000"', "PartNumber": 1}], "InvalidPart"),
    ]:
        with pytest.raises(ClientError) as e:
            b.s3.complete_multipart_upload(
                Bucket=b.name,
                Key=key,
                UploadId=upload,
                MultipartUpload={"Parts": parts},
            )
        assert code(e) == want
    with pytest.raises(ClientError) as e:
        b.s3.upload_part(
            Bucket=b.name, Key="other", PartNumber=1, UploadId=upload, Body=b"x"
        )
    assert code(e) == "NoSuchUpload"


def test_an_aborted_upload_leaves_nothing(b):
    upload = b.s3.create_multipart_upload(Bucket=b.name, Key="aborted")["UploadId"]
    b.s3.upload_part(
        Bucket=b.name, Key="aborted", PartNumber=1, UploadId=upload, Body=b"x" * 16
    )
    b.s3.abort_multipart_upload(Bucket=b.name, Key="aborted", UploadId=upload)
    with pytest.raises(ClientError) as e:
        b.get("aborted")
    assert code(e) == "NoSuchKey"
    with pytest.raises(ClientError) as e:
        b.s3.complete_multipart_upload(
            Bucket=b.name,
            Key="k",
            UploadId="does-not-exist",
            MultipartUpload={"Parts": [{"ETag": '"x"', "PartNumber": 1}]},
        )
    assert code(e) == "NoSuchUpload"


# depth: credentials


def test_a_wrong_secret_or_key_is_refused(b, s3_server):
    with pytest.raises(ClientError) as e:
        sdk(s3_server, secret="wrong-secret").list_objects(Bucket=b.name)
    assert code(e) == "SignatureDoesNotMatch"
    assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403
    with pytest.raises(ClientError) as e:
        sdk(s3_server, key="AKIANOBODY").list_objects(Bucket=b.name)
    assert code(e) == "InvalidAccessKeyId"


def test_an_unsigned_request_is_refused(b, s3_server):
    r = s3_server.client(page=False).get(f"/{b.name}")
    assert r.status == 401 and b"<Code>AccessDenied</Code>" in r.body


def test_a_key_scoped_to_other_buckets(start_server):
    server = start_server(env={**S3_ENV, "ALOELITE_S3_BUCKETS": "somewhere-else"})
    bk = Bucket(server)
    with pytest.raises(ClientError) as e:
        bk.keys()
    assert code(e) == "AccessDenied"


def test_s3_is_off_unless_asked_for(client):
    assert client.get("/s3").json() == {"enabled": False}
    assert client.put("/backups/key", body=b"x").status in (404, 405)


def test_s3_without_a_key_does_not_start(tmp_path):
    out = subprocess.run(
        [*command(), "--port", "1", "--root", str(tmp_path)],
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("ALOELITE_")},
            "ALOELITE_S3": "1",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode != 0
    assert "ALOELITE_S3_ACCESS_KEY" in out.stdout + out.stderr


def test_the_manager_s_own_routes_still_answer(s3_server):
    client = s3_server.client()
    assert client.get("/health").status in (200, 503)
    assert client.get("/volumes").status == 200


# depth: GET /s3


def test_status_counts_what_was_done(b, s3_server):
    before = s3_server.client().get("/s3").json()
    assert before["enabled"] is True
    assert before["virtual_host_suffix"] is None
    assert before["max_body_bytes"] == 64 * 1024 * 1024
    assert before["multipart"]["limit_bytes"] == 16 * before["max_body_bytes"]
    assert before["volumes"][b.id] == {
        "bucket": b.name,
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
    b.put("gen/0001.wal", b"x" * 1000)
    b.body("gen/0001.wal")
    with pytest.raises(ClientError):
        b.get("gen/absent")
    after = b.status()
    assert (after["requests"], after["writes"], after["bytes_in"]) == (3, 1, 1000)
    assert (after["reads"], after["bytes_out"], after["errors"]) == (1, 1000, 1)
    assert before["since"] <= after["last_write"] <= after["last_read"]
    assert after["last_error"]["code"] == "NoSuchKey"
    assert after["last_error"]["at"] >= after["last_read"]


def test_status_counts_a_multipart_upload_once_complete(b, s3_server):
    upload = b.s3.create_multipart_upload(Bucket=b.name, Key="snap")["UploadId"]
    part = b.s3.upload_part(
        Bucket=b.name, Key="snap", UploadId=upload, PartNumber=1, Body=b"p" * 4096
    )
    held = s3_server.client().get("/s3").json()
    assert held["multipart"]["uploads"] >= 1
    assert held["multipart"]["staged_bytes"] >= 4096
    assert held["volumes"][b.id]["writes"] == 0
    b.s3.complete_multipart_upload(
        Bucket=b.name,
        Key="snap",
        UploadId=upload,
        MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]},
    )
    row = b.status()
    assert (row["writes"], row["bytes_in"]) == (1, 4096)


def test_a_refused_signature_counts_against_the_volume_it_named(b, s3_server):
    unresolved = s3_server.client().get("/s3").json()["unresolved"]["errors"]
    bad = sdk(s3_server, secret="wrong-secret")
    with pytest.raises(ClientError):
        bad.list_objects(Bucket=b.name)
    with pytest.raises(ClientError):
        bad.list_objects(Bucket="no-such-volume-" + uuid.uuid4().hex[:6])
    status = s3_server.client().get("/s3").json()
    row = status["volumes"][b.id]
    assert (row["requests"], row["errors"]) == (1, 1)
    assert row["last_error"]["code"] == "SignatureDoesNotMatch"
    assert status["unresolved"]["errors"] == unresolved + 1


def test_status_says_why_a_volume_is_not_served(start_server):
    tag = uuid.uuid4().hex[:6]
    server = start_server(
        env={
            **S3_ENV,
            "ALOELITE_S3_BUCKETS": f"twin-{tag},volumes,sealed-{tag}",
        }
    )
    client = server.client()
    first = Bucket(server, f"twin-{tag}")
    second = Bucket(server, f"twin-{tag}")
    reserved = Bucket(server, "volumes")
    other = Bucket(server, f"elsewhere-{tag}")
    sealed = Bucket(server, f"sealed-{tag}", encrypted=True, pin="s3cret")
    client.delete(f"/volumes/{sealed.id}/mount")
    volumes = client.get("/s3").json()["volumes"]
    assert {v: volumes[v]["reason"] for v in volumes} == {
        first.id: None,
        second.id: "shadowed",
        reserved.id: "reserved",
        other.id: "scope",
        sealed.id: "locked",
    }
    assert volumes[second.id]["bucket"] == f"twin-{tag}"
    with pytest.raises(ClientError) as e:
        sealed.keys()
    assert code(e) == "AccessDenied"


def test_status_needs_a_sign_in_where_sign_in_is_on(start_server):
    server = start_server(
        env={
            **S3_ENV,
            "ALOELITE_ADMIN_USER": "root",
            "ALOELITE_ADMIN_PASSWORD": "pw pw pw pw",
        }
    )
    r = server.client().get("/s3")
    assert (r.status, r.json()) == (401, {"error": "sign in required"})


@pytest.fixture
def host(start_server, tmp_path):
    server = start_server(env=S3_ENV, args=("--mount-dir", str(tmp_path / "mnt")))
    mounts = server.client().get("/health/status").json()["mounts"]
    if not mounts["on"]:
        pytest.skip(f"mounts are off on this host: {mounts['missing']}")
    return server


def test_a_volume_mounted_on_the_host_is_not_served(host):
    bk = Bucket(host)
    bk.put("kept", b"kept")
    client = host.client()
    r = client.post(f"/filesystems/{bk.fid}/mount", json_body={})
    assert r.status == 200 and r.json()["volumes"][0]["mounted"], r
    mountpoint = r.json()["volumes"][0]["mountpoint"]
    with pytest.raises(ClientError) as e:
        bk.put("a", b"x")
    assert code(e) == "InvalidBucketState"
    assert e.value.response["ResponseMetadata"]["HTTPStatusCode"] == 409
    row = next(v for v in client.get("/volumes").json() if v["id"] == bk.id)
    assert (row["mounted"], row["mountpoint"]) == (True, mountpoint)
    status = bk.status()
    assert (status["served"], status["reason"]) == (False, "host_mount")
    assert status["last_error"]["code"] == "InvalidBucketState"
    assert client.delete(f"/filesystems/{bk.fid}/mount").status == 204
    assert bk.body("kept") == b"kept"
