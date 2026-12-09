//! An encrypted volume's key record, and what happens when it is not what
//! the PIN expects (issue #91): the port of `tests/test_key_record.py`, case
//! for case and name for name.
//!
//! The key record is the five `volume` columns a mount needs besides the
//! PIN: volume_id, root_node_id, enc_mode, wrapped_key, wrap_nonce. Lose or
//! change any of them and the volume's content is gone for good. So the
//! file keeps it twice (volume_key), guards the volume row against any
//! statement that does not go through the copy, tells damage apart from a
//! wrong PIN, and can put a record back from the copy or from an export.

use std::path::{Path, PathBuf};
use std::process::{Command, Output, Stdio};
use std::sync::atomic::{AtomicU32, Ordering};
use std::time::{Duration, Instant};

use aloelite_core::crypto::EncMode;
use aloelite_core::db::Db;
use aloelite_core::errors::FsError;
use aloelite_core::keyrecord;
use aloelite_core::ops::{self, MountOptions};
use aloelite_core::types::VolumeId;

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

const PIN: &[u8] = b"1234";
const NEW_PIN: &[u8] = b"5678";
const SECRET: &[u8] = b"top secret plaintext";
const KEY_RECORD: &str = "volume_id, root_node_id, enc_mode, hex(wrapped_key), hex(wrap_nonce)";

/// How long the two writers of the soak run.
const SOAK: Duration = Duration::from_secs(4);

/// What the raw statements below do to one encrypted volume's row. Every
/// one of them is refused by the schema as written ([`GUARDS`]); [`damage`]
/// runs them the way a bad page write would, past the guards.
const BIT_FLIPS: &[(&str, &str)] = &[
    (
        "wrap_nonce_bit",
        "UPDATE volume SET wrap_nonce = CAST(\
         iif(substr(wrap_nonce, 1, 1) = x'00', x'01', x'00') || substr(wrap_nonce, 2) AS BLOB)",
    ),
    ("wrapped_key_bit", WRAPPED_KEY_BIT),
];
const WRAPPED_KEY_BIT: &str = "UPDATE volume SET wrapped_key = CAST(\
     iif(substr(wrapped_key, 1, 1) = x'00', x'01', x'00') || substr(wrapped_key, 2) AS BLOB)";
const MALFORMED: &[(&str, &str)] = &[
    ("wrap_nonce_null", "UPDATE volume SET wrap_nonce = NULL"),
    ("wrapped_key_null", WRAPPED_KEY_NULL),
    (
        "wrapped_key_short",
        "UPDATE volume SET wrapped_key = substr(wrapped_key, 1, 10)",
    ),
];
const WRAPPED_KEY_NULL: &str = "UPDATE volume SET wrapped_key = NULL";
const ENC_MODE_NONE: &str = "UPDATE volume SET enc_mode = 'none'";
/// Besides [`BIT_FLIPS`] and [`MALFORMED`]. The root becomes a second node
/// of the same volume.
const OTHER_DAMAGE: &[(&str, &str)] = &[
    ("enc_mode_none", ENC_MODE_NONE),
    ("enc_mode_other", "UPDATE volume SET enc_mode = 'random'"),
    (
        "root_node_id",
        "UPDATE volume SET root_node_id = \
         (SELECT node_id FROM node WHERE node_id <> volume.root_node_id LIMIT 1)",
    ),
];
/// Refused like every damage case, and not one of them: nothing puts a
/// volume's id back.
const VOLUME_ID: (&str, &str) = ("volume_id", "UPDATE volume SET volume_id = 'another-id'");
const GUARDS: &[&str] = &["volume_guard_id", "volume_guard_key"];

/// Every way the tests damage a key record.
fn damage_cases() -> impl Iterator<Item = &'static (&'static str, &'static str)> {
    BIT_FLIPS.iter().chain(MALFORMED).chain(OTHER_DAMAGE)
}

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

fn open(path: &Path) -> Db {
    aloelite_store::file::open(path).unwrap()
}

/// (path, volume id) of a file with one encrypted volume holding SECRET at
/// /secret.txt.
fn vault(label: &str) -> (PathBuf, VolumeId) {
    let path = scratch(label).join("vault.fs");
    let mut db = open(&path);
    let v = ops::create_volume(
        &mut db,
        Some("vault"),
        1 << 20,
        Some(PIN),
        EncMode::Convergent,
    )
    .unwrap();
    let m = ops::mount(&mut db, &v.id, &with_pin(PIN)).unwrap();
    ops::create_container(&mut db, &m, "/dir", Default::default()).unwrap();
    ops::create_entry(&mut db, &m, "/secret.txt", Some(SECRET), Default::default()).unwrap();
    ops::unmount(&mut db, &m).unwrap();
    (path, v.id)
}

/// Every row of one query, its columns joined, read as any SQLite client
/// would read them.
fn rows(path: &Path, sql: &str) -> Vec<String> {
    let conn = rusqlite::Connection::open(path).unwrap();
    let mut stmt = conn.prepare(sql).unwrap();
    let n = stmt.column_count();
    let found = stmt
        .query_map([], |r| {
            Ok((0..n)
                .map(|i| {
                    r.get::<_, rusqlite::types::Value>(i).map(|v| match v {
                        rusqlite::types::Value::Text(t) => t,
                        rusqlite::types::Value::Integer(i) => i.to_string(),
                        other => format!("{other:?}"),
                    })
                })
                .collect::<Result<Vec<_>, _>>()?
                .join("|"))
        })
        .unwrap();
    found.map(Result::unwrap).collect()
}

fn key_records(path: &Path) -> Vec<String> {
    rows(
        path,
        &format!("SELECT {KEY_RECORD} FROM volume ORDER BY volume_id"),
    )
}

/// Run one statement on the file as any SQLite client could.
fn raw(path: &Path, statement: &str) -> rusqlite::Result<usize> {
    rusqlite::Connection::open(path)?.execute(statement, [])
}

/// Change the file the way a bad page write would: no guard sees it. The
/// next open puts the guards back; the damage stays.
fn damage(path: &Path, statement: &str) {
    let conn = rusqlite::Connection::open(path).unwrap();
    for guard in GUARDS {
        conn.execute(&format!("DROP TRIGGER IF EXISTS {guard}"), [])
            .unwrap();
    }
    conn.execute(statement, []).unwrap();
}

fn reads_secret(path: &Path, vid: &VolumeId, pin: &[u8]) -> bool {
    let mut db = open(path);
    let m = ops::mount(&mut db, vid, &with_pin(pin)).unwrap();
    let read = ops::read_all(&mut db, &m, "/secret.txt").unwrap();
    ops::unmount(&mut db, &m).unwrap();
    read == SECRET
}

fn health(db: &mut Db) -> Vec<(String, String)> {
    ops::health_check(db)
        .unwrap()
        .into_iter()
        .map(|a| (a.kind, a.id))
        .collect()
}

fn damaged(vid: &VolumeId) -> Vec<(String, String)> {
    vec![("key_record_damaged".to_owned(), vid.0.clone())]
}

/// Whether `result` is the refusal a damaged key record gets: `corrupt`,
/// saying so, and never `bad_key`.
fn is_damage<T: std::fmt::Debug>(result: Result<T, FsError>, saying: &str) -> bool {
    matches!(result, Err(FsError::Corrupt { ref msg }) if msg.contains(saying))
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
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

/// The command on `file` with the PIN in `pin_file`, run to its end.
fn run(file: &Path, pin_file: &Path, args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_aloelite"))
        .args(["--pin-file", pin_file.to_str().unwrap()])
        .args(["-f", file.to_str().unwrap()])
        .args(args)
        .env_remove("ALOELITE_FILE")
        .stdin(Stdio::null())
        .output()
        .unwrap()
}

fn stderr(out: &Output) -> String {
    String::from_utf8_lossy(&out.stderr).into_owned()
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
// the key record does not change under use
// ---------------------------------------------------------------------------

#[test]
fn key_record_survives_two_writers_prunes_and_a_kill() {
    let dir = scratch("soak");
    let file = dir.join("drive.fs");
    let mut db = open(&file);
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
    let created = key_records(&file);
    let big = dir.join("big.bin");
    std::fs::write(&big, vec![b'x'; 1 << 20]).unwrap();

    let until = Instant::now() + SOAK;
    let name = file.to_str().unwrap();
    std::thread::scope(|s| {
        s.spawn(|| writer(name, "keep", &big, until));
        s.spawn(|| writer(name, "stage", &big, until));
    });

    assert_eq!(key_records(&file), created);
    assert_eq!(health(&mut db), []);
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
fn an_empty_pin_is_refused_at_create() {
    let mut db = open(&scratch("empty").join("e.fs"));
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
fn an_empty_new_pin_is_refused_at_change() {
    let (path, vid) = vault("change");
    let mut db = open(&path);
    assert!(ops::change_pin(&mut db, &vid, PIN, b"").is_err());
    let m = ops::mount(&mut db, &vid, &with_pin(PIN)).unwrap();
    ops::unmount(&mut db, &m).unwrap();
}

#[test]
fn cli_refuses_an_empty_pin_file() {
    let dir = scratch("cli");
    let file = dir.join("c.fs");
    let mut db = open(&file);
    let empty = dir.join("empty.pin");
    std::fs::write(&empty, b"\n").unwrap();
    let out = run(&file, &empty, &["volume", "create", "vault"]);
    assert_eq!(out.status.code(), Some(1));
    assert!(
        stderr(&out).contains("the PIN is empty"),
        "{}",
        stderr(&out)
    );
    assert!(ops::list_volumes(&mut db).unwrap().is_empty());
}

#[test]
fn cli_says_when_a_wrong_pin_was_empty() {
    let (path, _) = vault("emptywrong");
    let empty = path.with_file_name("empty.pin");
    std::fs::write(&empty, b"").unwrap();
    let out = run(&path, &empty, &["pin", "check"]);
    assert_eq!(out.status.code(), Some(1));
    let err = stderr(&out);
    assert!(
        err.contains("wrong PIN") && err.contains("the PIN is empty"),
        "{err}"
    );
}

// ---------------------------------------------------------------------------
// a damaged key record is not a wrong PIN
// ---------------------------------------------------------------------------

#[test]
fn a_damaged_key_record_is_told_apart_from_a_wrong_pin() {
    for (case, statement) in BIT_FLIPS {
        let (path, vid) = vault(case);
        damage(&path, statement);
        let mut db = open(&path);
        let said = "key record damaged";
        assert!(
            is_damage(ops::mount(&mut db, &vid, &with_pin(PIN)), said),
            "{case}"
        );
        assert!(
            is_damage(ops::change_pin(&mut db, &vid, PIN, NEW_PIN), said),
            "{case}"
        );
        assert!(
            is_damage(ops::export_key_record(&mut db, &vid), said),
            "{case}"
        );
    }
}

#[test]
fn a_malformed_key_record_is_told_apart_from_a_wrong_pin() {
    for (case, statement) in MALFORMED {
        let (path, vid) = vault(case);
        damage(&path, statement);
        let mut db = open(&path);
        let refused = ops::mount(&mut db, &vid, &with_pin(PIN));
        assert!(is_damage(refused, "key record damaged"), "{case}");
    }
}

#[test]
fn a_wrong_pin_on_a_whole_key_record_is_still_a_wrong_pin() {
    let (path, vid) = vault("wrong");
    let mut db = open(&path);
    let refused = ops::mount(&mut db, &vid, &with_pin(b"nope"));
    assert!(matches!(refused, Err(FsError::BadKey)), "{refused:?}");
}

#[test]
fn health_check_names_a_damaged_key_record() {
    for (case, statement) in damage_cases() {
        let (path, vid) = vault(case);
        assert_eq!(health(&mut open(&path)), [], "{case}");
        damage(&path, statement);
        assert_eq!(health(&mut open(&path)), damaged(&vid), "{case}");
    }
}

#[test]
fn a_damaged_copy_does_not_stop_a_mount_and_is_reported() {
    let (path, vid) = vault("copy");
    damage(&path, "UPDATE volume_key SET root_node_id = 'gone'");
    // the volume row still matches the checksum
    assert!(reads_secret(&path, &vid, PIN));
    let mut db = open(&path);
    assert_eq!(health(&mut db), damaged(&vid));
    ops::restore_key_record(&mut db, &vid, PIN, None).unwrap();
    assert_eq!(health(&mut db), []);
}

// ---------------------------------------------------------------------------
// the schema refuses a key record that does not go through its copy
// ---------------------------------------------------------------------------

#[test]
fn schema_refuses_a_change_no_operation_makes() {
    for (case, statement) in damage_cases().chain([&VOLUME_ID]) {
        let (path, _) = vault(case);
        let before = key_records(&path);
        assert!(raw(&path, statement).is_err(), "{case}: the statement ran");
        assert_eq!(key_records(&path), before, "{case}");
    }
}

#[test]
fn schema_refuses_a_key_on_a_plain_volume() {
    let path = scratch("plain").join("plain.fs");
    ops::create_volume(
        &mut open(&path),
        Some("plain"),
        1 << 20,
        None,
        EncMode::None,
    )
    .unwrap();
    for statement in [
        "UPDATE volume SET enc_mode = 'convergent'",
        "UPDATE volume SET wrapped_key = zeroblob(48), wrap_nonce = zeroblob(12)",
    ] {
        assert!(raw(&path, statement).is_err(), "{statement}");
    }
}

#[test]
fn an_encrypted_volume_marked_plain_does_not_serve_ciphertext() {
    let (path, vid) = vault("marked");
    damage(&path, ENC_MODE_NONE);
    let mut db = open(&path);
    // before the copy: the mount opened without a PIN and the read returned
    // the stored ciphertext as the file's content, with no error
    let said = "marked unencrypted";
    assert!(is_damage(
        ops::mount(&mut db, &vid, &MountOptions::default()),
        said
    ));
    assert!(is_damage(ops::mount(&mut db, &vid, &with_pin(PIN)), said));
}

// ---------------------------------------------------------------------------
// putting a key record back: the file's own copy, or an export
// ---------------------------------------------------------------------------

#[test]
fn repair_puts_the_copy_back() {
    for (case, statement) in damage_cases() {
        let (path, vid) = vault(case);
        let created = key_records(&path);
        damage(&path, statement);
        let mut db = open(&path);
        let refused = ops::restore_key_record(&mut db, &vid, b"nope", None);
        assert!(
            matches!(refused, Err(FsError::BadKey)),
            "{case}: {refused:?}"
        );
        ops::restore_key_record(&mut db, &vid, PIN, None).expect(case);
        assert_eq!(health(&mut db), [], "{case}");
        drop(db);
        assert_eq!(key_records(&path), created, "{case}");
        assert!(reads_secret(&path, &vid, PIN), "{case}");
    }
}

#[test]
fn import_puts_an_export_back_when_both_copies_are_gone() {
    let (path, vid) = vault("import");
    let created = key_records(&path);
    let export = ops::export_key_record(&mut open(&path), &vid).unwrap();
    damage(&path, WRAPPED_KEY_BIT);
    damage(&path, "DELETE FROM volume_key");
    let mut db = open(&path);
    // the row is whole, and wrong
    let refused = ops::restore_key_record(&mut db, &vid, PIN, None);
    assert!(matches!(refused, Err(FsError::BadKey)), "{refused:?}");
    let refused = ops::restore_key_record(&mut db, &vid, b"nope", Some(&export));
    assert!(matches!(refused, Err(FsError::BadKey)), "{refused:?}");
    ops::restore_key_record(&mut db, &vid, PIN, Some(&export)).unwrap();
    assert_eq!(health(&mut db), []);
    drop(db);
    assert_eq!(key_records(&path), created);
    assert!(reads_secret(&path, &vid, PIN));
}

#[test]
fn an_export_is_a_checked_document() {
    let (path, vid) = vault("document");
    let mut db = open(&path);
    let export = ops::export_key_record(&mut db, &vid).unwrap();
    let other = ops::create_volume(
        &mut db,
        Some("other"),
        1 << 20,
        Some(PIN),
        EncMode::Convergent,
    )
    .unwrap();
    let plain = ops::create_volume(&mut db, Some("plain"), 1 << 20, None, EncMode::None).unwrap();
    let record = keyrecord::decode(&export).unwrap();
    assert_eq!(record.volume_id, vid.0);
    assert_eq!(keyrecord::encode(&record), export);

    let refused = |db: &mut Db, volume: &VolumeId, doc: &[u8], saying: &str| {
        let got = ops::restore_key_record(db, volume, PIN, Some(doc));
        assert!(
            matches!(got, Err(FsError::Usage(ref why)) if why.contains(saying)),
            "{saying}: {got:?}"
        );
    };
    let edited = String::from_utf8(export.clone())
        .unwrap()
        .replace("convergent", "random");
    refused(&mut db, &vid, edited.as_bytes(), "checksum");
    refused(&mut db, &vid, b"1234", "not a key export");
    refused(&mut db, &other.id, &export, "of volume");
    assert!(matches!(
        ops::export_key_record(&mut db, &plain.id),
        Err(FsError::EncryptionRequired { .. })
    ));
    assert!(matches!(
        ops::export_key_record(&mut db, &VolumeId("no-such-volume".to_owned())),
        Err(FsError::NotFound { .. })
    ));
    drop(db);
    assert!(reads_secret(&path, &vid, PIN));
}

#[test]
fn an_export_from_before_a_pin_change_brings_the_old_pin_back() {
    let (path, vid) = vault("oldpin");
    let mut db = open(&path);
    let export = ops::export_key_record(&mut db, &vid).unwrap();
    ops::change_pin(&mut db, &vid, PIN, NEW_PIN).unwrap();
    let refused = ops::mount(&mut db, &vid, &with_pin(PIN));
    assert!(matches!(refused, Err(FsError::BadKey)), "{refused:?}");
    ops::restore_key_record(&mut db, &vid, PIN, Some(&export)).unwrap();
    let refused = ops::mount(&mut db, &vid, &with_pin(NEW_PIN));
    assert!(matches!(refused, Err(FsError::BadKey)), "{refused:?}");
    drop(db);
    assert!(reads_secret(&path, &vid, PIN));
}

// ---------------------------------------------------------------------------
// the key log
// ---------------------------------------------------------------------------

#[test]
fn every_write_of_the_key_record_is_logged() {
    let (path, vid) = vault("log");
    let mut db = open(&path);
    let export = ops::export_key_record(&mut db, &vid).unwrap();
    ops::change_pin(&mut db, &vid, PIN, NEW_PIN).unwrap();
    // refused: nothing to log
    assert!(ops::change_pin(&mut db, &vid, PIN, NEW_PIN).is_err());
    ops::restore_key_record(&mut db, &vid, PIN, Some(&export)).unwrap();
    let events = ops::list_key_events(&mut db, &vid).unwrap();
    let ops_logged: Vec<&str> = events.iter().map(|e| e.op.as_str()).collect();
    assert_eq!(ops_logged, ["create", "change_pin", "restore"]);
    assert_eq!(events[0].checksum, events[2].checksum);
    assert_ne!(events[0].checksum, events[1].checksum);
    assert_eq!(
        events[0].checksum,
        hex(&keyrecord::decode(&export).unwrap().digest())
    );
    for e in &events {
        assert!(
            e.actor.as_deref().unwrap_or("").starts_with("rust/"),
            "{e:?}"
        );
    }
    assert!(
        events
            .windows(2)
            .all(|w| w[0].created_at <= w[1].created_at)
    );
    let plain = ops::create_volume(&mut db, Some("plain"), 1 << 20, None, EncMode::None).unwrap();
    assert!(ops::list_key_events(&mut db, &plain.id).unwrap().is_empty());
}

#[test]
fn delete_volume_takes_the_copy_and_the_log_with_it() {
    let (path, vid) = vault("delete");
    ops::delete_volume(&mut open(&path), &vid, true).unwrap();
    assert_eq!(rows(&path, "SELECT count(*) FROM volume_key"), ["0"]);
    assert_eq!(rows(&path, "SELECT count(*) FROM key_event"), ["0"]);
}

#[test]
fn a_volume_from_before_the_copy_is_adopted_at_its_first_mount() {
    let (path, vid) = vault("adopt");
    // as an era-5 file has it
    damage(&path, "DELETE FROM volume_key");
    let mut db = open(&path);
    assert_eq!(health(&mut db), []);
    let refused = ops::mount(&mut db, &vid, &with_pin(b"nope"));
    assert!(matches!(refused, Err(FsError::BadKey)), "{refused:?}");
    assert_eq!(rows(&path, "SELECT count(*) FROM volume_key"), ["0"]);
    let m = ops::mount(&mut db, &vid, &with_pin(PIN)).unwrap();
    ops::unmount(&mut db, &m).unwrap();
    let events = ops::list_key_events(&mut db, &vid).unwrap();
    let ops_logged: Vec<&str> = events.iter().map(|e| e.op.as_str()).collect();
    assert_eq!(ops_logged, ["create", "adopt"]);
    drop(db);
    assert_eq!(
        rows(&path, &format!("SELECT {KEY_RECORD} FROM volume_key")),
        key_records(&path)
    );
    damage(&path, WRAPPED_KEY_BIT);
    let refused = ops::mount(&mut open(&path), &vid, &with_pin(PIN));
    assert!(
        matches!(refused, Err(FsError::Corrupt { .. })),
        "{refused:?}"
    );
}

// ---------------------------------------------------------------------------
// the CLI: key export, import, repair, log
// ---------------------------------------------------------------------------

#[test]
fn cli_key_export_import_repair_and_log() {
    let (path, vid) = vault("clikey");
    let pin = path.with_file_name("pin");
    std::fs::write(&pin, b"1234\n").unwrap();
    let wrong = path.with_file_name("wrong");
    std::fs::write(&wrong, b"nope\n").unwrap();
    let out = path.with_file_name("vault.key");
    let ok = |args: &[&str]| run(&path, &pin, args).status.code() == Some(0);

    assert!(ok(&["key", "export", out.to_str().unwrap()]));
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = std::fs::metadata(&out).unwrap().permissions().mode();
        assert_eq!(mode & 0o777, 0o600);
    }
    let printed = run(&path, &pin, &["key", "export"]);
    assert_eq!(printed.status.code(), Some(0));
    assert_eq!(printed.stdout, std::fs::read(&out).unwrap());

    damage(&path, WRAPPED_KEY_BIT);
    let check = run(&path, &pin, &["pin", "check"]);
    let err = stderr(&check);
    assert_eq!(check.status.code(), Some(1));
    assert!(
        err.contains("key record damaged") && !err.contains("wrong PIN"),
        "{err}"
    );
    let repair = run(&path, &wrong, &["key", "repair"]);
    let err = stderr(&repair);
    assert_eq!(repair.status.code(), Some(1));
    assert!(
        err.contains("wrong PIN") && err.contains("nothing was changed"),
        "{err}"
    );
    assert!(ok(&["key", "repair"]));
    assert!(ok(&["pin", "check"]));

    damage(&path, WRAPPED_KEY_NULL);
    damage(&path, "DELETE FROM volume_key");
    let repair = run(&path, &pin, &["key", "repair"]);
    assert_eq!(repair.status.code(), Some(1));
    assert!(stderr(&repair).contains("corrupt"), "{}", stderr(&repair));
    assert!(ok(&["key", "import", out.to_str().unwrap()]));
    assert!(reads_secret(&path, &vid, PIN));

    let log = run(&path, &pin, &["key", "log"]);
    assert_eq!(log.status.code(), Some(0));
    let logged = String::from_utf8(log.stdout).unwrap();
    let ops_logged: Vec<&str> = logged
        .lines()
        .map(|line| line.split_whitespace().nth(2).unwrap())
        .collect();
    assert_eq!(ops_logged, ["create", "restore", "restore"]);
}
