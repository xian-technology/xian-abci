#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

cd "${repo_root}/malachite-node"
cargo fmt --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
