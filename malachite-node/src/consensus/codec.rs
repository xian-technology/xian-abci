use std::{fmt, io, marker::PhantomData};

use bytes::Bytes;
use malachitebft_app_channel::app::consensus::LivenessMsg;
use malachitebft_app_channel::app::engine::util::streaming::{
    StreamContent, StreamId, StreamMessage,
};
use malachitebft_app_channel::app::types::codec::{Codec, HasEncodedLen};
use malachitebft_app_channel::app::types::{PeerId, ProposedValue, SignedConsensusMsg, sync};
use malachitebft_core_types::{
    CommitCertificate, CommitSignature, ExtendedCommitCertificate, ExtendedCommitSignature,
    NilOrVal, PolkaCertificate, PolkaSignature, Round, RoundCertificate, RoundCertificateType,
    RoundSignature, SignedMessage, SignedVote, ValidatorProof, Validity, VoteType,
};
use serde::de::{DeserializeOwned, Error as _, SeqAccess, Visitor};
use serde::{Deserialize, Deserializer, Serialize};

use super::{
    Address, BlockId, Height, Proposal, ProposalPart, Signature, SignatureSuite, Vote, VoteBody,
    XianContext,
};

pub(super) const WIRE_VERSION: u8 = 2;
const MAX_WIRE_BYTES: usize = 32 * 1024 * 1024;

pub(super) fn deserialize_round<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Round, D::Error> {
    let round = deserialize_optional_round(deserializer)?;
    if round.is_nil() {
        return Err(serde::de::Error::custom(
            "expected a concrete consensus round",
        ));
    }
    Ok(round)
}

pub(super) fn deserialize_optional_round<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Round, D::Error> {
    let round = Round::deserialize(deserializer)?;
    if i32::try_from(round.as_i64()).is_err() {
        return Err(serde::de::Error::custom(
            "consensus round exceeds the application limit",
        ));
    }
    Ok(round)
}

pub(super) fn invalid_data(error: impl fmt::Display) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, error.to_string())
}

fn check_length(len: usize) -> io::Result<()> {
    if len > MAX_WIRE_BYTES {
        return Err(invalid_data(
            "consensus message exceeds the wire size limit",
        ));
    }
    Ok(())
}

pub(super) fn encode<T: Serialize>(value: &T) -> io::Result<Bytes> {
    let data = postcard::to_allocvec(&(WIRE_VERSION, value)).map_err(invalid_data)?;
    check_length(data.len())?;
    Ok(data.into())
}

pub(super) fn decode<T: DeserializeOwned>(data: &[u8]) -> io::Result<T> {
    check_length(data.len())?;
    let Some((&WIRE_VERSION, payload)) = data.split_first() else {
        return Err(invalid_data("unsupported Xian consensus wire version"));
    };
    let (value, remaining) = postcard::take_from_bytes(payload).map_err(invalid_data)?;
    if remaining.is_empty() {
        Ok(value)
    } else {
        Err(invalid_data("trailing bytes in a consensus message"))
    }
}

#[derive(Clone, Copy, Debug, Default)]
pub struct XianCodec;

// Keep the local wire types separate from Malachite's generic in-memory types.
macro_rules! wire_codec {
    ($message:ty, $wire:ty) => {
        impl Codec<$message> for XianCodec {
            type Error = io::Error;

            fn decode(&self, bytes: Bytes) -> io::Result<$message> {
                decode::<$wire>(&bytes).map(Into::into)
            }

            fn encode(&self, message: &$message) -> io::Result<Bytes> {
                encode(&<$wire>::from(message))
            }
        }
    };
}

impl Codec<ProposalPart> for XianCodec {
    type Error = io::Error;

    fn decode(&self, bytes: Bytes) -> io::Result<ProposalPart> {
        decode(&bytes)
    }

    fn encode(&self, message: &ProposalPart) -> io::Result<Bytes> {
        encode(message)
    }
}

#[derive(Serialize, Deserialize)]
struct WireSigned<T> {
    body: T,
    signature: Signature,
}

impl<T: Clone> From<&SignedMessage<XianContext, T>> for WireSigned<T> {
    fn from(value: &SignedMessage<XianContext, T>) -> Self {
        Self {
            body: value.message.clone(),
            signature: value.signature.clone(),
        }
    }
}

impl<T> From<WireSigned<T>> for SignedMessage<XianContext, T> {
    fn from(value: WireSigned<T>) -> Self {
        Self::new(value.body, value.signature)
    }
}

#[derive(Serialize, Deserialize)]
struct WireVote {
    vote: WireSigned<VoteBody>,
    extension: Option<WireSigned<Bytes>>,
}

impl From<&SignedVote<XianContext>> for WireVote {
    fn from(value: &SignedVote<XianContext>) -> Self {
        Self {
            vote: WireSigned {
                body: value.body.clone(),
                signature: value.signature.clone(),
            },
            extension: value.extension.as_ref().map(Into::into),
        }
    }
}

impl From<WireVote> for SignedVote<XianContext> {
    fn from(value: WireVote) -> Self {
        let vote = Vote {
            body: value.vote.body,
            extension: value.extension.map(Into::into),
        };
        Self::new(vote, value.vote.signature)
    }
}

#[derive(Serialize, Deserialize)]
enum WireConsensus {
    Vote(WireVote),
    Proposal(WireSigned<Proposal>),
}

impl From<&SignedConsensusMsg<XianContext>> for WireConsensus {
    fn from(value: &SignedConsensusMsg<XianContext>) -> Self {
        match value {
            SignedConsensusMsg::Vote(vote) => Self::Vote(vote.into()),
            SignedConsensusMsg::Proposal(proposal) => Self::Proposal(proposal.into()),
        }
    }
}

impl From<WireConsensus> for SignedConsensusMsg<XianContext> {
    fn from(value: WireConsensus) -> Self {
        match value {
            WireConsensus::Vote(vote) => Self::Vote(vote.into()),
            WireConsensus::Proposal(proposal) => Self::Proposal(proposal.into()),
        }
    }
}

wire_codec!(SignedConsensusMsg<XianContext>, WireConsensus);

#[derive(Serialize, Deserialize)]
struct WireProposed {
    height: Height,
    #[serde(deserialize_with = "deserialize_round")]
    round: Round,
    #[serde(deserialize_with = "deserialize_optional_round")]
    valid_round: Round,
    proposer: Address,
    id: BlockId,
    valid: bool,
}

impl From<&ProposedValue<XianContext>> for WireProposed {
    fn from(value: &ProposedValue<XianContext>) -> Self {
        Self {
            height: value.height,
            round: value.round,
            valid_round: value.valid_round,
            proposer: value.proposer,
            id: value.value,
            valid: value.validity.is_valid(),
        }
    }
}

impl From<WireProposed> for ProposedValue<XianContext> {
    fn from(value: WireProposed) -> Self {
        Self {
            height: value.height,
            round: value.round,
            valid_round: value.valid_round,
            proposer: value.proposer,
            value: value.id,
            validity: Validity::from_bool(value.valid),
        }
    }
}

wire_codec!(ProposedValue<XianContext>, WireProposed);

fn deserialize_certificate_signatures<'de, D, S>(deserializer: D) -> Result<Vec<S>, D::Error>
where
    D: Deserializer<'de>,
    S: Deserialize<'de>,
{
    deserializer.deserialize_seq(CertificateSignatures(PhantomData))
}

struct CertificateSignatures<S>(PhantomData<S>);

impl<'de, S: Deserialize<'de>> Visitor<'de> for CertificateSignatures<S> {
    type Value = Vec<S>;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("at most one signature per validator")
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
        // The cryptographic verifier enforces membership in the actual set.
        // Before allocation, use the larger of the two supported set limits.
        let limit = SignatureSuite::Ed25519.max_validators();
        let count = seq.size_hint().unwrap_or_default();
        if count > limit {
            return Err(A::Error::custom(
                "certificate signature count exceeds validator limit",
            ));
        }
        let mut signatures = Vec::with_capacity(count);
        while let Some(signature) = seq.next_element()? {
            if signatures.len() == limit {
                return Err(A::Error::custom(
                    "certificate signature count exceeds validator limit",
                ));
            }
            signatures.push(signature);
        }
        Ok(signatures)
    }
}

#[derive(Serialize, Deserialize)]
#[serde(bound(deserialize = "S: Deserialize<'de>"))]
struct WireCertificate<S> {
    height: Height,
    #[serde(deserialize_with = "deserialize_round")]
    round: Round,
    id: BlockId,
    #[serde(deserialize_with = "deserialize_certificate_signatures")]
    signatures: Vec<S>,
}

type WireCertificateSignature = (Address, Signature);

macro_rules! plain_certificate {
    ($certificate:ident, $sig:ident, $field:ident) => {
        impl From<&$certificate<XianContext>> for WireCertificate<WireCertificateSignature> {
            fn from(cert: &$certificate<XianContext>) -> Self {
                Self {
                    height: cert.height,
                    round: cert.round,
                    id: cert.value_id,
                    signatures: cert
                        .$field
                        .iter()
                        .map(|s| (s.address, s.signature.clone()))
                        .collect(),
                }
            }
        }

        impl From<WireCertificate<WireCertificateSignature>> for $certificate<XianContext> {
            fn from(cert: WireCertificate<WireCertificateSignature>) -> Self {
                Self {
                    height: cert.height,
                    round: cert.round,
                    value_id: cert.id,
                    $field: cert
                        .signatures
                        .into_iter()
                        .map(|(address, signature)| $sig::new(address, signature))
                        .collect(),
                }
            }
        }

        wire_codec!(
            $certificate<XianContext>,
            WireCertificate<WireCertificateSignature>
        );
    };
}

plain_certificate!(CommitCertificate, CommitSignature, commit_signatures);
plain_certificate!(PolkaCertificate, PolkaSignature, polka_signatures);

#[derive(Serialize, Deserialize)]
struct WireExtendedSignature {
    signer: Address,
    signature: Signature,
    extension: Option<WireSigned<Bytes>>,
}

type WireExtendedCertificate = WireCertificate<WireExtendedSignature>;

impl From<&ExtendedCommitCertificate<XianContext>> for WireExtendedCertificate {
    fn from(cert: &ExtendedCommitCertificate<XianContext>) -> Self {
        Self {
            height: cert.height,
            round: cert.round,
            id: cert.value_id,
            signatures: cert
                .commit_signatures
                .iter()
                .map(|sig| WireExtendedSignature {
                    signer: sig.address,
                    signature: sig.signature.clone(),
                    extension: sig.extension.as_ref().map(Into::into),
                })
                .collect(),
        }
    }
}

impl From<WireExtendedCertificate> for ExtendedCommitCertificate<XianContext> {
    fn from(cert: WireExtendedCertificate) -> Self {
        Self {
            height: cert.height,
            round: cert.round,
            value_id: cert.id,
            commit_signatures: cert
                .signatures
                .into_iter()
                .map(|sig| {
                    ExtendedCommitSignature::new(
                        sig.signer,
                        sig.signature,
                        sig.extension.map(Into::into),
                    )
                })
                .collect(),
        }
    }
}

wire_codec!(
    ExtendedCommitCertificate<XianContext>,
    WireExtendedCertificate
);

#[derive(Serialize, Deserialize)]
struct WireRoundCertificate {
    height: Height,
    #[serde(deserialize_with = "deserialize_round")]
    round: Round,
    cert_type: RoundCertificateType,
    #[serde(deserialize_with = "deserialize_certificate_signatures")]
    signatures: Vec<WireRoundSignature>,
}

#[derive(Serialize, Deserialize)]
struct WireRoundSignature {
    vote_type: VoteType,
    value_id: NilOrVal<BlockId>,
    signer: Address,
    signature: Signature,
}

impl From<&RoundCertificate<XianContext>> for WireRoundCertificate {
    fn from(cert: &RoundCertificate<XianContext>) -> Self {
        Self {
            height: cert.height,
            round: cert.round,
            cert_type: cert.cert_type.clone(),
            signatures: cert
                .round_signatures
                .iter()
                .map(|sig| WireRoundSignature {
                    vote_type: sig.vote_type,
                    value_id: sig.value_id,
                    signer: sig.address,
                    signature: sig.signature.clone(),
                })
                .collect(),
        }
    }
}

impl From<WireRoundCertificate> for RoundCertificate<XianContext> {
    fn from(cert: WireRoundCertificate) -> Self {
        Self {
            height: cert.height,
            round: cert.round,
            cert_type: cert.cert_type,
            round_signatures: cert
                .signatures
                .into_iter()
                .map(|sig| {
                    RoundSignature::new(sig.vote_type, sig.value_id, sig.signer, sig.signature)
                })
                .collect(),
        }
    }
}

#[derive(Serialize, Deserialize)]
enum WireLiveness {
    Vote(WireVote),
    Polka(WireCertificate<WireCertificateSignature>),
    SkipRound(WireRoundCertificate),
}

impl From<&LivenessMsg<XianContext>> for WireLiveness {
    fn from(value: &LivenessMsg<XianContext>) -> Self {
        match value {
            LivenessMsg::Vote(vote) => Self::Vote(vote.into()),
            LivenessMsg::PolkaCertificate(cert) => Self::Polka(cert.into()),
            LivenessMsg::SkipRoundCertificate(cert) => Self::SkipRound(cert.into()),
        }
    }
}

impl From<WireLiveness> for LivenessMsg<XianContext> {
    fn from(value: WireLiveness) -> Self {
        match value {
            WireLiveness::Vote(vote) => Self::Vote(vote.into()),
            WireLiveness::Polka(cert) => Self::PolkaCertificate(cert.into()),
            WireLiveness::SkipRound(cert) => Self::SkipRoundCertificate(cert.into()),
        }
    }
}

wire_codec!(LivenessMsg<XianContext>, WireLiveness);

#[derive(Serialize, Deserialize)]
struct WireProof {
    #[serde(with = "serde_bytes")]
    public_key: Vec<u8>,
    #[serde(with = "serde_bytes")]
    peer_id: Vec<u8>,
    signature: Signature,
}

impl From<&ValidatorProof<XianContext>> for WireProof {
    fn from(proof: &ValidatorProof<XianContext>) -> Self {
        Self {
            public_key: proof.public_key.clone(),
            peer_id: proof.peer_id.clone(),
            signature: proof.signature.clone(),
        }
    }
}

impl From<WireProof> for ValidatorProof<XianContext> {
    fn from(proof: WireProof) -> Self {
        Self::new(proof.public_key, proof.peer_id, proof.signature)
    }
}

wire_codec!(ValidatorProof<XianContext>, WireProof);

#[derive(Serialize, Deserialize)]
struct WireStream {
    stream_id: Bytes,
    sequence: u64,
    part: Option<ProposalPart>,
}

impl From<&StreamMessage<ProposalPart>> for WireStream {
    fn from(value: &StreamMessage<ProposalPart>) -> Self {
        Self {
            stream_id: value.stream_id.to_bytes(),
            sequence: value.sequence,
            part: value.content.as_data().cloned(),
        }
    }
}

impl From<WireStream> for StreamMessage<ProposalPart> {
    fn from(value: WireStream) -> Self {
        let content = value.part.map_or(StreamContent::Fin, StreamContent::Data);
        Self::new(StreamId::new(value.stream_id), value.sequence, content)
    }
}

wire_codec!(StreamMessage<ProposalPart>, WireStream);

#[derive(Serialize, Deserialize)]
struct WireStatus {
    #[serde(with = "serde_bytes")]
    peer_id: Vec<u8>,
    tip_height: Height,
    history_min_height: Height,
}

impl Codec<sync::Status<XianContext>> for XianCodec {
    type Error = io::Error;

    fn decode(&self, bytes: Bytes) -> io::Result<sync::Status<XianContext>> {
        let status: WireStatus = decode(&bytes)?;
        let peer_id = PeerId::from_bytes(&status.peer_id).map_err(invalid_data)?;
        Ok(sync::Status {
            peer_id,
            tip_height: status.tip_height,
            history_min_height: status.history_min_height,
        })
    }

    fn encode(&self, status: &sync::Status<XianContext>) -> io::Result<Bytes> {
        encode(&WireStatus {
            peer_id: status.peer_id.to_bytes(),
            tip_height: status.tip_height,
            history_min_height: status.history_min_height,
        })
    }
}

impl Codec<sync::Request<XianContext>> for XianCodec {
    type Error = io::Error;

    fn decode(&self, bytes: Bytes) -> io::Result<sync::Request<XianContext>> {
        let range = decode(&bytes)?;
        Ok(sync::Request::ValueRequest(
            malachitebft_sync::ValueRequest::new(range),
        ))
    }

    fn encode(&self, request: &sync::Request<XianContext>) -> io::Result<Bytes> {
        let sync::Request::ValueRequest(request) = request;
        encode(&request.range)
    }
}

#[derive(Serialize, Deserialize)]
struct WireSyncResponse {
    start_height: Height,
    values: Vec<WireDecidedValue>,
}

#[derive(Serialize, Deserialize)]
struct WireDecidedValue {
    block: Bytes,
    certificate: WireExtendedCertificate,
}

impl From<&sync::Response<XianContext>> for WireSyncResponse {
    fn from(value: &sync::Response<XianContext>) -> Self {
        let sync::Response::ValueResponse(response) = value;
        Self {
            start_height: response.start_height,
            values: response
                .values
                .iter()
                .map(|value| WireDecidedValue {
                    block: value.value_bytes.clone(),
                    certificate: (&value.certificate).into(),
                })
                .collect(),
        }
    }
}

impl From<WireSyncResponse> for sync::Response<XianContext> {
    fn from(value: WireSyncResponse) -> Self {
        let values = value
            .values
            .into_iter()
            .map(|decided| sync::RawDecidedValue::new(decided.block, decided.certificate.into()))
            .collect();
        Self::ValueResponse(malachitebft_sync::ValueResponse::new(
            value.start_height,
            values,
        ))
    }
}

wire_codec!(sync::Response<XianContext>, WireSyncResponse);

impl HasEncodedLen<sync::Response<XianContext>> for XianCodec {
    fn encoded_len(&self, response: &sync::Response<XianContext>) -> io::Result<usize> {
        let wire = WireSyncResponse::from(response);
        let length = postcard::experimental::serialized_size(&(WIRE_VERSION, &wire))
            .map_err(invalid_data)?;
        check_length(length)?;
        Ok(length)
    }
}
