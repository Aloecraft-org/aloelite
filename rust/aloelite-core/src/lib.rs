//! The Aloelite engine.
//!
//! This crate is the Rust implementation of `aloelite/config/mount-api.yaml`:
//! the schema (`aloelite/sql/schema.sql`), the sixty templates
//! (`aloelite/config/sql-templates.yaml`), the host-side id mint (D-1/D-2),
//! the ENC-2 key ladder, path resolution, and every operation the Mount API
//! declares. It is the oracle's twin — `conformance/` is what proves the two
//! agree.
//!
//! **The rule this crate lives by:** it compiles to native, `wasm32-wasip2`
//! and `wasm32-unknown-unknown` with zero `cfg`. It performs no I/O of its
//! own: it takes a `rusqlite::Connection` that something else opened (or a
//! [`backend::Backend`] over another database), a clock, and an entropy
//! source, and it never asks what platform it is on.
//! Anything that cannot meet that bar belongs in another crate. CI checks it
//! on every push.
//!
//! See doc/RUST_PORT.md for the plan and what exists.

pub mod backend;
pub mod content;
pub mod crypto;
pub mod db;
pub mod descriptor;
pub mod errors;
pub mod ids;
pub mod keyrecord;
pub mod ops;
pub mod pack;
pub mod platform;
pub mod records;
pub mod resolve;
pub mod sqlite;
pub mod templates;
pub mod types;

pub use db::Db;
pub use descriptor::Descriptor;
pub use errors::{FsError, Result};
