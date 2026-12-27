//! Application services surrounding the block's paid transactions. Every
//! contract call goes through the same VM and overlay as a paid call.
pub(crate) mod evidence;
mod retention;
#[cfg(test)]
pub(crate) mod tests;
pub(crate) mod validators;

use crate::wire::{ConsensusParams, RequestFinalizeBlock, ValidatorUpdate};
use anyhow::{Context, Result, anyhow, bail, ensure};
pub use evidence::consensus_params;
use serde_json::{Value, json};
pub use validators::genesis_validators;
use xian_vm_core::{
    VmValue as V,
    validator::{
        BlockExecutor, BlockMeta, BlockPolicy, StateView, TxOutcome, encode_stored_value,
        prepared_tx,
    },
};

pub struct System<'a> {
    view: &'a StateView,
    meta: &'a BlockMeta,
    height: i64,
    policy: &'a BlockPolicy,
    baseline: validators::Baseline,
    required: i64,
}

pub fn before<'a>(
    view: &'a StateView,
    meta: &'a BlockMeta,
    req: &RequestFinalizeBlock,
    parent_nanos: i64,
    policy: &'a BlockPolicy,
) -> Result<System<'a>> {
    ensure!(
        req.height > 0 && meta.nanos > parent_nanos,
        "block must advance past its parent"
    );
    let height = req.height;
    let host = System {
        view,
        meta,
        height,
        policy,
        baseline: validators::Baseline::read(view)?,
        required: 0,
    };
    view.record_chain(true);
    evidence::apply(&host, &req.misbehavior, parent_nanos)?;
    clocks(view, meta, height, policy)?;
    view.record_chain(false);
    Ok(host)
}

/// Advance the clocks that earlier blocks started. A block does this before
/// its transactions, and a simulation of that block does the same.
pub(crate) fn clocks(
    view: &StateView,
    meta: &BlockMeta,
    height: i64,
    policy: &BlockPolicy,
) -> Result<()> {
    let batch = |sender, contract, signature: &str| {
        call(
            view,
            meta,
            policy,
            sender,
            contract,
            "process_time_anchors",
            json!({"max_work":32}),
            format!("{signature}:{height}"),
        )
    };
    if checkpoints_due(|key| get(view, key), height)? {
        batch(
            "__time_checkpoints__",
            "time_checkpoints",
            "time-checkpoint-batch",
        )?;
    }
    if anchors_due(|key| get(view, key), height)? {
        batch(
            "__stake_time_driver__",
            "validator_penalties",
            "stake-time-anchor-batch",
        )?;
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn call(
    view: &StateView,
    meta: &BlockMeta,
    policy: &BlockPolicy,
    sender: &str,
    contract: &str,
    function: &str,
    kwargs: Value,
    signature: String,
) -> Result<()> {
    let doc = json!({
        "metadata": {"signature": signature},
        "payload": {
            "sender": sender,
            "contract": contract,
            "function": function,
            "kwargs": kwargs,
            "chi_supplied": 0
        }
    });
    let raw = hex::encode(xian_fastpath_core::canonical_json(&doc).map_err(|e| anyhow!("{e}"))?);
    let tx = prepared_tx(raw.as_bytes(), meta).context("invalid system transaction")?;
    let policy = BlockPolicy {
        meter_execution: false,
        charge_fees: false,
        distribute_fee_rewards: false,
        ..policy.clone()
    };
    let executor = BlockExecutor::new(view.clone(), policy);
    // As in the Python application a contract refusal leaves no effects.
    // Only a host failure aborts finalization.
    executor
        .execute(&tx)
        .map_err(|e| anyhow!("system call {contract}.{function}: {e:?}"))?;
    Ok(())
}

impl System<'_> {
    fn run(
        &self,
        sender: &str,
        contract: &str,
        function: &str,
        kwargs: Value,
        signature: String,
    ) -> Result<()> {
        call(
            self.view,
            self.meta,
            self.policy,
            sender,
            contract,
            function,
            kwargs,
            signature,
        )
    }

    /// Retain the longest obligation, even if another transaction lowers the period.
    pub fn observe(&mut self, outcome: &TxOutcome) -> Result<()> {
        if outcome.status == 0 {
            for (key, value) in &outcome.writes {
                if key == evidence::PERIOD {
                    self.required = self.required.max(evidence::required(value)?);
                }
            }
        }
        Ok(())
    }

    fn finish_queues(&self) -> Result<()> {
        if get(self.view, "validator_penalties.pending_head")? != V::None {
            self.run(
                "__penalty_driver__",
                "validator_penalties",
                "process_pending_slashes",
                json!({}),
                format!("validator-penalty-batch:{}", self.height),
            )?;
        }
        if rebalance_due(self.view, self.height)? {
            self.run(
                "__validator_epoch_driver__",
                "validators",
                "rebalance",
                json!({}),
                format!("validator-epoch-rebalance:{}", self.height),
            )?;
        }
        Ok(())
    }

    pub fn after(
        self,
        patches: &crate::patches::Inventory,
    ) -> Result<(Vec<ValidatorUpdate>, ConsensusParams)> {
        self.view.record_chain(true);
        self.finish_queues()?;
        let updates = self.baseline.stage(self.view)?;
        let retention = patches.apply(self.view, self.height, self.meta)?;
        // Protocol changes follow the patches and precede evidence retention.
        crate::protocol::govern(self.view, self.height.try_into()?)?;
        Ok((
            updates,
            evidence::stage(
                self.view,
                self.height,
                self.meta.nanos,
                self.required.max(retention),
            )?,
        ))
    }
}

pub(crate) const CHECKPOINTS: &str = "time_checkpoints.";
const CHECKPOINT_MARKERS: [&str; 3] = [
    "time_checkpoints.protocol_version",
    "time_checkpoints.keeper_ready",
    "time_checkpoints.queue_head",
];

/// Refuse a patched checkpoint record that no later block could read.
/// Deleting a job is a repair; the bundle check covers deleted markers.
pub(crate) fn validate_checkpoint(key: &str, value: &V) -> Result<()> {
    let record = key.strip_prefix(CHECKPOINTS).unwrap_or_default();
    if *value == V::None {
        return Ok(());
    }
    match record.split(':').next().unwrap_or_default() {
        "protocol_version" => ensure!(*value == int(1), "invalid time-checkpoint protocol"),
        "keeper_ready" => ensure!(
            matches!(value, V::Bool(_)),
            "invalid time-checkpoint readiness"
        ),
        "queue_head" | "job_next" => drop(number(value, 0)?),
        "job_heights" => drop(number(value, 1)?),
        _ => {}
    }
    Ok(())
}

/// The three markers exist together or not at all.
pub(crate) fn validate_checkpoint_markers<'a>(
    change: impl Fn(&str) -> Option<&'a V>,
) -> Result<()> {
    let deleted = CHECKPOINT_MARKERS
        .iter()
        .filter(|key| change(key) == Some(&V::None))
        .count();
    ensure!(
        deleted == 0 || deleted == CHECKPOINT_MARKERS.len(),
        "time-checkpoint markers can only be deleted together"
    );
    Ok(())
}

/// Whether this block runs a batch. Fails on records it cannot read, with the
/// texts of the Python application, which a simulation returns.
pub(crate) fn checkpoints_due(read: impl Fn(&str) -> Result<V>, height: i64) -> Result<bool> {
    let [version, ready, head] = CHECKPOINT_MARKERS.map(&read);
    let (ready, head) = match (version?, ready?, head?) {
        (V::None, V::None, V::None) => return Ok(false),
        (version, V::Bool(ready), head) if version == int(1) => (ready, head),
        _ => bail!("invalid time-checkpoint protocol/readiness marker"),
    };
    let head = number(&head, 0).context("invalid time-checkpoint queue head")?;
    if head == 0 {
        return Ok(!ready);
    }
    let requested = read(&format!("{CHECKPOINTS}job_heights:{head}"))?;
    let requested = number(&requested, 1).context("invalid time-checkpoint requested height")?;
    Ok(requested < height || !ready)
}

const ANCHOR_HEAD: &str = "validator_penalties.time_anchor_head";
const ANCHOR_JOBS: &str = "validator_penalties.time_anchor_jobs:";

pub(crate) fn anchor_record(key: &str) -> bool {
    key == ANCHOR_HEAD || key.starts_with(ANCHOR_JOBS)
}

fn anchor_height(job: &V) -> Result<i64> {
    number(field(job, "height")?, 0)
}

/// Refuse a patched staking clock record that no later block could read.
/// Deleting one is a repair.
pub(crate) fn validate_anchor(key: &str, value: &V) -> Result<()> {
    if *value == V::None || !anchor_record(key) {
        return Ok(());
    }
    if key == ANCHOR_HEAD {
        number(value, 1).map(drop)
    } else {
        anchor_height(value).map(drop)
    }
}

/// Whether this block runs a batch. Fails on records it cannot read.
pub(crate) fn anchors_due(read: impl Fn(&str) -> Result<V>, height: i64) -> Result<bool> {
    let head = read(ANCHOR_HEAD)?;
    if head == V::None {
        return Ok(false);
    }
    let head = number(&head, 1).context("invalid staking time-anchor queue head")?;
    let job = read(&format!("{ANCHOR_JOBS}{head}"))?;
    Ok(anchor_height(&job).context("invalid staking time-anchor queue job")? < height)
}

fn rebalance_due(view: &StateView, height: i64) -> Result<bool> {
    let mode = get(view, "validators.config:selection_mode")?;
    if mode == V::None || mode == text("manual") {
        return Ok(false);
    }
    // Governance wrote these: the interval has no upper bound, and a value
    // that is no usable integer counts as every block (the contract then
    // decides), so neither can fail a block.
    let epoch = match get(view, "validators.config:rebalance_interval")? {
        V::Int(interval) if interval > 0.into() => {
            i64::try_from(interval).map_or(0, |interval| height / interval)
        }
        _ => height,
    };
    let last = get(view, "validators.last_rebalance_epoch")?;
    Ok(!matches!(last, V::Int(last) if last >= epoch.into()))
}

pub(crate) fn get(view: &StateView, key: &str) -> Result<V> {
    Ok(view
        .get(key)
        .map_err(anyhow::Error::msg)?
        .unwrap_or(V::None))
}

pub(crate) fn write(view: &StateView, key: &str, value: V) -> Result<()> {
    stage_value(view, key, &value)
}

// Driver.set treats a top-level null as a deletion. Nested nulls are data.
pub(crate) fn stage_value(view: &StateView, key: &str, value: &V) -> Result<()> {
    let stored = match value {
        V::None => None,
        value => Some(
            encode_stored_value(value)
                .map_err(|e| anyhow!("{e}"))?
                .into(),
        ),
    };
    view.overlay()
        .lock()
        .map_err(|_| anyhow!("poisoned overlay"))?
        .write(key, stored);
    Ok(())
}

fn text(s: &str) -> V {
    V::String(s.into())
}
fn int(n: i64) -> V {
    V::Int(n.into())
}

pub(crate) fn number(value: &V, min: i64) -> Result<i64> {
    let V::Int(n) = value else {
        bail!("expected integer in system state")
    };
    let n = i64::try_from(n)?;
    ensure!(n >= min, "system integer below minimum {min}");
    Ok(n)
}

pub(crate) fn field<'a>(value: &'a V, name: &str) -> Result<&'a V> {
    let V::Dict(entries) = value else {
        bail!("expected system record for {name}")
    };
    entries
        .iter()
        .find(|(k, _)| matches!(k, V::String(s) if s == name))
        .map(|(_, v)| v)
        .with_context(|| format!("missing system field {name}"))
}
