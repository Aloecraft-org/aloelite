//! Who may use the drive manager: the Rust side of `manager/users.py`.
//!
//! Sign-in is off until the host configures an admin. Once it is on, every
//! signed-in user may use everything the host's policy lets them; what
//! this gives the rest of the server is a name for whoever is asking, and
//! whether they are an admin. Accounts and sessions live in
//! drive-manager.db, in the tables the Python drive manager uses, and a
//! password hash is the same `scrypt$...` string, so a host keeps its
//! users when it switches servers.
//!
//! Entry points:
//!   Users::new(admin, session_days, lockout)
//!   Users::enabled()
//!   Users::sign_in(db, name, password)     -> (cookie token, User)
//!   Users::check_basic(db, name, password) -> User (WebDAV's Basic pair)
//!   Users::user_for(db, token)             -> Option<User>
//!   Users::sign_out(db, token)
//!   Users::list / get / add / set_password / check_password / set_admin / remove
//!   hash_password(password) / verify_password(password, stored)
//!   normalise_username(name)
//!
//! Configurable values:
//!   COOKIE                              the session cookie's name
//!   PASSWORD_MIN                        a password's shortest length
//!   SCRYPT_LOG2_N, SCRYPT_R, SCRYPT_P   the cost of one password check
//!   FOREVER                             a lockout setting's "no end"
//!   SESSION_TOUCH_SECONDS               how often a session's expiry moves
//!   KEPT_FAILURES                       failure records kept before pruning
//!   BASIC_CACHE_SECONDS                 how long a correct WebDAV pair is remembered
//!   PAGE, BASIC                         the ways in, each with its own failure count
//!
//! Fan-out: UserError, one variant per answer a route gives, each with its
//! HTTP status (`status`).

use std::collections::HashMap;
use std::sync::Mutex;

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use rusqlite::{OptionalExtension, params};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::state::{State, now};

pub const COOKIE: &str = "aloe_u";
pub const PASSWORD_MIN: usize = 8;
pub const SCRYPT_LOG2_N: u8 = 15;
pub const SCRYPT_R: u32 = 8;
pub const SCRYPT_P: u32 = 1;
pub const FOREVER: i64 = -1;
pub const SESSION_TOUCH_SECONDS: f64 = 300.0;
pub const KEPT_FAILURES: usize = 4096;
pub const BASIC_CACHE_SECONDS: f64 = 300.0;
pub const PAGE: &str = "page";
pub const BASIC: &str = "basic";

const HASH_PREFIX: &str = "scrypt";
const USERNAME_RULE: &str = "a username is 1 to 64 characters: letters, digits, and . _ @ - (starting with a letter or digit)";

#[derive(Debug)]
pub enum UserError {
    Invalid(String),
    NoSuchUser(String),
    Exists(String),
    Refused(String),
    BadCredentials {
        paused: Option<String>,
    },
    /// None: the pause lasts until the server restarts or an admin sets a
    /// new password.
    Throttled(Option<i64>),
}

impl UserError {
    pub fn status(&self) -> u16 {
        match self {
            UserError::Invalid(_) => 400,
            UserError::NoSuchUser(_) => 404,
            UserError::Exists(_) | UserError::Refused(_) => 409,
            UserError::BadCredentials { .. } => 401,
            UserError::Throttled(_) => 429,
        }
    }
}

impl std::fmt::Display for UserError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            UserError::Invalid(m)
            | UserError::NoSuchUser(m)
            | UserError::Exists(m)
            | UserError::Refused(m) => f.write_str(m),
            UserError::BadCredentials { .. } => f.write_str("wrong username or password"),
            UserError::Throttled(None) => f.write_str(
                "too many failed sign-ins; sign-in is paused until the drive manager restarts \
                 or an admin sets a new password",
            ),
            UserError::Throttled(Some(s)) => {
                write!(f, "too many failed sign-ins; try again in {s} seconds")
            }
        }
    }
}

#[derive(Clone, Debug)]
pub struct User {
    pub name: String,
    pub admin: bool,
    pub builtin: bool,
    pub created_at: Option<f64>,
    pub created_by: Option<String>,
}

impl User {
    pub fn to_json(&self) -> Value {
        json!({
            "name": self.name,
            "admin": self.admin,
            "builtin": self.builtin,
            "created_at": self.created_at,
            "created_by": self.created_by,
        })
    }

    fn builtin(name: &str) -> User {
        User {
            name: name.to_owned(),
            admin: true,
            builtin: true,
            created_at: None,
            created_by: None,
        }
    }
}

/// A way in and a name: what one failure count is kept for.
type Slot = (&'static str, String);

pub struct Users {
    /// (name, password hash) of the config file's admin; None: sign-in off.
    admin: Option<(String, String)>,
    ttl: f64,
    /// (attempts, seconds) before and of a pause, read on every failure.
    lockout: Box<dyn Fn() -> (i64, i64) + Send + Sync>,
    /// (way in, name) -> (failures so far, paused until)
    failures: Mutex<HashMap<Slot, (i64, f64)>>,
    /// keyed hash of a correct Basic pair -> (user, remembered until)
    basic: Mutex<HashMap<[u8; 32], (String, f64)>>,
    basic_key: [u8; 32],
    /// What a sign-in for an unknown name is checked against, so it costs
    /// the same as one for a real name.
    decoy: String,
}

impl Users {
    pub fn new(
        admin: Option<(String, String)>,
        session_days: i64,
        lockout: Box<dyn Fn() -> (i64, i64) + Send + Sync>,
    ) -> Users {
        let decoy = if admin.is_some() {
            hash_password(&hex::encode(random_bytes::<16>()))
        } else {
            String::new()
        };
        Users {
            admin,
            ttl: session_days.max(1) as f64 * 86400.0,
            lockout,
            failures: Mutex::new(HashMap::new()),
            basic: Mutex::new(HashMap::new()),
            basic_key: random_bytes::<32>(),
            decoy,
        }
    }

    pub fn enabled(&self) -> bool {
        self.admin.is_some()
    }

    pub fn session_seconds(&self) -> i64 {
        self.ttl as i64
    }

    // -- sign-in -----------------------------------------------------------

    pub fn sign_in(
        &self,
        db: &State,
        name: &str,
        password: &str,
    ) -> Result<(String, User), UserError> {
        let key = normalise_username(name).unwrap_or_default();
        let at = now();
        let user = self.check(db, PAGE, &key, password, at)?;
        let token = URL_SAFE_NO_PAD.encode(random_bytes::<32>());
        let con = db.con();
        let _ = con.execute(
            "INSERT INTO session (token_hash, user, builtin, created_at, expires_at) \
             VALUES (?1, ?2, ?3, ?4, ?5)",
            params![
                token_hash(&token),
                user.name,
                user.builtin as i64,
                at,
                at + self.ttl
            ],
        );
        let _ = con.execute("DELETE FROM session WHERE expires_at < ?1", params![at]);
        Ok((token, user))
    }

    /// The user a WebDAV request's Basic pair names. A correct pair is
    /// remembered for BASIC_CACHE_SECONDS as a keyed hash, so a listing is
    /// not one scrypt per request; failures count apart from the page's.
    pub fn check_basic(&self, db: &State, name: &str, password: &str) -> Result<User, UserError> {
        let key = normalise_username(name).unwrap_or_default();
        let at = now();
        let mut h = Sha256::new();
        h.update(self.basic_key);
        h.update(key.as_bytes());
        h.update([0u8]);
        h.update(password.as_bytes());
        let digest: [u8; 32] = h.finalize().into();
        let hit = self.basic_cache().get(&digest).cloned();
        if let Some((name, until)) = hit
            && until > at
            && let (Some(user), _) = self.credentials(db, &name)
        {
            return Ok(user);
        }
        let user = self.check(db, BASIC, &key, password, at)?;
        let mut cache = self.basic_cache();
        if cache.len() > KEPT_FAILURES {
            cache.retain(|_, v| v.1 > at);
        }
        cache.insert(digest, (user.name.clone(), at + BASIC_CACHE_SECONDS));
        Ok(user)
    }

    /// End every pause and every remembered WebDAV pair of one user.
    fn forget(&self, name: &str) {
        self.failures().retain(|k, _| k.1 != name);
        self.basic_cache().retain(|_, v| v.0 != name);
    }

    fn basic_cache(&self) -> std::sync::MutexGuard<'_, HashMap<[u8; 32], (String, f64)>> {
        self.basic.lock().unwrap_or_else(|p| p.into_inner())
    }

    fn check(
        &self,
        db: &State,
        way: &'static str,
        key: &str,
        password: &str,
        at: f64,
    ) -> Result<User, UserError> {
        let slot = (way, key.to_owned());
        let until = self.failures().get(&slot).map_or(0.0, |f| f.1);
        if until > at {
            return Err(UserError::Throttled(
                (until != f64::INFINITY).then(|| (until - at) as i64 + 1),
            ));
        }
        let (user, stored) = self.credentials(db, key);
        let ok = verify_password(password, &stored);
        match user {
            Some(user) if ok => {
                self.failures().remove(&slot);
                Ok(user)
            }
            user => {
                let (attempts, seconds) = (self.lockout)();
                let mut failures = self.failures();
                if failures.len() > KEPT_FAILURES {
                    failures.retain(|_, v| v.1 > at);
                }
                let count = failures.get(&slot).map_or(0, |f| f.0) + 1;
                let paused = attempts != FOREVER && count >= attempts && seconds != 0;
                let until = match (paused, seconds) {
                    (false, _) => 0.0,
                    (true, FOREVER) => f64::INFINITY,
                    (true, s) => at + s as f64,
                };
                failures.insert(slot, (if paused { 0 } else { count }, until));
                Err(UserError::BadCredentials {
                    paused: user.filter(|_| paused).map(|u| u.name),
                })
            }
        }
    }

    fn credentials(&self, db: &State, key: &str) -> (Option<User>, String) {
        if let Some((name, hash)) = &self.admin
            && key == name
        {
            return (Some(User::builtin(name)), hash.clone());
        }
        if key.is_empty() {
            return (None, self.decoy.clone());
        }
        match self.stored_row(db, key) {
            Some((user, hash)) => (Some(user), hash),
            None => (None, self.decoy.clone()),
        }
    }

    fn stored_row(&self, db: &State, key: &str) -> Option<(User, String)> {
        db.con()
            .query_row(
                "SELECT name, admin, created_at, created_by, password_hash FROM user WHERE name = ?1",
                params![key],
                |r| {
                    Ok((
                        User {
                            name: r.get(0)?,
                            admin: r.get::<_, i64>(1)? != 0,
                            builtin: false,
                            created_at: r.get(2)?,
                            created_by: r.get(3)?,
                        },
                        r.get::<_, String>(4)?,
                    ))
                },
            )
            .optional()
            .ok()
            .flatten()
    }

    pub fn user_for(&self, db: &State, token: Option<&str>) -> Option<User> {
        let token = token.filter(|t| !t.is_empty())?;
        if !self.enabled() {
            return None;
        }
        let key = token_hash(token);
        let row: (String, i64, f64) = db
            .con()
            .query_row(
                "SELECT user, builtin, expires_at FROM session WHERE token_hash = ?1",
                params![key],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .optional()
            .ok()
            .flatten()?;
        let at = now();
        if row.2 < at {
            return None;
        }
        let user = if row.1 != 0 {
            match &self.admin {
                Some((name, _)) if *name == row.0 => User::builtin(name),
                _ => return None, // the config's admin was renamed or removed
            }
        } else {
            self.stored_row(db, &row.0)?.0
        };
        if row.2 - at < self.ttl - SESSION_TOUCH_SECONDS {
            let _ = db.con().execute(
                "UPDATE session SET expires_at = ?1 WHERE token_hash = ?2",
                params![at + self.ttl, key],
            );
        }
        Some(user)
    }

    pub fn sign_out(&self, db: &State, token: Option<&str>) {
        if let Some(t) = token.filter(|t| !t.is_empty()) {
            let _ = db.con().execute(
                "DELETE FROM session WHERE token_hash = ?1",
                params![token_hash(t)],
            );
        }
    }

    // -- accounts ----------------------------------------------------------

    pub fn list(&self, db: &State) -> Vec<User> {
        let mut out: Vec<User> = self.admin.iter().map(|(n, _)| User::builtin(n)).collect();
        let con = db.con();
        let Ok(mut stmt) =
            con.prepare("SELECT name, admin, created_at, created_by FROM user ORDER BY name")
        else {
            return out;
        };
        let rows = stmt.query_map([], |r| {
            Ok(User {
                name: r.get(0)?,
                admin: r.get::<_, i64>(1)? != 0,
                builtin: false,
                created_at: r.get(2)?,
                created_by: r.get(3)?,
            })
        });
        if let Ok(rows) = rows {
            out.extend(rows.filter_map(Result::ok));
        }
        out
    }

    pub fn get(&self, db: &State, name: &str) -> Result<User, UserError> {
        let key = normalise_username(name)?;
        if let Some((admin, _)) = &self.admin
            && key == *admin
        {
            return Ok(User::builtin(admin));
        }
        self.stored_row(db, &key)
            .map(|r| r.0)
            .ok_or_else(|| UserError::NoSuchUser(format!("no user named {key}")))
    }

    pub fn add(
        &self,
        db: &State,
        name: &str,
        password: Option<&str>,
        admin: bool,
        by: Option<&str>,
    ) -> Result<User, UserError> {
        let key = normalise_username(name)?;
        let secret = check_password(password)?;
        if self.admin.as_ref().is_some_and(|(n, _)| *n == key) {
            return Err(UserError::Exists(format!(
                "{key} is the admin from the config file"
            )));
        }
        if self.stored_row(db, &key).is_some() {
            return Err(UserError::Exists(format!(
                "a user named {key} already exists"
            )));
        }
        let hash = hash_password(secret);
        let _ = db.con().execute(
            "INSERT INTO user (name, password_hash, admin, created_at, created_by) \
             VALUES (?1, ?2, ?3, ?4, ?5)",
            params![key, hash, admin as i64, now(), by],
        );
        self.get(db, &key)
    }

    fn stored(&self, db: &State, name: &str) -> Result<User, UserError> {
        let user = self.get(db, name)?;
        if user.builtin {
            return Err(UserError::Refused(format!(
                "{} is set in the config file; change it there",
                user.name
            )));
        }
        Ok(user)
    }

    pub fn set_password(
        &self,
        db: &State,
        name: &str,
        password: Option<&str>,
    ) -> Result<User, UserError> {
        let user = self.stored(db, name)?;
        let hash = hash_password(check_password(password)?);
        let con = db.con();
        let _ = con.execute(
            "UPDATE user SET password_hash = ?1 WHERE name = ?2",
            params![hash, user.name],
        );
        // a changed password ends every sign-in made with the old one, and
        // any pause on the name: an admin setting one is how a pause ends
        let _ = con.execute(
            "DELETE FROM session WHERE user = ?1 AND builtin = 0",
            params![user.name],
        );
        drop(con);
        self.forget(&user.name);
        Ok(user)
    }

    pub fn check_password(&self, db: &State, name: &str, password: Option<&str>) -> bool {
        let Ok(key) = normalise_username(name) else {
            return false;
        };
        let (user, stored) = self.credentials(db, &key);
        let ok = verify_password(password.unwrap_or(""), &stored);
        user.is_some() && ok
    }

    pub fn set_admin(&self, db: &State, name: &str, admin: bool) -> Result<User, UserError> {
        let user = self.stored(db, name)?;
        let _ = db.con().execute(
            "UPDATE user SET admin = ?1 WHERE name = ?2",
            params![admin as i64, user.name],
        );
        self.get(db, &user.name)
    }

    pub fn remove(&self, db: &State, name: &str) -> Result<User, UserError> {
        let user = self.stored(db, name)?;
        let con = db.con();
        let _ = con.execute(
            "DELETE FROM session WHERE user = ?1 AND builtin = 0",
            params![user.name],
        );
        let _ = con.execute("DELETE FROM user WHERE name = ?1", params![user.name]);
        drop(con);
        self.forget(&user.name);
        Ok(user)
    }

    fn failures(&self) -> std::sync::MutexGuard<'_, HashMap<Slot, (i64, f64)>> {
        self.failures.lock().unwrap_or_else(|p| p.into_inner())
    }
}

// depth: names and password hashes

pub fn normalise_username(name: &str) -> Result<String, UserError> {
    let text = name.trim().to_lowercase();
    let mut chars = text.chars();
    let ok = text.len() <= 64
        && chars
            .next()
            .is_some_and(|c| c.is_ascii_lowercase() || c.is_ascii_digit())
        && chars.all(|c| {
            c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, '.' | '_' | '@' | '-')
        });
    if ok {
        Ok(text)
    } else {
        Err(UserError::Invalid(USERNAME_RULE.into()))
    }
}

fn check_password(password: Option<&str>) -> Result<&str, UserError> {
    match password {
        Some(p) if p.chars().count() >= PASSWORD_MIN => Ok(p),
        _ => Err(UserError::Invalid(format!(
            "a password is at least {PASSWORD_MIN} characters"
        ))),
    }
}

fn scrypt_raw(password: &str, salt: &[u8], log2_n: u8, r: u32, p: u32) -> Option<[u8; 32]> {
    let params = scrypt::Params::new(log2_n, r, p).ok()?;
    let mut out = [0u8; 32];
    scrypt::scrypt(password.as_bytes(), salt, &params, &mut out).ok()?;
    Some(out)
}

/// `scrypt$<log2 n>$<r>$<p>$<salt>$<hash>`: the cost travels with the
/// hash, so raising it later leaves stored hashes checkable.
pub fn hash_password(password: &str) -> String {
    let salt = random_bytes::<16>();
    let digest = scrypt_raw(password, &salt, SCRYPT_LOG2_N, SCRYPT_R, SCRYPT_P)
        .expect("the built-in scrypt cost is valid");
    format!(
        "{HASH_PREFIX}${SCRYPT_LOG2_N}${SCRYPT_R}${SCRYPT_P}${}${}",
        URL_SAFE_NO_PAD.encode(salt),
        URL_SAFE_NO_PAD.encode(digest)
    )
}

pub fn verify_password(password: &str, stored: &str) -> bool {
    let parts: Vec<&str> = stored.split('$').collect();
    let [prefix, log2_n, r, p, salt, digest] = parts.as_slice() else {
        return false;
    };
    if *prefix != HASH_PREFIX {
        return false;
    }
    let (Ok(log2_n), Ok(r), Ok(p)) = (log2_n.parse::<u8>(), r.parse::<u32>(), p.parse::<u32>())
    else {
        return false;
    };
    let (Some(salt), Some(want)) = (unb64(salt), unb64(digest)) else {
        return false;
    };
    // the reference refuses a cost above 128 MiB of memory (maxmem)
    if (1u128 << log2_n) * 128 * r as u128 > 128 * 1024 * 1024 {
        return false;
    }
    let Some(got) = scrypt_raw(password, &salt, log2_n, r, p) else {
        return false;
    };
    want.len() == got.len()
        && want
            .iter()
            .zip(got.iter())
            .fold(0u8, |a, (x, y)| a | (x ^ y))
            == 0
}

fn unb64(text: &str) -> Option<Vec<u8>> {
    URL_SAFE_NO_PAD.decode(text.trim_end_matches('=')).ok()
}

fn token_hash(token: &str) -> String {
    hex::encode(Sha256::digest(token.as_bytes()))
}

fn random_bytes<const N: usize>() -> [u8; N] {
    let mut out = [0u8; N];
    getrandom::getrandom(&mut out).expect("the system's random source");
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_are_normalised_and_checked() {
        assert_eq!(normalise_username(" Ann ").unwrap(), "ann");
        assert!(normalise_username("-x").is_err());
        assert!(normalise_username("").is_err());
        assert!(normalise_username(&"a".repeat(65)).is_err());
        assert_eq!(normalise_username("a.b_c@d-e").unwrap(), "a.b_c@d-e");
    }

    #[test]
    fn a_hash_checks_its_own_password_only() {
        let stored = hash_password("a fine password");
        assert!(stored.starts_with("scrypt$15$8$1$"));
        assert!(verify_password("a fine password", &stored));
        assert!(!verify_password("another password", &stored));
        assert!(!verify_password("x", "plain"));
    }
}
