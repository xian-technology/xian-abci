//! A stored block row reaches RPC clients, peers and checkpoints only while it
//! still binds itself to its certified hash. Disk corruption must surface as
//! an error, never as another block.

use anyhow::{Context, Result, ensure};
use bytes::Bytes;
use malachitebft_app_channel::app::types::codec::Codec;

use super::Decision;
use crate::chain::{Certificate, ExtendedCertificate};
use crate::consensus::{BlockId, BlockValue, XianCodec};

/// The block row stored at `height`, refused (and logged) unless it binds
/// itself. Reads only: hashing the value is linear in the row size.
pub(super) fn decode_decision(row: &[u8], height: u64) -> Result<Decision> {
    postcard::from_bytes(row)
        .context("undecodable block row")
        .and_then(|decision| verified(decision, height))
        .map_err(|error| {
            tracing::error!(
                height,
                error = format!("{error:#}"),
                "stored block failed its integrity check; refusing to serve it"
            );
            error.context(format!("stored block {height} failed its integrity check"))
        })
}

/// Covers the row's height, time, hash, parent hash, value and certificate.
/// Its application hash, execution results and validator sets carry no
/// stored digest of their own.
fn verified(decision: Decision, height: u64) -> Result<Decision> {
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
    Ok(decision)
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
