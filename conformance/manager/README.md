# The drive manager's HTTP suite

One suite for both drive managers: the Python one (`manager/`) and the Rust
one (`rust/aloelite-web`). Each test starts a server as a process, sends
HTTP requests and reads the answers, so it holds whichever server answers
to the same behaviour. `manager/api-spec.yaml` describes the routes; this
suite is what makes a second server prove it.

Unlike `scenarios/` and `vectors/` this directory is code, because the
interface it holds is HTTP and a test of it needs a client.

```
pytest conformance/manager                                # the Python server
ALOELITE_WEB=rust/target/debug/aloelite-web \
  pytest conformance/manager                              # the Rust server
```

`ALOELITE_WEB` names the program to start. Unset, the suite runs
`python -m manager.web`. Either takes `--host`, `--port`, `--root` and
`--config`; the suite gives each server a data folder of its own.
