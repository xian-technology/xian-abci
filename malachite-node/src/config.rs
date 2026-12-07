use std::collections::BTreeSet;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};

use anyhow::{Context, Result, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use multiaddr::Multiaddr;
use serde::Deserialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use time::{OffsetDateTime, format_description::well_known::Rfc3339};

use crate::abci::{tendermint, wire};
use crate::consensus::{PrivateKey, PublicKey, Validator, ValidatorSet};

pub const MAX_BLOCK_BYTES: usize = 8 * 1024 * 1024;
pub const MAX_TX_BYTES: usize = 4 * 1024 * 1024;
pub const MAX_VALIDATORS: usize = 256;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Settings {
    pub genesis_path: PathBuf,
    pub data_dir: PathBuf,
    pub validator_key: PathBuf,
    pub abci_addr: PathBuf,
    pub rpc_addr: SocketAddr,
    pub p2p_addr: Multiaddr,
    #[serde(default)]
    pub peers: Vec<Multiaddr>,
    pub mempool_addr: SocketAddr,
    #[serde(default)]
    pub mempool_peers: Vec<SocketAddr>,
    pub moniker: Option<String>,
}

impl Settings {
    pub fn read(path: &Path) -> Result<Self> {
        let json = std::fs::read(path).with_context(|| format!("reading {}", path.display()))?;
        let mut settings: Self = serde_json::from_slice(&json)?;
        let base = path.parent().context("node configuration has no parent")?;
        for entry in [
            &mut settings.genesis_path,
            &mut settings.data_dir,
            &mut settings.validator_key,
            &mut settings.abci_addr,
        ] {
            *entry = base.join(&*entry);
        }
        ensure!(
            settings.mempool_peers.len() <= MAX_VALIDATORS,
            "too many mempool peers"
        );
        Ok(settings)
    }

    pub fn key(&self) -> Result<PrivateKey> {
        let contents = std::fs::read_to_string(&self.validator_key).with_context(|| {
            format!(
                "reading validator key file {}",
                self.validator_key.display()
            )
        })?;
        let mut seed = [0; 32];
        hex::decode_to_slice(contents.trim(), &mut seed).context("invalid Ed25519 seed file")?;
        Ok(PrivateKey::from(seed))
    }
}

pub struct Genesis {
    pub document: Value,
    pub chain_id: String,
    pub time_nanos: u64,
    pub domain: [u8; 32],
    pub expected_app_hash: Option<[u8; 32]>,
    pub validators: ValidatorSet,
    pub block_bytes: usize,
}

impl Genesis {
    pub fn read(path: &Path) -> Result<Self> {
        let document: Value = serde_json::from_slice(&std::fs::read(path)?)?;
        let chain_id = document["chain_id"]
            .as_str()
            .filter(|id| !id.is_empty())
            .context("genesis requires a chain_id")?
            .to_owned();
        let genesis_time = document["genesis_time"]
            .as_str()
            .context("missing genesis time")?;
        let time_nanos = OffsetDateTime::parse(genesis_time, &Rfc3339)?
            .unix_timestamp_nanos()
            .try_into()?;
        let height = document
            .get("initial_height")
            .map(integer)
            .transpose()?
            .unwrap_or(1);
        ensure!(
            matches!(height, 0 | 1),
            "Malachite requires a fresh genesis starting at height 1"
        );
        ensure!(
            document["abci_genesis"]["genesis"].is_array(),
            "missing Xian genesis state"
        );
        let expected_app_hash = document
            .pointer("/abci_genesis/hash")
            .and_then(Value::as_str)
            .filter(|value| !value.is_empty())
            .map(|value| {
                let mut hash = [0; 32];
                hex::decode_to_slice(value, &mut hash)?;
                Ok::<_, hex::FromHexError>(hash)
            })
            .transpose()?;
        let validators = genesis_validators(&document)?;
        let block_bytes = genesis_block_limit(&document)?;
        let mut domain = Sha256::new();
        domain.update(b"xian-malachite/genesis/v1\0");
        domain.update(serde_json::to_vec(&document)?);
        Ok(Self {
            document,
            chain_id,
            time_nanos,
            domain: domain.finalize().into(),
            expected_app_hash,
            validators,
            block_bytes,
        })
    }

    pub fn init_request(&self) -> Result<wire::RequestInitChain> {
        use tendermint::types::{ConsensusParams, ValidatorParams};
        Ok(wire::RequestInitChain {
            time: Some(timestamp(self.time_nanos)),
            chain_id: self.chain_id.clone(),
            initial_height: 1,
            validators: self
                .validators
                .validators()
                .iter()
                .map(validator_update)
                .collect::<Result<_>>()?,
            consensus_params: Some(ConsensusParams {
                validator: Some(ValidatorParams {
                    pub_key_types: vec!["ed25519".into()],
                }),
                ..Default::default()
            }),
            ..Default::default()
        })
    }
}

fn genesis_validators(document: &Value) -> Result<ValidatorSet> {
    let entries = document["validators"]
        .as_array()
        .context("missing genesis validators")?;
    ensure!(
        !entries.is_empty() && entries.len() <= MAX_VALIDATORS,
        "invalid genesis validator count"
    );
    let mut seen = BTreeSet::new();
    let mut validators = Vec::new();
    for entry in entries {
        ensure!(
            entry["pub_key"]["type"] == "tendermint/PubKeyEd25519",
            "Malachite requires Ed25519 genesis validators"
        );
        let key = entry["pub_key"]["value"]
            .as_str()
            .context("missing genesis validator key")?;
        let key = PublicKey::from_bytes(
            STANDARD
                .decode(key)?
                .try_into()
                .map_err(|_| anyhow::anyhow!("invalid Ed25519 public key length"))?,
        )
        .map_err(|error| anyhow::anyhow!("invalid Ed25519 public key: {error}"))?;
        let power = u64::try_from(integer(&entry["power"])?)?;
        let validator = Validator::new(key, power);
        ensure!(
            seen.insert(validator.address),
            "duplicate genesis validator"
        );
        validators.push(validator);
    }
    Ok(ValidatorSet::new(validators)?)
}

fn genesis_block_limit(document: &Value) -> Result<usize> {
    let max = document
        .pointer("/consensus_params/block/max_bytes")
        .map(integer)
        .transpose()?;
    let block_bytes = if let Some(max) = max {
        ensure!(max > 0, "block max_bytes must be positive");
        usize::try_from(max)?.min(MAX_BLOCK_BYTES)
    } else {
        MAX_BLOCK_BYTES
    };
    Ok(block_bytes)
}

fn integer(value: &Value) -> Result<i64> {
    if let Some(integer) = value.as_i64() {
        return Ok(integer);
    }
    Ok(value
        .as_str()
        .context("expected integer in genesis")?
        .parse()?)
}

pub fn timestamp(nanos: u64) -> prost_types::Timestamp {
    prost_types::Timestamp {
        seconds: (nanos / 1_000_000_000) as i64,
        nanos: (nanos % 1_000_000_000) as i32,
    }
}

pub fn validator_update(validator: &Validator) -> Result<wire::ValidatorUpdate> {
    use tendermint::crypto::{PublicKey, public_key::Sum};
    Ok(wire::ValidatorUpdate {
        pub_key: Some(PublicKey {
            sum: Some(Sum::Ed25519(validator.public_key.as_bytes().to_vec())),
        }),
        power: validator.power.try_into()?,
    })
}

pub fn read_validator_updates(updates: &[wire::ValidatorUpdate]) -> Result<Vec<Validator>> {
    use tendermint::crypto::public_key::Sum;
    updates
        .iter()
        .map(|update| {
            let Some(Sum::Ed25519(key)) = update.pub_key.as_ref().and_then(|key| key.sum.as_ref())
            else {
                anyhow::bail!("application requested a non-Ed25519 validator");
            };
            Ok(Validator::new(
                PublicKey::from_bytes(key.as_slice().try_into()?)
                    .map_err(|error| anyhow::anyhow!("invalid Ed25519 public key: {error}"))?,
                update.power.try_into()?,
            ))
        })
        .collect()
}
