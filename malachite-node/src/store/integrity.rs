//! A stored block row reaches RPC clients, peers and checkpoints only while it
//! still binds itself to its certified hash and to its own checksum. Disk
//! corruption must surface as an error, never as another block.

use std::fmt;
use std::sync::atomic::{AtomicU64, Ordering};

use anyhow::{Context, Result, ensure};
use bytes::Bytes;
use malachitebft_app_channel::app::types::codec::Codec;
use sha2::{Digest, Sha256};

use super::{Decision, IndexedTransaction, tx_hash};
use crate::chain::{Certificate, ExtendedCertificate};
use crate::consensus::{BlockId, BlockValue, XianCodec};

/// A block row is the SHA-256 of its encoded decision, then that encoding.
/// The checksum covers what no certificate does: the application hash,
/// execution results and validator sets.
pub(super) const CHECKSUM_BYTES: usize = 32;

/// The row length for `decision`.
pub(super) fn row_size(decision: &Decision) -> Result<usize> {
    Ok(CHECKSUM_BYTES + postcard::experimental::serialized_size(decision)?)
}

/// Writes `decision` as a row into `row`, which has its `row_size`.
pub(super) fn seal(decision: &Decision, row: &mut [u8]) -> Result<()> {
    let (checksum, body) = row.split_at_mut(CHECKSUM_BYTES);
    let encoded = postcard::to_slice(decision, body)?.len();
    ensure!(encoded == body.len(), "block row size changed");
    checksum.copy_from_slice(&Sha256::digest(body));
    Ok(())
}

#[cfg(test)]
pub(crate) fn sealed(decision: &Decision) -> Vec<u8> {
    let mut row = vec![0; row_size(decision).unwrap()];
    seal(decision, &mut row).unwrap();
    row
}

/// A stored block row that failed its integrity check.
#[derive(Debug)]
pub struct IntegrityFailure(u64);

impl fmt::Display for IntegrityFailure {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            formatter,
            "stored block {} failed its integrity check",
            self.0
        )
    }
}

impl std::error::Error for IntegrityFailure {}

/// The block row stored at `height`, refused (and logged) unless it matches
/// its checksum and binds itself. Reads only: two hashes linear in the row.
pub(super) fn decode_decision(row: &[u8], height: u64) -> Result<Decision> {
    decode_row(row, height).map(|(decision, _)| decision)
}

/// The transaction index lives outside the sealed row. Verify its position
/// against the transaction bytes already decoded during the integrity check.
pub(super) fn decode_transaction(
    row: &[u8],
    height: u64,
    index: usize,
    hash: &[u8; 32],
) -> Result<IndexedTransaction> {
    let (decision, transactions) = decode_row(row, height)?;
    let bytes = transactions
        .into_iter()
        .nth(index)
        .filter(|bytes| tx_hash(bytes) == *hash)
        .context("transaction index is inconsistent with block")
        .map_err(|error| integrity_failure(height, error))?;
    Ok(IndexedTransaction {
        decision,
        index,
        bytes,
    })
}

fn decode_row(row: &[u8], height: u64) -> Result<(Decision, Vec<Vec<u8>>)> {
    unsealed(row)
        .and_then(|body| postcard::from_bytes(body).context("undecodable block row"))
        .and_then(|decision| verified(decision, height))
        .map_err(|error| integrity_failure(height, error))
}

fn integrity_failure(height: u64, error: anyhow::Error) -> anyhow::Error {
    tracing::error!(
        height,
        error = format!("{error:#}"),
        "stored block failed its integrity check; refusing to serve it"
    );
    error.context(IntegrityFailure(height))
}

fn unsealed(row: &[u8]) -> Result<&[u8]> {
    let (checksum, body) = row
        .split_at_checked(CHECKSUM_BYTES)
        .context("block row is shorter than its checksum")?;
    ensure!(
        Sha256::digest(body).as_slice() == checksum,
        "block row does not match its checksum"
    );
    Ok(body)
}

/// A node component that reads stored block rows while the node runs.
#[derive(Clone, Copy)]
pub enum Reader {
    Rpc,
    Sync,
    Prune,
    Evidence,
}

const READERS: [Reader; 4] = [Reader::Rpc, Reader::Sync, Reader::Prune, Reader::Evidence];
static FAILURES: [AtomicU64; READERS.len()] = [const { AtomicU64::new(0) }; READERS.len()];

impl Reader {
    fn label(self) -> &'static str {
        match self {
            Self::Rpc => "rpc",
            Self::Sync => "sync",
            Self::Prune => "prune",
            Self::Evidence => "evidence",
        }
    }

    /// Passes `result` through, counting it if a row failed its integrity check.
    pub fn observe<T>(self, result: Result<T>) -> Result<T> {
        if let Err(error) = &result
            && error.downcast_ref::<IntegrityFailure>().is_some()
        {
            FAILURES[self as usize].fetch_add(1, Ordering::Relaxed);
        }
        result
    }

    #[cfg(test)]
    pub(crate) fn failures(self) -> u64 {
        FAILURES[self as usize].load(Ordering::Relaxed)
    }
}

/// The integrity failure counter as an OpenMetrics family.
pub fn integrity_metrics() -> String {
    let name = "xian_store_integrity_failures";
    let mut output = format!(
        "# HELP {name} Stored block rows refused by their integrity check, by reader.\n\
         # TYPE {name} counter\n"
    );
    for reader in READERS {
        let count = FAILURES[reader as usize].load(Ordering::Relaxed);
        output += &format!("{name}_total{{reader=\"{}\"}} {count}\n", reader.label());
    }
    output
}

/// Covers the row's height, time, hash, parent hash, value and certificate
/// against the certified block; the checksum covers the rest.
fn verified(decision: Decision, height: u64) -> Result<(Decision, Vec<Vec<u8>>)> {
    let id = BlockId::from_block_bytes(&decision.value);
    ensure!(decision.height == height, "row height differs from its key");
    ensure!(decision.hash == id.0, "block hash does not match its value");
    let decided: ExtendedCertificate = XianCodec.decode(decision.certificate.clone())?;
    ensure!(
        decided.height.0 == height && decided.value_id == id,
        "certificate does not decide the stored block"
    );
    let value = BlockValue::decode(&decision.value)?;
    ensure!(
        value.height == height && value.time_nanos == decision.time_nanos,
        "block header does not match its value"
    );
    let parent = value
        .previous_commit
        .map(|commit| XianCodec.decode(Bytes::from(commit)))
        .transpose()?
        .map(|commit: Certificate| (commit.height.0.checked_add(1), commit.value_id.0));
    ensure!(
        parent == decision.previous_hash.map(|hash| (Some(height), hash)),
        "parent hash does not match the block's parent commit"
    );
    Ok((decision, value.txs))
}

/// A block that binds itself as a decided one does: its value hashes to its
/// id, an (unsigned) certificate decides that id, and the value carries the
/// parent's commit.
#[cfg(test)]
pub(crate) fn decided(
    height: u64,
    time_nanos: u64,
    parent: Option<[u8; 32]>,
    txs: Vec<Vec<u8>>,
    validators: crate::consensus::ValidatorSet,
) -> Decision {
    use crate::consensus::{Address, Height};
    use malachitebft_core_types::Round;

    let certificate = |height, hash| ExtendedCertificate {
        height: Height(height),
        round: Round::ZERO,
        value_id: BlockId(hash),
        commit_signatures: vec![],
    };
    let parent_commit = parent.map(|hash| {
        let commit = certificate(height - 1, hash).trim_vote_extensions();
        XianCodec.encode(&commit).unwrap().to_vec()
    });
    let value = BlockValue {
        height,
        time_nanos,
        proposer: Address([1; 20]),
        previous_app_hash: vec![0; 32],
        txs,
        previous_commit: parent_commit,
        evidence: vec![],
    }
    .encode()
    .unwrap();
    let hash = BlockId::from_block_bytes(&value).0;
    Decision {
        height,
        time_nanos,
        hash,
        previous_hash: parent,
        value,
        certificate: XianCodec.encode(&certificate(height, hash)).unwrap(),
        validators: validators.clone(),
        upcoming_validators: validators,
        response: vec![5; 10],
        app_hash: vec![8; 32],
    }
}
