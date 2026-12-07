use async_trait::async_trait;
use bytes::Bytes;
use malachitebft_core_types::{
    CertificateError, CommitCertificate, Round, SignedExtension, SignedMessage, SignedProposal,
    SignedVote, ThresholdParams, ValidatorProof, VoteExtensionScope,
};
use malachitebft_signing::{
    Error as SigningError, Signer, VerificationResult, Verifier, VerifierExt,
};
use malachitebft_signing_ed25519::Signature;
use serde::Serialize;

use super::{
    Address, BlockId, Height, PrivateKey, Proposal, ProposalPart, PublicKey, ValidatorSet, Vote,
    WireSignature, XianContext,
};

const SIGNING_PREFIX: &[u8] = b"xian-malachite-signing-v1";

impl ProposalPart {
    fn sign_bytes(&self, domain: [u8; 32]) -> Result<Vec<u8>, SigningError> {
        signing_bytes(
            domain,
            Purpose::Part,
            &(
                self.height,
                self.round,
                self.valid_round,
                self.proposer,
                BlockId::from_block_bytes(&self.block),
            ),
        )
    }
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

pub struct XianSigner {
    domain: [u8; 32],
    key: PrivateKey,
    address: Address,
}

impl XianSigner {
    pub fn new(domain: [u8; 32], key: PrivateKey) -> Self {
        let address = Address::from_public_key(&key.public_key());
        Self {
            domain,
            key,
            address,
        }
    }

    pub fn sign_part(
        &self,
        height: Height,
        round: Round,
        valid_round: Round,
        proposer: Address,
        block: Bytes,
    ) -> Result<ProposalPart, SigningError> {
        self.check_author(proposer, valid_proposal_scope(height, round, valid_round))?;
        let mut part = ProposalPart {
            height,
            round,
            valid_round,
            proposer,
            block,
            signature: WireSignature::EMPTY,
        };
        part.signature = self.key.sign(&part.sign_bytes(self.domain)?).into();
        Ok(part)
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
}

#[async_trait]
impl Signer<XianContext> for XianSigner {
    async fn sign_vote(&self, vote: Vote) -> Result<Option<SignedVote<XianContext>>, SigningError> {
        self.check_author(
            vote.body.validator,
            valid_scope(vote.body.height, vote.body.round),
        )?;
        let bytes = signing_bytes(self.domain, Purpose::Vote, &vote.body)?;
        Ok(Some(SignedMessage::new(vote, self.key.sign(&bytes))))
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
        Ok(Some(SignedMessage::new(proposal, self.key.sign(&bytes))))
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
        Ok(SignedMessage::new(extension, self.key.sign(&bytes)))
    }

    async fn sign_validator_proof(
        &self,
        public_key: Vec<u8>,
        peer_id: Vec<u8>,
    ) -> Result<ValidatorProof<XianContext>, SigningError> {
        if public_key != self.key.public_key().as_bytes() {
            return Err(SigningError::from_source(
                "validator proof must bind this signer's public key",
            ));
        }
        let bytes = ValidatorProof::<XianContext>::signing_bytes(&public_key, &peer_id);
        Ok(ValidatorProof::new(
            public_key,
            peer_id,
            self.key.sign(&bytes),
        ))
    }
}

#[derive(Clone, Copy)]
pub struct XianVerifier {
    domain: [u8; 32],
}

impl XianVerifier {
    pub fn new(domain: [u8; 32]) -> Self {
        Self { domain }
    }

    pub fn verify_part(&self, part: &ProposalPart, key: &PublicKey) -> Result<(), SigningError> {
        if part.proposer != Address::from_public_key(key)
            || !valid_proposal_scope(part.height, part.round, part.valid_round)
        {
            return Err(SigningError::from_source("invalid proposal part scope"));
        }
        key.verify(&part.sign_bytes(self.domain)?, &part.signature.into())
            .map_err(|error| SigningError::from_source(error.to_string()))
    }

    pub async fn verify_certificate(
        &self,
        certificate: &CommitCertificate<XianContext>,
        validator_set: &ValidatorSet,
    ) -> Result<(), CertificateError<XianContext>> {
        self.verify_commit_certificate(
            &XianContext,
            certificate,
            validator_set,
            ThresholdParams::default(),
        )
        .await
    }
}

fn verify_message(
    address: Address,
    key: &PublicKey,
    signature: &Signature,
    bytes: &[u8],
) -> VerificationResult {
    VerificationResult::from_bool(
        address == Address::from_public_key(key) && key.verify(bytes, signature).is_ok(),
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
            key.verify(&proof.preimage(), &proof.signature).is_ok(),
        ))
    }
}
