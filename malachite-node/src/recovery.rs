use std::fs::File;
use std::io::{self, BufReader, BufWriter, Read, Seek, Write};
use std::path::Path;

use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::abci::Application;
use crate::chain::{BlockCommit, recover};
use crate::config::{Genesis, Settings, output_directory};
use crate::consensus::XianVerifier;
use crate::store::{ChainState, Decision, Store, StoreIdentity};

const MAGIC: &[u8; 8] = b"XIANCPT1";
const MAX_HEADER: usize = 256;
// Include the full finalization response plus the block, rosters and certificates.
const MAX_RECORD: usize = crate::abci::MAX_FINALIZE_RESPONSE + 16 * 1024 * 1024;

#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
struct Checkpoint {
    domain: [u8; 32],
    height: u64,
    block_hash: [u8; 32],
    app_hash: [u8; 32],
}

impl Checkpoint {
    fn from_state(state: &ChainState) -> Result<Self> {
        Ok(Self {
            domain: state.domain,
            height: state.height,
            block_hash: state
                .hash
                .context("checkpoint requires a committed block")?,
            app_hash: state.app_hash.as_slice().try_into()?,
        })
    }

    fn report(&self, genesis: &Genesis, digest: [u8; 32]) -> Value {
        json!({
            "schema_version": 1,
            "chain_id": genesis.chain_id,
            "genesis_domain": hex::encode(self.domain),
            "height": self.height,
            "block_hash": hex::encode(self.block_hash),
            "app_hash": hex::encode(self.app_hash),
            "sha256": hex::encode(digest),
        })
    }
}

pub struct Trust {
    pub height: u64,
    pub block_hash: [u8; 32],
    pub app_hash: [u8; 32],
    pub sha256: [u8; 32],
}

pub fn export(settings: &Settings, output: &Path) -> Result<Value> {
    let genesis = Genesis::read(&settings.genesis_path)?;
    let store = Store::open_existing(&settings.data_dir)
        .context("checkpoint export requires a stopped native node")?;
    ensure!(
        store.history_floor()? == 1,
        "checkpoint replay export requires complete history"
    );
    ensure!(
        store.pending()?.is_none(),
        "complete the pending application decision before exporting"
    );
    let state = store
        .state()?
        .context("checkpoint requires an initialized chain")?;
    let checkpoint = Checkpoint::from_state(&state)?;
    ensure!(
        state.domain == genesis.domain,
        "configuration genesis differs from checkpoint source"
    );

    let mut temporary = tempfile::NamedTempFile::new_in(output_directory(output))?;
    let digest = write_history(BufWriter::new(temporary.as_file_mut()), &store, &checkpoint)?;
    temporary.as_file_mut().sync_all()?;
    temporary.persist_noclobber(output)?;
    File::open(output_directory(output))?.sync_all()?;
    Ok(checkpoint.report(&genesis, digest))
}

fn write_history(output: impl Write, store: &Store, checkpoint: &Checkpoint) -> Result<[u8; 32]> {
    let mut output = DigestWriter::new(output);
    output.write_all(MAGIC)?;
    write_frame(&mut output, checkpoint, MAX_HEADER)?;
    for height in 1..=checkpoint.height {
        let decision = store
            .block(height)?
            .with_context(|| format!("missing committed block {height}"))?;
        write_frame(&mut output, &decision, MAX_RECORD)?;
    }
    output.flush()?;
    Ok(output.finish())
}

pub(crate) struct DigestWriter<W> {
    inner: W,
    digest: Sha256,
}

impl<W> DigestWriter<W> {
    pub(crate) fn new(inner: W) -> Self {
        Self {
            inner,
            digest: Sha256::new(),
        }
    }

    pub(crate) fn finish(self) -> [u8; 32] {
        self.digest.finalize().into()
    }
}

impl<W: Write> Write for DigestWriter<W> {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        let written = self.inner.write(data)?;
        self.digest.update(&data[..written]);
        Ok(written)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.inner.flush()
    }
}

pub async fn restore(settings: &Settings, archive: &Path, trust: Trust) -> Result<Value> {
    ensure!(
        !settings.has_validator(),
        "checkpoint restore requires a replica configuration without a validator key"
    );
    let genesis = Genesis::read(&settings.genesis_path)?;
    let keys = settings.keys(genesis.validators.suite())?;
    let mut history = authenticate(archive, &trust)?;
    let checkpoint = read_header(&mut history)?;
    let expected = Checkpoint {
        domain: genesis.domain,
        height: trust.height,
        block_hash: trust.block_hash,
        app_hash: trust.app_hash,
    };
    ensure!(
        trust.height > 0 && checkpoint == expected,
        "archive checkpoint differs from the trusted chain point"
    );
    check_history(&mut history, &checkpoint)?;
    history.rewind()?;
    read_header(&mut history)?;

    let store = Store::open(&settings.data_dir)?;
    let peer = keys.network.public().to_peer_id();
    ensure!(
        !store.bind_identity(
            &peer.to_bytes(),
            StoreIdentity::Replica,
            &settings.data_dir.join("consensus.wal")
        )?,
        "import into a new replica home before starting consensus"
    );
    let verifier = XianVerifier::new(genesis.domain);
    let mut app = Application::connect(&settings.abci_addr).await?;
    let state = recover(&mut app, &store, &genesis, &verifier).await?;
    let restored = import_history(
        &mut history,
        &checkpoint,
        &store,
        &genesis,
        &verifier,
        &mut app,
        state,
    )
    .await?;
    ensure!(
        Checkpoint::from_state(&restored)? == checkpoint,
        "restored application checkpoint differs from the trusted chain point"
    );
    Ok(checkpoint.report(&genesis, trust.sha256))
}

async fn import_history(
    history: &mut impl Read,
    checkpoint: &Checkpoint,
    store: &Store,
    genesis: &Genesis,
    verifier: &XianVerifier,
    app: &mut Application,
    mut state: ChainState,
) -> Result<ChainState> {
    ensure!(
        state.height <= checkpoint.height,
        "refusing to restore behind the local application head"
    );
    for height in 1..=checkpoint.height {
        let decision: Decision = read_frame(history, MAX_RECORD)?;
        if height <= state.height {
            let existing = store
                .block(height)?
                .context("local history is missing a checkpoint block")?;
            ensure!(
                existing == decision,
                "local history differs from the checkpoint at height {height}"
            );
            continue;
        }
        let mut commit = BlockCommit::new(store, &state, verifier, genesis);
        state = commit
            .replay_checkpoint(app, &decision)
            .await
            .with_context(|| format!("replaying checkpoint block {height}"))?;
    }
    Ok(state)
}

fn authenticate(archive: &Path, trust: &Trust) -> Result<BufReader<File>> {
    let mut archive = File::open(archive)?;
    ensure!(
        archive.metadata()?.is_file(),
        "checkpoint archive must be a regular file"
    );
    // Use a private copy so changes to the archive after verification cannot affect replay.
    let mut verified = tempfile::tempfile()?;
    let digest = copy_and_hash(&mut archive, &mut verified)?;
    ensure!(
        digest == trust.sha256,
        "checkpoint archive SHA-256 disagrees with the trusted digest"
    );
    verified.rewind()?;
    Ok(BufReader::new(verified))
}

fn copy_and_hash(input: &mut impl Read, output: &mut impl Write) -> Result<[u8; 32]> {
    let mut hash = Sha256::new();
    let mut buffer = vec![0; 128 * 1024];
    loop {
        let available = input.read(&mut buffer)?;
        if available == 0 {
            return Ok(hash.finalize().into());
        }
        hash.update(&buffer[..available]);
        output.write_all(&buffer[..available])?;
    }
}

fn read_header(input: &mut impl Read) -> Result<Checkpoint> {
    let mut magic = [0; 8];
    input.read_exact(&mut magic)?;
    ensure!(&magic == MAGIC, "unrecognized checkpoint archive format");
    read_frame(input, MAX_HEADER)
}

fn check_history(input: &mut impl Read, checkpoint: &Checkpoint) -> Result<()> {
    let mut prior = None;
    let mut app_hash = Vec::new();
    for height in 1..=checkpoint.height {
        let entry: Decision = read_frame(input, MAX_RECORD)?;
        ensure!(
            entry.height == height && entry.previous_hash == prior,
            "archive has a missing or misordered block at height {height}"
        );
        prior = Some(entry.hash);
        app_hash = entry.app_hash;
    }
    ensure!(
        input.read(&mut [0])? == 0,
        "checkpoint archive has trailing bytes"
    );
    ensure!(
        prior == Some(checkpoint.block_hash) && app_hash == checkpoint.app_hash,
        "archive history does not end at its declared checkpoint"
    );
    Ok(())
}

fn write_frame(output: &mut impl Write, value: &impl Serialize, max: usize) -> Result<()> {
    let encoded = postcard::to_allocvec(value)?;
    ensure!(
        !encoded.is_empty() && encoded.len() <= max,
        "invalid checkpoint frame length"
    );
    output.write_all(&u32::try_from(encoded.len())?.to_be_bytes())?;
    output.write_all(&encoded)?;
    Ok(())
}

fn read_frame<T: serde::de::DeserializeOwned>(input: &mut impl Read, max: usize) -> Result<T> {
    let mut length = [0; 4];
    input.read_exact(&mut length)?;
    let length = usize::try_from(u32::from_be_bytes(length))?;
    ensure!(
        length > 0 && length <= max,
        "invalid checkpoint frame length"
    );
    // A length prefix alone must not allocate a multi-gigabyte buffer.
    let mut buffer = Vec::new();
    input.take(length as u64).read_to_end(&mut buffer)?;
    ensure!(buffer.len() == length, "truncated checkpoint frame");
    let (value, remainder) = postcard::take_from_bytes(&buffer)?;
    ensure!(remainder.is_empty(), "checkpoint frame has trailing bytes");
    Ok(value)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[derive(Default)]
    struct ShortWriter(Vec<u8>);

    impl Write for ShortWriter {
        fn write(&mut self, data: &[u8]) -> io::Result<usize> {
            self.0.write(&data[..data.len().min(7)])
        }

        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn checkpoint_accepts_large_receipt_lengths_but_requires_the_full_record() {
        let length = crate::abci::MAX_FINALIZE_RESPONSE + crate::config::MAX_BLOCK_BYTES;
        let mut frame = u32::try_from(length).unwrap().to_be_bytes().to_vec();
        frame.extend_from_slice(b"partial body");
        let mut reader = frame.as_slice();
        let err = read_frame::<Checkpoint>(&mut reader, MAX_RECORD).unwrap_err();
        assert!(reader.is_empty(), "expected a valid length, got {err}");

        let oversized = u32::try_from(MAX_RECORD + 1).unwrap().to_be_bytes();
        let err = read_frame::<Checkpoint>(&mut oversized.as_slice(), MAX_RECORD).unwrap_err();
        assert!(err.to_string().contains("invalid checkpoint frame length"));
    }

    #[test]
    fn archive_digest_matches_existing_wire_format_through_short_writes() {
        let directory = tempfile::tempdir().unwrap();
        let store = Store::open(directory.path()).unwrap();
        let checkpoint = Checkpoint {
            domain: [1; 32],
            height: 0,
            block_hash: [2; 32],
            app_hash: [3; 32],
        };
        let mut reference = MAGIC.to_vec();
        write_frame(&mut reference, &checkpoint, MAX_HEADER).unwrap();

        let mut output = ShortWriter::default();
        let digest: [u8; 32] = write_history(&mut output, &store, &checkpoint).unwrap();

        assert_eq!(output.0, reference);
        assert_eq!(digest, <[u8; 32]>::from(Sha256::digest(&reference)));
        assert_eq!(read_header(&mut output.0.as_slice()).unwrap(), checkpoint);
    }
}
