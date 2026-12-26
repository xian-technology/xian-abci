use super::*;
use malachitebft_app_channel::app::consensus::LivenessMsg;
use malachitebft_app_channel::app::engine::util::streaming::{
    StreamContent, StreamId, StreamMessage,
};
use malachitebft_app_channel::app::types::codec::{Codec, HasEncodedLen};
use malachitebft_app_channel::app::types::{PeerId, SignedConsensusMsg, sync};
use malachitebft_core_types::{
    CommitCertificate, CommitSignature, ExtendedCommitCertificate, PolkaCertificate,
    RoundCertificate, RoundCertificateType, SigningScheme, Vote as _, VoteExtensionScope,
};
use malachitebft_signing::{Signer, Verifier};

fn block() -> BlockValue {
    BlockValue {
        height: 7,
        time_nanos: 100,
        proposer: Address([3; 20]),
        previous_app_hash: vec![1; 32],
        txs: vec![vec![42, 0]],
        previous_commit: Some(vec![5; 64]),
        evidence: Vec::new(),
    }
}

#[test]
fn block_hash_commits_to_canonical_wire_bytes() {
    let block = block();
    let encoded = block.encode().unwrap();
    assert_eq!(BlockValue::decode(&encoded).unwrap(), block);
    assert_eq!(BlockId::from_block_bytes(&encoded), block.id());

    let mut trailing = encoded.to_vec();
    trailing.push(0);
    assert!(BlockValue::decode(&trailing).is_err());

    let mut overlong = encoded.to_vec();
    overlong.splice(1..2, [0x87, 0]);
    assert!(BlockValue::decode(&overlong).is_err());
}

#[test]
fn certificate_codec_requires_a_concrete_application_round() {
    let mut certificate = CommitCertificate::<XianContext> {
        height: Height(1),
        round: Round::ZERO,
        value_id: block().id(),
        commit_signatures: Vec::new(),
    };
    assert_eq!(codec_roundtrip(&certificate), certificate);
    for unsupported in [Round::Nil, Round::new(i32::MAX as u32 + 1)] {
        certificate.round = unsupported;
        let bytes = XianCodec.encode(&certificate).unwrap();
        let decoded: io::Result<CommitCertificate<XianContext>> = XianCodec.decode(bytes);
        assert!(decoded.is_err());
    }
}

#[test]
fn rejects_wire_blocks_over_the_transaction_count_limit() {
    // Encode the fields directly so the untrusted input does not go through
    // BlockValue's own serializer.
    let mut value = block();
    value.txs = vec![vec![42]; MAX_BLOCK_TXS];
    let last_accepted = value.encode().unwrap();
    assert_eq!(BlockValue::decode(&last_accepted).unwrap(), value);

    value.txs.push(vec![42]);
    let raw = postcard::to_allocvec(&(
        codec::WIRE_VERSION,
        value.height,
        value.time_nanos,
        value.proposer,
        &value.previous_app_hash,
        &value.txs,
        &value.previous_commit,
        &value.evidence,
    ))
    .unwrap();
    assert!(BlockValue::decode(&raw).is_err());
    assert!(value.encode().is_err());
}

#[test]
fn validator_updates_preserve_order_and_reject_invalid_sets() {
    let first = Validator::new(PrivateKey::from([1; 32]).public_key(), 1);
    let second = Validator::new(PrivateKey::from([2; 32]).public_key(), 2);
    let set = ValidatorSet::new(vec![first.clone(), second.clone()]).unwrap();
    assert_eq!(set.validators(), &[second.clone(), first.clone()]);
    assert!(ValidatorSet::new(vec![first.clone(), first.clone()]).is_err());
    assert!(ValidatorSet::new(Vec::new()).is_err());
    assert!(ValidatorSet::new(vec![Validator::new(first.public_key.clone(), 0)]).is_err());

    let changed = set
        .apply_updates(vec![
            Validator::new(first.public_key.clone(), 3),
            Validator::new(second.public_key, 0),
        ])
        .unwrap();
    assert_eq!(changed.validators(), &[Validator::new(first.public_key, 3)]);
    let wire = serde_json::to_string(&changed).unwrap();
    assert_eq!(
        serde_json::from_str::<ValidatorSet>(&wire).unwrap(),
        changed
    );
}

#[test]
fn rejects_validator_keys_that_do_not_prove_ownership() {
    let mut identity = [0; 32];
    identity[0] = 1;
    assert!(PublicKey::from_bytes(identity).is_err());

    let key = PrivateKey::from([1; 32]).public_key();
    let validator = Validator::new(key, 1);
    let set = ValidatorSet::new(vec![validator.clone()]).unwrap();
    let mut invalid = validator;
    invalid.address = Address([0; 20]);
    assert!(set.apply_updates(vec![invalid]).is_err());
}

#[tokio::test]
async fn part_signature_binds_the_payload_round_and_chain() {
    let key = PrivateKey::from([1; 32]);
    let public_key = key.public_key();
    let proposer = Address::from_public_key(&public_key);
    let signer = XianSigner::new([2; 32], key);
    let verifier = XianVerifier::new([2; 32]);
    let part = signer
        .sign_part(
            Height(7),
            Round::ZERO,
            Round::Nil,
            proposer,
            block().encode().unwrap(),
        )
        .await
        .unwrap();
    let wire = XianCodec.encode(&part).unwrap();
    let part = <XianCodec as Codec<ProposalPart>>::decode(&XianCodec, wire).unwrap();
    assert!(verifier.verify_part(&part, &public_key).is_ok());
    assert!(
        XianVerifier::new([3; 32])
            .verify_part(&part, &public_key)
            .is_err()
    );
    let mut changed = part.clone();
    changed.block = Bytes::from_static(&[5]);
    assert!(verifier.verify_part(&changed, &public_key).is_err());
    let mut changed = part;
    changed.round = Round::new(1);
    assert!(verifier.verify_part(&changed, &public_key).is_err());
}

#[tokio::test]
async fn wal_and_sync_preserve_signed_messages_and_extensions() {
    let key = PrivateKey::from([5; 32]);
    let public_key = key.public_key();
    let address = Address::from_public_key(&public_key);
    let signer = XianSigner::new([2; 32], key);
    let verifier = XianVerifier::new([2; 32]);
    let height = Height(7);
    let round = Round::ZERO;
    let id = block().id();

    let proposal = XianContext.new_proposal(height, round, id, Round::Nil, address);
    let proposal = signer.sign_proposal(proposal).await.unwrap().unwrap();
    let message = SignedConsensusMsg::Proposal(proposal);
    let SignedConsensusMsg::Proposal(decoded) = codec_roundtrip(&message) else {
        panic!("proposal decoded as a vote");
    };
    assert!(
        verifier
            .verify_signed_proposal(&decoded, &decoded.signature, &public_key)
            .await
            .unwrap()
            .is_valid()
    );

    let scope = VoteExtensionScope::new(height, round, id, address);
    let extension = signer
        .sign_vote_extension(scope.clone(), Bytes::from_static(b"payload"))
        .await
        .unwrap();
    let vote = XianContext
        .new_precommit(height, round, NilOrVal::Val(id), address)
        .extend(extension.clone());
    let signed_vote = signer.sign_vote(vote).await.unwrap().unwrap();
    let message = SignedConsensusMsg::Vote(signed_vote.clone());
    let SignedConsensusMsg::Vote(decoded) = codec_roundtrip(&message) else {
        panic!("vote decoded as a proposal");
    };
    assert_eq!(decoded.extension(), Some(&extension));
    assert!(
        verifier
            .verify_signed_vote(&decoded, &decoded.signature, &public_key)
            .await
            .unwrap()
            .is_valid()
    );
    let other_scope = VoteExtensionScope::new(height, Round::new(1), id, address);
    assert!(
        verifier
            .verify_signed_vote_extension(
                &other_scope,
                &extension,
                &extension.signature,
                &public_key,
            )
            .await
            .unwrap()
            .is_invalid()
    );

    let extended = ExtendedCommitCertificate::from_votes(height, round, id, vec![signed_vote]);
    let response = sync::Response::ValueResponse(malachitebft_sync::ValueResponse::new(
        height,
        vec![sync::RawDecidedValue::new(
            block().encode().unwrap(),
            extended,
        )],
    ));
    assert_eq!(
        XianCodec.encoded_len(&response).unwrap(),
        XianCodec.encode(&response).unwrap().len()
    );
    assert_eq!(codec_roundtrip(&response), response);
}

#[tokio::test]
async fn liveness_gossip_preserves_the_votes_needed_to_change_rounds() {
    let signer_key = PrivateKey::from([5; 32]);
    let address = Address::from_public_key(&signer_key.public_key());
    let signer = XianSigner::new([2; 32], signer_key);
    let height = Height(7);
    let round = Round::new(1);
    let id = block().id();
    let vote = XianContext.new_prevote(height, round, NilOrVal::Val(id), address);
    let signed = signer.sign_vote(vote).await.unwrap().unwrap();

    let messages = [
        LivenessMsg::Vote(signed.clone()),
        LivenessMsg::PolkaCertificate(PolkaCertificate::new(
            height,
            round,
            id,
            vec![signed.clone()],
        )),
        LivenessMsg::SkipRoundCertificate(RoundCertificate::new_from_votes(
            height,
            round,
            RoundCertificateType::Skip,
            vec![signed],
        )),
    ];
    for message in messages {
        assert_eq!(codec_roundtrip(&message), message);
    }
}

#[tokio::test]
async fn validator_proof_pins_the_public_key_and_peer_identity() {
    for suite in [SignatureSuite::Ed25519, SignatureSuite::MlDsa65] {
        let key = PrivateKey::from_seed(suite, [7; 32]);
        let public = key.public_key().as_bytes().to_vec();
        let other_public = PrivateKey::from_seed(suite, [8; 32])
            .public_key()
            .as_bytes()
            .to_vec();
        let signer = XianSigner::new([1; 32], key);
        let verifier = XianVerifier::new([2; 32]);
        let peer = b"example-peer-binding".to_vec();

        assert!(
            signer
                .sign_validator_proof(other_public, peer.clone())
                .await
                .is_err()
        );
        let proof = signer.sign_validator_proof(public, peer).await.unwrap();
        let mut proof = codec_roundtrip(&proof);
        assert!(
            verifier
                .verify_validator_proof(&proof)
                .await
                .unwrap()
                .is_valid()
        );
        proof.peer_id[0] ^= 1;
        assert!(
            verifier
                .verify_validator_proof(&proof)
                .await
                .unwrap()
                .is_invalid()
        );
    }
}

#[test]
fn sync_gossip_preserves_the_peer_and_requested_range() {
    let mut peer_bytes = vec![0x12, 32];
    peer_bytes.extend_from_slice(&[0xA1; 32]);
    let status = sync::Status::<XianContext> {
        peer_id: PeerId::from_bytes(&peer_bytes).unwrap(),
        tip_height: Height(41),
        history_min_height: Height(2),
    };
    assert_eq!(codec_roundtrip(&status), status);
    let request =
        sync::Request::ValueRequest(malachitebft_sync::ValueRequest::new(Height(3)..=Height(9)));
    assert_eq!(codec_roundtrip(&request), request);
}

/// Decoding what a peer sends or a crash leaves behind returns an error or a
/// message that encodes again, never a panic or a huge allocation.
fn survives_damage<T>(message: &T)
where
    XianCodec: Codec<T, Error = io::Error>,
{
    let wire = XianCodec.encode(message).unwrap();
    for end in 0..wire.len() {
        assert!(XianCodec.decode(wire.slice(..end)).is_err(), "cut at {end}");
    }
    for position in 0..wire.len() {
        for value in [0, 1, 0x7F, 0x80, 0xFF, wire[position] ^ 1] {
            let mut damaged = wire.to_vec();
            damaged[position] = value;
            if let Ok(decoded) = XianCodec.decode(damaged.into()) {
                XianCodec.encode(&decoded).unwrap();
            }
        }
    }
    let trailing = [&wire[..], &[0]].concat();
    assert!(XianCodec.decode(trailing.into()).is_err());
}

#[tokio::test]
async fn damaged_consensus_messages_are_refused() {
    let key = PrivateKey::from([5; 32]);
    let address = Address::from_public_key(&key.public_key());
    let proof_key = key.public_key().as_bytes().to_vec();
    let signer = XianSigner::new([2; 32], key);
    let (height, round) = (Height(u64::MAX), Round::new(i32::MAX as u32));
    let block = block();
    let id = block.id();
    let vote = XianContext.new_precommit(height, round, NilOrVal::Val(id), address);
    let mut signed = signer.sign_vote(vote).await.unwrap().unwrap();
    let scope = VoteExtensionScope {
        height,
        round,
        value_id: id,
        validator_address: address,
    };
    let extension = signer.sign_vote_extension(scope, Bytes::from_static(b"extension"));
    signed.message.extension = Some(extension.await.unwrap());
    let proposal = XianContext.new_proposal(height, round, id, Round::Nil, address);
    let proposal = signer.sign_proposal(proposal).await.unwrap().unwrap();
    survives_damage(&SignedConsensusMsg::Vote(signed.clone()));
    survives_damage(&SignedConsensusMsg::Proposal(proposal));

    let votes = vec![signed.clone(), signed.clone()];
    let polka = PolkaCertificate::new(height, round, id, votes.clone());
    survives_damage(&polka);
    survives_damage(&LivenessMsg::Vote(signed));
    survives_damage(&LivenessMsg::PolkaCertificate(polka));
    survives_damage(&LivenessMsg::SkipRoundCertificate(
        RoundCertificate::new_from_votes(height, round, RoundCertificateType::Skip, votes.clone()),
    ));
    survives_damage(&CommitCertificate::new(height, round, id, votes.clone()));
    let certificate = ExtendedCommitCertificate::from_votes(height, round, id, votes);
    survives_damage(&certificate);
    survives_damage(
        &signer
            .sign_validator_proof(proof_key, b"peer".to_vec())
            .await
            .unwrap(),
    );

    let value = block.encode().unwrap();
    let part = signer.sign_part(height, round, Round::Nil, address, value.clone());
    let part = part.await.unwrap();
    survives_damage(&part);
    let stream = StreamId::new(Bytes::from_static(b"stream"));
    for content in [StreamContent::Data(part), StreamContent::Fin] {
        survives_damage(&StreamMessage::new(stream.clone(), u64::MAX, content));
    }
    survives_damage(&sync::Request::ValueRequest(
        malachitebft_sync::ValueRequest::new(height..=Height(0)),
    ));
    let decided = sync::RawDecidedValue::new(value.clone(), certificate);
    survives_damage(&sync::Response::ValueResponse(
        malachitebft_sync::ValueResponse::new(height, vec![decided]),
    ));

    for end in 0..value.len() {
        assert!(BlockValue::decode(&value[..end]).is_err());
    }
}

fn codec_roundtrip<T>(message: &T) -> T
where
    XianCodec: Codec<T, Error = io::Error>,
{
    let wire = XianCodec.encode(message).unwrap();
    XianCodec.decode(wire).unwrap()
}

#[tokio::test]
async fn previous_commit_requires_unique_valid_signers_and_weighted_quorum() {
    let key = PrivateKey::from([1; 32]);
    let other_key = PrivateKey::from([2; 32]);
    let public_key = key.public_key();
    let other_public_key = other_key.public_key();
    let set = ValidatorSet::new(vec![
        Validator::new(public_key.clone(), 2),
        Validator::new(other_public_key.clone(), 1),
    ])
    .unwrap();
    let id = block().id();
    let vote = XianContext.new_precommit(
        Height(7),
        Round::ZERO,
        NilOrVal::Val(id),
        Address::from_public_key(&public_key),
    );
    let signer = XianSigner::new([2; 32], key);
    let signed = signer.sign_vote(vote).await.unwrap().unwrap();
    let mut certificate = CommitCertificate::new(Height(7), Round::ZERO, id, vec![signed]);
    let verifier = XianVerifier::new([2; 32]);
    assert!(
        verifier
            .verify_certificate(&certificate, &set)
            .await
            .is_err()
    );
    certificate
        .commit_signatures
        .push(certificate.commit_signatures[0].clone());
    assert!(
        verifier
            .verify_certificate(&certificate, &set)
            .await
            .is_err()
    );

    let vote = XianContext.new_precommit(
        Height(7),
        Round::ZERO,
        NilOrVal::Val(id),
        Address::from_public_key(&other_public_key),
    );
    let signed = XianSigner::new([2; 32], other_key)
        .sign_vote(vote)
        .await
        .unwrap()
        .unwrap();
    certificate.commit_signatures[1] =
        CommitSignature::new(*signed.validator_address(), signed.signature);

    let wire = XianCodec.encode(&certificate).unwrap();
    let certificate = XianCodec.decode(wire).unwrap();
    assert!(
        verifier
            .verify_certificate(&certificate, &set)
            .await
            .is_ok()
    );
    assert!(
        XianVerifier::new([3; 32])
            .verify_certificate(&certificate, &set)
            .await
            .is_err()
    );
}

#[tokio::test]
async fn mldsa65_certificates_remain_chain_bound_and_rotate_only_within_the_suite() {
    // SHA-256 of the FIPS 204 public key independently derived by OpenSSL
    // using the bytes 0 through 31 as its key-generation seed.
    let key = PrivateKey::from_seed(SignatureSuite::MlDsa65, std::array::from_fn(|i| i as u8));
    let public = key.public_key();
    assert_eq!(
        hex::encode(Sha256::digest(public.as_bytes())),
        "d666806e11cee19a7c989f7445f90dd419cf4d2d51db8c0fdb4c0f0a542238c9"
    );
    let next = PrivateKey::from_seed(SignatureSuite::MlDsa65, [33; 32]).public_key();
    let ed = PrivateKey::from([5; 32]).public_key();
    let signer = XianSigner::new([2; 32], key);
    let validator = Validator::new(public.clone(), 1);
    let set = ValidatorSet::new(vec![validator.clone()]).unwrap();
    let id = block().id();
    let vote =
        XianContext.new_precommit(Height(7), Round::ZERO, NilOrVal::Val(id), validator.address);
    let signed = signer.sign_vote(vote).await.unwrap().unwrap();
    let cert = CommitCertificate::new(Height(7), Round::ZERO, id, vec![signed]);
    let cert = codec_roundtrip(&cert);

    let verifier = XianVerifier::new([2; 32]);
    verifier.verify_certificate(&cert, &set).await.unwrap();
    let mut forged = cert.clone();
    forged.commit_signatures[0].signature = XianSigningScheme::decode_signature(&[0; 64]).unwrap();
    assert!(verifier.verify_certificate(&forged, &set).await.is_err());
    assert!(
        XianVerifier::new([3; 32])
            .verify_certificate(&cert, &set)
            .await
            .is_err()
    );
    let updated = set
        .apply_updates(vec![
            Validator::new(public.clone(), 0),
            Validator::new(next.clone(), 1),
        ])
        .unwrap();
    assert_eq!(updated.suite(), SignatureSuite::MlDsa65);
    assert_eq!(updated.validators(), &[Validator::new(next, 1)]);
    assert!(verifier.verify_certificate(&cert, &updated).await.is_err());
    assert!(
        set.apply_updates(vec![Validator::new(public, 0), Validator::new(ed, 1)])
            .is_err()
    );
}

#[test]
fn consensus_codec_rejects_old_versions_and_wrong_signature_width() {
    let v2 = codec::WIRE_VERSION;
    let wrong_width = [0; 64];
    let wrong = postcard::to_allocvec(&(
        v2,
        (
            SignatureSuite::MlDsa65,
            serde_bytes::Bytes::new(&wrong_width),
        ),
    ))
    .unwrap();
    assert!(codec::decode::<Signature>(&wrong).is_err());
    let old = postcard::to_allocvec(&(
        v2 - 1,
        (
            SignatureSuite::Ed25519,
            serde_bytes::Bytes::new(&wrong_width),
        ),
    ))
    .unwrap();
    assert!(codec::decode::<Signature>(&old).is_err());
}

#[test]
fn rejects_certificate_lists_larger_than_any_validator_set() {
    let signature = XianSigningScheme::decode_signature(&[0; 64]).unwrap();
    let mut certificate = CommitCertificate::<XianContext> {
        height: Height(1),
        round: Round::ZERO,
        value_id: block().id(),
        commit_signatures: vec![
            CommitSignature::new(Address([3; 20]), signature);
            SignatureSuite::Ed25519.max_validators()
        ],
    };
    assert_eq!(codec_roundtrip(&certificate), certificate);
    certificate
        .commit_signatures
        .push(certificate.commit_signatures[0].clone());
    let bytes = XianCodec.encode(&certificate).unwrap();
    let decoded: io::Result<CommitCertificate<XianContext>> = XianCodec.decode(bytes);
    assert!(decoded.is_err());
}

#[tokio::test]
#[ignore = "run with --release --ignored --nocapture to measure ML-DSA verification"]
async fn mldsa_certificate_cost() {
    use std::time::Instant;

    let domain = [2; 32];
    let id = block().id();
    let mut validators = Vec::new();
    let mut votes = Vec::new();
    for seed in 1..=5 {
        let key = PrivateKey::from_seed(SignatureSuite::MlDsa65, [seed; 32]);
        let validator = Validator::new(key.public_key(), 1);
        if seed <= 4 {
            let vote = XianContext.new_precommit(
                Height(7),
                Round::ZERO,
                NilOrVal::Val(id),
                validator.address,
            );
            votes.push(
                XianSigner::new(domain, key)
                    .sign_vote(vote)
                    .await
                    .unwrap()
                    .unwrap(),
            );
        }
        validators.push(validator);
    }
    let set = ValidatorSet::new(validators).unwrap();
    let certificate = CommitCertificate::new(Height(7), Round::ZERO, id, votes);
    let wire = XianCodec.encode(&certificate).unwrap();
    let mut cold = Vec::new();
    let mut repeated = Vec::new();
    for _ in 0..1000 {
        let verifier = XianVerifier::new(domain);
        for samples in [&mut cold, &mut repeated] {
            let decoded = XianCodec.decode(wire.clone()).unwrap();
            let start = Instant::now();
            verifier.verify_certificate(&decoded, &set).await.unwrap();
            samples.push(start.elapsed());
        }
    }
    for (name, mut samples) in [("cold", cold), ("repeated", repeated)] {
        samples.sort_unstable();
        println!("{name} p50 {:?} p95 {:?}", samples[500], samples[950]);
    }
}

#[tokio::test]
async fn repeated_mldsa_precommits_still_require_exact_proofs_and_current_quorum() {
    let domain = [2; 32];
    let key = PrivateKey::from_seed(SignatureSuite::MlDsa65, [1; 32]);
    let other = PrivateKey::from_seed(SignatureSuite::MlDsa65, [2; 32]);
    let validator = Validator::new(key.public_key(), 1);
    let id = block().id();
    let vote =
        XianContext.new_precommit(Height(7), Round::ZERO, NilOrVal::Val(id), validator.address);
    let signed = XianSigner::new(domain, key)
        .sign_vote(vote)
        .await
        .unwrap()
        .unwrap();
    let verifier = XianVerifier::new(domain);
    let public = validator.public_key.clone();
    assert!(
        verifier
            .verify_signed_vote(&signed, &signed.signature, &public)
            .await
            .unwrap()
            .is_valid()
    );
    assert!(
        verifier
            .verify_signed_vote(&signed, &signed.signature, &other.public_key())
            .await
            .unwrap()
            .is_invalid()
    );

    let cert = CommitCertificate::new(Height(7), Round::ZERO, id, vec![signed]);
    let set = ValidatorSet::new(vec![validator.clone()]).unwrap();
    let host = verifier.clone();
    host.verify_certificate(&codec_roundtrip(&cert), &set)
        .await
        .unwrap();
    let mut altered = cert.clone();
    altered.round = Round::new(1);
    assert!(host.verify_certificate(&altered, &set).await.is_err());
    let mut altered = cert.clone();
    let mut bytes = altered.commit_signatures[0].signature.as_bytes().to_vec();
    bytes[0] ^= 1;
    altered.commit_signatures[0].signature = XianSigningScheme::decode_signature(&bytes).unwrap();
    for _ in 0..2 {
        assert!(host.verify_certificate(&altered, &set).await.is_err());
    }
    let expanded =
        ValidatorSet::new(vec![validator, Validator::new(other.public_key(), 1)]).unwrap();
    assert!(host.verify_certificate(&cert, &expanded).await.is_err());
    let mut duplicate = cert.clone();
    duplicate
        .commit_signatures
        .push(cert.commit_signatures[0].clone());
    assert!(
        host.verify_certificate(&duplicate, &expanded)
            .await
            .is_err()
    );
    host.verify_certificate(&cert, &set).await.unwrap();
}

#[tokio::test]
async fn a_valid_commit_can_omit_any_one_of_five_healthy_signers() {
    // All five signed this block. Distinct network arrival orders can produce
    // different quorums for it. No omission proves that a signer was offline.
    let domain = [2; 32];
    let id = block().id();
    let mut validators = Vec::new();
    let mut votes = Vec::new();
    for seed in 1..=5 {
        let key = PrivateKey::from([seed; 32]);
        let validator = Validator::new(key.public_key(), 1);
        let vote =
            XianContext.new_precommit(Height(7), Round::ZERO, NilOrVal::Val(id), validator.address);
        votes.push(
            XianSigner::new(domain, key)
                .sign_vote(vote)
                .await
                .unwrap()
                .unwrap(),
        );
        validators.push(validator);
    }
    let set = ValidatorSet::new(validators).unwrap();
    let verifier = XianVerifier::new(domain);
    for omitted in 0..votes.len() {
        let mut quorum = votes.clone();
        quorum.remove(omitted);
        let mut certificate = CommitCertificate::new(Height(7), Round::ZERO, id, quorum);
        verifier
            .verify_certificate(&certificate, &set)
            .await
            .unwrap();
        certificate.commit_signatures.pop();
        assert!(
            verifier
                .verify_certificate(&certificate, &set)
                .await
                .is_err()
        );
    }
}
