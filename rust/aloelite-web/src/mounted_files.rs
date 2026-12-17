//! The files routes for a volume mounted on the host: the same answers as
//! files.rs, read and written through the volume's mountpoint, so they
//! take exactly the path every other program on the host takes. A path
//! with `..` in it is refused; nothing leaves the mountpoint.
//!
//! Entry points (files.rs hands a request here when `root_of` finds a
//! mount):
//!   root_of(app, vid)                the mountpoint of a host-mounted volume
//!   list, download, upload, mkdir, remove, transfer
//!
//! Configurable values: none (files::STREAM_CHUNK sizes the pieces).
//!
//! Fan-out: none.

use std::path::{Path, PathBuf};

use axum::body::{Body, Bytes};
use axum::extract::multipart::Field;
use axum::http::{HeaderValue, StatusCode, header};
use axum::response::Response;
use serde_json::{Value, json};
use tokio::io::{AsyncReadExt, AsyncSeekExt, AsyncWriteExt};

use crate::app::{App, FRONTEND_FUSE, Req, blocking, empty, error, json};
use crate::files::{STREAM_CHUNK, byte_range, if_range_holds, inline_type};

/// Where a volume mounted on the host is, or None when it is not.
pub fn root_of(app: &App, vid: &str) -> Option<PathBuf> {
    let rec = app.store.get(vid)?;
    if !rec.mounted || rec.frontend.as_deref() != Some(FRONTEND_FUSE) {
        return None;
    }
    let mp = rec.mountpoint?;
    let trimmed = mp.trim_end_matches('/');
    Some(PathBuf::from(if trimmed.is_empty() {
        "/"
    } else {
        trimmed
    }))
}

pub async fn list(root: PathBuf, req: &Req) -> Response {
    let Some(p) = safe_join(&root, req.arg("path")) else {
        return error(400, "bad path");
    };
    blocking(move || {
        if !p.is_dir() {
            return error(404, "not a directory");
        }
        let Ok(dir) = std::fs::read_dir(&p) else {
            return error(404, "not a directory");
        };
        let mut names: Vec<String> = dir
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        names.sort();
        let out: Vec<Value> = names
            .into_iter()
            .filter_map(|name| {
                // raced with a delete: left out
                let meta = std::fs::metadata(p.join(&name)).ok()?;
                Some(json!({
                    "name": name,
                    "type": if meta.is_dir() { "dir" } else { "file" },
                    "size": meta.len(),
                    "mtime": mtime(&meta),
                }))
            })
            .collect();
        json(200, Value::Array(out))
    })
    .await
}

pub async fn download(root: PathBuf, req: &Req) -> Response {
    let Some(p) = safe_join(&root, req.arg("path")) else {
        return error(400, "bad path");
    };
    if !tokio::fs::metadata(&p).await.is_ok_and(|m| m.is_file()) {
        return error(404, "not a file");
    }
    let Ok(mut file) = tokio::fs::File::open(&p).await else {
        return error(404, "not a file");
    };
    let Ok(meta) = file.metadata().await else {
        return error(404, "not a file");
    };
    let size = meta.len();
    let tag = format!("\"{}-{}\"", mtime_ns(&meta), size);
    let mut rng = match byte_range(req.header("range"), size) {
        Ok(r) => r,
        Err(()) => {
            let mut r = error(416, "unsatisfiable range");
            if let Ok(v) = HeaderValue::from_str(&format!("bytes */{size}")) {
                r.headers_mut().insert(header::CONTENT_RANGE, v);
            }
            return r;
        }
    };
    if rng.is_some() && !if_range_holds(req.header("if-range"), &tag) {
        rng = None;
    }
    let (start, end) = rng.unwrap_or((0, size.saturating_sub(1)));
    let length = if size == 0 { 0 } else { end - start + 1 };
    if start > 0 && file.seek(std::io::SeekFrom::Start(start)).await.is_err() {
        return error(500, "the file could not be read");
    }
    let name = p
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default();
    let inline = matches!(req.arg("inline"), Some("1" | "true"));
    let stream = futures::stream::unfold((file, length), |(mut f, left)| async move {
        if left == 0 {
            return None;
        }
        let mut buf = vec![0u8; STREAM_CHUNK.min(left as usize)];
        match f.read(&mut buf).await {
            Ok(0) | Err(_) => None,
            Ok(n) => {
                buf.truncate(n);
                Some((
                    Ok::<_, std::io::Error>(Bytes::from(buf)),
                    (f, left - n as u64),
                ))
            }
        }
    });
    let mut r = Response::new(Body::from_stream(stream));
    if rng.is_some() {
        *r.status_mut() = StatusCode::PARTIAL_CONTENT;
    }
    let ctype = if inline {
        inline_type(&name)
    } else {
        "application/octet-stream".into()
    };
    let disp = if inline { "inline" } else { "attachment" };
    let mut headers = vec![
        (header::CONTENT_TYPE, ctype),
        (header::CONTENT_LENGTH, length.to_string()),
        (
            header::CONTENT_DISPOSITION,
            format!("{disp}; filename=\"{name}\""),
        ),
        (header::ACCEPT_RANGES, "bytes".into()),
        (header::ETAG, tag),
        (header::CACHE_CONTROL, "no-store".into()),
    ];
    if rng.is_some() {
        headers.push((header::CONTENT_RANGE, format!("bytes {start}-{end}/{size}")));
    }
    for (k, v) in headers {
        if let Ok(v) = HeaderValue::from_str(&v) {
            r.headers_mut().insert(k, v);
        }
    }
    r
}

/// One file of an upload, already named by files::upload, written into the
/// folder `?path=` names. A file cut short is removed.
pub async fn upload(
    root: PathBuf,
    req: &Req,
    name: &str,
    mut field: Field<'_>,
) -> Result<(), Response> {
    let Some(dir) = safe_join(&root, req.arg("path")) else {
        return Err(error(400, "bad path"));
    };
    if !tokio::fs::metadata(&dir).await.is_ok_and(|m| m.is_dir()) {
        return Err(error(404, "not a directory"));
    }
    let target = dir.join(name);
    let Ok(mut out) = tokio::fs::File::create(&target).await else {
        return Err(error(500, "the file could not be written"));
    };
    loop {
        match field.chunk().await {
            Ok(Some(chunk)) => {
                if out.write_all(&chunk).await.is_err() {
                    return Err(error(500, "the file could not be written"));
                }
            }
            Ok(None) => break,
            Err(_) => {
                drop(out);
                let _ = tokio::fs::remove_file(&target).await;
                return Err(error(400, "the upload ended before its end"));
            }
        }
    }
    if out.flush().await.is_err() || out.sync_all().await.is_err() {
        return Err(error(500, "the file could not be written"));
    }
    Ok(())
}

pub async fn mkdir(root: PathBuf, req: &Req) -> Response {
    let Some(p) = safe_join(&root, req.arg("path")) else {
        return error(400, "bad path");
    };
    blocking(move || {
        if p == root {
            return error(400, "path is required");
        }
        if p.exists() {
            return error(409, "already exists");
        }
        if let Err(e) = std::fs::create_dir_all(&p) {
            return error(500, format!("mkdir: {e}"));
        }
        let rel = p
            .strip_prefix(&root)
            .map(|r| r.to_string_lossy().into_owned());
        json(
            201,
            json!({"path": format!("/{}", rel.unwrap_or_default())}),
        )
    })
    .await
}

pub async fn remove(root: PathBuf, req: &Req) -> Response {
    let Some(p) = safe_join(&root, req.arg("path")) else {
        return error(400, "bad path");
    };
    blocking(move || {
        if p == root {
            return error(400, "refusing to delete the volume root");
        }
        let done = if p.is_dir() {
            std::fs::remove_dir_all(&p)
        } else if p.is_file() {
            std::fs::remove_file(&p)
        } else {
            return error(404, "no such file");
        };
        match done {
            Ok(()) => empty(204),
            Err(e) => error(500, format!("delete: {e}")),
        }
    })
    .await
}

pub async fn transfer(root: PathBuf, op: String, src: String, dst: String) -> Response {
    let (Some(ps), Some(pd)) = (safe_join(&root, Some(&src)), safe_join(&root, Some(&dst))) else {
        return error(400, "bad path");
    };
    if ps == root {
        return error(400, "bad path");
    }
    blocking(move || {
        if !ps.exists() {
            return error(404, "no such file");
        }
        if pd.exists() {
            return error(409, "destination exists");
        }
        let done = if op == "copy" {
            copy_tree(&ps, &pd)
        } else {
            std::fs::rename(&ps, &pd)
        };
        match done {
            Ok(()) => json(200, json!({"src": src, "dst": dst})),
            Err(e) => error(500, format!("{op}: {e}")),
        }
    })
    .await
}

// depth: paths and copies

/// `rel` under `root`, or None when it would climb out of it.
fn safe_join(root: &Path, rel: Option<&str>) -> Option<PathBuf> {
    let rel = rel.unwrap_or("/").replace('\\', "/");
    let mut out = root.to_path_buf();
    for part in rel.split('/').filter(|p| !p.is_empty() && *p != ".") {
        if part == ".." {
            return None;
        }
        out.push(part);
    }
    Some(out)
}

fn copy_tree(from: &Path, to: &Path) -> std::io::Result<()> {
    if from.is_dir() {
        std::fs::create_dir(to)?;
        for entry in std::fs::read_dir(from)? {
            let entry = entry?;
            copy_tree(&entry.path(), &to.join(entry.file_name()))?;
        }
        Ok(())
    } else {
        std::fs::copy(from, to).map(|_| ())
    }
}

fn mtime(meta: &std::fs::Metadata) -> f64 {
    mtime_ns(meta) as f64 / 1e9
}

fn mtime_ns(meta: &std::fs::Metadata) -> u128 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_path_stays_under_the_mountpoint() {
        let root = Path::new("/mnt/v");
        assert_eq!(
            safe_join(root, Some("/a/./b")),
            Some(PathBuf::from("/mnt/v/a/b"))
        );
        assert_eq!(safe_join(root, None), Some(root.to_path_buf()));
        assert_eq!(safe_join(root, Some("/a/../../etc")), None);
        assert_eq!(safe_join(root, Some("a\\..\\x")), None);
    }
}
