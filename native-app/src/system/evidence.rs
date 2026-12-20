use super::{
    System, V, field, get, int, number,
    retention::{DAY, Retention},
    text,
    validators::address_key,
    write,
};
use crate::wire::{ConsensusParams, EvidenceParams, Misbehavior, MisbehaviorType, public_key::Sum};
use anyhow::{Context, Result, bail, ensure};
use serde_json::json;
use sha2::{Digest, Sha256};
use xian_vm_core::validator::StateView;

const POLICY: &str = "__evidence_policy";
pub(crate) const PERIOD: &str = "validators.config:unbonding_period_days";

pub(crate) fn required(value: &V) -> Result<i64> {
    let days = number(value, 0)?;
    ensure!(
        days < i64::MAX / DAY,
        "unbonding period exceeds supported duration"
    );
    Ok((days + 1) * DAY)
}

fn checkpoint_heights(view: &StateView) -> Result<(V, i64, Option<i64>)> {
    let value = get(view, POLICY)?;
    ensure!(
        matches!(&value, V::Dict(entries) if entries.len() == 9)
            && field(&value, "version")? == &int(2),
        "expected V2 evidence policy"
    );
    let height = number(field(&value, "security_checkpoint_height")?, 0)?;
    let previous = match field(&value, "previous_security_checkpoint_height")? {
        V::None => None,
        n => {
            let h = number(n, 0)?;
            ensure!(h <= height, "invalid previous checkpoint height");
            Some(h)
        }
    };
    Ok((value, height, previous))
}

fn checkpoint_times<T>(value: &V, clock: impl Fn(&V) -> Result<T>) -> Result<(T, T)> {
    let start = clock(field(value, "growth_start_nanos")?)?;
    let nanos = clock(field(value, "security_checkpoint_nanos")?)?;
    Ok((start, nanos))
}

impl<T> Retention<T> {
    fn parse(view: &StateView, clock: impl Fn(&V) -> Result<T>) -> Result<Self> {
        let (value, height, previous) = checkpoint_heights(view)?;
        let read = |name, min| number(field(&value, name)?, min);
        let base = read("base_max_age_duration", 1)?;
        let blocks = read("max_age_num_blocks", 1)?;
        let bytes = read("max_bytes", 0)?;
        let target = read("target_max_age_duration", base)?;
        let (start, nanos) = checkpoint_times(&value, clock)?;
        Ok(Self {
            blocks,
            base,
            bytes,
            target,
            start,
            height,
            nanos,
            previous,
        })
    }
}

impl Retention {
    pub(super) fn read(view: &StateView) -> Result<Self> {
        Self::parse(view, |value| number(value, i64::MIN))
    }

    pub(super) fn record(&self) -> V {
        // Preserve the Python dataclass order, which is hashed in storage.
        V::Dict(vec![
            (text("version"), int(2)),
            (text("max_age_num_blocks"), int(self.blocks)),
            (text("base_max_age_duration"), int(self.base)),
            (text("max_bytes"), int(self.bytes)),
            (text("target_max_age_duration"), int(self.target)),
            (text("growth_start_nanos"), int(self.start)),
            (text("security_checkpoint_height"), int(self.height)),
            (text("security_checkpoint_nanos"), int(self.nanos)),
            (
                text("previous_security_checkpoint_height"),
                self.previous.map_or(V::None, int),
            ),
        ])
    }

    fn params(&self, height: i64, nanos: i64) -> Result<ConsensusParams> {
        let (blocks, duration) = self
            .limits(height, nanos)
            .context("invalid evidence evaluation point")?;
        Ok(ConsensusParams {
            evidence: Some(EvidenceParams {
                max_age_num_blocks: blocks,
                max_age_duration: Some(prost_types::Duration {
                    seconds: duration / 1_000_000_000,
                    nanos: (duration % 1_000_000_000) as i32,
                }),
                max_bytes: self.bytes,
            }),
            ..Default::default()
        })
    }
}

/// The committed policy query uses the same growth and checkpoint rules as
/// the consensus update, without advancing either checkpoint.
pub(crate) fn committed_limits(
    view: &StateView,
    height: i64,
    nanos: i64,
) -> Result<(i64, i64, i64)> {
    let policy = Retention::read(view)?;
    let (blocks, duration) = policy
        .limits(height, nanos)
        .context("invalid evidence evaluation point")?;
    Ok((blocks, duration, policy.bytes))
}

pub fn consensus_params(view: &StateView, height: i64, nanos: i64) -> Result<ConsensusParams> {
    let policy = Retention::read(view)?;
    check_period(view, policy.target)?;
    policy.params(height, nanos)
}

fn check_period(view: &StateView, target: i64) -> Result<()> {
    let period = get(view, PERIOD)?;
    if period != V::None && required(&period)? > target {
        bail!("unbonding period exceeds evidence retention");
    }
    Ok(())
}

// The offline Python reader accepts the full protobuf Timestamp domain,
// even for checkpoints beyond the live application's i64 nanosecond clock.
pub(crate) fn timestamp(value: &V) -> Result<i128> {
    let V::Int(n) = value else {
        bail!("expected integer timestamp")
    };
    let n = i128::try_from(n)?;
    ensure!(
        (-62_135_596_800_000_000_000..=253_402_300_799_999_999_999).contains(&n),
        "invalid evidence timestamp"
    );
    Ok(n)
}

pub(crate) fn validate_snapshot(view: &StateView, height: i64, nanos: i128) -> Result<()> {
    let policy = Retention::parse(view, timestamp)?;
    ensure!(
        policy.covers(height, nanos),
        "invalid evidence evaluation point"
    );
    check_period(view, policy.target)
}

pub(super) fn stage(
    view: &StateView,
    height: i64,
    nanos: i64,
    observed: i64,
) -> Result<ConsensusParams> {
    let current = Retention::read(view)?;
    let required = match get(view, PERIOD)? {
        V::None => observed,
        final_days => required(&final_days)?.max(observed),
    };
    let next = current
        .advance(height, nanos, required)
        .context("invalid evidence checkpoint")?;
    if next != current {
        write(view, POLICY, next.record())?;
    }
    next.params(height, nanos)
}

fn eligible(entry: &Misbehavior, height: i64, nanos: i64, (blocks, duration): (i64, i64)) -> bool {
    if entry.r#type != MisbehaviorType::DuplicateVote as i32
        || !(1..=height).contains(&entry.height)
    {
        return false;
    }
    let Some(t) = entry.time else { return false };
    let age = i128::from(nanos) - i128::from(t.seconds) * 1_000_000_000 - i128::from(t.nanos);
    age >= 0 && (height - entry.height <= blocks || age <= i128::from(duration))
}

fn resolve(host: &System<'_>, address: &[u8]) -> Result<Option<String>> {
    if address.len() != 20 {
        return Ok(None);
    }
    let key = format!("validators.consensus_keys:{}", hex::encode(address));
    let V::String(member) = get(host.view, &key)? else {
        return Ok(None);
    };
    let Some(Sum::Ed25519(raw) | Sum::Mldsa65(raw)) =
        host.baseline.suite.key(host.view, &member)?
    else {
        return Ok(None);
    };
    Ok((address_key(&raw) == key).then_some(member))
}

pub(super) fn apply(host: &System<'_>, entries: &[Misbehavior], parent_nanos: i64) -> Result<()> {
    if entries.is_empty() {
        return Ok(());
    }
    let parent = host.height - 1;
    let limits = Retention::read(host.view)?
        .limits(parent, parent_nanos)
        .context("invalid evidence parent")?;
    for entry in entries
        .iter()
        .filter(|e| eligible(e, parent, parent_nanos, limits))
    {
        let Some(validator) = &entry.validator else {
            continue;
        };
        let Some(member) = resolve(host, &validator.address)? else {
            continue;
        };
        let t = entry.time.context("missing duplicate vote time")?;
        let preimage = format!(
            "DUPLICATE_VOTE:{member}:{}:{}:{}:{}:{}",
            hex::encode(&validator.address),
            entry.height,
            t.seconds,
            t.nanos,
            entry.total_voting_power
        );
        let id = hex::encode(Sha256::digest(preimage.as_bytes()));
        host.run(
            "__evidence_penalty_driver__",
            "validators",
            "apply_evidence_penalty",
            json!({
                "member": member,
                "infraction_type": "DUPLICATE_VOTE",
                "evidence_id": id,
                "evidence_height": entry.height
            }),
            format!("evidence-penalty:{id}"),
        )?;
    }
    Ok(())
}

#[test]
fn evidence_must_expire_by_both_parent_ages() {
    let mut entry = Misbehavior {
        r#type: MisbehaviorType::DuplicateVote as i32,
        height: 7,
        time: Some(prost_types::Timestamp {
            seconds: 1,
            nanos: 8,
        }),
        ..Default::default()
    };
    let live = |e: &Misbehavior, h, n| eligible(e, h, n, (2, 10));
    assert!(live(&entry, 9, 1_000_000_019));
    assert!(live(&entry, 10, 1_000_000_018));
    assert!(!live(&entry, 10, 1_000_000_019));
    assert!(live(&entry, 7, 1_000_000_008));
    assert!(!live(&entry, 7, 1_000_000_007));
    assert!(!live(&entry, 6, 1_000_000_008));
    entry.height = 0;
    assert!(!live(&entry, 7, 1_000_000_008));
    entry.height = 7;
    entry.r#type = MisbehaviorType::Unknown as i32;
    assert!(!live(&entry, 7, 1_000_000_008));
}
