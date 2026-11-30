#!/usr/bin/env bash
# Run the drive manager from this checkout, and keep it on the newest commit
# of a branch: when the branch moves on origin, pull it and restart.
#
#   script/dev-manager.sh                    # follow the branch checked out
#   BRANCH=dev PORT=8090 script/dev-manager.sh
#
# What a person may set:
#   BRANCH  the branch to follow (default: the one that is checked out)
#   PORT    where the page is served (default 8080)
#   ROOT    the data directory (default ~/.aloelite-dev, so the drives in
#           ~/.aloelite are left alone)
#   EVERY   seconds between two looks at origin (default 15)
#   VENV    the virtual environment the drive manager runs in (default
#           .venv in the checkout)
#   PYTHON  the interpreter that environment is made with (python3)
#
# Anything after the script's name goes to the drive manager as it is
# (--webdav, --config PATH, --mount-dir ~/mounts, ...). With --mount-dir or
# --fuse among them the FUSE extra is installed too, which builds pyfuse3
# and so needs the host's fuse3 headers. The checkout is installed into the
# environment, which is made if it is not there, whenever the drive manager
# cannot be imported from it: on the first run, and in an environment that
# was there already without it. An environment without pip (one from `uv
# venv`) is installed into with uv, or given pip where there is no uv. A
# pull that changes pyproject.toml installs it again. A pull that cannot
# fast-forward (local commits, edited files) is said and skipped, and the
# drive manager keeps running what is there. A drive manager that stops
# within QUICK seconds of its start is not started again until the branch
# moves: the same commit would stop the same way.
# Reload the page after an update: the browser does not know.
set -euo pipefail

BRANCH="${BRANCH:-}"
PORT="${PORT:-8080}"
ROOT="${ROOT:-$HOME/.aloelite-dev}"
EVERY="${EVERY:-15}"
PYTHON="${PYTHON:-python3}"

cd "$(dirname "$0")/.."
[ -n "$BRANCH" ] || BRANCH="$(git rev-parse --abbrev-ref HEAD)"
VENV="${VENV:-.venv}"
QUICK=$((EVERY + 5))
SERVER=""
STARTED=0
# What is installed, and what must import: the FUSE extra when the drive
# manager is asked to mount.
WHAT="."
NEEDS="import manager.api"
for arg in "$@"; do
  case "$arg" in
    --fuse | --mount-dir | --mount-dir=*)
      WHAT=".[fuse]"
      NEEDS="import manager.api, pyfuse3"
      ;;
  esac
done

say() { printf '[dev-manager %s] %s\n' "$(date +%H:%M:%S)" "$*"; }

# depth: an environment made by `uv venv` has no pip of its own. uv installs
# into it where uv is there; otherwise the environment is given its pip.
install() {
  [ -x "$VENV/bin/python" ] || "$PYTHON" -m venv "$VENV"
  if "$VENV/bin/python" -m pip --version >/dev/null 2>&1; then
    "$VENV/bin/python" -m pip install --quiet --editable "$WHAT"
  elif command -v uv >/dev/null 2>&1; then
    uv pip install --quiet --python "$VENV/bin/python" --editable "$WHAT"
  else
    "$VENV/bin/python" -m ensurepip --upgrade >/dev/null
    "$VENV/bin/python" -m pip install --quiet --editable "$WHAT"
  fi
}

# Whether the checkout is installed in the environment and the drive manager
# can be imported. An environment that exists says nothing about what is
# installed in it, and the checkout's own folders import without any of it.
ready() {
  [ -x "$VENV/bin/python" ] && "$VENV/bin/python" -c "
import importlib.metadata
importlib.metadata.version('aloelite')
$NEEDS" 2>/dev/null
}

start() {
  mkdir -p "$ROOT"
  "$VENV/bin/python" -m manager.web --root "$ROOT" --port "$PORT" "$@" &
  SERVER=$!
  STARTED=$(date +%s)
  say "$(git log -1 --format='%h %s') at http://127.0.0.1:$PORT (data in $ROOT)"
}

stop() {
  [ -n "$SERVER" ] || return 0
  kill "$SERVER" 2>/dev/null || true
  wait "$SERVER" 2>/dev/null || true
  SERVER=""
}

# depth: one look at origin. Returns 0 when the checkout moved.
pull() {
  git fetch --quiet origin "$BRANCH" || { say "origin not reached"; return 1; }
  [ "$(git rev-parse HEAD)" != "$(git rev-parse FETCH_HEAD)" ] || return 1
  local before
  before="$(git rev-parse HEAD)"
  if ! git merge --quiet --ff-only FETCH_HEAD 2>/dev/null; then
    say "origin/$BRANCH moved and this checkout cannot fast-forward to it: left as it is"
    return 1
  fi
  git diff --quiet "$before" HEAD -- pyproject.toml || install
  return 0
}

trap 'stop; exit 0' INT TERM
trap stop EXIT

# depth: the run. One function, called on the last line, so that bash has
# read the whole file before a pull replaces it underneath.
main() {
  [ "$(git rev-parse --abbrev-ref HEAD)" = "$BRANCH" ] || git checkout "$BRANCH"
  ready || { say "installing this checkout ($WHAT) into $VENV"; install || true; }
  if ! ready; then
    say "the drive manager cannot be imported from $VENV after installing: see above"
    [ "$WHAT" = "." ] || say "the FUSE extra builds pyfuse3: it needs fuse3, its headers (libfuse3-dev or fuse3-devel), pkg-config, a C compiler and Python's headers"
    exit 1
  fi
  pull || true
  start "$@"
  while sleep "$EVERY"; do
    if pull; then
      stop
      start "$@"
    elif [ -n "$SERVER" ] && ! kill -0 "$SERVER" 2>/dev/null; then
      wait "$SERVER" 2>/dev/null || true
      SERVER=""
      if [ $(($(date +%s) - STARTED)) -le "$QUICK" ]; then
        say "the drive manager stopped right after it started (see above): waiting for $BRANCH to move"
      else
        say "the drive manager stopped: starting it again"
        start "$@"
      fi
    fi
  done
}

main "$@"
exit $?
