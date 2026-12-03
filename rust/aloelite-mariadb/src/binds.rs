//! Named binds (`:name`) to MariaDB's (`?`), and reserved names quoted.

use aloelite_core::{FsError, Result};

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// Table names in the statements that are reserved words here. The
/// templates write them bare; [`rewrite`] quotes them.
pub const RESERVED: &[&str] = &["lock"];

/// `sql` with each `:name` written as `?` and each reserved table name in
/// backticks; and, for each `?` in order, which entry of `names` it is.
/// `names` are written with their colon, as the engine binds them. A name
/// the statement never uses is left out: SQLite ignores a value the
/// statement does not name, and the engine relies on it.
///
/// What is inside a quoted string, a quoted identifier (either style) or a
/// line comment is left alone.
pub fn rewrite(sql: &str, names: &[&str]) -> Result<(String, Vec<usize>)> {
    let bytes = sql.as_bytes();
    let mut out = String::with_capacity(sql.len() + 8);
    let mut order: Vec<usize> = Vec::new();
    let mut i = 0;
    while i < bytes.len() {
        let c = bytes[i];
        let end = match c {
            b'\'' | b'"' | b'`' => quoted(bytes, i, c),
            b'-' if bytes.get(i + 1) == Some(&b'-') => bytes[i..]
                .iter()
                .position(|&b| b == b'\n')
                .map_or(bytes.len(), |n| i + n),
            b':' if bytes.get(i + 1).is_some_and(|b| is_word_start(*b)) => {
                let end = word_end(bytes, i + 1, false);
                let name = &sql[i..end];
                let index = names.iter().position(|n| *n == name).ok_or_else(|| {
                    FsError::internal(format!("the statement binds {name}, which was not given"))
                })?;
                order.push(index);
                out.push('?');
                i = end;
                continue;
            }
            // a word runs through its dots, so `lock.node` is not `lock`
            _ if is_word_start(c) => {
                let end = word_end(bytes, i, true);
                let word = &sql[i..end];
                if RESERVED.iter().any(|r| r.eq_ignore_ascii_case(word)) {
                    out.push('`');
                    out.push_str(word);
                    out.push('`');
                    i = end;
                    continue;
                }
                end
            }
            _ => i + 1,
        };
        out.push_str(&sql[i..end]);
        i = end;
    }
    Ok((out, order))
}

// ---------------------------------------------------------------------------
// depth
// ---------------------------------------------------------------------------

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

fn is_word_start(b: u8) -> bool {
    b.is_ascii_alphabetic() || b == b'_'
}

fn word_end(bytes: &[u8], start: usize, dots: bool) -> usize {
    bytes[start..]
        .iter()
        .position(|&b| !(b.is_ascii_alphanumeric() || b == b'_' || (dots && b == b'.')))
        .map_or(bytes.len(), |n| start + n)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn named_binds_become_question_marks_in_the_order_they_appear() {
        let (sql, order) = rewrite(
            "SELECT :b, :a, :b FROM t WHERE x = :a",
            &[":a", ":b", ":unused"],
        )
        .unwrap();
        assert_eq!(sql, "SELECT ?, ?, ? FROM t WHERE x = ?");
        assert_eq!(order, vec![1, 0, 1, 0]);
    }

    #[test]
    fn a_reserved_table_name_is_quoted() {
        let (sql, _) = rewrite(
            "DELETE FROM lock WHERE Lock_id = 1; SELECT * FROM LOCK",
            &[],
        )
        .unwrap();
        assert_eq!(
            sql,
            "DELETE FROM `lock` WHERE Lock_id = 1; SELECT * FROM `LOCK`"
        );
    }

    #[test]
    fn what_is_quoted_or_commented_is_left_alone() {
        let text = "SELECT ':a lock', \"lock\", `lock` -- :a lock\nFROM t";
        let (sql, order) = rewrite(text, &[":a"]).unwrap();
        assert_eq!(sql, text);
        assert!(order.is_empty());
    }

    #[test]
    fn a_bind_that_was_not_given_is_an_error() {
        assert!(rewrite("SELECT :missing", &[":a"]).is_err());
    }
}
