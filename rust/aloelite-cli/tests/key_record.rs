//! An encrypted volume's key record, and what happens when it is not what
//! the PIN expects (issue #91): the port of `tests/test_key_record.py`, case
//! for case and name for name.
//!
//! The key record is the five `volume` columns a mount needs besides the
//! PIN: volume_id, root_node_id, enc_mode, wrapped_key, wrap_nonce. Lose or
//! change any of them and the volume's content is gone for good.
//!
//! Every test states what SHOULD hold. The ignored ones do not hold today:
//! they characterize the issue ahead of a fix, and each `#[ignore]` comes
//! off with its fix. To see them fail:
//!
//! ```text
//! cargo test -p aloelite-cli --test key_record -- --ignored
//! ```

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU32, Ordering};
use std::time::{Duration, Instant};

use aloelite_core::crypto::EncMode;
use aloelite_core::db::Db;
use aloelite_core::errors::FsError;
use aloelite_core::ops::{self, MountOptions};
use aloelite_core::types::VolumeId;

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

const PIN: &[u8] = b"1234";
const SECRET: &[u8] = b"top secret plaintext";
const KEY_RECORD: &str = "volume_id, root_node_id, enc_mode, hex(wrapped_key), hex(wrap_nonce)";

/// How long the two writers of the soak run.
const SOAK: Duration = Duration::from_secs(4);

/// One bit of the record changed: only a checksum kept apart can tell.
const DAMAGE: &[(&str, &str)] = &[
    (
        "wrapped_key_bit",
        "UPDATE volume SET wrapped_key = \
         iif(substr(wrapped_key, 1, 1) = x'00', x'01', x'00') || substr(wrapped_key, 2)",
    ),
    (
        "wrap_nonce_bit",
        "UPDATE volume SET wrap_nonce = \
         iif(substr(wrap_nonce, 1, 1) = x'00', x'01', x'00') || substr(wrap_nonce, 2)",
    ),
];

/// A record that is not one at all: visible without any checksum.
const MALFORMED: &[(&str, &str)] = &[
    ("wrapped_key_null", "UPDATE volume SET wrapped_key = NULL"),
    (
        "wrapped_key_short",
        "UPDATE volume SET wrapped_key = substr(wrapped_key, 1, 10)",
    ),
    ("wrap_nonce_null", "UPDATE volume SET wrap_nonce = NULL"),
];

/// What no operation ever does to an encrypted volume's row, besides
/// [`MALFORMED`]. `other` is a second node of the same volume.
const NEVER_LEGAL: &[(&str, &str)] = &[
    ("enc_mode_none", ENC_MODE_NONE),
    ("volume_id", "UPDATE volume SET volume_id = 'another-id'"),
    (
        "root_node_id",
        "UPDATE volume SET root_node_id = \
         (SELECT node_id FROM node WHERE node_id <> volume.root_node_id LIMIT 1)",
    ),
];
const ENC_MODE_NONE: &str = "UPDATE volume SET enc_mode = 'none'";

// ---------------------------------------------------------------------------
// depth: fixtures and helpers
// ---------------------------------------------------------------------------

static SEQ: AtomicU32 = AtomicU32::new(0);

fn scratch(label: &str) -> PathBuf {
    let n = SEQ.fetch_add(1, Ordering::Relaxed);
    let dir = std::env::temp_dir().join(format!("aloelite-key-{label}-{}-{n}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn with_pin(pin: &[u8]) -> MountOptions<'_> {
    MountOptions {
        pin: Some(pin),
        ..MountOptions::default()
    }
}

/// A file with one encrypted volume holding SECRET at /secret.txt.
fn vault(label: &str) -> (Db, VolumeId) {
    let mut db = aloelite_store::file::open(scratch(label).join("vault.fs")).unwrap();
    let v = ops::create_volume(
        &mut db,
        Some("vault"),
        1 << 20,
        Some(PIN),
        EncMode::Convergent,
    )
    .unwrap();
    let m = ops::mount(&mut db, &v.id, &with_pin(PIN)).unwrap();
    ops::create_entry(&mut db, &m, "/secret.txt", Some(SECRET), Default::default()).unwrap();
    ops::create_entry(&mut db, &m, "/other.txt", Some(b"x"), Default::default()).unwrap();
    ops::unmount(&mut db, &m).unwrap();
    (db, v.id)
}

fn key_records(db: &Db) -> Vec<String> {
    let mut stmt = db
        .connection()
        .prepare(&format!(
            "SELECT {KEY_RECORD} FROM volume ORDER BY volume_id"
        ))
        .unwrap();
    let rows = stmt
        .query_map([], |r| {
            Ok((0..5)
                .map(|i| r.get::<_, Option<String>>(i).map(Option::unwrap_or_default))
                .collect::<Result<Vec<_>, _>>()?
                .join("|"))
        })
        .unwrap();
    rows.map(Result::unwrap).collect()
}

/// Run one statement on the file as any SQLite client could.
fn raw(db: &Db, statement: &str) -> rusqlite::Result<usize> {
    db.connection().execute(statement, [])
}

fn aloelite(file: &str, volume: &str, args: &[&str]) -> Command {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_aloelite"));
    cmd.args(["-f", file, "-v", volume, "--pin-env", "ALOE_PIN"])
        .args(args)
        .env("ALOE_PIN", "1234")
        .env_remove("ALOELITE_FILE")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    cmd
}

/// One writer of the soak: puts, removes and prunes in its own volume, each
/// a process of its own, and kills every seventh put while it runs.
fn writer(file: &str, volume: &str, big: &Path, until: Instant) {
    let big = big.to_str().unwrap();
    let mut i = 0u32;
    while Instant::now() < until {
        i += 1;
        let path = format!("/d{}/f{}", i % 5, i % 11);
        let mut put = aloelite(file, volume, &["put", big, &path])
            .spawn()
            .unwrap();
        if i.is_multiple_of(7) {
            std::thread::sleep(Duration::from_millis(u64::from(i % 40)));
            put.kill().unwrap();
        }
        put.wait().unwrap();
        if i.is_multiple_of(3) {
            let gone = format!("/d{}/f{}", i % 5, (i + 4) % 11);
            aloelite(file, volume, &["rm", &gone]).status().unwrap();
        }
        if i.is_multiple_of(5) {
            aloelite(file, volume, &["prune"]).status().unwrap();
        }
    }
}

// ---------------------------------------------------------------------------
// the key record does not change under use (holds today)
// ---------------------------------------------------------------------------

#[test]
fn key_record_survives_two_writers_prunes_and_a_kill() {
    let dir = scratch("soak");
    let file = dir.join("drive.fs");
    let mut db = aloelite_store::file::open(&file).unwrap();
    for (name, keep) in [("keep", -1), ("stage", 0)] {
        let v = ops::create_volume(&mut db, Some(name), 1 << 16, Some(PIN), EncMode::Convergent)
            .unwrap();
        ops::set_retention_on_delete(&mut db, &v.id, keep).unwrap();
        let m = ops::mount(&mut db, &v.id, &with_pin(PIN)).unwrap();
        for d in 0..5 {
            ops::create_container(&mut db, &m, &format!("/d{d}"), Default::default()).unwrap();
        }
        ops::unmount(&mut db, &m).unwrap();
    }
    let created = key_records(&db);
    let big = dir.join("big.bin");
    std::fs::write(&big, vec![b'x'; 1 << 20]).unwrap();

    let until = Instant::now() + SOAK;
    let file = file.to_str().unwrap();
    std::thread::scope(|s| {
        s.spawn(|| writer(file, "keep", &big, until));
        s.spawn(|| writer(file, "stage", &big, until));
    });

    assert_eq!(key_records(&db), created);
    for v in ops::list_volumes(&mut db).unwrap() {
        // the killed writers left their mounts behind
        let opts = MountOptions {
            allow_overlap: true,
            ..with_pin(PIN)
        };
        let m = ops::mount(&mut db, &v.id, &opts).unwrap();
        ops::unmount(&mut db, &m).unwrap();
    }
}

// ---------------------------------------------------------------------------
// an empty PIN (what a spent pipe or an empty --pin-file reads as)
// ---------------------------------------------------------------------------

#[test]
#[ignore = "issue #91: not built yet"]
fn an_empty_pin_is_refused_at_create() {
    let mut db = aloelite_store::file::open(scratch("empty").join("e.fs")).unwrap();
    let made = ops::create_volume(
        &mut db,
        Some("vault"),
        1 << 20,
        Some(b""),
        EncMode::Convergent,
    );
    assert!(made.is_err());
    assert!(ops::list_volumes(&mut db).unwrap().is_empty());
}

#[test]
#[ignore = "issue #91: not built yet"]
fn an_empty_new_pin_is_refused_at_change() {
    let (mut db, vid) = vault("change");
    assert!(ops::change_pin(&mut db, &vid, PIN, b"").is_err());
    let m = ops::mount(&mut db, &vid, &with_pin(PIN)).unwrap();
    ops::unmount(&mut db, &m).unwrap();
}

#[test]
#[ignore = "issue #91: not built yet"]
fn cli_refuses_an_empty_pin_file() {
    let dir = scratch("cli");
    let file = dir.join("c.fs");
    let mut db = aloelite_store::file::open(&file).unwrap();
    let empty = dir.join("empty.pin");
    std::fs::write(&empty, b"\n").unwrap();
    let status = Command::new(env!("CARGO_BIN_EXE_aloelite"))
        .args(["--pin-file", empty.to_str().unwrap()])
        .args(["-f", file.to_str().unwrap(), "volume", "create", "vault"])
        .env_remove("ALOELITE_FILE")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .unwrap();
    assert!(!status.success());
    assert!(ops::list_volumes(&mut db).unwrap().is_empty());
}

// ---------------------------------------------------------------------------
// a damaged key record is not a wrong PIN
// ---------------------------------------------------------------------------

#[test]
#[ignore = "issue #91: not built yet"]
fn a_damaged_key_record_is_told_apart_from_a_wrong_pin() {
    for (case, statement) in DAMAGE {
        let (mut db, vid) = vault(case);
        raw(&db, statement).unwrap();
        let refused = ops::mount(&mut db, &vid, &with_pin(PIN)).expect_err(case);
        assert!(!matches!(refused, FsError::BadKey), "{case}: {refused}");
    }
}

#[test]
#[ignore = "issue #91: not built yet"]
fn a_malformed_key_record_is_told_apart_from_a_wrong_pin() {
    for (case, statement) in MALFORMED {
        let (mut db, vid) = vault(case);
        raw(&db, statement).unwrap();
        let refused = ops::mount(&mut db, &vid, &with_pin(PIN)).expect_err(case);
        assert!(!matches!(refused, FsError::BadKey), "{case}: {refused}");
    }
}

#[test]
#[ignore = "issue #91: not built yet"]
fn health_check_names_a_malformed_key_record() {
    for (case, statement) in MALFORMED {
        let (mut db, vid) = vault(case);
        raw(&db, statement).unwrap();
        let named: Vec<String> = ops::health_check(&mut db)
            .unwrap()
            .into_iter()
            .map(|a| a.id)
            .collect();
        assert_eq!(named, std::slice::from_ref(&vid.0), "{case}");
    }
}

// ---------------------------------------------------------------------------
// the schema refuses what no operation ever does
// ---------------------------------------------------------------------------

#[test]
#[ignore = "issue #91: not built yet"]
fn schema_refuses_a_change_no_operation_makes() {
    for (case, statement) in MALFORMED.iter().chain(NEVER_LEGAL) {
        let (db, _) = vault(case);
        let before = key_records(&db);
        assert!(raw(&db, statement).is_err(), "{case}: the statement ran");
        assert_eq!(key_records(&db), before, "{case}");
    }
}

#[test]
#[ignore = "issue #91: not built yet"]
fn an_encrypted_volume_marked_plain_does_not_serve_ciphertext() {
    let (mut db, vid) = vault("plain");
    raw(&db, ENC_MODE_NONE).unwrap();
    // today: the mount opens without a PIN and the read returns the stored
    // ciphertext as the file's content, with no error
    let read = ops::mount(&mut db, &vid, &MountOptions::default())
        .and_then(|m| ops::read_all(&mut db, &m, "/secret.txt"));
    assert!(read.is_err(), "read {:?}", read.unwrap());
}

#[test]
#[ignore = "issue #91: not built yet"]
fn deep_verify_reports_ciphertext_in_a_volume_marked_plain() {
    let (mut db, vid) = vault("verify");
    raw(&db, ENC_MODE_NONE).unwrap();
    // refusing the mount is as good
    if let Ok(m) = ops::mount(&mut db, &vid, &MountOptions::default()) {
        let report = ops::verify(&mut db, &m, true).unwrap();
        assert!(!report.problems.is_empty());
    }
}
