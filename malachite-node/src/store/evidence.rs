use anyhow::Result;
use redb::{ReadableTable, ReadableTableMetadata, TableDefinition, WriteTransaction};

use super::Store;
use crate::consensus::{DuplicateVoteEvidence, MAX_BLOCK_EVIDENCE};

pub(super) const EVIDENCE: TableDefinition<(u64, &[u8; 20]), &[u8]> =
    TableDefinition::new("observed_vote_equivocations");
const MAX_PENDING_EVIDENCE: u64 = 512;

impl Store {
    pub fn record_evidence(&self, proofs: &[DuplicateVoteEvidence]) -> Result<()> {
        if proofs.is_empty() {
            return Ok(());
        }
        let write = self.0.begin_write()?;
        {
            let mut evidence = write.open_table(EVIDENCE)?;
            for proof in proofs {
                let key = (proof.height.0, &proof.signer.0);
                if evidence.get(key)?.is_none() {
                    evidence.insert(key, postcard::to_allocvec(proof)?.as_slice())?;
                }
            }
            let overflow = evidence.len()?.saturating_sub(MAX_PENDING_EVIDENCE);
            for _ in 0..overflow {
                evidence.pop_first()?;
            }
        }
        write.commit()?;
        Ok(())
    }

    pub fn pending_evidence(&self, mut remaining: usize) -> Result<Vec<DuplicateVoteEvidence>> {
        if remaining == 0 {
            return Ok(Vec::new());
        }
        let read = self.0.begin_read()?;
        let evidence = read.open_table(EVIDENCE)?;
        let mut proofs = Vec::new();
        for row in evidence.iter()? {
            let (_, entry) = row?;
            let size = entry.value().len();
            if size <= remaining {
                proofs.push(postcard::from_bytes(entry.value())?);
                remaining -= size;
                if proofs.len() == MAX_BLOCK_EVIDENCE {
                    break;
                }
            }
        }
        Ok(proofs)
    }
}

pub(super) fn remove_included(
    write: &WriteTransaction,
    proofs: &[DuplicateVoteEvidence],
) -> Result<()> {
    if !proofs.is_empty() {
        let mut evidence = write.open_table(EVIDENCE)?;
        for proof in proofs {
            evidence.remove((proof.height.0, &proof.signer.0))?;
        }
    }
    Ok(())
}
