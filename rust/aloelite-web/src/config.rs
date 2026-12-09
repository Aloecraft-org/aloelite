//! What the host allows, read once when the drive manager starts.
//!
//! The port of `manager/config.py`: the same settings, the same file
//! (`drive-manager.yaml`, dotted names as nested keys), the same environment
//! variables, the same rules across settings, and the same words when a
//! setting cannot be honoured.
//!
//! Entry points:
//!   load(path, env)          read the file, apply the environment
//!   Config::int / str / on   a setting's value, or its default
//!   Config::admin()          the configured admin's (name, hash), or None
//!   check(&config)           the rules that span settings
//!   watch(raw), duration(raw)  replication.watch as (bucket, seconds) pairs,
//!                            and one of its durations
//!   chunk_size_range(&cfg)   (smallest, largest, default) chunk size
//!   size(raw), human_size(n) a byte count as the file spells it, and as a
//!                            person reads it
//!
//! Configurable values:
//!   CONFIG_ENV, CONFIG_NAME  how the file is found
//!   WHO                      the answers to "who may do this"
//!   SIZE_SUFFIXES            the suffixes a size may carry
//!   MIN_DRIVE_SIZE           the smallest limit on a drive's size
//!   DEFAULT_CHUNK_SIZE       a new volume's chunk size, unless chosen
//!   CHUNK_SIZE_CEILING       the largest chunk size any host may allow
//!   THROTTLE_AFTER, THROTTLE_SECONDS, FOREVER   sign-in pause defaults
//!   DURATION_SUFFIXES        the suffixes a duration may carry
//!   HEALTH_CACHE_SECONDS, DISK_FREE_MIN, TLS_DAYS   the probes' defaults
//!   SETTINGS                 every setting: name, kind, default, variable
//!
//! Fan-out: SETTINGS. A new setting is one line there.

use std::collections::BTreeMap;
use std::path::Path;

pub const CONFIG_ENV: &str = "ALOELITE_CONFIG";
pub const CONFIG_NAME: &str = "drive-manager.yaml";
pub const WHO: &[&str] = &["everyone", "admins", "nobody"];
pub const SIZE_SUFFIXES: &[(&str, i64)] = &[
    ("", 1),
    ("K", 1 << 10),
    ("M", 1 << 20),
    ("G", 1 << 30),
    ("T", 1 << 40),
];
pub const MIN_DRIVE_SIZE: i64 = 1 << 20;
pub const DEFAULT_CHUNK_SIZE: i64 = 1 << 20;
pub const CHUNK_SIZE_CEILING: i64 = 1 << 29;
pub const THROTTLE_AFTER: i64 = 5;
pub const THROTTLE_SECONDS: i64 = 60;
pub const FOREVER: i64 = -1;
pub const DURATION_SUFFIXES: &[(&str, i64)] =
    &[("", 1), ("s", 1), ("m", 60), ("h", 3600), ("d", 86400)];
pub const HEALTH_CACHE_SECONDS: i64 = 10;
pub const DISK_FREE_MIN: i64 = 10;
pub const TLS_DAYS: i64 = 14;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Kind {
    Str,
    Int,
    Size,
    Who,
    Bool,
}

pub struct Setting {
    pub name: &'static str,
    pub kind: Kind,
    pub default: Fallback,
    pub env: &'static str,
}

#[derive(Clone, Copy)]
pub enum Fallback {
    None,
    Int(i64),
    Str(&'static str),
}

pub const SETTINGS: &[Setting] = &[
    s(
        "admin.username",
        Kind::Str,
        Fallback::None,
        "ALOELITE_ADMIN_USER",
    ),
    s(
        "admin.password_hash",
        Kind::Str,
        Fallback::None,
        "ALOELITE_ADMIN_PASSWORD_HASH",
    ),
    s(
        "admin.password_file",
        Kind::Str,
        Fallback::None,
        "ALOELITE_ADMIN_PASSWORD_FILE",
    ),
    s(
        "admin.password",
        Kind::Str,
        Fallback::None,
        "ALOELITE_ADMIN_PASSWORD",
    ),
    s(
        "session.days",
        Kind::Int,
        Fallback::Int(7),
        "ALOELITE_SESSION_DAYS",
    ),
    s(
        "signin.lockout_attempts",
        Kind::Int,
        Fallback::Int(THROTTLE_AFTER),
        "ALOELITE_SIGNIN_LOCKOUT_ATTEMPTS",
    ),
    s(
        "signin.lockout_seconds",
        Kind::Int,
        Fallback::Int(THROTTLE_SECONDS),
        "ALOELITE_SIGNIN_LOCKOUT_SECONDS",
    ),
    s(
        "events.keep",
        Kind::Int,
        Fallback::Int(100_000),
        "ALOELITE_EVENTS_KEEP",
    ),
    s(
        "policy.create_drive",
        Kind::Who,
        Fallback::Str("everyone"),
        "ALOELITE_POLICY_CREATE_DRIVE",
    ),
    s(
        "policy.import_drive",
        Kind::Who,
        Fallback::Str("everyone"),
        "ALOELITE_POLICY_IMPORT_DRIVE",
    ),
    s(
        "policy.download_drive",
        Kind::Who,
        Fallback::Str("everyone"),
        "ALOELITE_POLICY_DOWNLOAD_DRIVE",
    ),
    s(
        "policy.max_upload_size",
        Kind::Size,
        Fallback::Int(0),
        "ALOELITE_POLICY_MAX_UPLOAD_SIZE",
    ),
    s(
        "policy.max_drive_size",
        Kind::Size,
        Fallback::Int(0),
        "ALOELITE_POLICY_MAX_DRIVE_SIZE",
    ),
    s(
        "policy.volume_settings",
        Kind::Who,
        Fallback::Str("everyone"),
        "ALOELITE_POLICY_VOLUME_SETTINGS",
    ),
    s(
        "policy.webdav",
        Kind::Who,
        Fallback::Str("everyone"),
        "ALOELITE_POLICY_WEBDAV",
    ),
    s(
        "policy.chunk_size_min",
        Kind::Size,
        Fallback::Int(4 << 10),
        "ALOELITE_POLICY_CHUNK_SIZE_MIN",
    ),
    s(
        "policy.chunk_size_max",
        Kind::Size,
        Fallback::Int(16 << 20),
        "ALOELITE_POLICY_CHUNK_SIZE_MAX",
    ),
    s(
        "health.cache_seconds",
        Kind::Int,
        Fallback::Int(HEALTH_CACHE_SECONDS),
        "ALOELITE_HEALTH_CACHE_SECONDS",
    ),
    s(
        "health.disk_free_min",
        Kind::Int,
        Fallback::Int(DISK_FREE_MIN),
        "ALOELITE_HEALTH_DISK_FREE_MIN",
    ),
    s(
        "health.tls_days",
        Kind::Int,
        Fallback::Int(TLS_DAYS),
        "ALOELITE_HEALTH_TLS_DAYS",
    ),
    s(
        "health.token",
        Kind::Str,
        Fallback::None,
        "ALOELITE_HEALTH_TOKEN",
    ),
    s(
        "metrics.enabled",
        Kind::Bool,
        Fallback::Int(0),
        "ALOELITE_METRICS",
    ),
    s(
        "metrics.per_volume",
        Kind::Bool,
        Fallback::Int(0),
        "ALOELITE_METRICS_PER_VOLUME",
    ),
    s(
        "replication.watch",
        Kind::Str,
        Fallback::None,
        "ALOELITE_REPLICATION_WATCH",
    ),
    s(
        "replication.litestream_metrics",
        Kind::Str,
        Fallback::None,
        "ALOELITE_REPLICATION_LITESTREAM_METRICS",
    ),
];

const fn s(name: &'static str, kind: Kind, default: Fallback, env: &'static str) -> Setting {
    Setting {
        name,
        kind,
        default,
        env,
    }
}

// ---------------------------------------------------------------------------
// depth: values, the file, the rules
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, PartialEq)]
pub enum Value {
    Int(i64),
    Str(String),
}

/// A setting that cannot be honoured. Refusing to start beats running with
/// a security setting half-read.
#[derive(Debug)]
pub struct ConfigError(pub String);

impl std::fmt::Display for ConfigError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

#[derive(Default, Clone)]
pub struct Config {
    values: BTreeMap<&'static str, Value>,
    /// The file read, or "" when there was none.
    pub source: String,
}

fn setting(name: &str) -> &'static Setting {
    SETTINGS
        .iter()
        .find(|s| s.name == name)
        .unwrap_or_else(|| panic!("undeclared setting {name}"))
}

impl Config {
    pub fn int(&self, name: &str) -> i64 {
        match self.values.get(setting(name).name) {
            Some(Value::Int(v)) => *v,
            _ => match setting(name).default {
                Fallback::Int(v) => v,
                _ => 0,
            },
        }
    }

    pub fn str(&self, name: &str) -> Option<String> {
        match self.values.get(setting(name).name) {
            Some(Value::Str(v)) => Some(v.clone()),
            _ => match setting(name).default {
                Fallback::Str(v) => Some(v.to_owned()),
                _ => None,
            },
        }
    }

    /// A yes/no setting.
    pub fn on(&self, name: &str) -> bool {
        self.int(name) != 0
    }

    /// (username, password hash) of the built-in admin, or None when no
    /// admin is configured, which leaves sign-in off. A password given in
    /// the clear or in a file is hashed by `hash`.
    pub fn admin(
        &self,
        hash: impl Fn(&str) -> String,
    ) -> Result<Option<(String, String)>, ConfigError> {
        let set = |n: &str| self.str(n).filter(|v| !v.is_empty());
        let Some(name) = set("admin.username") else {
            if set("admin.password_hash").is_some()
                || set("admin.password_file").is_some()
                || set("admin.password").is_some()
            {
                return Err(ConfigError(
                    "an admin password is set without admin.username".into(),
                ));
            }
            return Ok(None);
        };
        let name = name.trim().to_lowercase();
        if let Some(h) = set("admin.password_hash") {
            return Ok(Some((name, h)));
        }
        if let Some(path) = set("admin.password_file") {
            let secret = std::fs::read_to_string(&path).map_err(|e| {
                ConfigError(format!("admin.password_file: cannot read {path}: {e}"))
            })?;
            let secret = secret.trim_matches(['\r', '\n']);
            if secret.is_empty() {
                return Err(ConfigError(format!("admin.password_file: {path} is empty")));
            }
            return Ok(Some((name, hash(secret))));
        }
        if let Some(p) = set("admin.password") {
            return Ok(Some((name, hash(&p))));
        }
        Err(ConfigError(
            "admin.username is set without a password: give admin.password_hash, \
             admin.password_file or admin.password"
                .into(),
        ))
    }
}

/// A byte count as the file spells it: `1048576`, `64K`, `2G`.
pub fn size(raw: &str) -> Option<i64> {
    let text = raw.trim();
    let split = text
        .find(|c: char| !c.is_ascii_digit())
        .unwrap_or(text.len());
    let (digits, suffix) = text.split_at(split);
    if digits.is_empty() {
        return None;
    }
    let unit = SIZE_SUFFIXES
        .iter()
        .find(|(s, _)| s.eq_ignore_ascii_case(suffix))?
        .1;
    digits.parse::<i64>().ok()?.checked_mul(unit)
}

/// `2 GiB` for 2147483648: a limit as an error message says it. Python's
/// `f"{n / unit:.3g}"`, for the values a limit takes.
pub fn human_size(n: i64) -> String {
    for (suffix, unit) in SIZE_SUFFIXES.iter().rev() {
        if !suffix.is_empty() && n >= *unit {
            return format!("{} {suffix}iB", g3(n as f64 / *unit as f64));
        }
    }
    format!("{n} bytes")
}

/// `%.3g`: three significant digits, no trailing zeros.
fn g3(x: f64) -> String {
    if x >= 1000.0 {
        let exp = x.log10().floor() as i32;
        let mant = x / 10f64.powi(exp);
        let m = trim(format!("{mant:.2}"));
        return format!("{m}e+{exp:02}");
    }
    let decimals = if x >= 100.0 {
        0
    } else if x >= 10.0 {
        1
    } else {
        2
    };
    trim(format!("{x:.decimals$}"))
}

fn trim(s: String) -> String {
    if s.contains('.') {
        s.trim_end_matches('0').trim_end_matches('.').to_owned()
    } else {
        s
    }
}

pub fn default_path(root: &Path) -> std::path::PathBuf {
    root.join(CONFIG_NAME)
}

fn flatten(
    node: &serde_norway::Value,
    prefix: &str,
    out: &mut Vec<(String, serde_norway::Value)>,
) -> Result<(), ConfigError> {
    let serde_norway::Value::Mapping(map) = node else {
        let what = if prefix.is_empty() {
            "the file"
        } else {
            prefix
        };
        return Err(ConfigError(format!("{what} must be a mapping")));
    };
    for (k, v) in map {
        let key = match k {
            serde_norway::Value::String(s) => s.clone(),
            other => yaml_text(other),
        };
        let name = if prefix.is_empty() {
            key
        } else {
            format!("{prefix}.{key}")
        };
        if matches!(v, serde_norway::Value::Mapping(_)) {
            flatten(v, &name, out)?;
        } else {
            out.push((name, v.clone()));
        }
    }
    Ok(())
}

fn yaml_text(v: &serde_norway::Value) -> String {
    match v {
        serde_norway::Value::String(s) => s.clone(),
        serde_norway::Value::Bool(b) => if *b { "True" } else { "False" }.into(),
        serde_norway::Value::Number(n) => n.to_string(),
        serde_norway::Value::Null => "None".into(),
        other => format!("{other:?}"),
    }
}

/// One raw value (from the file or the environment) as its setting's kind.
fn coerce(setting: &Setting, raw: Raw, at: &str) -> Result<Option<Value>, ConfigError> {
    let shown = raw.shown();
    let bad = |kind: &str| {
        ConfigError(format!(
            "{at}: {} must be {kind}, got {shown}",
            setting.name
        ))
    };
    if matches!(raw, Raw::Null) {
        return Ok(None);
    }
    Ok(Some(match setting.kind {
        Kind::Str => Value::Str(raw.text()),
        Kind::Int => match raw {
            Raw::Int(i) => Value::Int(i),
            Raw::Text(t) => Value::Int(t.trim().parse().map_err(|_| bad("int"))?),
            _ => return Err(bad("int")),
        },
        Kind::Size => match raw {
            Raw::Int(i) if i >= 0 => Value::Int(i),
            Raw::Text(t) => Value::Int(size(&t).ok_or_else(|| bad("a size (bytes, or 64K, 2G)"))?),
            _ => return Err(bad("a size (bytes, or 64K, 2G)")),
        },
        Kind::Who => {
            let v = raw.text().trim().to_lowercase();
            if !WHO.contains(&v.as_str()) {
                return Err(ConfigError(format!(
                    "{at}: {} must be one of {}, got {shown}",
                    setting.name,
                    WHO.join(", ")
                )));
            }
            Value::Str(v)
        }
        Kind::Bool => match raw {
            Raw::Bool(b) => Value::Int(b as i64),
            other => match other.text().trim().to_lowercase().as_str() {
                "1" | "true" | "yes" | "on" => Value::Int(1),
                "0" | "false" | "no" | "off" | "" => Value::Int(0),
                _ => return Err(bad("bool")),
            },
        },
    }))
}

enum Raw {
    Null,
    Bool(bool),
    Int(i64),
    Text(String),
}

impl Raw {
    fn from_yaml(v: &serde_norway::Value) -> Raw {
        match v {
            serde_norway::Value::Null => Raw::Null,
            serde_norway::Value::Bool(b) => Raw::Bool(*b),
            serde_norway::Value::Number(n) => match n.as_i64() {
                Some(i) => Raw::Int(i),
                None => Raw::Text(n.to_string()),
            },
            other => Raw::Text(yaml_text(other)),
        }
    }

    fn text(&self) -> String {
        match self {
            Raw::Null => String::new(),
            Raw::Bool(b) => if *b { "True" } else { "False" }.into(),
            Raw::Int(i) => i.to_string(),
            Raw::Text(t) => t.clone(),
        }
    }

    /// As Python's repr would show it in the message.
    fn shown(&self) -> String {
        match self {
            Raw::Text(t) => format!("'{t}'"),
            other => other.text(),
        }
    }
}

/// Read `path` (or $ALOELITE_CONFIG) if there is one, then let the
/// environment override it. A file asked for by name and missing is an
/// error.
pub fn load(
    path: Option<&str>,
    env: &dyn Fn(&str) -> Option<String>,
) -> Result<Config, ConfigError> {
    let asked = path
        .map(str::to_owned)
        .or_else(|| env(CONFIG_ENV))
        .unwrap_or_default();
    let mut config = Config::default();
    if !asked.is_empty() {
        let text = std::fs::read_to_string(&asked)
            .map_err(|e| ConfigError(format!("cannot read config file {asked}: {e}")))?;
        let doc: serde_norway::Value = serde_norway::from_str(&text)
            .map_err(|e| ConfigError(format!("{asked} is not valid YAML: {e}")))?;
        let doc = if doc.is_null() {
            serde_norway::Value::Mapping(Default::default())
        } else {
            doc
        };
        let mut flat = Vec::new();
        flatten(&doc, "", &mut flat)?;
        for (name, raw) in flat {
            let Some(s) = SETTINGS.iter().find(|s| s.name == name) else {
                let mut known: Vec<_> = SETTINGS.iter().map(|s| s.name).collect();
                known.sort();
                return Err(ConfigError(format!(
                    "{asked}: unknown setting '{name}' (known: {})",
                    known.join(", ")
                )));
            };
            if let Raw::Bool(_) = Raw::from_yaml(&raw)
                && matches!(s.kind, Kind::Int | Kind::Size)
            {
                return Err(ConfigError(format!(
                    "{asked}: {} must be {}, got {}",
                    s.name,
                    if s.kind == Kind::Size {
                        "a size (bytes, or 64K, 2G)"
                    } else {
                        "int"
                    },
                    Raw::from_yaml(&raw).text()
                )));
            }
            if let Some(v) = coerce(s, Raw::from_yaml(&raw), &asked)? {
                config.values.insert(s.name, v);
            }
        }
        config.source = asked;
    }
    for s in SETTINGS {
        if let Some(raw) = env(s.env).filter(|v| !v.is_empty())
            && let Some(v) = coerce(s, Raw::Text(raw), &format!("${}", s.env))?
        {
            config.values.insert(s.name, v);
        }
    }
    Ok(config)
}

/// The rules that span settings. `admin` is whether an admin is configured.
pub fn check(config: &Config, admin: bool) -> Result<(), ConfigError> {
    for s in SETTINGS {
        if s.kind == Kind::Who && config.str(s.name).as_deref() == Some("admins") && !admin {
            return Err(ConfigError(format!(
                "{} is 'admins', which needs sign-in: set admin.username, or use \
                 'everyone' or 'nobody'",
                s.name
            )));
        }
    }
    let attempts = config.int("signin.lockout_attempts");
    if attempts != FOREVER && attempts < 1 {
        return Err(ConfigError(format!(
            "signin.lockout_attempts is {attempts}: use 1 or more, or {FOREVER} to never pause"
        )));
    }
    let seconds = config.int("signin.lockout_seconds");
    if seconds != FOREVER && seconds < 0 {
        return Err(ConfigError(format!(
            "signin.lockout_seconds is {seconds}: use 0 or more, or {FOREVER} for a pause with no end"
        )));
    }
    let limit = config.int("policy.max_drive_size");
    if 0 < limit && limit < MIN_DRIVE_SIZE {
        return Err(ConfigError(format!(
            "policy.max_drive_size is {}, and a drive needs at least {}: raise it, or use 0 \
             for no limit",
            human_size(limit),
            human_size(MIN_DRIVE_SIZE)
        )));
    }
    let (low, high) = (
        config.int("policy.chunk_size_min"),
        config.int("policy.chunk_size_max"),
    );
    if !(0 < low && low <= high && high <= CHUNK_SIZE_CEILING) {
        return Err(ConfigError(format!(
            "policy.chunk_size_min is {} and policy.chunk_size_max is {}: the smallest must be \
             at least 1 byte and no more than the largest, and the largest no more than {}",
            human_size(low),
            human_size(high),
            human_size(CHUNK_SIZE_CEILING)
        )));
    }
    let cache = config.int("health.cache_seconds");
    if cache < 0 {
        return Err(ConfigError(format!(
            "health.cache_seconds is {cache}: use 0 or more"
        )));
    }
    let free = config.int("health.disk_free_min");
    if !(0..=100).contains(&free) {
        return Err(ConfigError(format!(
            "health.disk_free_min is {free}: it is a percentage, 0 (never) to 100"
        )));
    }
    let days = config.int("health.tls_days");
    if days < 0 {
        return Err(ConfigError(format!(
            "health.tls_days is {days}: use 0 (never) or more"
        )));
    }
    watch(&config.str("replication.watch").unwrap_or_default())?;
    let scrape = config
        .str("replication.litestream_metrics")
        .unwrap_or_default();
    if !scrape.is_empty() && !scrape.starts_with("http://") {
        return Err(ConfigError(format!(
            "replication.litestream_metrics is '{scrape}': give an http:// address, as              litestream's `addr` serves it (http://127.0.0.1:9090/metrics)"
        )));
    }
    Ok(())
}

/// A duration as the file spells it: seconds, or a count with s, m, h or d.
pub fn duration(raw: &str) -> Option<i64> {
    let text = raw.trim();
    let split = text
        .find(|c: char| !c.is_ascii_digit())
        .unwrap_or(text.len());
    let (digits, suffix) = text.split_at(split);
    if digits.is_empty() {
        return None;
    }
    let unit = DURATION_SUFFIXES
        .iter()
        .find(|(s, _)| s.eq_ignore_ascii_case(suffix))?
        .1;
    digits.parse::<i64>().ok()?.checked_mul(unit)
}

/// replication.watch as (bucket, the longest it may go without a write, in
/// seconds), in the order written: `backups=1h, logs=900`.
pub fn watch(raw: &str) -> Result<Vec<(String, i64)>, ConfigError> {
    let mut out: Vec<(String, i64)> = Vec::new();
    for part in raw.split(',').map(str::trim).filter(|p| !p.is_empty()) {
        let bad = || {
            ConfigError(format!(
                "replication.watch: '{part}' must be BUCKET=AGE, where AGE is seconds or a                  count with s, m, h or d (backups=1h)"
            ))
        };
        let (bucket, age) = part.split_once('=').ok_or_else(bad)?;
        let (bucket, age) = (bucket.trim(), duration(age).ok_or_else(bad)?);
        if bucket.is_empty() || age < 1 || out.iter().any(|(b, _)| b == bucket) {
            return Err(bad());
        }
        out.push((bucket.to_owned(), age));
    }
    Ok(out)
}

/// (smallest, largest, default) chunk size of a new volume on this host.
pub fn chunk_size_range(config: &Config) -> (i64, i64, i64) {
    let low = config.int("policy.chunk_size_min");
    let high = config.int("policy.chunk_size_max");
    (low, high, DEFAULT_CHUNK_SIZE.max(low).min(high))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sizes_read_and_print_as_python_does() {
        assert_eq!(size("64K"), Some(65536));
        assert_eq!(size("2g"), Some(2 << 30));
        assert_eq!(size("12"), Some(12));
        assert_eq!(size("1.5M"), None);
        assert_eq!(size("M"), None);
        assert_eq!(human_size(1 << 30), "1 GiB");
        assert_eq!(human_size(1536 << 10), "1.5 MiB");
        assert_eq!(human_size(256 << 10), "256 KiB");
        assert_eq!(human_size(1000), "1000 bytes");
        assert_eq!(human_size(10 * (1 << 20) + (1 << 19)), "10.5 MiB");
    }

    #[test]
    fn env_wins_and_bad_values_stop() {
        let env = |k: &str| (k == "ALOELITE_POLICY_CREATE_DRIVE").then(|| "Nobody".to_owned());
        let c = load(None, &env).unwrap();
        assert_eq!(c.str("policy.create_drive").as_deref(), Some("nobody"));
        let env = |k: &str| (k == "ALOELITE_POLICY_MAX_UPLOAD_SIZE").then(|| "lots".to_owned());
        assert!(load(None, &env).is_err());
    }

    #[test]
    fn yes_no_settings_and_the_watch_list() {
        let env = |k: &str| (k == "ALOELITE_METRICS").then(|| "yes".to_owned());
        assert!(load(None, &env).unwrap().on("metrics.enabled"));
        assert!(!load(None, &|_| None).unwrap().on("metrics.enabled"));
        let env = |k: &str| (k == "ALOELITE_METRICS").then(|| "maybe".to_owned());
        assert!(load(None, &env).is_err());
        assert_eq!(
            watch("backups=1h, logs=900").unwrap(),
            vec![("backups".to_owned(), 3600), ("logs".to_owned(), 900)]
        );
        assert_eq!(duration("2d"), Some(172_800));
        assert!(watch("backups").is_err());
        assert!(watch("backups=soon").is_err());
        assert!(watch("a=1,a=2").is_err());
        assert!(watch("").unwrap().is_empty());
    }
}
