//! WebDAV class 2 locks and the `If:` header: the port of
//! `manager/davlock.py`.
//!
//! Every WebDAV client of a volume shares one engine mount, and the
//! engine's lock check leaves out the caller's own mount, so engine locks
//! alone keep no WebDAV client from another. These locks do that, and
//! hold what the protocol needs that the engine has no column for: the
//! token, the <owner> to echo back, Depth 0 or infinity, the timeout. The
//! engine lock dav.rs takes beside one keeps the other frontends out.
//! Locks live in memory and end with the process (RFC 4918 6.2).
//!
//! Entry points:
//!   Locks::{find, covered_by_subtree, get, acquire, release, refresh}
//!   submitted_tokens(if_header)   every state token an If: header names
//!
//! Configurable values:
//!   DEFAULT_TIMEOUT   seconds a lock lasts when the client names none
//!   MAX_TIMEOUT       the longest a lock lasts ("Infinite" is this)
//!
//! Fan-out: none.

use std::collections::{HashMap, HashSet};
use std::sync::{Mutex, MutexGuard};
use std::time::{Duration, Instant};

pub const DEFAULT_TIMEOUT: u64 = 600;
pub const MAX_TIMEOUT: u64 = 3600;

#[derive(Clone, Debug)]
pub struct DavLock {
    pub token: String,
    pub volume: String,
    pub path: String,
    /// "0" or "infinity"
    pub depth: &'static str,
    /// the <owner> children, as XML, echoed back in lockdiscovery
    pub owner_xml: String,
    pub timeout: u64,
    expires_at: Instant,
    pub engine_lock: Option<String>,
}

impl DavLock {
    fn expired(&self, now: Instant) -> bool {
        now >= self.expires_at
    }

    /// Whether this lock governs `path`: its own resource, and with Depth
    /// infinity everything below it.
    pub fn covers(&self, path: &str) -> bool {
        self.path == path || (self.depth == "infinity" && is_descendant(path, &self.path))
    }
}

#[derive(Default)]
pub struct Locks {
    by_token: Mutex<HashMap<String, DavLock>>,
}

/// Something already governs the resource: the path of its lock.
pub struct Conflict(pub String);

impl Locks {
    /// The table with expired locks dropped: they matter only when asked.
    fn live(&self) -> MutexGuard<'_, HashMap<String, DavLock>> {
        let mut map = self.by_token.lock().unwrap_or_else(|p| p.into_inner());
        let now = Instant::now();
        map.retain(|_, lk| !lk.expired(now));
        map
    }

    /// The lock governing `path`, taken on it or inherited from above.
    pub fn find(&self, volume: &str, path: &str) -> Option<DavLock> {
        self.live()
            .values()
            .find(|lk| lk.volume == volume && lk.covers(path))
            .cloned()
    }

    /// Every lock at or below `path`: what a recursive change would undo.
    pub fn covered_by_subtree(&self, volume: &str, path: &str) -> Vec<DavLock> {
        self.live()
            .values()
            .filter(|lk| lk.volume == volume && (lk.path == path || is_descendant(&lk.path, path)))
            .cloned()
            .collect()
    }

    pub fn get(&self, token: &str) -> Option<DavLock> {
        self.live().get(token).cloned()
    }

    /// Take a lock, refused when something governs the path already, or
    /// (Depth infinity) when anything below it is locked.
    pub fn acquire(
        &self,
        volume: &str,
        path: &str,
        depth: &'static str,
        owner_xml: String,
        timeout: Option<u64>,
    ) -> Result<DavLock, Conflict> {
        let seconds = timeout.map_or(DEFAULT_TIMEOUT, |t| t.clamp(1, MAX_TIMEOUT));
        let mut map = self.live();
        for lk in map.values().filter(|lk| lk.volume == volume) {
            if lk.covers(path) || (depth == "infinity" && is_descendant(&lk.path, path)) {
                return Err(Conflict(lk.path.clone()));
            }
        }
        let lock = DavLock {
            token: format!("opaquelocktoken:{}", uuid4()),
            volume: volume.to_owned(),
            path: path.to_owned(),
            depth,
            owner_xml,
            timeout: seconds,
            expires_at: Instant::now() + Duration::from_secs(seconds),
            engine_lock: None,
        };
        map.insert(lock.token.clone(), lock.clone());
        Ok(lock)
    }

    /// Note the engine lock taken beside a lock.
    pub fn set_engine_lock(&self, token: &str, engine: String) {
        if let Some(lk) = self.live().get_mut(token) {
            lk.engine_lock = Some(engine);
        }
    }

    /// Start a lock's timeout again, with a new length when one is named.
    pub fn refresh(&self, token: &str, timeout: Option<u64>) -> Option<DavLock> {
        let mut map = self.live();
        let lk = map.get_mut(token)?;
        if let Some(t) = timeout {
            lk.timeout = t.clamp(1, MAX_TIMEOUT);
        }
        lk.expires_at = Instant::now() + Duration::from_secs(lk.timeout);
        Some(lk.clone())
    }

    pub fn release(&self, token: &str) -> Option<DavLock> {
        self.live().remove(token)
    }
}

/// Every state token an If: header names, negated or not: holding a lock
/// is showing its token, whatever the rest of the list says.
pub fn submitted_tokens(raw: &str) -> HashSet<String> {
    let mut out = HashSet::new();
    // tokens sit in <...> inside a (...) list; a <...> outside one tags a
    // resource and is not a token
    let mut depth = 0;
    let mut rest = raw;
    while let Some(c) = rest.chars().next() {
        match c {
            '(' => depth += 1,
            ')' => depth = (depth - 1).max(0),
            '<' => {
                if let Some(end) = rest.find('>') {
                    if depth > 0 {
                        out.insert(rest[1..end].to_owned());
                    }
                    rest = &rest[end + 1..];
                    continue;
                }
            }
            _ => {}
        }
        rest = &rest[c.len_utf8()..];
    }
    out
}

fn is_descendant(candidate: &str, ancestor: &str) -> bool {
    let prefix = if ancestor.ends_with('/') {
        ancestor.to_owned()
    } else {
        format!("{ancestor}/")
    };
    candidate != ancestor && candidate.starts_with(&prefix)
}

fn uuid4() -> String {
    let mut b = [0u8; 16];
    getrandom::getrandom(&mut b).expect("the system's random source");
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    let h = hex::encode(b);
    format!(
        "{}-{}-{}-{}-{}",
        &h[..8],
        &h[8..12],
        &h[12..16],
        &h[16..20],
        &h[20..]
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tokens_are_read_from_lists_only() {
        let got = submitted_tokens("</dav/v/a> (<opaquelocktoken:1> [\"e\"]) (Not <t2>)");
        assert_eq!(
            got,
            HashSet::from(["opaquelocktoken:1".to_owned(), "t2".to_owned()])
        );
        assert!(submitted_tokens("").is_empty());
    }

    #[test]
    fn conflicts_run_both_ways() {
        let locks = Locks::default();
        locks
            .acquire("v", "/d/f", "0", String::new(), None)
            .ok()
            .unwrap();
        assert!(
            locks
                .acquire("v", "/d", "infinity", String::new(), None)
                .is_err()
        );
        assert!(locks.acquire("v", "/d", "0", String::new(), None).is_ok());
        locks
            .acquire("v", "/e", "infinity", String::new(), None)
            .ok()
            .unwrap();
        assert!(
            locks
                .acquire("v", "/e/x", "0", String::new(), None)
                .is_err()
        );
        assert!(locks.acquire("w", "/e/x", "0", String::new(), None).is_ok());
    }
}
