//! The key record of an encrypted volume: the five fields a mount needs
//! besides the PIN. Pure; no database. `ops::session` reads and writes the
//! rows, this module says what a record is, when one can be trusted, and
//! how one travels in a file. It mirrors `aloelite/keyrecord.py`, and the
//! two must agree byte for byte (`conformance/vectors/format-v1.json`,
//! `key_record`).
//!
//! The checksum is SHA-256 over [`DIGEST_DOMAIN`] and the five fields, each
//! behind its length as four big-endian bytes, in the order of
//! [`KeyRecord`]. It detects damage. It is not a MAC: the PIN is what
//! authenticates a record.

use serde::Serialize;
use sha2::{Digest, Sha256};

use crate::errors::{FsError, Result};

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// What an export document calls itself. Changing any constant here makes
/// every existing export and every stored digest unreadable.
pub const FORMAT: &str = "aloelite-key-record";
pub const VERSION: u64 = 1;
/// A 32-byte key and its 16-byte Poly1305 tag.
pub const WRAPPED_KEY_LEN: usize = 48;
pub const WRAP_NONCE_LEN: usize = 12;
/// The modes an encrypted volume can have.
pub const ENC_MODES: [&str; 2] = ["convergent", "random"];
/// Domain separation of the checksum.
pub const DIGEST_DOMAIN: &[u8] = b"aloelite-key-record-v1";

/// The reasons [`damage`] gives. Each ends by saying what repairs it: the
/// operation, and the CLI verb that calls it.
pub const DAMAGE_PLAIN_WITH_KEY: &str = "the volume is marked unencrypted but the file holds a \
     key for it; restore_key_record (`aloelite key repair`) with the PIN puts the record back";
pub const DAMAGE_NO_COPY: &str = "the key record is not whole and the file holds no copy of \
     it; restore_key_record (`aloelite key import`) with a key export puts it back";
pub const DAMAGE_COPY_INTACT: &str = "the key record differs from its copy in the file, and \
     the copy is intact; restore_key_record (`aloelite key repair`) with the PIN repairs it";
pub const DAMAGE_BOTH: &str = "the key record and its copy in the file are both damaged; \
     restore_key_record (`aloelite key import`) with a key export puts it back";

/// One volume's key record, as stored: nothing here is secret without the
/// PIN, and nothing here is usable with a different volume or root (both
/// ids are the Argon2id salt). The blobs are optional because a damaged row
/// can lack them; `enc_mode` is the stored word, `none` included.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct KeyRecord {
    pub volume_id: String,
    pub root_node_id: String,
    pub enc_mode: String,
    pub wrapped_key: Option<Vec<u8>>,
    pub wrap_nonce: Option<Vec<u8>>,
}

impl KeyRecord {
    pub fn well_formed(&self) -> bool {
        ENC_MODES.contains(&self.enc_mode.as_str())
            && self.wrapped_key.as_ref().map(Vec::len) == Some(WRAPPED_KEY_LEN)
            && self.wrap_nonce.as_ref().map(Vec::len) == Some(WRAP_NONCE_LEN)
    }

    /// The checksum (32 bytes). Meaningful for a well-formed record; a
    /// missing blob counts as an empty one.
    pub fn digest(&self) -> [u8; 32] {
        let mut h = Sha256::new();
        h.update(DIGEST_DOMAIN);
        for field in [
            self.volume_id.as_bytes(),
            self.root_node_id.as_bytes(),
            self.enc_mode.as_bytes(),
            self.wrapped_key.as_deref().unwrap_or_default(),
            self.wrap_nonce.as_deref().unwrap_or_default(),
        ] {
            h.update((field.len() as u32).to_be_bytes());
            h.update(field);
        }
        h.finalize().into()
    }
}

/// Why the volume row's record cannot be trusted, or `None` when it can.
///
/// `primary` is the volume row, `copy` and `copy_digest` its `volume_key`
/// row (both `None` when there is none). The row is trusted when it equals
/// the copy or matches the copy's checksum: either says two places in the
/// file agree on it. With no copy (a volume encrypted before era 6 and not
/// mounted since) a whole record is all there is to go on, and the PIN
/// decides.
pub fn damage(
    primary: &KeyRecord,
    copy: Option<&KeyRecord>,
    copy_digest: Option<&[u8]>,
) -> Option<&'static str> {
    if primary.enc_mode == "none" {
        let has_key = primary.wrapped_key.is_some() || primary.wrap_nonce.is_some();
        return (has_key || copy.is_some()).then_some(DAMAGE_PLAIN_WITH_KEY);
    }
    let Some(copy) = copy else {
        return (!primary.well_formed()).then_some(DAMAGE_NO_COPY);
    };
    let matches = |r: &KeyRecord| copy_digest == Some(r.digest().as_slice());
    if primary.well_formed() && (primary == copy || matches(primary)) {
        return None;
    }
    Some(if copy.well_formed() && matches(copy) {
        DAMAGE_COPY_INTACT
    } else {
        DAMAGE_BOTH
    })
}

/// The record as a small JSON document: the fields in a fixed order, blobs
/// in lowercase hex, two-space indent, one trailing newline. The record
/// must be well formed.
pub fn encode(record: &KeyRecord) -> Vec<u8> {
    let doc = Document {
        format: FORMAT,
        version: VERSION,
        volume_id: &record.volume_id,
        root_node_id: &record.root_node_id,
        enc_mode: &record.enc_mode,
        wrapped_key: hex::encode(record.wrapped_key.as_deref().unwrap_or_default()),
        wrap_nonce: hex::encode(record.wrap_nonce.as_deref().unwrap_or_default()),
        checksum: hex::encode(record.digest()),
    };
    let mut out = serde_json::to_vec_pretty(&doc).expect("strings and one integer serialize");
    out.push(b'\n');
    out
}

/// The reverse of [`encode`]; the `usage` error says what is wrong.
pub fn decode(data: &[u8]) -> Result<KeyRecord> {
    let doc: serde_json::Value =
        serde_json::from_slice(data).map_err(|_| FsError::usage("not a key export: not JSON"))?;
    if doc.get("format").and_then(|v| v.as_str()) != Some(FORMAT) {
        return Err(FsError::usage(format!(
            "not a key export: no format {FORMAT:?}"
        )));
    }
    if doc.get("version").and_then(|v| v.as_u64()) != Some(VERSION) {
        return Err(FsError::usage(format!(
            "key export version {}; this build reads {VERSION}",
            doc.get("version").unwrap_or(&serde_json::Value::Null)
        )));
    }
    let bad = || FsError::usage("key export is missing a field or holds a bad one");
    let text = |name: &str| doc.get(name).and_then(|v| v.as_str()).ok_or_else(bad);
    let blob = |name: &str| hex::decode(text(name)?).map_err(|_| bad());
    let record = KeyRecord {
        volume_id: text("volume_id")?.to_owned(),
        root_node_id: text("root_node_id")?.to_owned(),
        enc_mode: text("enc_mode")?.to_owned(),
        wrapped_key: Some(blob("wrapped_key")?),
        wrap_nonce: Some(blob("wrap_nonce")?),
    };
    let checksum = blob("checksum")?;
    if !record.well_formed() {
        return Err(FsError::usage(
            "key export does not hold a whole key record",
        ));
    }
    if record.digest().as_slice() != checksum {
        return Err(FsError::usage(
            "key export is damaged: its checksum does not match",
        ));
    }
    Ok(record)
}

// ---------------------------------------------------------------------------
// depth: the export document's shape
// ---------------------------------------------------------------------------

#[derive(Serialize)]
struct Document<'a> {
    format: &'a str,
    version: u64,
    volume_id: &'a str,
    root_node_id: &'a str,
    enc_mode: &'a str,
    wrapped_key: String,
    wrap_nonce: String,
    checksum: String,
}
