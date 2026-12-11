//! End to end through the built binary, against a real file: the port of
//! `tests/test_cli.py`, case for case, plus the no-verb create/status and
//! the stdin shortcuts. Fixtures are made with the engine directly, as the
//! reference's are.

use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU32, Ordering};

use aloelite_core::crypto::EncMode;
use aloelite_core::ops::{self, MountOptions};

static SEQ: AtomicU32 = AtomicU32::new(0);

// ---------------------------------------------------------------------------
// harness
// ---------------------------------------------------------------------------

struct Out {
    code: i32,
    out: String,
    err: String,
    bytes: Vec<u8>,
}

fn scratch(label: &str) -> PathBuf {
    let n = SEQ.fetch_add(1, Ordering::Relaxed);
    let dir = std::env::temp_dir().join(format!("aloelite-cli-{label}-{}-{n}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// A file with one volume `vol`, like the reference's `fsfile` fixture.
fn fsfile(dir: &Path) -> String {
    let path = dir.join("t.fs");
    let mut db = aloelite_store::file::open(&path).unwrap();
    ops::create_volume(&mut db, Some("vol"), 1 << 20, None, EncMode::Convergent).unwrap();
    db.close().unwrap();
    path.to_string_lossy().into_owned()
}

fn run_with(env: &[(&str, &str)], stdin: Option<&[u8]>, args: &[&str]) -> Out {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_aloelite"));
    cmd.args(args)
        .env_remove("ALOELITE_FILE")
        .stdin(if stdin.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    for (k, v) in env {
        cmd.env(k, v);
    }
    let mut child = cmd.spawn().unwrap();
    if let Some(data) = stdin {
        child.stdin.take().unwrap().write_all(data).unwrap();
    }
    let output = child.wait_with_output().unwrap();
    Out {
        code: output.status.code().unwrap_or(-1),
        out: String::from_utf8_lossy(&output.stdout).into_owned(),
        err: String::from_utf8_lossy(&output.stderr).into_owned(),
        bytes: output.stdout,
    }
}

fn run(args: &[&str]) -> Out {
    run_with(&[], None, args)
}

/// A local sample tree: nesting, an empty dir, a big file, an empty file.
fn sample_tree(root: &Path) -> PathBuf {
    std::fs::create_dir_all(root.join("sub/deep")).unwrap();
    std::fs::create_dir_all(root.join("empty")).unwrap();
    std::fs::write(root.join("a.txt"), b"alpha").unwrap();
    std::fs::write(root.join("sub/big.bin"), vec![b'x'; 3 << 20]).unwrap(); // > CHUNK: streams
    std::fs::write(root.join("sub/deep/zero"), b"").unwrap();
    root.to_owned()
}

// ---------------------------------------------------------------------------
// the reference's cases
// ---------------------------------------------------------------------------

#[test]
fn roundtrip() {
    let dir = scratch("roundtrip");
    let f = fsfile(&dir);
    let src = dir.join("in.txt");
    std::fs::write(&src, b"hello cli").unwrap();
    assert_eq!(
        run(&["-f", &f, "put", src.to_str().unwrap(), "/a.txt"]).code,
        0
    );
    assert_eq!(run(&["-f", &f, "mkdir", "-p", "/d/e"]).code, 0);
    assert_eq!(run(&["-f", &f, "mv", "/a.txt", "/d/a.txt"]).code, 0);
    let out = dir.join("out.txt");
    assert_eq!(
        run(&["-f", &f, "get", "/d/a.txt", out.to_str().unwrap()]).code,
        0
    );
    assert_eq!(std::fs::read(&out).unwrap(), b"hello cli");
    let ls = run(&["-f", &f, "ls", "/d"]);
    assert_eq!(ls.code, 0);
    assert!(ls.out.contains("/d/a.txt"), "{}", ls.out);
    assert_eq!(run(&["-f", &f, "rm", "-r", "/d"]).code, 0);
}

/// Issue #98: mv(1) replaces the target. One rm then leaves the folder
/// empty, where it used to uncover the older file.
#[test]
fn mv_onto_a_taken_name_replaces_it() {
    let dir = scratch("mv_replace");
    let f = fsfile(&dir);
    let first = dir.join("first");
    let second = dir.join("second");
    std::fs::write(&first, b"first").unwrap();
    std::fs::write(&second, b"second").unwrap();
    assert_eq!(run(&["-f", &f, "mkdir", "/d"]).code, 0);
    assert_eq!(
        run(&["-f", &f, "put", first.to_str().unwrap(), "/d/f"]).code,
        0
    );
    assert_eq!(
        run(&["-f", &f, "put", second.to_str().unwrap(), "/d/t"]).code,
        0
    );
    assert_eq!(run(&["-f", &f, "mv", "/d/t", "/d/f"]).code, 0);
    let out = dir.join("out");
    assert_eq!(
        run(&["-f", &f, "get", "/d/f", out.to_str().unwrap()]).code,
        0
    );
    assert_eq!(std::fs::read(&out).unwrap(), b"second");
    assert_eq!(run(&["-f", &f, "rm", "/d/f"]).code, 0);
    let ls = run(&["-f", &f, "ls", "/d"]);
    assert_eq!(ls.code, 0);
    assert_eq!(ls.out, "");
    assert_eq!(run(&["-f", &f, "rm", "/d"]).code, 0);
}

#[test]
fn volume_selection() {
    let dir = scratch("volsel");
    let f = fsfile(&dir);
    let mut db = aloelite_store::file::open(&f).unwrap();
    let second =
        ops::create_volume(&mut db, Some("second"), 1 << 20, None, EncMode::Convergent).unwrap();
    db.close().unwrap();
    assert_eq!(run(&["-f", &f, "ls"]).code, 1, "refuses to guess");
    assert_eq!(run(&["-f", &f, "-v", "second", "ls"]).code, 0);
    let vid = second.id.0;
    assert_eq!(run(&["-f", &f, "-v", &vid, "ls"]).code, 0, "dashed id");
    assert_eq!(
        run(&["-f", &f, "-v", &vid.replace('-', ""), "ls"]).code,
        0,
        "bare hex"
    );
    assert_eq!(run(&["-f", &f, "-v", "nope", "ls"]).code, 1);
}

#[test]
fn encrypted_pin_env() {
    let dir = scratch("enc");
    let plain = fsfile(&dir);
    let enc = dir.join("enc.fs");
    let mut db = aloelite_store::file::open(&enc).unwrap();
    ops::create_volume(
        &mut db,
        Some("vault"),
        1 << 20,
        Some(b"s3cret"),
        EncMode::Convergent,
    )
    .unwrap();
    db.close().unwrap();
    let enc = enc.to_str().unwrap();
    let env = [("ALOE_PIN", "s3cret")];
    assert_eq!(
        run_with(
            &env,
            None,
            &["-f", enc, "--pin-env", "ALOE_PIN", "mkdir", "/d"]
        )
        .code,
        0
    );
    let wrong = run(&["-f", enc, "--pin", "wrong", "ls"]);
    assert_eq!(wrong.code, 1, "BadKey -> exit 1");
    assert!(wrong.err.contains("wrong PIN"), "{}", wrong.err);
    // a pin flag against an UNencrypted volume: early, pointed error
    let early = run_with(&env, None, &["-f", &plain, "--pin-env", "ALOE_PIN", "ls"]);
    assert_eq!(early.code, 1);
    assert!(early.err.contains("not encrypted"), "{}", early.err);
    // and `pin check` against the vault
    assert_eq!(
        run_with(
            &env,
            None,
            &["-f", enc, "--pin-env", "ALOE_PIN", "pin", "check"]
        )
        .code,
        0
    );
    assert_eq!(run(&["-f", enc, "--pin", "wrong", "pin", "check"]).code, 1);
}

#[test]
fn new_verbs() {
    let dir = scratch("verbs");
    let f = fsfile(&dir);
    let src = dir.join("in.txt");
    std::fs::write(&src, b"data").unwrap();
    run(&["-f", &f, "put", src.to_str().unwrap(), "/a.txt"]);
    let cat = run(&["-f", &f, "cat", "/a.txt"]);
    assert_eq!(cat.code, 0);
    assert_eq!(cat.bytes, b"data");
    assert_eq!(run(&["-f", &f, "cp", "/a.txt", "/b.txt"]).code, 0);
    let stat = run(&["-f", &f, "stat", "/b.txt"]);
    assert_eq!(stat.code, 0);
    assert!(stat.out.contains("type:     entry"), "{}", stat.out);
    assert!(stat.out.contains("size:     4"), "{}", stat.out);
    run(&["-f", &f, "mkdir", "-p", "/d/e"]);
    let tree = run(&["-f", &f, "tree"]);
    assert_eq!(tree.code, 0);
    assert!(
        tree.out.contains("├── ") || tree.out.contains("└── "),
        "{}",
        tree.out
    );
    assert!(tree.out.contains("d/\n"), "{}", tree.out);
    let long = run(&["-f", &f, "ls", "-l", "/"]);
    assert!(long.out.contains("e           4  /a.txt"), "{}", long.out);
    assert!(long.out.contains("c           -  /d"), "{}", long.out);
}

#[test]
fn put_get_recursive_roundtrip() {
    let dir = scratch("rec");
    let f = fsfile(&dir);
    let src = sample_tree(&dir.join("proj"));
    // dst does not exist -> dst IS the tree root
    let put = run(&["-f", &f, "put", "-r", src.to_str().unwrap(), "/code"]);
    assert_eq!(put.code, 0, "{}", put.err);
    assert!(put.out.contains("3 files, 3 containers"), "{}", put.out);
    let ls = run(&["-f", &f, "ls", "/code/sub"]);
    assert!(ls.out.contains("/code/sub/big.bin"), "{}", ls.out);
    let out = dir.join("out");
    assert_eq!(
        run(&["-f", &f, "get", "-r", "/code", out.to_str().unwrap()]).code,
        0
    );
    assert_eq!(std::fs::read(out.join("a.txt")).unwrap(), b"alpha");
    assert_eq!(
        std::fs::read(out.join("sub/big.bin")).unwrap(),
        vec![b'x'; 3 << 20]
    );
    assert_eq!(std::fs::read(out.join("sub/deep/zero")).unwrap(), b"");
    assert!(
        out.join("empty").is_dir(),
        "empty containers survive the round trip"
    );
}

#[test]
fn recursive_nests_into_existing_destination() {
    let dir = scratch("nest");
    let f = fsfile(&dir);
    let src = sample_tree(&dir.join("proj"));
    run(&["-f", &f, "mkdir", "/backup"]);
    // dst exists -> src lands INSIDE it, cp -r style
    assert_eq!(
        run(&["-f", &f, "put", "-r", src.to_str().unwrap(), "/backup"]).code,
        0
    );
    let ls = run(&["-f", &f, "ls", "/backup"]);
    assert!(ls.out.contains("/backup/proj"), "{}", ls.out);
    let dest = dir.join("dest");
    std::fs::create_dir(&dest).unwrap();
    assert_eq!(
        run(&[
            "-f",
            &f,
            "get",
            "-r",
            "/backup/proj",
            dest.to_str().unwrap()
        ])
        .code,
        0
    );
    assert_eq!(std::fs::read(dest.join("proj/a.txt")).unwrap(), b"alpha");
}

#[cfg(unix)]
#[test]
fn put_recursive_skips_what_it_cannot_carry() {
    let dir = scratch("skips");
    let f = fsfile(&dir);
    let src = sample_tree(&dir.join("proj"));
    std::os::unix::fs::symlink("a.txt", src.join("link.txt")).unwrap(); // file symlink: content is copied
    std::os::unix::fs::symlink(&src, src.join("loop")).unwrap(); // dir symlink: skipped, never descended
    let put = run(&["-f", &f, "put", "-r", src.to_str().unwrap(), "/code"]);
    assert_eq!(put.code, 0, "{}", put.err);
    assert!(
        put.out.contains("4 files, 3 containers, 1 skipped"),
        "{}",
        put.out
    );
    assert!(
        put.err.contains("symlinked directory, skipped"),
        "{}",
        put.err
    );
}

#[test]
fn recursive_rejects_the_wrong_shape() {
    let dir = scratch("shape");
    let f = fsfile(&dir);
    let src = sample_tree(&dir.join("proj"));
    let s = src.to_str().unwrap();
    let z = dir.join("z");
    let z = z.to_str().unwrap();
    run(&["-f", &f, "put", "-r", s, "/code"]);
    let r = run(&["-f", &f, "put", s, "/x"]); // dir without -r
    assert_eq!(r.code, 1);
    assert!(r.err.contains("use -r"), "{}", r.err);
    let r = run(&["-f", &f, "get", "/code", z]); // container
    assert_eq!(r.code, 1);
    assert!(r.err.contains("use -r"), "{}", r.err);
    assert_eq!(
        run(&[
            "-f",
            &f,
            "put",
            "-r",
            src.join("a.txt").to_str().unwrap(),
            "/x"
        ])
        .code,
        1
    ); // a file
    assert_eq!(run(&["-f", &f, "put", "-r", "-", "/x"]).code, 1); // stdin has no tree
    assert_eq!(run(&["-f", &f, "put", "-r", s, "/x", "--append"]).code, 1);
    assert_eq!(run(&["-f", &f, "get", "-r", "/code/a.txt", z]).code, 1);
    assert_eq!(run(&["-f", &f, "get", "-r", "/code", "-"]).code, 1); // no tree to stdout
    assert_eq!(run(&["-f", &f, "get", "-r", "/nope", z]).code, 1);
    assert_eq!(run(&["-f", &f, "put", "-r", s, "/code/a.txt"]).code, 1); // dst is an entry
}

#[test]
fn get_recursive_never_escapes_the_destination() {
    // '..' is an ordinary name in the store; it must not become one locally.
    let dir = scratch("escape");
    let f = fsfile(&dir);
    let mut db = aloelite_store::file::open(&f).unwrap();
    let vol = ops::list_volumes(&mut db).unwrap().remove(0).id;
    let m = ops::mount(&mut db, &vol, &MountOptions::default()).unwrap();
    ops::create_container(&mut db, &m, "/evil", aloelite_core::types::Ownership::NONE).unwrap();
    ops::create_container(
        &mut db,
        &m,
        "/evil/..",
        aloelite_core::types::Ownership::NONE,
    )
    .unwrap(); // a container literally named '..'
    ops::create_entry(
        &mut db,
        &m,
        "/evil/../child",
        Some(b"escaped"),
        aloelite_core::types::Ownership::NONE,
    )
    .unwrap();
    ops::create_entry(
        &mut db,
        &m,
        "/evil/ok.txt",
        Some(b"fine"),
        aloelite_core::types::Ownership::NONE,
    )
    .unwrap();
    ops::unmount(&mut db, &m).unwrap();
    db.close().unwrap();
    let out = dir.join("safe");
    let r = run(&["-f", &f, "get", "-r", "/evil", out.to_str().unwrap()]);
    assert_eq!(r.code, 0, "{}", r.err);
    assert!(r.err.contains("unsafe local name"), "{}", r.err);
    assert!(r.out.contains("2 skipped"), "{}", r.out); // the '..' container AND its subtree
    let names: Vec<String> = std::fs::read_dir(&out)
        .unwrap()
        .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
        .collect();
    assert_eq!(names, vec!["ok.txt"]);
    assert!(!dir.join("child").exists());
}

#[test]
fn file_from_env() {
    let dir = scratch("env");
    let f = fsfile(&dir);
    let r = run_with(&[("ALOELITE_FILE", f.as_str())], None, &["volumes"]);
    assert_eq!(r.code, 0);
    assert!(r.out.contains("vol"), "{}", r.out);
    let r = run(&["volumes"]);
    assert_eq!(r.code, 1, "no file, no env -> clear error");
    assert!(r.err.contains("no file given"), "{}", r.err);
}

#[test]
fn prune() {
    let dir = scratch("prune");
    let f = fsfile(&dir);
    assert_eq!(run(&["-f", &f, "ls"]).code, 0); // retires a mount (prunable state)
    let r = run(&["-f", &f, "prune", "--vacuum"]);
    assert_eq!(r.code, 0, "{}", r.err);
    assert!(
        r.out.contains("pruned:") && r.out.contains("vacuumed"),
        "{}",
        r.out
    );
}

#[test]
fn volumes_and_mounts() {
    let dir = scratch("vm");
    let f = fsfile(&dir);
    assert_eq!(run(&["-f", &f, "ls"]).code, 0); // mints a mount row
    let v = run(&["-f", &f, "volumes"]);
    assert_eq!(v.code, 0);
    assert!(
        v.out.contains("vol") && v.out.contains("plain"),
        "{}",
        v.out
    );
    assert_eq!(
        run(&["-f", &f, "volume", "ls"]).out,
        v.out,
        "`volume ls` is an alias"
    );
    let m = run(&["-f", &f, "mounts", "--all"]);
    assert_eq!(m.code, 0);
    assert!(m.out.contains("unmounted"), "{}", m.out); // session-per-invocation retired it
    assert!(m.out.contains("vol:/"), "{}", m.out);
}

// ---------------------------------------------------------------------------
// status: the store's state for a monitoring service. The same cases, by
// the same names, as tests/test_cli.py.
// ---------------------------------------------------------------------------

/// `--json`'s line as a tree. JSON is YAML, and the YAML reader is the one
/// this crate's tests already have.
fn parsed(out: &Out) -> serde_norway::Value {
    serde_norway::from_str(&out.out).unwrap_or_else(|e| panic!("{e}: {}", out.out))
}

/// A session on `vol` of `file`, held as `holder` under a lease of `ttl_ms`.
fn hold(file: &str, holder: Option<&str>, ttl_ms: Option<i64>) {
    let mut db = aloelite_store::file::open(file).unwrap();
    let vol = ops::list_volumes(&mut db).unwrap().remove(0);
    ops::mount(
        &mut db,
        &vol.id,
        &MountOptions {
            holder,
            ttl_ms,
            ..MountOptions::default()
        },
    )
    .unwrap();
    db.close().unwrap();
}

/// This process as a holder, under the pid of a process that has ended.
#[cfg(target_os = "linux")]
fn a_dead_holder() -> String {
    let mut child = Command::new("true").spawn().unwrap();
    let pid = child.id();
    child.wait().unwrap();
    let mine = aloelite_fuse::holder::identity().unwrap();
    mine.replace(
        &format!("pid={} ", std::process::id()),
        &format!("pid={pid} "),
    )
}

#[test]
#[cfg(target_os = "linux")]
fn status_of_a_healthy_store() {
    let dir = scratch("status-ok");
    let f = fsfile(&dir);
    // held: this process is alive
    hold(&f, aloelite_fuse::holder::identity().as_deref(), None);

    let text = run(&["-f", &f, "status"]);
    assert_eq!(text.code, 0, "{}", text.err);
    assert_eq!(
        text.out.lines().collect::<Vec<_>>(),
        [format!("{f}: ok"), "  vol  sessions=1 dead=0".to_owned()]
    );

    let json = run(&["-f", &f, "status", "--json"]);
    assert_eq!(json.code, 0);
    let body = parsed(&json);
    let keys: Vec<&str> = body
        .as_mapping()
        .unwrap()
        .keys()
        .map(|k| k.as_str().unwrap())
        .collect();
    assert_eq!(
        keys,
        ["overall", "reasons", "checked_at", "store", "volumes"]
    );
    assert_eq!(body["overall"], "ok");
    assert!(body["reasons"].as_sequence().unwrap().is_empty());
    assert_eq!(body["store"]["ref"], f.as_str());
    assert_eq!(body["store"]["kind"], "file");
    assert_eq!(
        body["store"]["file_bytes"].as_u64().unwrap(),
        std::fs::metadata(&f).unwrap().len()
    );
    assert!(body["store"]["wal_bytes"].as_u64().is_some());
    assert!(body["store"]["roundtrip_ms"].as_f64().unwrap() > 0.0);
    let volumes = body["volumes"].as_sequence().unwrap();
    assert_eq!(volumes.len(), 1);
    assert_eq!(volumes[0]["name"], "vol");
    assert_eq!(volumes[0]["encrypted"], false);
    let sessions = volumes[0]["sessions"].as_sequence().unwrap();
    assert_eq!(sessions.len(), 1);
    let fields: Vec<&str> = sessions[0]
        .as_mapping()
        .unwrap()
        .keys()
        .map(|k| k.as_str().unwrap())
        .collect();
    assert_eq!(
        fields,
        ["id", "path", "host", "pid", "lease_left_s", "state"]
    );
    assert_eq!(sessions[0]["state"], "ok");
    assert_eq!(
        sessions[0]["pid"].as_u64().unwrap(),
        u64::from(std::process::id())
    );
    assert_eq!(sessions[0]["path"], "/");
    assert!(sessions[0]["lease_left_s"].is_null());

    let prom = run(&["-f", &f, "status", "--prom"]);
    assert_eq!(prom.code, 0);
    let lines: Vec<&str> = prom.out.lines().collect();
    let store = format!("store=\"{f}\"");
    for want in [
        format!("aloelite_store_up{{{store}}} 1"),
        format!("aloelite_store_degraded{{{store}}} 0"),
        format!("aloelite_store_volumes{{{store}}} 1"),
        format!("aloelite_store_sessions{{{store},volume=\"vol\",state=\"ok\"}} 1"),
        format!("aloelite_store_sessions{{{store},volume=\"vol\",state=\"dead\"}} 0"),
    ] {
        assert!(lines.contains(&want.as_str()), "{want}\n{}", prom.out);
    }
    assert_eq!(
        prom.out
            .matches("# TYPE aloelite_store_sessions gauge")
            .count(),
        1
    );
}

#[test]
fn status_of_a_missing_store_is_down() {
    let dir = scratch("status-missing");
    let gone = dir.join("none.fs").to_string_lossy().into_owned();

    let text = run(&["-f", &gone, "status"]);
    assert_eq!(text.code, 1);
    assert_eq!(
        text.out.lines().collect::<Vec<_>>(),
        [format!("{gone}: down"), "  no such file".to_owned()]
    );

    let json = run(&["-f", &gone, "status", "--json"]);
    assert_eq!(json.code, 1);
    let body = parsed(&json);
    assert_eq!(body["overall"], "down");
    let reasons = body["reasons"].as_sequence().unwrap();
    assert_eq!(reasons.len(), 1);
    assert_eq!(reasons[0]["kind"], "store.missing");
    assert_eq!(reasons[0]["detail"], "no such file");
    assert!(body["store"]["file_bytes"].is_null());
    assert!(body["store"]["roundtrip_ms"].is_null());
    assert!(body["volumes"].as_sequence().unwrap().is_empty());

    let prom = run(&["-f", &gone, "status", "--prom"]);
    assert_eq!(prom.code, 1);
    let samples: Vec<&str> = prom.out.lines().filter(|l| !l.starts_with('#')).collect();
    assert_eq!(
        samples,
        [format!("aloelite_store_up{{store=\"{gone}\"}} 0")]
    );
    assert!(!Path::new(&gone).exists(), "asking does not make it");
}

#[test]
fn status_of_a_file_that_is_no_store_is_down() {
    let dir = scratch("status-junk");
    let path = dir.join("notes.txt");
    std::fs::write(
        &path,
        b"not a database, whatever is asked of it\n".repeat(40),
    )
    .unwrap();
    let json = run(&["-f", &path.to_string_lossy(), "status", "--json"]);
    assert_eq!(json.code, 1);
    let body = parsed(&json);
    assert_eq!(body["overall"], "down");
    let reasons = body["reasons"].as_sequence().unwrap();
    assert_eq!(reasons.len(), 1);
    assert_eq!(reasons[0]["kind"], "store.unreachable");
}

#[test]
#[cfg(target_os = "linux")]
fn status_sees_a_dead_session() {
    let dir = scratch("status-dead");
    let f = fsfile(&dir);
    hold(&f, Some(&a_dead_holder()), None);

    let json = run(&["-f", &f, "status", "--json"]);
    assert_eq!(json.code, 3);
    let body = parsed(&json);
    assert_eq!(body["overall"], "degraded");
    let vol = &body["volumes"].as_sequence().unwrap()[0];
    let sessions = vol["sessions"].as_sequence().unwrap();
    assert_eq!(sessions.len(), 1);
    assert_eq!(sessions[0]["state"], "dead");
    let reasons = body["reasons"].as_sequence().unwrap();
    assert_eq!(reasons.len(), 1);
    assert_eq!(reasons[0]["kind"], "session.dead");
    assert_eq!(reasons[0]["volume"], vol["id"]);

    let text = run(&["-f", &f, "status"]);
    assert_eq!(text.code, 3);
    assert_eq!(
        text.out.lines().collect::<Vec<_>>(),
        [
            format!("{f}: degraded"),
            "  vol  sessions=1 dead=1".to_owned()
        ]
    );
    let prom = run(&["-f", &f, "status", "--prom"]);
    assert_eq!(prom.code, 3);
    let want = format!("aloelite_store_degraded{{store=\"{f}\"}} 1");
    assert!(prom.out.lines().any(|l| l == want), "{}", prom.out);
}

#[test]
fn status_sees_a_lease_that_ran_out() {
    let dir = scratch("status-lease");
    let f = fsfile(&dir);
    hold(&f, None, Some(1)); // nobody renews it
    std::thread::sleep(std::time::Duration::from_millis(50));

    let json = run(&["-f", &f, "status", "--json"]);
    assert_eq!(json.code, 3);
    let body = parsed(&json);
    let session = &body["volumes"].as_sequence().unwrap()[0]["sessions"]
        .as_sequence()
        .unwrap()[0];
    assert_eq!(session["state"], "dead");
    assert!(session["lease_left_s"].as_i64().unwrap() < 0);
}

#[test]
fn status_takes_one_format() {
    let dir = scratch("status-both");
    let f = fsfile(&dir);
    let both = run(&["-f", &f, "status", "--json", "--prom"]);
    assert_eq!(both.code, 1);
    assert!(both.err.contains("mutually exclusive"), "{}", both.err);
}

// ---------------------------------------------------------------------------
// beyond the reference's file: the no-verb mode, stdin shortcuts, usage
// ---------------------------------------------------------------------------

#[test]
fn no_verb_creates_then_reports() {
    let dir = scratch("bare");
    let f = dir.join("new.fs");
    let f = f.to_str().unwrap();
    let first = run(&["-f", f]);
    assert_eq!(first.code, 0, "{}", first.err);
    assert!(
        first.out.contains(&format!("{f}: created")),
        "{}",
        first.out
    );
    assert!(
        first
            .out
            .contains("volume 'main' created (default, unencrypted)"),
        "{}",
        first.out
    );
    let second = run(&["-f", f]);
    assert_eq!(second.code, 0);
    assert!(
        second.out.contains("1 volume(s)") && second.out.contains("main"),
        "{}",
        second.out
    );
    // a verb against a file that does not exist is a pointed error, not a create
    let missing = run(&["-f", dir.join("nope.fs").to_str().unwrap(), "ls"]);
    assert_eq!(missing.code, 1);
    assert!(missing.err.contains("no such file"), "{}", missing.err);
    // and `volume create` with a pin makes an encrypted one
    let created = run(&["-f", f, "--pin", "pw", "volume", "create", "vault"]);
    assert_eq!(created.code, 0, "{}", created.err);
    assert!(
        created.out.contains("created volume 'vault' (encrypted)"),
        "{}",
        created.out
    );
    assert_eq!(
        run(&["-f", f, "--pin", "pw", "volume", "create", "vault"]).code,
        1,
        "names are unique"
    );
}

#[test]
fn stdin_shortcuts_and_put_from_stdin() {
    let dir = scratch("stdin");
    let f = fsfile(&dir);
    assert_eq!(
        run_with(&[], Some(b"hello\n"), &["-f", &f, "--in", "/note.txt"]).code,
        0
    );
    assert_eq!(
        run_with(&[], Some(b"more\n"), &["-f", &f, "--append", "/note.txt"]).code,
        0
    );
    assert_eq!(run(&["-f", &f, "cat", "/note.txt"]).bytes, b"hello\nmore\n");
    assert_eq!(
        run_with(&[], Some(b"piped"), &["-f", &f, "put", "-", "/p.bin"]).code,
        0
    );
    assert_eq!(run(&["-f", &f, "get", "/p.bin", "-"]).bytes, b"piped");
    assert_eq!(
        run_with(&[], Some(b"x"), &["-f", &f, "--in", "/a", "--append", "/b"]).code,
        1
    );
}

fn chunk_size_of(file: &str, name: &str) -> usize {
    let mut db = aloelite_store::file::open(Path::new(file)).unwrap();
    let vol = ops::list_volumes(&mut db)
        .unwrap()
        .into_iter()
        .find(|v| v.name.as_deref() == Some(name))
        .unwrap_or_else(|| panic!("no volume {name}"));
    let cs = db.chunk_size_of(&vol.id).unwrap();
    db.close().unwrap();
    cs
}

#[test]
fn chunk_size_sets_a_created_volumes_chunk_size() {
    let dir = scratch("chunk-size");
    let f = fsfile(&dir);
    let create = |size: &str, name: &str| {
        run(&["-f", &f, "--chunk-size", size, "volume", "create", name]).code
    };
    assert_eq!(create("64K", "db"), 0);
    assert_eq!(create("16384", "raw"), 0);
    assert_eq!(chunk_size_of(&f, "db"), 65536);
    assert_eq!(chunk_size_of(&f, "raw"), 16384);
    assert_eq!(
        chunk_size_of(&f, "vol"),
        1 << 20,
        "the default is unchanged"
    );
    // and on the default volume of a new file
    let fresh = dir.join("fresh.fs").to_string_lossy().into_owned();
    assert_eq!(run(&["-f", &fresh, "--chunk-size", "2m"]).code, 0);
    assert_eq!(chunk_size_of(&fresh, "main"), 2 << 20);
}

#[test]
fn chunk_size_is_refused_where_no_volume_is_created() {
    // CV-1: fixed at creation. Accepting the flag elsewhere would look like
    // it had changed something.
    let dir = scratch("chunk-size-scope");
    let f = fsfile(&dir);
    assert_eq!(run(&["-f", &f, "--chunk-size", "64K", "ls"]).code, 1);
    let status = run(&["-f", &f, "--chunk-size", "64K"]);
    assert_eq!(status.code, 1);
    assert!(
        status
            .err
            .contains("only applies where a volume is created"),
        "{}",
        status.err
    );
    for bad in ["64KB", "0", "-1", "1.5M", "K", ""] {
        let flag = format!("--chunk-size={bad}");
        let out = run(&["-f", &f, &flag, "volume", "create", "x"]);
        assert_eq!(out.code, 1, "{bad:?}: {}", out.err);
    }
    let mut db = aloelite_store::file::open(Path::new(&f)).unwrap();
    let names: Vec<_> = ops::list_volumes(&mut db).unwrap();
    assert!(names.iter().all(|v| v.name.as_deref() != Some("x")));
    db.close().unwrap();
}

fn retention_of(file: &str, name: &str) -> (Option<i64>, i64) {
    let mut db = aloelite_store::file::open(Path::new(file)).unwrap();
    let vol = ops::list_volumes(&mut db)
        .unwrap()
        .into_iter()
        .find(|v| v.name.as_deref() == Some(name))
        .unwrap_or_else(|| panic!("no volume {name}"));
    db.close().unwrap();
    (vol.retention, vol.retention_on_delete)
}

#[test]
fn retention_flags_set_a_volumes_settings() {
    let dir = scratch("retention");
    let f = fsfile(&dir);
    assert_eq!(retention_of(&f, "vol"), (None, 1), "nobody configured it");
    // at creation
    let made = run(&[
        "-f",
        &f,
        "--retention",
        "3",
        "--retention-on-delete",
        "0",
        "volume",
        "create",
        "db",
    ]);
    assert_eq!(made.code, 0, "{}", made.err);
    assert_eq!(retention_of(&f, "db"), (Some(3), 0));
    // on an existing volume, either setting alone; `all` clears / keeps all
    let set = run(&["-f", &f, "-v", "db", "--retention", "ALL", "volume", "set"]);
    assert_eq!(set.code, 0, "{}", set.err);
    assert!(
        set.out.contains("retention all, on delete 0"),
        "{}",
        set.out
    );
    assert_eq!(retention_of(&f, "db"), (None, 0));
    let set = run(&[
        "-f",
        &f,
        "-v",
        "db",
        "--retention-on-delete",
        "all",
        "volume",
        "set",
    ]);
    assert_eq!(set.code, 0, "{}", set.err);
    assert_eq!(retention_of(&f, "db"), (None, -1));
    assert_eq!(retention_of(&f, "vol"), (None, 1), "the other is untouched");
    // on the default volume of a new file
    let fresh = dir.join("fresh.fs").to_string_lossy().into_owned();
    assert_eq!(
        run(&[
            "-f",
            &fresh,
            "--retention",
            "1",
            "--retention-on-delete",
            "0"
        ])
        .code,
        0
    );
    assert_eq!(retention_of(&fresh, "main"), (Some(1), 0));
    // and `volumes` shows them
    let listed = run(&["-f", &fresh, "volumes"]);
    assert!(
        listed.out.contains("retention=1 on-delete=0"),
        "{}",
        listed.out
    );
}

#[test]
fn retention_flags_are_refused_where_they_would_do_nothing() {
    let dir = scratch("retention-scope");
    let f = fsfile(&dir);
    assert_eq!(run(&["-f", &f, "--retention", "1", "ls"]).code, 1);
    let status = run(&["-f", &f, "--retention-on-delete", "0"]);
    assert_eq!(status.code, 1);
    assert!(
        status.err.contains("only apply to a volume command"),
        "{}",
        status.err
    );
    assert_eq!(run(&["-f", &f, "volume", "set"]).code, 1, "nothing to set");
    for (flag, bad) in [
        ("--retention", "0"),
        ("--retention", "-1"),
        ("--retention", "two"),
        ("--retention-on-delete", "-1"),
        ("--retention-on-delete", "1.5"),
        ("--retention-on-delete", ""),
    ] {
        let arg = format!("{flag}={bad}");
        let out = run(&["-f", &f, &arg, "volume", "set"]);
        assert_eq!(out.code, 1, "{flag} {bad:?}: {}", out.err);
    }
    assert_eq!(retention_of(&f, "vol"), (None, 1));
}

#[test]
fn rm_purge_destroys_the_entry() {
    let dir = scratch("purge");
    let f = fsfile(&dir);
    let put = |path: &str| run_with(&[], Some(b"secret"), &["-f", &f, "put", "-", path]).code;
    assert_eq!(put("/s.txt"), 0);
    assert_eq!(run(&["-f", &f, "mkdir", "/d"]).code, 0);
    assert_eq!(put("/d/s.txt"), 0);
    let nodes = |file: &str| -> i64 {
        let db = aloelite_store::file::open(Path::new(file)).unwrap();
        let n = db
            .connection()
            .query_row("SELECT count(*) FROM node", [], |r| r.get(0))
            .unwrap();
        db.close().unwrap();
        n
    };
    let before = nodes(&f);
    assert_eq!(run(&["-f", &f, "rm", "--purge", "/s.txt"]).code, 0);
    assert_eq!(
        run(&["-f", &f, "rm", "-r", "--purge", "/d"]).code,
        1,
        "one node at a time"
    );
    assert_eq!(run(&["-f", &f, "rm", "--purge", "/d"]).code, 1, "not empty");
    assert_eq!(nodes(&f), before - 1);
    assert_eq!(run(&["-f", &f, "cat", "/d/s.txt"]).bytes, b"secret");
}

fn volumes(file: &str) -> Vec<(Option<String>, String)> {
    let mut db = aloelite_store::file::open(Path::new(file)).unwrap();
    let vols = ops::list_volumes(&mut db).unwrap();
    db.close().unwrap();
    vols.into_iter().map(|v| (v.name, v.id.0)).collect()
}

fn volume_names(file: &str) -> Vec<String> {
    volumes(file).into_iter().filter_map(|(n, _)| n).collect()
}

#[test]
fn volume_delete_destroys_one_volume_and_refuses_what_is_unsafe() {
    let dir = scratch("volume-delete");
    let f = fsfile(&dir);
    assert_eq!(run(&["-f", &f, "volume", "create", "gone"]).code, 0);
    let gone = volumes(&f)[1].1.clone();
    {
        // a mount left valid, as a running daemon's is
        let mut db = aloelite_store::file::open(Path::new(&f)).unwrap();
        let vid = aloelite_core::types::VolumeId(gone.clone());
        let live = ops::mount(&mut db, &vid, &MountOptions::default()).unwrap();
        ops::create_entry(
            &mut db,
            &live,
            "/f.txt",
            Some(b"data"),
            aloelite_core::types::Ownership::NONE,
        )
        .unwrap();
        db.close().unwrap();
    }
    // a mounted volume is refused, and the refusal says what to do
    let refused = run(&["-f", &f, "volume", "delete", "gone"]);
    assert_eq!(refused.code, 1);
    assert!(refused.err.contains("is mounted"), "{}", refused.err);
    let missing = run(&["-f", &f, "volume", "delete", "nope"]);
    assert_eq!(missing.code, 1);
    assert!(missing.err.contains("no volume named"), "{}", missing.err);
    assert_eq!(volume_names(&f), ["vol", "gone"]);
    // --force ends the mount with it; the other volume is untouched
    let forced = run(&["-f", &f, "volume", "delete", "gone", "--force"]);
    assert_eq!(forced.code, 0, "{}", forced.err);
    assert!(
        forced
            .out
            .contains(&format!("deleted volume 'gone'  {gone}")),
        "{}",
        forced.out
    );
    assert_eq!(volume_names(&f), ["vol"]);
    assert_eq!(run(&["-f", &f, "ls", "/"]).code, 0);
    // a name two volumes share is refused; an id (bare hex too) says which
    let (first, second) = {
        let mut db = aloelite_store::file::open(Path::new(&f)).unwrap();
        let mut twin =
            || ops::create_volume(&mut db, Some("twin"), 1 << 20, None, EncMode::Convergent);
        let pair = (twin().unwrap().id.0, twin().unwrap().id.0);
        db.close().unwrap();
        pair
    };
    let twins = run(&["-f", &f, "volume", "delete", "twin"]);
    assert_eq!(twins.code, 1);
    assert!(twins.err.contains("pass an id"), "{}", twins.err);
    let by_id = run(&["-f", &f, "volume", "delete", &first.replace('-', "")]);
    assert_eq!(by_id.code, 0, "{}", by_id.err);
    assert_eq!(volumes(&f)[1..], [(Some("twin".to_owned()), second)]);
    // the name is never defaulted, and the flag belongs after `delete`
    assert_eq!(run(&["-f", &f, "volume", "delete"]).code, 2);
    assert_eq!(
        run(&["-f", &f, "volume", "--force", "delete", "vol"]).code,
        2
    );
    assert_eq!(volume_names(&f), ["vol", "twin"]);
}

#[test]
fn usage_errors_exit_2_and_help_exits_0() {
    let dir = scratch("usage");
    let f = fsfile(&dir);
    assert_eq!(run(&["-f", &f, "frobnicate"]).code, 2);
    assert_eq!(run(&["-f", &f, "cp", "/only"]).code, 2);
    assert_eq!(run(&["-f", &f, "ls", "--bogus"]).code, 2);
    let help = run(&["--help"]);
    assert_eq!(help.code, 0);
    assert!(
        help.out.contains("usage: aloelite") && help.out.contains("  put "),
        "{}",
        help.out
    );
    let version = run(&["--version"]);
    assert_eq!(version.code, 0);
    assert!(version.out.starts_with("aloelite "), "{}", version.out);
    let fuse = run(&["fuse", "-f", &f, "/mnt"]);
    assert_eq!(fuse.code, 1);
    assert!(fuse.err.contains("aloelite-fuse"), "{}", fuse.err);
    // web runs aloelite-web with the same arguments when it is built beside
    // aloelite, and names it when it is not
    let web = run(&["web", "--version"]);
    let said = format!("{}{}", web.out, web.err);
    assert!(said.contains("aloelite-web"), "{said}");
    assert!(web.code == 0 || web.code == 1, "{said}");
}
