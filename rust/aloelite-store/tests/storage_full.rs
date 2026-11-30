//! A drive that may not grow (`PRAGMA max_page_count`, as the drive
//! manager's size limit sets it): the Rust side of
//! tests/test_storage_full.py's write refused at its commit.
#![cfg(not(all(target_arch = "wasm32", target_os = "unknown")))]

use aloelite_core::crypto::EncMode;
use aloelite_core::ops::{self, MountOptions};
use aloelite_core::types::{Ownership, WriteMode};
use aloelite_store::file;

const LIMIT: i64 = 2 * 1024 * 1024;

fn scratch(name: &str) -> std::path::PathBuf {
    let mut p = std::env::temp_dir();
    p.push(format!("aloelite-store-{name}-{}.fs", std::process::id()));
    let _ = std::fs::remove_file(&p);
    p
}

fn noise(len: usize, seed: u64) -> Vec<u8> {
    // not deduplicable: every file different
    let mut x = seed
        .wrapping_mul(6364136223846793005)
        .wrapping_add(1442695040888963407);
    (0..len)
        .map(|_| {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
            x as u8
        })
        .collect()
}

/// A write shorter than a chunk stores nothing until it is closed, so it is
/// the commit that fails. The lock it took goes with it: left standing,
/// the entry could not be written by anyone else until the lock's ttl
/// lapsed, nor removed at all (a FOREIGN KEY failure on the lock row).
#[test]
fn a_write_refused_at_its_commit_does_not_leave_the_entry_locked() {
    let path = scratch("full-commit");
    let mut db = file::open(&path).unwrap();
    let volume =
        ops::create_volume(&mut db, Some("main"), 1 << 20, None, EncMode::Convergent).unwrap();
    let page: i64 = db
        .connection()
        .query_row("PRAGMA page_size", [], |r| r.get(0))
        .unwrap();
    db.connection()
        .query_row(
            &format!("PRAGMA max_page_count={}", LIMIT / page),
            [],
            |_| Ok(()),
        )
        .unwrap();
    let mount = ops::mount(&mut db, &volume.id, &MountOptions::default()).unwrap();
    ops::create_entry(
        &mut db,
        &mount,
        "/was",
        Some(b"here before"),
        Ownership::NONE,
    )
    .unwrap();
    let mut filled = false;
    for i in 0..64 {
        let put = ops::create_entry(
            &mut db,
            &mount,
            &format!("/small{i}"),
            Some(&noise(60_000, i)),
            Ownership::NONE,
        );
        if put.is_err() {
            filled = true;
            break;
        }
    }
    assert!(filled, "the drive never filled");

    for (i, p) in ["/new", "/was"].iter().enumerate() {
        let mut d = ops::open_write(&mut db, &mount, p, WriteMode::Truncate, None).unwrap();
        d.write(&mut db, &noise(60_000, 100 + i as u64)).unwrap();
        let closed = d.close(&mut db);
        assert!(closed.is_err(), "{p}: the commit should not fit");
    }
    assert_eq!(
        ops::read_all(&mut db, &mount, "/was").unwrap(),
        b"here before"
    );
    assert_eq!(ops::read_all(&mut db, &mount, "/new").unwrap(), b"");
    // another mount may write it: not LockHeld
    let other = ops::mount(
        &mut db,
        &volume.id,
        &MountOptions {
            allow_overlap: true,
            ..Default::default()
        },
    )
    .unwrap();
    let mut d = ops::open_write(&mut db, &other, "/was", WriteMode::Truncate, None).unwrap();
    d.write(&mut db, b"another writer").unwrap();
    d.close(&mut db).unwrap();
    assert_eq!(
        ops::read_all(&mut db, &mount, "/was").unwrap(),
        b"another writer"
    );
    ops::purge(&mut db, &mount, "/new").unwrap();
    assert!(!ops::exists(&mut db, &mount, "/new").unwrap());
    db.close().unwrap();
    let _ = std::fs::remove_file(&path);
}
