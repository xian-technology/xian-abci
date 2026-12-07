use std::io::ErrorKind;
use std::time::Duration;

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{UnixListener, UnixStream};
use tokio::time::timeout;

use super::*;
use crate::consensus::{PrivateKey, Validator, ValidatorSet};
use crate::store::tx_hash;
use wire::{request::Value as RequestValue, response::Value as ResponseValue};

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn replays_pending_decision_from_the_prior_application_checkpoint() {
    let recovered = recover_with_pending(false, false).await;
    assert!(matches!(
        recovered.calls.as_slice(),
        [RequestValue::Info(_), RequestValue::FinalizeBlock(block), RequestValue::Commit(_)]
            if block.height == 1 && block.hash == recovered.decision_hash && block.txs == [b"xian transaction".to_vec()]
    ));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn promotes_pending_decision_already_committed_by_the_application() {
    let recovered = recover_with_pending(true, false).await;
    assert!(matches!(
        recovered.calls.as_slice(),
        [RequestValue::Info(_)]
    ));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn refuses_to_promote_when_replay_changes_the_receipt() {
    let recovered = recover_with_pending(false, true).await;
    assert!(matches!(
        recovered.calls.as_slice(),
        [RequestValue::Info(_), RequestValue::FinalizeBlock(_)]
    ));
}

struct Recovered {
    calls: Vec<RequestValue>,
    decision_hash: [u8; 32],
}

async fn recover_with_pending(already_committed: bool, wrong_receipt: bool) -> Recovered {
    let dir = tempfile::tempdir().unwrap();
    let db_path = dir.path().join("node");
    let (genesis, prior, decision, mut result) = pending_fixture();
    {
        let store = Store::open(&db_path).unwrap();
        store.init(&prior).unwrap();
        store.stage(&decision).unwrap();
        assert!(store.block(1).unwrap().is_none());
    }

    let info = if already_committed {
        (decision.height, decision.app_hash.clone())
    } else {
        (prior.height, prior.app_hash.clone())
    };
    if wrong_receipt {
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
    if wrong_receipt {
        let error = recovered
            .err()
            .expect("different receipt prevented recovery");
        assert!(error.to_string().contains("different finalize response"));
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

fn pending_fixture() -> (Genesis, ChainState, Decision, wire::ResponseFinalizeBlock) {
    let private = PrivateKey::from([5; 32]);
    let validator = Validator::new(private.public_key(), 1);
    let proposer = validator.address;
    let validators = ValidatorSet::new(vec![validator]).unwrap();
    let genesis = Genesis {
        document: serde_json::Value::Null,
        chain_id: "xian-recovery-local".into(),
        time_nanos: 10,
        domain: [3; 32],
        expected_app_hash: Some([0; 32]),
        validators: validators.clone(),
        block_bytes: 4096,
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
    let decision = Decision {
        height: block.height,
        time_nanos: block.time_nanos,
        hash: BlockId::from_block_bytes(&value).0,
        previous_hash: None,
        value,
        certificate: Bytes::new(),
        validators: validators.clone(),
        upcoming_validators: validators,
        response: result.encode_to_vec(),
        app_hash: result.app_hash.clone(),
    };
    (genesis, prior, decision, result)
}

async fn serve_test_application(
    listener: UnixListener,
    (height, app_hash): (u64, Vec<u8>),
    result: wire::ResponseFinalizeBlock,
) -> Vec<RequestValue> {
    let (mut client, _) = listener.accept().await.unwrap();
    let mut calls = Vec::new();
    while let Some(request) = read_request(&mut client).await {
        let value = match request {
            RequestValue::Info(_) => ResponseValue::Info(wire::ResponseInfo {
                last_block_height: height.try_into().unwrap(),
                last_block_app_hash: app_hash.clone(),
                ..Default::default()
            }),
            RequestValue::FinalizeBlock(_) => ResponseValue::FinalizeBlock(result.clone()),
            RequestValue::Commit(_) => ResponseValue::Commit(wire::ResponseCommit::default()),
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
