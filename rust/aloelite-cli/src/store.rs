//! Where the volume store is: a SQLite file, or a database server named by
//! a URL. Every verb works on either; this module is the only place that
//! tells them apart.

use aloelite_core::Db;

use crate::fail::Result;

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// Open the store `db_ref` names, creating a file that does not exist.
pub fn open(db_ref: &str) -> Result<Db> {
    if is_server(db_ref) {
        return open_server(db_ref);
    }
    Ok(aloelite_store::file::open(db_ref)?)
}

/// Whether `db_ref` names a store on a server, which a caller cannot look
/// for on disk before opening: it exists once it is reachable.
#[cfg(not(target_family = "wasm"))]
pub fn is_server(db_ref: &str) -> bool {
    aloelite_postgres::is_reference(db_ref)
        || aloelite_mariadb::is_reference(db_ref)
        || aloelite_mssql::is_reference(db_ref)
}

/// `db_ref` as it may be printed: a URL without its password.
pub fn printable(db_ref: &str) -> String {
    let Some(scheme_end) = db_ref.find("://") else {
        return db_ref.to_owned();
    };
    let authority = scheme_end + 3;
    let rest = &db_ref[authority..];
    let host_start = rest.find(['/', '?', '#']).unwrap_or(rest.len());
    let mut out = match rest[..host_start].rfind('@') {
        Some(at) => match rest[..at].find(':') {
            Some(colon) => format!(
                "{}{}:***{}",
                &db_ref[..authority],
                &rest[..colon],
                &rest[at..]
            ),
            None => db_ref.to_owned(),
        },
        None => db_ref.to_owned(),
    };
    for key in ["?password=", "&password="] {
        if let Some(found) = out.find(key) {
            let value = found + key.len();
            let end = out[value..]
                .find(['&', '#'])
                .map_or(out.len(), |n| value + n);
            out.replace_range(value..end, "***");
        }
    }
    out
}

// ---------------------------------------------------------------------------
// depth: the targets that have no server backend
// ---------------------------------------------------------------------------

#[cfg(not(target_family = "wasm"))]
fn open_server(db_ref: &str) -> Result<Db> {
    if aloelite_mariadb::is_reference(db_ref) {
        return Ok(aloelite_mariadb::open(db_ref)?);
    }
    if aloelite_mssql::is_reference(db_ref) {
        return Ok(aloelite_mssql::open(db_ref)?);
    }
    Ok(aloelite_postgres::open(db_ref)?)
}

/// A WASI build links no database driver.
#[cfg(target_family = "wasm")]
pub fn is_server(_db_ref: &str) -> bool {
    false
}

#[cfg(target_family = "wasm")]
fn open_server(db_ref: &str) -> Result<Db> {
    crate::fail::fail(format!("{db_ref}: this build opens files only"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_reference_is_printed_without_its_password() {
        assert_eq!(
            printable("postgresql://me:s3cret@db/x"),
            "postgresql://me:***@db/x"
        );
        assert_eq!(
            printable("postgresql://db/x?password=s3cret&a=1"),
            "postgresql://db/x?password=***&a=1"
        );
        assert_eq!(printable("/var/lib/a:b@c.fs"), "/var/lib/a:b@c.fs");
        assert_eq!(printable("postgresql://me@db/x"), "postgresql://me@db/x");
    }

    #[test]
    fn only_a_url_with_a_known_scheme_is_a_server() {
        assert!(is_server("postgresql://db/x") && is_server("postgres://db/x"));
        assert!(is_server("mariadb://db/x") && !is_server("mysql://db/x"));
        assert!(is_server("mssql://db/x") && !is_server("sqlserver://db/x"));
        assert!(!is_server("a.fs") && !is_server("C:\\vol\\a.fs"));
    }
}
