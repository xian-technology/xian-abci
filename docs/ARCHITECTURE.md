# Architecture

`xian-abci` contains the Rust Malachite node and the deterministic application
runtime that invokes the contract engine.

Main areas:

- `malachite-node/`: Malachite consensus host, transaction queue, block journal,
  and client RPC
- [`native-app/`](../native-app/README.md) initializes a fresh isolated store
  and runs checkpoint replay and local proposal rehearsals through the same
  private protocol and Rust VM. Admission and one-shot reads share one
  application thread with consensus. Queue checks, proposal packing and
  queries read committed state until CommitBlock publishes the new parent.
  Simulation workers pin the selected parent and fork an isolated VM view
  for each estimate trial. They cannot publish writes. The optional native
  XIAN pool uses the existing Rust VM verifier. Genesis pins the pool and
  currency programs, and restart checks the committed pool identity.
  Wallet proof generation and BDS indexing run outside the validator.
- `src/xian/xian_abci.py`: runtime assembly, startup wiring, and ABCI dispatch
- `src/xian/malachite_application.py`: Malachite genesis, proposal boundary,
  and application restart validation
- `src/xian/methods/`: ABCI request handlers and query surfaces
- `src/xian/processor.py`, `execution_engine.py`, and `execution_policy.py`:
  transaction execution flow; every transaction runs in Rust. Blocks run
  serially in the `BlockExecutor` (`processor.process_block`, which turns each
  outcome into its receipt; metering, fees and fee rewards follow the chain's
  fee policy), and so do the unmetered system transactions (epoch rebalance,
  evidence penalties: `processor.process_system_tx`); readonly simulations,
  contract-view queries and genesis contract deploys run one call with the
  same Rust code (`xian_vm_core.execute_tx` over a fork of the pending state,
  or the genesis driver's own). There is no Python per-transaction path.
  `execution_engine.py` keeps the startup checks that the installed vm-core
  and compiler implement the node's execution and admission revisions
  (`build_vm_runtime`) and the VM context of an external call
  (`vm_call_context`). The chain chi rate rule (`validated_chi_rate`) and the
  stored bytes a state root hashes (`stored_value_bytes`) come from vm-core.
- `src/xian/services/`: BDS and offline application snapshot services
- `src/xian/dashboard/`, `metrics.py` and `simulator.py`: optional
  node-adjacent surfaces
- `src/xian/utils/state_patches.py` and `src/xian/tools/state_patches/`:
  governed state-patch loading and execution
- `src/xian/node_setup.py`: reusable home and configuration helpers
- `src/xian/cli/`: backend-oriented command entrypoints
- `tests/`: unit, integration, governance, and system coverage

Dependency direction:

- consumes `xian-contracting` for execution semantics
- consumes `xian-runtime-types` for shared deterministic values
- consumes `xian-configs` for canonical contract bundles and network assets
- is consumed by `xian-cli` and `xian-stack`

## Consensus and execution boundary

The Rust node and application negotiate a versioned protobuf protocol over a
private Unix socket. The node owns consensus and the transaction queue. One
consensus session drives proposal validation, block execution and rechecks.
On this session the Rust node and Python application each check their send
buffer once. If it is smaller than one 64 KiB reply chunk, they request
256 KiB to reduce stalls on large requests and replies. The kernel decides
the actual size. The session can proceed if the option is unavailable.
A single separate CheckTx session serves new submissions and peer relays.
An accepted CheckTx names the transaction's sender and nonce. The queue keeps
one pending transaction per pair: a different transaction with a taken pair is
refused (`codespace` `mempool`, code 1) unless the pending one no longer passes
CheckTx. This is queue policy only; proposals may carry either variant.
For blocks containing only valid currency transfer entries, a worker runs
the VM while the event loop checks compact spends against committed LMDB
with an empty overlay. Mixed and other contract blocks run on the event
loop to avoid competing with admission for CPU. Requests requiring the live driver
wait for the transition lock. Application profiling keeps execution on the
event loop so the profiler sees one ordered sequence of scopes.
Public application reads use independent, bounded read sessions and the RPC
checks their height against the Rust publication head. Read sessions can
close independently of the consensus session.

In the [private Rust application](../native-app/README.md#rehearse-admission-and-proposals),
the admission connection checks transactions directly on its socket
worker. The worker shares the committed LMDB environment with the
application thread and creates a fresh view for each check. A lock
excludes InitChain and CommitBlock during the check. Proposal handling,
finalization and ordinary queries can proceed concurrently with admission.
The worker releases the lock before writing its reply.

The application creates one Rust `BlockSession` per driver. It orders the
evidence and clock services, batch admission, nonce staging, pending
penalties, epoch rebalance and commit preparation. The Python block host
supplies the chain-specific services, protobuf results and asynchronous
worker scheduling. The worker must exit before cancellation rolls back
the overlay and staged root. Only the session holds the detached writes
while the driver serves the committed parent.

What the chain itself changes in a block is in no transaction receipt:
penalties, epoch rebalances, time records, governed patches and the node's own
records. FinalizeBlock returns it as one `SystemReceipt` event whose `data`
attribute is a receipt with `events` and `state`. Both applications take it
from the VM overlay, and the indexer projects it after the block's
transactions and patches.

Each proposal and finalization pass creates a new admission context for
the current account registry, fee policy and sender nonces. Batch input
preparation can reuse exact wire documents without reusing a decision.
The VM prepares the root from the overlay's stored bytes and records the
changed leaves for rollback. A failed atomic write restores the detached
state for retry. The application refreshes live policy and signals the
indexer only after storage succeeds.

The Python host checks the native VM API as well as policy revisions before
initializing execution state. An older wheel can report the same revisions
and still lack a required operation. Proposal decoding and selection,
batch admission, executor input preparation, block sessions and state-root
staging require their native implementations. A missing operation prevents
startup. The individual and Python reference paths live in tests only.

The [private transport](../src/abci/README.md) keeps the wire format of
a single finalization reply. The VM releases compact success values after
encoding their receipts. For admitted V2 documents, the application encodes
the shared block metadata once and hashes each complete document as sorted
ASCII JSON. It builds events in the final protobuf, retaining the state
changes needed by evidence policy.
The writer sends the envelope and nested messages in bounded chunks.
Malachite can borrow receipt data from the received frame while decoding.
The full decision still goes into the journal. During checkpoint import,
replay compares the entire regenerated decision with the archived one
before releasing the duplicate and staging the verified original.

The consensus host checks parent votes and evidence and prepares the
finalization request before acquiring exclusive application access.
Finalization, durable staging, commit, publication and mempool reconciliation
stay serialized. While the node stages the hidden journal entry, admission
can continue against the committed parent. The node drains admission before
the application commit and holds the lock through publication and queue
reconciliation.
The journal writes the decision directly into reserved
database space and indexes the earliest position for each transaction hash.
The relay reuses the last two committed indexes to drop late peer copies.
In-flight peer requests for the same hash share one admission attempt.
The [transaction relay](../malachite-node/README.md#transaction-distribution)
announces hashes and sends requested payment records in binary when possible.
The relay tracks which connection announced a missing body. Closing that
connection permits an immediate retry on the next announcement. Compact
proposal requests can target peers that lack the body, so they neither
suppress the first announcement nor replace its connection on retry.
Compact proposals reference ordered signed transaction IDs. The host checks
the proposer signature and reconstructs the canonical block before normal
validation and persistence. The transport cache does not determine validity.
For local proposals the node builds a byte-bounded candidate list in FIFO
order, but each sender's positions take that sender's pending transactions
in ascending nonce order, using the sender and nonce the application
reported at admission. A sender's later nonces that arrived first therefore
never fill the list while its lowest pending nonce is left out, and once a
sender's next nonce does not fit, its later ones are not listed either.
Other senders and transactions without a nonce keep their positions. The
pool, peer snapshots and incoming proposals keep their original order. The application still applies authorization and budgets,
and can order adjacent compact spends from one sender. ProcessProposal
still rejects non-increasing sender nonces.

The node also marks candidates that may not skip a nonce. A candidate is
held while a lower nonce from its sender is pending in this node's pool,
and for three seconds after its arrival, so a lower nonce still being
relayed can arrive first. The application proposes a held candidate only
when it directly follows its sender's committed or already selected nonce.
A sender's first nonce is zero. After the grace period, a candidate with no
lower nonce pending here may skip as before. Holding is proposer policy;
block validation still accepts any bounded nonce jump.

Genesis state and its height-zero application root are written in one LMDB
transaction. For later blocks, `FinalizeBlock` confirms the agreed parent
height and root, stages writes and returns receipts, the new application root
and validator updates. The node journals the decided block and execution
response before requesting `CommitBlock`. The application checks that the
requested block ID, height and root match the staged state, then records them
atomically with that state. It accepts repeat commits of the same checkpoint.
The node uses `Info` on startup to reconcile any pending journal entry.

Validator updates from block `h` take effect at height `h + 2`. Each block
after the first carries a verified certificate for the previous block. A
quorum certificate can omit votes from healthy validators, so the application
disables automatic downtime penalties. Fresh chains select Ed25519 or ML-DSA-65
validator keys in genesis. The node can propose verified duplicate votes and
the application applies eligible penalties using the rooted evidence policy.

## Account authorization

Xian keeps account IDs at 64 lowercase hexadecimal characters. Balances,
contract ownership, allowances, fees, signer context and nonces continue to use
that ID. Each registered account has two signing authorities, active and
recovery. Each authority needs both its Ed25519 and ML-DSA-65 private keys.
The recovery authority can replace lost active keys. A transition sets a new
epoch and replaces both authorities. The old keys cannot spend or recover.

The committed key `_accounts.policy` selects the account rules.

| State | Admission rules |
| --- | --- |
| Absent | Ordinary legacy transactions from unregistered senders. Any existing registry entry blocks legacy authorization. |
| `{"version":1,"enrollment_open":true,"transition_chi":1000}` | A legacy owner can enroll independently generated active and recovery keys. Closing enrollment prevents new Ed25519-authorized migrations. Registered users keep hybrid spending and recovery. |
| `{"version":2,"transition_chi":1000}` | Every sender requires hybrid authorization. The first transaction of a new account carries its public keys, so nobody registers. ML-DSA-65 validators and disabled BN254 proofs are required for hardened genesis. |
| `{"version":2,"enrollment_open":true,"transition_chi":1000}` | The same, and each address that genesis listed can enroll once with its old Ed25519 key. |

The transition costs shown are examples in chi. A paid transition reserves its
transaction budget, charges the rooted transition cost, settles the fee under
the chain fee policy and produces an ordinary receipt. Each sender may send
ordinary transactions before a transition in a block. Successful admission of
that transition excludes the sender's remaining transactions until the next
block, including when execution later fails for lack of funds. Other senders
continue normally. CheckTx and recheck read the last committed record. Commit
stores record, balance, nonce and root together.

An entry `_accounts.legacy:<address>` with the value `true` lists an address of
the previous network. Only genesis writes it, only under an open strict policy, and
only for a usable Ed25519 key without a record. The old key can sign one
`enroll` for this address and nothing else: no spend, no permit and no message
in a contract. The entry stays after the enrollment, and the record then refuses
a second one. A governed patch can change `enrollment_open` from true to false. It
can't open enrollment, add or remove the field, or write the list. The balances
of addresses that did not enroll stay where they are. A network with the native
private pool can't have `enrollment_open` at all, so an old key never reaches
the pool.

A fresh account's ID is the lowercase SHA3-256 digest of
`XIAN_ACCOUNT_ADDRESS_V1` followed by one zero byte and the four raw public
keys in active Ed25519, active ML-DSA-65, recovery Ed25519, recovery ML-DSA-65
order. A migration keeps the existing ID. In the strict profile an ordinary
spend consists of the five bytes `58 49 41 4e 01`, the 3,401-byte hybrid
signature frame and the canonical V2 payload in UTF-8. The node computes the
transaction ID over those original bytes. Version 1 spends and all
registry transitions retain the signed JSON envelope in lowercase ASCII hex.
Each policy accepts exactly one wire representation for one signature.

### Openings

In the strict profile the first transaction of an account is an opening. It
starts with `58 49 41 4e 02`, and the 3,968 raw key bytes stand between the
frame and the payload, in the order of the address. The active pair signs with
the role `opening`, so neither form can be turned into the other. The rules:

- The decoder refuses keys that are not the ones of the sender's address.
- Authorization needs no committed record, or one that equals the carried keys
  at epoch 0. A second opening that lands after the first is therefore valid.
- The keys cost nothing. The minimum budget, the metered size and the charge for
  unused chi use the transaction without them. Block, pool and transaction size
  limits count every byte.
- The execution stores the record once it has reserved the fee, also when the
  call fails. A sender that cannot pay gets no record.
- Authorization reads only the parent, so an ordinary spend or a rotation has to
  wait for the block after the first opening.
- CheckTx looks at the nonce, the budget and the balance before it checks the
  signatures. An address without money costs a node no signature check.

The registry function `create` of earlier releases is gone in both versions.

New deployments provide public records to the genesis builder. Existing-chain
operators must perform any migration while Ed25519 still authenticates their
legacy owners. The native runtime and compiler revisions are pinned by genesis.
A transition from a previous runtime or from migration policy to strict policy
requires a coordinated network upgrade with an independently verified state
checkpoint, custody records and an audit of deployed contract authorizers.
A governance patch can close version 1 enrollment. It cannot install version 2,
reopen classical authorization on version 2, enable BN254 there, or rewrite
registry records. An upgrader must account for unregistered balances, account
and reward authorities, and contracts whose own business logic accepts external
signatures before choosing the new state.
