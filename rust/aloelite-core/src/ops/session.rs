//! Session / lifecycle: volumes and mounts.

use rusqlite::named_params;
use zeroize::Zeroizing;

use crate::crypto::{self, Cipher, EncMode};
use crate::db::{Db, Session};
use crate::errors::{FsError, Result};
use crate::records::{MountInfo, VolumeInfo};
use crate::resolve::resolve;
use crate::templates::maintenance::PRUNE_CONTENT_CHUNKS;
use crate::templates::mutation::{
    CREATE_MOUNT, CREATE_NODE, CREATE_VOLUME, DELETE_VOLUME, DELETE_VOLUME_EDGES,
    DELETE_VOLUME_LOCKS, DELETE_VOLUME_MOUNTS, DELETE_VOLUME_NODES, LINK_ROOT, RENEW_MOUNT,
    SET_MOUNT_STATE, SET_VOLUME_RETENTION_KEEP, SET_VOLUME_RETENTION_ON_DELETE, UNLINK_ROOT,
    UPDATE_VOLUME_CRYPTO,
};
use crate::templates::resolution::{
    GET_MOUNT, GET_VOLUME, GET_VOLUME_CRYPTO, LIST_MOUNTS, LIST_VOLUMES,
};
use crate::templates::validation::{CHECK_RW_OVERLAP, CHECK_VOLUME_MOUNTED};
use crate::types::{Access, MountId, MountState, NodeId, NodeType, VolumeId};

use super::{abs_path, require_mount};

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------

/// The optional parameters of `mount` (mount-api.yaml `session.mount`).
#[derive(Debug, Clone)]
pub struct MountOptions<'a> {
    /// Anchor, relative to the volume root. Defaults to the root.
    pub at: &'a str,
    /// Lease per ACC-3; `None` never expires.
    pub ttl_ms: Option<i64>,
    /// Required for an encrypted volume, refused for a plain one (ENC-3).
    pub pin: Option<&'a [u8]>,
    /// D-4 access mode.
    pub access: Access,
    /// Optional tenant/user identity for policy.
    pub principal: Option<&'a str>,
    /// D-4: stack an rw mount over a subtree another rw mount already covers.
    pub allow_overlap: bool,
    /// The process holding the mount, as the host spells it; opaque to the
    /// engine. A FUSE daemon records itself here so that the next daemon
    /// can tell this mount's holder is dead (mount-api.yaml `mount.holder`).
    pub holder: Option<&'a str>,
}

impl Default for MountOptions<'_> {
    fn default() -> Self {
        MountOptions {
            at: "/",
            ttl_ms: None,
            pin: None,
            access: Access::Rw,
            principal: None,
            allow_overlap: false,
            holder: None,
        }
    }
}

/// Create a volume and its root container, linked, in one transaction.
///
/// `chunk_size` (CV-1) is fixed here and immutable thereafter. With a `pin`
/// the volume is encrypted: a random volume key `K_v` is sealed under
/// `K_u = Argon2id(pin, H_v)`, `H_v = SHA256(volume_id || root_node_id)`;
/// the wrapped key and nonce land on the volume row and the PIN itself is
/// never stored. `enc_mode` then selects convergent (dedup preserved) or
/// random (dedup sacrificed for zero equality leakage); without a pin the
/// volume is `none` whatever `enc_mode` says.
pub fn create_volume(
    db: &mut Db,
    name: Option<&str>,
    chunk_size: usize,
    pin: Option<&[u8]>,
    enc_mode: EncMode,
) -> Result<VolumeInfo> {
    let mode = if pin.is_some() {
        enc_mode
    } else {
        EncMode::None
    };
    let vid = db.txn(|db| {
        let vid = VolumeId(db.gen_id());
        let created_at = db.now_ns();
        db.run(
            CREATE_VOLUME,
            named_params! {
                ":id": vid,
                ":name": name,
                ":created_at": created_at,
                ":chunk_size": chunk_size as i64,
                ":enc_mode": mode.as_str(),
            },
        )?;
        // the root container is created with the volume so monotonic ids work
        let root_created = db.now_ns();
        let root = NodeId(db.create_monotonic(
            CREATE_NODE,
            Some(&vid),
            named_params! {
                ":type": NodeType::Container,
                ":name": "/",
                ":created_at": root_created,
                ":modified_at": Option::<i64>::None,
                ":volume": vid,
                ":metadata": Option::<String>::None,
            },
        )?);
        db.run(LINK_ROOT, named_params! { ":volume": vid, ":root": root })?;
        if let Some(pin) = pin {
            // H_v needs the root id, so seal after link_root, still in this txn.
            let h_v = crypto::volume_hash(&vid.0, &root.0);
            let k_u = crypto::derive_unlock_key(pin, &h_v);
            let k_v = crypto::new_volume_key(db.rng());
            let (wrapped, wrap_nonce) = crypto::wrap_volume_key(&k_u, &k_v, db.rng());
            db.run(
                UPDATE_VOLUME_CRYPTO,
                named_params! {
                    ":volume": vid,
                    ":enc_mode": mode.as_str(),
                    ":wrapped_key": wrapped,
                    ":wrap_nonce": wrap_nonce.as_slice(),
                },
            )?;
        }
        Ok(vid)
    })?;
    db.one(
        GET_VOLUME,
        named_params! { ":volume": vid },
        VolumeInfo::from_row,
    )?
    .ok_or_else(|| FsError::internal("volume vanished after create"))
}

/// Rotate an encrypted volume's PIN: unwrap `K_v` with the old `K_u`, re-wrap
/// under the new one (fresh nonce). The volume key — and every chunk, address
/// and dedup relationship — is unchanged, and live mounts are unaffected
/// (they hold `K_v`, not `K_u`).
pub fn change_pin(db: &mut Db, volume: &VolumeId, old_pin: &[u8], new_pin: &[u8]) -> Result<()> {
    db.txn(|db| {
        let crow = volume_crypto(db, volume)?;
        if crow.enc_mode == EncMode::None {
            return Err(FsError::EncryptionRequired {
                msg: "volume is not encrypted; no PIN to change".into(),
            });
        }
        let h_v = crypto::volume_hash(&volume.0, &crow.root.0);
        let k_u_old = crypto::derive_unlock_key(old_pin, &h_v);
        let k_v = crypto::unwrap_volume_key(&k_u_old, &crow.wrapped_key, &crow.wrap_nonce)
            .map_err(|_| FsError::BadKey)?;
        let k_u_new = crypto::derive_unlock_key(new_pin, &h_v);
        let (wrapped, wrap_nonce) = crypto::wrap_volume_key(&k_u_new, &k_v, db.rng());
        db.run(
            UPDATE_VOLUME_CRYPTO,
            named_params! {
                ":volume": volume,
                ":enc_mode": crow.enc_mode.as_str(),
                ":wrapped_key": wrapped,
                ":wrap_nonce": wrap_nonce.as_slice(),
            },
        )?;
        Ok(())
    })
}

pub fn list_volumes(db: &mut Db) -> Result<Vec<VolumeInfo>> {
    db.all(LIST_VOLUMES, &[], VolumeInfo::from_row)
}

/// Set the volume's default content-retention policy (CV-6r1): keep the last
/// `keep` versions of every entry that has no policy of its own, the
/// committed one counted first. `None` clears the default, and such entries
/// keep every version again. An entry's own `set_retention` always wins.
/// Like every retention setting it changes nothing until the next
/// `prune_content`.
pub fn set_default_retention(db: &mut Db, volume: &VolumeId, keep: Option<i64>) -> Result<()> {
    if keep.is_some_and(|k| k < 1) {
        return Err(FsError::usage(
            "keep must be at least 1, or None for no default",
        ));
    }
    db.txn(|db| {
        let hit = db.run(
            SET_VOLUME_RETENTION_KEEP,
            named_params! { ":volume": volume, ":keep": keep },
        )?;
        if hit == 0 {
            return Err(FsError::not_found(format!("no such volume {volume}")));
        }
        Ok(())
    })
}

/// Set what a prune keeps of a DELETED entry (one with no active placement
/// left): -1 everything, 0 nothing, N its last N versions. The default, 1,
/// keeps the bytes it had when it was deleted. With 0 the next prune removes
/// the node itself, so nothing of it is recoverable; `remove` still destroys
/// nothing by itself, and `purge` is the immediate form.
pub fn set_retention_on_delete(db: &mut Db, volume: &VolumeId, keep: i64) -> Result<()> {
    if keep < -1 {
        return Err(FsError::usage(
            "keep must be -1 (everything), 0 (nothing) or a count",
        ));
    }
    db.txn(|db| {
        let hit = db.run(
            SET_VOLUME_RETENTION_ON_DELETE,
            named_params! { ":volume": volume, ":keep": keep },
        )?;
        if hit == 0 {
            return Err(FsError::not_found(format!("no such volume {volume}")));
        }
        Ok(())
    })
}

/// Destroy a volume and everything in it, in one transaction: its nodes,
/// placements, content, mounts and locks, then the volume row with its
/// wrapped key, then the pool chunks nothing else references. Other volumes
/// of the file are untouched, and a chunk one of them also holds stays.
///
/// A valid mount on the volume refuses with `MountConflict`, because
/// something may still be using it; `force` deletes anyway, and such a mount
/// is then `MountInvalid` at its next operation. No PIN is asked for (the
/// volume settings ask for none either). There is no undo.
///
/// `Corrupt` means a foreign key refused, which only a damaged file does: a
/// placement or a mount of ANOTHER volume naming one of this volume's nodes.
/// Nothing is changed then; `health_check` names the rows.
pub fn delete_volume(db: &mut Db, volume: &VolumeId, force: bool) -> Result<()> {
    let deleted = db.txn(|db| {
        let p = named_params! { ":volume": volume };
        if db.scalar::<String>(GET_VOLUME, p)?.is_none() {
            return Err(FsError::not_found(format!("no such volume {volume}")));
        }
        if !force && let Some(live) = db.scalar::<MountId>(CHECK_VOLUME_MOUNTED, p)? {
            return Err(FsError::MountConflict {
                msg: "the volume is mounted (unmount it, or force the delete to end \
                      its mounts with it)"
                    .to_owned(),
                conflicting_mount: live.0,
            });
        }
        db.run(DELETE_VOLUME_LOCKS, p)?;
        db.run(DELETE_VOLUME_MOUNTS, p)?;
        db.run(DELETE_VOLUME_EDGES, p)?;
        db.run(UNLINK_ROOT, p)?;
        db.run(DELETE_VOLUME_NODES, p)?;
        db.run(DELETE_VOLUME, p)?;
        db.run(PRUNE_CONTENT_CHUNKS, &[])?;
        Ok(())
    });
    match deleted {
        Ok(()) => {}
        Err(FsError::Sqlite(rusqlite::Error::SqliteFailure(e, _)))
            if e.code == rusqlite::ErrorCode::ConstraintViolation =>
        {
            return Err(FsError::corrupt(format!(
                "something outside volume {volume} still references it; \
                 nothing was deleted (see health_check)"
            )));
        }
        Err(e) => return Err(e),
    }
    db.forget_volume(volume);
    // the connection's cipher belonged to a mount that just ended
    if db.session.as_ref().is_some_and(|s| &s.volume == volume) {
        db.session = None;
        db.cipher = Cipher::identity();
    }
    Ok(())
}

/// Open a mount on a volume, anchored at `opts.at`. Returns the durable id.
///
/// For an encrypted volume the PIN derives `K_u`, unwraps `K_v`, installs
/// the chunk cipher on this connection for the life of the mount, and mints a
/// per-mount token plus a memory-only sealed mount secret (so a re-attach
/// within the process needs only the token and `N_m`, not the PIN); see
/// [`Db::session`]. A wrong PIN is `bad_key`; a PIN on a plain volume, or
/// none on an encrypted one, is `encryption_required`.
pub fn mount(db: &mut Db, volume: &VolumeId, opts: &MountOptions<'_>) -> Result<MountId> {
    db.txn(|db| {
        let crow = volume_crypto(db, volume)?;
        let anchor = resolve(db, &crow.root, opts.at)?.node; // mount point within the volume
        // D-4 admission policy: at most one rw mount per subtree by default.
        // Authorization, not correctness -- ids are safe under arbitrary
        // overlap (D-1/D-2) and entry write locks arbitrate write conflicts --
        // so overlap is a deliberate opt-in, not a workaround.
        if opts.access == Access::Rw && !opts.allow_overlap {
            let clash: Option<MountId> = db.scalar(
                CHECK_RW_OVERLAP,
                named_params! { ":volume": volume, ":anchor": anchor },
            )?;
            if let Some(clash) = clash {
                return Err(FsError::MountConflict {
                    msg: "an rw mount already covers this subtree (pass allow_overlap to stack)"
                        .to_owned(),
                    conflicting_mount: clash.0,
                });
            }
        }
        let now = db.now_ns();
        let expires = opts.ttl_ms.map(|ttl| now + ttl * 1_000_000);
        let mid = MountId(db.gen_id());
        let n_m = crypto::new_mount_nonce(db.rng());
        let created_at = db.now_ns();
        db.run(
            CREATE_MOUNT,
            named_params! {
                ":id": mid,
                ":volume": volume,
                ":mount_point": anchor,
                ":expires_at": expires,
                ":created_at": created_at,
                ":n_m": n_m.as_slice(),
                ":access": opts.access,
                ":principal": opts.principal,
                ":holder": opts.holder,
            },
        )?;
        match crow.enc_mode {
            EncMode::None => {
                if opts.pin.is_some() {
                    return Err(FsError::EncryptionRequired {
                        msg: "volume is not encrypted but a pin was given".into(),
                    });
                }
                db.cipher = Cipher::identity();
                db.session = None;
            }
            mode => {
                let Some(pin) = opts.pin else {
                    return Err(FsError::EncryptionRequired {
                        msg: "volume is encrypted; a pin is required".into(),
                    });
                };
                let h_v = crypto::volume_hash(&volume.0, &crow.root.0);
                let k_u = crypto::derive_unlock_key(pin, &h_v);
                let k_v = crypto::unwrap_volume_key(&k_u, &crow.wrapped_key, &crow.wrap_nonce)
                    .map_err(|_| FsError::BadKey)?;
                db.cipher = Cipher::for_volume(&k_v, &volume.0, mode);
                let token = crypto::new_token(db.rng());
                let (mount_secret, session_nonce) =
                    crypto::seal_mount_secret(&token, &n_m, &k_v, db.rng());
                db.session = Some(Session {
                    mount_id: mid.clone(),
                    volume: volume.clone(),
                    enc_mode: mode,
                    token: Zeroizing::new(token),
                    mount_nonce: n_m,
                    mount_secret: Zeroizing::new(mount_secret),
                    session_nonce,
                });
            }
        }
        // ACC-4: the row was `new` while the mount was being built (anchor,
        // admission, unlock); it is `active` once mount returns. Same
        // transaction, so a failed mount leaves no row in either state.
        db.run(
            SET_MOUNT_STATE,
            named_params! { ":mount": mid, ":state": MountState::Active },
        )?;
        Ok(mid)
    })
}

/// Mark the mount invalid. Lock reclamation is deferred to `prune` (ACC-10).
/// Tears down the session cipher: `K_v` and the sealed mount secret leave
/// memory, so later operations fall back to the identity cipher.
pub fn unmount(db: &mut Db, mount: &MountId) -> Result<()> {
    db.txn(|db| {
        db.run(
            SET_MOUNT_STATE,
            named_params! { ":mount": mount, ":state": MountState::Unmounted },
        )?;
        Ok(())
    })?;
    if db.session.as_ref().is_some_and(|s| &s.mount_id == mount) {
        db.session = None;
        db.cipher = Cipher::identity();
    }
    Ok(())
}

/// Heartbeat: extend (or clear) the lease on a live mount.
pub fn renew_mount(db: &mut Db, mount: &MountId, ttl_ms: Option<i64>) -> Result<MountInfo> {
    db.txn(|db| {
        require_mount(db, mount, false)?;
        let now = db.now_ns();
        let expires = ttl_ms.map(|ttl| now + ttl * 1_000_000);
        db.run(
            RENEW_MOUNT,
            named_params! { ":mount": mount, ":expires_at": expires },
        )?;
        Ok(())
    })?;
    mount_info(db, mount)
}

pub fn mount_info(db: &mut Db, mount: &MountId) -> Result<MountInfo> {
    let (mount_point, row) = db
        .one(GET_MOUNT, named_params! { ":mount": mount }, |r| {
            Ok((
                r.get::<_, NodeId>("mount_point")?,
                MountInfo::from_row(r, None)?,
            ))
        })?
        .ok_or_else(|| FsError::not_found(format!("mount {mount} does not exist")))?;
    let mount_path = abs_path(db, &mount_point)?;
    Ok(MountInfo {
        mount_path: Some(mount_path),
        ..row
    })
}

/// List durable mounts (ACC-1a), optionally scoped to one volume. Reads the
/// raw mount table, so expired mounts appear; retired rows only with
/// `include_unmounted`. A mount whose anchor no longer resolves (ACC-5) is
/// returned with `mount_path: None` rather than aborting the listing.
pub fn list_mounts(
    db: &mut Db,
    volume: Option<&VolumeId>,
    include_unmounted: bool,
) -> Result<Vec<MountInfo>> {
    let rows = db.all(
        LIST_MOUNTS,
        named_params! { ":volume": volume, ":include_unmounted": i64::from(include_unmounted) },
        |r| MountInfo::from_row(r, None),
    )?;
    let mut out = Vec::with_capacity(rows.len());
    for row in rows {
        let mount_path = match abs_path(db, &row.mount_point) {
            Ok(p) => Some(p),
            Err(FsError::NotFound { .. } | FsError::Corrupt { .. }) => None,
            Err(e) => return Err(e),
        };
        out.push(MountInfo { mount_path, ..row });
    }
    Ok(out)
}

// ---------------------------------------------------------------------------
// depth
// ---------------------------------------------------------------------------

struct VolumeCrypto {
    root: NodeId,
    enc_mode: EncMode,
    wrapped_key: Vec<u8>,
    wrap_nonce: Vec<u8>,
}

/// The volume's crypto row, or `not_found` for a missing volume or one with
/// no root yet.
fn volume_crypto(db: &mut Db, volume: &VolumeId) -> Result<VolumeCrypto> {
    let row = db.one(
        GET_VOLUME_CRYPTO,
        named_params! { ":volume": volume },
        |r| {
            let root: Option<NodeId> = r.get("root_node_id")?;
            let mode: String = r.get("enc_mode")?;
            let enc_mode = EncMode::parse(&mode).ok_or_else(|| {
                FsError::corrupt(format!("volume {volume} has enc_mode {mode:?}"))
            })?;
            Ok((
                root,
                enc_mode,
                r.get::<_, Option<Vec<u8>>>("wrapped_key")?,
                r.get::<_, Option<Vec<u8>>>("wrap_nonce")?,
            ))
        },
    )?;
    match row {
        Some((Some(root), enc_mode, wrapped_key, wrap_nonce)) => Ok(VolumeCrypto {
            root,
            enc_mode,
            wrapped_key: wrapped_key.unwrap_or_default(),
            wrap_nonce: wrap_nonce.unwrap_or_default(),
        }),
        _ => Err(FsError::not_found(format!(
            "volume {volume} or its root not found"
        ))),
    }
}

// ---------------------------------------------------------------------------
// depth: tests for delete_volume, which takes the handle and so sits outside
// what a conformance scenario can reach. tests/test_delete_volume.py has the
// same cases under the same names.
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use rusqlite::Connection;

    use super::*;
    use crate::ops;
    use crate::ops::maintenance::tests::Counter;
    use crate::platform::FixedClock;
    use crate::types::{Ownership, WriteMode};

    fn open() -> Db {
        Db::open(
            Connection::open_in_memory().unwrap(),
            FixedClock(1_700_000_000_000_000_000),
            Counter(0),
        )
        .unwrap()
    }

    fn plain(db: &mut Db, name: &str) -> VolumeInfo {
        ops::create_volume(db, Some(name), 4096, None, EncMode::None).unwrap()
    }

    fn rw(db: &mut Db, volume: &VolumeId) -> MountId {
        ops::mount(db, volume, &MountOptions::default()).unwrap()
    }

    fn put(db: &mut Db, mount: &MountId, path: &str, data: &[u8]) {
        ops::create_entry(db, mount, path, Some(data), Ownership::NONE).unwrap();
    }

    fn count(db: &Db, sql: &str) -> i64 {
        db.connection().query_row(sql, [], |r| r.get(0)).unwrap()
    }

    fn names(db: &mut Db) -> Vec<String> {
        ops::list_volumes(db)
            .unwrap()
            .into_iter()
            .filter_map(|v| v.name)
            .collect()
    }

    /// Rows left behind by a deleted volume: any row naming a node that no
    /// longer exists, and any pool chunk nothing references.
    fn orphans(db: &Db) -> i64 {
        [
            ("content", "node_id"),
            ("content_version", "content_id"),
            ("content_commit", "content_id"),
            ("xattr", "node_id"),
            ("lock", "node_id"),
        ]
        .iter()
        .map(|(table, column)| {
            count(
                db,
                &format!(
                    "SELECT count(*) FROM {table} \
                     WHERE {column} NOT IN (SELECT node_id FROM node)"
                ),
            )
        })
        .sum::<i64>()
            + count(
                db,
                "SELECT count(*) FROM content_chunk \
                 WHERE chunk_hash NOT IN (SELECT chunk_hash FROM content_version)",
            )
    }

    /// Two volumes with content: `keep` stays mounted, `gone` is unmounted.
    fn two() -> (Db, VolumeInfo, VolumeInfo, MountId) {
        let mut db = open();
        let keep = plain(&mut db, "keep");
        let gone = plain(&mut db, "gone");
        let keep_mount = rw(&mut db, &keep.id);
        ops::create_container(&mut db, &keep_mount, "/docs", Ownership::NONE).unwrap();
        put(
            &mut db,
            &keep_mount,
            "/docs/kept.txt",
            &b"kept".repeat(3000),
        );
        let m = rw(&mut db, &gone.id);
        ops::create_container(&mut db, &m, "/a", Ownership::NONE).unwrap();
        ops::create_container(&mut db, &m, "/a/b", Ownership::NONE).unwrap();
        put(&mut db, &m, "/a/b/file.bin", &b"gone".repeat(3000));
        ops::write_all(&mut db, &m, "/a/b/file.bin", &b"second version".repeat(900)).unwrap();
        put(&mut db, &m, "/a/removed.txt", b"in the recycle bin");
        ops::remove(&mut db, &m, "/a/removed.txt").unwrap();
        ops::set_xattr(&mut db, &m, "/a/b/file.bin", "user.note", b"x").unwrap();
        ops::unmount(&mut db, &m).unwrap();
        (db, keep, gone, keep_mount)
    }

    #[test]
    fn delete_volume_removes_it_and_leaves_the_other() {
        let (mut db, _keep, gone, keep_mount) = two();
        ops::delete_volume(&mut db, &gone.id, false).unwrap();

        assert_eq!(names(&mut db), ["keep"]);
        for table in ["volume", "node", "edge", "mount"] {
            let left = count(
                &db,
                &format!(
                    "SELECT count(*) FROM {table} WHERE volume_id = '{}'",
                    gone.id.0
                ),
            );
            assert_eq!(left, 0, "{table}");
        }
        assert_eq!(orphans(&db), 0);
        assert!(ops::health_check(&mut db).unwrap().is_empty());
        // the other volume is whole, and still writable through its mount
        assert_eq!(
            ops::read_all(&mut db, &keep_mount, "/docs/kept.txt").unwrap(),
            b"kept".repeat(3000)
        );
        put(&mut db, &keep_mount, "/docs/new.txt", b"after");
        assert_eq!(
            ops::read_all(&mut db, &keep_mount, "/docs/new.txt").unwrap(),
            b"after"
        );
    }

    #[test]
    fn delete_volume_keeps_a_chunk_another_volume_also_holds() {
        let mut db = open();
        let keep = plain(&mut db, "keep");
        let gone = plain(&mut db, "gone");
        let (shared, only_gone) = (vec![b's'; 4096], vec![b'g'; 4096]);
        let keep_mount = rw(&mut db, &keep.id);
        put(&mut db, &keep_mount, "/shared.bin", &shared);
        let m = rw(&mut db, &gone.id);
        put(&mut db, &m, "/shared.bin", &shared);
        put(&mut db, &m, "/own.bin", &only_gone);
        ops::unmount(&mut db, &m).unwrap();
        assert_eq!(count(&db, "SELECT count(*) FROM content_chunk"), 2); // deduplicated

        ops::delete_volume(&mut db, &gone.id, false).unwrap();

        assert_eq!(count(&db, "SELECT count(*) FROM content_chunk"), 1);
        assert_eq!(
            ops::read_all(&mut db, &keep_mount, "/shared.bin").unwrap(),
            shared
        );
    }

    #[test]
    fn delete_volume_refuses_a_mounted_volume_unless_forced() {
        let (mut db, _keep, gone, _) = two();
        let live = rw(&mut db, &gone.id);

        match ops::delete_volume(&mut db, &gone.id, false) {
            Err(FsError::MountConflict {
                conflicting_mount, ..
            }) => assert_eq!(conflicting_mount, live.0),
            other => panic!("expected mount_conflict, got {other:?}"),
        }
        // refused whole: the volume and its content are as they were
        assert_eq!(names(&mut db).len(), 2);
        assert_eq!(
            ops::read_all(&mut db, &live, "/a/b/file.bin").unwrap(),
            b"second version".repeat(900)
        );

        ops::delete_volume(&mut db, &gone.id, true).unwrap();
        assert_eq!(names(&mut db), ["keep"]);
        assert!(matches!(
            ops::list(&mut db, &live, "/"),
            Err(FsError::MountInvalid { .. })
        ));
        assert_eq!(orphans(&db), 0);
    }

    #[test]
    fn delete_volume_ignores_a_retired_or_expired_mount() {
        let mut db = open();
        let retired = plain(&mut db, "retired");
        let m = rw(&mut db, &retired.id);
        ops::unmount(&mut db, &m).unwrap();
        ops::delete_volume(&mut db, &retired.id, false).unwrap();

        // the fixed clock is in the past, so a lease from it has run out
        let expired = plain(&mut db, "expired");
        ops::mount(
            &mut db,
            &expired.id,
            &MountOptions {
                ttl_ms: Some(1),
                ..Default::default()
            },
        )
        .unwrap();
        ops::delete_volume(&mut db, &expired.id, false).unwrap();

        assert!(names(&mut db).is_empty());
    }

    #[test]
    fn delete_volume_forced_takes_an_open_writers_lock_with_it() {
        let (mut db, _keep, gone, _) = two();
        let live = rw(&mut db, &gone.id);
        let mut fd =
            ops::open_write(&mut db, &live, "/a/b/file.bin", WriteMode::Truncate, None).unwrap();
        assert_eq!(count(&db, "SELECT count(*) FROM lock"), 1);

        ops::delete_volume(&mut db, &gone.id, true).unwrap();

        assert_eq!(count(&db, "SELECT count(*) FROM lock"), 0);
        // the lock and the node are gone: nothing is committed
        assert!(fd.close(&mut db).is_err());
        assert_eq!(orphans(&db), 0);
    }

    #[test]
    fn delete_volume_unknown_volume_is_not_found() {
        let mut db = open();
        plain(&mut db, "keep");
        let nowhere = VolumeId("00000000-0000-7000-8000-000000000000".to_owned());
        assert!(matches!(
            ops::delete_volume(&mut db, &nowhere, false),
            Err(FsError::NotFound { .. })
        ));
        assert_eq!(names(&mut db), ["keep"]);
    }

    #[test]
    fn delete_volume_asks_no_pin_and_ends_the_session_cipher() {
        let mut db = open();
        let open_volume = plain(&mut db, "plain");
        let plain_mount = rw(&mut db, &open_volume.id);
        put(&mut db, &plain_mount, "/readme.txt", b"plain text");
        let vault = ops::create_volume(
            &mut db,
            Some("vault"),
            4096,
            Some(b"1234"),
            EncMode::Convergent,
        )
        .unwrap();
        let vault_mount = ops::mount(
            &mut db,
            &vault.id,
            &MountOptions {
                pin: Some(b"1234"),
                ..Default::default()
            },
        )
        .unwrap();
        put(&mut db, &vault_mount, "/secret.txt", b"sealed");
        assert!(db.session.is_some());

        ops::delete_volume(&mut db, &vault.id, true).unwrap();

        assert_eq!(names(&mut db), ["plain"]);
        assert_eq!(count(&db, "SELECT count(*) FROM content_chunk"), 1);
        // the connection held the vault's key; it must not outlive the vault
        assert!(db.session.is_none() && matches!(db.cipher, Cipher::Identity));
        assert_eq!(
            ops::read_all(&mut db, &plain_mount, "/readme.txt").unwrap(),
            b"plain text"
        );
    }

    #[test]
    fn delete_volume_of_the_last_volume_leaves_an_empty_file() {
        let mut db = open();
        let only = plain(&mut db, "only");
        let m = rw(&mut db, &only.id);
        put(&mut db, &m, "/f", b"data");
        ops::unmount(&mut db, &m).unwrap();

        ops::delete_volume(&mut db, &only.id, false).unwrap();

        assert!(names(&mut db).is_empty());
        for table in ["node", "edge", "mount", "lock", "content", "content_chunk"] {
            assert_eq!(
                count(&db, &format!("SELECT count(*) FROM {table}")),
                0,
                "{table}"
            );
        }
        assert!(ops::health_check(&mut db).unwrap().is_empty());
    }

    #[test]
    fn delete_volume_frees_the_name() {
        let mut db = open();
        plain(&mut db, "keep");
        let first = plain(&mut db, "gone");

        ops::delete_volume(&mut db, &first.id, false).unwrap();

        let again = plain(&mut db, "gone");
        assert_ne!(again.id, first.id);
        assert_eq!(names(&mut db).iter().filter(|n| *n == "gone").count(), 1);
        let m = rw(&mut db, &again.id);
        put(&mut db, &m, "/fresh.txt", b"a new volume");
        assert_eq!(
            ops::read_all(&mut db, &m, "/fresh.txt").unwrap(),
            b"a new volume"
        );
    }

    #[test]
    fn delete_volume_on_a_damaged_file_is_corrupt_and_changes_nothing() {
        let (mut db, keep, gone, _) = two();
        // damage: a mount of `keep` anchored on a node that belongs to `gone`
        db.connection()
            .execute(
                "INSERT INTO mount (mount_id, volume_id, mount_point, state, created_at, N_m) \
                 VALUES ('stray', ?1, ?2, 'unmounted', 0, x'00')",
                [&keep.id.0, &gone.root.as_ref().unwrap().0],
            )
            .unwrap();
        let tables = ["volume", "node", "edge", "mount", "content_chunk"];
        let rows = |db: &Db| -> Vec<i64> {
            tables
                .iter()
                .map(|t| count(db, &format!("SELECT count(*) FROM {t}")))
                .collect()
        };
        let before = rows(&db);

        assert!(matches!(
            ops::delete_volume(&mut db, &gone.id, false),
            Err(FsError::Corrupt { .. })
        ));

        assert_eq!(rows(&db), before);
        assert!(db.connection().is_autocommit());
    }
}
