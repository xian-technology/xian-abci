# Time Semantics

Xian contract time is chain time, not wall-clock time.

- `now` inside a contract is derived from the finalized Malachite block time.
- Every transaction in the same block observes the same `now`.
- `now` is deterministic because it comes from the block header agreed by
  consensus.
- `now` is expressed in UTC and carried into contracts through the `Datetime`
  bridge type.

## Block Production

The Rust host validates that each block timestamp advances beyond its
committed parent. Deadlines are checked when transactions execute. Contract
time cannot advance in the absence of committed blocks. See the [node
guide](../malachite-node/README.md) for the validator clock rules.

## Evidence Retention And Empty Blocks

The authenticated `__evidence_policy` schema2 stores a retention schedule:
`base_max_age_duration`, `growth_start_nanos`, monotonic
`target_max_age_duration`, and configured base block-age/byte limits. At finalized
consensus time `t`, effective duration is
`min(target, base + t - growth_start)`. The timestamp and schedule use exact
nanoseconds; the anchor remains part of the consensus application root.

Only raising the target rewrites this schedule. The old authorized duration is
first evaluated at the current consensus timestamp, capped by its OLD target;
that value becomes the new base and the current timestamp the new anchor.
Stable or previously saturated periods cannot bank time toward a future
increase. Reducing the unbonding setting does not reduce the target or abandon
outstanding claims.

The rooted record also stores `security_checkpoint_height`,
`security_checkpoint_nanos` and nullable `previous_security_checkpoint_height`.
Let the current checkpoint be `(Hc,Tc)` and the previous floor be `Hp`.
After target increases, rotate once when `t - Tc >= target`: retain old `Hc`
as `Hp`, and set the current checkpoint to actual `(H,t)`. Zero is a valid
previous floor. At height H the effective block limit is
`max(configured_base, H - (Hp if present else Hc))`. The retained floor only
moves forward; a long idle jump cannot retire multiple synthetic epochs or
revive already expired history. This protects fresh faults whose BFT header
time is stale, even when the unbond request arrives at a later height.

Empty blocks leave the rooted record unchanged within a security epoch, even
during pending duration growth. The application returns the effective
evidence limits on every finalized block. The `/evidence_policy` query reports
the committed marker height, timestamp and corresponding limits. Validators
reject noncanonical timestamps before execution.

## Contract Design Guidance

Contracts should treat time as a condition checked at execution time, not as a
scheduler.

Good patterns:

- `assert now < deadline`
- `assert now >= unlock_time`
- computing accrued value from `(now - start_time)` when a user interacts

Bad assumptions:

- expecting callbacks or autonomous execution at a precise wall-clock moment
- assuming time progresses between blocks

## Precision

Xian preserves Malachite block timestamp precision up to Python `datetime`
microseconds. Consensus/evidence bookkeeping separately preserves exact
nanoseconds. Sub-microsecond contract nanoseconds are truncated because Python's
`datetime` does not support nanosecond storage.

## Genesis

Genesis builders accept an optional timezone-aware ISO `genesis_time`. The
combined bundle, local-network and single-validator builders normalize it to
UTC and use that same instant for the Malachite header, submission metadata and
every contract constructor's `now`. Consensus genesis nanoseconds are preserved;
constructor `Datetime` observes that instant at microsecond precision.

When no time is supplied, the builder samples the current UTC time once for
the entire genesis. For reproducible genesis bytes and application hashes,
supply an explicit time and keep the other inputs and compiler/runtime versions
identical. Naive timestamps without a timezone are rejected.

## Simulation

Transaction simulation uses the latest known chain time when block metadata is
available. If no committed block time exists yet, simulation falls back to the
Unix epoch.

This keeps simulation behavior aligned with real execution as closely as
possible while still giving uninitialized local environments a deterministic
starting point.

## Checkpoint Trust

An application export alone cannot authenticate its own height and timestamp.
Use a certified Malachite checkpoint to restore consensus history. A fresh
genesis starts at application height zero.

## Successor Staking Clocks

A positive-period staking challenge clock is anchored in a strictly later block
than the request or exit. The node invokes the coordinator's reserved
`process_time_anchors(max_work=32)` once before paid execution, after evidence
processing. Same-height jobs are skipped; pending slash jobs do not block this
timing-only work. Persistent FIFO state resumes across restart. A large queue
can take multiple blocks to drain. Each batch changes stake state and the empty path stops invoking the driver after the queue drains.

The hook is only one part of challenge safety: evidence retention must also
protect fresh faults whose first post-idle header timestamp is old. An anchor
alone is not proof that the corresponding evidence will remain valid.

The immutable `time_checkpoints` service provides shared successor anchors for
other timed positions. Its reserved keeper initializes readiness once before
paid calls, then processes at most 32 older requested heights per block before
the staking queue. Requests deduplicate by positive creation height; anchors
are immutable and remain unavailable until a later agreed VM timestamp is
recorded. Consumers refuse custody before the keeper is ready. A ready empty
service does no further writes; neither service executes user callbacks.
