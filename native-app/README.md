# Native checkpoint replay and proposal rehearsal

`xian-replay` is a development application for testing a Rust validator
against certified history. It runs one private Malachite consensus session
on a disposable replica. The existing `xian-malachite checkpoint-restore`
client authenticates the archive and certificates and compares each complete
reconstructed decision with the archive before requesting a commit. Always
use that client with independently trusted checkpoint values. The application
socket itself trusts its local caller.

The application uses the same Rust transaction engine, compiler and LMDB
format as the Python application. It has no Python bindings or interpreter
dependency. It initializes its own state from the genesis file. Python
provides the reference implementation for tests. Live networks continue
to use `xian-abci`.

## Test from matching source checkouts

Use the repository's development prerequisites, including Python 3.14,
Rust 1.98 or newer, the sibling contract fixtures and a sibling
`xian-contracting` with the VM's `validator` feature and `xvm-host-api-3`.
The store checks the parent marker in the same LMDB write transaction
that persists the overlay. It finishes reading the marker before updating
any key. From `xian-abci` run

```sh
uv sync --locked --group dev --reinstall-package xian-tech-vm-core
./scripts/validate-replay.sh
```

The script runs the Rust checks, builds the application and verifies that the
dependency tree excludes PyO3. It runs the current Python and native paths on
independent stores. The native process runs with an empty executable search
path. Fresh-store tests compare Info before initialization, InitChain replies,
validator order and powers, every stored key and value, repeated requests,
restarts and the first paid block. They check that a rejected initialization
leaves the store empty. The socket test compares full replies through deployment,
transfers, failed calls, duplicate-vote evidence and an empty block. It kills
the process on both sides of commit, tests mismatched and repeated requests
and reopens native state in Python.

The account histories use the same signed transactions on both stores.
They compare accepted and rejected proposals, complete replies, checkpoints
and every committed key and value. Cases include failed fee reservations,
stale keys, a restart during rotation and an identical retry. Separate tests
send rejected batches directly to FinalizeBlock to compare error bytes,
valid calls in the same batch, fees, nonces and recovery on both stores.

## Restore an existing local test archive

1. Choose a **new** private, short directory path for the disposable
   application home. From `xian-abci`, run
   `native-app/target/release/xian-replay init GENESIS HOME` once. This
   copies the genesis file, creates an empty LMDB store and records the
   file digest in `HOME/replay-seed` to detect accidental changes. Discard
   an incomplete setup. The command refuses existing homes.
2. For a history with governed patches, copy the approved JSON files into
   `HOME/config/state-patches/` before starting replay. Include all bundles
   needed from the starting height through the checkpoint. The archive
   contains governance decisions. Supply the corresponding local files
   separately, as on a live node.
3. Run `native-app/target/release/xian-replay HOME` in a terminal. With a custom
   Cargo target directory, use the binary from its `release` directory.
   It checks the genesis file digest and any durable root, then listens
   on `HOME/replay.sock`.
4. Give the Malachite replica a separate new data directory, the same genesis,
   no validator key and the socket path as `abci_addr`. Use the usual
   `checkpoint-restore` command with trusted height, block hash, application
   hash and archive SHA-256. The replica must report the expected checkpoint.
   The application exits when that connection closes.
5. For interrupted restore tests, restart the application and repeat the same
   restore with the same replica data. Never open a live validator home,
   share this store with a running Python process or promote a test replica.
   Only LMDB is authoritative. The Python application rebuilds the derived
   latest-block JSON file when reopening the store.

## Inspect or install a full-store snapshot

Use `xian-replay --inspect-malachite-lmdb PATH` on a stopped copy of the
LMDB directory. It opens the database read-only without a lock file,
checks the execution schedule and evidence policy and recomputes the state
root. It prints the committed height, application hash, consensus block ID,
nanosecond timestamp and the protocol that height ran under as JSON. A
snapshot whose next height needs a protocol this build lacks is refused with
exit status 86. This check alone does not authenticate a chain or a snapshot
archive.

For [certified snapshots](../malachite-node/README.md#certified-snapshots-and-retention),
pass `--app-bin /absolute/path/to/xian-replay` to both `xian-malachite
snapshot-export` and `snapshot-restore`. Keep using the node's independent
checkpoint and archive trust inputs. The default inspector is still
`xian-abci`.

Prepare a fresh non-signing destination with `xian-replay init-snapshot
GENESIS APP_HOME`. This pins the original genesis bytes and leaves the
database absent until the node installs it. `xian-replay check-home APP_HOME`
checks the pin without opening the store. Use the same `APP_HOME` for
`--app-home` and for `xian-replay serve` after a successful restore. Keep
the replica stopped during verification and any interrupted-install retry.

## Rehearse admission and proposals

Use a fresh private home as above. Run `xian-replay serve HOME` to keep
`HOME/replay.sock` available for an admission connection alongside one
Malachite consensus connection. Open consensus before admission.
A consensus disconnect ends the session and closes the other sockets. The plain
`xian-replay HOME` command still accepts a single consensus connection.
Both commands take the exclusive store lock before replacing a stale socket.

The admission connection accepts CheckTx. The consensus connection also
accepts CheckTx, RecheckBatch and PrepareProposal. Initialize the store
before sending transactions. The admission worker checks each submission
against the committed store with a fresh, empty overlay. It can run while
the application thread handles reads, proposal checks or FinalizeBlock.
InitChain and CommitBlock exclude admission for the full publication
step, so a check sees a single committed parent across all its reads.
The consensus connection continues to run on the application thread.

- CheckTx verifies the wire, authority, nonce and fee limits. In paid mode
  the sender must cover the fee reservation. Execution decides whether the
  sender can also spend the transfer amount. The raw limit is the local
  default of 4 MiB per transaction.
- RecheckBatch checks up to 16 transactions independently against the
  supplied checkpoint. A stale checkpoint or oversized batch returns an
  error and leaves the connection usable.
- PrepareProposal keeps the supplied transaction bytes and skips candidates
  that fail admission or do not fit. It charges byte and chi budgets only for
  selected transactions. It may reorder adjacent compact spends from one
  sender by nonce. An accepted account transition closes that sender for
  the block. The proposer leaves balance checks to execution.

## Read committed state and simulate a call

In `serve` mode, open a fresh Malachite v1 `ROLE_READ` connection for each
Info or Query request. Reads can start before consensus connects. The server
allows up to 64 readers, five seconds to complete the handshake and ten
seconds per read after the handshake. Closing a reader leaves consensus and
admission available. The single-connection replay command remains unchanged.

Use height zero or the latest committed height with `prove=false`. A read
between FinalizeBlock and CommitBlock still sees the previous parent. The
private profile covers health, ping, disabled performance reporting, stored
values, key pages, next nonces, contract metadata, validator views, evidence
and retention policy, patch inventories and MatRiCT ledger pages. Resume
key pages with `next_after_hex` as `after_hex` for unambiguous storage keys.

For `/contract_methods` and `/contract_vars`, the application prefers the
stored IR. On source-only archives, it reads module-level exports and
storage declarations throughout the file. Method arguments include
keyword-only and variadic parameters in declaration order.

Send one JSON call in the data of `/simulate_tx` or its hexadecimal bytes in
`/simulate_tx/<hex>`. The decoded limit is 131,072 bytes. Each estimate pins
one committed snapshot. Every trial starts from that snapshot and discards
its writes. The response describes the result, proposed writes, events and
chi estimate. A simulation reserves no nonce or balance. A later proposal
can encounter different state or policy.

Up to two workers run simulations outside the consensus thread. The caller
waits up to three seconds. A timeout or disconnect leaves the slot occupied
until execution actually finishes. Shutdown waits for workers to release
their snapshots before unlocking the store. Ordinary queries still share the
application thread with consensus.

Use disposable local chains only. BDS, historical reads and Merkle proof
queries are outside this profile. The tests check response bytes and state.
They do not establish latency under production load.

## Optional native XIAN pool

The default genesis leaves the pool disabled. For a private rehearsal, use
the local MatRiCT genesis profile. It requires a unique nonzero pool ID,
strict accounts, ML-DSA-65 validators, paid metering and an empty ledger.
InitChain checks the pool and currency sources against the pinned versions
and recompiles both to verify the declared executables. On restart, the
stored feature flag and pool ID must still match genesis.

The Rust VM verifies deposits, payments and withdrawals during execution.
A successful admission check does not guarantee a successful payment.
Simulation executes the same calls without consuming notes. A governed
patch cannot change the pool identity, ledger or escrow permissions. With
the pool enabled, activation also rejects changes to currency metadata or
code and attempts to turn off paid metering.

Read the committed ledger through `/matrict/status`, `/matrict/notes` and
`/matrict/serials`. For example, `/matrict/notes/start=0/limit=16` returns
the first page. Resume at `next` and check the returned height and app hash
when combining pages. The default and maximum page sizes are 16 and 32
notes or 128 and 256 serials.

The historical BN254 `zk` feature remains retired. An enabled historical
chain requires its original release. This rehearsal does not change the
launch profile or qualify the privacy properties of the pool.

## Native genesis

Use the fresh Malachite genesis file, including its initial validators,
consensus parameters and `abci_genesis` application commitment. The host
supports exported nonce keys in their original string form. Preserve the
trailing delimiter. A positive-height export cannot initialize a fresh chain.

Malachite sends InitChain on its private connection. The application stages
genesis entries, nonces and rewards in that order. It checks the effective
policies, validators, time, request and computed application root before
committing all state and the height-zero marker in one LMDB transaction.
After a lost acknowledgement the client can repeat InitChain at height zero.
After the first block the application refuses reinitialization. A nonempty
store without a marker stops startup.

## Governed state patches

The Rust host reads the inventory once at startup and compiles source changes
with the V2 compiler. Invalid bundles stop startup. At activation the host
checks each approval against the local bundle, including its hash, height,
governance contract and optional chain ID. A missing or mismatched bundle
stops that block. Correct the inventory and restart both sides of the restore
from their last durable state.

Preserve the exact bundle files. Each source change may omit `comment` or
supply a JSON string, including an empty string. Both applications reject
other types when loading the inventory.

Activation follows transaction execution and validator selection. The host
resolves all approvals before applying changes in patch ID order. Each policy
check sees earlier writes. Evidence retention covers the longest unbonding
period observed during the block. New code and fee limits govern calls from
the next block. Only CommitBlock persists the changes and execution hashes.

## Protocol schedule

`__execution_policy` holds the chain's execution schedule: the protocol each
height runs under. vm-core owns its format and rules; both applications read
the stored text as it is and refuse a schedule that is not in canonical form.
`xian-replay --version` lists `supported_protocols`, `test_protocols`,
`newest_release_protocol` and `protocol_stop_exit_code`.

When the next height needs a protocol this build does not implement, the
application logs `ERROR protocol stop: …` and exits with status 86: at startup
before it listens, and after the CommitBlock of the last height it can run. The
block is durable; the Commit reply is replaced by the stop. While an
unsupported upgrade is scheduled, it warns at most every 1,000 blocks.

After state patches and before evidence retention, each block applies the
protocol proposals governance approved in it: those with a `True`
`governance.protocol_changes:{height}:{id}` marker. Refusal reasons are only
logged. The `protocol_status` and `execution_schedule` queries report the
schedule. Build with `--features test-protocols` to add vm-core's test-only
protocol 2 for upgrade tests; never release such a build.

## Supported boundary

The host handles Info, fresh and repeated InitChain at height zero, CheckTx,
RecheckBatch, PrepareProposal, ProcessProposal, FinalizeBlock and CommitBlock. It supports paid and free metering. Account
authorization uses the committed policy and record for each sender.

- Without a registry, only classical calls are available.
- Version 1 accepts classical calls for unregistered senders, enrollment
  when open and JSON account calls for registered senders.
- Version 2 requires compact hybrid calls. An account without a record sends
  its public keys in the call. A strict genesis requires a strict
  policy on every restart. Without `enrollment_open` it forbids legacy enrollment.
  With it, addresses that genesis listed under `_accounts.legacy:` can enroll once
  while it is true. A governed patch can close it, but never open, add or remove it.

Creation, enrollment, rotation and recovery use the signed JSON envelope.
An admitted transition blocks further calls by that sender until the next
block, even when execution fails to reserve the fee. The VM applies the
record change and charges the policy cost. A failed transition leaves the
previous record in effect.

ProcessProposal rejects the whole proposal on the first invalid transaction.
When a caller sends such a batch directly to FinalizeBlock, each admission
refusal produces a code-1 error receipt in its original position. It consumes
no block budget, fee or nonce. Valid calls still execute in order. A contract
failure consumes the admitted nonce and follows the usual metering rules.
Storage and internal execution errors stop replay.

Do not infer launch support from an archive match.

## Private payment verification

The Unix replay host can verify one upcoming payment in an isolated copy
of its own executable while verifying the current one. Keep the executable
and installation directory protected. A helper receives only the public
network scope, payment record and resolved ring through a private stream.
No worker service or extra port is required. Set
`XIAN_MATRICT_VERIFY_PROCESSES=1` before launch for serial execution.
The default and `2` permit one helper. Other values select serial execution.

The parent charges and executes in block order. It reads state again,
checks the chain, pool, record and full ring against the outstanding job,
and enforces serial and output uniqueness at execution. A rejected job,
mismatch or worker failure causes local verification. This optimization
changes neither the chi schedule nor block limits.

## Experimental fees from private XIAN

Only enable this for a fresh local test chain with the matching VM and
wallet builds. Pass `private_fees=True` to the Python genesis builder with
the paid native MatRiCT pool, a unique pool ID and strict ML-DSA account
policy. The rooted pool key `con_native_shielded_pool.private_fees_v1`
is absent by default. Keep the genesis and execution policies consistent
across all nodes and on restart.

Standalone `XPF1` frames consume 45,000 chi for a withdrawal or 90,000
for a transfer. The signed fee must equal that charge at the live rate
in whole atoms. A public account nonce is never consumed. Serial conflicts,
price changes and invalid outputs prevent settlement. Fees, rewards, change
and any public payout settle together on success.

To allow the experimental XPF2 single-proof payment, also pass
`single_proof_fees=True` to the genesis builder. The independent
`con_native_shielded_pool.single_proof_fees_v2` marker requires the first
capability. Both are pinned on restart. The 97,253-byte frame consumes
45,000 chi and debits exactly the fee from escrow without a public payout.
It requires a matching wallet and the experimental verifier. Existing
XPF1 genesis files do not grant this capability.

The first check includes one or two proof verifications. Budget admission
capacity accordingly. Reusing verified public proofs still requires matching
ledger entries, valid owner signatures and current state checks. Keep this
feature off public networks pending independent security and load review.
