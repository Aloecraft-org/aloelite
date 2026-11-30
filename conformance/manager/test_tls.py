# ./conformance/manager/test_tls.py
# License: Apache-2.0
"""TLS: --tls-self-signed makes a certificate under <root>/tls and reuses
it, --tls-cert and --tls-key serve one the host already has, and the
refusals when they are given wrong. Each test starts a server of its own,
because TLS is chosen at start, and reaches it over a real handshake."""

import datetime
import hashlib
import http.client
import ipaddress
import json
import os
import socket
import ssl
import subprocess
import time

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from .server import _free_port, command

START_SECONDS = 30


class TlsServer:
    def __init__(self, proc, port, root, log, host):
        self.proc, self.port, self.root, self.log, self.host = (
            proc,
            port,
            root,
            log,
            host,
        )

    def output(self) -> str:
        with open(self.log, encoding="utf-8", errors="replace") as f:
            return f.read()

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)

    def get(self, path, *, cafile, name="localhost"):
        ctx = ssl.create_default_context(cafile=cafile)
        with socket.create_connection((self.host, self.port), timeout=30) as raw:
            with ctx.wrap_socket(raw, server_hostname=name) as tls:
                tls.sendall(
                    f"GET {path} HTTP/1.1\r\nHost: {name}:{self.port}\r\n"
                    "X-Aloelite: 1\r\nConnection: close\r\n\r\n".encode()
                )
                data = b""
                while chunk := tls.recv(65536):
                    data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1])
        if b"transfer-encoding: chunked" in head.lower():
            body = _unchunk(body)
        return status, body

    def peer_der(self) -> bytes:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with socket.create_connection((self.host, self.port), timeout=30) as raw:
            with ctx.wrap_socket(raw, server_hostname="localhost") as tls:
                return tls.getpeercert(binary_form=True)


def _unchunk(body: bytes) -> bytes:
    out = b""
    while body:
        size, _, rest = body.partition(b"\r\n")
        n = int(size.split(b";")[0], 16)
        if n == 0:
            break
        out += rest[:n]
        body = rest[n + 2 :]
    return out


def _env(extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("ALOELITE_")}
    env.update(extra or {})
    return env


def launch(root, *args, host="127.0.0.1", env=None):
    """A server over `root` that answers a TLS handshake."""
    os.makedirs(root, exist_ok=True)
    port = _free_port()
    argv = [*command(), "--host", host, "--port", str(port), "--root", str(root)]
    argv += list(args)
    log = os.path.join(root, f"server-{port}.log")
    with open(log, "wb") as out:
        proc = subprocess.Popen(
            argv, stdout=out, stderr=subprocess.STDOUT, env=_env(env)
        )
    server = TlsServer(
        proc, port, str(root), log, "127.0.0.1" if host == "0.0.0.0" else host
    )
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"the server exited ({proc.returncode}):\n{server.output()}"
            )
        try:
            server.peer_der()
            return server
        except (OSError, ssl.SSLError):
            time.sleep(0.1)
    server.stop()
    raise RuntimeError(
        f"the server did not answer in {START_SECONDS}s:\n{server.output()}"
    )


@pytest.fixture
def servers():
    started = []

    def _launch(*a, **kw):
        s = launch(*a, **kw)
        started.append(s)
        return s

    yield _launch
    for s in started:
        s.stop()


def material(root):
    d = os.path.join(root, "tls")
    return os.path.join(d, "manager-cert.pem"), os.path.join(d, "manager-key.pem")


def load(path):
    with open(path, "rb") as f:
        return x509.load_pem_x509_certificate(f.read())


def sans(cert):
    ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return (
        set(ext.get_values_for_type(x509.DNSName)),
        {str(ip) for ip in ext.get_values_for_type(x509.IPAddress)},
    )


def fingerprint(cert):
    d = hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()
    return ":".join(d[i : i + 2] for i in range(0, len(d), 2)).upper()


def run(root, *args, env=None):
    return subprocess.run(
        [*command(), "--port", "1", "--root", str(root), *args],
        env=_env(env),
        capture_output=True,
        text=True,
        timeout=60,
    )


def make_cert(directory, name="localhost"):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName(name), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    os.makedirs(directory, exist_ok=True)
    cp, kp = os.path.join(directory, "c.pem"), os.path.join(directory, "k.pem")
    with open(cp, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(kp, "wb") as f:
        f.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    return cp, kp, cert


# depth: the tests


def test_self_signed_is_made_under_the_root_and_served(servers, tmp_path):
    s = servers(tmp_path / "r", "--tls-self-signed")
    cert_path, key_path = material(s.root)
    assert os.stat(key_path).st_mode & 0o777 == 0o600
    cert = load(cert_path)
    dns, ips = sans(cert)
    assert "localhost" in dns
    assert {"127.0.0.1", "::1"} <= ips
    assert cert.not_valid_after_utc - cert.not_valid_before_utc <= datetime.timedelta(
        days=825, minutes=5
    )
    assert cert.not_valid_before_utc <= datetime.datetime.now(datetime.timezone.utc)
    assert isinstance(cert.public_key(), ec.EllipticCurvePublicKey)
    bc = cert.extensions.get_extension_for_class(x509.BasicConstraints)
    assert bc.critical and not bc.value.ca
    assert s.peer_der() == cert.public_bytes(serialization.Encoding.DER)
    assert f"sha256: {fingerprint(cert)}" in s.output()
    for name in ("localhost", "127.0.0.1"):
        status, _ = s.get("/health", cafile=cert_path, name=name)
        assert status == 200
    status, body = s.get("/health/status", cafile=cert_path)
    assert json.loads(body)["address"]["tls"] == "self-signed"


def test_an_untrusted_client_refuses_the_self_signed_certificate(servers, tmp_path):
    s = servers(tmp_path / "r", "--tls-self-signed")
    with pytest.raises(ssl.SSLCertVerificationError):
        s.get("/health", cafile=None)


def test_plain_http_is_not_answered_on_a_tls_port(servers, tmp_path):
    s = servers(tmp_path / "r", "--tls-self-signed")
    con = http.client.HTTPConnection("127.0.0.1", s.port, timeout=10)
    try:
        con.request("GET", "/health")
        status = con.getresponse().status
    except (OSError, http.client.HTTPException):
        status = None
    finally:
        con.close()
    assert status != 200


def test_self_signed_material_is_reused_across_restarts(servers, tmp_path):
    root = tmp_path / "r"
    first = servers(root, "--tls-self-signed")
    der = first.peer_der()
    first.stop()
    again = servers(root, "--tls-self-signed")
    assert again.peer_der() == der


def test_self_signed_material_is_made_again_for_a_host_it_does_not_cover(
    servers, tmp_path
):
    root = tmp_path / "r"
    first = servers(root, "--tls-self-signed")
    der = first.peer_der()
    first.stop()
    other = servers(root, "--tls-self-signed", host="127.0.0.2")
    assert other.peer_der() != der
    assert "127.0.0.2" in sans(load(material(other.root)[0]))[1]


def test_the_environment_turns_self_signed_on(servers, tmp_path):
    s = servers(tmp_path / "r", env={"ALOELITE_TLS_SELF_SIGNED": "1"})
    assert os.path.exists(material(s.root)[0])


def test_a_given_certificate_is_served(servers, tmp_path):
    cp, kp, cert = make_cert(tmp_path / "pki")
    s = servers(tmp_path / "r", "--tls-cert", cp, "--tls-key", kp)
    assert s.peer_der() == cert.public_bytes(serialization.Encoding.DER)
    status, body = s.get("/health/status", cafile=cp)
    assert status == 200
    assert json.loads(body)["address"]["tls"] == "certificate"
    assert not os.path.exists(material(s.root)[0])


def test_a_given_certificate_from_the_environment(servers, tmp_path):
    cp, kp, cert = make_cert(tmp_path / "pki")
    s = servers(tmp_path / "r", env={"ALOELITE_TLS_CERT": cp, "ALOELITE_TLS_KEY": kp})
    assert s.peer_der() == cert.public_bytes(serialization.Encoding.DER)


def test_a_certificate_without_its_key_is_refused(tmp_path):
    cp, _, _ = make_cert(tmp_path / "pki")
    out = run(tmp_path / "r", "--tls-cert", cp)
    assert out.returncode == 2
    assert "--tls-cert and --tls-key must be given together" in out.stderr


def test_a_missing_certificate_file_is_refused(tmp_path):
    _, kp, _ = make_cert(tmp_path / "pki")
    gone = str(tmp_path / "nope.pem")
    out = run(tmp_path / "r", "--tls-cert", gone, "--tls-key", kp)
    assert out.returncode == 2
    assert f"TLS certificate not found: {gone}" in out.stderr


def test_tls_lets_webdav_and_sign_in_off_loopback(servers, tmp_path):
    s = servers(
        tmp_path / "r",
        "--webdav",
        "--tls-self-signed",
        host="0.0.0.0",
        env={
            "ALOELITE_ADMIN_USER": "root",
            "ALOELITE_ADMIN_PASSWORD": "correct horse battery",
        },
    )
    status, _ = s.get("/health", cafile=material(s.root)[0])
    assert status == 200
