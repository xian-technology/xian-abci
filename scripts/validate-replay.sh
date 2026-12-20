#!/usr/bin/env bash
# Qualification uses sibling sources. Keep it separate from pinned release builds.
set -euo pipefail

cd "$(dirname "$0")/.."
repo_root="$PWD"
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$repo_root/native-app/target}"
(
    cd native-app
    cargo fmt --check
    cargo clippy --locked --all-targets -- -D warnings
    cargo test --locked
    cargo build --locked --release
    dependencies="$(cargo tree --locked -e normal,build --prefix none)"
    if grep -q '^pyo3' <<< "$dependencies"; then
        echo 'Unexpected Python dependency in the replay application' >&2
        exit 1
    fi
)
export XIAN_REPLAY_BIN="$CARGO_TARGET_DIR/release/xian-replay"
uv run --locked --group dev pytest -q tests/test_seed.py tests/integration/test_native_genesis.py tests/integration/test_native_replay.py tests/integration/test_native_accounts.py tests/integration/test_native_patches.py tests/integration/test_native_rejected.py
