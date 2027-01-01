# Snapshots And Pruning

Fresh chains use Malachite. A replica can replay retained certified values or
install a successor-certified native snapshot. The native `snapshot-export`
and `snapshot-restore` commands verify and transfer the application checkpoint
along with the required consensus history. Use `prune-history` on a stopped
replica to prune eligible block and receipt records while retaining evidence
context. See the [Malachite node guide](../malachite-node/README.md#certified-snapshots-and-retention).

## Offline Application Exports

`xian.services.state_snapshot.StateSnapshotManager` and `xian-state-snapshot`
list, export, verify and import trusted application state offline. Format-2 archives
contain only `metadata.json` and `exported_state.json`. To transfer consensus
history and application state together, use a certified Malachite snapshot.

```bash
uv run xian-state-snapshot --home /path/to/node/app list
uv run xian-state-snapshot --home /path/to/node/app export --output-path ./application.tar.gz
uv run xian-state-snapshot --home /path/to/node/app verify --input-path ./application.tar.gz
uv run xian-state-snapshot --home /path/to/node/app import --input-path ./application.tar.gz
```

The current application hash is a raw 32-byte `xian-state-root-v4` Merkle root
over the canonical Xian consensus key/value state. The root includes contract
state and committed nonce keys such as `__n.<sender>`, and excludes local runtime
keys that are not part of consensus state.

State-root leaves are domain-separated and hash each key with the exact bytes
LMDB stores for its value: the canonical V2 storage encoding, which the Python
and Rust encoders write byte-identically. A leaf therefore commits to the value
and its type (a datetime and its text, or bytes and equal text, are different
leaves). A stored JSON `null` counts as an absent key. Leaves are organized in a
binary Merkle trie addressed by a hash of each key, about `log2(keys)` deep
(format: vm-core README, "State root"). During block finalization, Xian updates an in-memory
root cache from the block's pending writes, hashing the same bytes Commit then
stores (`Driver.pending_stored_items`), instead of scanning the whole database.
The cache is rebuilt from committed state on startup, genesis, and offline application-state
import. The trie and its hashing live in vm-core (`xian_vm_core.StateRootTree`);
a rebuild reads committed LMDB bytes in Rust with the GIL released and does not
decode values. Exported state is hashed by encoding each value as the node
stores it.

Before publishing an archive to the catalog or replacing LMDB, nonces and the
committed block marker, the offline CLI checks the pool capability and ID,
validator key type and account policy against the selected genesis. It also
checks the fee settings, chi rate and compiled submission contract in the
archive. They may have changed since genesis. A height-zero checkpoint must
match the genesis application hash and timestamp. If the submission contract
is missing or damaged, restore a verified checkpoint. Restarting the
application will not install a local copy over committed state.

A snapshot from a committed Malachite block retains its consensus block ID.
Older archives without this field remain readable for standalone application
work. They cannot establish a non-genesis Malachite checkpoint. The application
hash alone cannot identify a block because different blocks can share it.

Use only trusted archives. With `StateSnapshotManager.import_snapshot_archive`,
supply an independently obtained `expected_height`, `expected_app_hash_hex`
and, for a Malachite block, `expected_block_id_hex`. The offline CLI has no
consensus store. When restarting a node, Malachite checks the restored height,
timestamp, application hash and block ID against its own history.

Offline imports compare the JSON types and values of the archive format,
chain ID, height, application hash, block ID and execution schedule with the expected
checkpoint. For example, a fractional height fails even if rounding it down
would yield the expected height.

### Publishing and copying a backup

Export writes a version under `.xian-snapshot-<id>/` beside the requested
output. It syncs the archive, its `.manifest.json` file and their directories
before switching the output to the pair with a single atomic operation. It
then syncs the output directory again. The output path is a relative symbolic
link, so opening it reads an ordinary format-2 tar archive. Use `--force` to
replace an existing reference. If power fails during publication, the active
name can point to either complete version. Verify it before retrying.

Use local POSIX storage with symbolic links, atomic rename, directory locking
and file and directory sync. For a volume without those features, export
locally and copy the two regular files named by `version_path` and
`manifest_path` together. Keep their original names. To copy an entire
catalog include hidden directories and preserve symbolic links.

The local catalog lists active `*.tar.gz` references under the application's
`snapshots` directory and accepts earlier regular files with adjacent
manifests. Listing checks the manifest and archive size only. It warns and
skips invalid records. A successful local publication retires older managed
references at the same height and format. An export elsewhere leaves them
alone. Immutable versions remain available by their paths, including a
previous regular file pair replaced with `--force`. Allow space for them.
An interrupted export may leave unlisted staging files. Before removing
anything, stop publishers, check every reference and verify the backups
you plan to keep.

### Verification and import

`verify` and `import` check the manifest's archive and exported-state SHA-256
digests, checkpoint, state root and selected genesis. Verification leaves
application state and the catalog unchanged. A digest beside an archive
cannot establish who published it. Pass `--expected-sha256` to either command
with the lowercase archive digest from an independent source. A detached
tar file is readable on its own. Without a manifest or a supplied digest
the tool warns that it can check contents and the state root only. A
managed version requires its manifest.

Stop the node and BDS writers before import. Keep matching consensus history
and recover the index separately. Offline application backups do not publish
to the certified Malachite snapshot catalog.

Offline application exports retain their separate default limits of 256 MiB
archive, 256 MiB exported-state JSON, 64 KiB metadata and 16 MiB disk reserve.
The top-level `snapshot_max_state_bytes`, `snapshot_max_archive_bytes`,
`snapshot_max_metadata_bytes` and `snapshot_min_free_disk_bytes` values in
`config/xian.toml` configure these limits. The metadata limit applies separately
to `metadata.json` in the archive and the local catalog manifest. Allow room for
the larger manifest when importing or exporting. The CLI additionally accepts
`--max-state-bytes` and `--max-archive-bytes`. Import materializes the JSON in
memory, so choose memory and byte limits together. No automatic periodic
application export is currently scheduled.

## BDS Snapshots

BDS snapshots restore the indexed Postgres state separately from the application
and consensus stores.

Pass the native application home, which contains `config/genesis.json`,
`config/xian.toml`, and the `xian/` state directory. Set `[bds].rpc_url` in
`xian.toml` when the node RPC uses a custom address. The native local default
is `http://127.0.0.1:26657`.

```bash
uv run xian-bds-snapshot --home /path/to/node/app export --output-path ./xian-bds-snapshot.tar.gz
uv run xian-bds-snapshot --home /path/to/node/app import --input-path ./xian-bds-snapshot.tar.gz
```

Export builds the compressed archive in a temporary directory beside the
destination. Use `--force` to replace an existing file after compression
finishes. Allow space for both archives during replacement. Without `--force`,
export also refuses a file that appears while the database is being read.

Use a separate index for each genesis. BDS stores the genesis SHA-256 in
`bds_meta` in the same transaction as the initial balances. Startup, backfill
and snapshot export require that digest to match the selected home, including
the allocation file's effect on initial balances. A database without a matching
digest requires a verified restore or a rebuild from retained history.

Stop the live BDS writer during import. The default import checks the snapshot
checkpoint against the local node's finalized block and application hash. When
the node has pruned that checkpoint, use `--expected-sha256` with the archive
digest from an independently trusted publisher. Both modes check the recorded
chain ID and genesis digest against the local genesis, the execution policy,
the contiguous block table, and agreement between the block table
and the advertised checkpoint. The database replacement commits atomically.
`--clear-spool` removes local spool files after a successful import. Snapshots
with an earlier header root for the indexed block need a fresh export with the
finalized root before recovery.

BDS wakes after commit and pulls each missing block and its execution receipts
from local node RPC by default. The Postgres block row and all its projections
commit in one transaction at the next height, respecting the genesis initial
height. For each subsequent RPC block, the indexer checks its parent block
hash and prior application hash against the locked index tip. A database
with missing historical blocks reports `index_history_gap`
and withholds its indexed height. Recover by restoring a verified BDS snapshot
or stopping the writer and running `xian-bds-reindex --home /path/to/node/app --reset`
from the chain's initial height. Reset preserves legacy spool files. An explicit
`--start-height` must equal the next required height.

A rebuild needs both blocks and execution results. When the local node has
pruned the required history, `xian-bds-reindex --trusted-archive-rpc-url <url>`
uses an operator-trusted archive. The archive must agree with the local node at
a shared finalized checkpoint. It supplies the older blocks and receipts, and
the reindex range ends at or before that checkpoint. `--rpc-url` instead checks
the supplied source against retained local data at every requested height.

A node with existing spool files can drain them with the node stopped using
`xian-bds-spool --home /path/to/node/app drain --offline`. This is particularly
important when the corresponding RPC history has been pruned. After RPC
recovery, `compact --offline` reclaims a legacy file after checking its height,
block hash and app hash against the index.

## Pruning

Use `xian-malachite prune-history` on a stopped replica. It keeps current LMDB
application state and historical evidence context, while deleting eligible
consensus block bodies and execution receipts together. Local historical
rebuilds use the retained window. Replay and reindexing need the corresponding
block bodies, locally or from an appropriate archival source.

### Online pruning

By default, the node keeps all available history. The optional
[`retention` policy](../malachite-node/README.md#automatic-retention)
selects an automatic `validator` or `replica` profile with an explicit
archive confirmation. Specify a minimum retained count (`keep_blocks`),
a best-effort budget in whole decimal GB (`max_history_gb`), or both.
A budget protects at least two blocks and any larger configured minimum.
An archive must independently retain the range users need for replay and
recovery.

The budget counts encoded block rows with receipts and checksums. The
node rebuilds the count incrementally after each restart and tracks new
commits. A scan pass processes at most 4,096 row sizes with a 16 MiB
target, allowing one larger row. The scanner can propose a cutoff only
from measured rows. Required evidence and index checkpoints take priority.
Database file size includes reusable space and does not trigger deletion.
Allow extra space for the transaction index and database overhead.

For either pruning path, the application reports the committed height, time,
block ID, state root, effective evidence limits and BDS status through
`/retention_policy`. A checkpoint mismatch stops that pass. Expiration
requires the block to be **strictly older** than both the age in blocks and
the age in chain time. With BDS enabled, its verified indexed tip must
remain readable for startup verification. Missing or unverified progress
prevents an advance. Only an explicit null indexed height means BDS is
disabled. A remote indexer needs its own suitably retained source.

Online maintenance uses one atomic database write per bounded batch.
It updates the public history floor and preserves compact evidence metadata.
A pending decision or a new head invalidates the plan. The next pass retries
against the new state. Measure retained history and free space under sustained
load. The limits of 64 blocks, 8,192 transactions and a target of 16 MiB per
batch (one larger decision allowed) can leave a backlog. Space may be reused
within the file. Budget separately for the application, evidence history,
WAL, signing journal, index and snapshots.

### Offline inspection and pruning

Stop the native node. Inspect a clean consensus database before maintenance.

```bash
xian-malachite --config ./node.json inspect-store
```

Inspection opens the file read-only with the database lock and refuses
repair. It compares retained endpoints with the committed checkpoint, checks
compact evidence history and reports the pending decision flag, floor,
height, hashes, store size and retention profile. It does not replay blocks,
verify the application state or approve a signer restart.

For manual pruning, use a stopped, non-signing replica with its own local
application running on the configured private socket. Preview a candidate
first retained height, then independently verify archive coverage before
applying it. Reopen the private application between commands if it exits
when the consensus stream closes.

```bash
xian-malachite --config ./node.json prune-history --retain-from "$FIRST" --dry-run
xian-malachite --config ./node.json prune-history --retain-from "$FIRST" --archive-confirmed
```

The preview checks checkpoint and cutoff eligibility. It reports the
existing floor and `would_prune_blocks` without modifying the store. A
manual cutoff is independent of both automatic limits. The apply command
checks the current checkpoint again. It commits eligible removals before
attempting file compaction. If compaction fails, inspect the floor before
retrying. Never remove the signing journal or WAL to free space.
