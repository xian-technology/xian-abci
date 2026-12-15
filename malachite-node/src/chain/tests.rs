use std::io::ErrorKind;
use std::time::Duration;

use malachitebft_core_types::{Context as _, NilOrVal, Round};
use malachitebft_signing::Signer;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{UnixListener, UnixStream};
use tokio::time::timeout;

use super::*;
use crate::consensus::{
    DuplicateVoteEvidence, Height, PrivateKey, Validator, ValidatorSet, XianSigner,
};
use crate::store::tx_hash;
use native::{request::Value as RequestValue, response::Value as ResponseValue};

#[test]
fn clock_resumes_at_wall_time_after_a_long_outage() {
    let parent = 2_000_000_000;
    let now = parent + 24 * 60 * 60 * 1_000_000_000;
    assert_eq!(proposal_time(parent, now).unwrap(), now);
    check_live_time(parent, now, now).unwrap();
}

#[test]
fn live_clock_bounds_future_time_and_lets_a_certified_parent_progress() {
    let now = 2_000_000_000;
    let limit = now + MAX_CLOCK_DRIFT_NANOS;
    check_live_time(now - 1, limit, now).unwrap();
    assert!(check_live_time(now - 1, limit + 1, now).is_err());
    let parent = limit + 1;
    let earliest = proposal_time(parent, now).unwrap();
    assert_eq!(earliest, parent + 1);
    check_live_time(parent, earliest, now).unwrap();
    assert!(check_live_time(parent, earliest + 1, now).is_err());
}

#[tokio::test]
async fn vote_evidence_uses_historical_validator_power_and_time_after_prune_and_restart() {
    let dir = tempfile::tempdir().unwrap();
    let (genesis, prior, first, _) = pending_fixture().await;
    let signer = XianSigner::new(genesis.domain, PrivateKey::from([5; 32]));
    let validator = &first.validators.validators()[0];
    let vote = |value| XianContext.new_prevote(Height(1), Round::ZERO, value, validator.address);
    let left = signer
        .sign_vote(vote(NilOrVal::Nil))
        .await
        .unwrap()
        .unwrap();
    let right = signer
        .sign_vote(vote(NilOrVal::Val(BlockId(first.hash))))
        .await
        .unwrap()
        .unwrap();
    let proof = DuplicateVoteEvidence::from_votes(&left, &right)
        .unwrap()
        .unwrap();
    assert_eq!(
        DuplicateVoteEvidence::from_votes(&right, &left).unwrap(),
        Some(proof.clone())
    );
    assert!(
        DuplicateVoteEvidence::from_votes(&left, &left)
            .unwrap()
            .is_none()
    );
    {
        let mut store = Store::open(dir.path()).unwrap();
        store.init(&prior).unwrap();
        store.stage(&first, &[]).unwrap();
        let mut state = store.complete(&prior, &first, &[], &[]).unwrap();
        let rotated = ValidatorSet::new(vec![Validator::new(
            PrivateKey::from([7; 32]).public_key(),
            4,
        )])
        .unwrap();
        for height in 2..=3 {
            let block = Decision {
                height,
                time_nanos: first.time_nanos + height,
                previous_hash: state.hash,
                hash: [height as u8; 32],
                value: Bytes::new(),
                certificate: Bytes::new(),
                validators: rotated.clone(),
                upcoming_validators: rotated.clone(),
                response: vec![],
                app_hash: vec![height as u8; 32],
            };
            store.stage(&block, &[]).unwrap();
            state = store.complete(&state, &block, &[], &[]).unwrap();
        }
        store.record_evidence(std::slice::from_ref(&proof)).unwrap();
        store.prune_before(2, &state, 1, 1).unwrap();
        assert!(store.block(1).unwrap().is_none());
    }

    let store = Store::open(dir.path()).unwrap();
    let state = store.state().unwrap().unwrap();
    let proofs = store.pending_evidence(genesis.evidence_bytes).unwrap();
    assert_eq!(proofs, vec![proof.clone()]);
    let verifier = XianVerifier::new(genesis.domain);
    let commit = BlockCommit::new(&store, &state, &verifier, &genesis);
    let evidence = commit.verify_evidence(&proofs).await.unwrap();
    assert_eq!(
        evidence,
        vec![wire::Misbehavior {
            r#type: wire::MisbehaviorType::DuplicateVote as i32,
            validator: Some(wire::Validator {
                address: validator.address.0.to_vec(),
                power: 1,
            }),
            height: 1,
            time: Some(timestamp(first.time_nanos)),
            total_voting_power: 1,
        }],
    );
    assert!(
        commit
            .verify_evidence(&[proof.clone(), proof])
            .await
            .is_err()
    );
    let foreign = XianVerifier::new([42; 32]);
    let foreign_commit = BlockCommit::new(&store, &state, &foreign, &genesis);
    assert!(foreign_commit.verify_evidence(&proofs).await.is_err());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn replays_pending_decision_from_the_prior_application_checkpoint() {
    let recovered = recover_with_pending(false, None).await;
    assert!(matches!(
        recovered.calls.as_slice(),
        [RequestValue::Open(_), RequestValue::Info(_), RequestValue::FinalizeBlock(finalize), RequestValue::CommitBlock(commit)]
            if finalize.parent.as_ref().is_some_and(|parent| parent.height == 0 && parent.app_hash == [0; 32])
                && finalize.block.as_ref().is_some_and(|block| {
                    block.height == 1 && block.hash == recovered.decision_hash && block.txs == [b"xian transaction".to_vec()]
                })
                && commit.block_id == recovered.decision_hash
    ));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn promotes_pending_decision_already_committed_by_the_application() {
    let recovered = recover_with_pending(true, None).await;
    assert!(matches!(
        recovered.calls.as_slice(),
        [RequestValue::Open(_), RequestValue::Info(_)]
    ));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn refuses_to_promote_when_replay_changes_the_receipt() {
    let recovered = recover_with_pending(false, Some("different finalize response")).await;
    assert!(matches!(
        recovered.calls.as_slice(),
        [
            RequestValue::Open(_),
            RequestValue::Info(_),
            RequestValue::FinalizeBlock(_)
        ]
    ));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn refuses_to_promote_when_the_local_block_id_disagrees() {
    let recovered =
        recover_with_pending(true, Some("head disagrees with pending Rust decision")).await;
    assert!(matches!(
        recovered.calls.as_slice(),
        [RequestValue::Open(_), RequestValue::Info(_)]
    ));
}

#[test]
fn only_genesis_can_match_a_checkpoint_without_a_block_id() {
    let mut status = native::ApplicationInfo {
        info: Some(wire::ResponseInfo {
            last_block_app_hash: vec![8; 32],
            ..Default::default()
        }),
        time_nanos: 10,
        ..Default::default()
    };
    assert!(same_app_point(&status, 0, 10, &[8; 32], None));
    assert!(!same_app_point(&status, 0, 11, &[8; 32], None));
    status.committed_block_id = vec![1; 32];
    assert!(!same_app_point(&status, 0, 10, &[8; 32], None));
    status.committed_block_id.clear();
    status.info.as_mut().unwrap().last_block_height = 1;
    assert!(!same_app_point(&status, 1, 10, &[8; 32], None));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn refuses_a_non_genesis_checkpoint_without_the_committed_block_id() {
    for pending in [true, false] {
        assert_recovery_rejected(pending, "application head disagrees", |status, _| {
            status.committed_block_id.clear();
        })
        .await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn refuses_a_matching_head_on_another_application_chain() {
    for pending in [true, false] {
        for chain_id in ["another-chain", ""] {
            assert_recovery_rejected(pending, "chain ID", |status, _| {
                status.chain_id = chain_id.into();
            })
            .await;
        }
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn refuses_a_matching_block_with_a_different_application_time() {
    for pending in [true, false] {
        assert_recovery_rejected(pending, "application head disagrees", |status, _| {
            status.time_nanos += 1;
        })
        .await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn rejects_changed_pending_bytes_before_replay_or_publication() {
    for committed in [false, true] {
        assert_recovery_rejected(true, "commit certificate", |status, decision| {
            if !committed {
                status.committed_block_id.clear();
                status.time_nanos = 10;
                status.info = Some(wire::ResponseInfo {
                    last_block_app_hash: vec![0; 32],
                    ..Default::default()
                });
            }
            let mut value = BlockValue::decode(&decision.value).unwrap();
            value.time_nanos += 1;
            decision.value = value.encode().unwrap();
        })
        .await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn rejects_pending_metadata_that_disagrees_with_the_certified_block() {
    assert_recovery_rejected(true, "pending block", |_, decision| {
        decision.time_nanos += 1;
    })
    .await;
    assert_recovery_rejected(true, "validator", |_, decision| {
        decision.upcoming_validators = ValidatorSet::new(vec![Validator::new(
            PrivateKey::from([9; 32]).public_key(),
            1,
        )])
        .unwrap();
    })
    .await;
}

async fn assert_recovery_rejected(
    pending: bool,
    reason: &str,
    change: impl FnOnce(&mut native::ApplicationInfo, &mut Decision),
) {
    let dir = tempfile::tempdir().unwrap();
    let (genesis, prior, mut decision, result) = pending_fixture().await;
    let store = Store::open(dir.path()).unwrap();
    store.init(&prior).unwrap();
    let mut info = native::ApplicationInfo {
        info: Some(wire::ResponseInfo {
            last_block_height: decision.height.try_into().unwrap(),
            last_block_app_hash: decision.app_hash.clone(),
            ..Default::default()
        }),
        committed_block_id: decision.hash.to_vec(),
        time_nanos: decision.time_nanos,
        chain_id: genesis.chain_id.clone(),
    };
    change(&mut info, &mut decision);
    store.stage(&decision, &[]).unwrap();
    if !pending {
        store.complete(&prior, &decision, &[], &[]).unwrap();
    }

    let socket = dir.path().join("abci.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    let server = tokio::spawn(serve_test_application(listener, info, result));
    let mut app = Application::connect(&socket).await.unwrap();
    let verifier = XianVerifier::new(genesis.domain);
    let error = recover(&mut app, &store, &genesis, &verifier)
        .await
        .err()
        .expect("matching height and root alone cannot establish the chain and block");
    assert!(error.to_string().contains(reason), "{error}");
    assert_eq!(store.pending().unwrap().is_some(), pending);
    assert_eq!(store.block(1).unwrap().is_none(), pending);
    drop(app);
    assert!(matches!(
        server.await.unwrap().as_slice(),
        [RequestValue::Open(_), RequestValue::Info(_)]
    ));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn restores_certified_history_and_indexes_its_transaction() {
    let accepted = import_archived_decision(false, false).await;
    assert!(matches!(
        accepted.as_slice(),
        [
            RequestValue::Open(_),
            RequestValue::ProcessProposal(_),
            RequestValue::FinalizeBlock(_),
            RequestValue::CommitBlock(_)
        ]
    ));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn checkpoint_import_preserves_committed_head_on_mismatch() {
    let no_certificate = import_archived_decision(true, false).await;
    assert!(matches!(no_certificate.as_slice(), [RequestValue::Open(_)]));
    let changed_receipt = import_archived_decision(false, true).await;
    assert!(matches!(
        changed_receipt.as_slice(),
        [
            RequestValue::Open(_),
            RequestValue::ProcessProposal(_),
            RequestValue::FinalizeBlock(_)
        ]
    ));
}

async fn import_archived_decision(
    missing_signature: bool,
    wrong_receipt: bool,
) -> Vec<RequestValue> {
    let dir = tempfile::tempdir().unwrap();
    let (genesis, prior, mut decision, result) = pending_fixture().await;
    if missing_signature {
        let mut certificate: ExtendedCertificate = XianCodec.decode(decision.certificate).unwrap();
        certificate.commit_signatures.clear();
        decision.certificate = XianCodec.encode(&certificate).unwrap();
    }
    if wrong_receipt {
        decision.response.clear();
    }

    let socket = dir.path().join("restore.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    let server = tokio::spawn(serve_test_application(
        listener,
        native::ApplicationInfo::default(),
        result,
    ));
    let store = Store::open(dir.path()).unwrap();
    store.init(&prior).unwrap();
    let verifier = XianVerifier::new(genesis.domain);
    let mut commit = BlockCommit::new(&store, &prior, &verifier, &genesis);
    let mut app = Application::connect(&socket).await.unwrap();
    let imported = commit.replay_checkpoint(&mut app, &decision).await;
    let hash = tx_hash(b"xian transaction");
    if missing_signature || wrong_receipt {
        assert!(imported.is_err());
        assert!(store.transaction(&hash).unwrap().is_none());
        assert!(store.pending().unwrap().is_none());
        assert_eq!(store.state().unwrap().unwrap().height, 0);
    } else {
        let state = imported.unwrap();
        assert_eq!(state.app_hash, decision.app_hash);
        assert_eq!(state.hash, Some(decision.hash));
        let (indexed, position) = store.transaction(&hash).unwrap().unwrap();
        assert_eq!(position, 0);
        assert_eq!(indexed.response, decision.response);
    }
    drop(app);
    timeout(Duration::from_secs(5), server)
        .await
        .unwrap()
        .unwrap()
}

struct Recovered {
    calls: Vec<RequestValue>,
    decision_hash: [u8; 32],
}

async fn recover_with_pending(already_committed: bool, expected_error: Option<&str>) -> Recovered {
    let dir = tempfile::tempdir().unwrap();
    let db_path = dir.path().join("node");
    let (genesis, prior, decision, mut result) = pending_fixture().await;
    {
        let store = Store::open(&db_path).unwrap();
        store.init(&prior).unwrap();
        store
            .stage(&decision, &[b"xian transaction".to_vec()])
            .unwrap();
        assert!(store.block(1).unwrap().is_none());
    }

    let (checkpoint, block_id) = if already_committed {
        let block_id = if expected_error.is_some() {
            [9; 32]
        } else {
            decision.hash
        };
        (
            native::Checkpoint {
                height: decision.height,
                app_hash: decision.app_hash.clone(),
            },
            block_id.to_vec(),
        )
    } else {
        (
            native::Checkpoint {
                height: prior.height,
                app_hash: prior.app_hash.clone(),
            },
            Vec::new(),
        )
    };
    let info = native::ApplicationInfo {
        info: Some(wire::ResponseInfo {
            last_block_height: checkpoint.height.try_into().unwrap(),
            last_block_app_hash: checkpoint.app_hash,
            ..Default::default()
        }),
        committed_block_id: block_id,
        time_nanos: if already_committed {
            decision.time_nanos
        } else {
            prior.time_nanos
        },
        chain_id: genesis.chain_id.clone(),
    };
    if !already_committed && expected_error.is_some() {
        result.tx_results[0].data = b"different receipt".to_vec();
    }
    let socket = dir.path().join("abci.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    let server = tokio::spawn(serve_test_application(listener, info, result));

    let store = Store::open(&db_path).unwrap();
    let mut app = Application::connect(&socket).await.unwrap();
    let verifier = XianVerifier::new(genesis.domain);
    let recovered = timeout(
        Duration::from_secs(5),
        recover(&mut app, &store, &genesis, &verifier),
    )
    .await
    .expect("recovery returned within the test deadline");
    drop(app);
    drop(store);

    let store = Store::open(&db_path).unwrap();
    if let Some(expected_error) = expected_error {
        let error = recovered
            .err()
            .expect("different receipt prevented recovery");
        assert!(error.to_string().contains(expected_error));
        assert_eq!(store.state().unwrap().unwrap().height, prior.height);
        assert_eq!(store.pending().unwrap().unwrap().hash, decision.hash);
        assert!(store.block(1).unwrap().is_none());
    } else {
        let recovered = recovered.unwrap();
        let persisted = store.state().unwrap().unwrap();
        assert_eq!(recovered.height, decision.height);
        assert_eq!(persisted.height, recovered.height);
        assert_eq!(persisted.hash, Some(decision.hash));
        assert_eq!(persisted.app_hash, recovered.app_hash);
        assert!(store.pending().unwrap().is_none());
        let (indexed, position) = store
            .transaction(&tx_hash(b"xian transaction"))
            .unwrap()
            .unwrap();
        assert_eq!(indexed.response, decision.response);
        assert_eq!(position, 0);
    }

    let calls = timeout(Duration::from_secs(5), server)
        .await
        .unwrap()
        .unwrap();
    Recovered {
        calls,
        decision_hash: decision.hash,
    }
}

async fn pending_fixture() -> (Genesis, ChainState, Decision, wire::ResponseFinalizeBlock) {
    let private = PrivateKey::from([5; 32]);
    let validator = Validator::new(private.public_key(), 1);
    let proposer = validator.address;
    let validators = ValidatorSet::new(vec![validator]).unwrap();
    let genesis = Genesis {
        document: serde_json::Value::Null,
        chain_id: "xian-recovery-local".into(),
        time_nanos: 10,
        domain: [3; 32],
        expected_app_hash: [0; 32],
        validators: validators.clone(),
        block_bytes: 4096,
        evidence_bytes: 4096,
    };
    let prior = ChainState {
        domain: genesis.domain,
        height: 0,
        time_nanos: genesis.time_nanos,
        hash: None,
        app_hash: vec![0; 32],
        earliest: None,
        last_validators: None,
        certificate: Bytes::new(),
        current_validators: validators.clone(),
        next_validators: validators.clone(),
    };
    let block = BlockValue {
        height: 1,
        time_nanos: 20,
        proposer,
        previous_app_hash: prior.app_hash.clone(),
        previous_commit: None,
        evidence: Vec::new(),
        txs: vec![b"xian transaction".to_vec()],
    };
    let result = wire::ResponseFinalizeBlock {
        app_hash: vec![8; 32],
        tx_results: vec![wire::ExecTxResult {
            data: b"committed receipt".to_vec(),
            ..Default::default()
        }],
        ..Default::default()
    };
    let value = block.encode().unwrap();
    let block_id = BlockId::from_block_bytes(&value);
    let vote = XianContext.new_precommit(Height(1), Round::ZERO, NilOrVal::Val(block_id), proposer);
    let vote = XianSigner::new(genesis.domain, private)
        .sign_vote(vote)
        .await
        .unwrap()
        .unwrap();
    let certificate = ExtendedCertificate::from_votes(Height(1), Round::ZERO, block_id, vec![vote]);
    let decision = Decision {
        height: block.height,
        time_nanos: block.time_nanos,
        hash: block_id.0,
        previous_hash: None,
        value,
        certificate: XianCodec.encode(&certificate).unwrap(),
        validators: validators.clone(),
        upcoming_validators: validators,
        response: result.encode_to_vec(),
        app_hash: result.app_hash.clone(),
    };
    (genesis, prior, decision, result)
}

async fn serve_test_application(
    listener: UnixListener,
    info: native::ApplicationInfo,
    result: wire::ResponseFinalizeBlock,
) -> Vec<RequestValue> {
    let (mut client, _) = listener.accept().await.unwrap();
    let mut calls = Vec::new();
    while let Some(request) = read_request(&mut client).await {
        let value = match &request {
            RequestValue::Open(open) => ResponseValue::Open(*open),
            RequestValue::Info(_) => ResponseValue::Info(info.clone()),
            RequestValue::ProcessProposal(_) => {
                ResponseValue::ProcessProposal(wire::ResponseProcessProposal {
                    status: wire::response_process_proposal::ProposalStatus::Accept as i32,
                })
            }
            RequestValue::FinalizeBlock(_) => ResponseValue::FinalizeBlock(result.clone()),
            RequestValue::CommitBlock(commit) => {
                ResponseValue::CommitBlock(commit.checkpoint.clone().unwrap())
            }
            _ => panic!("unexpected request in recovery: {request:?}"),
        };
        calls.push(request);
        let frame = native::Response { value: Some(value) }.encode_length_delimited_to_vec();
        client.write_all(&frame).await.unwrap();
    }
    calls
}

async fn read_request(client: &mut UnixStream) -> Option<RequestValue> {
    let mut prefix = Vec::new();
    loop {
        let byte = match client.read_u8().await {
            Ok(byte) => byte,
            Err(error) if prefix.is_empty() && error.kind() == ErrorKind::UnexpectedEof => {
                return None;
            }
            Err(error) => panic!("failed reading ABCI request frame: {error}"),
        };
        prefix.push(byte);
        if byte < 0x80 {
            break;
        }
        assert!(prefix.len() <= 5, "oversized test request length");
    }
    let size = prost::decode_length_delimiter(prefix.as_slice()).unwrap();
    let mut request = vec![0; size];
    client.read_exact(&mut request).await.unwrap();
    native::Request::decode(request.as_slice()).unwrap().value
}
