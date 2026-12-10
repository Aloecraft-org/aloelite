//! Random-access write state over the engine's `write_ranges`, the port of
//! `fuse.py`'s `_OpenFile`. It buffers only DIRTY byte extents (sorted,
//! non-overlapping), overlays them on ranged reads of committed content, and
//! flushes them all as one atomic `write_ranges` (one version). Memory is
//! bounded by dirty bytes, never by file size.
//!
//! ONE overlay per inode, shared by every rw handle on it (the registry in
//! [`crate::fs`] owns that sharing and the ref count). Per-handle overlays
//! lost writes between concurrent handles and hid unflushed data from a
//! reader on a second fd — the short-read-with-correct-size failure that
//! broke `git push`. One shared overlay makes every handle see one truth.
//!
//! Held by NODE, not by path: the path is looked up at each use, so the
//! overlay follows its file through a rename while open. One that kept the
//! path it was opened by wrote into whatever later took that name, or
//! answered ENOENT once nothing had (issue #96: PostgreSQL renames a WAL
//! segment it still has open, and an fsync error is a PANIC to it).
//!
//! Portable and engine-only (no `fuser`), so it is unit-tested here against
//! an in-memory volume; the live-mount tests exercise it through the kernel.

use aloelite_core::ops;
use aloelite_core::types::{MountId, NodeId, Whence};
use aloelite_core::{Db, Descriptor, Result};

// ---------------------------------------------------------------------------
// surface
// ---------------------------------------------------------------------------
//
// Entry points: Overlay::new, write, read, truncate, flush, size, is_dirty.
// Configurable: DIRTY_FLUSH. No dispatch.

/// Flush a handle's dirty extents once they reach this many bytes, so a large
/// random-write pass does not grow the buffer without bound. Matches
/// `fuse.py`'s `_DIRTY_FLUSH`.
pub const DIRTY_FLUSH: usize = 32 << 20;

/// The shared dirty-extent state for one inode.
#[derive(Debug)]
pub struct Overlay {
    node: NodeId,
    /// Open rw handle count; the registry drops the overlay at zero.
    pub refs: u32,
    /// Committed size overlaid with pending extents (max seen).
    size: u64,
    /// Dirty extents, sorted by offset, non-overlapping, non-adjacent.
    extents: Vec<(u64, Vec<u8>)>,
    dirty: usize,
}

impl Overlay {
    /// Open the overlay for `node`; its starting size is the committed size.
    pub fn new(db: &mut Db, mount: &MountId, node: NodeId) -> Result<Overlay> {
        let size = ops::stat_by_id(db, mount, &node)?.size.unwrap_or(0) as u64;
        Ok(Overlay {
            node,
            refs: 0,
            size,
            extents: Vec::new(),
            dirty: 0,
        })
    }

    /// The overlaid size: committed size plus any pending extension.
    pub fn size(&self) -> u64 {
        self.size
    }

    /// Whether anything is buffered and not yet flushed.
    pub fn is_dirty(&self) -> bool {
        self.dirty > 0
    }

    /// Buffer `data` at `off`, coalescing with any touching extent; flushes
    /// if the dirty total crosses [`DIRTY_FLUSH`]. Returns bytes accepted.
    pub fn write(&mut self, db: &mut Db, mount: &MountId, off: u64, data: &[u8]) -> Result<usize> {
        self.insert(off, data);
        if self.dirty >= DIRTY_FLUSH {
            self.flush(db, mount)?;
        }
        Ok(data.len())
    }

    /// Read `[off, off+n)`: committed content from the engine with the dirty
    /// extents overlaid, clamped to the overlaid size. Short at EOF.
    pub fn read(&self, db: &mut Db, mount: &MountId, off: u64, n: usize) -> Result<Vec<u8>> {
        let end = (off + n as u64).min(self.size);
        if end <= off {
            return Ok(Vec::new());
        }
        let mut base = vec![0u8; (end - off) as usize];
        let committed = ops::stat_by_id(db, mount, &self.node)?.size.unwrap_or(0) as u64;
        // depth: committed bytes underneath, only where the read predates EOF
        if off < committed {
            let want = (end.min(committed) - off) as usize;
            let path = ops::path_of(db, mount, &self.node)?;
            let mut r: Descriptor = ops::open_read(db, mount, &path)?;
            r.seek(db, off as i64, Whence::Set)?;
            let got = r.read(db, Some(want))?;
            r.close(db)?;
            base[..got.len()].copy_from_slice(&got);
        }
        // depth: dirty extents on top, from the last one starting at or
        // before `off` up to the first starting at or past `end`
        let first = self
            .extents
            .partition_point(|(lo, _)| *lo <= off)
            .saturating_sub(1);
        for (elo, b) in &self.extents[first..] {
            if *elo >= end {
                break;
            }
            let ehi = elo + b.len() as u64;
            if ehi <= off {
                continue;
            }
            let s = (*elo).max(off);
            let e = ehi.min(end);
            base[(s - off) as usize..(e - off) as usize]
                .copy_from_slice(&b[(s - elo) as usize..(e - elo) as usize]);
        }
        Ok(base)
    }

    /// Flush pending extents, then truncate committed content to `new_size`.
    pub fn truncate(&mut self, db: &mut Db, mount: &MountId, new_size: u64) -> Result<()> {
        self.flush(db, mount)?;
        let path = ops::path_of(db, mount, &self.node)?;
        ops::truncate(db, mount, &path, new_size)?;
        self.size = new_size;
        Ok(())
    }

    /// Commit every dirty extent in ONE `write_ranges` — one transaction and
    /// one content version per flush/fsync, however scattered the writes —
    /// and clear the buffer only once it has landed, so a refused commit
    /// leaves the dirty bytes in place rather than half of them committed.
    /// Idempotent: a second flush (another handle's release) is a no-op.
    pub fn flush(&mut self, db: &mut Db, mount: &MountId) -> Result<()> {
        if !self.extents.is_empty() {
            let ranges: Vec<(u64, &[u8])> = self
                .extents
                .iter()
                .map(|(lo, b)| (*lo, b.as_slice()))
                .collect();
            let path = ops::path_of(db, mount, &self.node)?;
            ops::write_ranges(db, mount, &path, &ranges)?;
        }
        self.extents.clear();
        self.dirty = 0;
        Ok(())
    }

    // -----------------------------------------------------------------------
    // depth: extent bookkeeping — fold every touching (overlapping OR
    // adjacent) extent into the new bytes, keep the list sorted. The same
    // algorithm as `_OpenFile.write`: a binary search finds the touching run,
    // the first extent grows in place when the write starts inside or right
    // after it, and only the run is spliced. Cost is the bytes written plus a
    // search, never the extent count or the size of the extent extended
    // (issue #96: rebuilding the list and copying the extended extent per
    // write was quadratic under a database load).
    // -----------------------------------------------------------------------
    fn insert(&mut self, off: u64, data: &[u8]) {
        if data.is_empty() {
            return;
        }
        let new_lo = off;
        let new_hi = off + data.len() as u64;
        let ext = &mut self.extents;
        // i: first extent ending at or past new_lo; j: one past the last
        // extent starting at or before new_hi.
        let mut i = ext.partition_point(|(lo, _)| *lo <= new_lo);
        if i > 0 {
            let (lo, b) = &ext[i - 1];
            if lo + b.len() as u64 >= new_lo {
                i -= 1;
            }
        }
        let j = i + ext[i..].partition_point(|(lo, _)| *lo <= new_hi);
        if i == j {
            ext.insert(i, (new_lo, data.to_vec()));
            self.dirty += data.len();
        } else {
            self.dirty -= ext[i..j].iter().map(|(_, b)| b.len()).sum::<usize>();
            let (lo, mut buf, rest) = if ext[i].0 <= new_lo {
                let (lo, mut buf) = std::mem::take(&mut ext[i]);
                let at = (new_lo - lo) as usize;
                let keep = buf.len().max(at + data.len());
                buf.resize(keep, 0);
                buf[at..at + data.len()].copy_from_slice(data);
                (lo, buf, i + 1..j)
            } else {
                (new_lo, data.to_vec(), i..j)
            };
            for (s, b) in &ext[rest] {
                // Only the last of these can reach past new_hi.
                let e = s + b.len() as u64;
                if e > new_hi {
                    buf.extend_from_slice(&b[(new_hi - s) as usize..]);
                }
            }
            self.dirty += buf.len();
            ext.splice(i..j, std::iter::once((lo, buf)));
        }
        self.size = self.size.max(new_hi);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use aloelite_core::crypto::EncMode;
    use aloelite_core::ops::MountOptions;
    use ego_platform::entropy::SystemEntropy;
    use rusqlite::Connection;

    fn engine() -> (Db, MountId) {
        let conn = Connection::open_in_memory().unwrap();
        let mut db = Db::open(conn, aloelite_store::clock::system_clock(), SystemEntropy).unwrap();
        let vol = ops::create_volume(&mut db, Some("v"), 64, None, EncMode::Convergent).unwrap();
        let mount = ops::mount(&mut db, &vol.id, &MountOptions::default()).unwrap();
        (db, mount)
    }

    #[test]
    fn disjoint_writes_zero_fill_the_gap() {
        let (mut db, m) = engine();
        ops::create_entry(
            &mut db,
            &m,
            "/f",
            Some(b""),
            aloelite_core::types::Ownership::NONE,
        )
        .unwrap();
        let node = ops::stat(&mut db, &m, "/f").unwrap().id;
        let mut ov = Overlay::new(&mut db, &m, node).unwrap();
        ov.write(&mut db, &m, 0, &[b'X'; 100]).unwrap();
        ov.write(&mut db, &m, 200, &[b'Y'; 100]).unwrap();
        assert_eq!(ov.size(), 300);
        let got = ov.read(&mut db, &m, 0, 400).unwrap();
        let mut want = vec![b'X'; 100];
        want.extend(std::iter::repeat_n(0u8, 100));
        want.extend(std::iter::repeat_n(b'Y', 100));
        assert_eq!(got, want);
    }

    #[test]
    fn overlapping_writes_coalesce_into_one_extent() {
        let (mut db, m) = engine();
        ops::create_entry(
            &mut db,
            &m,
            "/f",
            Some(b""),
            aloelite_core::types::Ownership::NONE,
        )
        .unwrap();
        let node = ops::stat(&mut db, &m, "/f").unwrap().id;
        let mut ov = Overlay::new(&mut db, &m, node).unwrap();
        ov.write(&mut db, &m, 0, b"AAAAA").unwrap();
        ov.write(&mut db, &m, 3, b"BBBBB").unwrap(); // overlaps at 3-4, extends to 8
        assert_eq!(ov.read(&mut db, &m, 0, 8).unwrap(), b"AAABBBBB");
        // adjacency (an extent ending exactly where the next begins) merges too
        ov.write(&mut db, &m, 8, b"CC").unwrap();
        assert_eq!(ov.read(&mut db, &m, 0, 10).unwrap(), b"AAABBBBBCC");
    }

    #[test]
    fn a_read_overlays_dirty_bytes_on_committed_content() {
        let (mut db, m) = engine();
        ops::create_entry(
            &mut db,
            &m,
            "/f",
            Some(b"0123456789"),
            aloelite_core::types::Ownership::NONE,
        )
        .unwrap();
        let node = ops::stat(&mut db, &m, "/f").unwrap().id;
        let mut ov = Overlay::new(&mut db, &m, node).unwrap();
        ov.write(&mut db, &m, 4, b"AB").unwrap();
        assert_eq!(ov.read(&mut db, &m, 0, 10).unwrap(), b"0123AB6789");
        // and reading past committed EOF into a dirty extension zero-gaps
        ov.write(&mut db, &m, 12, b"Z").unwrap();
        assert_eq!(ov.read(&mut db, &m, 10, 3).unwrap(), b"\0\0Z");
    }

    #[test]
    fn flush_commits_extents_and_is_idempotent() {
        let (mut db, m) = engine();
        ops::create_entry(
            &mut db,
            &m,
            "/f",
            Some(b""),
            aloelite_core::types::Ownership::NONE,
        )
        .unwrap();
        let node = ops::stat(&mut db, &m, "/f").unwrap().id;
        let mut ov = Overlay::new(&mut db, &m, node).unwrap();
        ov.write(&mut db, &m, 0, b"committed").unwrap();
        assert!(ov.is_dirty());
        ov.flush(&mut db, &m).unwrap();
        assert!(!ov.is_dirty());
        ov.flush(&mut db, &m).unwrap(); // no-op
        assert_eq!(ops::read_all(&mut db, &m, "/f").unwrap(), b"committed");
    }

    #[test]
    fn a_flush_of_scattered_extents_is_one_version() {
        // A database checkpoint: many small writes far apart, then one fsync.
        // Each extent used to land as its own write_range, so its own version.
        let (mut db, m) = engine();
        ops::create_entry(
            &mut db,
            &m,
            "/f",
            Some(&[b'.'; 64 << 10]),
            aloelite_core::types::Ownership::NONE,
        )
        .unwrap();
        let before = ops::stat(&mut db, &m, "/f").unwrap().version;
        let node = ops::stat(&mut db, &m, "/f").unwrap().id;
        let mut ov = Overlay::new(&mut db, &m, node).unwrap();
        for i in 0..200u64 {
            ov.write(&mut db, &m, i * 300, b"W").unwrap();
        }
        ov.flush(&mut db, &m).unwrap();
        let after = ops::stat(&mut db, &m, "/f").unwrap().version;
        assert_eq!(after, before.map(|v| v + 1));
        let got = ops::read_all(&mut db, &m, "/f").unwrap();
        assert!((0..200).all(|i| got[i * 300] == b'W'));
        assert_eq!(got.iter().filter(|&&b| b == b'W').count(), 200);
    }

    #[test]
    fn random_writes_match_a_plain_buffer_and_keep_the_extents_canonical() {
        // Every merge case (inside, overlapping either end, adjacent,
        // spanning several extents, past EOF) against a Vec<u8> model.
        // Mirrors the same test in tests/test_fuse_overlay.py.
        let (mut db, m) = engine();
        ops::create_entry(
            &mut db,
            &m,
            "/f",
            Some(b""),
            aloelite_core::types::Ownership::NONE,
        )
        .unwrap();
        let node = ops::stat(&mut db, &m, "/f").unwrap().id;
        let mut ov = Overlay::new(&mut db, &m, node).unwrap();
        let mut model: Vec<u8> = Vec::new();
        let mut seed = 96u64;
        let mut next = move || {
            seed = seed
                .wrapping_mul(6364136223846793005)
                .wrapping_add(1442695040888963407);
            seed >> 33
        };
        for _ in 0..3000 {
            let off = next() % (1 << 16);
            let len = [1usize, 7, 512, 4096][(next() % 4) as usize];
            let data = vec![next() as u8; len];
            ov.write(&mut db, &m, off, &data).unwrap();
            let end = off as usize + len;
            if model.len() < end {
                model.resize(end, 0);
            }
            model[off as usize..end].copy_from_slice(&data);
            assert!(
                ov.extents
                    .windows(2)
                    .all(|w| w[0].0 + (w[0].1.len() as u64) < w[1].0)
            );
            assert_eq!(
                ov.dirty,
                ov.extents.iter().map(|(_, b)| b.len()).sum::<usize>()
            );
        }
        assert_eq!(ov.size(), model.len() as u64);
        for _ in 0..200 {
            let off = (next() as usize) % model.len();
            let want = &model[off..(off + 9000).min(model.len())];
            assert_eq!(ov.read(&mut db, &m, off as u64, 9000).unwrap(), want);
        }
        ov.flush(&mut db, &m).unwrap();
        assert_eq!(ops::read_all(&mut db, &m, "/f").unwrap(), model);
    }

    #[test]
    fn a_database_load_costs_no_more_per_write_as_extents_pile_up() {
        // Issue #96: rebuilding the extent list and copying the extended
        // extent on every write was quadratic under pgbench's load. The bound
        // is loose on purpose; the old overlay was far past it in debug.
        let (mut db, m) = engine();
        ops::create_entry(
            &mut db,
            &m,
            "/f",
            Some(b""),
            aloelite_core::types::Ownership::NONE,
        )
        .unwrap();
        let node = ops::stat(&mut db, &m, "/f").unwrap().id;
        let mut ov = Overlay::new(&mut db, &m, node).unwrap();
        let page = [b'p'; 8192];
        let t0 = std::time::Instant::now();
        for i in 0..1500u64 {
            ov.write(&mut db, &m, 2 * i * 8192, &page).unwrap(); // every other page
        }
        for i in 0..2000u64 {
            ov.write(&mut db, &m, (4000 + i) * 8192, &page).unwrap(); // one growing run
        }
        assert!(t0.elapsed() < std::time::Duration::from_secs(5));
        assert_eq!(ov.extents.len(), 1501);
        assert_eq!(ov.dirty, 3500 * 8192);
    }

    #[test]
    fn truncate_flushes_then_shrinks() {
        let (mut db, m) = engine();
        ops::create_entry(
            &mut db,
            &m,
            "/f",
            Some(b"0123456789"),
            aloelite_core::types::Ownership::NONE,
        )
        .unwrap();
        let node = ops::stat(&mut db, &m, "/f").unwrap().id;
        let mut ov = Overlay::new(&mut db, &m, node).unwrap();
        ov.write(&mut db, &m, 2, b"XY").unwrap();
        ov.truncate(&mut db, &m, 4).unwrap();
        assert_eq!(ov.size(), 4);
        assert_eq!(ops::read_all(&mut db, &m, "/f").unwrap(), b"01XY");
    }
}
