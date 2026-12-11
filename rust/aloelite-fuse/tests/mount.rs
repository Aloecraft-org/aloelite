//! The compatibility table (`doc/COMPATIBILITY.md`) re-established against a
//! live kernel mount — the port of `tests/test_fuse_mount.py` and
//! `tests/test_posix_surface.py`, which are the only oracle this crate has.
//!
//! Self-skipping like the reference suite: without `/dev/fuse`, or in an
//! environment that cannot mount FUSE (no privilege, no `fusermount3`), the
//! test prints why and returns rather than failing — a real daemon
//! regression still fails, an un-mountable CI box does not.
//!
//! Not ported here (it needs external tools, and is held by the Python
//! suite): the `git push` end-to-end.
#![cfg(target_os = "linux")]

use std::ffi::CString;
use std::io::Write;
use std::os::unix::fs::{FileTypeExt, MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU32, Ordering};
use std::time::{Duration, Instant};

use aloelite_core::types::Access;
use aloelite_fuse::daemon::{Mount, Options};

// ---------------------------------------------------------------------------
// harness
// ---------------------------------------------------------------------------

static SEQ: AtomicU32 = AtomicU32::new(0);

/// The environment variable that turns `sqlite_wal_second_process_body` from
/// a no-op into the second process of `sqlite_wal_is_shared_across_processes`.
const WAL_CHILD_DB: &str = "ALOELITE_FUSE_TEST_WAL_CHILD_DB";

fn scratch(label: &str) -> PathBuf {
    let n = SEQ.fetch_add(1, Ordering::Relaxed);
    let dir =
        std::env::temp_dir().join(format!("aloelite-fuse-{label}-{}-{n}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// A live mount, or `None` when the environment cannot provide one.
struct Mounted {
    mp: PathBuf,
    mount: Option<Mount>,
    root: PathBuf,
}

impl Mounted {
    fn start(label: &str) -> Option<Mounted> {
        Self::start_with(label, None, None, None)
    }

    /// `start`, with the volume's retention settings and a prune interval.
    fn start_with(
        label: &str,
        retention: Option<i64>,
        retention_on_delete: Option<i64>,
        prune_every: Option<Duration>,
    ) -> Option<Mounted> {
        if !Path::new("/dev/fuse").exists() {
            eprintln!("skip {label}: /dev/fuse not available");
            return None;
        }
        let root = scratch(label);
        let file = root.join("test.fs");
        let mp = root.join("mnt");
        std::fs::create_dir_all(&mp).unwrap();
        let opts = Options {
            file: &file,
            volume: "data",
            mountpoint: &mp,
            pin: None,
            access: Access::Rw,
            create: true,
            chunk_size: None,
            allow_other: false,
            retention,
            retention_on_delete,
            prune_every,
        };
        match Mount::spawn(&opts) {
            Ok(mount) => {
                let deadline = Instant::now() + Duration::from_secs(5);
                while Instant::now() < deadline && !is_mounted(&mp) {
                    std::thread::sleep(Duration::from_millis(50));
                }
                assert!(is_mounted(&mp), "mount did not appear");
                Some(Mounted {
                    mp,
                    mount: Some(mount),
                    root,
                })
            }
            Err(e) => {
                eprintln!("skip {label}: cannot mount FUSE here ({e})");
                std::fs::remove_dir_all(&root).ok();
                None
            }
        }
    }

    fn path(&self, name: &str) -> PathBuf {
        self.mp.join(name)
    }
}

impl Drop for Mounted {
    fn drop(&mut self) {
        if let Some(mount) = self.mount.take() {
            let _ = mount.unmount();
        }
        std::fs::remove_dir_all(&self.root).ok();
    }
}

fn is_mounted(mp: &Path) -> bool {
    std::fs::read_to_string("/proc/mounts")
        .map(|s| {
            let want = mp.to_string_lossy();
            s.lines()
                .filter_map(|l| l.split_whitespace().nth(1))
                .any(|p| p == want)
        })
        .unwrap_or(false)
}

/// A mount served by the daemon binary in a process of its own. A page fault
/// on a mapping of a FUSE file holds the faulting process's address-space
/// lock until the daemon answers; a daemon thread in that same process that
/// then needs the lock (any allocation that maps memory) never answers. So
/// whatever maps a file on the mount, sqlite included, cannot share a
/// process with the daemon, and `Mounted` will not do here.
struct Daemon {
    mp: PathBuf,
    child: std::process::Child,
    root: PathBuf,
}

impl Daemon {
    fn start(label: &str) -> Option<Daemon> {
        if !Path::new("/dev/fuse").exists() {
            eprintln!("skip {label}: /dev/fuse not available");
            return None;
        }
        let root = scratch(label);
        let mp = root.join("mnt");
        std::fs::create_dir_all(&mp).unwrap();
        let mut child = std::process::Command::new(env!("CARGO_BIN_EXE_aloelite-fuse"))
            .arg("-f")
            .arg(root.join("test.fs"))
            .args(["-v", "data", "--create"])
            .arg(&mp)
            .stderr(std::process::Stdio::null())
            .spawn()
            .unwrap();
        let deadline = Instant::now() + Duration::from_secs(5);
        while Instant::now() < deadline && !is_mounted(&mp) {
            if child.try_wait().unwrap().is_some() {
                eprintln!("skip {label}: cannot mount FUSE here");
                std::fs::remove_dir_all(&root).ok();
                return None;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        assert!(is_mounted(&mp), "mount did not appear");
        Some(Daemon { mp, child, root })
    }

    fn path(&self, name: &str) -> PathBuf {
        self.mp.join(name)
    }
}

impl Drop for Daemon {
    fn drop(&mut self) {
        let unmounted = std::process::Command::new("fusermount3")
            .arg("-u")
            .arg(&self.mp)
            .status()
            .map(|s| s.success())
            .unwrap_or(false);
        if !unmounted {
            let _ = self.child.kill();
        }
        let _ = self.child.wait();
        std::fs::remove_dir_all(&self.root).ok();
    }
}

/// A raw fd with fadvise/pread/pwrite, so a read proves what the daemon
/// served rather than what the page cache holds.
struct Fd(i32);

impl Fd {
    fn open(path: &Path, flags: i32) -> Fd {
        let c = CString::new(path.as_os_str().as_encoded_bytes()).unwrap();
        // 0o644 for O_CREAT
        let fd = unsafe { libc::open(c.as_ptr(), flags, 0o644 as libc::c_uint) };
        assert!(
            fd >= 0,
            "open {path:?}: {}",
            std::io::Error::last_os_error()
        );
        Fd(fd)
    }

    fn write_at(&self, off: i64, data: &[u8]) -> isize {
        let n = unsafe { libc::pwrite(self.0, data.as_ptr().cast(), data.len(), off) };
        assert!(n >= 0, "pwrite: {}", std::io::Error::last_os_error());
        n
    }

    fn write(&self, data: &[u8]) -> isize {
        let n = unsafe { libc::write(self.0, data.as_ptr().cast(), data.len()) };
        assert!(n >= 0, "write: {}", std::io::Error::last_os_error());
        n
    }

    /// Read `len` bytes at `off`, dropping cached pages first.
    fn read_uncached(&self, off: i64, len: usize) -> Vec<u8> {
        unsafe { libc::posix_fadvise(self.0, 0, 0, libc::POSIX_FADV_DONTNEED) };
        let mut buf = vec![0u8; len];
        let n = unsafe { libc::pread(self.0, buf.as_mut_ptr().cast(), len, off) };
        assert!(n >= 0, "pread: {}", std::io::Error::last_os_error());
        buf.truncate(n as usize);
        buf
    }

    fn size(&self) -> u64 {
        let mut st: libc::stat = unsafe { std::mem::zeroed() };
        assert_eq!(unsafe { libc::fstat(self.0, &mut st) }, 0);
        st.st_size as u64
    }
}

impl Drop for Fd {
    fn drop(&mut self) {
        unsafe { libc::close(self.0) };
    }
}

// ---------------------------------------------------------------------------
// cross-handle coherence — the incident the shared overlay was written for
// ---------------------------------------------------------------------------

#[test]
fn a_second_fd_sees_unflushed_writes() {
    let Some(m) = Mounted::start("second-fd") else {
        return;
    };
    let p = m.path("t.bin");
    let w = Fd::open(&p, libc::O_RDWR | libc::O_CREAT | libc::O_TRUNC);
    w.write(&[b'A'; 60000]);
    let r = Fd::open(&p, libc::O_RDONLY);
    assert_eq!(w.size(), 60000);
    assert_eq!(r.size(), 60000);
    assert_eq!(r.read_uncached(0, 70000), vec![b'A'; 60000]);
}

/// Extend through an open rw fd, wait out the 1 s entry TTL, then open the
/// file again BY PATH. The fresh LOOKUP must carry the pending size: the
/// kernel adopts the size in a lookup reply, and a committed-only answer
/// shrank i_size under the writer so the new reader was cut short.
/// PostgreSQL 18's initdb copies template files exactly this way.
#[test]
fn a_lookup_after_the_entry_ttl_keeps_the_unflushed_size() {
    let Some(m) = Mounted::start("lookup-ttl") else {
        return;
    };
    let p = m.path("grow.bin");
    std::fs::write(&p, [b'a'; 8192]).unwrap();
    let w = Fd::open(&p, libc::O_RDWR);
    w.write_at(8192, &[b'b'; 24576]);
    std::thread::sleep(std::time::Duration::from_millis(1500));
    let r = Fd::open(&p, libc::O_RDONLY);
    assert_eq!(r.size(), 32768);
    let mut want = vec![b'a'; 8192];
    want.extend(std::iter::repeat_n(b'b', 24576));
    assert_eq!(r.read_uncached(0, 65536), want);
    drop(w);
}

#[test]
fn concurrent_rw_handles_do_not_lose_updates() {
    let Some(m) = Mounted::start("concurrent-rw") else {
        return;
    };
    let p = m.path("two.bin");
    let w1 = Fd::open(&p, libc::O_RDWR | libc::O_CREAT | libc::O_TRUNC);
    let w2 = Fd::open(&p, libc::O_RDWR);
    w1.write_at(0, &[b'X'; 100]);
    w2.write_at(200, &[b'Y'; 100]);
    drop(w1);
    drop(w2);
    let r = Fd::open(&p, libc::O_RDONLY);
    let mut want = vec![b'X'; 100];
    want.extend(std::iter::repeat_n(0u8, 100));
    want.extend(std::iter::repeat_n(b'Y', 100));
    assert_eq!(r.read_uncached(0, 400), want);
}

#[test]
fn an_append_batch_is_visible_before_close() {
    let Some(m) = Mounted::start("append") else {
        return;
    };
    let p = m.path("log.txt");
    let a = Fd::open(&p, libc::O_WRONLY | libc::O_CREAT | libc::O_APPEND);
    a.write(b"line1\n");
    let r = Fd::open(&p, libc::O_RDONLY);
    assert_eq!(r.read_uncached(0, 100), b"line1\n");
}

/// PostgreSQL recycles a WAL segment by renaming it while a backend may
/// still hold it open, then writes and fdatasyncs through that fd (issue
/// #96). A handle that kept the path it was opened by answered ENOENT, a
/// PANIC for postgres, or wrote into a new file at the old name. Every
/// writing handle kind must keep writing to the file it opened, and a reader
/// keep reading it. The port of the same tests in tests/test_fuse_mount.py.
#[test]
fn a_handle_follows_its_file_through_a_rename() {
    let Some(m) = Mounted::start("rename-open") else {
        return;
    };
    let kinds = [
        ("rdwr", libc::O_RDWR),
        ("wronly", libc::O_WRONLY),
        ("append", libc::O_WRONLY | libc::O_APPEND),
        ("trunc", libc::O_WRONLY | libc::O_TRUNC),
    ];
    for (label, flags) in kinds {
        let old = m.path(&format!("{label}.old"));
        let new = m.path(&format!("{label}.new"));
        std::fs::write(&old, b"").unwrap();
        let fd = Fd::open(&old, flags);
        fd.write(&[b'a'; 5000]);
        std::fs::rename(&old, &new).unwrap();
        std::fs::write(&old, b"impostor").unwrap();
        fd.write(&[b'b'; 5000]);
        assert_eq!(unsafe { libc::fsync(fd.0) }, 0, "{label}: fsync");
        drop(fd);
        let mut want = vec![b'a'; 5000];
        want.extend(std::iter::repeat_n(b'b', 5000));
        let got = std::fs::read(&new).unwrap();
        assert!(
            got == want,
            "{label}: {} bytes, not the 10000 written",
            got.len()
        );
        assert_eq!(std::fs::read(&old).unwrap(), b"impostor", "{label}");
    }
    let old = m.path("r.old");
    let new = m.path("r.new");
    std::fs::write(&old, [b'x'; 9000]).unwrap();
    let r = Fd::open(&old, libc::O_RDONLY);
    std::fs::rename(&old, &new).unwrap();
    std::fs::write(&old, b"impostor").unwrap();
    assert!(
        r.read_uncached(0, 10000) == vec![b'x'; 9000],
        "reader lost its file"
    );
}

#[test]
fn a_plain_write_close_reopen_round_trips() {
    let Some(m) = Mounted::start("roundtrip") else {
        return;
    };
    let p = m.path("clean.bin");
    {
        let mut f = std::fs::File::create(&p).unwrap();
        f.write_all(&[b'Q'; 60000]).unwrap();
    }
    let r = Fd::open(&p, libc::O_RDONLY);
    assert_eq!(r.read_uncached(0, 70000), vec![b'Q'; 60000]);
}

// ---------------------------------------------------------------------------
// the POSIX surface
// ---------------------------------------------------------------------------

#[test]
fn directories_and_listing() {
    let Some(m) = Mounted::start("dirs") else {
        return;
    };
    std::fs::create_dir(m.path("d")).unwrap();
    std::fs::write(m.path("d/f"), b"hi").unwrap();
    let mut names: Vec<String> = std::fs::read_dir(m.path("d"))
        .unwrap()
        .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
        .collect();
    names.sort();
    assert_eq!(names, vec!["f"]);
    assert_eq!(std::fs::read(m.path("d/f")).unwrap(), b"hi");
    std::fs::remove_file(m.path("d/f")).unwrap();
    std::fs::remove_dir(m.path("d")).unwrap();
    assert!(!m.path("d").exists());
}

/// Issue #98: rename(2) onto a taken name replaces it, in one folder and
/// across two, so one unlink leaves the folder empty and rmdir succeeds.
#[test]
fn a_rename_onto_a_taken_name_replaces_it() {
    let Some(m) = Mounted::start("rename-replace") else {
        return;
    };
    std::fs::create_dir(m.path("d")).unwrap();
    std::fs::create_dir(m.path("e")).unwrap();
    std::fs::write(m.path("d/f"), b"first").unwrap();
    std::fs::write(m.path("d/t"), b"second").unwrap();
    std::fs::rename(m.path("d/t"), m.path("d/f")).unwrap();
    std::fs::write(m.path("e/f"), b"third").unwrap();
    std::fs::rename(m.path("e/f"), m.path("d/f")).unwrap();
    assert_eq!(std::fs::read(m.path("d/f")).unwrap(), b"third");
    std::fs::remove_file(m.path("d/f")).unwrap();
    assert!(!m.path("d/f").exists());
    std::fs::remove_dir(m.path("d")).unwrap();
    // a folder onto an empty folder replaces it; onto a full one is ENOTEMPTY
    std::fs::create_dir(m.path("full")).unwrap();
    std::fs::write(m.path("full/x"), b"x").unwrap();
    std::fs::create_dir(m.path("empty")).unwrap();
    let err = std::fs::rename(m.path("e"), m.path("full")).unwrap_err();
    assert_eq!(err.raw_os_error(), Some(libc::ENOTEMPTY));
    std::fs::rename(m.path("e"), m.path("empty")).unwrap();
    assert!(!m.path("e").exists());
    std::fs::remove_dir(m.path("empty")).unwrap();
}

/// renameat2(RENAME_NOREPLACE) onto a taken name is EEXIST and moves nothing.
#[test]
fn rename_noreplace_onto_a_taken_name_is_eexist() {
    let Some(m) = Mounted::start("rename-noreplace") else {
        return;
    };
    std::fs::write(m.path("a"), b"a").unwrap();
    std::fs::write(m.path("b"), b"b").unwrap();
    let c = |p: PathBuf| CString::new(p.as_os_str().as_encoded_bytes()).unwrap();
    let (a, b) = (c(m.path("a")), c(m.path("b")));
    // SAFETY: two valid NUL-terminated paths; AT_FDCWD with absolute paths
    let rc = unsafe {
        libc::renameat2(
            libc::AT_FDCWD,
            a.as_ptr(),
            libc::AT_FDCWD,
            b.as_ptr(),
            libc::RENAME_NOREPLACE,
        )
    };
    assert_eq!(rc, -1);
    assert_eq!(
        std::io::Error::last_os_error().raw_os_error(),
        Some(libc::EEXIST)
    );
    assert_eq!(std::fs::read(m.path("a")).unwrap(), b"a");
    assert_eq!(std::fs::read(m.path("b")).unwrap(), b"b");
}

#[test]
fn hardlinks_share_a_node_and_count_placements() {
    let Some(m) = Mounted::start("hardlink") else {
        return;
    };
    let a = m.path("a");
    let b = m.path("b");
    std::fs::write(&a, b"original").unwrap();
    std::fs::hard_link(&a, &b).unwrap();
    let ino_a = std::fs::metadata(&a).unwrap().ino();
    let ino_b = std::fs::metadata(&b).unwrap().ino();
    assert_eq!(ino_a, ino_b);
    assert_eq!(std::fs::metadata(&a).unwrap().nlink(), 2);
    std::fs::write(&b, b"rewritten through b").unwrap();
    let r = Fd::open(&a, libc::O_RDONLY);
    assert_eq!(r.read_uncached(0, 64), b"rewritten through b");
    std::fs::remove_file(&a).unwrap();
    assert!(!a.exists());
    assert_eq!(std::fs::read(&b).unwrap(), b"rewritten through b");
    assert_eq!(std::fs::metadata(&b).unwrap().nlink(), 1);
}

#[test]
fn symlinks_are_first_class() {
    let Some(m) = Mounted::start("symlink") else {
        return;
    };
    std::fs::write(m.path("target"), b"payload").unwrap();
    std::os::unix::fs::symlink("target", m.path("link")).unwrap();
    assert_eq!(
        std::fs::read_link(m.path("link")).unwrap(),
        Path::new("target")
    );
    // following the link reads the target's content
    assert_eq!(std::fs::read(m.path("link")).unwrap(), b"payload");
}

#[test]
fn fifos_are_made_and_device_nodes_refused() {
    let Some(m) = Mounted::start("mknod") else {
        return;
    };
    let fifo = CString::new(m.path("fifo").as_os_str().as_encoded_bytes()).unwrap();
    assert_eq!(unsafe { libc::mkfifo(fifo.as_ptr(), 0o640) }, 0);
    let md = std::fs::metadata(m.path("fifo")).unwrap();
    assert!(md.file_type().is_fifo());
    assert_eq!(md.permissions().mode() & 0o7777, 0o640);
    // a device node is refused with EPERM (D-3)
    let dev = CString::new(m.path("dev").as_os_str().as_encoded_bytes()).unwrap();
    let rc = unsafe { libc::mknod(dev.as_ptr(), libc::S_IFBLK | 0o600, libc::makedev(1, 3)) };
    assert_eq!(rc, -1);
    assert_eq!(
        std::io::Error::last_os_error().raw_os_error(),
        Some(libc::EPERM)
    );
}

#[test]
fn user_xattrs_round_trip_and_other_namespaces_are_refused() {
    let Some(m) = Mounted::start("xattr") else {
        return;
    };
    let p = m.path("xf");
    std::fs::write(&p, b"x").unwrap();
    set_xattr(&p, "user.test", b"value");
    set_xattr(&p, "user.other", b"\x00\xffbinary");
    assert_eq!(get_xattr(&p, "user.test"), Some(b"value".to_vec()));
    let mut names = list_xattr(&p);
    names.sort();
    assert_eq!(
        names,
        vec!["user.other".to_string(), "user.test".to_string()]
    );
    set_xattr(&p, "user.test", b"replaced");
    assert_eq!(get_xattr(&p, "user.test"), Some(b"replaced".to_vec()));
    remove_xattr(&p, "user.test");
    assert_eq!(get_xattr(&p, "user.test"), None); // ENODATA
    // a non-user namespace is refused, like the reference's pytest.raises.
    // The exact errno is the environment's, not ours: the daemon answers
    // ENOTSUP, but the kernel screens `trusted.*` for CAP_SYS_ADMIN first, so
    // an unprivileged caller is refused with EPERM before the handler runs.
    let name = CString::new("trusted.evil").unwrap();
    let cp = CString::new(p.as_os_str().as_encoded_bytes()).unwrap();
    let rc = unsafe { libc::setxattr(cp.as_ptr(), name.as_ptr(), c"x".as_ptr().cast(), 1, 0) };
    assert_eq!(rc, -1, "a non-user xattr namespace must be refused");
}

#[test]
fn ownership_and_times_are_real() {
    let Some(m) = Mounted::start("owner") else {
        return;
    };
    let p = m.path("of");
    std::fs::write(&p, b"x").unwrap();
    std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o751)).unwrap();
    assert_eq!(
        std::fs::metadata(&p).unwrap().permissions().mode() & 0o7777,
        0o751
    );
    // utimensat with nanosecond precision, preserved exactly
    let atime = 1_234_567_890_123_456_789i64;
    let mtime = 1_555_555_555_123_456_789i64;
    let times = [ts(atime), ts(mtime)];
    let cp = CString::new(p.as_os_str().as_encoded_bytes()).unwrap();
    let rc = unsafe { libc::utimensat(libc::AT_FDCWD, cp.as_ptr(), times.as_ptr(), 0) };
    assert_eq!(rc, 0, "utimensat: {}", std::io::Error::last_os_error());
    let md = std::fs::metadata(&p).unwrap();
    assert_eq!(md.mtime_nsec(), 123_456_789);
    assert_eq!(md.mtime(), 1_555_555_555);
}

#[test]
fn a_write_past_eof_zero_fills_the_gap() {
    let Some(m) = Mounted::start("sparse") else {
        return;
    };
    let p = m.path("sparse");
    let off = 1 << 20;
    let f = Fd::open(&p, libc::O_RDWR | libc::O_CREAT);
    f.write_at(off, b"END");
    drop(f);
    assert_eq!(std::fs::metadata(&p).unwrap().len(), off as u64 + 3);
    let r = Fd::open(&p, libc::O_RDONLY);
    assert_eq!(r.read_uncached(0, 4096), vec![0u8; 4096]);
    assert_eq!(r.read_uncached(off, 3), b"END");
}

#[test]
fn a_random_overwrite_lands_and_truncate_shrinks() {
    let Some(m) = Mounted::start("rw-overwrite") else {
        return;
    };
    let p = m.path("edit.bin");
    std::fs::write(&p, b"0123456789").unwrap();
    let f = Fd::open(&p, libc::O_RDWR);
    f.write_at(4, b"AB");
    drop(f);
    assert_eq!(std::fs::read(&p).unwrap(), b"0123AB6789");
    let f = std::fs::OpenOptions::new().write(true).open(&p).unwrap();
    f.set_len(4).unwrap();
    drop(f);
    assert_eq!(std::fs::read(&p).unwrap(), b"0123");
}

// ---------------------------------------------------------------------------
// xattr helpers (no std API)
// ---------------------------------------------------------------------------

fn set_xattr(path: &Path, name: &str, value: &[u8]) {
    let p = CString::new(path.as_os_str().as_encoded_bytes()).unwrap();
    let n = CString::new(name).unwrap();
    let rc = unsafe {
        libc::setxattr(
            p.as_ptr(),
            n.as_ptr(),
            value.as_ptr().cast(),
            value.len(),
            0,
        )
    };
    assert_eq!(
        rc,
        0,
        "setxattr {name}: {}",
        std::io::Error::last_os_error()
    );
}

fn get_xattr(path: &Path, name: &str) -> Option<Vec<u8>> {
    let p = CString::new(path.as_os_str().as_encoded_bytes()).unwrap();
    let n = CString::new(name).unwrap();
    let mut buf = vec![0u8; 256];
    let rc = unsafe { libc::getxattr(p.as_ptr(), n.as_ptr(), buf.as_mut_ptr().cast(), buf.len()) };
    if rc < 0 {
        return None;
    }
    buf.truncate(rc as usize);
    Some(buf)
}

fn list_xattr(path: &Path) -> Vec<String> {
    let p = CString::new(path.as_os_str().as_encoded_bytes()).unwrap();
    let mut buf = vec![0u8; 1024];
    let rc = unsafe { libc::listxattr(p.as_ptr(), buf.as_mut_ptr().cast(), buf.len()) };
    assert!(rc >= 0, "listxattr: {}", std::io::Error::last_os_error());
    buf.truncate(rc as usize);
    buf.split(|b| *b == 0)
        .filter(|s| !s.is_empty())
        .map(|s| String::from_utf8_lossy(s).into_owned())
        .collect()
}

fn remove_xattr(path: &Path, name: &str) {
    let p = CString::new(path.as_os_str().as_encoded_bytes()).unwrap();
    let n = CString::new(name).unwrap();
    let rc = unsafe { libc::removexattr(p.as_ptr(), n.as_ptr()) };
    assert_eq!(
        rc,
        0,
        "removexattr {name}: {}",
        std::io::Error::last_os_error()
    );
}

fn ts(ns: i64) -> libc::timespec {
    libc::timespec {
        tv_sec: (ns / 1_000_000_000) as libc::time_t,
        tv_nsec: (ns % 1_000_000_000) as _,
    }
}

#[test]
fn a_mount_that_prunes_enforces_the_volumes_retention() {
    let Some(m) = Mounted::start_with("prune", Some(1), Some(0), Some(Duration::from_millis(400)))
    else {
        return;
    };
    for round in 0..4u8 {
        std::fs::write(m.path("kept"), [b'a' + round; 16]).unwrap();
    }
    std::fs::write(m.path("gone"), b"deleted").unwrap();
    std::fs::remove_file(m.path("gone")).unwrap();

    // a second connection, as any other reader of the file would be
    let file = m.root.join("test.fs");
    let counts = || -> (i64, i64) {
        let db = aloelite_store::file::open(&file).unwrap();
        let got = db
            .connection()
            .query_row(
                "SELECT (SELECT count(*) FROM content_commit), \
                        (SELECT count(*) FROM node WHERE type = 'entry')",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        db.close().unwrap();
        got
    };
    let deadline = Instant::now() + Duration::from_secs(10);
    while Instant::now() < deadline && counts() != (1, 1) {
        std::thread::sleep(Duration::from_millis(100));
    }
    assert_eq!(counts(), (1, 1), "(versions, entries) after a prune");
    assert_eq!(std::fs::read(m.path("kept")).unwrap(), [b'd'; 16]);
}

// ---------------------------------------------------------------------------
// ownership on create, and the end of a session (issue #15)
// ---------------------------------------------------------------------------

/// A node is owned by the caller that made it, carries exactly the mode it
/// asked for (less the umask), and under a setgid directory takes the
/// directory's group, a new subdirectory inheriting the setgid bit. The
/// daemon's own uid used to be recorded instead, which with
/// default_permissions locked another uid out of its own tree.
#[test]
fn new_nodes_belong_to_the_caller() {
    let Some(m) = Mounted::start("owner") else {
        return;
    };
    let (uid, gid) = unsafe { (libc::geteuid(), libc::getegid()) };
    let old = unsafe { libc::umask(0o022) };
    let mkdir = |p: &Path, mode: u32| {
        let c = CString::new(p.as_os_str().as_encoded_bytes()).unwrap();
        assert_eq!(unsafe { libc::mkdir(c.as_ptr(), mode) }, 0, "mkdir {p:?}");
    };
    mkdir(&m.path("d"), 0o750);
    drop(Fd::open(&m.path("d/f"), libc::O_WRONLY | libc::O_CREAT));
    let d = std::fs::metadata(m.path("d")).unwrap();
    let f = std::fs::metadata(m.path("d/f")).unwrap();
    assert_eq!((d.uid(), d.gid(), d.mode() & 0o7777), (uid, gid, 0o750));
    assert_eq!((f.uid(), f.gid(), f.mode() & 0o7777), (uid, gid, 0o644));

    // setgid inheritance needs a group other than ours, which only root
    // can give a directory
    if uid == 0 {
        let other = 65534;
        std::os::unix::fs::chown(m.path("d"), None, Some(other)).unwrap();
        std::fs::set_permissions(m.path("d"), std::fs::Permissions::from_mode(0o2775)).unwrap();
        mkdir(&m.path("d/sub"), 0o755);
        drop(Fd::open(&m.path("d/g"), libc::O_WRONLY | libc::O_CREAT));
        let sub = std::fs::metadata(m.path("d/sub")).unwrap();
        let g = std::fs::metadata(m.path("d/g")).unwrap();
        assert_eq!((sub.gid(), sub.mode() & 0o7777), (other, 0o2755));
        assert_eq!((g.gid(), g.mode() & 0o7777), (other, 0o644));
    }
    unsafe { libc::umask(old) };
}

/// An unmount from outside ends the session, and tearing the mount down
/// afterwards succeeds: the daemon used to unmount the path a second time,
/// fail with EINVAL, and exit 1 after an ordinary `fusermount3 -u`.
#[test]
fn an_external_unmount_ends_the_session_cleanly() {
    let Some(mut m) = Mounted::start("external-umount") else {
        return;
    };
    std::fs::write(m.path("f"), b"kept").unwrap();
    let status = std::process::Command::new("fusermount3")
        .arg("-u")
        .arg(&m.mp)
        .status();
    let Ok(status) = status else {
        eprintln!("skip external-umount: no fusermount3");
        return;
    };
    assert!(status.success(), "fusermount3 -u failed");
    let mount = m.mount.take().unwrap();
    let deadline = Instant::now() + Duration::from_secs(5);
    while Instant::now() < deadline && !mount.ended() {
        std::thread::sleep(Duration::from_millis(50));
    }
    assert!(mount.ended(), "session did not notice the unmount");
    mount.unmount().expect("teardown after an external unmount");
}

/// SIGKILL the daemon, clear the dead kernel mount, and mount again at once.
/// The killed daemon's rw row used to refuse the remount until its
/// five-minute lease ran out; its recorded holder is now provably gone, so
/// the next daemon retires the row.
#[test]
fn a_killed_daemons_mount_does_not_block_a_remount() {
    if !Path::new("/dev/fuse").exists() {
        eprintln!("skip killed-daemon: /dev/fuse not available");
        return;
    }
    let root = scratch("killed-daemon");
    let (file, mp) = (root.join("k.fs"), root.join("mnt"));
    std::fs::create_dir_all(&mp).unwrap();
    let daemon = |create: bool| {
        let mut cmd = std::process::Command::new(env!("CARGO_BIN_EXE_aloelite-fuse"));
        cmd.arg("-f").arg(&file).args(["-v", "data"]);
        if create {
            cmd.arg("--create");
        }
        cmd.arg(&mp)
            .stderr(std::process::Stdio::null())
            .spawn()
            .unwrap()
    };
    let wait_mounted = |child: &mut std::process::Child| {
        let deadline = Instant::now() + Duration::from_secs(5);
        while Instant::now() < deadline && !is_mounted(&mp) {
            if child.try_wait().unwrap().is_some() {
                return false;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        is_mounted(&mp)
    };
    let mut first = daemon(true);
    if !wait_mounted(&mut first) {
        eprintln!("skip killed-daemon: cannot mount FUSE here");
        let _ = first.kill();
        std::fs::remove_dir_all(&root).ok();
        return;
    }
    std::fs::write(mp.join("f"), b"kept").unwrap();
    first.kill().unwrap(); // SIGKILL
    first.wait().unwrap();
    let cleared = std::process::Command::new("fusermount3")
        .arg("-u")
        .arg(&mp)
        .status()
        .map(|s| s.success())
        .unwrap_or(false);
    assert!(cleared, "fusermount3 -u of the dead mount");

    let mut second = daemon(false);
    assert!(wait_mounted(&mut second), "remount refused after a SIGKILL");
    assert_eq!(std::fs::read(mp.join("f")).unwrap(), b"kept");
    let _ = std::process::Command::new("fusermount3")
        .arg("-u")
        .arg(&mp)
        .status();
    assert!(
        second.wait().unwrap().success(),
        "daemon exit after fusermount3 -u"
    );
    std::fs::remove_dir_all(&root).ok();
}

// ---------------------------------------------------------------------------
// shared mappings and sqlite — what a WAL database on a mount stands on
// ---------------------------------------------------------------------------

/// A `MAP_SHARED` mapping of a whole file, unmapped on drop.
struct Map {
    ptr: *mut u8,
    len: usize,
}

impl Map {
    fn of(fd: &Fd, len: usize) -> Map {
        let ptr = unsafe {
            libc::mmap(
                std::ptr::null_mut(),
                len,
                libc::PROT_READ | libc::PROT_WRITE,
                libc::MAP_SHARED,
                fd.0,
                0,
            )
        };
        assert_ne!(
            ptr,
            libc::MAP_FAILED,
            "mmap MAP_SHARED: {}",
            std::io::Error::last_os_error()
        );
        Map {
            ptr: ptr.cast(),
            len,
        }
    }

    fn bytes(&mut self) -> &mut [u8] {
        unsafe { std::slice::from_raw_parts_mut(self.ptr, self.len) }
    }

    fn sync(&self) {
        let rc = unsafe { libc::msync(self.ptr.cast(), self.len, libc::MS_SYNC) };
        assert_eq!(rc, 0, "msync: {}", std::io::Error::last_os_error());
    }
}

impl Drop for Map {
    fn drop(&mut self) {
        unsafe { libc::munmap(self.ptr.cast(), self.len) };
    }
}

/// Bytes stored through a shared mapping reach the daemon on msync: a read
/// that bypasses the page cache returns them.
#[test]
fn a_shared_mapping_write_reaches_the_daemon() {
    let Some(m) = Daemon::start("mmap-write") else {
        return;
    };
    let p = m.path("mapped");
    let f = Fd::open(&p, libc::O_RDWR | libc::O_CREAT);
    f.write(&[0u8; 4096]);
    let mut map = Map::of(&f, 4096);
    map.bytes()[..5].copy_from_slice(b"HELLO");
    map.sync();
    drop(map);
    drop(f);
    let r = Fd::open(&p, libc::O_RDONLY);
    assert_eq!(r.read_uncached(0, 5), b"HELLO");
}

/// Two mappings of one file through separate descriptors are the same
/// memory: a store through one is read through the other with no msync.
/// sqlite's `-shm` wal-index is exactly this.
#[test]
fn two_shared_mappings_of_a_file_are_one_memory() {
    let Some(m) = Daemon::start("mmap-shared") else {
        return;
    };
    let p = m.path("mapped");
    let a = Fd::open(&p, libc::O_RDWR | libc::O_CREAT);
    a.write(&[0u8; 4096]);
    let b = Fd::open(&p, libc::O_RDWR);
    let mut ma = Map::of(&a, 4096);
    let mut mb = Map::of(&b, 4096);
    ma.bytes()[100..105].copy_from_slice(b"WORLD");
    assert_eq!(&mb.bytes()[100..105], b"WORLD");
}

/// sqlite on a mount in rollback-journal and in WAL mode: the mode is
/// granted, rows survive a close and reopen, and the file checks clean.
#[test]
fn sqlite_runs_in_rollback_and_wal_modes() {
    let Some(m) = Daemon::start("sqlite-modes") else {
        return;
    };
    for mode in ["delete", "wal"] {
        let db = m.path(&format!("probe-{mode}.db"));
        let conn = rusqlite::Connection::open(&db).unwrap();
        let got: String = conn
            .query_row(&format!("PRAGMA journal_mode={mode}"), [], |r| r.get(0))
            .unwrap();
        assert_eq!(got, mode);
        conn.execute_batch("CREATE TABLE t(x)").unwrap();
        for i in 0..100 {
            conn.execute("INSERT INTO t VALUES (?1)", [i]).unwrap();
        }
        drop(conn);

        let conn = rusqlite::Connection::open(&db).unwrap();
        let rows: i64 = conn
            .query_row("SELECT count(*) FROM t", [], |r| r.get(0))
            .unwrap();
        assert_eq!(rows, 100, "{mode}");
        let check: String = conn
            .query_row("PRAGMA integrity_check", [], |r| r.get(0))
            .unwrap();
        assert_eq!(check, "ok", "{mode}");
    }
}

/// A second process reads and writes a WAL database the first still holds
/// open, with the rows still in the `-wal` file. The two coordinate through
/// the `-shm` mapping and its locks, which is what the daemon has to serve.
/// The second process is this test binary run again on
/// `sqlite_wal_second_process_body`.
#[test]
fn sqlite_wal_is_shared_across_processes() {
    let Some(m) = Daemon::start("sqlite-wal-shared") else {
        return;
    };
    let db = m.path("shared.db");
    let conn = rusqlite::Connection::open(&db).unwrap();
    let got: String = conn
        .query_row("PRAGMA journal_mode=wal", [], |r| r.get(0))
        .unwrap();
    assert_eq!(got, "wal");
    conn.execute_batch("PRAGMA wal_autocheckpoint=0; CREATE TABLE t(x)")
        .unwrap();
    for i in 0..50 {
        conn.execute("INSERT INTO t VALUES (?1)", [i]).unwrap();
    }

    let out = std::process::Command::new(std::env::current_exe().unwrap())
        .args(["--exact", "sqlite_wal_second_process_body", "--nocapture"])
        .env(WAL_CHILD_DB, &db)
        .output()
        .unwrap();
    assert!(
        out.status.success(),
        "second process failed:\n{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );

    let rows: i64 = conn
        .query_row("SELECT count(*) FROM t", [], |r| r.get(0))
        .unwrap();
    assert_eq!(rows, 51, "the second process's row is visible here");
    let check: String = conn
        .query_row("PRAGMA integrity_check", [], |r| r.get(0))
        .unwrap();
    assert_eq!(check, "ok");
}

/// The second process of `sqlite_wal_is_shared_across_processes`. Run on its
/// own, without the variable, it has nothing to do.
#[test]
fn sqlite_wal_second_process_body() {
    let Some(db) = std::env::var_os(WAL_CHILD_DB) else {
        return;
    };
    let conn = rusqlite::Connection::open(db).unwrap();
    conn.busy_timeout(Duration::from_secs(10)).unwrap();
    let rows: i64 = conn
        .query_row("SELECT count(*) FROM t", [], |r| r.get(0))
        .unwrap();
    assert_eq!(rows, 50, "rows the first process left in the -wal file");
    conn.execute("INSERT INTO t VALUES (50)", []).unwrap();
}
