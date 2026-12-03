//! Named binds (`:name`) to SQL Server's numbered ones (`@P1`), and the
//! recursion limit lifted.

use aloelite_core::{FsError, Result};

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// A recursive walk stops with an error after 100 steps unless its
/// statement says otherwise, and a view cannot say it. The engine bounds
/// its own walks.
pub const RECURSION: &str = " OPTION (MAXRECURSION 0)";

/// The statements RECURSION may follow, by their first word.
pub const QUERIES: &[&str] = &["SELECT", "WITH", "INSERT", "UPDATE", "DELETE", "MERGE"];

/// `sql` with each `:name` written as `@Pn`, one number per name however
/// often the statement uses it; and, for each number in order, which entry
/// of `names` it is. `names` are written with their colon, as the engine
/// binds them. A name the statement never uses is left out: SQLite ignores
/// a value the statement does not name, and the engine relies on it.
///
/// What is inside a quoted string, a quoted identifier (either style) or a
/// line comment is left alone.
pub fn rewrite(sql: &str, names: &[&str]) -> Result<(String, Vec<usize>)> {
    let sql = sql.trim().trim_end_matches(';');
    let bytes = sql.as_bytes();
    let mut out = String::with_capacity(sql.len() + RECURSION.len());
    let mut order: Vec<usize> = Vec::new();
    let mut i = 0;
    while i < bytes.len() {
        let c = bytes[i];
        let end = match c {
            b'\'' | b'"' => quoted(bytes, i, c),
            b'[' => quoted(bytes, i, b']'),
            b'-' if bytes.get(i + 1) == Some(&b'-') => bytes[i..]
                .iter()
                .position(|&b| b == b'\n')
                .map_or(bytes.len(), |n| i + n),
            b':' if bytes.get(i + 1).is_some_and(|b| is_word_start(*b)) => {
                let end = word_end(bytes, i + 1);
                let name = &sql[i..end];
                let index = names.iter().position(|n| *n == name).ok_or_else(|| {
                    FsError::internal(format!("the statement binds {name}, which was not given"))
                })?;
                let number = match order.iter().position(|&seen| seen == index) {
                    Some(at) => at + 1,
                    None => {
                        order.push(index);
                        order.len()
                    }
                };
                out.push_str(&format!("@P{number}"));
                i = end;
                continue;
            }
            // a word whole, so that a bind is never found inside one
            _ if is_word_start(c) || c == b'@' => word_end(bytes, i + 1),
            _ => i + 1,
        };
        out.push_str(&sql[i..end]);
        i = end;
    }
    let first = out.split_whitespace().next().unwrap_or("");
    if QUERIES.iter().any(|q| q.eq_ignore_ascii_case(first)) && !out.contains("OPTION (") {
        out.push_str(RECURSION);
    }
    Ok((out, order))
}

// ---------------------------------------------------------------------------
// depth
// ---------------------------------------------------------------------------

/// The end of the quoted run that starts at `start` and ends at `close`; a
/// doubled `close` inside it is the character itself.
fn quoted(bytes: &[u8], start: usize, close: u8) -> usize {
    let mut i = start + 1;
    while i < bytes.len() {
        if bytes[i] == close {
            if bytes.get(i + 1) == Some(&close) {
                i += 2;
                continue;
            }
            return i + 1;
        }
        i += 1;
    }
    bytes.len()
}

fn is_word_start(b: u8) -> bool {
    b.is_ascii_alphabetic() || b == b'_'
}

fn word_end(bytes: &[u8], start: usize) -> usize {
    bytes[start..]
        .iter()
        .position(|&b| !(b.is_ascii_alphanumeric() || b == b'_'))
        .map_or(bytes.len(), |n| start + n)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_name_has_one_number_however_often_it_is_used() {
        let (sql, order) = rewrite(
            "UPDATE t SET x = :b, y = :a WHERE z = :b;",
            &[":a", ":b", ":unused"],
        )
        .unwrap();
        assert_eq!(
            sql,
            "UPDATE t SET x = @P1, y = @P2 WHERE z = @P1 OPTION (MAXRECURSION 0)"
        );
        assert_eq!(order, vec![1, 0]);
    }

    #[test]
    fn what_is_quoted_or_commented_is_left_alone() {
        let text = "DECLARE @n int = 1; SELECT N':a', \":a\", [:a] -- :a\nFROM t";
        let (sql, order) = rewrite(text, &[":a"]).unwrap();
        assert_eq!(sql, text);
        assert!(order.is_empty());
    }

    #[test]
    fn a_statement_that_sets_its_own_limit_keeps_it() {
        let text = "SELECT 1 OPTION (MAXRECURSION 5)";
        assert_eq!(rewrite(text, &[]).unwrap().0, text);
    }

    #[test]
    fn a_bind_that_was_not_given_is_an_error() {
        assert!(rewrite("SELECT :missing", &[":a"]).is_err());
    }
}
