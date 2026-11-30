//! A `mssql://` reference as the driver's connection settings.
//!
//! `mssql://user:password@host:port/database`, with one query key:
//! `ssl_ca=...`, which this build refuses because it links no TLS library.

use aloelite_core::{FsError, Result};
use tiberius::{AuthMethod, Config, EncryptionLevel};

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// Where a server listens when the reference names no port.
pub const DEFAULT_PORT: u16 = 1433;

/// What the server's own session list shows this connection as.
pub const APPLICATION: &str = "aloelite";

/// The parts of a reference this backend reads.
#[derive(Debug, Default, PartialEq)]
pub struct Reference {
    pub user: Option<String>,
    pub password: Option<String>,
    pub host: Option<String>,
    pub port: Option<u16>,
    pub database: String,
}

impl Reference {
    pub fn host(&self) -> &str {
        self.host.as_deref().unwrap_or("localhost")
    }

    pub fn port(&self) -> u16 {
        self.port.unwrap_or(DEFAULT_PORT)
    }

    /// The driver's settings for this reference.
    pub fn config(&self) -> Config {
        let mut config = Config::new();
        config.host(self.host());
        config.port(self.port());
        config.database(&self.database);
        config.application_name(APPLICATION);
        config.encryption(EncryptionLevel::NotSupported);
        // A prune or a rebuild takes as long as it takes, as on the other
        // backends; the driver's own limit is thirty seconds.
        config.command_timeout(None);
        config.authentication(AuthMethod::sql_server(
            self.user.as_deref().unwrap_or_default(),
            self.password.as_deref().unwrap_or_default(),
        ));
        config
    }
}

/// Read `url` into its parts.
pub fn parse(url: &str) -> Result<Reference> {
    let rest = url
        .strip_prefix("mssql://")
        .ok_or_else(|| FsError::usage("a SQL Server reference begins mssql://"))?;
    let rest = rest.split('#').next().unwrap_or(rest);
    let (location, query) = rest.split_once('?').unwrap_or((rest, ""));
    let (authority, path) = location.split_once('/').unwrap_or((location, ""));
    let database = decode(path)?;
    if database.is_empty() {
        return Err(FsError::usage(
            "a mssql:// reference names a database: mssql://user@host/database",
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
                FsError::usage(format!("a mssql:// reference has a bad port: {port}"))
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
        let (key, _) = pair.split_once('=').unwrap_or((pair, ""));
        if key == "ssl_ca" {
            return Err(FsError::unsupported(
                "this build of aloelite connects to SQL Server without TLS; ssl_ca is not supported",
            ));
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
                .ok_or_else(|| FsError::usage("a mssql:// reference has a bad % escape"))?;
            out.push(hex);
            i += 3;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8(out).map_err(|_| FsError::usage("a mssql:// reference is not UTF-8"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_reference_on_a_host() {
        assert_eq!(
            parse("mssql://s%40:p%3Aw@db.example:14330/store").unwrap(),
            Reference {
                user: Some("s@".to_owned()),
                password: Some("p:w".to_owned()),
                host: Some("db.example".to_owned()),
                port: Some(14330),
                database: "store".to_owned(),
            }
        );
    }

    #[test]
    fn a_reference_without_a_port_or_a_host() {
        let reference = parse("mssql://sa:pw@/store").unwrap();
        assert_eq!((reference.host(), reference.port()), ("localhost", 1433));
    }

    #[test]
    fn a_reference_without_a_database_is_refused() {
        assert!(parse("mssql://sa@host").is_err());
        assert!(parse("mssql://sa@host/").is_err());
    }

    #[test]
    fn a_reference_that_asks_for_tls_is_refused() {
        let err = parse("mssql://sa@host/db?ssl_ca=system").unwrap_err();
        assert_eq!(err.code(), Some("unsupported"));
    }
}
