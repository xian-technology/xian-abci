# Scripts

## Purpose

This folder contains the deliberately small script surface that sits outside the
importable runtime code.

## Contents

- `validate-release.sh`: release-grade validation wrapper for the repo
- `validate-repo.sh`: the preferred full validation entrypoint for local and CI
  use
- `validate-sdk-transaction-parity.sh`: cross-checks SDK-built transactions
  against runtime admission. Set `XIAN_LIVE_SDK_RPC` to a disposable V2 dev
  node with free metering to also deploy a probe contract and compare
  committed receipts, state reads, and token helpers.
- `validate-malachite.sh`: checks of the native Malachite node
- `validate-replay.sh`: replay qualification against sibling checkouts, separate
  from pinned release builds
- `benchmark_state_root.py`: manual state-root performance benchmark
- `check_malachite_patches.py`: checks whether any of the node's
  [dependency patches](../malachite-node/patches/README.md) can be retired.

## Notes

- Keep this folder deliberately small.
- Prefer importable helpers in `src/xian/` for reusable logic, and keep scripts
  here only when they are truly repo-level maintenance entrypoints.
- Protobuf generation does not live here. Use the repo-root `build_proto.py`
  entrypoint instead.
- Manual performance benchmarks run separately from the default CI suite.
