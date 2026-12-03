//! Named binds (`:name`) to PostgreSQL's (`$1`).

use aloelite_core::{FsError, Result};

/// `sql` with each `:name` written as `$n`, or as the literal `NULL` where
/// the value bound to it is NULL; and, for `$1..`, which entry of `names`
/// each one is. `names` are written with their colon, as the engine binds
/// them. A name the statement never uses is left out: SQLite ignores a value
/// the statement does not name, and the engine relies on it.
///
/// A colon inside a quoted string, a quoted identifier, a line comment or a
/// cast (`::`) is left alone.
pub fn rewrite(sql: &str, names: &[&str], nulls: &[bool]) -> Result<(String, Vec<usize>)> {
    let bytes = sql.as_bytes();
    let mut out = String::with_capacity(sql.len() + 16);
    let mut order: Vec<usize> = Vec::new();
    let mut i = 0;
    while i < bytes.len() {
        let c = bytes[i];
        let end = match c {
            b'\'' | b'"' => quoted(bytes, i, c),
            b'-' if bytes.get(i + 1) == Some(&b'-') => bytes[i..]
                .iter()
                .position(|&b| b == b'\n')
                .map_or(bytes.len(), |n| i + n),
            b':' if bytes.get(i + 1) == Some(&b':') => i + 2,
            b':' if bytes.get(i + 1).is_some_and(|b| is_name_start(*b)) => {
                let end = bytes[i + 1..]
                    .iter()
                    .position(|b| !is_name(*b))
                    .map_or(bytes.len(), |n| i + 1 + n);
                let name = &sql[i..end];
                let index = names.iter().position(|n| *n == name).ok_or_else(|| {
                    FsError::internal(format!("the statement binds {name}, which was not given"))
                })?;
                if nulls[index] {
                    out.push_str("NULL");
                } else {
                    let n = match order.iter().position(|&o| o == index) {
                        Some(n) => n,
                        None => {
                            order.push(index);
                            order.len() - 1
                        }
                    };
                    out.push_str(&format!("${}", n + 1));
                }
                i = end;
                continue;
            }
            _ => i + 1,
        };
        out.push_str(&sql[i..end]);
        i = end;
    }
    Ok((out, order))
}

/// The end of the quoted run that starts at `start`; a doubled quote inside
/// it is the quote itself.
fn quoted(bytes: &[u8], start: usize, quote: u8) -> usize {
    let mut i = start + 1;
    while i < bytes.len() {
        if bytes[i] == quote {
            if bytes.get(i + 1) == Some(&quote) {
                i += 2;
                continue;
            }
            return i + 1;
        }
        i += 1;
    }
    bytes.len()
}

fn is_name_start(b: u8) -> bool {
    b.is_ascii_alphabetic() || b == b'_'
}

fn is_name(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn named_binds_become_numbered_binds_and_a_name_keeps_its_number() {
        let (text, order) = rewrite(
            "SELECT a FROM t WHERE (:x IS NULL OR a = :x) AND b = :y",
            &[":y", ":unused", ":x"],
            &[false, false, false],
        )
        .unwrap();
        assert_eq!(
            text,
            "SELECT a FROM t WHERE ($1 IS NULL OR a = $1) AND b = $2"
        );
        assert_eq!(order, vec![2, 0]);
    }

    #[test]
    fn a_null_is_written_out_and_not_bound() {
        let (text, order) =
            rewrite("SELECT :x IS NULL, :y", &[":x", ":y"], &[true, false]).unwrap();
        assert_eq!(text, "SELECT NULL IS NULL, $1");
        assert_eq!(order, vec![1]);
    }

    #[test]
    fn colons_that_are_not_binds_are_left_alone() {
        let sql = "SELECT a::text, ':not', 'it''s :not', \"q:x\" -- :nor this\nFROM t WHERE a = :a";
        let (text, order) = rewrite(sql, &[":a"], &[false]).unwrap();
        assert_eq!(
            text,
            "SELECT a::text, ':not', 'it''s :not', \"q:x\" -- :nor this\nFROM t WHERE a = $1"
        );
        assert_eq!(order, vec![0]);
    }

    #[test]
    fn a_bind_that_was_not_given_is_an_error() {
        assert!(rewrite("SELECT :x", &[":y"], &[false]).is_err());
    }
}
