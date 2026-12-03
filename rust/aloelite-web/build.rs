//! Embeds the drive manager's page (manager/ui) in the binary.
//!
//! The page is shared with the Python drive manager and kept as it is: one
//! template and a folder of assets. The template's only Jinja is
//! `{{ url_for('static', filename='X') }}`, which is rendered here, once, to
//! `/static/X`. Anything else in `{{ }}` stops the build, because this server
//! has no template engine to give it meaning.

use std::fmt::Write as _;
use std::path::{Path, PathBuf};
use std::{env, fs};

const UI: &str = "../../manager/ui";
const STATIC_LINK: &str = "{{ url_for('static', filename='";
const STATIC_END: &str = "') }}";

fn main() {
    let ui = Path::new(UI);
    println!("cargo:rerun-if-changed={UI}");
    let template = ui.join("templates/admin.html");
    println!("cargo:rerun-if-changed={}", template.display());
    let page = render(&fs::read_to_string(&template).expect("manager/ui/templates/admin.html"));

    let out = PathBuf::from(env::var("OUT_DIR").unwrap());
    fs::write(out.join("admin.html"), page).unwrap();

    let mut table = String::from("pub static STATIC: &[(&str, &[u8])] = &[\n");
    let dir = ui.join("static");
    let mut names: Vec<_> = fs::read_dir(&dir)
        .expect("manager/ui/static")
        .map(|e| e.unwrap().file_name().into_string().unwrap())
        .collect();
    names.sort();
    for name in names {
        let path = fs::canonicalize(dir.join(&name)).unwrap();
        println!("cargo:rerun-if-changed={}", path.display());
        writeln!(
            table,
            "    ({name:?}, include_bytes!({:?})),",
            path.display().to_string()
        )
        .unwrap();
    }
    table.push_str("];\n");
    fs::write(out.join("static_files.rs"), table).unwrap();
}

fn render(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(at) = rest.find("{{") {
        out.push_str(&rest[..at]);
        let tail = &rest[at..];
        let Some(inner) = tail.strip_prefix(STATIC_LINK) else {
            panic!(
                "admin.html: template syntax this build cannot render: {:.60}",
                tail
            );
        };
        let end = inner.find(STATIC_END).expect("an unterminated url_for");
        out.push_str("/static/");
        out.push_str(&inner[..end]);
        rest = &inner[end + STATIC_END.len()..];
    }
    out.push_str(rest);
    out
}
