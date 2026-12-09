//! Connection + template scaffolding, and the transaction boundary.
//!
//! The substrate the whole flat operation layer is written in terms of. Two
//! responsibilities:
//!
//!   1. Own ONE connection per engine handle (the connection-owning model;
//!      ACC-1 "access is never ambient"). No pool — the single-writer reality
//!      is simply true, not worked around.
//!   2. Execute the SQL templates with named binds, and provide the two
//!      primitives the templates cannot express alone:
//!        * [`Db::create_monotonic`] — host-mints a monotonic id (D-1/D-2),
//!          passes it to the create template as `:id`, and tracks the volume
//!          high-water mark for flush at commit.
//!        * [`Db::txn`] — the transaction boundary that makes the interface's
//!          `atomic` annotations real: commit on `Ok`, rollback on `Err`.
//!
//! The connection arrives OPENED (D-7): `aloelite-store` decides what a
//! database is on each platform — a file, an OPFS handle, a memory image
//! rehydrated from a blob store — and this module never asks. Likewise time
//! and randomness come through [`crate::platform`].
//!
//! What a particular database does its own way is behind
//! [`crate::backend::Backend`]: SQLite here ([`crate::sqlite`]), a server in
//! a crate of its own.

use std::collections::HashMap;

use rusqlite::types::FromSql;
use rusqlite::{Connection, MAIN_DB, named_params};
use zeroize::Zeroizing;

use crate::backend::{Backend, Params, Row, Statement};
use crate::content::{chunk_hash, split_chunks};
use crate::crypto::{Cipher, EncMode, MOUNT_NONCE_LEN, NONCE_LEN, TOKEN_LEN};
use crate::errors::{FsError, Result};
use crate::ids::{MonotonicMint, stateless_uuid7};
use crate::platform::{Clock, CryptoRngCore};
use crate::sqlite::SqliteBackend;
use crate::templates::mutation::{INSERT_CHUNK_REF, NEXT_VERSION, STAGING_VERSION, UPSERT_CHUNK};
use crate::templates::resolution::{
    GET_CONTENT_META, READ_CHUNK_SIZE, READ_CHUNKS, READ_CHUNKS_RANGE,
};
use crate::types::{MountId, NodeId, VolumeId};

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// The schema era this engine installs and understands; each backend stamps
/// it into the store its own way (SQLite: `PRAGMA user_version`). A store
/// stamped OLDER gets its derived objects (views, triggers — no data)
/// re-created from the current schema on open, after any table-shape
/// migration its backend holds. A store stamped NEWER is refused rather than
/// half-read. Bump whenever a schema script changes any view, trigger, or
/// table.
///
/// Era 6 added the key record's second copy and its guards (`volume_key`,
/// `key_event`, `volume_guard_key`). No table changed shape, so no backend
/// has a migration step for it; the bump keeps an older build, which would
/// write a key record without its copy, from opening the store.
pub const SCHEMA_ERA: i64 = 6;

pub use crate::sqlite::{BUSY_TIMEOUT_MS, MIN_SQLITE};

/// Owns one connection and runs templates against it.
pub struct Db {
    backend: Box<dyn Backend + Send>,
    /// The at-rest cipher for the mounted session. Identity by default, so an
    /// unencrypted volume runs the same path; `mount` installs a chunk cipher
    /// when a PIN unlocks an encrypted volume, `unmount` restores identity.
    pub(crate) cipher: Cipher,
    /// Per-mount session material (runtime only): the token handed to the
    /// user, the mount nonce, and the memory-only sealed mount secret. Never
    /// persisted beyond `N_m` (which is on the mount row).
    pub(crate) session: Option<Session>,
    mints: HashMap<VolumeId, MonotonicMint>,
    pending_wm: HashMap<VolumeId, (u64, u16)>,
    clock: Box<dyn Clock>,
    rng: Box<dyn CryptoRngCore + Send>,
}

/// What `mount` leaves in memory after unlocking an encrypted volume.
pub struct Session {
    pub mount_id: MountId,
    pub volume: VolumeId,
    pub enc_mode: EncMode,
    /// The per-mount token `T`, which with `N_m` recovers `K_v` without the
    /// PIN. A wrapper surfaces it as the mount's token.
    pub token: Zeroizing<[u8; TOKEN_LEN]>,
    pub mount_nonce: [u8; MOUNT_NONCE_LEN],
    pub mount_secret: Zeroizing<Vec<u8>>,
    pub session_nonce: [u8; NONCE_LEN],
}

impl Db {
    /// Take ownership of an opened connection: probe capabilities, set the
    /// connection pragmas, gate on the schema era, migrate, install the
    /// schema, stamp.
    pub fn open(
        conn: Connection,
        clock: impl Clock + 'static,
        rng: impl CryptoRngCore + Send + 'static,
    ) -> Result<Db> {
        Ok(Db::with_backend(
            Box::new(SqliteBackend::open(conn)?),
            clock,
            rng,
        ))
    }

    /// An engine over a store some backend has opened, with the schema
    /// installed and current: how a store that is not SQLite arrives.
    pub fn with_backend(
        backend: Box<dyn Backend + Send>,
        clock: impl Clock + 'static,
        rng: impl CryptoRngCore + Send + 'static,
    ) -> Db {
        Db {
            backend,
            cipher: Cipher::identity(),
            session: None,
            mints: HashMap::new(),
            pending_wm: HashMap::new(),
            clock: Box::new(clock),
            rng: Box::new(rng),
        }
    }

    /// A volume store in memory, loaded from `image`: a whole SQLite file,
    /// as [`Db::snapshot`] or any other writer produced it. An empty image is
    /// a fresh, empty volume store.
    ///
    /// SQLite copies the image into memory it owns and grows it in place
    /// from there; nothing keeps `image` alive after this. A file a native
    /// writer left in WAL mode (header bytes 18-19 = 2) is opened as a
    /// rollback-journal file: an in-memory database has no `-wal` to read,
    /// and an exported or checkpointed file has nothing in one.
    pub fn open_image(
        image: &[u8],
        clock: impl Clock + 'static,
        rng: impl CryptoRngCore + Send + 'static,
    ) -> Result<Db> {
        let mut conn = Connection::open_in_memory()?;
        if !image.is_empty() {
            let image = crate::sqlite::without_wal_header(image);
            conn.deserialize_read_exact(MAIN_DB, &image[..], image.len(), false)?;
        }
        Db::open(conn, clock, rng)
    }

    /// The whole database as it stands, serialized: what an image host
    /// keeps and [`Db::open_image`] takes back. Refused inside a
    /// transaction, where the image would be torn.
    pub fn snapshot(&self) -> Result<Vec<u8>> {
        let Some(conn) = self.backend.sqlite() else {
            return Err(FsError::unsupported(format!(
                "a {} store has no image to snapshot",
                self.backend.name()
            )));
        };
        if self.backend.in_transaction() {
            return Err(FsError::usage("snapshot inside a transaction"));
        }
        Ok(conn.serialize(MAIN_DB)?.to_vec())
    }

    /// Flush any advance the mint made outside a transaction, then close.
    pub fn close(mut self) -> Result<()> {
        if !self.pending_wm.is_empty() && !self.backend.in_transaction() {
            // best effort: the detach fence still bounds the next session (D-2)
            let _ = self.flush_watermarks();
        }
        self.backend.close()
    }

    /// Escape hatch for the few storage inspections that need the raw
    /// SQLite connection. Panics on a store that is not SQLite; ask
    /// [`Db::sqlite`] where that can happen.
    pub fn connection(&self) -> &Connection {
        self.sqlite()
            .expect("Db::connection() on a store that is not SQLite")
    }

    /// The SQLite connection, when the store is one.
    pub fn sqlite(&self) -> Option<&Connection> {
        self.backend.sqlite()
    }

    /// Return space freed by a prune to the host.
    pub fn compact(&self) -> Result<()> {
        self.backend.compact()
    }

    /// The backend's name: "sqlite", or a server's.
    pub fn backend_name(&self) -> &'static str {
        self.backend.name()
    }

    pub fn cipher(&self) -> &Cipher {
        &self.cipher
    }

    pub fn session(&self) -> Option<&Session> {
        self.session.as_ref()
    }

    /// The host clock, as era-2 nanoseconds.
    pub fn now_ns(&self) -> i64 {
        self.clock.now_ns()
    }

    /// The host entropy source, for the key-ladder steps the session
    /// operations perform.
    pub(crate) fn rng(&mut self) -> &mut (dyn CryptoRngCore + Send) {
        &mut *self.rng
    }

    // -- raw template execution ---------------------------------------------

    /// Execute a template for effect; returns the number of rows changed.
    pub fn run(&self, sql: impl Statement, params: Params<'_>) -> Result<usize> {
        self.backend.execute(sql.text(&*self.backend), params)
    }

    /// The first row, mapped, or `None`.
    pub fn one<T>(
        &self,
        sql: impl Statement,
        params: Params<'_>,
        mut f: impl FnMut(&Row<'_>) -> Result<T>,
    ) -> Result<Option<T>> {
        let mut first = None;
        self.backend
            .query(sql.text(&*self.backend), params, &mut |row| {
                first = Some(f(row)?);
                Ok(false)
            })?;
        Ok(first)
    }

    /// Every row, mapped, in statement order.
    pub fn all<T>(
        &self,
        sql: impl Statement,
        params: Params<'_>,
        mut f: impl FnMut(&Row<'_>) -> Result<T>,
    ) -> Result<Vec<T>> {
        let mut rows = Vec::new();
        self.backend
            .query(sql.text(&*self.backend), params, &mut |row| {
                rows.push(f(row)?);
                Ok(true)
            })?;
        Ok(rows)
    }

    /// The first column of the first row, or `None` when there is no row.
    pub fn scalar<T: FromSql>(&self, sql: impl Statement, params: Params<'_>) -> Result<Option<T>> {
        self.one(sql, params, |r| r.get::<_, T>(0))
    }

    // -- id generation ------------------------------------------------------
    //
    // Host-minted (D-1/D-2). The caller always holds the id before the
    // INSERT, so there is no read-back and no single-owning-connection
    // requirement.
    //   * node / edge ids come from a per-volume MonotonicMint, fenced at
    //     first use by the volume's stored (wm_ts, wm_seq) high-water mark, so
    //     a new session can never mint at or below anything the volume has
    //     recorded — clock regression and failover skew included.
    //   * volume / mount / lock ids are stateless uuid7s (no ordering promise).
    // The high-water mark is written back inside the same transaction as the
    // creates it covers (one monotonic UPDATE per write txn, not per id), so a
    // rollback loses the advance together with the rows.

    /// A fresh stateless uuid7 (volume / mount / lock / descriptor ids).
    pub fn gen_id(&mut self) -> String {
        let ms = self.now_ms();
        stateless_uuid7(ms, &mut self.rng)
    }

    /// Drop this connection's id mint for a volume that no longer exists
    /// (`delete_volume`). A mint is per volume and nothing else names it.
    pub(crate) fn forget_volume(&mut self, volume: &VolumeId) {
        self.mints.remove(volume);
        self.pending_wm.remove(volume);
    }

    /// Create a node/edge with a host-minted monotonic id, passed to the
    /// template as `:id`. `volume` is `None` only on the import/recovery
    /// path — stateless mint, no watermark.
    pub fn create_monotonic(
        &mut self,
        sql: impl Statement,
        volume: Option<&VolumeId>,
        params: Params<'_>,
    ) -> Result<String> {
        let now_ms = self.now_ms();
        let new_id = match volume {
            None => stateless_uuid7(now_ms, &mut self.rng),
            Some(volume) => {
                self.fence_mint(volume)?;
                let mint = self.mints.get_mut(volume).expect("fenced above");
                let id = mint.mint(now_ms, &mut self.rng);
                let state = mint.state().expect("a mint that just minted has state");
                self.pending_wm.insert(volume.clone(), state);
                id
            }
        };
        let mut bound = params.to_vec();
        bound.push((":id", &new_id));
        self.run(sql, &bound)?;
        if !self.backend.in_transaction() {
            self.flush_watermarks()?;
        }
        Ok(new_id)
    }

    // -- transaction boundary -----------------------------------------------

    /// Atomic boundary for one operation: commit on `Ok`, roll back on `Err`.
    /// Not nestable (operations are flat); one call wraps one whole Mount API
    /// operation.
    ///
    /// Every operation writes, so the transaction takes the store's write
    /// lock as it begins, waiting for another connection's write; how is the
    /// backend's business.
    pub fn txn<T>(&mut self, f: impl FnOnce(&mut Db) -> Result<T>) -> Result<T> {
        self.backend.begin()?;
        match f(self) {
            Ok(value) => {
                if let Err(e) = self.flush_watermarks().and_then(|()| self.backend.commit()) {
                    self.pending_wm.clear();
                    self.backend.rollback();
                    return Err(e);
                }
                Ok(value)
            }
            Err(e) => {
                // discard the advance with the rows it covered
                self.pending_wm.clear();
                self.backend.rollback();
                Err(e)
            }
        }
    }

    // -- content chunking primitives ----------------------------------------
    //
    // Shared by the operations and the streaming descriptor so both chunk and
    // reassemble identically. They run inside whatever txn the caller has
    // open: the atomic whole-file ops inside the op's single transaction; the
    // streaming writer inside its own short per-chunk commits (CV-5).

    /// The volume's fixed chunk size (CV-1), read from the volume row.
    pub fn chunk_size_of(&self, volume: &VolumeId) -> Result<usize> {
        let cs: Option<i64> = self.scalar(READ_CHUNK_SIZE, named_params! { ":volume": volume })?;
        match cs {
            Some(cs) if cs > 0 => Ok(cs as usize),
            _ => Err(FsError::corrupt(format!(
                "volume {volume} has no chunk size"
            ))),
        }
    }

    /// The next per-content version to commit (CV-3): the committed pointer
    /// plus one, read under the entry's write lock. A writer stages only the
    /// positions it changes at this number (CV-4r1) and commits in the same
    /// transaction.
    pub fn alloc_version(&self, node: &NodeId) -> Result<i64> {
        self.scalar(NEXT_VERSION, named_params! { ":node": node })?
            .ok_or_else(|| FsError::internal("next_version returned no row"))
    }

    /// Where a streaming writer keeps its chunks until close: a number far
    /// above any commit, so rows left by a writer that died are never
    /// mistaken for content. `promote_staged` renumbers them at commit.
    pub fn alloc_staging(&self, node: &NodeId) -> Result<i64> {
        self.scalar(STAGING_VERSION, named_params! { ":node": node })?
            .ok_or_else(|| FsError::internal("staging_version returned no row"))
    }

    /// Split `data`, upsert each chunk into the immutable pool (dedup), and
    /// record a manifest row for every position of (node, version): a full
    /// write, which takes nothing from the version beneath it. Returns the
    /// total byte size. Does NOT advance the committed pointer — that is the
    /// separate swap (`update_content`). Uniform chunking: a tiny file is one
    /// short chunk; an empty payload stages zero chunks.
    pub fn stage_chunks(
        &mut self,
        node: &NodeId,
        version: i64,
        volume: &VolumeId,
        data: &[u8],
    ) -> Result<usize> {
        let cs = self.chunk_size_of(volume)?;
        for (index, chunk) in split_chunks(data, cs).into_iter().enumerate() {
            self.stage_chunk(node, version, index as i64, chunk)?;
        }
        Ok(data.len())
    }

    /// Stage ONE chunk plus its single ordered manifest ref, in the caller's
    /// txn. The address is computed over the CIPHERTEXT actually stored, so
    /// "same address ⇔ same stored bytes" holds even across volumes keyed
    /// differently.
    pub fn stage_chunk(
        &mut self,
        node: &NodeId,
        version: i64,
        index: i64,
        data: &[u8],
    ) -> Result<()> {
        let sealed = self.cipher.encrypt_chunk(data, &mut self.rng);
        let hash = chunk_hash(&sealed.ciphertext);
        self.run(
            UPSERT_CHUNK,
            named_params! {
                ":hash": hash,
                ":data": sealed.ciphertext,
                ":length": data.len() as i64,
                ":n_c": sealed.nonce,
                ":tag": sealed.tag,
            },
        )?;
        self.run(
            INSERT_CHUNK_REF,
            named_params! { ":node": node, ":version": version, ":index": index, ":hash": hash },
        )?;
        Ok(())
    }

    /// (committed version, materialized size) for a leaf, or `None` if it has
    /// no content row.
    pub fn read_content_meta(&self, node: &NodeId) -> Result<Option<(i64, i64)>> {
        self.one(GET_CONTENT_META, named_params! { ":node": node }, |r| {
            Ok((r.get("version")?, r.get("size")?))
        })
    }

    /// The chunks of `version` whose index is in `[lo, hi]`, decrypted, in
    /// order. The streaming reader fetches only the chunks covering a
    /// requested byte range instead of reassembling the whole file.
    pub fn read_chunk_range(
        &self,
        node: &NodeId,
        version: i64,
        lo: i64,
        hi: i64,
    ) -> Result<Vec<(i64, Vec<u8>)>> {
        let rows = self.all(
            READ_CHUNKS_RANGE,
            named_params! { ":node": node, ":version": version, ":lo": lo, ":hi": hi },
            |r| Ok((r.get::<_, i64>("chunk_index")?, StoredChunk::from_row(r)?)),
        )?;
        rows.into_iter()
            .map(|(index, chunk)| {
                Ok((
                    index,
                    self.cipher
                        .decrypt_chunk(&chunk.data, &chunk.nonce, &chunk.tag)?,
                ))
            })
            .collect()
    }

    /// Reassemble a leaf's current bytes from its committed version's ordered
    /// chunk manifest. No content row or zero chunks ⇒ empty.
    pub fn read_content_bytes(&self, node: &NodeId) -> Result<Vec<u8>> {
        let Some((version, _)) = self.read_content_meta(node)? else {
            return Ok(Vec::new());
        };
        let rows = self.all(
            READ_CHUNKS,
            named_params! { ":node": node, ":version": version },
            StoredChunk::from_row,
        )?;
        let mut out = Vec::new();
        for chunk in rows {
            out.extend_from_slice(&self.cipher.decrypt_chunk(
                &chunk.data,
                &chunk.nonce,
                &chunk.tag,
            )?);
        }
        Ok(out)
    }
}

// ---------------------------------------------------------------------------
// depth: a stored chunk
// ---------------------------------------------------------------------------

struct StoredChunk {
    data: Vec<u8>,
    nonce: Vec<u8>,
    tag: Vec<u8>,
}

impl StoredChunk {
    fn from_row(r: &Row<'_>) -> Result<Self> {
        Ok(StoredChunk {
            data: r.get("data")?,
            nonce: r.get("N_c")?,
            tag: r.get("enc_tag")?,
        })
    }
}

// ---------------------------------------------------------------------------
// depth: the mint and its watermark
// ---------------------------------------------------------------------------

impl Db {
    fn now_ms(&self) -> u64 {
        (self.now_ns().max(0) / 1_000_000) as u64
    }

    /// Make sure `volume` has a mint, fenced from the volume's stored
    /// high-water mark on first use.
    fn fence_mint(&mut self, volume: &VolumeId) -> Result<()> {
        if self.mints.contains_key(volume) {
            return Ok(());
        }
        let mut mint = MonotonicMint::new();
        let mark: Option<(i64, i64)> = self.one(
            "SELECT wm_ts, wm_seq FROM volume WHERE volume_id = :volume",
            named_params! { ":volume": volume },
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;
        if let Some((ts, seq)) = mark {
            mint.fence(ts.max(0) as u64, seq.clamp(0, i64::from(u16::MAX)) as u16);
        }
        self.mints.insert(volume.clone(), mint);
        Ok(())
    }

    /// Advance each touched volume's high-water mark to the mint's state. The
    /// monotonic guard in the WHERE lets concurrent sessions interleave
    /// flushes in any order without ever moving a mark backwards.
    fn flush_watermarks(&mut self) -> Result<()> {
        let marks: Vec<_> = self.pending_wm.drain().collect();
        for (volume, (ts, seq)) in marks {
            self.run(
                "UPDATE volume SET wm_ts = :ts, wm_seq = :seq WHERE volume_id = :volume \
                 AND (wm_ts < :ts OR (wm_ts = :ts AND wm_seq < :seq))",
                named_params! { ":ts": ts as i64, ":seq": i64::from(seq), ":volume": volume },
            )?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::platform::FixedClock;
    use crate::sqlite::column_exists;
    use rusqlite::OptionalExtension;

    struct Zeros;
    impl rand_core::TryRng for Zeros {
        type Error = rand_core::Infallible;
        fn try_next_u32(&mut self) -> std::result::Result<u32, Self::Error> {
            Ok(0)
        }
        fn try_next_u64(&mut self) -> std::result::Result<u64, Self::Error> {
            Ok(0)
        }
        fn try_fill_bytes(&mut self, dst: &mut [u8]) -> std::result::Result<(), Self::Error> {
            dst.fill(0);
            Ok(())
        }
    }
    impl rand_core::TryCryptoRng for Zeros {}

    fn open() -> Db {
        Db::open(
            Connection::open_in_memory().unwrap(),
            FixedClock(1_700_000_000_000_000_000),
            Zeros,
        )
        .unwrap()
    }

    #[test]
    fn a_fresh_file_is_stamped_with_the_current_era_and_has_the_schema() {
        let db = open();
        let era: i64 = db
            .connection()
            .query_row("PRAGMA user_version", [], |r| r.get(0))
            .unwrap();
        assert_eq!(era, SCHEMA_ERA);
        let tables: i64 = db
            .connection()
            .query_row(
                "SELECT count(*) FROM sqlite_master WHERE type = 'table'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(
            tables, 12,
            "node, content, content_chunk, content_version, content_commit, volume, volume_key, key_event, edge, mount, lock, xattr"
        );
    }

    #[test]
    fn a_newer_era_is_refused_rather_than_half_read() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch("PRAGMA user_version = 99").unwrap();
        let err = Db::open(conn, FixedClock(0), Zeros).err().expect("refused");
        assert_eq!(err.code(), Some("unsupported"));
    }

    #[test]
    fn reopening_refreshes_derived_objects_without_touching_tables() {
        let conn = Connection::open_in_memory().unwrap();
        conn.execute_batch("CREATE TABLE node (node_id TEXT PRIMARY KEY, type TEXT NOT NULL, name TEXT NOT NULL, created_at INTEGER NOT NULL, modified_at INTEGER, volume_id TEXT, metadata BLOB) STRICT;
                            CREATE TABLE volume (volume_id TEXT PRIMARY KEY, root_node_id TEXT UNIQUE, name TEXT, created_at INTEGER NOT NULL, api_version INTEGER NOT NULL DEFAULT 1, chunk_size INTEGER NOT NULL DEFAULT 1048576, wm_ts INTEGER NOT NULL DEFAULT 0, wm_seq INTEGER NOT NULL DEFAULT 0, enc_mode TEXT NOT NULL DEFAULT 'none', wrapped_key BLOB, wrap_nonce BLOB) STRICT;
                            CREATE TABLE edge (edge_id TEXT PRIMARY KEY, from_id TEXT NOT NULL, to_id TEXT NOT NULL, volume_id TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0) STRICT;
                            CREATE TABLE mount (mount_id TEXT PRIMARY KEY, volume_id TEXT NOT NULL, mount_point TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'new', expires_at INTEGER, created_at INTEGER NOT NULL, N_m BLOB NOT NULL) STRICT;
                            CREATE TABLE lock (lock_id TEXT PRIMARY KEY, mount_id TEXT NOT NULL, node_id TEXT NOT NULL, read_count INTEGER NOT NULL DEFAULT 0, write_count INTEGER NOT NULL DEFAULT 0, expires_at INTEGER, created_at INTEGER NOT NULL) STRICT;
                            INSERT INTO node VALUES ('n1', 'container', '/', 1700000000000, NULL, NULL, NULL);
                            CREATE VIEW stale AS SELECT 1;
                            PRAGMA user_version = 1;").unwrap();
        let db = Db::open(conn, FixedClock(0), Zeros).unwrap();
        // era-1 milliseconds became nanoseconds, the added columns exist, the stale view is gone
        let created: i64 = db
            .connection()
            .query_row(
                "SELECT created_at FROM node WHERE node_id = 'n1'",
                [],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(created, 1_700_000_000_000_000_000);
        assert!(column_exists(db.connection(), "edge", "name").unwrap());
        // era 4: both volume retention columns, at their defaults
        assert!(column_exists(db.connection(), "volume", "retention_keep").unwrap());
        assert!(column_exists(db.connection(), "volume", "retention_on_delete").unwrap());
        // era 4: the mount holder, which an era-1 mount row never had
        assert!(column_exists(db.connection(), "mount", "holder").unwrap());
        let stale: Option<()> = db
            .connection()
            .query_row(
                "SELECT 1 FROM sqlite_master WHERE name = 'stale'",
                [],
                |_| Ok(()),
            )
            .optional()
            .unwrap();
        assert!(stale.is_none());
        let era: i64 = db
            .connection()
            .query_row("PRAGMA user_version", [], |r| r.get(0))
            .unwrap();
        assert_eq!(era, SCHEMA_ERA);
    }

    #[test]
    fn a_rolled_back_transaction_discards_the_watermark_advance() {
        let mut db = open();
        let vid = VolumeId("v".into());
        db.run(
            "INSERT INTO volume (volume_id, created_at) VALUES (:id, 1)",
            named_params! { ":id": vid },
        )
        .unwrap();
        let err = db.txn(|db| {
            db.create_monotonic(
                "INSERT INTO node (node_id, type, name, created_at, volume_id) VALUES (:id, 'container', 'x', 1, :volume)",
                Some(&vid),
                named_params! { ":volume": vid },
            )?;
            Err::<(), _>(FsError::internal("abort"))
        });
        assert!(err.is_err());
        let (ts, seq): (i64, i64) = db
            .connection()
            .query_row(
                "SELECT wm_ts, wm_seq FROM volume WHERE volume_id = 'v'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!((ts, seq), (0, 0));
        // and a committed one advances it
        db.txn(|db| {
            db.create_monotonic(
                "INSERT INTO node (node_id, type, name, created_at, volume_id) VALUES (:id, 'container', 'x', 1, :volume)",
                Some(&vid),
                named_params! { ":volume": vid },
            )
        })
        .unwrap();
        let (ts, _): (i64, i64) = db
            .connection()
            .query_row(
                "SELECT wm_ts, wm_seq FROM volume WHERE volume_id = 'v'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!(ts, 1_700_000_000_000);
    }
}
