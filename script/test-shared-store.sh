#!/usr/bin/env bash
# One store on a database server, used by both engines in turn: what one
# writes the other reads, and neither reinstalls the other's schema.
#
#   script/test-shared-store.sh RUST_CLI STORE_URL
#
# RUST_CLI is the Rust build's `aloelite`; the Python engine is the
# `aloelite` module of the python on PATH. Each run works in a volume of its
# own and deletes it at the end.
set -euo pipefail

RUST=("$1")
STORE="$2"
PYTHON=(python -m aloelite)
VOLUME="shared-$$-$RANDOM"

fail() { echo "FAIL: $*" >&2; exit 1; }

expect() { # expect WHAT WANT GOT
    [ "$2" = "$3" ] || fail "$1: wanted '$2', got '$3'"
}

# Python makes the volume, Rust writes into it, Python reads it back.
"${PYTHON[@]}" -f "$STORE" volume create "$VOLUME" >/dev/null
"${RUST[@]}" -f "$STORE" -v "$VOLUME" mkdir -p /from/rust
echo "written by rust" | "${RUST[@]}" -f "$STORE" -v "$VOLUME" -i /from/rust/note.txt
expect "python reads rust's file" "written by rust" \
    "$("${PYTHON[@]}" -f "$STORE" -v "$VOLUME" cat /from/rust/note.txt)"

# The other way round, and an overwrite across engines.
echo "written by python" | "${PYTHON[@]}" -f "$STORE" -v "$VOLUME" -i /from/python.txt
expect "rust reads python's file" "written by python" \
    "$("${RUST[@]}" -f "$STORE" -v "$VOLUME" cat /from/python.txt)"
echo "rewritten by rust" | "${RUST[@]}" -f "$STORE" -v "$VOLUME" -i /from/python.txt
expect "python reads rust's overwrite" "rewritten by rust" \
    "$("${PYTHON[@]}" -f "$STORE" -v "$VOLUME" cat /from/python.txt)"

# Both list the same tree.
expect "the two listings" \
    "$("${PYTHON[@]}" -f "$STORE" -v "$VOLUME" tree /)" \
    "$("${RUST[@]}" -f "$STORE" -v "$VOLUME" tree /)"

# Rust deletes what Python made; Python no longer lists it.
"${RUST[@]}" -f "$STORE" volume delete "$VOLUME" >/dev/null
if "${PYTHON[@]}" -f "$STORE" volumes | grep -q "$VOLUME"; then
    fail "python still lists the volume rust deleted"
fi
"${PYTHON[@]}" -f "$STORE" prune >/dev/null
"${RUST[@]}" -f "$STORE" prune >/dev/null

echo "ok: one store, both engines ($VOLUME)"
