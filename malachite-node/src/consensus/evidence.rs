use std::fmt;

use anyhow::{Context, Result, ensure};
use bytes::Bytes;
use malachitebft_app_channel::app::types::{MisbehaviorEvidence, SignedConsensusMsg, codec::Codec};
use malachitebft_core_types::{SignedVote, Vote as _};
use malachitebft_signing::Verifier;
use serde::de::{Error as _, SeqAccess, Visitor};
use serde::{Deserialize, Deserializer, Serialize};

use super::{Address, Height, Validator, XianCodec, XianContext, XianVerifier};

pub const MAX_BLOCK_EVIDENCE: usize = 16;
const MAX_SIGNED_VOTE_BYTES: usize = 4096;

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct DuplicateVoteEvidence {
    pub height: Height,
    pub signer: Address,
    left: Bytes,
    right: Bytes,
}

impl DuplicateVoteEvidence {
    pub fn from_observations(evidence: &MisbehaviorEvidence<XianContext>) -> Result<Vec<Self>> {
        let mut proofs = Vec::new();
        for (_, pairs) in evidence.votes.iter() {
            for (left, right) in pairs {
                if let Some(proof) = Self::from_votes(left, right)? {
                    proofs.push(proof);
                    break;
                }
            }
        }
        Ok(proofs)
    }

    pub fn from_votes(
        left: &SignedVote<XianContext>,
        right: &SignedVote<XianContext>,
    ) -> Result<Option<Self>> {
        if !is_conflict(left, right) {
            return Ok(None);
        }
        let height = left.height();
        let signer = *left.validator_address();
        let [left, right] = canonical_pair(left, right)?;
        Ok(Some(Self {
            height,
            signer,
            left,
            right,
        }))
    }

    pub fn signed_votes(&self) -> [&[u8]; 2] {
        [&self.left, &self.right]
    }

    pub fn size(&self) -> Result<usize> {
        postcard::experimental::serialized_size(self).context("could not size vote evidence")
    }

    pub async fn verify(&self, verifier: &XianVerifier, validator: &Validator) -> Result<()> {
        ensure!(
            self.left < self.right,
            "vote evidence is out of canonical order"
        );
        let left = decode_vote(&self.left)?;
        let right = decode_vote(&self.right)?;
        ensure!(
            left.height() == self.height
                && left.validator_address() == &self.signer
                && validator.address == self.signer
                && is_conflict(&left, &right),
            "votes do not prove equivocation"
        );
        for vote in [left, right] {
            ensure!(
                verifier
                    .verify_signed_vote(&vote, &vote.signature, &validator.public_key)
                    .await?
                    .is_valid(),
                "invalid evidence vote signature"
            );
        }
        Ok(())
    }
}

fn is_conflict(left: &SignedVote<XianContext>, right: &SignedVote<XianContext>) -> bool {
    left.height() == right.height()
        && left.round() == right.round()
        && left.validator_address() == right.validator_address()
        && left.vote_type() == right.vote_type()
        && left.value() != right.value()
}

fn canonical_pair(
    left: &SignedVote<XianContext>,
    right: &SignedVote<XianContext>,
) -> Result<[Bytes; 2]> {
    let encode = |vote: &SignedVote<XianContext>| {
        let mut vote = vote.clone();
        let _ = vote.message.take_extension();
        XianCodec.encode(&SignedConsensusMsg::Vote(vote))
    };
    let mut votes = [encode(left)?, encode(right)?];
    votes.sort_unstable();
    Ok(votes)
}

fn decode_vote(bytes: &Bytes) -> Result<SignedVote<XianContext>> {
    ensure!(
        bytes.len() <= MAX_SIGNED_VOTE_BYTES,
        "evidence vote exceeds its wire limit"
    );
    let message: SignedConsensusMsg<XianContext> = XianCodec.decode(bytes.clone())?;
    ensure!(
        XianCodec.encode(&message)? == *bytes,
        "noncanonical evidence vote"
    );
    match message {
        SignedConsensusMsg::Vote(vote) if vote.extension().is_none() => Ok(vote),
        _ => anyhow::bail!("evidence requires a vote without an extension"),
    }
}

pub(super) fn deserialize_proofs<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Vec<DuplicateVoteEvidence>, D::Error> {
    deserializer.deserialize_seq(EvidenceList)
}

struct EvidenceList;

impl<'de> Visitor<'de> for EvidenceList {
    type Value = Vec<DuplicateVoteEvidence>;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            formatter,
            "at most {MAX_BLOCK_EVIDENCE} vote evidence proofs"
        )
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
        let count = seq.size_hint().unwrap_or_default();
        if count > MAX_BLOCK_EVIDENCE {
            return Err(A::Error::custom("too much vote evidence"));
        }
        let mut proofs = Vec::with_capacity(count);
        while let Some(proof) = seq.next_element()? {
            if proofs.len() == MAX_BLOCK_EVIDENCE {
                return Err(A::Error::custom("too much vote evidence"));
            }
            proofs.push(proof);
        }
        Ok(proofs)
    }
}
