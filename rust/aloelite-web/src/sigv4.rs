//! AWS Signature Version 4, the verifying side: the port of
//! `manager/sigv4.py`. Parse the Authorization header, build the canonical
//! request from what arrived, sign it again under the secret held for the
//! access key, and compare in constant time.
//!
//! Not implemented, as in the reference: chunked upload signing
//! (STREAMING-AWS4-HMAC-SHA256-PAYLOAD, refused by name) and presigned
//! URLs. UNSIGNED-PAYLOAD is accepted: the signature still covers every
//! signed header, the method and the URI.
//!
//! Entry points:
//!   verify(method, path, query, headers, body_hash, lookup) -> Credentials
//!   Credentials::may_access(bucket)
//!
//! Configurable values:
//!   MAX_SKEW_SECONDS   how far a request's time may be from the server's
//!
//! Fan-out: none.

use std::collections::HashSet;

use axum::http::HeaderMap;
use hmac::{Hmac, KeyInit, Mac};
use percent_encoding::{AsciiSet, NON_ALPHANUMERIC, percent_decode_str, utf8_percent_encode};
use sha2::{Digest, Sha256};

pub const MAX_SKEW_SECONDS: i64 = 15 * 60;
pub const ALGORITHM: &str = "AWS4-HMAC-SHA256";
pub const STREAMING_PAYLOAD: &str = "STREAMING-AWS4-HMAC-SHA256-PAYLOAD";
pub const UNSIGNED_PAYLOAD: &str = "UNSIGNED-PAYLOAD";

/// RFC 3986 unreserved: what SigV4 leaves unencoded.
const UNRESERVED: &AsciiSet = &NON_ALPHANUMERIC
    .remove(b'-')
    .remove(b'_')
    .remove(b'.')
    .remove(b'~');
const UNRESERVED_AND_SLASH: &AsciiSet = &UNRESERVED.remove(b'/');

/// An access key's secret, and the bucket names it may address (None:
/// every one).
#[derive(Clone, Debug)]
pub struct Credentials {
    pub secret: String,
    pub buckets: Option<HashSet<String>>,
}

impl Credentials {
    pub fn may_access(&self, bucket: &str) -> bool {
        self.buckets.as_ref().is_none_or(|b| b.contains(bucket))
    }
}

/// A refused request: the S3 code, a sentence, the status.
#[derive(Debug)]
pub struct SigError {
    pub code: &'static str,
    pub message: String,
    pub status: u16,
}

fn refuse(code: &'static str, message: impl Into<String>, status: u16) -> SigError {
    SigError {
        code,
        message: message.into(),
        status,
    }
}

pub fn sha256_hex(data: &[u8]) -> String {
    hex::encode(Sha256::digest(data))
}

fn hmac(key: &[u8], msg: &[u8]) -> Vec<u8> {
    let mut m = <Hmac<Sha256> as KeyInit>::new_from_slice(key).expect("any key length");
    m.update(msg);
    m.finalize().into_bytes().to_vec()
}

/// The path, decoded, then encoded once with '/' kept.
fn canonical_uri(decoded: &str) -> String {
    if decoded.is_empty() {
        return "/".into();
    }
    utf8_percent_encode(decoded, UNRESERVED_AND_SLASH).to_string()
}

/// The query from its raw text, each name and value encoded again, sorted;
/// a flag with no value signs as `name=`.
fn canonical_query(raw: &str) -> String {
    let mut pairs: Vec<(String, String)> = raw
        .split('&')
        .filter(|p| !p.is_empty())
        .map(|part| {
            let (name, value) = part.split_once('=').unwrap_or((part, ""));
            let enc = |s: &str| {
                utf8_percent_encode(&percent_decode_str(s).decode_utf8_lossy(), UNRESERVED)
                    .to_string()
            };
            (enc(name), enc(value))
        })
        .collect();
    pairs.sort();
    pairs
        .iter()
        .map(|(n, v)| format!("{n}={v}"))
        .collect::<Vec<_>>()
        .join("&")
}

fn canonical_headers(headers: &HeaderMap, signed: &[String]) -> Result<String, SigError> {
    let mut out = String::new();
    for name in signed {
        let value = headers
            .get(name.as_str())
            .and_then(|v| v.to_str().ok())
            .ok_or_else(|| {
                refuse(
                    "SignatureDoesNotMatch",
                    format!("signed header '{name}' is not present on the request"),
                    403,
                )
            })?;
        let collapsed: Vec<&str> = value.split_whitespace().collect();
        out.push_str(&format!("{name}:{}\n", collapsed.join(" ")));
    }
    Ok(out)
}

/// Seconds since the epoch of a UTC civil time.
pub fn epoch_of(y: i64, m: i64, d: i64, hh: i64, mm: i64, ss: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let mp = (m + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146_097 + doe - 719_468;
    days * 86400 + hh * 3600 + mm * 60 + ss
}

/// `YYYYMMDDTHHMMSSZ` as seconds since the epoch.
fn parse_amz_date(s: &str) -> Option<i64> {
    let b = s.as_bytes();
    if b.len() != 16 || b[8] != b'T' || b[15] != b'Z' {
        return None;
    }
    let n = |r: std::ops::Range<usize>| s.get(r)?.parse::<i64>().ok();
    let (y, mo, d) = (n(0..4)?, n(4..6)?, n(6..8)?);
    let (hh, mm, ss) = (n(9..11)?, n(11..13)?, n(13..15)?);
    if !(1..=12).contains(&mo) || !(1..=31).contains(&d) || hh > 23 || mm > 59 || ss > 60 {
        return None;
    }
    Some(epoch_of(y, mo, d, hh, mm, ss))
}

/// Authenticate one request: the credentials it was signed with.
/// `path` is the decoded path; `body_hash` the SHA-256 of the body read.
pub fn verify(
    method: &str,
    path: &str,
    query: &str,
    headers: &HeaderMap,
    body_hash: &str,
    lookup: impl Fn(&str) -> Option<Credentials>,
    now: i64,
) -> Result<Credentials, SigError> {
    let header = |n: &str| headers.get(n).and_then(|v| v.to_str().ok());
    let auth = header("authorization")
        .filter(|a| !a.is_empty())
        .ok_or_else(|| refuse("AccessDenied", "missing Authorization header", 401))?;
    let malformed = |m: &str| refuse("AuthorizationHeaderMalformed", m, 403);
    let rest = auth
        .trim()
        .strip_prefix(ALGORITHM)
        .filter(|r| r.starts_with(char::is_whitespace))
        .ok_or_else(|| malformed("could not parse the Authorization header"))?;
    let mut cred = None;
    let mut signed = None;
    let mut sig = None;
    for part in rest.split(',') {
        let (k, v) = part
            .trim()
            .split_once('=')
            .ok_or_else(|| malformed("could not parse the Authorization header"))?;
        match k {
            "Credential" => cred = Some(v),
            "SignedHeaders" => signed = Some(v),
            "Signature" => sig = Some(v),
            _ => return Err(malformed("could not parse the Authorization header")),
        }
    }
    let (Some(cred), Some(signed), Some(sig)) = (cred, signed, sig) else {
        return Err(malformed("could not parse the Authorization header"));
    };
    if sig.is_empty() || !sig.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(malformed("could not parse the Authorization header"));
    }
    let scope: Vec<&str> = cred.split('/').collect();
    if scope.len() != 5 || scope[4] != "aws4_request" {
        return Err(malformed(
            "Credential must be <key>/<date>/<region>/<service>/aws4_request",
        ));
    }
    let (access_key, date, region, service) = (scope[0], scope[1], scope[2], scope[3]);
    let signed: Vec<String> = signed
        .split(';')
        .filter(|h| !h.is_empty())
        .map(str::to_owned)
        .collect();
    if signed.is_empty() {
        return Err(malformed("SignedHeaders is empty"));
    }
    let amz_date = header("x-amz-date")
        .ok_or_else(|| refuse("AccessDenied", "missing X-Amz-Date header", 403))?;
    let stamp = parse_amz_date(amz_date).ok_or_else(|| {
        refuse(
            "AuthorizationHeaderMalformed",
            format!("x-amz-date '{amz_date}' is not ISO8601 basic"),
            403,
        )
    })?;
    if amz_date.get(..8) != Some(date) {
        return Err(malformed(
            "the credential scope date disagrees with x-amz-date",
        ));
    }
    if (now - stamp).abs() > MAX_SKEW_SECONDS {
        return Err(refuse(
            "RequestTimeTooSkewed",
            "the request time is too far from the server's clock",
            403,
        ));
    }
    let declared = header("x-amz-content-sha256").unwrap_or(UNSIGNED_PAYLOAD);
    if declared == STREAMING_PAYLOAD {
        return Err(refuse(
            "NotImplemented",
            "chunked upload signing (STREAMING-AWS4-HMAC-SHA256-PAYLOAD) is not supported by \
             this endpoint; the body must carry a payload hash or UNSIGNED-PAYLOAD",
            501,
        ));
    }
    if declared != UNSIGNED_PAYLOAD && declared != body_hash {
        return Err(refuse(
            "XAmzContentSHA256Mismatch",
            "the body does not hash to the value in x-amz-content-sha256",
            400,
        ));
    }
    let creds = lookup(access_key)
        .ok_or_else(|| refuse("InvalidAccessKeyId", "unknown access key id", 403))?;
    let canonical = [
        method.to_owned(),
        canonical_uri(path),
        canonical_query(query),
        canonical_headers(headers, &signed)?,
        signed.join(";"),
        declared.to_owned(),
    ]
    .join("\n");
    let scope = format!("{date}/{region}/{service}/aws4_request");
    let to_sign = format!(
        "{ALGORITHM}\n{amz_date}\n{scope}\n{}",
        sha256_hex(canonical.as_bytes())
    );
    let mut key = hmac(format!("AWS4{}", creds.secret).as_bytes(), date.as_bytes());
    for part in [region, service, "aws4_request"] {
        key = hmac(&key, part.as_bytes());
    }
    let expected = hex::encode(hmac(&key, to_sign.as_bytes()));
    let claimed = sig.to_lowercase();
    let same = expected.len() == claimed.len()
        && expected
            .bytes()
            .zip(claimed.bytes())
            .fold(0u8, |acc, (a, b)| acc | (a ^ b))
            == 0;
    if !same {
        return Err(refuse(
            "SignatureDoesNotMatch",
            "computed signature does not match",
            403,
        ));
    }
    Ok(creds)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn queries_sign_as_s3_signs_them() {
        assert_eq!(canonical_query("uploads"), "uploads=");
        assert_eq!(canonical_query("b=2&a=x%2Fy&delete"), "a=x%2Fy&b=2&delete=");
        assert_eq!(canonical_uri("/b/a b/c~"), "/b/a%20b/c~");
    }

    #[test]
    fn dates() {
        assert_eq!(parse_amz_date("19700101T000000Z"), Some(0));
        assert_eq!(parse_amz_date("20260825T120000Z"), Some(1_787_659_200));
        assert_eq!(parse_amz_date("2026-08-25"), None);
    }

    /// The worked example in AWS's SigV4 documentation (GET object).
    #[test]
    fn the_aws_example_verifies() {
        let mut h = HeaderMap::new();
        h.insert("host", "examplebucket.s3.amazonaws.com".parse().unwrap());
        h.insert("range", "bytes=0-9".parse().unwrap());
        let empty = sha256_hex(b"");
        h.insert("x-amz-content-sha256", empty.parse().unwrap());
        h.insert("x-amz-date", "20130524T000000Z".parse().unwrap());
        h.insert(
            "authorization",
            "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request,\
             SignedHeaders=host;range;x-amz-content-sha256;x-amz-date,\
             Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
                .parse()
                .unwrap(),
        );
        let creds = Credentials {
            secret: "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY".into(),
            buckets: None,
        };
        let now = epoch_of(2013, 5, 24, 0, 0, 0);
        let got = verify(
            "GET",
            "/test.txt",
            "",
            &h,
            &empty,
            |_| Some(creds.clone()),
            now,
        );
        assert!(got.is_ok(), "{got:?}");
        let wrong = Credentials {
            secret: "nope".into(),
            buckets: None,
        };
        let got = verify(
            "GET",
            "/test.txt",
            "",
            &h,
            &empty,
            |_| Some(wrong.clone()),
            now,
        );
        assert_eq!(got.unwrap_err().code, "SignatureDoesNotMatch");
    }
}
