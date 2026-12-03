//! Reading the schema script.

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// The script's batches. It is written for sqlcmd, whose `GO` lines say
/// where a batch ends; a server knows no GO.
pub fn batches(script: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut pending: Vec<&str> = Vec::new();
    for line in script.lines() {
        if line.trim_end_matches([' ', '\t']) == "GO" {
            flush(&mut pending, &mut out);
        } else {
            pending.push(line);
        }
    }
    flush(&mut pending, &mut out);
    out
}

// ---------------------------------------------------------------------------
// depth
// ---------------------------------------------------------------------------

fn flush(pending: &mut Vec<&str>, out: &mut Vec<String>) {
    let batch = pending.join("\n");
    if !batch.trim().is_empty() {
        out.push(batch);
    }
    pending.clear();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_go_line_ends_a_batch() {
        let script = "CREATE TABLE t (a int);\nGO\nCREATE TRIGGER g ON t AFTER INSERT AS\nBEGIN\n  SET NOCOUNT ON;\nEND\nGO  \n\nGO\nDROP TABLE t;\n";
        assert_eq!(
            batches(script),
            vec![
                "CREATE TABLE t (a int);",
                "CREATE TRIGGER g ON t AFTER INSERT AS\nBEGIN\n  SET NOCOUNT ON;\nEND",
                "DROP TABLE t;",
            ]
        );
    }

    #[test]
    fn the_shipped_script_splits_into_batches_the_server_takes() {
        let all = batches(crate::SCHEMA_SQL);
        assert!(all.len() > 20, "only {} batches", all.len());
        assert!(all.iter().all(|b| !b.lines().any(|l| l.trim() == "GO")));
    }
}
