# Xian Malachite node

This crate runs Malachite consensus for a fresh Xian chain. It owns validator
networking, transaction relay and admission queues, the block and receipt store,
and the HTTP endpoints used by Xian clients. The Xian application executes
contracts in the native VM and exposes its state machine over a versioned
private Unix protocol. Build the Rust node and install the Xian application
from the same revision.

Use the [localnet commands](https://github.com/xian-technology/xian-stack/blob/main/docs/LOCALNET_E2E.md) to create validator
keys and genesis, start the Rust node and application together, and stop the
network. To build and test just this crate, run the following from the
`xian-abci` repository.

```bash
cargo build --locked --release --manifest-path malachite-node/Cargo.toml
cargo test --locked --manifest-path malachite-node/Cargo.toml
```

Consensus votes and proposals are scoped to the v2 genesis signing domain.
Validators check signed proposal parts against the committed Xian application
root before voting. Validator updates returned by Xian take effect two heights
after the block that committed them. All validators use the signing suite
selected by genesis.

## Node identity

Generate a network seed for each validator or replica. The command prints its
public libp2p peer ID for peer configuration.

```bash
xian-malachite keygen --output ./network.key
```

Generate a separate validator seed using the suite the genesis will declare.
The command reports `validator_suite`, `validator_public_key` and
`validator_address`. Use the hexadecimal public key in the agreed genesis and
keep the seed on the validator.

```bash
xian-malachite keygen --suite ml_dsa_65 --output ./validator.key
```

Both commands create private seed files and refuse existing paths. Set
`network_key` and `validator_key` in the native node configuration. Omit
`validator_key` for a verifier-only replica. Run
`xian-malachite --config ./node.json check-config` to check the actual peer ID,
validator address, chain ID and genesis domain before starting.

## Peer authentication

Generate an independent peer key with
`xian-malachite peer-keygen --output ./peer-tls.key`. Keep the seed at mode
0600. Verify the printed `peer_tls_pin` (SHA-256 of ML-DSA-65 DER SPKI) and
the network peer ID with every operator over an independent channel. In
`node.json`, add a binding for each trusted **remote** node, including
replicas. Replace the placeholders below.

```json
{
  "peer_tls": {
    "key": "peer-tls.key",
    "peers": [
      {"peer_id": "<remote libp2p ID>", "pin": "<64 hex digits>", "relay": "10.0.5.1:26658"}
    ]
  }
}
```

The existing `peers` and `mempool_peers` arrays select outbound destinations.
Use literal IP/TCP multiaddresses ending in `/p2p/<peer_id>` and the exact
relay socket in the corresponding binding. Omitting `relay` grants consensus
network access only. No binding grants voting rights. Check the local
`peer_tls_pin` with `check-config`.

Use separate private regular files for the network, peer TLS and validator
seeds. Symlinks are rejected. At startup, replicas and validators check local
seed separation against genesis and any configured signer. The roster also
rejects pins derived from any of those ML-DSA-65 validator keys. The node
checks the previous, current and scheduled validator sets after recovery.
On a certified change it checks the scheduled set before acknowledging
the decision. Within one process and fixed peer roster, a check can be
reused only for an identical public key in the same position of the last
successfully checked set. A conflicting remote TLS pin is
disabled for consensus and relay for the rest of the process, including
open connections. A local seed collision stops this node. Keep the
validator signing history intact and coordinate replacement of the
conflicting transport identity before restarting. Local rosters never
determine consensus membership or block validity.

The relay accepts one inbound session per authenticated peer ID, independent
of its outbound connection. A replacement can connect once the previous
session closes or times out.

Both TCP services require mutual TLS 1.3 with raw ML-DSA-65 public keys,
X25519MLKEM768 and AES-256-GCM. Each handshake binds the service and genesis
domain through ALPN. There is no resumption, early data or classical
negotiation on this profile. Consensus and sync additionally check the
inner Noise peer ID against the authenticated pin. See the
[transport patch](transport/README.md) for the upstream boundary and
[dependency replacements](patches/README.md) for build inputs.
Only an Ed25519 development network with every peer and relay endpoint on
loopback can omit `peer_tls`. That mode uses Noise and plaintext relay.

Rosters load once at startup. Coordinate the first upgrade across all
peers because older nodes cannot connect. For rotation or revocation,
isolate the old host, replace the binding everywhere, review new configuration
digests and restart affected nodes to close existing sessions. Keep private
interfaces and firewall limits in place.

## Consensus and durable state

The node waits until the scheduled genesis time before starting consensus. On
every start it then waits until enough entries of `peers` are connected to form
a quorum with it, counting all of them as validators of equal power. Consensus
sends its first proposal and votes only once and repeats votes after five
seconds, so messages sent to nobody could delay the first block by about eleven
seconds. After three seconds the node starts anyway and logs a warning.

The node logs its own warnings and the errors of the consensus engine. Set
`RUST_LOG` to choose other levels. A call that the application does not answer
within ten seconds shows as `the application has not answered yet`.

A node that stands still for one minute because no peer offers its next block
logs `cannot catch up` with that height. Either no peer is reachable, or all of
them have pruned the block. The warning repeats after ten minutes and then every
hour. A slow sync and a chain that waits for votes do not cause it.

A live proposal may be up to five seconds ahead of the receiving validator's
clock. When a certified parent is already beyond that limit, a proposal may
advance its time by one nanosecond. Synchronization and replay validate
monotonic committed time so historical verification stays independent of the
local clock.

The node persists duplicate votes observed by Malachite and can include up to
16 proofs in a later proposal, within the genesis evidence byte budget. Each
proof is checked against the validator set from the height of the duplicate
vote. The application uses the committed parent and the rooted evidence
policy to decide if the proof is eligible for a penalty. A proof expires
when both the height and time limits have elapsed. A quorum certificate
reports participation only for its signers. Malachite currently leaves
downtime penalties disabled.

Proof inclusion currently depends on a proposer observing and retaining the
conflicting votes. The protocol does not relay pending evidence separately
and does not carry proposal-equivocation or light-client attack proofs.

The application stages execution against the agreed parent height and root. The
node durably writes the block, receipts, and transaction index directly to their
final redb locations. A pending checkpoint hides those records until the
application commits the exact block ID, height, and root in LMDB. The node clears
that checkpoint and advances the durable head in one write transaction. On
startup the node either replays the journal against the parent or publishes the
records already committed by the application. An unfinished decision requires a
runtime that understands its pending checkpoint format. Startup and offline
pruning require the running application to report the chain ID from the
node's genesis. Startup matches the committed height, time and application
root, plus the block ID from height one. Before replaying or publishing an
unfinished decision the node rechecks its certificate, parent, timestamp
and validator updates. If any of these are missing or
disagree, verify that both processes use the same release and genesis and
recover the matching stores.

Every stored block row starts with the SHA-256 of the rest of the row, and
every read checks it. The checksum covers the whole row, including the
application hash, execution results and validator sets that no certificate
covers. Each read also checks that the value hashes to its block ID, that
the certificate decides that ID at its height, and that the value's height,
time and parent commit match the row. A row that fails (for example after
disk corruption) is not served. RPC returns an error, syncing peers get no
value for that height, and checkpoint export, snapshot validation and
pruning stop. The node logs `stored block failed its integrity check` with
the height and counts the refusal in
`xian_store_integrity_failures_total{reader="rpc|sync|prune|evidence"}` on
the `metrics_addr` listener's `/metrics` endpoint. Alert on any increase.
Checkpoint export and snapshot commands run against a stopped store, so their
refusals show as the command's error instead. Restore such a node from a
trusted snapshot or checkpoint.

The checksummed rows are chain store format `xian-chain-store/2`. The node
writes the format into a fresh store and refuses to open any store without
it, including every store written before the checksum, with `chain store
format 1 is not supported`. Start such a node from a fresh home or restore a
snapshot taken by this version.

Keep the Rust store, consensus WAL, network and validator keys, validator signing journal,
and Xian application store together when restarting a validator. By default
the journal lives at `<validator_key>.signing.redb`. One native process can
hold a local journal at a time. If signing history is lost, retire the former
validator key and enroll a fresh key through governance.

A validator can use `remote_signer` in its node configuration with a private
Unix socket and the approved public consensus key in hex. The signing host
keeps the only authoritative validator key and journal. It accepts one node
session at a time. The operator [recovery runbook](https://docs.xian.technology/node/recovery-plans#malachite-validator-signing-and-recovery)
covers enrollment, authenticated forwarding, host handoff and certified
recovery after losing the node store.

Export committed history with `checkpoint-export` while the source native
node is stopped. Obtain the archive SHA-256, height, block hash and
application hash through an independent trusted channel. Run
`checkpoint-restore` against a fresh replica and its private application
process. Restore replays the certified history through Xian and retains its
blocks and receipts. Start the application again for a repeat import or to
run the replica after import, since the application shuts down when its
exclusive native writer disconnects.

The RPC listener bounds the file handles and memory its clients can hold:

- 512 connections, or half of the process's file handle limit if that is
  lower. Further clients wait to be accepted. The metrics listener has 16
  connections of its own. Allow the process at least 1,024 file handles.
- 75 seconds for the next request on an open connection, 30 seconds for a
  request body to arrive, and 30 seconds without progress on a reply.
- 256 MiB for request and reply bodies over 64 KiB. A request that finds the
  budget taken gets a retryable HTTP 503.
- 16 flat parameters per request. Nested parameter values are refused.
- 64 slots for the requests that read stored blocks (`block`,
  `block_results`, `tx`, `commit`, `blockchain`, `validators` and
  `committed_blocks`), of which four read at the same time. A request that
  finds every slot taken gets a retryable `too many pending committed block
  requests` error.
- 64 WebSocket connections, of which eight receive a block at the same time. The
  node sends a ping every 30 seconds and drops a client that answers neither of
  two.

Public application reads use separate bounded sessions so they can close or
wait on an indexer independently of consensus. The RPC only returns
application checkpoints that have been published by the Rust node. A read that
lands in the publication window waits up to 500 ms for Rust to publish that
checkpoint, then returns a retryable RPC error if it remains unpublished.

### Protocol schedule

`GET /status` returns `result.protocol_info`, read from the application's
`/protocol_status` query at most once per committed block: the protocol of
the next height, the supported protocols and the next scheduled upgrade.
Heights are strings; `next_upgrade_*` fields are null when none is scheduled.
The `metrics_addr` listener exports `xian_protocol`,
`xian_protocol_upgrade_height` (0 if none) and
`xian_protocol_upgrade_supported` (1 if none or supported). Alert when the
last one is 0: the node stops after the height before the upgrade.

When the application stops because this release cannot run the next height,
it answers with or logs `protocol stop: …` and exits with status 86. The node
then exits with status 86 too. Install a release that supports the scheduled
protocol and restart. `snapshot-export` and `snapshot-restore` exit with
status 86 as well when the snapshot needs a newer protocol.

### Signing observations

`GET /status` returns `result.signing` on every node. The same observations
appear under `xian_validator_*` on the optional `metrics_addr` listener's
`/metrics` endpoint. Keep this listener on the private monitoring network.

- `mode` is `local`, `remote` or `replica`. A replica has no signer.
  `session_up` reports a loaded local signer or a remote session with no
  detected failure. It does not actively probe the signing host. Losing a
  remote session stops the node, so monitor failed scrapes too.
- `expected` is true at a positive committed height when the signer belongs
  to the current validator set and the node is outside catch-up.
  `expected_since_height` records the first such height after process
  startup or roster entry. It reads zero while inactive or syncing. Brief
  synchronization preserves the existing baseline when participation resumes.
- `last_prevote_height` and `last_precommit_height` are the highest heights
  successfully signed by this process, including nil votes. They may lead
  the committed head by one and start at zero on restart. A failed operation
  increments `failures_total` without advancing either height. The counter
  covers consensus signing, including journal refusals and remote signing
  errors, and resets on process restart.

While the chain advances and signing is expected, compare the committed
height with the greater of the precommit height and the participation
baseline. Investigate sustained gaps alongside peer and signer health.
These observations cannot establish vote delivery or justify penalties.
Healthy votes can be absent from a quorum certificate.

### Transaction distribution

Use matching node releases on all peers. The `XIANTX02` handshake binds
the relay to its chain. Live and reconnect traffic announces the SHA-256
ID of each signed transaction of at least 256 bytes. Smaller transactions
travel inline. The receiver requests missing IDs on the same connection.
Live offers skip the authenticated source. The sender can serve locally
admitted and proposed bodies from a FIFO cache bounded by 64 MiB and
32,768 entries. Cache hits never authorize a transaction.

A request made in response to an announcement suppresses duplicate
announcements for up to five seconds while that connection stays open.
A reconnecting peer announces its pending queue before live traffic.
Compact proposal reconstruction can ask a peer for a body before it
announces that transaction. Such requests leave the receiver free to
act on the first announcement, including one in a reconnect snapshot.
Different peers can deliver bodies in different orders.

The receiver can fetch one more requested body while the preceding
transaction waits for admission. Both bodies count toward the shared
frame limit. If the request writer fails, the receiver finishes the
current admission and submits any complete frame already read, in order.

Before asking the application to prepare a new proposal, the node fills
each sender's candidate positions, in FIFO order, with that sender's
pending transactions in ascending nonce order. So a sender's lowest
pending nonce is always listed before its later ones, even when the later
ones arrived first. It uses the sender and nonce the application reported
when it admitted each transaction, so it never parses transactions. The
node maintains this nonce order as transactions arrive and leave. It can
stop reading the queue as soon as the candidate budget is full. The
application remains responsible for the final selection. Transactions
outside the bounded candidate list can still be skipped. This preference
leaves the FIFO mempool, relay snapshots and validation of incoming blocks
unchanged.

The node also tells the application which candidates may not skip a
nonce. A candidate waits while a lower nonce from its sender is pending
here, and for three seconds after it arrived for a lower nonce that may
still be in transit. A transaction that would overtake such a nonce stays
pending for a later block instead. After the grace period, a sender's
lowest pending nonce may skip a nonce that never arrived.

After each commit the node rechecks up to 16 pending transactions against
the new state. Each pass covers the queue that existed when it began.
New arrivals can fill out the last batch, but they cannot keep older
transactions from being checked again.

A round-zero proposal of at least 16 KiB can carry an ordered transaction
ID list when it saves space. The signature still covers the canonical
block ID. A receiver can request missing bodies on inbound relay sessions
for up to three 300 ms windows. Reconstructed bytes must match the signed
block ID and pass the ordinary proposal checks. A failed reconstruction
leaves the proposal unavailable. Re-streams, later rounds, the durable
store and certified sync use full blocks. No extra listener is needed.

## Certified snapshots and retention

Malachite ValueSync fetches decided values and certificates. Xian supplies
the retained history and verifies state snapshots. `snapshot-export` packages
the stopped stores and a signed successor obtained with `snapshot-witness`.
`snapshot-restore` requires independently trusted archive and checkpoint
commitments. It recomputes the LMDB root, verifies both the head and successor
certificates, and installs the public stores into a fresh verifier-only home.
The successor commits the restored application root. Reports name the
`protocol` the snapshot height ran under. The archive digest also
authenticates historical validator context and receipts. Validation checks that
each compact historical evidence record resolves to a retained validator roster
and verifies the digest and encoding of each roster.

If installation is interrupted, keep both processes stopped and repeat
`snapshot-restore` with the same archive and trusted checkpoint. The installer
checks existing files against the verified copies, then publishes the proof,
chain and finally `data.mdb` using atomic renames that refuse to overwrite
existing files. Use a filesystem that supports this operation. If an earlier
restore left a hard-linked `data.mdb`, restore into a fresh replica home.

Nodes keep full history by default. A stopped replica's `prune-history`
command verifies its published application checkpoint and rooted evidence
window. It retains historical validator and time metadata for proof
verification, deletes eligible block and receipt records together, and
advances the floor advertised by ValueSync and the RPC. Keep an archival
source for the removed receipts and replay history.

### Automatic retention

Omit `retention` in `node.json` or set it to `{"profile":"archive"}` to keep
all available history. This is the default even on signing validators.
To opt in, first verify that an independent archive can serve older blocks
and receipts. Add a field like this one to the node configuration.

```json
{
  "retention": {
    "profile": "validator",
    "keep_blocks": 500000,
    "archive_confirmed": true
  }
}
```

Use `validator` with a local or remote signer and `replica` on unsigned
nodes. The example count is illustrative. The minimum accepted value is two.
The archive flag records an operator assertion. The node does not probe
the archive. Recheck its coverage regularly. Changing back to `archive`
stops further automatic removal after restart. It cannot recover old rows.

For a storage budget, replace `keep_blocks` with `max_history_gb`, or set
both to protect a larger minimum. For example, this validator targets
100 decimal GB of block and receipt history and keeps at least 50,000 blocks.

```json
{
  "retention": {
    "profile": "validator",
    "max_history_gb": 100,
    "keep_blocks": 50000,
    "archive_confirmed": true
  }
}
```

Use a positive whole number of GB (1 GB = 1,000,000,000 bytes). With the
budget alone, the minimum is two blocks. Below or at budget, the node
keeps everything. Above budget, it removes the oldest eligible blocks
until the remaining history fits or a retention requirement stops it.
With only `keep_blocks`, the node prunes eligible blocks beyond that count.

The budget measures encoded, committed block rows including receipts and
checksums. Leave additional space for the transaction index, database
overhead, evidence metadata and other stores. An existing database can
exceed the budget during the background scan after startup.

A background task checks eligibility every two seconds once the committed
height exceeds the minimum. It waits at least 100 ms between active
passes. Each pass removes at most 64 blocks and 8,192 transaction entries.
It targets 16 MiB of encoded decisions per pass and allows one larger
block to make progress. Checkpoint drift, pending decisions and unavailable
policy data defer maintenance. Both automatic and offline pruning preserve
the live evidence window and the enabled BDS verification checkpoint.

The retained count can exceed the requested minimum under sustained load.
Watch the earliest and latest heights in `/status` and actual disk growth.
Freed database pages can be reused internally. Online pruning does not
compact files, reduce LMDB state, remove Postgres rows or reclaim signing
history. Provision headroom for peaks, retained evidence and maintenance.
See [pruning and inspection](../docs/SNAPSHOTS_AND_PRUNING.md#pruning)
for cutoff rules, offline validation and compaction.

## Committed block and transaction feeds

Use `GET /committed_blocks?after_height=0&limit=1&wait_ms=1000` to replay
committed blocks from the beginning of a fresh chain. The response includes the
chain ID, earliest and latest available heights, and `next_after_height`. Each
entry contains the RPC `block_id`, `block`, and `block_results` for the same
durably published block. The header carries the previous application hash, and
the result carries the application hash after executing the block.
The `block.evidence.evidence` array includes the native duplicate votes
carried by the block. Each `xian/MalachiteDuplicateVoteEvidence` record contains
`value.vote_a` and `value.vote_b`, each with the infraction height, validator
address and base64-encoded `malachite.signed_vote`.

Persist `next_after_height` after consuming the page and use it as the next
request's `after_height`. An empty page leaves the cursor unchanged. Omit the
cursor to start at the current tip. The maximum page size is four blocks, and
the maximum wait at the tip is ten seconds. A cursor outside the retained range
returns an RPC error. Confirm the chain ID when resuming from another endpoint.
For a BDS-enabled application, point `[bds].rpc_url` in the node's `xian.toml`
at its Malachite RPC listener. The follower reads through this published feed
so that index rows only refer to blocks with committed receipts.

Existing subscribers can connect to `/websocket` and subscribe with
`xian.event='NewBlock'`, `xian.event='Tx'`, or
`xian.event='Tx' AND EventName.contract='contract_name'`. The connection starts
each subscription after the published tip and emits only committed data.
Clients that need to resume after a disconnect can replay committed history with
the paged feed. A subscriber that takes more than two seconds to receive a
block's events, or falls 64 blocks behind, is disconnected.

Append up to three exact indexed predicates to the contract query, for example
`xian.event='Tx' AND Transfer.contract='currency' AND Transfer.to='bob'`.
Every predicate must match the same emitted event. Each matching transaction
includes the complete receipt and `TxResult.matchedEventIndexes`, the zero-based
positions in its contract event list. The optional synthetic state write event
is excluded from this numbering. Each connection supports 32 subscriptions
and requests up to 32 KiB. See the [query grammar](https://docs.xian.technology/api/websockets#indexed-event-filters).
