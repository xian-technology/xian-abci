use std::fs::{self, File};
use std::io::{self, BufReader, BufWriter, Read, Write};
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::process::Command;

use anyhow::{Context, Result, bail, ensure};
use bytes::Bytes;
use malachitebft_app_channel::app::types::codec::Codec;
use malachitebft_core_types::CommitCertificate;
use rustix::fs::{CWD, RenameFlags, renameat_with};
use rustix::io::Errno;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use tempfile::{NamedTempFile, TempDir};

use crate::chain::ExtendedCertificate;
use crate::config::{Genesis, MAX_BLOCK_BYTES, Settings, output_directory};
use crate::consensus::{BlockId, BlockValue, XianCodec, XianContext, XianVerifier};
use crate::protocol::{ApplicationStop, PROTOCOL_STOP_EXIT_CODE};
use crate::recovery::{DigestWriter, Trust};
use crate::store::{ChainState, Decision, Store};

const MAGIC: &[u8; 8] = b"XIANSNP1";
const MAX_HEADER: usize = MAX_BLOCK_BYTES + 2 * 1024 * 1024;
const DB: &str = "chain.redb";
const LMDB: &str = "data.mdb";
const RECOVERY_PROOF: &str = "certified-snapshot.proof";

#[derive(Deserialize)]
struct ApplicationPoint {
    height: u64,
    app_hash: String,
    block_id: String,
    time_nanos: u64,
    /// The protocol the snapshot height ran under, from its schedule.
    protocol: u32,
}

/// What verifying a staged snapshot establishes for its report.
struct Verified {
    floor: u64,
    protocol: u32,
}

#[derive(Debug, Serialize, Deserialize)]
struct Header {
    domain: [u8; 32],
    height: u64,
    block_id: [u8; 32],
    app_hash: [u8; 32],
    successor: CertifiedValue,
}

#[derive(Debug, Serialize, Deserialize)]
struct CertifiedValue {
    value: Bytes,
    certificate: Bytes,
}

#[derive(Serialize, Deserialize)]
pub struct Witness {
    domain: [u8; 32],
    snapshot_height: u64,
    successor: CertifiedValue,
}

impl Witness {
    pub fn from_store(settings: &Settings, snapshot_height: u64) -> Result<Self> {
        ensure!(
            snapshot_height > 0,
            "snapshot witness requires a committed parent"
        );
        let genesis = Genesis::read(&settings.genesis_path)?;
        let store = Store::open_existing(&settings.data_dir)
            .context("stop the archival witness before exporting its certificate")?;
        let state = store
            .state()?
            .context("archival witness is uninitialized")?;
        ensure!(
            state.domain == genesis.domain,
            "archival witness genesis differs from its store"
        );
        let height = snapshot_height
            .checked_add(1)
            .context("invalid snapshot height")?;
        let successor = store
            .block(height)?
            .context("archival witness is missing the certified successor")?;
        Ok(Self {
            domain: genesis.domain,
            snapshot_height,
            successor: successor.into(),
        })
    }

    pub fn read(path: &Path) -> Result<Self> {
        Ok(postcard::from_bytes(&read_bounded(File::open(path)?)?)?)
    }

    pub fn write(&self, path: &Path) -> Result<()> {
        let bytes = postcard::to_allocvec(self)?;
        ensure!(bytes.len() <= MAX_HEADER, "snapshot witness exceeds limit");
        let mut temporary = NamedTempFile::new_in(output_directory(path))?;
        temporary.write_all(&bytes)?;
        temporary.as_file_mut().sync_all()?;
        temporary.persist_noclobber(path)?;
        File::open(output_directory(path))?.sync_all()?;
        Ok(())
    }
}

impl From<Decision> for CertifiedValue {
    fn from(decision: Decision) -> Self {
        Self {
            value: decision.value,
            certificate: decision.certificate,
        }
    }
}

impl Header {
    fn report(&self, genesis: &Genesis, digest: [u8; 32], verified: &Verified) -> Value {
        json!({
            "schema_version": 1,
            "kind": "certified_state_snapshot",
            "chain_id": genesis.chain_id,
            "genesis_domain": hex::encode(self.domain),
            "height": self.height,
            "block_hash": hex::encode(self.block_id),
            "app_hash": hex::encode(self.app_hash),
            "earliest_height": verified.floor,
            "sha256": hex::encode(digest),
            "protocol": verified.protocol,
        })
    }

    fn authenticate(&self, genesis: &Genesis, trust: &Trust) -> Result<()> {
        ensure!(
            self.domain == genesis.domain
                && self.height > 0
                && self.height == trust.height
                && self.block_id == trust.block_hash
                && self.app_hash == trust.app_hash,
            "snapshot does not match the trusted chain checkpoint"
        );
        Ok(())
    }
}

pub async fn export(
    settings: &Settings,
    app_home: &Path,
    witness: Option<&Path>,
    witness_settings: Option<&Settings>,
    app_bin: &Path,
    output: &Path,
) -> Result<Value> {
    let genesis = matching_genesis(settings, app_home)?;
    let source = Store::open_existing(&settings.data_dir)
        .context("stop the snapshot source before export")?;
    let state = source
        .state()?
        .context("snapshot source is uninitialized")?;
    let witness = match (witness, witness_settings) {
        (Some(path), None) => Witness::read(path)?,
        (None, Some(settings)) => Witness::from_store(settings, state.height)?,
        _ => anyhow::bail!("select exactly one snapshot witness source"),
    };
    ensure!(
        state.domain == genesis.domain
            && witness.domain == state.domain
            && witness.snapshot_height == state.height,
        "snapshot witness is for a different genesis or height"
    );
    let header = Header {
        domain: state.domain,
        height: state.height,
        block_id: state.hash.context("snapshot requires a committed block")?,
        app_hash: state.app_hash.as_slice().try_into()?,
        successor: witness.successor,
    };

    let stage = TempDir::new_in(output_directory(output))?;
    let stores = Staged::new(stage.path(), stage.path())?;
    source.copy_snapshot(stores.chain.path())?;
    fs::copy(
        app_home.join("xian/lmdb").join(LMDB),
        stores.application.path().join(LMDB),
    )
    .context("copying the stopped application LMDB")?;
    let verified = stores.verify(&genesis, &header, app_bin).await?;

    let mut temporary = NamedTempFile::new_in(output_directory(output))?;
    let digest = write_archive(BufWriter::new(temporary.as_file_mut()), &header, &stores)?;
    temporary.as_file_mut().sync_all()?;
    temporary.persist_noclobber(output)?;
    File::open(output_directory(output))?.sync_all()?;
    Ok(header.report(&genesis, digest, &verified))
}

pub async fn restore(
    settings: &Settings,
    app_home: &Path,
    app_bin: &Path,
    archive: &Path,
    trust: Trust,
) -> Result<Value> {
    ensure!(
        !settings.has_validator(),
        "snapshot restore requires a replica configuration"
    );
    ensure!(
        app_home.is_dir(),
        "prepare the replica application home before restoring"
    );
    let genesis = matching_genesis(settings, app_home)?;
    settings.keys(genesis.validators.suite())?;
    ensure!(
        !settings.data_dir.join("consensus.wal").exists(),
        "restore requires a fresh replica"
    );
    let lmdb = app_home.join("xian/lmdb");
    fs::create_dir_all(&lmdb)?;
    fs::create_dir_all(&settings.data_dir)?;
    let stores = Staged::new(&settings.data_dir, &lmdb)?;
    let header = read_archive(archive, &stores, trust.sha256)?;
    header.authenticate(&genesis, &trust)?;
    let verified = stores.verify(&genesis, &header, app_bin).await?;
    let proof = stores.chain.path().join(RECOVERY_PROOF);
    let mut file = File::create_new(&proof)?;
    file.write_all(&postcard::to_allocvec(&header)?)?;
    file.sync_all()?;
    // Persist the directories before any checkpoint file becomes visible.
    for directory in [
        app_home.join("xian"),
        app_home.to_owned(),
        output_directory(&settings.data_dir).to_owned(),
    ] {
        File::open(directory)?.sync_all()?;
    }
    stores.publish(&settings.data_dir, &lmdb)?;
    Ok(header.report(&genesis, trust.sha256, &verified))
}

fn matching_genesis(settings: &Settings, app_home: &Path) -> Result<Genesis> {
    let genesis = Genesis::read(&settings.genesis_path)?;
    let path = app_home.join("config/genesis.json");
    let application: Value = serde_json::from_slice(
        &fs::read(&path)
            .with_context(|| format!("reading application genesis {}", path.display()))?,
    )
    .context("decoding application genesis")?;
    ensure!(
        application == genesis.document,
        "application and node genesis differ"
    );
    Ok(genesis)
}

pub async fn verify_signer_checkpoint(
    data_dir: &Path,
    genesis: &Genesis,
    store: &Store,
    state: &ChainState,
) -> Result<bool> {
    let proof = match File::open(data_dir.join(RECOVERY_PROOF)) {
        Ok(proof) => proof,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(error) => return Err(error.into()),
    };
    let bytes = read_bounded(proof)?;
    let header = postcard::from_bytes(&bytes)?;
    verify_chain(genesis, &header, store, state).await?;
    Ok(true)
}

fn read_bounded(file: File) -> Result<Vec<u8>> {
    let mut bytes = Vec::new();
    file.take(MAX_HEADER as u64 + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() <= MAX_HEADER, "snapshot proof exceeds limit");
    Ok(bytes)
}

struct Staged {
    chain: TempDir,
    application: TempDir,
}

impl Staged {
    fn new(chain_dir: &Path, app_dir: &Path) -> Result<Self> {
        Ok(Self {
            chain: TempDir::new_in(chain_dir)?,
            application: TempDir::new_in(app_dir)?,
        })
    }

    fn publish(&self, chain_dir: &Path, lmdb: &Path) -> Result<()> {
        // Check every destination first. The native application can start
        // once data.mdb exists, so publish it only after the chain and proof.
        let files = [
            (
                self.chain.path().join(RECOVERY_PROOF),
                chain_dir.join(RECOVERY_PROOF),
            ),
            (self.chain.path().join(DB), chain_dir.join(DB)),
            (self.application.path().join(LMDB), lmdb.join(LMDB)),
        ];
        for (staged, target) in &files {
            verify_destination(staged, target)?;
        }
        for (staged, target) in &files {
            install(staged, target)?;
        }
        Ok(())
    }

    async fn verify(&self, genesis: &Genesis, header: &Header, app_bin: &Path) -> Result<Verified> {
        let store = Store::open_existing(self.chain.path())?;
        store.validate_snapshot()?;
        let state = store.state()?.context("snapshot has no chain state")?;
        verify_chain(genesis, header, &store, &state).await?;

        let point = inspect_app(app_bin, self.application.path())?;
        ensure!(
            point.height == state.height
                && point.time_nanos == state.time_nanos
                && hex::decode(point.app_hash)? == header.app_hash
                && hex::decode(point.block_id)? == header.block_id,
            "snapshot application database disagrees with the certified checkpoint"
        );
        Ok(Verified {
            floor: store.history_floor()?,
            protocol: point.protocol,
        })
    }
}

async fn verify_chain(
    genesis: &Genesis,
    header: &Header,
    store: &Store,
    state: &ChainState,
) -> Result<()> {
    ensure!(
        state.domain == genesis.domain
            && state.domain == header.domain
            && state.height == header.height
            && state.hash == Some(header.block_id)
            && state.app_hash == header.app_hash,
        "snapshot chain database disagrees with its checkpoint"
    );
    let decision = store
        .block(state.height)?
        .context("snapshot is missing its head block")?;
    verify_proof(state, decision, &header.successor).await
}

async fn verify_head(
    state: &ChainState,
    head: &Decision,
    verifier: &XianVerifier,
) -> Result<BlockId> {
    let last = state
        .last_validators
        .as_ref()
        .context("missing head validator set")?;
    let head_id = BlockId::from_block_bytes(&head.value);
    let head_value = BlockValue::decode(&head.value)?;
    ensure!(
        state.hash == Some(head_id.0)
            && head_id.0 == head.hash
            && head.height == state.height
            && head_value.height == state.height
            && head.time_nanos == state.time_nanos
            && head_value.time_nanos == state.time_nanos
            && head.app_hash == state.app_hash
            && &head.validators == last
            && head.upcoming_validators == state.next_validators,
        "inconsistent snapshot head or validator context"
    );
    // Decided persists the first quorum with the block. Finalized can add
    // late precommits to the chain state without rewriting the block.
    let decided: ExtendedCertificate = XianCodec.decode(head.certificate.clone())?;
    ensure!(
        decided.height.0 == state.height && decided.value_id == head_id,
        "decision certificate does not bind the snapshot head"
    );
    verifier
        .verify_certificate(&decided.trim_vote_extensions(), last)
        .await?;
    if head.certificate != state.certificate {
        let finalized: ExtendedCertificate = XianCodec.decode(state.certificate.clone())?;
        ensure!(
            finalized.height == decided.height
                && finalized.value_id == head_id
                && finalized.round == decided.round,
            "finalized certificate does not bind the snapshot decision"
        );
        verifier
            .verify_certificate(&finalized.trim_vote_extensions(), last)
            .await?;
    }
    Ok(head_id)
}

async fn verify_proof(
    state: &ChainState,
    head: Decision,
    successor: &CertifiedValue,
) -> Result<()> {
    let verifier = XianVerifier::new(state.domain);
    let head_id = verify_head(state, &head, &verifier).await?;
    let last = &head.validators;
    let next_value = BlockValue::decode(&successor.value)?;
    let next_certificate: ExtendedCertificate = XianCodec.decode(successor.certificate.clone())?;
    let previous: CommitCertificate<XianContext> = XianCodec.decode(
        next_value
            .previous_commit
            .context("certified successor has no parent commit")?
            .into(),
    )?;
    let next_height = state
        .height
        .checked_add(1)
        .context("invalid snapshot height")?;
    ensure!(
        previous.height.0 == state.height
            && previous.value_id == head_id
            && next_value.height == next_height
            && next_certificate.height.0 == next_height
            && next_certificate.value_id == BlockId::from_block_bytes(&successor.value)
            && next_value.time_nanos > state.time_nanos
            && next_value.previous_app_hash == state.app_hash,
        "successor certificate does not bind the snapshot application root and block"
    );
    verifier.verify_certificate(&previous, last).await?;
    verifier
        .verify_certificate(
            &next_certificate.trim_vote_extensions(),
            &state.current_validators,
        )
        .await?;
    Ok(())
}

fn inspect_app(binary: &Path, directory: &Path) -> Result<ApplicationPoint> {
    let report = Command::new(binary)
        .arg("--inspect-malachite-lmdb")
        .arg(directory)
        .output()
        .context("launching Xian application snapshot inspector")?;
    if !report.status.success() {
        let rejection = format!(
            "Xian rejected snapshot LMDB: {}",
            String::from_utf8_lossy(&report.stderr)
        );
        // The inspector needs a newer protocol: this command exits like it does.
        if report.status.code() == Some(PROTOCOL_STOP_EXIT_CODE) {
            return Err(ApplicationStop(rejection).into());
        }
        bail!(rejection);
    }
    Ok(serde_json::from_slice(&report.stdout)?)
}

fn write_archive(output: impl Write, header: &Header, stores: &Staged) -> Result<[u8; 32]> {
    let mut output = DigestWriter::new(output);
    output.write_all(MAGIC)?;
    let header = postcard::to_allocvec(header)?;
    ensure!(header.len() <= MAX_HEADER, "snapshot header exceeds limit");
    output.write_all(&u64::try_from(header.len())?.to_be_bytes())?;
    output.write_all(&header)?;
    for path in [
        stores.chain.path().join(DB),
        stores.application.path().join(LMDB),
    ] {
        let mut file = File::open(path)?;
        let size = file.metadata()?.len();
        output.write_all(&size.to_be_bytes())?;
        ensure!(
            io::copy(&mut file, &mut output)? == size,
            "staged snapshot file changed"
        );
    }
    output.flush()?;
    Ok(output.finish())
}

fn read_archive(archive: &Path, stores: &Staged, expected_digest: [u8; 32]) -> Result<Header> {
    let file = File::open(archive)?;
    let meta = file.metadata()?;
    ensure!(meta.is_file(), "snapshot must be a regular file");
    let mut reader = DigestReader {
        inner: BufReader::new(file),
        digest: Sha256::new(),
    };
    let mut magic = [0; 8];
    reader.read_exact(&mut magic)?;
    ensure!(&magic == MAGIC, "unrecognized snapshot format");
    let size = read_size(&mut reader)?;
    ensure!(size <= MAX_HEADER as u64, "snapshot header exceeds limit");
    let mut header = vec![0; usize::try_from(size)?];
    reader.read_exact(&mut header)?;
    for path in [
        stores.chain.path().join(DB),
        stores.application.path().join(LMDB),
    ] {
        let size = read_size(&mut reader)?;
        ensure!(
            size > 0 && size <= meta.len(),
            "invalid snapshot file length"
        );
        let mut file = File::create_new(path)?;
        ensure!(
            io::copy(&mut reader.by_ref().take(size), &mut file)? == size,
            "truncated snapshot file"
        );
        file.sync_all()?;
    }
    ensure!(reader.read(&mut [0])? == 0, "snapshot has trailing bytes");
    let actual_digest: [u8; 32] = reader.digest.finalize().into();
    ensure!(
        actual_digest == expected_digest,
        "snapshot SHA-256 disagrees with the trusted digest"
    );
    Ok(postcard::from_bytes(&header)?)
}

fn read_size(reader: &mut impl Read) -> Result<u64> {
    let mut bytes = [0; 8];
    reader.read_exact(&mut bytes)?;
    Ok(u64::from_be_bytes(bytes))
}

struct DigestReader<R> {
    inner: R,
    digest: Sha256,
}

impl<R: Read> Read for DigestReader<R> {
    fn read(&mut self, data: &mut [u8]) -> io::Result<usize> {
        let size = self.inner.read(data)?;
        self.digest.update(&data[..size]);
        Ok(size)
    }
}

fn verify_destination(staged: &Path, target: &Path) -> Result<()> {
    let metadata = match fs::symlink_metadata(target) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error.into()),
    };
    ensure!(
        metadata.is_file(),
        "snapshot target is not a regular file: {}",
        target.display()
    );
    ensure!(
        !target.ends_with(LMDB) || metadata.nlink() == 1,
        "snapshot requires a private LMDB copy: {}",
        target.display()
    );
    let fingerprint = |path| -> Result<_> {
        let mut reader = DigestReader {
            inner: File::open(path)?,
            digest: Sha256::new(),
        };
        let size = io::copy(&mut reader, &mut io::sink())?;
        Ok((size, reader.digest.finalize()))
    };
    ensure!(
        fingerprint(staged)? == fingerprint(target)?,
        "refusing to overwrite snapshot target {}",
        target.display()
    );
    Ok(())
}

fn install(staged: &Path, target: &Path) -> Result<()> {
    // Staging is on the destination filesystem. A hard link would leave a
    // second name for the LMDB if interrupted before staging cleanup.
    match renameat_with(CWD, staged, CWD, target, RenameFlags::NOREPLACE) {
        Ok(()) => (),
        Err(Errno::EXIST) => verify_destination(staged, target)?,
        Err(error) => return Err(error.into()),
    }
    File::open(output_directory(target))?.sync_all()?;
    Ok(())
}

#[cfg(test)]
mod tests {

    use super::*;
    use malachitebft_core_types::{Context as _, NilOrVal, Round};
    use malachitebft_signing::Signer;

    use crate::consensus::{Address, Height, PrivateKey, Validator, ValidatorSet, XianSigner};

    async fn certify(block: &BlockValue, signers: &[XianSigner]) -> ExtendedCertificate {
        let height = Height(block.height);
        let id = block.id();
        let mut votes = Vec::new();
        for signer in signers {
            let address = Address::from_public_key(signer.public_key());
            let vote = XianContext.new_precommit(height, Round::ZERO, NilOrVal::Val(id), address);
            votes.push(signer.sign_vote(vote).await.unwrap().unwrap());
        }
        ExtendedCertificate::from_votes(height, Round::ZERO, id, votes)
    }

    #[tokio::test]
    async fn snapshot_accepts_late_precommits_but_requires_both_head_quorums() {
        let domain = [8; 32];
        let signers = [1, 2, 3, 4].map(|n| XianSigner::new(domain, PrivateKey::from([n; 32])));
        let validators = ValidatorSet::new(
            signers
                .iter()
                .map(|s| Validator::new(s.public_key().clone(), 1))
                .collect(),
        )
        .unwrap();
        let block = BlockValue {
            height: 1,
            time_nanos: 20,
            proposer: validators.validators()[0].address,
            previous_app_hash: vec![0; 32],
            txs: vec![],
            previous_commit: None,
            evidence: vec![],
        };
        let decided = certify(&block, &signers[..3]).await;
        let finalized = certify(&block, &signers).await;
        let head = || Decision {
            height: block.height,
            time_nanos: block.time_nanos,
            hash: block.id().0,
            previous_hash: None,
            value: block.encode().unwrap(),
            certificate: XianCodec.encode(&decided).unwrap(),
            validators: validators.clone(),
            upcoming_validators: validators.clone(),
            response: vec![],
            app_hash: vec![9; 32],
        };
        let mut state = ChainState {
            domain,
            height: block.height,
            time_nanos: block.time_nanos,
            hash: Some(block.id().0),
            app_hash: head().app_hash,
            earliest: None,
            last_validators: Some(validators.clone()),
            certificate: XianCodec.encode(&finalized).unwrap(),
            current_validators: validators.clone(),
            next_validators: validators.clone(),
        };
        let next = BlockValue {
            height: 2,
            time_nanos: 21,
            proposer: validators.validators()[1].address,
            previous_app_hash: state.app_hash.clone(),
            previous_commit: Some(
                XianCodec
                    .encode(&decided.trim_vote_extensions())
                    .unwrap()
                    .to_vec(),
            ),
            txs: vec![],
            evidence: vec![],
        };
        let successor = CertifiedValue {
            value: next.encode().unwrap(),
            certificate: XianCodec.encode(&certify(&next, &signers).await).unwrap(),
        };
        verify_proof(&state, head(), &successor).await.unwrap();

        let insufficient = XianCodec
            .encode(&certify(&block, &signers[..2]).await)
            .unwrap();
        let mut invalid = head();
        invalid.certificate = insufficient.clone();
        assert!(verify_proof(&state, invalid, &successor).await.is_err());
        state.certificate = insufficient;
        assert!(verify_proof(&state, head(), &successor).await.is_err());
        state.certificate = successor.certificate.clone();
        assert!(verify_proof(&state, head(), &successor).await.is_err());
    }

    #[tokio::test]
    async fn snapshot_operations_require_matching_application_genesis() {
        let root = TempDir::new().unwrap();
        let mut genesis = crate::config::test_genesis_document();
        fs::write(root.path().join("genesis.json"), genesis.to_string()).unwrap();
        crate::config::generate_seed(&root.path().join("network.key"), None).unwrap();
        let app_home = root.path().join("app");
        fs::create_dir_all(app_home.join("config")).unwrap();
        genesis["chain_id"] = json!("other-chain");
        fs::write(app_home.join("config/genesis.json"), genesis.to_string()).unwrap();
        let config = root.path().join("node.json");
        fs::write(
            &config,
            json!({
                "genesis_path": "genesis.json", "data_dir": "data",
                "network_key": "network.key", "abci_addr": "abci.sock",
                "rpc_addr": "127.0.0.1:26657", "mempool_addr": "127.0.0.1:26658",
                "p2p_addr": "/ip4/127.0.0.1/tcp/26656",
            })
            .to_string(),
        )
        .unwrap();
        let settings = Settings::read(&config).unwrap();
        let archive = root.path().join("archive");
        let error = restore(
            &settings,
            &app_home,
            Path::new("xian-abci"),
            &archive,
            Trust {
                height: 7,
                block_hash: [2; 32],
                app_hash: [3; 32],
                sha256: [4; 32],
            },
        )
        .await
        .unwrap_err();
        assert!(
            error
                .to_string()
                .contains("application and node genesis differ"),
            "{error:#}"
        );
        let error = export(
            &settings,
            &app_home,
            None,
            None,
            Path::new("xian-abci"),
            &archive,
        )
        .await
        .unwrap_err();
        assert!(
            error
                .to_string()
                .contains("application and node genesis differ"),
            "{error:#}"
        );
        assert!(!settings.data_dir.exists());
        assert!(!app_home.join("xian").exists());
        assert!(!archive.exists());
    }

    #[test]
    fn the_report_names_the_protocol_the_snapshot_height_ran_under() {
        use std::os::unix::fs::PermissionsExt;
        let root = TempDir::new().unwrap();
        let inspector = root.path().join("inspector");
        let point = |protocol: &str| {
            format!(
                "#!/bin/sh\necho '{{\"height\":7,\"app_hash\":\"03\",\"block_id\":\"02\",\"time_nanos\":9{protocol}}}'\n"
            )
        };
        let install = |script: String| {
            fs::write(&inspector, script).unwrap();
            fs::set_permissions(&inspector, fs::Permissions::from_mode(0o700)).unwrap();
        };
        install(point(",\"protocol\":2"));
        let inspected = inspect_app(&inspector, root.path()).unwrap();
        assert_eq!(inspected.protocol, 2);
        install(point(""));
        assert!(inspect_app(&inspector, root.path()).is_err());

        let path = root.path().join("genesis.json");
        fs::write(&path, crate::config::test_genesis_document().to_string()).unwrap();
        let genesis = Genesis::read(&path).unwrap();
        let (_, header) = fixture(&root);
        let verified = Verified {
            floor: 3,
            protocol: 2,
        };
        let report = header.report(&genesis, [4; 32], &verified);
        assert_eq!(report["protocol"], 2);
        assert_eq!(report["earliest_height"], 3);
        assert_eq!(report["height"], 7);
    }

    #[test]
    fn an_inspector_that_needs_a_newer_protocol_stops_the_command() {
        use std::os::unix::fs::PermissionsExt;
        let root = TempDir::new().unwrap();
        let inspector = root.path().join("inspector");
        for (code, stops) in [(86, true), (1, false), (85, false)] {
            let script = format!("#!/bin/sh\necho 'install protocol 2' >&2\nexit {code}\n");
            fs::write(&inspector, script).unwrap();
            fs::set_permissions(&inspector, fs::Permissions::from_mode(0o700)).unwrap();
            let error = inspect_app(&inspector, root.path()).err().unwrap();
            assert_eq!(crate::protocol::stop_of(&error).is_some(), stops, "{code}");
            let message = error.to_string();
            assert!(message.contains("Xian rejected snapshot LMDB"), "{message}");
            assert!(message.contains("install protocol 2"), "{message}");
        }
    }

    fn fixture(directory: &TempDir) -> (Staged, Header) {
        let stores = Staged::new(directory.path(), directory.path()).unwrap();
        fs::write(stores.chain.path().join(DB), b"certified chain").unwrap();
        fs::write(stores.application.path().join(LMDB), b"application state").unwrap();
        let header = Header {
            domain: [1; 32],
            height: 7,
            block_id: [2; 32],
            app_hash: [3; 32],
            successor: CertifiedValue {
                value: Bytes::from_static(b"successor"),
                certificate: Bytes::from_static(b"certificate"),
            },
        };
        (stores, header)
    }

    #[test]
    fn archive_rejects_modified_payload_and_trailing_data() {
        let root = TempDir::new().unwrap();
        let archive = root.path().join("archive");
        let (source, header) = fixture(&root);
        let mut bytes = Vec::new();
        let digest = write_archive(&mut bytes, &header, &source).unwrap();
        let target = Staged::new(root.path(), root.path()).unwrap();
        fs::write(&archive, &bytes).unwrap();
        assert_eq!(
            read_archive(&archive, &target, digest).unwrap().app_hash,
            header.app_hash
        );
        assert_eq!(
            fs::read(target.application.path().join(LMDB)).unwrap(),
            b"application state"
        );

        let final_byte = bytes.last_mut().unwrap();
        *final_byte ^= 1;
        fs::write(&archive, &bytes).unwrap();
        let target = Staged::new(root.path(), root.path()).unwrap();
        assert!(
            read_archive(&archive, &target, digest)
                .unwrap_err()
                .to_string()
                .contains("SHA-256")
        );

        bytes.push(0);
        fs::write(&archive, &bytes).unwrap();
        let target = Staged::new(root.path(), root.path()).unwrap();
        assert!(
            read_archive(&archive, &target, digest)
                .unwrap_err()
                .to_string()
                .contains("trailing")
        );
    }

    #[test]
    fn interrupted_publication_keeps_application_unavailable_until_retry() {
        let root = TempDir::new().unwrap();
        let dir = root.path();
        let staged = || {
            let stores = Staged::new(dir, dir).unwrap();
            fs::write(stores.application.path().join(LMDB), b"state").unwrap();
            fs::write(stores.chain.path().join(RECOVERY_PROOF), b"proof").unwrap();
            stores
        };
        let first = staged();
        // Simulate an I/O failure installing the chain after preflight.
        assert!(first.publish(dir, dir).is_err());
        assert!(!dir.join(LMDB).exists());
        assert_eq!(fs::read(dir.join(RECOVERY_PROOF)).unwrap(), b"proof");

        let retry = staged();
        fs::write(retry.chain.path().join(DB), b"chain").unwrap();
        retry.publish(dir, dir).unwrap();
        assert_eq!(fs::read(dir.join(DB)).unwrap(), b"chain");
        assert_eq!(fs::read(dir.join(LMDB)).unwrap(), b"state");
    }

    #[test]
    fn installer_can_resume_without_replacing_existing_data() {
        let root = TempDir::new().unwrap();
        let source = root.path().join("source");
        let target = root.path().join(LMDB);
        fs::write(&source, b"certified state").unwrap();
        install(&source, &target).unwrap();
        // A crash leaves the staging directory behind. The native application
        // must already have a private copy before any cleanup runs.
        let installed = target.metadata().unwrap();
        assert_eq!(installed.nlink(), 1);
        let retry = root.path().join("retry");
        fs::write(&retry, b"certified state").unwrap();
        install(&retry, &target).unwrap();
        assert_eq!(target.metadata().unwrap().ino(), installed.ino());
        let alternate = root.path().join("other-archive");
        fs::write(&alternate, b"other state").unwrap();
        assert!(
            install(&alternate, &target)
                .unwrap_err()
                .to_string()
                .contains("refusing")
        );
        assert_eq!(fs::read(&target).unwrap(), b"certified state");
    }

    #[test]
    fn installer_rejects_an_existing_shared_lmdb_even_when_bytes_match() {
        let root = TempDir::new().unwrap();
        let dir = root.path();
        let target = dir.join(LMDB);
        let stores = Staged::new(dir, dir).unwrap();
        let retry = stores.application.path().join(LMDB);
        fs::write(&target, b"certified state").unwrap();
        fs::hard_link(&target, dir.join("other-copy")).unwrap();
        fs::write(&retry, b"certified state").unwrap();
        fs::write(stores.chain.path().join(RECOVERY_PROOF), b"proof").unwrap();
        fs::write(stores.chain.path().join(DB), b"chain").unwrap();
        assert!(stores.publish(dir, dir).is_err());
        assert!(!dir.join(RECOVERY_PROOF).exists());
        assert!(!dir.join(DB).exists());
        assert!(install(&retry, &target).is_err());
    }
}
