//! Reading the schema script and the server's version string.

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// The server's error for a table that does not exist.
pub const NO_SUCH_TABLE: u16 = 1146;

/// The script's statements. It is written for the `mariadb` client, whose
/// DELIMITER lines say where a trigger's body ends; a server takes one
/// statement at a time and knows no DELIMITER.
pub fn statements(script: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut delimiter = ";".to_owned();
    let mut pending: Vec<&str> = Vec::new();
    for line in script.lines() {
        if let Some(next) = delimiter_line(line) {
            delimiter = next.to_owned();
            continue;
        }
        if line.trim_start().starts_with("--") {
            continue;
        }
        let code = line.split(" -- ").next().unwrap_or(line).trim_end();
        match code.strip_suffix(delimiter.as_str()) {
            Some(last) => {
                pending.push(last);
                let statement = pending.join("\n").trim().to_owned();
                if !statement.is_empty() {
                    out.push(statement);
                }
                pending.clear();
            }
            None => pending.push(code),
        }
    }
    out
}

/// The (major, minor) of a MariaDB server from its `VERSION()`, such as
/// `10.11.6-MariaDB-0+deb12u1`; None for a server that is not MariaDB.
pub fn mariadb_version(version: &str) -> Option<(u32, u32)> {
    let end = version.find("-MariaDB")?;
    let mut parts = version[..end].rsplit('.');
    let _patch: u32 = parts.next()?.parse().ok()?;
    let minor: u32 = parts.next()?.parse().ok()?;
    let major = parts.next()?;
    // a replication-compatibility prefix: "5.5.5-10.6.4-MariaDB"
    let major: u32 = major.rsplit('-').next()?.parse().ok()?;
    Some((major, minor))
}

// ---------------------------------------------------------------------------
// depth
// ---------------------------------------------------------------------------

/// The delimiter a `DELIMITER x` line sets.
fn delimiter_line(line: &str) -> Option<&str> {
    let rest = line.strip_prefix("DELIMITER")?;
    if !rest.starts_with(char::is_whitespace) {
        return None;
    }
    let mut words = rest.split_whitespace();
    let delimiter = words.next()?;
    words.next().is_none().then_some(delimiter)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_trigger_body_is_one_statement() {
        let script = "-- a comment\nCREATE TABLE t (a int); -- why\nDELIMITER //\nCREATE TRIGGER g BEFORE INSERT ON t FOR EACH ROW\nBEGIN\n  SET NEW.a = 1;\nEND//\nDELIMITER ;\nDROP TABLE t;\n";
        assert_eq!(
            statements(script),
            vec![
                "CREATE TABLE t (a int)",
                "CREATE TRIGGER g BEFORE INSERT ON t FOR EACH ROW\nBEGIN\n  SET NEW.a = 1;\nEND",
                "DROP TABLE t",
            ]
        );
    }

    #[test]
    fn the_shipped_script_splits_into_statements_the_server_takes() {
        let all = statements(crate::SCHEMA_SQL);
        assert!(all.len() > 20, "only {} statements", all.len());
        assert!(all.iter().all(|s| !s.contains("DELIMITER")));
    }

    #[test]
    fn a_version_string_is_read() {
        assert_eq!(mariadb_version("10.11.6-MariaDB-0+deb12u1"), Some((10, 11)));
        assert_eq!(mariadb_version("11.4.2-MariaDB"), Some((11, 4)));
        assert_eq!(mariadb_version("5.5.5-10.6.4-MariaDB-log"), Some((10, 6)));
        assert_eq!(mariadb_version("8.0.36"), None);
    }
}
