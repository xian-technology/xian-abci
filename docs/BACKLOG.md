# Backlog

This file tracks maintenance and open follow-up work for `xian-abci`.

## BDS Follow-Ups

- benchmark the current index strategy and query plans on realistic chain data
- document Postgres storage policy, retention, and sizing guidance

The [BDS recovery and backfill guide](https://docs.xian.technology/api/bds#recovery-and-backfill)
covers the archival-RPC reindex and snapshot restore procedures.

## Snapshot And Recovery Follow-Ups

- benchmark state-root cache rebuild cost on large production state snapshots
- evaluate compact Merkle inclusion or range proofs if light-client state
  queries become a requirement
- decide whether periodic snapshot export belongs in `xian-abci` or in
  higher-level tooling such as `xian-cli` or `xian-stack`
- document retention and cleanup policy for application snapshots and BDS
  snapshots

## Runtime Follow-Ups

- parallel block execution (Block-STM-style, in Rust): deferred design in
  `xian-meta/docs/XIAN_VM_PARALLEL_EXECUTION_PLAN.md` (step C)
- monitoring and operator ergonomics

## Malachite Follow-Ups

- Revisit the Malachite version pin when an upstream release removes
  `humantime` from its configuration dependency chain. Verify that existing
  duration settings such as `1s` and `500ms` still parse and that the Rust
  dependency audit clears the warning. [RustSec advisory](https://rustsec.org/advisories/RUSTSEC-2026-0542.html)

## Transaction Throughput

- [Transaction throughput optimization plan](../../xian-meta/docs/TRANSACTION_THROUGHPUT_OPTIMIZATION_PLAN.md): proposed staged work
  on measurement, bounded immutable admission reuse, proposal scans, live
  admission and receipt costs. Preserve current execution semantics and
  remeasure before pursuing parallel contract execution.
