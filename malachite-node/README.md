# Xian Malachite node

This crate runs Malachite consensus for a fresh Xian chain. It owns validator
networking, transaction relay and admission queues, the block and receipt store,
and the HTTP endpoints used by Xian clients. The Xian application still
executes contracts in the native VM and exposes its deterministic state machine
over a private ABCI socket.

Use the [localnet commands](../../xian-stack/README.md) to create validator
keys and genesis, start the Rust node and application together, and stop the
network. To build and test just this crate, run the following from the
`xian-abci` repository.

```bash
cargo build --locked --release --manifest-path malachite-node/Cargo.toml
cargo test --locked --manifest-path malachite-node/Cargo.toml
```

Consensus votes and proposals are scoped to a digest of the genesis document.
Validators check signed proposal parts against the committed Xian application
root before voting. Validator updates returned by Xian take effect two heights
after the block that committed them.

A decided block is staged in redb before the application commits. On startup,
the node compares both stores. If the application has the previous height and
root, it replays the staged decision. If the application already committed the
staged height and root, it publishes the saved receipts and block index. Keep
the Rust store, consensus WAL, validator key, and Xian application store
together when restarting a node.

The fresh-chain path uses Ed25519 validators and static peers.
Transaction relay sends pending transactions to configured TCP peers,
deduplicates received bytes, and rechecks the bounded queue against
committed state.
