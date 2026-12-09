//! `FsError` → errno, the table `aloelite/fuse.py` keeps as `_ERRNO`, with
//! the same default: anything unlisted is `EIO`, never a silent success.
//!
//! `EIO` is the one errno that names no cause, so every answer of it leaves
//! a line on stderr saying which operation, on what, and the engine error
//! behind it (issue #87).

use std::ffi::OsStr;

use aloelite_core::FsError;

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// The errno a caller sees for an engine error.
pub fn errno(e: &FsError) -> i32 {
    use FsError::*;
    match e {
        NotFound { .. } => libc::ENOENT,
        NotAContainer { .. } => libc::ENOTDIR,
        NotAnEntry { .. } => libc::EISDIR,
        NotEmpty { .. } => libc::ENOTEMPTY,
        AlreadyExists { .. } | ContainerExists { .. } => libc::EEXIST,
        Nameless => libc::EINVAL,
        LockHeld { .. } => libc::EAGAIN,
        ReadOnly => libc::EROFS,
        MountConflict { .. } => libc::EBUSY,
        WouldCycle { .. } => libc::EINVAL,
        VolumeMismatch => libc::EXDEV,
        Unsupported { .. } => libc::ENOTSUP,
        // Encryption errors cannot occur at FUSE op time (the volume is
        // already mounted); mapped so nothing is ever swallowed.
        BadKey | EncryptionRequired { .. } => libc::EACCES,
        MountInvalid { .. }
        | MountPointArchived { .. }
        | LockInvalid { .. }
        | Corrupt { .. }
        | Sqlite(_)
        | Store { .. }
        | Internal(_)
        | Usage(_) => libc::EIO,
    }
}

/// The errno for `e` as the answer to `op` on inode `ino` (and `name` under
/// it, for the operations that take one). An `EIO` is written to stderr
/// first; no other errno is.
pub fn report(op: &str, ino: u64, name: Option<&OsStr>, e: &FsError) -> i32 {
    let code = errno(e);
    if let Some(line) = eio_line(code, op, ino, name, e) {
        eprintln!("{line}");
    }
    code
}

/// The stderr line of one `EIO`, or `None` for any other errno.
pub fn eio_line(
    code: i32,
    op: &str,
    ino: u64,
    name: Option<&OsStr>,
    e: &FsError,
) -> Option<String> {
    if code != libc::EIO {
        return None;
    }
    let name = name.map_or(String::new(), |n| format!(" name={n:?}"));
    let kind = e.code().unwrap_or(match e {
        FsError::Sqlite(_) => "sqlite",
        FsError::Store { backend, .. } => backend,
        FsError::Usage(_) => "usage",
        _ => "internal",
    });
    Some(format!(
        "aloelite-fuse: EIO {op} ino={ino}{name}: {kind}: {e}"
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_eio_says_what_was_behind_it() {
        let e = FsError::corrupt("node=abc has no version");
        let line = eio_line(errno(&e), "mkdir", 7, Some(OsStr::new("state")), &e).unwrap();
        assert_eq!(
            line,
            format!("aloelite-fuse: EIO mkdir ino=7 name=\"state\": corrupt: {e}")
        );
        let e = FsError::Internal("the inode map lost 9".to_owned());
        let line = eio_line(errno(&e), "getattr", 9, None, &e).unwrap();
        assert_eq!(
            line,
            format!("aloelite-fuse: EIO getattr ino=9: internal: {e}")
        );
    }

    #[test]
    fn no_other_errno_is_logged() {
        let e = FsError::not_found("node=abc");
        assert_eq!(eio_line(errno(&e), "lookup", 1, None, &e), None);
    }
}
