# API Surface

This file is a runtime-centric map of the query surface owned by `xian-abci`.
It is not a full user-facing API manual.

## Boundary

- The native Malachite node serves RPC endpoints such as
  `/broadcast_tx_sync`, `/tx`, and `/status`.
- Repo-owned application queries are implemented in
  `src/xian/methods/query.py` and are reached through:
  `/abci_query?path="/..."`
- A path is at most 1 MiB. `/simulate_tx` also takes its payload as `data`.
- BDS-backed history and index queries are only available when the Blockchain
  Data Service (BDS) is enabled for the node runtime.

## Core Runtime Queries

These paths do not require BDS:

- `/health`
- `/ping`
- `/perf_status`
- `/get/<state-key>`
- `/evidence_policy`
- `/retention_policy` adds the committed block hash and the verified index height to `/evidence_policy`.
- `/protocol_status` returns the protocol of the next height, the next upgrade and whether this build supports them.
- `/execution_schedule` returns the committed schedule of protocol upgrades.
- `/get_next_nonce/<address>` returns the committed nonce plus one, or zero for a sender with no committed nonce.
- `/contract_source/<name>`
- `/contract_ir/<name>`
- `/contract_methods/<name>` lists the functions a transaction can call, with their arguments. Helpers and the constructor are only in the IR.
- `/contract_vars/<name>`
- `/contract_info/<name>`
- `/contracts/limit=<n>/offset=<n>/sort=<submitted_at|name>/order=<asc|desc>`
- `/contracts_page/limit=<n>/after=<name>`
- `/keys/<prefix>/limit=<n>/after_hex=<cursor>`

Use `/get` and `/keys` for current raw application state. Use the contract
queries for deployed contract source, Xian VM IR, and metadata.
For ordinary `/get` keys, a missing value returns JSON `null`. A stored empty
string has `info="str"` and an empty base64 `value` string.
Pass `next_after_hex` back as `after_hex` with the same prefix to continue a
key scan. This cursor encodes the full UTF-8 storage key as hex, including
any `/` and `%` characters. The last page returns `null`. Existing callers
can continue passing a literal path-safe `next_after` value as `after`.
The prefix itself can contain slashes, including consecutive or trailing
slashes. Only the last two segments can be pagination options. For a prefix
ending in an option such as `/limit=9`, request the first page with
`/limit=100/after=` and subsequent pages with `/limit=100/after_hex=<cursor>`.

### Committed Evidence Policy

`/evidence_policy` returns only committed disk state, under the same lock as
Commit. Its schema is:

```json
{
  "schema_version": 1,
  "height": "123",
  "app_hash": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "last_block_nanos": "1794787200123456789",
  "evidence": {
    "max_age_num_blocks": "100000",
    "max_age_duration": "1296000000000000",
    "max_bytes": "1048576"
  }
}
```

The schema version is an integer; height, timestamp and evidence limits are
canonical decimal strings, preserving large values without V2 numeric tags.
The response height equals the body height, and the hash is lowercase hex.
Before the first committed block, or with a missing/corrupt record or marker,
the query returns a nonzero code. Pending FinalizeBlock writes are excluded. The timestamp is the committed
checkpoint time; evidence limits are evaluated from the authenticated schema2
schedule at that time. The raw growth anchor may be older.
An explicit query height must match the current committed height.

This is committed operator metadata, not a Merkle proof from an untrusted
remote RPC server. Application state at height H is committed by header H+1.
Use a certified Malachite checkpoint to verify restored history and the local state root.


## Validator And Governance Queries

These runtime queries expose membership governance and state-patch scheduling
state:

- `/validators_policy`
- `/validators_active`
- `/validators_candidates`
- `/validators_validator/<account>`
- `/validators_pending_unbonds/<account>`
- `/validators_pending_unbonds_page/<account>/limit=<n>/cursor=<unbond-id>`
- `/validators_open_votes/limit=<n>/offset=<n>`
- `/validators_open_votes_page/limit=<n>/cursor=<proposal-id>`
- `/validators_vote/<proposal-id>`
- `/validators_vote_records/<proposal-id>`
- `/state_patch_bundles`
- `/scheduled_state_patches/<height>`

The `_page` routes read a bounded part of a large archive and return the cursor
of the next page, or `null` on the last one. The plain routes refuse an archive
they cannot read in one bounded lookup.

## Simulation

Readonly simulation is exposed through:

- `/simulate_tx/<encoded_payload>`

The simulator runs the call as the next block would: `block_num` is the
committed height plus one, and clocks that earlier blocks started (a name
lease, a DAO lock, an unbonding) are set first, as a block does before its
transactions. The next block's time is not known yet, so `now` is the
committed block's time.

Its chi budget is the chain's per-transaction cap `max_tx_chi` from
`__fee_policy`. The optional xian.toml `simulation_max_chi` can only lower it
(the budget is then `min(simulation_max_chi, max_tx_chi)`); it is unset by
default. A committed fee-policy change applies to later simulations. A dry run therefore
never reports success for more chi than CheckTx admits.

Each completed simulation, including a failed contract call, reports the
following fields from the same committed state.

| Field | Meaning |
| --- | --- |
| `tx_fee_mode` | `free_metered` or `paid_metered` |
| `max_tx_chi` | Positive integer chain cap, even when the operator limits simulations further |
| `chi_rate` | Positive integer chi per XIAN as a decimal string |
| `estimated_fee` | Plain decimal string in XIAN for the reported `chi_used`. Free calls report `"0"`. Paid calls divide by `chi_rate` and truncate to 30 fractional digits. |

For a paid transaction the sender must cover the entire signed chi budget,
including any margin. Round that requirement up to 30 fractional digits
when reserving a balance. The actual charge depends on execution and unused
chi. A request that never runs, such as a timeout, can lack these fields.
Their absence or a zero estimate cannot establish that the chain is free.

A simulation runs in the node process with the code a block runs (the Rust
`xian_vm_core.execute_tx`), over a fork of the pending state taken when the
query arrives; the fork is dropped afterwards. It runs on a worker thread
without the interpreter lock, so blocks keep going; its chi budget bounds the
work. It runs the transaction as it will be submitted, supplying its own
estimate: when the sender can pay that estimate it is reserved from the
sender's balance as execution does, so a call that writes the sender's
balance stores what execution stores; a sender who cannot pay it still gets
an estimate (nothing is reserved then).
`simulation_timeout_ms` bounds how long the query waits for the answer;
`simulation_max_concurrency` bounds how many run at once (a run keeps its slot
until it finishes, even after its query timed out).

## BDS-Backed Indexed Queries

When BDS is enabled, `xian-abci` also exposes indexed/history reads.

Block and transaction queries:

- `/blocks`
- `/block/<height>`
- `/block_by_hash/<hash>`
- `/tx/<hash>`
- `/txs_for_block/<height>`
- `/txs_by_sender/<address>`
- `/txs_by_contract/<contract>`
- `/addresses`

Operational BDS queries:

- `/bds_status`
- `/bds_spool`
- `/bds_readiness/<probe>` for the public GraphQL proxy

For a readiness check, the proxy holds a PostgreSQL reader session with
`application_name=xian-graphql-<probe>` and supplies a fresh 32-character
lowercase hex value. BDS checks the session in its own database, schema
version, execution policy, genesis digest, follower health and exact
committed height. The reader check compares the stored tip's block and
application hashes with the verified follower checkpoint in the same SQL
snapshot. Success includes the probe, chain ID, genesis digest,
schema version, height and indexed block hash. The proxy also compares
these with the node's RPC status. A false result, query error, missing
field or timeout closes the public route.

The probe uses the follower's verified history and an indexed tip lookup.
Use `/bds_status` for full history checks. The session check detects
misconfiguration and assumes a trusted RPC and direct database connections.
It does not authenticate callers.

Event and contract-summary queries:

- `/events`
- `/event_page/<selector_hex>/limit=<n>/after_id=<event-id>`
- `/recent_events`
- `/events_for_tx/<hash>`
- `/dex_candles/<market_id>` (`source=xian_pairs_v1` by default)
- `/developer_rewards/<address>`
- `/contract_summary/<name>`

Candle pages cover bounded time windows. An empty page can still have
older fills. Pass `next_before` as `end` until the cursor is null.

The block writer assigns event IDs in receipt order, starting just above
the highest committed event ID while holding the block projection lock.
A rollback consumes no IDs, so a replay from fresh genesis preserves
`after_id` cursors for the same history. Snapshot restores retain stored
IDs. Reinitialize consumers when replacing a legacy index that used
sequence-generated IDs, or when switching to another genesis. Keep the
event history intact and use the BDS writer for all appends.

Indexed state and token queries:

- `/state/<prefix>`
- `/state_previous/<key>`
- `/token_contracts`
- `/token_balances/<address>`
- `/state_history/<key>`
- `/state_for_tx/<hash>`
- `/state_for_block/<height-or-hash>`

The prefix in `/state` and the keys in `/state_previous` and `/state_history`
can contain slashes, as can the event name in `/events`. For `/state`,
`/state_history` and `/events`, append both `/limit=100/offset=0` options
when the key or name itself ends in a segment that looks like a pagination
option. Event consumers can use `after_id` in place of `offset`.

Addresses can also contain slashes. The entire address after
`/developer_rewards/` is the recipient key. For `/txs_by_sender/`, append
both `/limit=100/offset=0` options when the address ends in a segment that
looks like a pagination option. For `/token_balances/`,
append all three options, for example
`/token_balances/team/limit=9/limit=100/offset=0/include_zero=false`,
to read an address such as `team/limit=9` that ends in an option.

Changes the chain makes itself (penalties, epoch rebalances, time records,
patch and protocol-change records) have `origin_type` `system` and the hash
`SYSTEM_<height>`.

State-patch queries:

- `/state_patches`
- `/state_patches_for_block/<height>`
- `/state_patch/<hash>`
- `/state_changes_for_patch/<hash>`

## Staged Genesis Construction

`xian.genesis_builder.build_genesis_block()` builds and signs a complete bundle
in one call. Omit `storage_home` to use temporary storage or pass an empty
store. The builder refuses a populated store to prevent old balances or
contracts from entering fresh genesis.

Tools that need to add state between deployment and signing can
compose the same operations through the public helpers:

```python
from contracting.storage.driver import Driver
from xian.genesis_builder import (
    deploy_bundle_contracts,
    finalize_genesis_block,
    parse_genesis_time,
)

with Driver(storage_home=output_storage) as driver:
    deploy_bundle_contracts(
        driver,
        founder_private_key=founder_key,
        network=network,
        contracts_dir=contracts_dir,
        submission_time=parse_genesis_time(genesis_time),
    )
    driver.set("my_contract.initial_value", initial_value)
    block = finalize_genesis_block(driver, founder_private_key=founder_key)
```

Use an isolated driver for genesis construction. Deployment leaves writes
pending, including runtime feature flags, so callers can add or replace state.
`constructor_overrides` and `runtime_features` have the same meanings as in
`build_genesis_block()`. Finalization commits pending writes, exports sorted
state, computes its state root, and signs the exported state. Its optional
`number` argument defaults to `"0"`; explicitly passing
`founder_private_key=None` leaves the origin sender and signature empty.
The caller owns the driver's lifetime.

`normalize_genesis_time()` returns an ISO timestamp in UTC;
`parse_genesis_time()` returns the corresponding contract `Datetime`. Both
accept timezone-aware ISO text, reject naive timestamps, and sample the current
UTC time when passed `None`. Supply one explicit instant to all construction
stages for reproducible output. Contract metadata and constructors receive the
same `submission_time`.

## Notes

- The live source of truth is `src/xian/methods/query.py`.
- Current/raw state and indexed/history reads are intentionally separate.
- User-facing API docs should live in `xian-docs-web`; this file exists to keep
  the repo-local runtime surface understandable.

### Native private XIAN

Use a validating node you operate or explicitly trust. These latest-state routes use its committed block marker and LMDB state under the same ABCI transition lock. Each response contains `chain_id`, `suite`, `pool_id`, `enabled`, `height`, `app_hash`, `note_count` and `serial_count`. The application hash for height H is carried by the block header at H+1. The existing ABCI height and proof restrictions apply.

| Query | Additional fields |
| --- | --- |
| `/matrict/status` | Pool ID is null and both counts are zero while disabled. |
| `/matrict/notes/start=0/limit=16` | `notes` contains the index, base64 native note, base64 delivery packet and output slot for each entry. Maximum page size is 32. |
| `/matrict/serials/start=0/limit=128` | `serials` contains public spent serials in commit order, each encoded as 64 lowercase hex characters. Maximum page size is 256. |

Append `/proof=1` to any of these paths for an enabled pool, for example
`/matrict/notes/start=0/limit=32/proof=1`. This is a path option for committed
state. Leave the generic ABCI `prove` flag unset. The `proofs` array uses
one canonical padded Base64 string per key. Each string concatenates the
32-byte sibling hashes from root to leaf, up to 256 siblings.

| Response | Keys in proof order |
| --- | --- |
| Status | `__runtime_features.matrict`, `__matrict_pool_id`, then pool `note_count` and `serial_count` |
| Notes | Pool `notes:i` followed by `deliveries:i` for each public index in order |
| Serials | Pool `serial_index:i` for each public index in order |

Prefix pool fields with `con_native_shielded_pool.`. Reconstruct the stored
JSON with no spaces. The delivery value has `output_index` first and
`packet` second. Use the V4 state tree's leaf and path definitions and
fold the siblings in reverse order. Verify the starting counts and every
requested index up to those counts. Check each distinct root against the
selected node's committed headers. A changed root at H requires the header
at H+1 naming H as its parent. A quiet tip may already carry the same root.
Membership proofs depend on authentic headers. The validating RPC remains
trusted for finality and freshness.

Pages return inclusive `start` and exclusive `next`. A client can capture counts at its verified checkpoint and scan the immutable public prefixes on later heights. Pin the genesis, chain and pool throughout. The public scan requires no wallet identifier. Historical BDS note-token output and wallet queries belong to the earlier pool.

The `con_native_shielded_pool` contract exports `deposit`, `pay`, and `withdraw`. Each takes one `record` in standard padded base64 and runs through the normal paid transaction path. One XIAN equals 100,000,000 pool atoms. The protocol charges a 4,000 chi verification fee for deposits or 40,000 chi for spends, plus ring lookup, execution and state costs. To simulate large records, POST a JSON-RPC `abci_query` using path `/simulate_tx` with the unsigned transaction payload JSON bytes in `data`. The hex payload path remains supported. Both accept at most 131,072 decoded payload bytes.
