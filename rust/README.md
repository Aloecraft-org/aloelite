# aloelite-rs

The Rust implementation of the Aloelite Mount API. One workspace, nine
crates, four targets. `doc/RUST_PORT.md` is the plan; `doc/DECISIONS.md` D-7 is the
storage decision this layout follows from.

```
aloelite-core/          the engine. compiles to every target with zero cfg
aloelite-api/           the Mount API dispatched by name, over any value type.
                        the table every frontend shares. zero cfg too
aloelite-store/         how a connection is opened: file / memory+blob / OPFS
aloelite-conformance/   conformance/ scenarios + vectors, under cargo test and
                        wasm-bindgen-test alike
aloelite-fuse/          Linux FUSE daemon (fuser). native only
aloelite-wasm/          browser surface. Dedicated Worker, volume in OPFS
aloelite-extism/        the Extism plug-in: the Mount API over MessagePack,
                        in a sandbox, from any language. wasm32-wasip1
aloelite-cli/           the aloelite command. native + wasm32-wasip2
aloelite-web/           the drive manager's server, started by `aloelite web`.
                        native only
```

| target | crates |
|---|---|
| native | all nine |
| `wasm32-wasip1` | core, api, extism |
| `wasm32-wasip2` | core, api, store, conformance, cli |
| `wasm32-unknown-unknown` | core, api, store, conformance, wasm |

`aloelite-postgres/`, `aloelite-mariadb/` and `aloelite-mssql/` are three
more, outside that layout: a volume store in PostgreSQL, MariaDB or SQL
Server behind `aloelite-core`'s `Backend`. Native only; the CLI links them
on native and nothing that builds for a wasm target depends on them.

The two WASI targets are not a choice anyone deferred: Extism instantiates
core modules over wasmtime's preview-1 layer and cannot load a component,
and the CLI is a component. One wasi-sdk serves both.

## The one rule

`aloelite-core` compiles to all three targets with zero `cfg`, performs no
I/O of its own, and never asks which platform it is on. CI checks it on every
push (`.github/workflows/main.yml`, job `rust`). Anything that cannot meet
that bar is a different crate.

`aloelite-api` meets it too, and for the same reason: which operations exist
and what each takes is the spec's business, not the platform's. A frontend is
then the part that is genuinely about its own world -- two traits over its
value type, and whatever wrapper its callers expect.

## Build

```sh
cargo check                                                    # native, everything
cargo check -p aloelite-core -p aloelite-api -p aloelite-store \
  --target wasm32-unknown-unknown                              # the rule, checked
cargo check -p aloelite-core -p aloelite-api -p aloelite-store --target wasm32-wasip2
cargo test                                                     # native
cargo test -p aloelite-conformance -p aloelite-api -p aloelite-store -p aloelite-wasm \
  --target wasm32-unknown-unknown                              # in Firefox, headless
cargo build -p aloelite-wasm --target wasm32-unknown-unknown --release
wasm-bindgen --target web --typescript --out-dir pkg \
  target/wasm32-unknown-unknown/release/aloelite_wasm.wasm      # the ES module a page imports
cargo build -p aloelite-cli --target wasm32-wasip2 --release
wasmtime run --dir=.::/work \
  target/wasm32-wasip2/release/aloelite.wasm -f /work/notebook.fs ls /   # the CLI as a WASI component
cargo build -p aloelite-extism --target wasm32-wasip1 --release          # the Extism plug-in
cargo run --release --manifest-path aloelite-extism/harness/Cargo.toml -- \
  target/wasm32-wasip1/release/aloelite_extism.wasm "$(mktemp -d)"       # ...driven by a real host
```

Both WASI targets need wasi-sdk's clang, through the three `CC_`/`AR_`/
`CFLAGS_` variables `.cargo/config.toml` names — once per target triple,
since cc-rs keys them that way.

The wasm test run needs `wasm-bindgen-test-runner` at **exactly** the
`wasm-bindgen` version in `Cargo.lock` — the bindgen schema is unstable and
the runner refuses a mismatch. The devcontainer pins it; CI reads it from the
lockfile.

Without Firefox, Chromium works too. The runner treats any stderr from the
WebDriver binary as a failed start, and chromedriver prints an IPv6 warning
in containers without IPv6, so silence it:

```sh
CHROMEDRIVER=/path/to/chromedriver CHROMEDRIVER_ARGS=--silent \
  cargo test -p aloelite-conformance -p aloelite-api -p aloelite-store -p aloelite-wasm \
    --target wasm32-unknown-unknown
```

A `webdriver.json` next to the crate can point at a Chrome binary
(`{"goog:chromeOptions": {"binary": "..."}}`); the runner adds `headless`
and `no-sandbox` itself.

## Status

`aloelite-core` implements the whole Mount API and passes the conformance
suite natively and in a browser: 94 scenarios, every harness, every vector.
`aloelite-store` opens a connection three ways — a file, a memory image
checkpointed to a `BlobStore` blob, and the browser's OPFS pool — and each
is tested where it runs. `aloelite-wasm` is the browser surface over them:
`Fs.call(op, args)`, the Worker protocol, and the OPFS pool with its Web
Lock; `aloelite-wasm/README.md` has the page-side snippet. `aloelite-fuse`
mounts a volume as a Linux directory over `fuser`, re-establishing
`doc/COMPATIBILITY.md` on a live kernel mount (`aloelite-fuse/README.md`).
`aloelite-cli` is the `aloelite` command, to the contract in
`aloelite/config/cli.yaml` that the Python command is held to as well; it
runs natively and as a WASI component (`aloelite-cli/README.md`). All six
crates are done. `doc/RUST_PORT.md` "Standing" has the detail.
