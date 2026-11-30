//! A `mariadb://` reference as the driver's connection options.
//!
//! `mariadb://user:password@host:port/database`, with two query keys:
//! `unix_socket=/path` for a server on a socket, and `ssl_ca=/path`, which
//! this build refuses because it links no TLS library.

use aloelite_core::{FsError, Result};
use mysql::OptsBuilder;

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// Where a server listens when the reference names no port.
pub const DEFAULT_PORT: u16 = 3306;

/// The parts of a reference this backend reads.
#[derive(Debug, Default, PartialEq)]
pub struct Reference {
    pub user: Option<String>,
    pub password: Option<String>,
    pub host: Option<String>,
    pub port: Option<u16>,
    pub database: String,
    pub unix_socket: Option<String>,
}

/// The connection options `url` asks for.
pub fn options(url: &str) -> Result<OptsBuilder> {
    let reference = parse(url)?;
    let builder = OptsBuilder::new()
        .additional_capabilities(crate::CAPABILITIES)
        .stmt_cache_size(crate::STATEMENT_CACHE)
        .prefer_socket(false)
        .user(reference.user)
        .pass(Some(reference.password.unwrap_or_default()))
        .db_name(Some(reference.database));
    Ok(match reference.unix_socket {
        Some(socket) => builder.socket(Some(socket)),
        None => builder
            .ip_or_hostname(Some(
                reference.host.unwrap_or_else(|| "localhost".to_owned()),
            ))
            .tcp_port(reference.port.unwrap_or(DEFAULT_PORT)),
    })
}

/// Read `url` into its parts.
pub fn parse(url: &str) -> Result<Reference> {
    let rest = url
        .strip_prefix("mariadb://")
        .ok_or_else(|| FsError::usage("a MariaDB reference begins mariadb://"))?;
    let rest = rest.split('#').next().unwrap_or(rest);
    let (location, query) = rest.split_once('?').unwrap_or((rest, ""));
    let (authority, path) = location.split_once('/').unwrap_or((location, ""));
    let database = decode(path)?;
    if database.is_empty() {
        return Err(FsError::usage(
            "a mariadb:// reference names a database: mariadb://user@host/database",
        ));
    }
    let mut out = Reference {
        database,
        ..Reference::default()
    };
    let hostport = match authority.rsplit_once('@') {
        Some((userinfo, hostport)) => {
            let (user, password) = match userinfo.split_once(':') {
                Some((user, password)) => (user, Some(decode(password)?)),
                None => (userinfo, None),
            };
            if !user.is_empty() {
                out.user = Some(decode(user)?);
            }
            out.password = password;
            hostport
        }
        None => authority,
    };
    let (host, port) = match hostport.rsplit_once(':') {
        Some((host, port)) if !port.contains(']') => (
            host,
            Some(port.parse::<u16>().map_err(|_| {
                FsError::usage(format!("a mariadb:// reference has a bad port: {port}"))
            })?),
        ),
        _ => (hostport, None),
    };
    let host = host.trim_start_matches('[').trim_end_matches(']');
    if !host.is_empty() {
        out.host = Some(decode(host)?);
    }
    out.port = port;
    for pair in query.split('&').filter(|pair| !pair.is_empty()) {
        let (key, value) = pair.split_once('=').unwrap_or((pair, ""));
        match key {
            "unix_socket" => out.unix_socket = Some(decode(value)?),
            "ssl_ca" => {
                return Err(FsError::unsupported(
                    "this build of aloelite connects to MariaDB without TLS; ssl_ca is not supported",
                ));
            }
            _ => {}
        }
    }
    Ok(out)
}

// ---------------------------------------------------------------------------
// depth
// ---------------------------------------------------------------------------

/// Percent-decoding, with `+` left as it is (as in a path or a userinfo).
fn decode(text: &str) -> Result<String> {
    let bytes = text.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' {
            let hex = text
                .get(i + 1..i + 3)
                .and_then(|pair| u8::from_str_radix(pair, 16).ok())
                .ok_or_else(|| FsError::usage("a mariadb:// reference has a bad % escape"))?;
            out.push(hex);
            i += 3;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8(out).map_err(|_| FsError::usage("a mariadb:// reference is not UTF-8"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_reference_on_a_host() {
        assert_eq!(
            parse("mariadb://al%40:p%3Aw@db.example:3307/store").unwrap(),
            Reference {
                user: Some("al@".to_owned()),
                password: Some("p:w".to_owned()),
                host: Some("db.example".to_owned()),
                port: Some(3307),
                database: "store".to_owned(),
                unix_socket: None,
            }
        );
    }

    #[test]
    fn a_reference_on_a_socket() {
        let reference = parse("mariadb://alo@/s3?unix_socket=/var/run/m.sock").unwrap();
        assert_eq!(reference.user.as_deref(), Some("alo"));
        assert_eq!(reference.host, None);
        assert_eq!(reference.unix_socket.as_deref(), Some("/var/run/m.sock"));
    }

    #[test]
    fn a_reference_without_a_database_is_refused() {
        assert!(parse("mariadb://alo@host").is_err());
        assert!(parse("mariadb://alo@host/").is_err());
    }

    #[test]
    fn a_reference_that_asks_for_tls_is_refused() {
        let err = parse("mariadb://alo@host/db?ssl_ca=/ca.pem").unwrap_err();
        assert_eq!(err.code(), Some("unsupported"));
    }
}
