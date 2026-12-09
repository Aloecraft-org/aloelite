//! TLS: the port of `manager/tls.py` and of the TLS half of
//! `manager/__main__.py`'s start-up.
//!
//! WebDAV authenticates with HTTP Basic, where the password is a volume's
//! PIN, and sign-in sends a password and then a cookie on every request,
//! so off loopback either one needs TLS (main.rs refuses it otherwise).
//! A self-signed certificate is made once under <root>/tls and reused, so
//! a client that was told to trust it keeps trusting it across restarts;
//! it is made again only when it has expired or does not name the host.
//!
//! Entry points:
//!   resolve(root, host, cert, key, self_signed)   the material to serve
//!                                                  with, printed as Python does
//!   server_config(material)                        a rustls config for it
//!   ensure_self_signed(root, host)                 <root>/tls's pair
//!   fingerprint(der)                               SHA-256, as clients show it
//!   expires(cert)                                  when it stops being valid
//!
//! Configurable values:
//!   MAX_DAYS    a self-signed certificate's life: macOS refuses longer
//!   DIR, CERT_NAME, KEY_NAME   where the self-signed pair lives
//!
//! Fan-out: Material's kinds, "certificate" (--tls-cert/--tls-key) and
//! "self-signed" (--tls-self-signed), as GET /health/status names them.

use std::io::Write as _;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, ServerName};
use sha2::{Digest, Sha256};

pub const MAX_DAYS: i64 = 825;
pub const DIR: &str = "tls";
pub const CERT_NAME: &str = "manager-cert.pem";
pub const KEY_NAME: &str = "manager-key.pem";
pub const KIND_GIVEN: &str = "certificate";
pub const KIND_SELF_SIGNED: &str = "self-signed";

pub struct Material {
    pub cert: PathBuf,
    pub key: PathBuf,
    /// KIND_GIVEN or KIND_SELF_SIGNED
    pub kind: &'static str,
}

/// What to serve HTTPS with, or None for plain HTTP. Prints what it chose,
/// as the Python drive manager does.
pub fn resolve(
    root: &Path,
    host: &str,
    cert: Option<String>,
    key: Option<String>,
    self_signed: bool,
) -> Result<Option<Material>, String> {
    if cert.is_some() || key.is_some() {
        let (Some(cert), Some(key)) = (cert, key) else {
            return Err("--tls-cert and --tls-key must be given together".into());
        };
        for (label, path) in [("certificate", &cert), ("private key", &key)] {
            if !Path::new(path).exists() {
                return Err(format!("TLS {label} not found: {path}"));
            }
        }
        println!("  tls: {cert}");
        return Ok(Some(Material {
            cert: cert.into(),
            key: key.into(),
            kind: KIND_GIVEN,
        }));
    }
    if !self_signed {
        return Ok(None);
    }
    let (cert, key) = ensure_self_signed(root, host)?;
    let der = read_cert(&cert)?;
    println!("  tls: self-signed {}", cert.display());
    println!("  sha256: {}", fingerprint(&der));
    println!(
        "  self-signed: browsers warn, and the Windows WebDAV redirector refuses outright \
         until this certificate is trusted on the client (compare the fingerprint above). \
         See doc/WEBDAV.md."
    );
    Ok(Some(Material {
        cert,
        key,
        kind: KIND_SELF_SIGNED,
    }))
}

/// A rustls server config for the material, speaking HTTP/1.1.
pub fn server_config(m: &Material) -> Result<Arc<rustls::ServerConfig>, String> {
    let certs: Vec<CertificateDer<'static>> = CertificateDer::pem_file_iter(&m.cert)
        .and_then(|it| it.collect::<Result<_, _>>())
        .map_err(|e| format!("{}: {e}", m.cert.display()))?;
    if certs.is_empty() {
        return Err(format!("{}: no certificate in it", m.cert.display()));
    }
    let key =
        PrivateKeyDer::from_pem_file(&m.key).map_err(|e| format!("{}: {e}", m.key.display()))?;
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let mut config = rustls::ServerConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .map_err(|e| e.to_string())?
        .with_no_client_auth()
        .with_single_cert(certs, key)
        .map_err(|e| format!("{} and {}: {e}", m.cert.display(), m.key.display()))?;
    config.alpn_protocols = vec![b"http/1.1".to_vec()];
    Ok(Arc::new(config))
}

/// SHA-256 of the certificate, colon-separated upper-case hex.
pub fn fingerprint(der: &[u8]) -> String {
    Sha256::digest(der)
        .iter()
        .map(|b| format!("{b:02X}"))
        .collect::<Vec<_>>()
        .join(":")
}

/// <root>/tls's certificate and key, made when missing, expired, or not
/// naming `host`.
pub fn ensure_self_signed(root: &Path, host: &str) -> Result<(PathBuf, PathBuf), String> {
    let dir = root.join(DIR);
    make_private_dir(&dir)?;
    let cert_path = dir.join(CERT_NAME);
    let key_path = dir.join(KEY_NAME);
    if cert_path.exists() && key_path.exists() && covers(&cert_path, host) {
        return Ok((cert_path, key_path));
    }
    let (cert_pem, key_pem) =
        generate(host).map_err(|e| format!("a self-signed certificate: {e}"))?;
    // the key is made 0600, never chmod-ed after: it is never readable by others
    write_file(&key_path, key_pem.as_bytes(), 0o600)?;
    write_file(&cert_path, cert_pem.as_bytes(), 0o644)?;
    Ok((cert_path, key_path))
}

// depth: making and checking the self-signed pair

fn generate(host: &str) -> Result<(String, String), rcgen::Error> {
    use rcgen::{
        CertificateParams, DistinguishedName, DnType, ExtendedKeyUsagePurpose, IsCa, KeyPair,
        SanType, SerialNumber,
    };
    let (names, ips) = san_entries(host);
    let mut params = CertificateParams::default();
    let mut dn = DistinguishedName::new();
    dn.push(DnType::CommonName, "aloelite manager");
    dn.push(DnType::OrganizationName, "aloelite (self-signed)");
    params.distinguished_name = dn;
    for n in names {
        params
            .subject_alt_names
            .push(SanType::DnsName(n.try_into()?));
    }
    for ip in ips {
        params.subject_alt_names.push(SanType::IpAddress(ip));
    }
    let now = time::OffsetDateTime::now_utc();
    // backdated: a client whose clock runs behind would refuse it
    params.not_before = now - time::Duration::minutes(5);
    params.not_after = now + time::Duration::days(MAX_DAYS);
    // basicConstraints, critical, cA left at its default: rcgen's
    // ExplicitNoCa writes cA FALSE out, which DER forbids and strict
    // clients (Python's cryptography among them) refuse
    params.is_ca = IsCa::NoCa;
    let mut bc = rcgen::CustomExtension::from_oid_content(&[2, 5, 29, 19], vec![0x30, 0x00]);
    bc.set_criticality(true);
    params.custom_extensions.push(bc);
    params.extended_key_usages = vec![ExtendedKeyUsagePurpose::ServerAuth];
    let mut serial = [0u8; 16];
    getrandom::getrandom(&mut serial).expect("the system's random source");
    serial[0] &= 0x7f;
    params.serial_number = Some(SerialNumber::from_slice(&serial));
    // P-256: quick to make and cheap to handshake on small hosts
    let key = KeyPair::generate_for(&rcgen::PKCS_ECDSA_P256_SHA256)?;
    let cert = params.self_signed(&key)?;
    Ok((cert.pem(), key.serialize_pem()))
}

/// Every name a client might type: the certificate is checked against the
/// name the client used, not the address bound. 0.0.0.0 and :: mean every
/// interface and name nothing, so they are left out.
fn san_entries(host: &str) -> (Vec<String>, Vec<std::net::IpAddr>) {
    let mut names = vec!["localhost".to_owned()];
    let mut ips: Vec<std::net::IpAddr> = vec![
        std::net::Ipv4Addr::LOCALHOST.into(),
        std::net::Ipv6Addr::LOCALHOST.into(),
    ];
    if !host.is_empty() && !["0.0.0.0", "::", "localhost"].contains(&host) {
        match host.parse::<std::net::IpAddr>() {
            Ok(ip) => ips.push(ip),
            Err(_) => names.push(host.to_owned()),
        }
    }
    if let Some(h) = hostname() {
        // the .local form is what mDNS clients use
        let local = (!h.contains('.')).then(|| format!("{h}.local"));
        names.push(h);
        names.extend(local);
    }
    let mut seen = std::collections::HashSet::new();
    names.retain(|n| seen.insert(n.clone()));
    let mut seen = std::collections::HashSet::new();
    ips.retain(|ip| seen.insert(*ip));
    (names, ips)
}

fn hostname() -> Option<String> {
    let mut buf = [0u8; 256];
    // SAFETY: the buffer is valid for its length, and gethostname writes
    // at most that many bytes
    let rc = unsafe { libc::gethostname(buf.as_mut_ptr().cast(), buf.len()) };
    if rc != 0 {
        return None;
    }
    let end = buf.iter().position(|&b| b == 0).unwrap_or(buf.len());
    let h = String::from_utf8_lossy(&buf[..end]).into_owned();
    (!h.is_empty()).then_some(h)
}

/// Whether the certificate is unexpired and names `host` (any host does
/// for 0.0.0.0 and ::).
fn covers(cert_path: &Path, host: &str) -> bool {
    let Ok(der) = read_cert(cert_path) else {
        return false;
    };
    match not_after(&der) {
        Some(t) if t > time::OffsetDateTime::now_utc() => {}
        _ => return false,
    }
    if host.is_empty() || host == "0.0.0.0" || host == "::" {
        return true;
    }
    let Ok(ee) = webpki::EndEntityCert::try_from(&der) else {
        return false;
    };
    let Ok(name) = ServerName::try_from(host) else {
        return false;
    };
    ee.verify_is_valid_for_subject_name(&name).is_ok()
}

fn read_cert(path: &Path) -> Result<CertificateDer<'static>, String> {
    CertificateDer::from_pem_file(path).map_err(|e| format!("{}: {e}", path.display()))
}

/// When the certificate at `path` expires, in Unix seconds: what
/// GET /health/detail reports and warns about.
pub fn expires(path: &Path) -> Option<f64> {
    let der = read_cert(path).ok()?;
    Some(not_after(&der)?.unix_timestamp() as f64)
}

/// The certificate's notAfter: tbsCertificate's fifth field (sixth with
/// the explicit version), a SEQUENCE of two times.
fn not_after(der: &[u8]) -> Option<time::OffsetDateTime> {
    let (_, cert, _) = tlv(der)?;
    let (_, tbs, _) = tlv(cert)?;
    let mut rest = tbs;
    let (tag, _, after) = tlv(rest)?;
    if tag == 0xa0 {
        rest = after; // [0] version
    }
    for _ in 0..3 {
        rest = tlv(rest)?.2; // serial, signature, issuer
    }
    let (_, validity, _) = tlv(rest)?;
    let (_, _, after_before) = tlv(validity)?;
    let (tag, time, _) = tlv(after_before)?;
    parse_time(tag, std::str::from_utf8(time).ok()?)
}

/// One DER element: (tag, contents, what follows).
fn tlv(b: &[u8]) -> Option<(u8, &[u8], &[u8])> {
    let tag = *b.first()?;
    let first = *b.get(1)? as usize;
    let (len, head) = if first < 0x80 {
        (first, 2)
    } else {
        let n = first & 0x7f;
        if n == 0 || n > 4 {
            return None;
        }
        let len = b
            .get(2..2 + n)?
            .iter()
            .fold(0usize, |a, &x| a << 8 | x as usize);
        (len, 2 + n)
    };
    let body = b.get(head..head + len)?;
    Some((tag, body, &b[head + len..]))
}

/// UTCTime (YYMMDDHHMMSSZ) or GeneralizedTime (YYYYMMDDHHMMSSZ).
fn parse_time(tag: u8, s: &str) -> Option<time::OffsetDateTime> {
    let s = s.strip_suffix('Z')?;
    let (year, rest): (i32, &str) = match tag {
        0x17 => {
            let yy: i32 = s.get(..2)?.parse().ok()?;
            (if yy >= 50 { 1900 + yy } else { 2000 + yy }, s.get(2..)?)
        }
        0x18 => (s.get(..4)?.parse().ok()?, s.get(4..)?),
        _ => return None,
    };
    let n = |i: usize| -> Option<u8> { rest.get(i..i + 2)?.parse().ok() };
    let date =
        time::Date::from_calendar_date(year, time::Month::try_from(n(0)?).ok()?, n(2)?).ok()?;
    let t = time::Time::from_hms(n(4)?, n(6)?, n(8)?).ok()?;
    Some(time::PrimitiveDateTime::new(date, t).assume_utc())
}

fn make_private_dir(dir: &Path) -> Result<(), String> {
    let mut b = std::fs::DirBuilder::new();
    b.recursive(true);
    #[cfg(unix)]
    std::os::unix::fs::DirBuilderExt::mode(&mut b, 0o700);
    b.create(dir).map_err(|e| format!("{}: {e}", dir.display()))
}

fn write_file(path: &Path, data: &[u8], mode: u32) -> Result<(), String> {
    let _ = std::fs::remove_file(path);
    let mut o = std::fs::OpenOptions::new();
    o.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut o, mode);
    #[cfg(not(unix))]
    let _ = mode;
    let mut f = o
        .open(path)
        .map_err(|e| format!("{}: {e}", path.display()))?;
    f.write_all(data)
        .map_err(|e| format!("{}: {e}", path.display()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn made_material_covers_its_names_and_is_reused() {
        let dir = std::env::temp_dir().join(format!("aloelite-tls-{}", std::process::id()));
        let (c, _) = ensure_self_signed(&dir, "").unwrap();
        let first = std::fs::read(&c).unwrap();
        assert!(covers(&c, "127.0.0.1") && covers(&c, "localhost") && covers(&c, "::1"));
        assert!(!covers(&c, "192.0.2.7"));
        let der = read_cert(&c).unwrap();
        let left = not_after(&der).unwrap() - time::OffsetDateTime::now_utc();
        assert!(
            left > time::Duration::days(MAX_DAYS - 1) && left <= time::Duration::days(MAX_DAYS)
        );
        ensure_self_signed(&dir, "127.0.0.1").unwrap();
        assert_eq!(std::fs::read(&c).unwrap(), first);
        ensure_self_signed(&dir, "192.0.2.7").unwrap();
        assert!(covers(&c, "192.0.2.7"));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn fingerprint_is_colon_separated_upper_hex() {
        let f = fingerprint(b"");
        assert_eq!(f.len(), 32 * 3 - 1);
        assert!(f.starts_with("E3:B0:C4"));
    }
}
