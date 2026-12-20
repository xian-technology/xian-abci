# Malachite application protocol

The Rust node and Python application share the `xian.malachite.v1` schema.
[application.proto](abci/malachite/v1/application.proto) defines session
roles, requests, responses and checkpoints.
[types.proto](abci/malachite/v1/types.proto) defines the application payloads.
The block store reads individual receipts from field 2 of
`ResponseFinalizeBlock`. Keep that field in sync with `FinalizedTxResults`
in [backend.rs](../malachite-node/src/backend.rs).

## Workflow

Run `uv run python build_proto.py` from the repository root and include
both generated Python modules in `src/abci/malachite/v1/` in the same change.
Rust builds the same definitions through [build.rs](../malachite-node/build.rs).
Run `./scripts/validate-release.sh` to check regeneration and both runtimes.
