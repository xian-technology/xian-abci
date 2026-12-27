# State Patches

This directory contains documentation and example assets for the governed
state-patch system.

## Purpose

State patches let the chain apply pre-reviewed state changes at a specific block
height without requiring a fork or full reset. Typical uses include:

- correcting broken state after a bug
- applying governance-approved remediation
- deploying or updating contract source through a governed path
- shipping emergency fixes with explicit validator coordination

## Runtime Model

The current implementation is bundle-based and governance-driven:

- nodes load local patch bundle files from
  `<NODE_HOME>/config/state-patches/*.json`
- governance schedules a patch by `patch_id`, `bundle_hash`, and
  `activation_height`
- at block finalization, the node applies only approved scheduled patches whose
  local bundle matches the governed metadata
- applied patch writes are included in the block's final state root
- BDS persists the executed patch metadata and resulting state changes

```mermaid
flowchart LR
  Bundle["Local patch bundle"] --> Hash["Bundle hash"]
  Governance["Governance schedule"] --> Metadata["patch id, hash, activation height"]
  Hash --> Node["Node finalization path"]
  Metadata --> Node
  Node --> Apply["Apply approved matching patch"]
  Apply --> Root["Block state root"]
  Apply --> BDS["BDS patch and state-change records"]
```

The repo path here is not the runtime load location. The files in this folder
are examples and development fixtures only.

## Bundle Format

Each bundle file is a single JSON object:

```json
{
  "version": 1,
  "patch_id": "patch-example",
  "activation_height": 12345,
  "chain_id": "xian-local",
  "summary": "Repair incorrect contract state",
  "uri": "ipfs://example",
  "changes": [
    {
      "key": "con_example.value",
      "value": "patched",
      "comment": "Fix incorrect state value"
    }
  ]
}
```

Supported top-level fields:

- `version`: currently `1`
- `patch_id`: stable identifier used by governance and local inventory matching
- `activation_height`: block height where the patch may execute
- `governance_contract`: optional override; defaults to `governance`
- `chain_id`: optional guard to restrict a bundle to one chain
- `summary`: optional human-readable summary
- `uri`: optional external reference such as an IPFS URI or proposal link
- `changes`: non-empty list of state writes

Each change includes:

- `key`: full state key to write
- `value`: JSON-serializable value to persist
- `comment`: audit-oriented reason for the change

The node sorts object keys recursively in patch values, matching the order
used to calculate the bundle hash. Array order is preserved.

## Contract Source Patches

Bundle changes may target `contract.__source__`, but they may not patch
derived VM artifacts directly.

The node compiles replacement source when it loads the inventory. Compilation
errors and extra path segments after `.__source__` invalidate the bundle.
Contracts of one bundle that import each other in a circle invalidate it too. If
the circle includes a contract outside the bundle, only the state at activation
shows it. The node then skips the bundle, sets its status to `rejected` and logs
the circle, because anyone can deploy such a contract after the vote.
For a source change, omit `comment` or supply a JSON string. Omission and
an empty string are equivalent. The node embeds this text in the generated
IR comment and rejects other types, including `null`, at inventory load.
Distribute identical files to every validator and preserve them for
checkpoint restore.

A file whose hash the committed state records as `applied` is not checked or
compiled again. Rebuilding the BDS index across its height needs the file. The
rebuild takes the code that was written then from the block and verifies it with
the recorded execution hash.

At activation, the node persists the compiled artifacts:

- normalized `__source__`
- `__xian_ir_v1__` for the native VM path

## Node-Read Consensus Keys

Protected consensus keys hold chain settings the node validates when it
reads them, so bundles may not write them freely:

- `__execution_policy` is protected: no bundle may write it.
- `__evidence_policy` is maintained by the node and cannot be patched or deleted.
  A patch to `validators.config:unbonding_period_days` must be an integer from
  0 through 106750 and participates in automatic evidence-retention growth;
  reducing it cannot shorten the committed retention target.
- The native XIAN pool capability and its ID are fixed at genesis. Patches
  cannot rewrite the canonical pool, its public ledger, its currency balance
  or its outgoing spending approvals. An enabled pool pins paid fees and the
  native currency executable. Historical BN254 activation is rejected at
  bundle load. Replaying an enabled historical chain requires its original
  release. A patch may set the historical `zk` bit to `false`.

- `__fee_policy` may change, but only to a policy node startup accepts: the
  canonical `tx_fee_mode`/`max_tx_chi`/`max_block_chi` object with
  `0 < max_tx_chi <= max_block_chi <= 10,000,000` and `max_tx_chi` within the
  VM ceiling. Deleting it is refused too. The node checks this when it loads the
  bundle, so an invalid policy never enters the bundle inventory operators
  compare before the vote and is never applied. The new policy governs admission, proposals, execution and
  simulation from the block after the activation block, on running and
  restarted nodes alike.
- `__chi_minimums` holds both positive integers, initially
  `{"min_tx_chi":250,"bytes_per_chi":16}`. The higher of the flat minimum and
  the rounded-up signed wire size divided by `bytes_per_chi` bounds metered
  transactions from below. Keep `min_tx_chi` within `max_tx_chi` and
  `bytes_per_chi` within 8,388,608. Bundle related changes together.
- `chi_cost.S:value`, the chain's chi rate, may change, but only to a rate
  the node prices fees with: an integer `0 < rate <= 10**61 - 1` (the largest
  `ContractingDecimal` the fee arithmetic represents). Other values and
  deletions are refused when the bundle is loaded, with the rule the block
  executor applies (vm-core's `validated_chi_rate`, used by admission and
  genesis too): the executor halts on an invalid rate rather than guess a
  price.

## Database Integration

Applied state patches are persisted through BDS:

- the `state_patches` table stores execution metadata and canonical patch payloads
- executed patches are exposed as pseudo-transactions with hashes such as
  `STATE_PATCH_<height>`
- the resulting writes are also persisted in normal state-change history

## Query Surfaces

Local inventory and governance scheduling can be inspected through ABCI queries:

- `/state_patch_bundles`
- `/scheduled_state_patches/<height>`

BDS-backed historical execution queries are available through:

- `/state_patches`
- `/state_patches_for_block/<height>`
- `/state_patch/<hash>`
- `/state_changes_for_patch/<hash>`

## Files In This Folder

- `state_patches_example.json`: minimal example of a valid bundle file
- `README.md`: this overview

## Operational Notes

- validators must distribute the same local bundle bytes for a governed patch to
  execute successfully
- bundle hashes, activation heights, governance contract names, and optional
  `chain_id` values must match governance state
- invalid or missing local bundles fail loudly instead of silently disabling the
  patch path
