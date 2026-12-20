use std::{
    collections::HashMap,
    path::Path,
    sync::{Arc, Mutex},
};

use async_trait::async_trait;
use bytes::Bytes;
use malachitebft_core_types::{
    CertificateError, CommitCertificate, Round, SignedExtension, SignedMessage, SignedProposal,
    SignedVote, ThresholdParams, ValidatorProof, VoteExtensionScope, VoteType,
};
use malachitebft_signing::{
    Error as SigningError, Signer, VerificationResult, Verifier, VerifierExt,
};
use serde::Serialize;

use super::telemetry::{Observer, Progress};
use super::{
    Address, BlockId, Height, PrivateKey, Proposal, ProposalPart, PublicKey, Signature,
    SignatureSuite, ValidatorSet, Vote, XianContext,
};
use crate::signing_fence::{SigningFence, Step};

mod remote;
pub use remote::{SignerHome, SignerStart, signer_init, signer_keygen, signer_serve};

const SIGNING_PREFIX: &[u8] = b"xian-malachite-signing-v2";

fn part_sign_bytes(
    domain: [u8; 32],
    height: Height,
    round: Round,
    valid_round: Round,
    proposer: Address,
    id: BlockId,
) -> Result<Vec<u8>, SigningError> {
    signing_bytes(
        domain,
        Purpose::Part,
        &(height, round, valid_round, proposer, id),
    )
}

#[derive(Clone, Copy)]
enum Purpose {
    Vote = 0,
    Proposal = 1,
    VoteExtension = 2,
    Part = 3,
}

fn signing_bytes<T: Serialize>(
    domain: [u8; 32],
    purpose: Purpose,
    body: &T,
) -> Result<Vec<u8>, SigningError> {
    let encoded = postcard::to_allocvec(body)
        .map_err(|error| SigningError::from_source(error.to_string()))?;
    let mut bytes = Vec::with_capacity(SIGNING_PREFIX.len() + domain.len() + 1 + encoded.len());
    bytes.extend_from_slice(SIGNING_PREFIX);
    bytes.extend_from_slice(&domain);
    bytes.push(purpose as u8);
    bytes.extend_from_slice(&encoded);
    Ok(bytes)
}

fn extension_sign_bytes(
    domain: [u8; 32],
    scope: &VoteExtensionScope<XianContext>,
    extension: &Bytes,
) -> Result<Vec<u8>, SigningError> {
    signing_bytes(
        domain,
        Purpose::VoteExtension,
        &(
            scope.height,
            scope.round,
            scope.value_id,
            scope.validator_address,
            extension,
        ),
    )
}

fn valid_scope(height: Height, round: Round) -> bool {
    height.0 > 0 && round.is_defined()
}

fn valid_proposal_scope(height: Height, round: Round, pol_round: Round) -> bool {
    valid_scope(height, round) && pol_round < round
}

#[derive(Clone)]
pub struct XianSigner {
    domain: [u8; 32],
    key: SigningKey,
    progress: Arc<Progress>,
    public_key: PublicKey,
    address: Address,
}

#[derive(Clone)]
enum SigningKey {
    Local(Arc<PrivateKey>, Option<Arc<SigningFence>>),
    Remote(remote::Client),
}

impl XianSigner {
    #[cfg(test)]
    pub fn new(domain: [u8; 32], key: PrivateKey) -> Self {
        Self::local(domain, key, None)
    }

    pub fn with_fence(domain: [u8; 32], key: PrivateKey, fence: Arc<SigningFence>) -> Self {
        Self::local(domain, key, Some(fence))
    }

    fn local(domain: [u8; 32], key: PrivateKey, fence: Option<Arc<SigningFence>>) -> Self {
        let public_key = key.public_key();
        let address = Address::from_public_key(&public_key);
        Self {
            domain,
            progress: Arc::default(),
            key: SigningKey::Local(Arc::new(key), fence),
            public_key,
            address,
        }
    }

    pub async fn connect_remote(
        socket: &Path,
        domain: [u8; 32],
        public_key: PublicKey,
        peer: Vec<u8>,
        head: u64,
        start: SignerStart,
    ) -> anyhow::Result<Self> {
        let address = Address::from_public_key(&public_key);
        let client = remote::Client::connect(socket, domain, address, peer, head, start).await?;
        Ok(Self {
            domain,
            address,
            public_key,
            progress: Arc::default(),
            key: SigningKey::Remote(client),
        })
    }

    pub fn public_key(&self) -> &PublicKey {
        &self.public_key
    }

    pub(crate) fn observer(&self) -> Observer {
        Observer::new(
            self.address,
            self.progress.clone(),
            self.remote_signer_failure(),
        )
    }

    pub fn remote_signer_failure(&self) -> Option<tokio::sync::watch::Receiver<bool>> {
        match &self.key {
            SigningKey::Remote(client) => Some(client.failure()),
            SigningKey::Local(..) => None,
        }
    }

    pub async fn sign_part(
        &self,
        height: Height,
        round: Round,
        valid_round: Round,
        proposer: Address,
        block: Bytes,
    ) -> Result<ProposalPart, SigningError> {
        self.check_author(proposer, valid_proposal_scope(height, round, valid_round))?;
        let bytes = part_sign_bytes(
            self.domain,
            height,
            round,
            valid_round,
            proposer,
            BlockId::from_block_bytes(&block),
        )?;
        Ok(ProposalPart {
            height,
            round,
            valid_round,
            proposer,
            block,
            signature: self.sign(Step::Part, height, round, bytes).await?,
        })
    }

    fn check_author(&self, address: Address, valid_scope: bool) -> Result<(), SigningError> {
        if address == self.address && valid_scope {
            Ok(())
        } else {
            Err(SigningError::from_source(
                "invalid consensus message scope for this signer",
            ))
        }
    }

    async fn sign(
        &self,
        step: Step,
        height: Height,
        round: Round,
        bytes: Vec<u8>,
    ) -> Result<Signature, SigningError> {
        let result = self.sign_checked(step, height, round, bytes).await;
        self.progress.record(step, height.0, result.is_ok());
        result
    }

    async fn sign_checked(
        &self,
        step: Step,
        height: Height,
        round: Round,
        bytes: Vec<u8>,
    ) -> Result<Signature, SigningError> {
        match &self.key {
            SigningKey::Local(key, fence) => {
                if let Some(fence) = fence {
                    record(fence, step, height, round, &bytes)?;
                }
                key.sign(&bytes)
            }
            SigningKey::Remote(client) => {
                let signature = client.sign(&bytes).await.map_err(signing_error)?;
                self.check_remote_response(&bytes, signature)
            }
        }
    }

    fn check_remote_response(
        &self,
        message: &[u8],
        signature: Signature,
    ) -> Result<Signature, SigningError> {
        if self.public_key.verifies(message, &signature) {
            Ok(signature)
        } else {
            Err(SigningError::from_source(
                "invalid signature from the remote signer",
            ))
        }
    }
}

fn signing_error(error: anyhow::Error) -> SigningError {
    SigningError::from_source(error.to_string())
}

fn record(
    fence: &SigningFence,
    step: Step,
    height: Height,
    round: Round,
    message: &[u8],
) -> Result<(), SigningError> {
    let round = round
        .as_u32()
        .ok_or_else(|| SigningError::from_source("missing signing round"))?;
    tokio::task::block_in_place(|| fence.record(step, height.0, round, message))
        .map_err(signing_error)
}

#[async_trait]
impl Signer<XianContext> for XianSigner {
    async fn sign_vote(&self, vote: Vote) -> Result<Option<SignedVote<XianContext>>, SigningError> {
        self.check_author(
            vote.body.validator,
            valid_scope(vote.body.height, vote.body.round),
        )?;
        let bytes = signing_bytes(self.domain, Purpose::Vote, &vote.body)?;
        let step = match vote.body.vote_type {
            VoteType::Prevote => Step::Prevote,
            VoteType::Precommit => Step::Precommit,
        };
        let signature = self
            .sign(step, vote.body.height, vote.body.round, bytes)
            .await?;
        Ok(Some(SignedMessage::new(vote, signature)))
    }

    async fn sign_proposal(
        &self,
        proposal: Proposal,
    ) -> Result<Option<SignedProposal<XianContext>>, SigningError> {
        self.check_author(
            proposal.proposer,
            valid_proposal_scope(proposal.height, proposal.round, proposal.pol_round),
        )?;
        let bytes = signing_bytes(self.domain, Purpose::Proposal, &proposal)?;
        let signature = self
            .sign(Step::Proposal, proposal.height, proposal.round, bytes)
            .await?;
        Ok(Some(SignedMessage::new(proposal, signature)))
    }

    async fn sign_vote_extension(
        &self,
        scope: VoteExtensionScope<XianContext>,
        extension: Bytes,
    ) -> Result<SignedExtension<XianContext>, SigningError> {
        self.check_author(
            scope.validator_address,
            valid_scope(scope.height, scope.round),
        )?;
        let bytes = extension_sign_bytes(self.domain, &scope, &extension)?;
        let signature = self
            .sign(Step::VoteExtension, scope.height, scope.round, bytes)
            .await?;
        Ok(SignedMessage::new(extension, signature))
    }

    async fn sign_validator_proof(
        &self,
        public_key: Vec<u8>,
        peer_id: Vec<u8>,
    ) -> Result<ValidatorProof<XianContext>, SigningError> {
        if public_key != self.public_key.as_bytes() {
            return Err(SigningError::from_source(
                "validator proof must bind this signer's public key",
            ));
        }
        let bytes = ValidatorProof::<XianContext>::signing_bytes(&public_key, &peer_id);
        let signature = match &self.key {
            SigningKey::Local(key, _) => key.sign(&bytes)?,
            SigningKey::Remote(client) => {
                let signature = client.peer_proof(&peer_id).await.map_err(signing_error)?;
                self.check_remote_response(&bytes, signature)?
            }
        };
        Ok(ValidatorProof::new(public_key, peer_id, signature))
    }
}

// Retain at most two full ML-DSA validator sets of individual proofs.
// The signed vote includes the domain and validator address. Keep the full
// public key and signature too, so no digest collision can confer a cache hit.
const MAX_PRECOMMITS: usize = 2 * SignatureSuite::MlDsa65.max_validators();
type Precommits = HashMap<Vec<u8>, (PublicKey, Signature)>;

#[derive(Clone)]
pub struct XianVerifier {
    domain: [u8; 32],
    precommits: Arc<Mutex<Precommits>>,
}

impl XianVerifier {
    pub fn new(domain: [u8; 32]) -> Self {
        Self {
            domain,
            precommits: Arc::default(),
        }
    }

    fn verify_precommit(
        &self,
        address: Address,
        key: &PublicKey,
        signature: &Signature,
        bytes: Vec<u8>,
    ) -> VerificationResult {
        // Never hold the lock during cryptography. A poisoned or busy cache
        // only costs a fresh verification.
        if let Ok(cache) = self.precommits.try_lock()
            && let Some((verified_key, proof)) = cache.get(&bytes)
            && verified_key == key
            && proof == signature
        {
            return VerificationResult::Valid;
        }
        let result = verify_message(address, key, signature, &bytes);
        if result.is_valid()
            && let Ok(mut cache) = self.precommits.try_lock()
        {
            if cache.len() >= MAX_PRECOMMITS {
                cache.clear();
            }
            cache.insert(bytes, (key.clone(), signature.clone()));
        }
        result
    }

    pub fn verify_part(&self, part: &ProposalPart, key: &PublicKey) -> Result<(), SigningError> {
        if part.proposer != Address::from_public_key(key)
            || !valid_proposal_scope(part.height, part.round, part.valid_round)
        {
            return Err(SigningError::from_source("invalid proposal part scope"));
        }
        let bytes = part_sign_bytes(
            self.domain,
            part.height,
            part.round,
            part.valid_round,
            part.proposer,
            crate::compact::identifier(&part.block),
        )?;
        if key.verifies(&bytes, &part.signature) {
            Ok(())
        } else {
            Err(SigningError::from_source("invalid proposal part signature"))
        }
    }

    pub async fn verify_certificate(
        &self,
        certificate: &CommitCertificate<XianContext>,
        validator_set: &ValidatorSet,
    ) -> Result<(), Box<CertificateError<XianContext>>> {
        self.verify_commit_certificate(
            &XianContext,
            certificate,
            validator_set,
            ThresholdParams::default(),
        )
        .await
        .map_err(Box::new)
    }
}

fn verify_message(
    address: Address,
    key: &PublicKey,
    signature: &Signature,
    bytes: &[u8],
) -> VerificationResult {
    VerificationResult::from_bool(
        address == Address::from_public_key(key) && key.verifies(bytes, signature),
    )
}

#[async_trait]
impl Verifier<XianContext> for XianVerifier {
    async fn verify_signed_vote(
        &self,
        vote: &Vote,
        signature: &Signature,
        key: &PublicKey,
    ) -> Result<VerificationResult, SigningError> {
        if !valid_scope(vote.body.height, vote.body.round) {
            return Ok(VerificationResult::Invalid);
        }
        let bytes = signing_bytes(self.domain, Purpose::Vote, &vote.body)?;
        if vote.body.vote_type == VoteType::Precommit && key.suite() == SignatureSuite::MlDsa65 {
            return Ok(self.verify_precommit(vote.body.validator, key, signature, bytes));
        }
        Ok(verify_message(vote.body.validator, key, signature, &bytes))
    }

    async fn verify_signed_proposal(
        &self,
        proposal: &Proposal,
        signature: &Signature,
        key: &PublicKey,
    ) -> Result<VerificationResult, SigningError> {
        if !valid_proposal_scope(proposal.height, proposal.round, proposal.pol_round) {
            return Ok(VerificationResult::Invalid);
        }
        let bytes = signing_bytes(self.domain, Purpose::Proposal, proposal)?;
        Ok(verify_message(proposal.proposer, key, signature, &bytes))
    }

    async fn verify_signed_vote_extension(
        &self,
        scope: &VoteExtensionScope<XianContext>,
        extension: &Bytes,
        signature: &Signature,
        key: &PublicKey,
    ) -> Result<VerificationResult, SigningError> {
        if !valid_scope(scope.height, scope.round) {
            return Ok(VerificationResult::Invalid);
        }
        let bytes = extension_sign_bytes(self.domain, scope, extension)?;
        Ok(verify_message(
            scope.validator_address,
            key,
            signature,
            &bytes,
        ))
    }

    async fn verify_validator_proof(
        &self,
        proof: &ValidatorProof<XianContext>,
    ) -> Result<VerificationResult, SigningError> {
        let key = proof
            .decoded_public_key()
            .map_err(|error| SigningError::from_source(error.to_string()))?;
        Ok(VerificationResult::from_bool(
            key.verifies(&proof.preimage(), &proof.signature),
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use malachitebft_core_types::{Context, NilOrVal};

    #[tokio::test]
    async fn only_valid_mldsa_precommits_consume_the_bounded_cache() {
        let verifier = XianVerifier::new([2; 32]);
        let host = verifier.clone();
        let size = || host.precommits.lock().unwrap().len();
        for suite in [SignatureSuite::Ed25519, SignatureSuite::MlDsa65] {
            let signer = XianSigner::new([2; 32], PrivateKey::from_seed(suite, [7; 32]));
            let key = signer.public_key();
            let valid = async |vote: &Vote, proof: &Signature| {
                verifier
                    .verify_signed_vote(vote, proof, key)
                    .await
                    .unwrap()
                    .is_valid()
            };
            let precommit = |height| {
                XianContext.new_precommit(
                    Height(height),
                    Round::ZERO,
                    NilOrVal::Nil,
                    signer.address,
                )
            };
            let prevote =
                XianContext.new_prevote(Height(1), Round::ZERO, NilOrVal::Nil, signer.address);
            let signed = signer.sign_vote(prevote).await.unwrap().unwrap();
            assert!(valid(&signed, &signed.signature).await);
            assert!(!valid(&precommit(1), &signed.signature).await);
            assert_eq!(size(), 0);

            let signed = signer.sign_vote(precommit(1)).await.unwrap().unwrap();
            assert!(valid(&signed, &signed.signature).await);
            assert_eq!(size(), usize::from(suite == SignatureSuite::MlDsa65));
            if suite == SignatureSuite::Ed25519 {
                continue;
            }

            // Fill the remaining slots without signing another 127 votes.
            {
                let mut cache = host.precommits.lock().unwrap();
                for i in 1..MAX_PRECOMMITS {
                    cache.insert(
                        i.to_be_bytes().to_vec(),
                        (key.clone(), signed.signature.clone()),
                    );
                }
                assert_eq!(cache.len(), MAX_PRECOMMITS);
            }
            let next = signer.sign_vote(precommit(2)).await.unwrap().unwrap();
            assert!(valid(&next, &next.signature).await);
            assert!(size() <= MAX_PRECOMMITS);
            assert!(valid(&signed, &signed.signature).await);
        }
    }
}
