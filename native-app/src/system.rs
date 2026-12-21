//! Application services surrounding the block's paid transactions. Every
//! contract call goes through the same VM and overlay as a paid call.
pub(crate) mod evidence;
mod retention;
#[cfg(test)]
pub(crate) mod tests;
mod validators;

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
    evidence::apply(&host, &req.misbehavior, parent_nanos)?;
    if checkpoints_due(view, height)? {
        host.run(
            "__time_checkpoints__",
            "time_checkpoints",
            "process_time_anchors",
            json!({"max_work":32}),
            format!("time-checkpoint-batch:{height}"),
        )?;
    }
    if anchors_due(view, height)? {
        host.run(
            "__stake_time_driver__",
            "validator_penalties",
            "process_time_anchors",
            json!({"max_work":32}),
            format!("stake-time-anchor-batch:{height}"),
        )?;
    }
    Ok(host)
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
        let raw =
            hex::encode(xian_fastpath_core::canonical_json(&doc).map_err(|e| anyhow!("{e}"))?);
        let tx = prepared_tx(raw.as_bytes(), self.meta).context("invalid system transaction")?;
        let policy = BlockPolicy {
            meter_execution: false,
            charge_fees: false,
            distribute_fee_rewards: false,
            ..self.policy.clone()
        };
        let executor = BlockExecutor::new(self.view.clone(), policy);
        // As in the Python application a contract refusal leaves no effects.
        // Only a host failure aborts finalization.
        executor
            .execute(&tx)
            .map_err(|e| anyhow!("system call {contract}.{function}: {e:?}"))?;
        Ok(())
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

fn checkpoints_due(view: &StateView, height: i64) -> Result<bool> {
    let Some((ready, head)) = checkpoint_queue(view)? else {
        return Ok(false);
    };
    if head == 0 {
        return Ok(!ready);
    }
    let requested = get(view, &format!("time_checkpoints.job_heights:{head}"))?;
    Ok(number(&requested, 1)? < height || !ready)
}

fn checkpoint_queue(view: &StateView) -> Result<Option<(bool, i64)>> {
    let markers = (
        get(view, "time_checkpoints.protocol_version")?,
        get(view, "time_checkpoints.keeper_ready")?,
        get(view, "time_checkpoints.queue_head")?,
    );
    match markers {
        (V::None, V::None, V::None) => Ok(None),
        (version, V::Bool(ready), head) if version == int(1) => {
            Ok(Some((ready, number(&head, 0)?)))
        }
        _ => bail!("invalid time-checkpoint markers"),
    }
}

fn anchors_due(view: &StateView, height: i64) -> Result<bool> {
    let head = get(view, "validator_penalties.time_anchor_head")?;
    if head == V::None {
        return Ok(false);
    }
    let job = get(
        view,
        &format!("validator_penalties.time_anchor_jobs:{}", number(&head, 1)?),
    )?;
    Ok(number(field(&job, "height")?, 0)? < height)
}

fn rebalance_due(view: &StateView, height: i64) -> Result<bool> {
    let mode = get(view, "validators.config:selection_mode")?;
    if mode == V::None || mode == text("manual") {
        return Ok(false);
    }
    let interval = rebalance_interval(get(view, "validators.config:rebalance_interval")?)?;
    let last = get(view, "validators.last_rebalance_epoch")?;
    Ok(last == V::None || height / interval > number(&last, i64::MIN)?)
}

fn rebalance_interval(value: V) -> Result<i64> {
    let n = match value {
        V::String(s) => s.trim().parse::<i64>().unwrap_or(1),
        V::Int(_) => number(&value, i64::MIN)?,
        V::Decimal(n) => n
            .to_string()
            .split('.')
            .next()
            .context("missing decimal")?
            .parse()?,
        _ => 1,
    };
    Ok(n.max(1))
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
