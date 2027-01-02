# Changelog

The headings set the next version, see the
[changelog rules](https://github.com/xian-technology/xian-meta/blob/main/docs/REPO_CONVENTIONS.md#changelog).
Earlier releases are on [GitHub](https://github.com/xian-technology/xian-abci/releases).

## Unreleased

### Fixed

- Request a transaction from the peer announcing it even when compact
  proposal reconstruction has already asked a peer that may lack it.
  This prevents missed announcements from leaving gaps in the queue.
- Finish admission of a fully received transaction if the relay connection
  fails while the previous transaction is still being checked.

### Added

- Fresh experimental networks can enable fees from private balances at genesis. Single-proof payments require a second opt-in. Both settings default to off.
- Overlap verification of adjacent private payments in the Unix replay host. Set `XIAN_MATRICT_VERIFY_PROCESSES=1` to run serially.

### Breaking

- Match VM admission revision 8 for binary deposits and withdrawals. Simulation charges the submitted bytes. Both node hosts serve V4 pool inclusion paths with `/proof=1`.

## 0.15.0 - 2027-01-01

### Breaking

- Upgrade the VM and node together to `xvm-host-api-3`. Rebuild native
  replay tools against the same VM. Rust LMDB updates require exclusive
  transaction access. Existing state directories need no conversion.

### Added

- `xian-state-snapshot verify` checks an offline application backup without
  installing it. Verification and import accept `--expected-sha256` and
  check both checksums in an accompanying manifest.
- Python and Rust simulations now quote the estimated execution fee in XIAN,
  the fee mode, the chi rate and the chain’s per-transaction chi cap.
- Validators and replicas can set `retention.max_history_gb` to prune old
  block and receipt history by size while preserving required history.

### Changed

- The node and Python application now request 256 KiB for Unix socket send
  buffers smaller than 64 KiB to reduce delays when exchanging large blocks.
  Buffers of 64 KiB or more keep their existing size.

### Fixed

- Compact transfers report the verified sender and nonce even when the
  admission cache is too small to keep the transaction.
- A cached enrollment check now distinguishes a missing account record
  from an invalid empty record.
- Nodes can continue checking transfers while they journal a decided block.
- Finalization reuses validated wire values for receipt hashes and builds
  events directly in the response.
- Offline application backups sync immutable versions before atomically
  switching the active archive link. Listing warns and skips invalid
  manifests without reading every archive.
- On archives with only contract source, the native application now lists
  all exported arguments and storage declared after functions. It omits
  nested functions from the list of callable methods.
- Dashboard search opens scalar state keys directly and requests each
  contract once. State lookups distinguish query errors from missing keys
  and keep the latest result when requests finish out of order.
- Dashboard queries preserve boolean values, empty strings and exact
  decimals. An RPC failure while loading indexed data now reports an error.
- Sender history on the dashboard and in both SDKs now matches the entire
  account name. An address such as `sys/treasury` could show transactions
  from `sys`, and addresses containing a zero byte could fail to load.
- A failed LMDB read in the Python application no longer rejects a valid
  submission or frees a pending nonce. Affected queue entries wait for the
  next recheck. Invalid transactions in the same batch still leave the queue.
- A failed BDS archive write preserves the previous snapshot. Export
  also respects files created by another exporter unless you pass `--force`.
- BDS startup checks for an existing index without counting every block
  twice. The full history continuity check still runs.
- Malachite rechecks older pending transactions even while new submissions
  arrive after every block. Previously a steady stream could leave an
  invalid transaction in the queue until it expired.
- Malachite reuses the pending nonce order when preparing a proposal.
  Previously it sorted the whole queue even when the first few
  transactions filled the candidate budget.
- A candle query with `limit=1` keeps its cursor to older fills when
  the newest window contains only swaps without a price.
- Token balance and developer reward queries preserve slashes in account
  names. Previously a lookup for `team/treasury` could return data for
  `team`.
- An interrupted or failed application startup releases the LMDB store
  even if a supervisor retains the exception.
- Application snapshot imports and restarts check the stored submission
  contract. A restart can no longer install a local copy into damaged
  committed state before reporting the failure.
- BDS snapshot imports check retained spool files before replacing the
  index. Previously a malformed spool file could cause a failed import
  to leave the replacement database in place.
- BDS rolls back the block if a transaction hash is reused at a different
  position. Replaying a block already indexed still succeeds without
  duplicating its events or state changes.
- Manual BDS reindexing checks the stored block and application hashes
  before reporting that the index has reached the RPC tip. An index
  ahead of the selected source now reports an error.
- BDS rejects malformed or duplicate system receipts. Comparison with
  the local node now distinguishes boolean, integer and fixed-point
  values in system changes.
- Offline application snapshots retain the committed Malachite block ID
  when available. Previously even a matching consensus store could reject
  restored state because this ID was lost.
- The Prometheus BDS refresh age now tracks the last successful status
  read. A failed refresh previously reset the age of the cached metrics.
- Offline snapshot imports check the selected genesis, validator key type,
  account policy, fee settings and chi rate before replacing local state.
  Previously an incompatible archive could replace a working checkpoint
  and prevent the application from restarting. An expected checkpoint
  height must also be an integer.
- BDS rejects missing, empty or non-text block hashes, malformed receipt
  numbers and mismatched transaction status codes before indexing a block.
  Previously a failed transaction could appear successful in the index.
  Schedule queries also require an integer success code.
- BDS rejects malformed RPC heights in status, block headers and receipts
  before using them to index or verify a checkpoint. Previously a fractional
  height could be rounded down and a boolean could pass as 0 or 1.
- `/keys` scans the full prefix, including any slashes, on both the Python
  and native applications. Previously a slash could widen the scan.
- Indexed state and history queries use the full key or prefix when it
  contains slashes. Previously they looked up only the part before the first slash.
- `/events` reads event names containing slashes or names like `after_id=17`
  without mistaking them for pagination options.
- BDS reports malformed block metadata in leftover spool files without
  losing the status page. Compaction leaves those files untouched.
- BDS rejects zero or negative `catchup_poll_seconds` values at startup to
  prevent continuous polling. Use `catchup_enabled = false` to disable idle
  polling and keep a positive interval for publication retries.
- An initialized node refuses to restart or export state when its LMDB
  commit marker is missing a height, timestamp or application hash.
  Restore matching stores or use certified recovery.
- Restart and Info repair malformed latest-block JSON even when rounding
  a fractional height would give the correct height.
- Offline application snapshot imports and exports check the configured
  metadata limit before publishing a catalog entry or replacing state.
- The application snapshot manager rejects invalid chunk sizes before
  writing an archive or recording an incorrect chunk count.
- Offline application snapshot imports avoid a second scan of the same
  source state. The destination root is checked independently before commit.
- Exporting an application snapshot outside the local catalog preserves
  the catalog copy. A renamed manifest cannot cause another archive to be
  deleted during cleanup.
- Offline application imports reject fractional heights, unsupported format
  versions and incorrectly typed chain or schedule metadata before publishing.
- A transaction lookup checks the stored index entry against the block it
  points to. A damaged entry now returns an error instead of another
  transaction's result.

## 0.14.0 - 2026-12-28

### Added

- The node logs a warning when the application does not answer for ten seconds.
- The node logs a warning when it cannot catch up for a minute because no peer
  is reachable or all of them have pruned the block it needs.

### Changed

- On a network with the strict account policy, an account needs no registration.
  Its first transaction carries its public keys, and the chain keeps them. It
  costs the same chi as every later one.
- The account registration `create` is gone, also on networks with version 1 of
  the account policy. Old Ed25519 accounts still use `enroll`.
- Nodes run execution revision 23, admission revision 11, transaction admission
  revision 7 and account authorization revision 4. All validators of
  a network have to switch together.
- A block now reports what the chain itself changes: penalties, rebalances,
  time records and patches. The index stores them with the origin `system`, so
  a jailed validator no longer looks active there.
- State patches can't write the validator record of the node, or time records
  that would stop the chain. This includes the clock for staking deadlines.
- The node refuses a state patch file whose contract source can't load, when it
  starts. Until now such a patch could be voted in, and then every call of the
  patched contract failed.
- A deployment that would close an import cycle is refused. A state patch that
  would create one is refused at the start or, if only the state at its height
  shows it, skipped and marked as rejected.
- A strict genesis can list old Ed25519 addresses that may register their first
  keys once. Until then such an address can only receive. A vote can close this,
  but nothing can open it. A network with the private pool can't have such a list.
- A state patch file that the chain already applied is no longer checked or
  compiled at a start, only compared by its hash. A release with stricter rules
  starts with it, and an index rebuild shows what was applied then. Keep the
  file for a rebuild across its height.
- One sender can hold at most 64 transactions and 512 KiB in the transaction
  pool once it is half full.
- RPC connections, open replies and request sizes have fixed limits, listed in
  the README of `malachite-node`. A JSON-RPC request takes at most 16
  parameters without nested values.
- `contract_methods` lists only the functions a transaction can call.
- A query path is at most 1 MiB. A 10 MB path of many short parts held up the
  application, and with it consensus, for half a second.
- A genesis in which the deployer account holds a role is refused, because
  nobody can sign for that account.
- The application refuses to start on a value of the wrong type in `xian.toml`
  and names the setting. Until now `bds_enabled = "false"` switched the index on
  and an unreadable `bds.port` became 5432.
- The node logs its own warnings also without `RUST_LOG`.
- Constructors of genesis contracts see block number 0 instead of none, so
  genesis can create a DAO with members. The bundled contracts without a DAO
  get the same genesis as before.

### Fixed

- The fee estimate runs a call as the next block would. Right after somebody
  bought a name, estimates for names came out too low, so the next purchase,
  renewal or main name ran out of chi on the first try.
- A power loss can leave zeros at the end of the consensus WAL, where the last
  writes never reached the disk. The node removes them and starts. Until now
  every start failed with `Corrupted WAL entry encountered`.
- The dashboard writes numbers in English like the rest of the page. In a German
  browser block 1,234 was "1.234".
- A voted `rebalance_interval` of any size can no longer stop the chain.
- After all validators restart together, the first block usually takes less
  than three seconds instead of up to eleven.
- The relay and the remote signer keep running when they run out of file
  handles.
- Token names from the index no longer carry quotation marks.
- `/token_balances` writes small balances in full, `0.00000001` instead of
  `1E-8`.
- `/dex_candles` ignores a `start` or `end` too large to be a date, like any
  other value that is no date, instead of failing.
- The dashboard lists the state variables of a contract.
- A leftover spool file that is damaged or from an older release no longer
  makes `/bds_status` fail. The status and `xian-bds-spool` name the file.
- The state query of the dashboard shows decimals and integers with all their
  digits. Until now it rounded them to about 16 digits.
- A block of more than about 3 MB no longer cuts the dashboard off from live
  updates for a second, and the page no longer misses that block.
- The dashboard says why a block could not be read. Until now it wrote
  `[object Object]`.
- Events and changes of the chain itself link to their block in the dashboard
  instead of a transaction that does not exist.
- The dashboard finds state keys that contain a quotation mark or a backslash.
- One dashboard client with a malformed filter no longer cuts off the events
  of all others.
- Simulating a contract submission with a name that is not text gives the
  result a block would give.
- Startup errors name the file, setting or address that is wrong, and what to
  do when a node refuses its key or home.
- `node_info.version` in `/status` is the release of the node. It was 0.1.0 in
  every release.
- State patches can't write records only the node writes, such as the nonce of
  an account. A nonce that is no number could stop a proposer that still had a
  transaction of that account pending.
- The native application refuses a transaction whose sender has a balance that
  is no number, like the Python application. Before, it ended.
- A node that can't read its fee policy or runtime features at startup exits
  with status 1 instead of 0.
- `/bds_status` says that the index has an old format and has to be reset. Before,
  it pointed to Postgres.
- A validator whose own block takes longer than its round to prepare skips that
  round. Until now it stopped, and every restart stopped again.
- A node accepts transactions again after its application closed the check
  connection because of an internal error. Until now every submission failed
  until the node was restarted.
- WebSocket subscribers that vanished without closing no longer hold their
  connection for ever. The node sends a ping every 30 seconds and drops a
  client that answers neither of two.
- A validator can reach its remote signer again when the network between them
  was cut. A new session replaces one that was silent for 15 seconds, and the
  node now sends the signer a sign of life every 5 seconds.
- `/ready` no longer answers 503 for a moment while a healthy node publishes a
  block. It waits up to 500 ms, like the other reads.
- `/validators` names the height that a node does not have, like `/block`.
- After a network outage the chain goes on within seconds. The node kept dead
  connections open and waited for the next retransmission by the kernel, about
  a minute more after 150 seconds. It now closes a consensus connection that
  was silent for 20 seconds and, on Linux, a transaction relay whose peer
  confirmed nothing for 30 seconds, and dials again.
