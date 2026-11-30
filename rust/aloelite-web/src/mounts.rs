//! FUSE mounts on the host: one `aloelite-fuse` child per mounted volume,
//! the Rust side of `manager/engine/supervisor.py`. The child holds the
//! engine mount; this side starts it, waits until the kernel lists the
//! mountpoint, and ends it with `fusermount3 -u`. Every child is unmounted
//! when the server stops.
//!
//! Entry points:
//!   Supervisor::new(dir)          mounts under `dir`, or none when None
//!   Supervisor::missing()         why mounts are off, or None
//!   Supervisor::mount(...)        one volume at a mountpoint
//!   Supervisor::unmount(mp)       end one mount, remove its directory
//!   Supervisor::mount_drive / unmount_drive   a drive's directory
//!   Supervisor::is_active(mp)     whether the kernel serves it
//!   Supervisor::shutdown()        end every mount
//!
//! Configurable values:
//!   FUSE_PROGRAM      the child, found beside this program, else on PATH
//!   UNMOUNT_PROGRAM   what ends a mount
//!   PIN_ENV           the child's variable that holds a PIN
//!   READY_SECONDS     how long a mount has to appear
//!   STOP_SECONDS      how long a child has to exit once unmounted
//!   POLL              how often both are looked at
//!   WRONG_PIN         what the child says when the PIN is wrong
//!
//! Fan-out: MountErr, what a mount can fail with, and the reason each
//! gives the routes.

use std::collections::HashMap;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

pub const FUSE_PROGRAM: &str = "aloelite-fuse";
pub const UNMOUNT_PROGRAM: &str = "fusermount3";
pub const PIN_ENV: &str = "ALOELITE_MOUNT_PIN";
pub const READY_SECONDS: u64 = 15;
pub const STOP_SECONDS: u64 = 10;
pub const POLL: Duration = Duration::from_millis(20);
pub const WRONG_PIN: &str = "wrong PIN";

#[derive(Debug)]
pub enum MountErr {
    /// The host cannot mount: the reason (no directory, no /dev/fuse, ...).
    Unavailable(String),
    /// The mountpoint is taken: mounted already, or a directory with
    /// something in it.
    AlreadyMounted,
    BadPin,
    /// The child did not mount within READY_SECONDS.
    Timeout,
    /// The child exited without mounting: what it said.
    Failed(String),
}

impl std::fmt::Display for MountErr {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            MountErr::Unavailable(why) => f.write_str(why),
            MountErr::AlreadyMounted => f.write_str("already mounted"),
            MountErr::BadPin => f.write_str(WRONG_PIN),
            MountErr::Timeout => f.write_str("mount readiness check timed out"),
            MountErr::Failed(said) => f.write_str(said),
        }
    }
}

pub struct Supervisor {
    pub dir: Option<PathBuf>,
    children: Mutex<HashMap<PathBuf, Child>>,
}

impl Supervisor {
    pub fn new(dir: Option<PathBuf>) -> Self {
        Supervisor {
            dir,
            children: Mutex::new(HashMap::new()),
        }
    }

    /// Why this host makes no mounts, or None when it can.
    pub fn missing(&self) -> Option<String> {
        if self.dir.is_none() {
            return Some(crate::app::MOUNTS_OFF.to_owned());
        }
        if !Path::new("/dev/fuse").exists() {
            return Some("FUSE mounts are off: /dev/fuse is missing".into());
        }
        if find_program(UNMOUNT_PROGRAM).is_none() {
            return Some(format!(
                "FUSE mounts are off: {UNMOUNT_PROGRAM} is missing (install fuse3)"
            ));
        }
        if find_program(FUSE_PROGRAM).is_none() {
            return Some(format!(
                "FUSE mounts are off: {FUSE_PROGRAM} is missing (install it beside aloelite-web)"
            ));
        }
        None
    }

    /// A drive's directory under the mount directory, made readable by
    /// everyone and writable by nobody else.
    pub fn mount_drive(&self, name: &str) -> Result<PathBuf, MountErr> {
        let path = self.under(name)?;
        make_empty_dir(&path)?;
        set_mode(&path, 0o755);
        Ok(path)
    }

    pub fn unmount_drive(&self, path: &Path) {
        let _ = std::fs::remove_dir(path);
    }

    /// Mount `volume` of `file` at `mountpoint`, made if it is not there.
    /// Returns once the kernel lists it.
    pub fn mount(
        &self,
        file: &Path,
        volume: &str,
        pin: Option<&str>,
        mountpoint: &Path,
    ) -> Result<(), MountErr> {
        if let Some(why) = self.missing() {
            return Err(MountErr::Unavailable(why));
        }
        if self.is_active(mountpoint) {
            return Err(MountErr::AlreadyMounted);
        }
        make_empty_dir(mountpoint)?;
        let program = find_program(FUSE_PROGRAM).expect("checked by missing()");
        let mut cmd = Command::new(program);
        cmd.arg("-f").arg(file).arg("-v").arg(volume);
        if let Some(pin) = pin {
            cmd.arg("--pin-env").arg(PIN_ENV).env(PIN_ENV, pin);
        } else {
            cmd.env_remove(PIN_ENV);
        }
        cmd.arg(mountpoint)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::piped());
        let mut child = match cmd.spawn() {
            Ok(c) => c,
            Err(e) => {
                let _ = std::fs::remove_dir(mountpoint);
                return Err(MountErr::Failed(format!("{FUSE_PROGRAM}: {e}")));
            }
        };
        let deadline = Instant::now() + Duration::from_secs(READY_SECONDS);
        loop {
            if mounted(mountpoint) {
                self.lock().insert(mountpoint.to_path_buf(), child);
                return Ok(());
            }
            if let Ok(Some(_)) = child.try_wait() {
                let mut said = String::new();
                if let Some(mut err) = child.stderr.take() {
                    let _ = err.read_to_string(&mut said);
                }
                let _ = std::fs::remove_dir(mountpoint);
                return Err(failure(&said));
            }
            if Instant::now() >= deadline {
                let _ = child.kill();
                let _ = child.wait();
                unmount_quiet(mountpoint);
                let _ = std::fs::remove_dir(mountpoint);
                return Err(MountErr::Timeout);
            }
            std::thread::sleep(POLL);
        }
    }

    /// End the mount at `mountpoint` and remove its directory. A mount
    /// this process did not start (left by an earlier one) is unmounted
    /// too.
    pub fn unmount(&self, mountpoint: &Path) {
        let child = self.lock().remove(mountpoint);
        unmount_quiet(mountpoint);
        if let Some(mut child) = child {
            let deadline = Instant::now() + Duration::from_secs(STOP_SECONDS);
            loop {
                match child.try_wait() {
                    Ok(Some(_)) | Err(_) => break,
                    Ok(None) if Instant::now() >= deadline => {
                        let _ = child.kill();
                        let _ = child.wait();
                        break;
                    }
                    Ok(None) => std::thread::sleep(POLL),
                }
            }
        }
        let _ = std::fs::remove_dir(mountpoint);
    }

    /// Whether the kernel serves `mountpoint` and its child still runs.
    pub fn is_active(&self, mountpoint: &Path) -> bool {
        if !mounted(mountpoint) {
            return false;
        }
        match self.lock().get_mut(mountpoint) {
            Some(child) => matches!(child.try_wait(), Ok(None)),
            None => true,
        }
    }

    /// Every mount this process holds, ended; the mountpoints it ended.
    pub fn shutdown(&self) -> Vec<PathBuf> {
        let held: Vec<PathBuf> = self.lock().keys().cloned().collect();
        for mp in &held {
            self.unmount(mp);
        }
        held
    }

    fn under(&self, name: &str) -> Result<PathBuf, MountErr> {
        match &self.dir {
            Some(dir) => Ok(dir.join(name)),
            None => Err(MountErr::Unavailable(crate::app::MOUNTS_OFF.to_owned())),
        }
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, HashMap<PathBuf, Child>> {
        self.children.lock().unwrap_or_else(|e| e.into_inner())
    }
}

// depth: the kernel, the child and the directories

/// The program beside this executable, else the first on PATH.
pub fn find_program(name: &str) -> Option<PathBuf> {
    let beside = std::env::current_exe()
        .ok()
        .and_then(|exe| Some(exe.parent()?.join(name)))
        .filter(|p| p.is_file());
    beside.or_else(|| {
        std::env::var_os("PATH").and_then(|path| {
            std::env::split_paths(&path)
                .map(|d| d.join(name))
                .find(|p| p.is_file())
        })
    })
}

/// Whether /proc/mounts lists `path` as a mountpoint. The kernel writes
/// a space, tab, newline or backslash in a path as an octal escape.
pub fn mounted(path: &Path) -> bool {
    let Ok(table) = std::fs::read_to_string("/proc/mounts") else {
        return false;
    };
    let want = path.to_string_lossy();
    table
        .lines()
        .filter_map(|line| line.split(' ').nth(1))
        .any(|field| unescape_mount_field(field) == want)
}

fn unescape_mount_field(field: &str) -> String {
    let bytes = field.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'\\'
            && i + 3 < bytes.len()
            && bytes[i + 1..i + 4]
                .iter()
                .all(|b| (b'0'..=b'7').contains(b))
        {
            let n = (bytes[i + 1] - b'0') * 64 + (bytes[i + 2] - b'0') * 8 + (bytes[i + 3] - b'0');
            out.push(n);
            i += 4;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn failure(said: &str) -> MountErr {
    if said.contains(WRONG_PIN) {
        return MountErr::BadPin;
    }
    let last = said
        .lines()
        .rev()
        .find(|l| !l.trim().is_empty())
        .unwrap_or("mount failed");
    let last = last
        .strip_prefix(&format!("{FUSE_PROGRAM}: "))
        .unwrap_or(last);
    MountErr::Failed(last.trim().to_owned())
}

fn unmount_quiet(mountpoint: &Path) {
    if !mounted(mountpoint) {
        return;
    }
    let quiet = |args: &[&str]| {
        Command::new(UNMOUNT_PROGRAM)
            .args(args)
            .arg(mountpoint)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .is_ok_and(|s| s.success())
    };
    if !quiet(&["-u"]) {
        let _ = quiet(&["-uz"]);
    }
}

/// `path` as an empty directory: made if missing, refused when it holds
/// something (somebody else's directory is never taken over).
fn make_empty_dir(path: &Path) -> Result<(), MountErr> {
    match std::fs::read_dir(path) {
        Ok(mut entries) => {
            if entries.next().is_some() {
                return Err(MountErr::AlreadyMounted);
            }
            Ok(())
        }
        Err(_) => std::fs::create_dir_all(path)
            .map_err(|e| MountErr::Failed(format!("{}: {e}", path.display()))),
    }
}

fn set_mode(path: &Path, mode: u32) {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode));
    }
    #[cfg(not(unix))]
    let _ = (path, mode);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mount_fields_are_unescaped() {
        assert_eq!(unescape_mount_field("/mnt/a\\040b"), "/mnt/a b");
        assert_eq!(unescape_mount_field("/mnt/plain"), "/mnt/plain");
        assert_eq!(unescape_mount_field("/x\\134y"), "/x\\y");
    }

    #[test]
    fn a_wrong_pin_is_told_apart() {
        assert!(matches!(
            failure("aloelite-fuse: wrong PIN for volume Some(\"vault\")\n"),
            MountErr::BadPin
        ));
        match failure("noise\naloelite-fuse: no volume named \"x\" in this file\n") {
            MountErr::Failed(m) => assert_eq!(m, "no volume named \"x\" in this file"),
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn without_a_directory_mounts_are_off() {
        let s = Supervisor::new(None);
        assert_eq!(s.missing().as_deref(), Some(crate::app::MOUNTS_OFF));
        assert!(matches!(s.mount_drive("x"), Err(MountErr::Unavailable(_))));
    }
}
