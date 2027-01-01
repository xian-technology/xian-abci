# Engine parity golden fixtures

These files freeze the outputs of the engine parity corpora
(`tests/integration/engine_parity_corpus.py`, contract sources in
`tests/integration/engine_parity_contracts.py`). The single-engine plan
(`xian-meta/docs/XIAN_SINGLE_ENGINE_PLAN.md`) moved these rules into the Rust
executor and then deleted the Python path (increment 9); the fixtures are
what proves that nothing changed on the way except the approved changes
listed below.

`tests/integration/test_engine_parity_corpus.py` checks that the production
path reproduces them byte for byte, running every block transaction in Rust.
Until increment 9 the Python path was checked against them too, up to the
first case revision 14 decides by a rule the Python path did not have (the
cases listed under "Explicit rules" below).

## Files

| File | Content |
|------|---------|
| `blocks_<corpus>.json` | On the production path, per block: each transaction's receipt as `ExecTxResult.data` carries it (writes, chi, rewards, reward records, events, result) and its code; the number and SHA-256 of the block's stored writes; the app hash. A block whose processing or receipt encoding raises is recorded as `halt` with the exception type: the node stops there and the block never commits. |
| `simulations.json` | The `simulate_tx` query response value of each simulation. |
| `contract_views.json` | The query response value of each contract view (`_call_contract_view`); `error` when the query raises. |
| `system_blocks.json` | `FinalizeBlock` + `Commit` of blocks with evidence penalties and epoch rebalances: the system transactions' receipts, the serialized `ResponseFinalizeBlock` and the app hash. |
| `inputs/groth16_bn254_demo.json` | Input: the demo Groth16 key, proof and public input (from `xian-zk`). |

Every corpus runs with the default dependencies: the VM (`xian-tech-vm-core`)
links the zk verifier.

## When the golden fixtures may be regenerated

Only for an explicit, approved consensus change (a new or folded execution
revision, such as increment 7 of the plan defining rules for the edge cases
recorded here), together with the change that causes it, and with the
diff reviewed case by case. Never to make a failing parity test pass during
a refactor or a port: a difference there is a bug in the port.

The harness writes what the production path produces into another
directory, to compare with the committed files (it refuses this one):

    python -m tests.integration.engine_parity_corpus --write-into /tmp/parity

Changing the corpus itself (new cases) also regenerates them; add cases
without changing the outputs of existing ones, and check that the diff only
adds.

## Approved changes since the corpora were frozen

The built-in submission contract checks for whitespace at either end of
runtime owners and uses cheaper name and metadata checks. Three captures
agreed. All 37 changed transaction costs fell, including the paid owner
transfer from 2,657 to 2,648 chi and developer transfer from 2,632 to 2,624.
The two empty-owner errors now mention whitespace. Statuses, events, reward
recipients and non-balance writes are unchanged. Fee and reward amounts,
later balances and state roots reflect the new program. Only the roots
and their serialized copies changed in the nine system blocks.

Two captures of the companion scans and logs agreed. The paid deployment
fell from 57,779 to 57,708 chi. The four metered simulations saved 17–126
chi, and the missing-source check fell from 97 to 88 chi.

The application hash moves from the `xian-state-root-v3` treap to the
`xian-state-root-v4` binary trie (vm-core README, "State root"). Two
captures under distinct Python hash seeds agreed. Contract views and
simulations matched byte for byte. In the eight block files only the 63
`app_hash` values changed. In the nine system blocks only `app_hash` and
its copy inside the serialized FinalizeBlock response changed.

`xvm-execution-22` and `xian-admission-10` add registered account proof
verification. Two captures agreed. Only the nine system block application
hashes and their serialized copies changed with the rooted policy.

The built-in submission contract validates developer reward accounts before
writing metadata. Three captures with the new source and IR agreed. All
nine system blocks change only their application roots and the copies in
serialized responses. Reading the larger submission module adds 7–8 chi
to typical paid deployments and 15–16 chi to four metered simulations.
The successful developer change now costs 2,632 chi (previously 2,606).
The receipt statuses, errors, events, reward recipients and non-balance
writes are unchanged. Fee and reward amounts and later balances reflect
the new metering. The VM pricing rules and reward split are unchanged.

The companion block executor scan and log fixtures were captured twice.
The paid deployment moves from 57,771 to 57,779 chi, with corresponding
changes in reward amounts, balance reads and pending state. Free metered
logs add 16 chi. The missing-source simulation now costs 97 chi, up from 82.

The Malachite system corpus uses eligible Ed25519 keys and duplicate votes
from previously committed heights. Its two deterministic captures agreed.
All nine blocks retain their previous receipt statuses and validator power
changes. Validator identities, evidence IDs, affected penalty amounts,
contract sources and application roots reflect the native inputs.

The validator contracts count the registration payment as own stake and can
lock a genesis bonus. The fixture genesis has neither, so in the nine system
blocks only the application hashes and their copies in the serialized
responses change. All receipts and other bytes match.

The treasury counts the seven days of a payout from the block after its
approval. The fixture genesis holds its new source, so again only the nine
application hashes and their copies in the serialized responses change.

`xian-account-authorization-4` accepts the first transaction of a new account
with its public keys, under the role `opening`, and stores them. It also ends
the registration `create`. The corpus has no such transaction. The genesis policy
changes only the nine application hashes and their copies in the serialized
responses in `system_blocks.json`. All other corpus bytes match.

`xian-fastpath-admission-7` decodes the wire form of that transaction, checks
that its keys belong to the sender, and prices it without them. It was captured
together with `xian-account-authorization-4`: two captures under distinct Python
hash seeds matched, and no other corpus byte changed.

`xian-account-authorization-3` bounds each sender's nonce jump. The genesis
policy changes only the nine application hashes and their copies in the
serialized responses in `system_blocks.json`. All other corpus bytes match.

`xian-fastpath-admission-6` requires binary native pay records in strict
account transactions. The rooted genesis policy changes nine application
hashes and the same hashes in the serialized responses in
`system_blocks.json`. All other corpus bytes match.

`xian-admission-9` reports end-of-file parse errors as a point at the end of
the authored source. The failed-deployment receipt test checks that point.
The revision changes nine application roots and their copies in
`system_blocks.json`. All other frozen bytes match.

`xian-admission-8` commits compiler diagnostics in the authored source's
coordinates. The failed-deployment ABCI test checks the range in the receipt
and verifies that the failed contract is absent from state. Comparing the
same deployment on both revisions changed only the diagnostic range in its
serialized `ExecTxResult`. The policy changes nine application roots and
their copies in `system_blocks.json`. All other frozen bytes match.

`xian-admission-7` applies the transaction identifier rule to V2 contract
exports and named parameters. The genesis policy changes nine application
roots and their copies in the serialized FinalizeBlock responses in
`system_blocks.json`. All receipts and other response fields match.

The `xian-account-authorization-2` marker commits the recovery-authorized
replacement rule to fresh genesis. In `system_blocks.json` it changes the
nine application roots and their copies in the serialized FinalizeBlock
responses. Clearing the app hash yields identical responses and receipts
for every block. The other parity fixtures match byte for byte.

Execution revision 15 (`xvm-gas-7`) charges module preparation to the shared
transaction budget before loading canonical IR. Cold and warm execution pay
the same byte charge once per module and transaction. The lower-level
`fixtures/golden/block_executor` and `block_executor_zk` fixtures reflect that
approved cost change:

- Metered chi, fee balances, rewards, corresponding trace fields and large
  entry digests change. Random results and successful zk syscall results stay
  the same. The three unmetered block, metadata and deployment files are
  byte-identical to their prior values.
- Tiny deployment and metadata budgets can now fail during preparation
  rather than a later VM or constructor operation, changing the out-of-chi
  wrapper and failure point. Metadata budgets 74 and 77, previously enough
  for the body alone, now fail before their writes.
- Owner and disabled-zk refusals include preparation work in their chi
  charge. Shielded benchmark baselines include the same preparation charge.

These lower-level files were captured twice on the final native revision,
with identical outputs, and the expanded receipt changes were inspected
before updating the fixtures.

The complete engine parity corpora were also captured twice with identical
outputs on this revision. Block roots include the execution-policy and
canonical-source changes. Metered block/simulation receipts include the
preparation costs and resulting fee balances; a budget exhausted inside an
import can report its VM runtime wrapper. The unmetered policy corpus changes
only its app hash. Contract views use the authoritative committed height/time
and stable query block hash; the random view therefore has a different stable
result. Its harness seeds the durable marker and calls the production metadata
helper, so a missing mock method cannot become an accepted golden error.

System blocks deploy the canonical penalty coordinator and indexed validators.
Their roots and receipt state reflect those sources, address/registry indexes
and cached summaries. Zero delegation amounts in slash results use fixed-point
zero. The deliberately corrupt string-stake fixture fails at the earlier
live-pair arithmetic check. The separate native node regression covers a
40-unbond job across bounded continuation, lost FinalizeBlock, restart and
byte-identical replay; it verifies one final slash transfer.

Execution revision 14 (unreleased) folds in these consensus changes; the
fixtures were regenerated with them and the diff reviewed case by case:

- Lazy delegator rewards (reward per share, folded into revision 14): every
  paid receipt's `rewards` names its delegator bucket `delegator_pool_reward`
  (was `delegator_reward`); no corpus validator has delegations, so the
  bucket is empty everywhere and nothing else in the block corpora changed
  (each block file is the old one with the key renamed; app hashes
  unchanged). `system_blocks.json`: the system receipts are identical; every
  app hash (and the response bytes that carry it) changes because the
  harness deploys the current `validators` contract, whose source and state
  layout changed (with the previous contract the new engine reproduces the
  old file exactly). The block executor goldens
  (`fixtures/golden/block_executor`) are byte-identical once the bucket is
  renamed back (large entries too: their digests match the old ones when the
  receipt text is hashed with the old bucket name).
- Downtime jailing and the newcomer power cap (validator liveness, folded
  into revision 14): `system_blocks.json` again changes only its app hashes
  (the `validators` contract changed). The rebalance block lifts the new
  `max_new_power_bps` cap, so the newcomer still joins the one-validator set
  and the later duplicate-vote jail still applies; without it the cap keeps
  the newcomer out (tested in xian-configs). The blocks carry no commit
  votes, so FinalizeBlock runs no liveness transaction. The epoch rebalance's
  receipt (height 5) also writes `validators.missed_blocks:<newcomer> = 0`:
  every active stint starts with no missed blocks.
- Direct re-entry after a downtime jail (same revision): the epoch
  rebalance's receipt at height 5 also records the newcomer power admitted
  in its selection epoch (`validators.admission_epoch = 1`,
  `validators.admitted_new_power = 21`), the budget that `unjail()`
  re-entries share; every other receipt is identical and only the app
  hashes change.
- Bounded validator selection and exited-account unjailing (genesis contract):
  the current `validators` source limits its active/candidate pool to 64 and
  preserves withdrawal/removal when lifting a downtime jail. Every
  `system_blocks.json` system receipt is byte-identical; each serialized
  FinalizeBlock response differs only in its app hash because the deployed
  canonical contract source changed. No runtime execution rule changed.

- Random work bounds (single-engine plan, finding 8): `random.seed` accepts
  only a str, int (bool included) or `None` salt (decision 4); any other salt
  fails with `random.seed() salt must be a str, int or None`. Changed:
  `random/salt_decimal`, `salt_list`, `salt_dict` and `random/internal_salt_`
  `datetime`, `decimal`, `tuple`, `list`, `dict`, `timedelta` (now failures,
  with their failure chi). Every later transaction of that block differs only
  in the cascaded `currency.balances` values, and both block app hashes
  change. `getrandbits` above 512 bits, `choices` above the sequence limit
  and `choice`/`choices` of a population other than a list, tuple, str,
  bytes or bytearray now fail before any host work; no frozen case reached
  them (the differential tests and xian-contracting's
  `test_native_vm_work_bounds.py` cover them). `importlib.code_hash` now
  charges 4 raw chi per hashed byte; no frozen case calls it.

- Deployment charged before compiling (compile-bomb fix): a deployment costs
  15,000,000 raw (15,000 chi) plus 100 per submitted source byte, recorded
  before the source is compiled, so a source that fails to compile pays it
  too (it was 5,000 plus 1 per normalized source byte, recorded only after
  a successful deployment). Changed: every deployment's `chi_used` and the
  fee, reward and `currency.balances` values that follow it in
  `blocks_deploy` (and its app hashes and write digests), the deployment of
  `blocks_policy_free` and `blocks_policy_unmetered`, and `simulate/deploy`,
  `deploy_bad_source` and `factory` in `simulations`. The golden fixtures
  `block_executor/deployments_{free,paid,unmetered}` (their budgets now cross
  the deployment charge first), `scans`, `logs_{free,paid}_trace`,
  `unmetered_blocks` and `block_executor_zk/feature_{off,refused}` change the
  same way, nothing else.

- Unused-chi charge (block-capacity censorship fix, revision 14): a paid
  transaction is charged `used + (chi_supplied - used) // 2`, half of
  the supplied chi it left unused, rounded down, and its receipt's
  `chi_used` reports that charge. The charge is burned: rewards stay
  computed on the chi used. Changed in the paid corpora (`blocks_balances`,
  `blocks_deploy`, `blocks_owner`, `blocks_random`, `blocks_rewards`,
  `blocks_values`, `blocks_zk`): `chi_used`, the sender's
  `currency.balances` value after it, and the app hashes and write digests;
  no reward, status or result changes. `blocks_policy_free`,
  `blocks_policy_unmetered`, `simulations`, `contract_views` and
  `system_blocks` are unchanged. The paid golden fixtures change the same
  way (`block_executor/{deployments,metadata,logs}_paid*`, `paid_blocks`,
  `random`, `scans`, `times`, `unencodable`, `v2_entry_results`,
  `block_executor_zk/*`); in `paid_blocks` the charge also drains `bob`
  (250.5 tokens) sooner, so 26 later transactions (19 successes, 7 other
  failures) fail their reservation instead, with the rewards and
  pending state that follow, and 4 of `alice`'s results (her balance) are
  lower. The free and unmetered golden fixtures are byte for byte
  unchanged.

- Element work counted before the work (vm-core review, branch
  `review/rv-vm`): a copy across the VM boundary (storage write, return
  value, event, cross-contract or host argument) is counted once, node by
  node, before it is made (it was snapshotted twice and partly charged
  afterwards), and the entry's result copy is charged; each byte an
  iterator yields is one unit; a builtin callback (`map`, `filter`, sort
  keys) pays the 5,000 raw call dispatch per call; zk arguments are measured
  in place (warm requests held by reference pay their inputs, plural payload
  hashes pay per byte); set member keys count their copy; an oversized hash
  key is refused before it is built. Changed: `chi_used` by -1..+105 (one
  copy instead of two moves deployments and failing calls with large
  arguments down by one chi; result copies, zk inputs and callbacks move
  others up), and the fees, rewards, `currency.balances` values, write
  digests and app hashes that follow. No status, result or write set
  changed; in `block_executor/metadata_*` one budget of the sweep now runs
  out in the VM (`Out of chi.`) instead of the host. The golden fixtures
  `block_executor/*`, `block_executor_zk/syscalls` and the shielded
  benchmark `BASELINE` change the same way.

- Transaction admission revision 3 (`xian-fastpath-admission-3`, unreleased):
  admission refuses documents with keys beside `metadata` and `payload`. No
  corpus transaction had such keys; the genesis fixtures' `__execution_policy`
  entry names the new revision, so only `system_blocks.json` changes: every
  block's app hash (and the `ResponseFinalizeBlock` bytes that carry it). The
  system receipts are identical.

- Compiler admission revision 4 records Unicode character columns in V2
  f-string spans. Its genesis policy changes the same nine application hashes
  in `system_blocks.json`. The system receipts and remaining response fields
  are identical.

- Explicit rules for the Python path's halts and quirks (single-engine plan,
  increment 7; findings 1-9). Every block transaction now gets a receipt in
  Rust; only a host fault halts. The goldens are the production path's
  (simulations and contract views too). Changed in them, and nothing else
  but the cascades named here:
  - `simulate/str_balance`: a simulation from a sender whose balance is not
    a number reports the transaction's failure (`AssertionError('Sender
    balance is not a number.')`, chi 85) instead of the Python path's
    `Simulation error: [<class 'decimal.ConversionSyntax'>]`.
  - A sender balance that is not a number (str, dict, list, bool): the
    transaction fails with `AssertionError('Sender balance is not a
    number.')`, chi 5, nothing charged, no balance write, no rewards (the
    Python path halted: `InvalidOperation`, `TypeError`, `ValueError`).
    `balance/{erin,fay,gus,hal}_*`, `deploy/str_balance_sender`.
  - A failure charge never raises a negative balance: the balance stays as
    it is and pays nothing (the Python path wrote 0, minting the
    difference). `balance/{ivy,jon}_*`: the balance write is gone; later
    blocks of the corpus differ only in their app hash.
  - Rewards are paid in full or not at all: an invalid reward input (a
    split that is not a list of four ints/decimals, a foundation owner,
    validator list, validator key, reward key or developer that is not a
    string, a power or other term that is not a number, a recipient whose
    balance is not a number or whose balance key LMDB cannot store, an
    amount the decimal context cannot represent) means no rewards for that
    transaction; its fee is charged and burned, as the burn share is. The
    transaction itself is unaffected, so the governance transaction that
    repairs the configuration still succeeds. `rewards/{split_text,
    split_short, split_not_list, split_dict, split_member_none,
    foundation_owner_int, power_text, active_dict, active_int_member,
    active_text_balance}_*` (the Python path paid with coerced inputs,
    failed every paid transaction in the host runtime, or halted on a
    non-string key). The later cases of the rewards corpus differ only in
    the cascaded `con_probe` counter (now incremented by the transactions
    that succeed), `currency.balances` values and app hashes; their reward
    payouts are unchanged.
  - Not in a golden corpus (covered by
    `tests/integration/test_revision_14_rules.py`, the differential tests
    and vm-core's unit tests): an owner that is not a string is no caller
    (`Exception('Caller is not the owner!')`, as an empty owner); a persisted
    IR that is not a valid xian_vm_v2 module fails as `contract '<name>' has
    invalid persisted VM IR` whatever its defect; a budget beyond the raw
    chi range fails in the host runtime; a balance that execution leaves as
    no number fails the transaction (effects dropped, fee from the balance
    before); a submission `name` that is not text is no submission name
    (the deployment refuses it); a deployment's contract name that is not a
    string is refused as an empty one, its constructor arguments reach the
    constructor as the VM values they are (a dict with string keys), its
    actors must be strings, and a constructor exception with arguments
    that are not plain values fails with the host failure alone; a
    contract metadata syscall names a contract by its name or handle;
    `code_hash` of code that is not text is `None`; random calls that do
    not bind to their parameters or take a number that is not an int fail
    with a `TypeError` of their own; zk calls of another shape or argument
    type fail with a `TypeError`; runtime-feature text with non-ASCII
    characters is refused; an unknown host syscall fails as
    `unsupported host syscall`.
  - zk off (finding 9): `zk.is_available` (the capability probe) returns
    `False` while the chain's zk runtime feature is off, and every other zk
    syscall fails, however the contract was reached (a dynamic import too):
    `zk.<function> is unavailable: the chain zk runtime feature is
    disabled`. No golden case reached it.
  - The base chi counts against `chi_supplied` (finding 7): a V2
    transaction runs out of chi when its work and the 5 base chi exceed the
    supply (`raw / 1000 + 5 > chi_supplied`), so `chi_used` never exceeds it
    and a transaction can no longer supply up to 4 chi less than it uses. No
    golden case sat in that window. The simulator runs the transaction as
    submitted (the client's nonce, else the sender's next committed one, its
    own estimate as `chi_supplied` and, when the sender can pay it, that
    estimate's fee reservation), searching the smallest supply that pays for
    its own run: supplying the estimate succeeds, one chi less runs out
    (`tests/integration/test_exact_chi_supply.py`).
  - The receipt encoding check of raw decimals, decimal tuples, floats and
    heap references is gone on both paths: V2 contracts cannot produce them
    in their effects (the VM boundary refuses them first;
    `test_values_the_receipt_encoding_refuses_never_reach_the_effects`).
  - Unchanged, but now explicit: a chain chi rate that is not an integer in
    `1..=10**61 - 1` is a host fault (the node halts, as admission refuses),
    never a guessed price. Nothing can write one: genesis building and state
    patch bundles are refused with the same check
    (`xian.fee_policy.validated_chi_rate`), and the `chi_cost` contract takes
    only positive rates.

Fresh-chain evidence retention is also committed as `__evidence_policy`.
Genesis covers its seeded unbonding period plus one day. Later increases keep
an irrevocable target and grow the effective duration by at most elapsed
committed time, preserving the historical expiry cutoff; the time anchor
advances in every block. The synthetic system corpus explicitly installs its
policy at epoch zero, matching its block clock. Two fresh-process captures
with different hash seeds produced identical results: only
`system_blocks.json` changes, through the current bounded validator source,
this additional state record and its per-block anchor. Every system receipt
is byte-identical. App hashes and the response bytes carrying them change,
including empty blocks whose anchor advances. The other eleven parity files
are unchanged; VM execution and gas revisions remain 15 and 7.

The fresh-chain schema2 retention schedule and sparse security epochs change
`system_blocks.json` only in app hashes and the full evidence-only consensus
parameter update returned on every block. The nine system receipts remain
byte-identical. Two fresh captures with distinct Python hash seeds matched;
after clearing app_hash and consensus_param_updates, every serialized response
matched the previous fixture. Transaction/fee/VM goldens are unchanged.

The node pins xian-configs at `ae935e5` for the system contract accounting and
custody changes. The corpus loads those contracts through the node's configs
resolver, including the `XIAN_CONFIGS_DIR` override. Two fresh captures at
that revision matched byte for byte. Updated genesis source changes the app
hashes, and the currency validation changes transaction costs and their fee,
reward, and balance values. Transaction outcomes and system receipts match
the previous capture.

The Rust block executor fixtures use the same configs resolver. Two captures
at the new revision matched, and a replay at the previous pin reproduced the
original fixtures. Ten files under `fixtures/golden/block_executor` change in
metering, fee and reward values, currency balances and reads, and their log
fields. Transaction statuses, events, and non-currency state match the previous
capture. The zk executor fixtures still match byte for byte.

The historical replay corpus pins its deployed source inputs across the
account-authorization upgrade. The currency and chi-cost sources in
`inputs/` come from xian-configs commit
`6af96f0af74ec6e1a0fb140f983251f0d79996c2`. Other genesis contracts in
this corpus use the ABCI fixture's normalized source. Recompilation produced
byte-identical source and IR for validators, dao, rewards and validator_penalties.
All ordinary receipts, simulated results, fees and executor logs still match
the frozen outputs. The nine system-block application hashes changed because
genesis roots the execution and admission revisions. Each serialized response
matched after clearing its app_hash, and every system receipt matched.
Current-bundle genesis, integration and system tests run alongside this corpus.

### Execution revision 17

The replay corpus excludes the retired BN254 verifier and its registry fixtures. The prior revision and its complete pairing corpus remain in xian-abci commit `e95ee640ca95575464f6ebbf614710f09f747c3c`. Removing those initial contracts and registry values changes the base application hash for each current corpus. The execution fence and gas schedule also change the rooted genesis policy. The ordinary transfer, rewards, value and owner receipts were compared before updating the rooted checkpoint fixtures. The deployment corpus includes a submission referring to the retired implicit host and captures its deterministic refusal and downstream balance effects.

### Execution revision 18

Nested calls receive credit only for their own work. Factories and their
constructors see pending writes in transaction order, and a constructor
cannot reuse a name under construction. Two captures with these rules
matched. All ten ordinary block, view and simulation files matched the
previous bytes. For all nine system blocks the rooted policy changed the
application hash. Clearing that field from each decoded FinalizeBlock
response left byte-identical responses and the receipts matched.

### Execution revision 19

Constructors share the transaction write budget, promoted numeric sets
retain canonical order, and storage writes respect decode limits. Two
captures matched. The ten ordinary block, view and simulation files were
unchanged. Each of the nine system blocks has a different application hash
because genesis commits the execution revision. The receipts matched and
the decoded FinalizeBlock responses differed only in that hash.

### Execution revision 20

Two captures under distinct Python hash seeds matched. Nine ordinary
fixtures matched revision 19 byte for byte. In the deployment fixture,
the record for con_d3 increases by one unit at 30 decimal places. Its
value plus the con_d1 record equals Alice’s unchanged 0.41 XIAN credit.
The nine system blocks reflect the execution policy in the application
hash. Their receipts and all other fields in the decoded FinalizeBlock
responses matched revision 19.

The separate block executor scan fixture has the same rounding case at
entry 21. The con_scan record gains one unit at 30 decimal places. Together
with the con_probe record it accounts for the unchanged 3.98 XIAN credit.

- Height-indexed protocols (Phase A, launch protocol 1): `__execution_policy`
  holds the execution schedule instead of the flat seven-field policy, so
  the node fixture genesis that the system corpus starts from has another
  root. In `system_blocks.json` only the nine `app_hash` values and their
  copies inside the serialized FinalizeBlock responses changed; every
  receipt, validator update and consensus parameter is byte-identical. The
  eight block files, `simulations.json` and `contract_views.json` are
  unchanged (readonly calls now run under the protocol of a committed
  schedule, which the corpus installs before simulating).

### Execution revision 23 and admission revision 11

Two captures under distinct Python hash seeds matched, for these fixtures and
for `tests/fixtures/golden`. Annotated arguments and long literals are charged
by size, which adds 1 chi to 32 recorded calls. Fees, rewards, balances and
hashes follow from that, and the node genesis names the new revisions. Every
status, event, error and other write is unchanged.

A second capture under the same revisions covers two later changes. An event
costs the work of its fields instead of the cube of their count, which lowers
341 recorded chi values by 2 to 102. Fees, rewards, balances and hashes follow
from that. FinalizeBlock returns a `SystemReceipt` in the 6 recorded system
blocks, whose application hashes stay the same. Every status, event, error and
other write is unchanged.

A third capture covers that every deployment loads the module, also without a
constructor. Four recorded deployments in `blocks_deploy.json` cost 2 or 3 chi
more. Fees, rewards, balances and hashes follow from that. Every status, event,
error and other write is unchanged.

A fourth capture covers that a deployment reads the contracts it imports, to
refuse an import cycle. The one recorded deployment with an import costs 3 chi
more. Fees, rewards, balances and hashes follow from that. Every status, event,
error and other write is unchanged.

## Binary native pool records

Admission revision 8 requires binary deposits and withdrawals in strict
envelopes. The new genesis execution policy changes the root in nine system
blocks. Each serialized response differs only in that root. The other
recorded receipts and writes stay identical.
