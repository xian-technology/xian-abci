use std::collections::BTreeMap;
use std::io::ErrorKind;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use malachitebft_core_types::{Context as _, NilOrVal, Round};
use malachitebft_signing::Signer;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{UnixListener, UnixStream};
use tokio::time::timeout;

use super::*;
use crate::consensus::{
    Address, DuplicateVoteEvidence, Height, PrivateKey, Validator, ValidatorSet, XianSigner,
};
use crate::store::tx_hash;
use wire::{request::Value as RequestValue, response::Value as ResponseValue};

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
        let mut state = store.complete(&prior, &first, &[]).unwrap();
        let rotated = ValidatorSet::new(vec![Validator::new(
            PrivateKey::from([7; 32]).public_key(),
            4,
        )])
        .unwrap();
        for height in 2..=3 {
            let mut block = crate::store::decided(
                height,
                first.time_nanos + height,
                state.hash,
                vec![],
                rotated.clone(),
            );
            block.app_hash = vec![height as u8; 32];
            store.stage(&block, &[]).unwrap();
            state = store.complete(&state, &block, &[]).unwrap();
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
    let mut status = wire::ApplicationInfo {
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
        assert_recovery_rejected(true, "failed its integrity check", |status, decision| {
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
    assert_recovery_rejected(true, "failed its integrity check", |_, decision| {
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
    change: impl FnOnce(&mut wire::ApplicationInfo, &mut Decision),
) {
    let dir = tempfile::tempdir().unwrap();
    let (genesis, prior, mut decision, result) = pending_fixture().await;
    let store = Store::open(dir.path()).unwrap();
    store.init(&prior).unwrap();
    let mut info = wire::ApplicationInfo {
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
        store.complete(&prior, &decision, &[]).unwrap();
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
    assert!(format!("{error:#}").contains(reason), "{error:#}");
    // A changed staged row is refused on read; it is still staged.
    assert_eq!(store.pending().map_or(true, |row| row.is_some()), pending);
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
        wire::ApplicationInfo::default(),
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
        let indexed = store.transaction(&hash).unwrap().unwrap();
        assert_eq!(indexed.index, 0);
        assert_eq!(indexed.decision.response, decision.response);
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
            wire::Checkpoint {
                height: decision.height,
                app_hash: decision.app_hash.clone(),
            },
            block_id.to_vec(),
        )
    } else {
        (
            wire::Checkpoint {
                height: prior.height,
                app_hash: prior.app_hash.clone(),
            },
            Vec::new(),
        )
    };
    let info = wire::ApplicationInfo {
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
        result.tx_results[0].data = Bytes::from_static(b"different receipt");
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
        let indexed = store
            .transaction(&tx_hash(b"xian transaction"))
            .unwrap()
            .unwrap();
        assert_eq!(indexed.decision.response, decision.response);
        assert_eq!(indexed.index, 0);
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
            data: Bytes::from_static(b"committed receipt"),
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
    info: wire::ApplicationInfo,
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
        let frame = wire::Response { value: Some(value) }.encode_length_delimited_to_vec();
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
    wire::Request::decode(request.as_slice()).unwrap().value
}

/// An application that commits what it is asked to and changes validators by a
/// fixed schedule. Its last commit survives a restart of the node.
struct ScheduledApplication {
    updates: BTreeMap<u64, Vec<Validator>>,
    committed: Mutex<wire::ApplicationInfo>,
}

impl ScheduledApplication {
    fn finalize(&self, height: u64) -> wire::ResponseFinalizeBlock {
        wire::ResponseFinalizeBlock {
            app_hash: vec![height as u8; 32],
            validator_updates: self
                .updates
                .get(&height)
                .into_iter()
                .flatten()
                .map(|validator| crate::config::validator_update(validator).unwrap())
                .collect(),
            ..Default::default()
        }
    }

    fn commit(&self, block: &wire::RequestFinalizeBlock) {
        let time = block.time.unwrap();
        let mut committed = self.committed.lock().unwrap();
        committed.info = Some(wire::ResponseInfo {
            last_block_height: block.height,
            last_block_app_hash: vec![block.height as u8; 32],
            ..Default::default()
        });
        committed.committed_block_id = block.hash.clone();
        committed.time_nanos = time.seconds as u64 * 1_000_000_000 + time.nanos as u64;
    }

    async fn serve(&self, listener: UnixListener) {
        loop {
            let (mut client, _) = listener.accept().await.unwrap();
            let mut executed = None;
            while let Some(request) = read_request(&mut client).await {
                let value = match request {
                    RequestValue::Open(open) => ResponseValue::Open(open),
                    RequestValue::Info(_) => {
                        ResponseValue::Info(self.committed.lock().unwrap().clone())
                    }
                    RequestValue::ProcessProposal(_) => {
                        ResponseValue::ProcessProposal(wire::ResponseProcessProposal {
                            status: wire::response_process_proposal::ProposalStatus::Accept as i32,
                        })
                    }
                    RequestValue::FinalizeBlock(finalize) => {
                        let block = executed.insert(finalize.block.unwrap());
                        ResponseValue::FinalizeBlock(self.finalize(block.height as u64))
                    }
                    RequestValue::CommitBlock(commit) => {
                        self.commit(&executed.take().unwrap());
                        ResponseValue::CommitBlock(commit.checkpoint.unwrap())
                    }
                    _ => panic!("unexpected request: {request:?}"),
                };
                let frame = wire::Response { value: Some(value) }.encode_length_delimited_to_vec();
                client.write_all(&frame).await.unwrap();
            }
        }
    }
}

/// A commit certificate signed by every key with a seat in `set`.
async fn certify(
    domain: [u8; 32],
    height: u64,
    id: BlockId,
    keys: &[PrivateKey],
    set: &ValidatorSet,
) -> ExtendedCertificate {
    let mut votes = Vec::new();
    for key in keys {
        let address = Address::from_public_key(&key.public_key());
        if set.validators().iter().all(|seat| seat.address != address) {
            continue;
        }
        let vote =
            XianContext.new_precommit(Height(height), Round::ZERO, NilOrVal::Val(id), address);
        let signer = XianSigner::new(domain, key.clone());
        votes.push(signer.sign_vote(vote).await.unwrap().unwrap());
    }
    ExtendedCertificate::from_votes(Height(height), Round::ZERO, id, votes)
}

/// How far a commit got before the node stopped.
#[derive(Clone, Copy, Debug)]
enum Stop {
    Nowhere,
    BeforeCommit,
    AfterCommit,
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn each_height_uses_its_own_validators_through_changes_and_restarts() {
    let dir = tempfile::tempdir().unwrap();
    let keys: Vec<_> = (1..=4).map(|seed| PrivateKey::from([seed; 32])).collect();
    let seat = |key: usize, power| Validator::new(keys[key].public_key(), power);
    let (mut genesis, mut prior, ..) = pending_fixture().await;
    genesis.validators = ValidatorSet::new(vec![seat(0, 1)]).unwrap();
    prior.current_validators = genesis.validators.clone();
    prior.next_validators = genesis.validators.clone();
    // A dominant joiner, the first validator leaves, one seat remains, two
    // small ones join and outlive it, and powers change in place.
    let updates = BTreeMap::from([
        (1, vec![seat(1, 1_000_000_000)]),
        (2, vec![seat(0, 0)]),
        (5, vec![seat(2, 1), seat(3, 1)]),
        (6, vec![seat(1, 0)]),
        (9, vec![seat(2, 5), seat(0, 7)]),
        (10, vec![seat(2, 0), seat(3, 0)]),
    ]);
    // The expected sets, computed apart from the node: the updates of block
    // H take effect at H + 2.
    let mut sets = vec![vec![(0, 1)]; 3];
    for height in 1..=12u64 {
        let mut next = sets[height as usize + 1].clone();
        for update in updates.get(&height).into_iter().flatten() {
            let key = (0..4)
                .find(|&key| seat(key, 0).address == update.address)
                .unwrap();
            next.retain(|&(held, _)| held != key);
            if update.power > 0 {
                next.push((key, update.power));
            }
        }
        sets.push(next);
    }
    let set = |height: u64| {
        let seats = sets[height as usize].iter();
        ValidatorSet::new(seats.map(|&(key, power)| seat(key, power)).collect()).unwrap()
    };

    let app = Arc::new(ScheduledApplication {
        updates,
        committed: Mutex::new(wire::ApplicationInfo {
            info: Some(wire::ResponseInfo {
                last_block_app_hash: prior.app_hash.clone(),
                ..Default::default()
            }),
            chain_id: genesis.chain_id.clone(),
            time_nanos: prior.time_nanos,
            ..Default::default()
        }),
    });
    let socket = dir.path().join("abci.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    let server = tokio::spawn({
        let app = Arc::clone(&app);
        async move { app.serve(listener).await }
    });
    let store_dir = dir.path().join("store");
    Store::open(&store_dir).unwrap().init(&prior).unwrap();
    let verifier = XianVerifier::new(genesis.domain);

    let mut certificate: Option<ExtendedCertificate> = None;
    for height in 1..=12u64 {
        let stop = [Stop::Nowhere, Stop::BeforeCommit, Stop::AfterCommit][height as usize % 3];
        let store = Store::open(&store_dir).unwrap();
        let mut client = Application::connect(&socket).await.unwrap();
        let state = recover(&mut client, &store, &genesis, &verifier)
            .await
            .unwrap();
        assert_eq!(state.height, height - 1);
        assert_eq!(state.current_validators, set(height), "height {height}");
        assert_eq!(state.next_validators, set(height + 1), "height {height}");

        let block = |previous: Option<&ExtendedCertificate>| BlockValue {
            height,
            time_nanos: 1_000_000_000 * height,
            proposer: set(height).validators()[0].address,
            previous_app_hash: state.app_hash.clone(),
            previous_commit: previous.map(|certificate| {
                XianCodec
                    .encode(&certificate.trim_vote_extensions())
                    .unwrap()
                    .to_vec()
            }),
            evidence: vec![],
            txs: vec![],
        };
        let mut commit = BlockCommit::new(&store, &state, &verifier, &genesis);
        let value = block(certificate.as_ref());
        // The parent's certificate counts in the parent's set only.
        if height > 1 && set(height - 1) != set(height) {
            let parent = BlockId(state.hash.unwrap());
            let certified = certify(genesis.domain, height - 1, parent, &keys, &set(height)).await;
            let others = sets[height as usize - 1]
                .iter()
                .filter(|(key, _)| sets[height as usize].iter().any(|(held, _)| held == key))
                .map(|(_, power)| power)
                .sum::<u64>();
            let total = set(height - 1)
                .validators()
                .iter()
                .map(|seat| seat.power)
                .sum::<u64>();
            // Signers outside the parent's set are never accepted either.
            let foreign = sets[height as usize].iter().any(|(key, _)| {
                sets[height as usize - 1]
                    .iter()
                    .all(|(held, _)| held != key)
            });
            assert_eq!(
                commit.check(&block(Some(&certified))).await.is_ok(),
                !foreign && others * 3 > total * 2,
                "parent certificate from the set of height {height}"
            );
        }
        let bytes = value.encode().unwrap();
        let id = BlockId::from_block_bytes(&bytes);
        let signed = certify(genesis.domain, height, id, &keys, &set(height)).await;
        let request = commit.finalize_request(&value, id).await.unwrap();
        let decision = commit
            .prepare_decision(&mut client, signed.clone(), bytes, &value, request)
            .await
            .unwrap();
        assert_eq!(decision.validators, set(height));
        assert_eq!(decision.upcoming_validators, set(height + 2));
        match stop {
            Stop::Nowhere => {
                let gate = tokio::sync::Mutex::new(());
                let pause = async {
                    // Once admission drains, only the journal can see the new block.
                    assert_eq!(store.pending().unwrap().unwrap().height, height);
                    assert!(store.block(height).unwrap().is_none());
                    assert_eq!(
                        app.committed
                            .lock()
                            .unwrap()
                            .info
                            .as_ref()
                            .unwrap()
                            .last_block_height,
                        height as i64 - 1
                    );
                    gate.lock().await
                };
                let (_, _, guard) = commit
                    .commit_decision(&mut client, &decision, &value, pause)
                    .await
                    .unwrap();
                assert_eq!(store.published_height(), height);
                assert!(gate.try_lock().is_err());
                drop(guard);
            }
            Stop::BeforeCommit => drop(store.stage(&decision, &value.txs).unwrap()),
            Stop::AfterCommit => {
                store.stage(&decision, &value.txs).unwrap();
                commit_application(&mut client, &decision).await.unwrap();
            }
        }
        certificate = Some(signed);
    }
    let store = Store::open(&store_dir).unwrap();
    for height in 1..=11 {
        let (_, validators) = store.evidence_context(height).unwrap().unwrap();
        assert_eq!(validators, set(height), "evidence at height {height}");
    }
    server.abort();
}
