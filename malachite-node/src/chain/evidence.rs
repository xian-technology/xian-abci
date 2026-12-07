use anyhow::{Context, Result, ensure};
use malachitebft_core_types::ValidatorSet as _;

use super::BlockCommit;
use crate::abci::wire;
use crate::config::timestamp;
use crate::consensus::{DuplicateVoteEvidence, MAX_BLOCK_EVIDENCE, ValidatorSet};

impl BlockCommit<'_> {
    pub(super) async fn verify_evidence(
        &self,
        proofs: &[DuplicateVoteEvidence],
    ) -> Result<Vec<wire::Misbehavior>> {
        ensure!(proofs.len() <= MAX_BLOCK_EVIDENCE, "too much vote evidence");
        let mut budget = self.genesis.evidence_bytes;
        let mut last_key = None;
        let mut historical: Option<(u64, u64, ValidatorSet)> = None;
        let mut misbehavior = Vec::with_capacity(proofs.len());
        for proof in proofs {
            let height = proof.height.0;
            let key = (height, proof.signer);
            ensure!(
                last_key.is_none_or(|last| last < key),
                "vote evidence is out of order or repeated"
            );
            last_key = Some(key);
            ensure!(
                height > 0 && height <= self.state.height,
                "evidence height is outside committed history"
            );
            budget = budget
                .checked_sub(proof.size()?)
                .context("vote evidence exceeds block byte budget")?;
            if historical
                .as_ref()
                .is_none_or(|(cached_height, _, _)| *cached_height != height)
            {
                historical = self
                    .store
                    .evidence_context(height)?
                    .map(|(time_nanos, validators)| (height, time_nanos, validators));
            }
            let (_, time_nanos, validators) = historical
                .as_ref()
                .context("historical validator set is missing")?;
            let validator = validators
                .get_by_address(&proof.signer)
                .context("evidence signer is not in the historical validator set")?;
            proof.verify(self.verifier, validator).await?;
            misbehavior.push(wire::Misbehavior {
                r#type: wire::MisbehaviorType::DuplicateVote as i32,
                validator: Some(wire::Validator {
                    address: validator.address.0.to_vec(),
                    power: validator.power.try_into()?,
                }),
                height: height.try_into()?,
                time: Some(timestamp(*time_nanos)),
                total_voting_power: validators.total_voting_power().try_into()?,
            });
        }
        Ok(misbehavior)
    }
}
