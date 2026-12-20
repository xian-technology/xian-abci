//! Keep validator order for both updates and the rooted consensus dictionary.
use super::{V, get, int, number, text, write};
use crate::wire::{PublicKey, ValidatorUpdate, public_key::Sum};
use anyhow::{Result, bail, ensure};
use curve25519_dalek_ng::{edwards::CompressedEdwardsY, traits::IsIdentity};
use sha2::{Digest, Sha256};
use xian_vm_core::validator::StateView;

const CONSENSUS: &str = "validators.__consensus__";
const MAX_POWER: i64 = i64::MAX / 8;
type Members = Vec<(String, i64)>;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Suite {
    Ed,
    Ml,
}

impl Suite {
    fn read(view: &StateView) -> Result<Self> {
        match get(view, "validators.consensus_key_type")? {
            V::None => Ok(Self::Ed),
            V::String(k) if k == "ed25519" => Ok(Self::Ed),
            V::String(k) if k == "ml_dsa_65" => Ok(Self::Ml),
            _ => bail!("unsupported validator suite"),
        }
    }

    pub(super) fn key(self, view: &StateView, member: &str) -> Result<Option<Sum>> {
        let Some(raw) = decode(member, 32) else {
            return Ok(None);
        };
        if self == Self::Ed {
            return Ok(Some(Sum::Ed25519(raw)));
        }
        let V::String(binding) = get(view, &format!("validators.consensus_public_keys:{member}"))?
        else {
            return Ok(None);
        };
        let Some(raw) = decode(&binding, 1952) else {
            return Ok(None);
        };
        let owner = get(view, &address_key(&raw))?;
        Ok((owner == text(member)).then_some(Sum::Mldsa65(raw)))
    }

    fn limit(self) -> usize {
        match self {
            Self::Ed => 256,
            Self::Ml => 64,
        }
    }

    fn desired(self, view: &StateView) -> Result<Members> {
        let V::List(active) = get(view, "validators.active_validators")? else {
            return Ok(vec![]);
        };
        if active.len() > self.limit() {
            return Ok(vec![]);
        }
        let mut members = Members::new();
        let mut remaining = MAX_POWER;
        for value in active {
            let V::String(member) = value else {
                return Ok(vec![]);
            };
            if members.iter().any(|(m, _)| m == &member) {
                continue;
            }
            if !valid_member(self, &member) {
                return Ok(vec![]);
            }
            let Some(power) = power(get(view, &format!("validators.powers:{member}"))?) else {
                return Ok(vec![]);
            };
            remaining -= power;
            if remaining < 0 {
                return Ok(vec![]);
            }
            members.push((member, power));
        }
        Ok(members)
    }
}

fn decode(member: &str, size: usize) -> Option<Vec<u8>> {
    if member.len() != size * 2 || member.bytes().any(|b| b.is_ascii_uppercase()) {
        return None;
    }
    hex::decode(member).ok()
}

fn valid_member(suite: Suite, member: &str) -> bool {
    let Some(raw) = decode(member, 32) else {
        return false;
    };
    if suite == Suite::Ml {
        return true;
    }
    // Same canonical public key requirement as malachite-node/consensus/keys.rs.
    let compressed = CompressedEdwardsY(raw.try_into().expect("checked key length"));
    compressed
        .decompress()
        .is_some_and(|p| p.compress() == compressed && !p.is_identity() && p.is_torsion_free())
}

pub(super) fn address_key(raw: &[u8]) -> String {
    format!(
        "validators.consensus_keys:{}",
        hex::encode(&Sha256::digest(raw)[..20])
    )
}

fn power(value: V) -> Option<i64> {
    let n = match value {
        V::None => return Some(10),
        V::Int(n) if n <= 0.into() => return Some(10),
        V::Int(n) => i64::try_from(n).ok()?,
        V::Decimal(n) => decimal_power(&n.to_string())?,
        _ => return None,
    };
    (n > 0).then_some(n)
}

fn decimal_power(s: &str) -> Option<i64> {
    if s == "0" || s.starts_with('-') {
        return Some(10);
    }
    s.split('.').next()?.parse().ok()
}

fn update(key: Sum, power: i64) -> ValidatorUpdate {
    ValidatorUpdate {
        pub_key: Some(PublicKey { sum: Some(key) }),
        power,
    }
}

pub fn genesis_validators(view: &StateView) -> Result<Vec<ValidatorUpdate>> {
    let suite = Suite::read(view)?;
    let members = suite.desired(view)?;
    ensure!(
        suite == Suite::Ed || !members.is_empty(),
        "empty ML-DSA genesis validator set"
    );
    members
        .into_iter()
        .map(|(m, p)| {
            Ok(update(
                suite
                    .key(view, &m)?
                    .ok_or_else(|| anyhow::anyhow!("invalid consensus key binding"))?,
                p,
            ))
        })
        .collect()
}

pub(super) struct Baseline {
    pub suite: Suite,
    members: Members,
    keys: Vec<Option<Sum>>,
}

fn baseline_member((member, p): (V, V)) -> Result<(String, i64)> {
    let V::String(m) = member else {
        bail!("invalid baseline member")
    };
    Ok((m, number(&p, 1)?))
}

impl Baseline {
    pub fn read(view: &StateView) -> Result<Self> {
        let suite = Suite::read(view)?;
        let members = match get(view, CONSENSUS)? {
            V::None => suite.desired(view)?,
            V::Dict(entries) => entries
                .into_iter()
                .map(baseline_member)
                .collect::<Result<_>>()?,
            _ => bail!("invalid consensus baseline"),
        };
        // Removals use the binding before any calls in this block.
        let keys = members
            .iter()
            .map(|(m, _)| suite.key(view, m))
            .collect::<Result<_>>()?;
        Ok(Self {
            suite,
            members,
            keys,
        })
    }

    fn changed(&self, view: &StateView, desired: &Members) -> Result<Option<Vec<ValidatorUpdate>>> {
        let mut updates = vec![];
        for (member, p) in desired {
            if self.members.iter().any(|(m, old)| m == member && p == old) {
                continue;
            }
            let Some(key) = self.suite.key(view, member)? else {
                return Ok(None);
            };
            updates.push(update(key, *p));
        }
        for ((m, _), key) in self.members.iter().zip(&self.keys) {
            if !desired.iter().any(|(member, _)| m == member) {
                updates.push(update(
                    key.clone()
                        .ok_or_else(|| anyhow::anyhow!("invalid committed validator binding"))?,
                    0,
                ));
            }
        }
        Ok(Some(updates))
    }

    pub fn stage(self, view: &StateView) -> Result<Vec<ValidatorUpdate>> {
        let desired = self.suite.desired(view)?;
        // An invalid or empty selection keeps the effective set.
        let (effective, updates) = if desired.is_empty() {
            (self.members, vec![])
        } else if let Some(changes) = self.changed(view, &desired)? {
            (desired, changes)
        } else {
            (self.members, vec![])
        };
        if !effective.is_empty() {
            let entries = effective
                .into_iter()
                .map(|(member, p)| (V::String(member), int(p)))
                .collect();
            write(view, CONSENSUS, V::Dict(entries))?;
        }
        Ok(updates)
    }
}

#[test]
fn fractional_voting_power_is_truncated_before_validation() {
    let decimal = |s| {
        power(V::Decimal(
            xian_vm_core::VmDecimal::from_str_literal(s).unwrap(),
        ))
    };
    assert_eq!(decimal("-0.5"), Some(10));
    assert_eq!(decimal("0"), Some(10));
    assert_eq!(decimal("0.5"), None);
    assert_eq!(decimal("2.7"), Some(2));
}
