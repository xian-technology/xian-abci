use std::collections::BTreeSet;
use std::io::{Read, Write};
use std::net::SocketAddr;
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};

use anyhow::{Context, Result, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use malachitebft_app_channel::app::types::Keypair;
use multiaddr::Multiaddr;
use serde::Deserialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use time::{OffsetDateTime, format_description::well_known::Rfc3339};
use zeroize::Zeroizing;

use crate::abci::wire;
use crate::consensus::{Address, PrivateKey, PublicKey, SignatureSuite, Validator, ValidatorSet};

pub const MAX_BLOCK_BYTES: usize = 8 * 1024 * 1024;
pub const MAX_TX_BYTES: usize = 4 * 1024 * 1024;
pub const MAX_VALIDATORS: usize = 256;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Settings {
    #[serde(default)]
    pub retention: crate::store::Retention,
    pub genesis_path: PathBuf,
    pub data_dir: PathBuf,
    pub peer_tls: Option<crate::peer_tls::PeerTls>,
    pub network_key: PathBuf,
    pub validator_key: Option<PathBuf>,
    pub signing_state: Option<PathBuf>,
    pub remote_signer: Option<RemoteSignerSettings>,
    pub abci_addr: PathBuf,
    pub rpc_addr: SocketAddr,
    pub metrics_addr: Option<SocketAddr>,
    pub p2p_addr: Multiaddr,
    #[serde(default)]
    pub peers: Vec<Multiaddr>,
    pub mempool_addr: SocketAddr,
    #[serde(default)]
    pub mempool_peers: Vec<SocketAddr>,
    pub moniker: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RemoteSignerSettings {
    pub socket: PathBuf,
    public_key: String,
}

impl Settings {
    pub fn read(path: &Path) -> Result<Self> {
        Self::load(path).with_context(|| format!("node configuration {}", path.display()))
    }

    fn load(path: &Path) -> Result<Self> {
        let json = std::fs::read(path)?;
        let mut settings: Self = serde_json::from_slice(&json)?;
        let base = path.parent().context("node configuration has no parent")?;
        for entry in [
            &mut settings.genesis_path,
            &mut settings.data_dir,
            &mut settings.network_key,
            &mut settings.abci_addr,
        ] {
            *entry = base.join(&*entry);
        }
        for path in [&mut settings.validator_key, &mut settings.signing_state]
            .into_iter()
            .flatten()
        {
            *path = base.join(&*path);
        }
        ensure!(
            settings.validator_key.is_some() || settings.signing_state.is_none(),
            "validator signing state requires a local validator key"
        );
        ensure!(
            settings.validator_key.is_none() || settings.remote_signer.is_none(),
            "select either a local validator key or a remote signer"
        );
        if let Some(remote) = &mut settings.remote_signer {
            remote.socket = base.join(&remote.socket);
        }
        ensure!(
            settings.mempool_peers.len() <= MAX_VALIDATORS,
            "too many mempool peers"
        );
        if let Some(tls) = &mut settings.peer_tls {
            tls.key = base.join(&tls.key);
        }
        settings.retention.keep_blocks(settings.has_validator())?;
        settings.check_endpoints()?;
        Ok(settings)
    }

    pub fn has_validator(&self) -> bool {
        self.validator_key.is_some() || self.remote_signer.is_some()
    }

    pub fn keys(&self, suite: SignatureSuite) -> Result<NodeKeys> {
        let network_seed = read_seed(&self.network_key)?;
        let validator_seed = self.validator_key.as_deref().map(read_seed).transpose()?;
        let network = Keypair::ed25519_from_bytes(*network_seed)?;
        let network_as_validator = PrivateKey::from_seed(suite, *network_seed).public_key();
        let validator = validator_seed.map(|seed| PrivateKey::from_seed(suite, *seed));
        let validator_public = match &self.remote_signer {
            Some(remote) => Some(PublicKey::decode(suite, &hex::decode(&remote.public_key)?)?),
            None => validator.as_ref().map(PrivateKey::public_key),
        };
        if let Some(public) = &validator_public {
            // The peer identity is always Ed25519. Compare in the validator's
            // suite so reusing the seed is detectable with a remote ML-DSA key.
            ensure!(
                *public != network_as_validator,
                "network and validator keys must be independent"
            );
        }
        Ok(NodeKeys {
            network,
            network_as_validator,
            validator,
            validator_public,
        })
    }

    pub fn signing_state_path(&self) -> Option<PathBuf> {
        let key = self.validator_key.as_ref()?;
        Some(self.signing_state.clone().unwrap_or_else(|| {
            let mut filename = key.as_os_str().to_os_string();
            filename.push(".signing.redb");
            PathBuf::from(filename)
        }))
    }
}

pub struct NodeKeys {
    pub network: Keypair,
    pub network_as_validator: PublicKey,
    pub validator: Option<PrivateKey>,
    pub validator_public: Option<PublicKey>,
}

impl NodeKeys {
    pub fn validator_address(&self) -> Option<Address> {
        self.validator_public.as_ref().map(Address::from_public_key)
    }
}

pub(crate) fn read_seed(path: &Path) -> Result<Zeroizing<[u8; 32]>> {
    let subject = || format!("reading key file {}", path.display());
    let file = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
        .with_context(subject)?;
    let metadata = file.metadata()?;
    ensure!(
        metadata.is_file(),
        "{} must be a regular key file",
        path.display()
    );
    ensure!(
        metadata.permissions().mode() & 0o077 == 0,
        "{} must be a private key file (mode 0600)",
        path.display(),
    );
    ensure!(
        metadata.len() <= 128,
        "{} is too large for a seed file",
        path.display()
    );
    let mut contents = Zeroizing::new(Vec::with_capacity(129));
    file.take(129)
        .read_to_end(&mut contents)
        .with_context(subject)?;
    ensure!(contents.len() <= 128, "seed file exceeds 128 bytes");
    let mut seed = Zeroizing::new([0; 32]);
    hex::decode_to_slice(contents.trim_ascii(), seed.as_mut()).with_context(subject)?;
    Ok(seed)
}

pub fn generate_seed(path: &Path, suite: Option<SignatureSuite>) -> Result<serde_json::Value> {
    let keypair = Keypair::generate_ed25519();
    let peer = keypair.public().to_peer_id();
    let secret = keypair.try_into_ed25519()?.secret();
    let mut temporary = tempfile::NamedTempFile::new_in(output_directory(path))?;
    let encoded = Zeroizing::new(hex::encode(secret.as_ref()));
    temporary.write_all(encoded.as_bytes())?;
    temporary.write_all(b"\n")?;
    temporary.as_file().sync_all()?;
    temporary.persist_noclobber(path)?;
    std::fs::File::open(output_directory(path))?.sync_all()?;
    let Some(suite) = suite else {
        return Ok(serde_json::json!({"key_file": path, "peer_id": peer.to_string()}));
    };
    let public = PrivateKey::from_seed(suite, secret.as_ref().try_into()?).public_key();
    Ok(serde_json::json!({
        "key_file": path,
        "validator_suite": suite.genesis_name(),
        "validator_public_key": hex::encode(public.as_bytes()),
        "validator_address": Address::from_public_key(&public).to_string(),
    }))
}

pub fn output_directory(path: &Path) -> &Path {
    path.parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .unwrap_or(Path::new("."))
}

pub struct Genesis {
    pub document: Value,
    pub chain_id: String,
    pub time_nanos: u64,
    pub domain: [u8; 32],
    pub expected_app_hash: [u8; 32],
    pub validators: ValidatorSet,
    pub block_bytes: usize,
    pub evidence_bytes: usize,
}

impl Genesis {
    pub fn read(path: &Path) -> Result<Self> {
        Self::load(path).with_context(|| format!("genesis {}", path.display()))
    }

    fn load(path: &Path) -> Result<Self> {
        let document: Value = serde_json::from_slice(&std::fs::read(path)?)?;
        let chain_id = document["chain_id"]
            .as_str()
            .filter(|id| !id.is_empty())
            .context("genesis requires a chain_id")?
            .to_owned();
        let genesis_time = document["genesis_time"]
            .as_str()
            .context("missing genesis time")?;
        let time_nanos = OffsetDateTime::parse(genesis_time, &Rfc3339)
            .context("invalid genesis time")?
            .unix_timestamp_nanos()
            .try_into()
            .context("invalid genesis time")?;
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
        let expected_app_hash = genesis_app_hash(&document["abci_genesis"])?;
        let validators = genesis_validators(&document)?;
        let block_bytes = genesis_block_limit(&document)?;
        let evidence_bytes = document
            .pointer("/consensus_params/evidence/max_bytes")
            .context("genesis requires an evidence byte limit")?;
        let evidence_bytes = integer(evidence_bytes)
            .and_then(|bytes| Ok(usize::try_from(bytes)?))
            .context("invalid genesis evidence byte limit")?;
        let mut domain = Sha256::new();
        domain.update(b"xian-malachite/genesis/v2\0");
        domain.update(serde_json::to_vec(&document)?);
        Ok(Self {
            document,
            chain_id,
            time_nanos,
            domain: domain.finalize().into(),
            expected_app_hash,
            validators,
            block_bytes,
            evidence_bytes,
        })
    }

    pub fn init_request(&self) -> Result<wire::RequestInitChain> {
        use wire::{ConsensusParams, ValidatorParams};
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
                    pub_key_types: vec![self.validators.suite().genesis_name().into()],
                }),
                ..Default::default()
            }),
        })
    }
}

fn genesis_app_hash(state: &Value) -> Result<[u8; 32]> {
    ensure!(
        state
            .get("number")
            .is_none_or(|value| value == 0 || value == "0"),
        "Malachite requires a fresh genesis at application height zero"
    );
    let mut hash = [0; 32];
    let encoded = state["hash"]
        .as_str()
        .context("missing genesis application root")?;
    hex::decode_to_slice(encoded, &mut hash).context("invalid genesis application root")?;
    Ok(hash)
}

fn genesis_validators(document: &Value) -> Result<ValidatorSet> {
    let suite = genesis_suite(document)?;
    let entries = document["validators"]
        .as_array()
        .context("missing genesis validators")?;
    ensure!(
        !entries.is_empty() && entries.len() <= suite.max_validators(),
        "invalid genesis validator count"
    );
    let mut seen = BTreeSet::new();
    let mut validators = Vec::new();
    for entry in entries {
        ensure!(
            entry["pub_key"]["type"] == suite.genesis_name(),
            "validator key type disagrees with genesis"
        );
        let key = entry["pub_key"]["value"]
            .as_str()
            .context("missing genesis validator key")?;
        let key = PublicKey::decode(suite, &STANDARD.decode(key)?)?;
        let power = integer(&entry["power"])
            .and_then(|power| Ok(u64::try_from(power)?))
            .context("invalid genesis validator power")?;
        let validator = Validator::new(key, power);
        ensure!(
            seen.insert(validator.address),
            "duplicate genesis validator"
        );
        validators.push(validator);
    }
    Ok(ValidatorSet::new(validators)?)
}

fn genesis_suite(document: &Value) -> Result<SignatureSuite> {
    let types = document
        .pointer("/consensus_params/validator/pub_key_types")
        .context("genesis requires an explicit validator key type")?;
    let names = types
        .as_array()
        .context("invalid genesis validator key types")?;
    let [name] = names.as_slice() else {
        anyhow::bail!("genesis must allow exactly one validator key type");
    };
    parse_suite(
        name.as_str()
            .context("invalid genesis validator key type")?,
    )
}

pub fn parse_suite(name: &str) -> Result<SignatureSuite> {
    [SignatureSuite::Ed25519, SignatureSuite::MlDsa65]
        .into_iter()
        .find(|suite| suite.genesis_name() == name)
        .context("validator suite must be ed25519 or ml_dsa_65")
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
    use wire::{PublicKey, public_key::Sum};
    let bytes = validator.public_key.as_bytes().to_vec();
    let key = match validator.public_key.suite() {
        SignatureSuite::Ed25519 => Sum::Ed25519(bytes),
        SignatureSuite::MlDsa65 => Sum::Mldsa65(bytes),
    };
    Ok(wire::ValidatorUpdate {
        pub_key: Some(PublicKey { sum: Some(key) }),
        power: validator.power.try_into()?,
    })
}

pub fn read_validator_updates(updates: &[wire::ValidatorUpdate]) -> Result<Vec<Validator>> {
    use wire::public_key::Sum;
    updates
        .iter()
        .map(|update| {
            let (suite, key) = match update.pub_key.as_ref().and_then(|key| key.sum.as_ref()) {
                Some(Sum::Ed25519(key)) => (SignatureSuite::Ed25519, key),
                Some(Sum::Mldsa65(key)) => (SignatureSuite::MlDsa65, key),
                _ => anyhow::bail!("application requested an unsupported validator key type"),
            };
            Ok(Validator::new(
                PublicKey::decode(suite, key)?,
                update.power.try_into()?,
            ))
        })
        .collect()
}

#[cfg(test)]
pub(crate) fn test_genesis_document() -> Value {
    let key = PrivateKey::from([5; 32]).public_key();
    let suite = key.suite();
    serde_json::json!({
        "chain_id": "local-check",
        "genesis_time": "2026-01-01T00:00:00Z",
        "consensus_params": {
            "validator": {"pub_key_types": [suite.genesis_name()]},
            "evidence": {"max_bytes": 1024},
        },
        "validators": [{
            "power": "1",
            "pub_key": {"type": suite.genesis_name(), "value": STANDARD.encode(key.as_bytes())},
        }],
        "abci_genesis": {"genesis": [], "number": "0", "hash": hex::encode([2; 32])},
    })
}

#[cfg(test)]
mod identity_tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn native_genesis_requires_the_fresh_application_commitment() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("genesis.json");
        let mut document = test_genesis_document();
        let read = |doc: &Value| {
            std::fs::write(&path, doc.to_string()).unwrap();
            Genesis::read(&path)
        };
        read(&document).unwrap();
        for height in [json!("1"), json!(1), json!(false), json!("00")] {
            document["abci_genesis"]["number"] = height;
            assert!(read(&document).is_err(), "accepted non-genesis height");
        }
        document["abci_genesis"]["number"] = json!(0);
        read(&document).unwrap();
        let state = document["abci_genesis"].as_object_mut().unwrap();
        state.remove("number");
        read(&document).unwrap();
        document["abci_genesis"]
            .as_object_mut()
            .unwrap()
            .remove("hash");
        assert!(
            read(&document).is_err(),
            "accepted missing application hash"
        );
        for hash in [json!(false), json!(""), json!("ff"), json!("x".repeat(64))] {
            document["abci_genesis"]["hash"] = hash;
            assert!(
                read(&document).is_err(),
                "accepted invalid application hash"
            );
        }
    }

    #[test]
    fn keygen_reports_the_public_validator_identity_for_each_suite() {
        let dir = tempfile::tempdir().unwrap();
        for suite in [SignatureSuite::Ed25519, SignatureSuite::MlDsa65] {
            let path = dir.path().join(suite.genesis_name());
            let report = generate_seed(&path, Some(suite)).unwrap();
            let seed = read_seed(&path).unwrap();
            let public = PrivateKey::from_seed(suite, *seed).public_key();
            assert_eq!(
                report["validator_public_key"],
                hex::encode(public.as_bytes())
            );
            assert_eq!(
                report["validator_address"],
                Address::from_public_key(&public).to_string()
            );
            assert_eq!(report["validator_suite"], suite.genesis_name());
            assert!(report.get("peer_id").is_none());
            assert!(generate_seed(&path, Some(suite)).is_err());
            assert_eq!(read_seed(&path).unwrap(), seed);
        }
    }

    #[test]
    fn keygen_defaults_to_generating_network_identity() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("network.key");
        let report = generate_seed(&path, None).unwrap();
        let key = Keypair::ed25519_from_bytes(*read_seed(&path).unwrap()).unwrap();
        assert_eq!(report["peer_id"], key.public().to_peer_id().to_string());
        assert!(report.get("validator_public_key").is_none());
    }

    fn settings(dir: &Path) -> PathBuf {
        let path = dir.join("node.json");
        std::fs::write(
            &path,
            json!({
                "genesis_path": "genesis.json", "data_dir": "data",
                "network_key": "network.key", "abci_addr": "abci.sock",
                "rpc_addr": "127.0.0.1:26657", "mempool_addr": "127.0.0.1:26658",
                "p2p_addr": "/ip4/127.0.0.1/tcp/26656",
            })
            .to_string(),
        )
        .unwrap();
        path
    }

    /// Every refusal names the file and says which value is wrong.
    #[test]
    fn wrong_or_contradictory_values_are_refused_with_their_reason() {
        let dir = tempfile::tempdir().unwrap();
        let path = settings(dir.path());
        let node: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        for (field, value, reason) in [
            ("rpc_port", json!(1), "rpc_port"),
            ("rpc_addr", json!("localhost:1"), "socket address"),
            ("rpc_addr", json!("127.0.0.1:70000"), "socket address"),
            ("p2p_addr", json!("127.0.0.1:26656"), "multiaddr"),
            ("signing_state", json!("s.redb"), "local validator key"),
            (
                "retention",
                json!({"profile": "replica", "keep_blocks": -1, "archive_confirmed": true}),
                "-1",
            ),
            (
                "retention",
                json!({"profile": "validator", "keep_blocks": 9, "archive_confirmed": true}),
                "signing role",
            ),
            ("mempool_peers", json!(vec!["127.0.0.1:1"; 257]), "too many"),
        ] {
            let mut changed = node.clone();
            changed[field] = value.clone();
            std::fs::write(&path, changed.to_string()).unwrap();
            let error = format!("{:#}", Settings::read(&path).err().expect(field));
            assert!(error.contains(reason), "{field}={value}: {error}");
            assert!(error.contains("node.json"), "{field}={value}: {error}");
        }

        let path = dir.path().join("genesis.json");
        for (field, value, reason) in [
            ("/genesis_time", json!("yesterday"), "genesis time"),
            (
                "/genesis_time",
                json!("1960-01-01T00:00:00Z"),
                "genesis time",
            ),
            (
                "/consensus_params/evidence/max_bytes",
                json!(-1),
                "evidence",
            ),
            (
                "/consensus_params/evidence/max_bytes",
                json!("x"),
                "evidence",
            ),
            ("/validators/0/power", json!("-1"), "power"),
            ("/validators/0/power", json!(1.5), "power"),
            ("/validators/0/power", json!(0), "power"),
            ("/validators/0/pub_key/value", json!("AAAA"), "key"),
        ] {
            let mut document = test_genesis_document();
            *document.pointer_mut(field).unwrap() = value.clone();
            std::fs::write(&path, document.to_string()).unwrap();
            let error = format!("{:#}", Genesis::read(&path).err().expect(field));
            assert!(error.contains(reason), "{field}={value}: {error}");
            assert!(error.contains("genesis.json"), "{field}={value}: {error}");
        }
        std::fs::remove_file(&path).unwrap();
        let error = format!("{:#}", Genesis::read(&path).err().unwrap());
        assert!(error.contains("genesis.json"), "{error}");
    }

    fn key(path: &Path, seed: u8) {
        use std::{io::Write, os::unix::fs::OpenOptionsExt};
        std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(path)
            .unwrap()
            .write_all(hex::encode([seed; 32]).as_bytes())
            .unwrap();
    }

    #[test]
    fn seed_files_require_private_bounded_regular_files_without_symlinks() -> Result<()> {
        let home = tempfile::tempdir()?;
        let path = home.path().join("seed");
        let alias = home.path().join("alias");
        key(&path, 3);
        std::os::unix::fs::symlink(&path, &alias)?;
        assert!(read_seed(&alias).is_err());
        assert!(read_seed(home.path()).is_err());
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644))?;
        assert!(read_seed(&path).is_err());
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600))?;
        let encoded = hex::encode([3; 32]);
        std::fs::write(&path, format!("{encoded:128}"))?;
        assert_eq!(*read_seed(&path)?, [3; 32]);
        std::fs::write(&path, format!("{encoded:129}"))?;
        assert!(read_seed(&path).is_err());
        Ok(())
    }

    #[test]
    fn strict_loopback_requires_tls_and_rejects_reused_keys_and_ambiguous_routes() -> Result<()> {
        let home = tempfile::tempdir()?;
        let path = settings(home.path());
        let mut settings = Settings::read(&path)?;
        key(&settings.network_key, 1);
        let validator = home.path().join("validator.key");
        key(&validator, 2);
        settings.validator_key = Some(validator.clone());
        let suite = SignatureSuite::MlDsa65;
        let keys = settings.keys(suite)?;
        let mut document = test_genesis_document();
        document["consensus_params"]["validator"]["pub_key_types"] = json!([suite.genesis_name()]);
        document["validators"][0]["pub_key"] = json!({
            "type": suite.genesis_name(),
            "value": STANDARD.encode(keys.validator_public.as_ref().unwrap().as_bytes()),
        });
        std::fs::write(&settings.genesis_path, document.to_string())?;
        let genesis = Genesis::read(&settings.genesis_path)?;
        assert!(settings.transport(&keys, &genesis).is_err());
        let id = Keypair::generate_ed25519().public().to_peer_id();
        let relay = "127.0.0.1:8002";
        let peer = json!({"peer_id":id.to_string(),"pin":hex::encode([42;32]),"relay":relay});
        let tls = home.path().join("peer-tls.key");
        key(&tls, 3);
        settings.peers = vec![format!("/ip4/127.0.0.1/tcp/8001/p2p/{id}").parse()?];
        settings.mempool_peers = vec![relay.parse()?];
        for (path, peers, ok) in [
            (&tls, json!([peer]), true),
            (&settings.network_key.clone(), json!([peer]), false),
            (&validator, json!([peer]), false),
            (&tls, json!([]), false),
            (&tls, json!([peer, peer]), false),
        ] {
            settings.peer_tls = Some(serde_json::from_value(json!({"key":path,"peers":peers}))?);
            assert_eq!(settings.transport(&keys, &genesis).is_ok(), ok);
        }
        // A replica has no local signing key but knows all genesis validators.
        settings.validator_key = None;
        let replica = settings.keys(suite)?;
        let mut reused = peer.clone();
        reused["pin"] = json!(hex::encode(
            libp2p_noise::xian::Identity::from_seed(&[2; 32])?.pin()
        ));
        for (path, binding) in [(&tls, reused), (&validator, peer.clone())] {
            settings.peer_tls = Some(serde_json::from_value(
                json!({"key":path,"peers":[binding]}),
            )?);
            assert!(settings.transport(&replica, &genesis).is_err());
        }
        settings.peer_tls = Some(serde_json::from_value(json!({"key":tls,"peers":[peer]}))?);
        settings.network_key = validator;
        assert!(
            settings
                .transport(&settings.keys(suite)?, &genesis)
                .is_err()
        );
        settings.p2p_addr = "/ip4/127.0.0.1/udp/8001/quic-v1".parse()?;
        assert!(settings.check_endpoints().is_err());
        Ok(())
    }

    #[test]
    fn replica_has_a_persistent_network_identity_without_a_signer() {
        let dir = tempfile::tempdir().unwrap();
        let path = settings(dir.path());
        key(&dir.path().join("network.key"), 7);

        let keys = Settings::read(&path)
            .unwrap()
            .keys(SignatureSuite::Ed25519)
            .unwrap();
        assert!(keys.validator.is_none());
        let peer = keys.network.public().to_peer_id();
        let reopened = Settings::read(&path)
            .unwrap()
            .keys(SignatureSuite::Ed25519)
            .unwrap();
        assert_eq!(peer, reopened.network.public().to_peer_id());
    }

    #[test]
    fn signing_identity_cannot_reuse_the_network_key() {
        let dir = tempfile::tempdir().unwrap();
        let path = settings(dir.path());
        key(&dir.path().join("network.key"), 7);
        let mut settings = Settings::read(&path).unwrap();
        let validator = dir.path().join("validator.key");
        key(&validator, 7);
        settings.validator_key = Some(validator);

        let Err(error) = settings.keys(SignatureSuite::Ed25519) else {
            panic!("reused key accepted")
        };
        assert!(error.to_string().contains("must be independent"));
    }

    #[test]
    fn remote_validator_must_use_an_independent_seed_for_either_suite() {
        let dir = tempfile::tempdir().unwrap();
        let path = settings(dir.path());
        key(&dir.path().join("network.key"), 7);
        let mut settings = Settings::read(&path).unwrap();
        for suite in [SignatureSuite::Ed25519, SignatureSuite::MlDsa65] {
            for seed in [7, 9] {
                let public = PrivateKey::from_seed(suite, [seed; 32]).public_key();
                settings.remote_signer = Some(RemoteSignerSettings {
                    socket: dir.path().join("signer.sock"),
                    public_key: hex::encode(public.as_bytes()),
                });
                assert_eq!(
                    settings.keys(suite).is_ok(),
                    seed != 7,
                    "{suite:?}, seed {seed}"
                );
            }
        }
    }

    #[test]
    fn remote_validator_uses_only_the_pinned_public_key() {
        let dir = tempfile::tempdir().unwrap();
        let path = settings(dir.path());
        key(&dir.path().join("network.key"), 7);
        let expected = PrivateKey::from([9; 32]).public_key();
        let mut document: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        document["remote_signer"] = json!({
            "socket": "signer.sock",
            "public_key": hex::encode(expected.as_bytes()),
        });
        std::fs::write(&path, document.to_string()).unwrap();
        let loaded = Settings::read(&path).unwrap();
        assert!(loaded.has_validator());
        let keys = loaded.keys(SignatureSuite::Ed25519).unwrap();
        assert!(keys.validator.is_none());
        assert_eq!(
            keys.validator_address(),
            Some(Address::from_public_key(&expected))
        );

        document["validator_key"] = json!("validator.key");
        std::fs::write(&path, document.to_string()).unwrap();
        assert!(Settings::read(&path).is_err());
    }
}

#[cfg(test)]
mod transport_tests {
    use super::*;
    #[test]
    fn private_interfaces_require_pinned_peer_tls() {
        let config = tempfile::NamedTempFile::new().unwrap();
        let mut settings = serde_json::json!({
            "genesis_path":"genesis","network_key":"network.key","data_dir":"data",
            "abci_addr":"app.sock","rpc_addr":"127.0.0.1:8000",
            "p2p_addr":"/ip4/127.0.0.1/tcp/8001","mempool_addr":"127.0.0.1:8002"
        });
        let read = |value: &Value| {
            std::fs::write(config.path(), value.to_string()).unwrap();
            Settings::read(config.path())
        };
        assert!(read(&settings).is_ok());
        for (field, value) in [
            ("p2p_addr", serde_json::json!("/ip4/10.0.0.1/tcp/8001")),
            ("mempool_addr", serde_json::json!("0.0.0.0:8002")),
            ("mempool_peers", serde_json::json!(["10.0.0.2:8002"])),
            ("peers", serde_json::json!(["/ip4/10.0.0.2/tcp/8001"])),
        ] {
            let mut external = settings.clone();
            external[field] = value;
            assert!(read(&external).is_err(), "{field}");
        }
        settings["peer_tls"] = Value::Null;
        settings["mempool_addr"] = serde_json::json!("[::]:8002");
        assert!(read(&settings).is_err());
    }
}
