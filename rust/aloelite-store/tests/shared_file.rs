//! Several processes write one file at once: each daemon mounts its own
//! volume over its own connection. SQLite lets one of them write at a time,
//! and the others must wait their turn (`busy_timeout`), not fail. The
//! Python half is `tests/test_shared_file_writers.py`.
#![cfg(not(all(target_arch = "wasm32", target_os = "unknown")))]

use std::sync::{Arc, Barrier};
use std::thread;
use std::time::{Duration, Instant};

use aloelite_core::crypto::EncMode;
use aloelite_core::ops::{self, MountOptions};
use aloelite_core::types::Ownership;
use aloelite_store::file;

const HOLD: Duration = Duration::from_millis(300);

fn scratch(name: &str) -> std::path::PathBuf {
    let mut p = std::env::temp_dir();
    p.push(format!("aloelite-shared-{name}-{}.fs", std::process::id()));
    for suffix in ["", "-wal", "-shm"] {
        let _ = std::fs::remove_file(format!("{}{suffix}", p.display()));
    }
    p
}

fn two_volumes(path: &std::path::Path) {
    let mut db = file::open(path).unwrap();
    for name in ["a", "b"] {
        ops::create_volume(&mut db, Some(name), 4096, None, EncMode::Convergent).unwrap();
    }
    db.close().unwrap();
}

fn volume(db: &mut aloelite_core::Db, name: &str) -> aloelite_core::types::VolumeId {
    ops::list_volumes(db)
        .unwrap()
        .into_iter()
        .find(|v| v.name.as_deref() == Some(name))
        .unwrap()
        .id
}

#[test]
fn a_write_waits_for_another_connection_s_write() {
    let path = scratch("waits");
    two_volumes(&path);
    let mut db = file::open(&path).unwrap();
    let vol = volume(&mut db, "a");
    let mount = ops::mount(&mut db, &vol, &MountOptions::default()).unwrap();
    ops::create_entry(&mut db, &mount, "/before", Some(b"x"), Ownership::NONE).unwrap();

    let started = Arc::new(Barrier::new(2));
    let other = {
        let (path, started) = (path.clone(), started.clone());
        thread::spawn(move || {
            let con = rusqlite::Connection::open(path).unwrap();
            con.busy_timeout(Duration::from_secs(5)).unwrap();
            con.execute_batch("BEGIN IMMEDIATE; UPDATE volume SET name = name;")
                .unwrap();
            started.wait();
            thread::sleep(HOLD);
            con.execute_batch("COMMIT").unwrap();
        })
    };
    started.wait();
    let t0 = Instant::now();
    // failed with "database is locked" under a deferred BEGIN
    ops::create_entry(&mut db, &mount, "/during", Some(b"y"), Ownership::NONE).unwrap();
    let waited = t0.elapsed();
    other.join().unwrap();
    assert_eq!(ops::read_all(&mut db, &mount, "/during").unwrap(), b"y");
    assert!(waited >= HOLD / 2, "waited only {waited:?}");
    db.close().unwrap();
}

#[test]
fn two_writers_on_two_volumes_of_one_file_both_succeed() {
    let path = scratch("writers");
    two_volumes(&path);
    let writers: Vec<_> = ["a", "b"]
        .into_iter()
        .map(|name| {
            let path = path.clone();
            thread::spawn(move || -> Result<(), String> {
                let mut db = file::open(&path).map_err(|e| e.to_string())?;
                let vol = volume(&mut db, name);
                let mount = ops::mount(&mut db, &vol, &MountOptions::default())
                    .map_err(|e| e.to_string())?;
                for i in 0..40u8 {
                    ops::create_entry(
                        &mut db,
                        &mount,
                        &format!("/f{i}"),
                        Some(&vec![i; 70_000]),
                        Ownership::NONE,
                    )
                    .map_err(|e| format!("{name} /f{i}: {e}"))?;
                }
                ops::unmount(&mut db, &mount).map_err(|e| e.to_string())?;
                db.close().map_err(|e| e.to_string())
            })
        })
        .collect();
    for w in writers {
        w.join().unwrap().unwrap();
    }
}

#[test]
fn two_first_opens_of_a_new_file_do_not_race() {
    for round in 0..5 {
        let path = scratch(&format!("race{round}"));
        let barrier = Arc::new(Barrier::new(4));
        let openers: Vec<_> = (0..4)
            .map(|_| {
                let (path, barrier) = (path.clone(), barrier.clone());
                thread::spawn(move || -> Result<(), String> {
                    barrier.wait();
                    let mut db = file::open(&path).map_err(|e| e.to_string())?;
                    ops::list_volumes(&mut db).map_err(|e| e.to_string())?;
                    db.close().map_err(|e| e.to_string())
                })
            })
            .collect();
        for o in openers {
            o.join().unwrap().unwrap();
        }
    }
}
