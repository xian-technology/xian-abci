use axum::body::{Body, to_bytes};
use axum::extract::Request;
use axum::http::{HeaderValue, Method, Uri};

use tower::ServiceExt;

use super::*;

#[derive(Default)]
struct TestChain {
    submissions: Option<tokio::sync::mpsc::UnboundedSender<Vec<u8>>>,
    release_admission: Option<Arc<tokio::sync::Notify>>,
}

impl RpcBackend for TestChain {
    async fn status(&self) -> Result<NodeStatus, RpcError> {
        Ok(NodeStatus {
            chain_id: "xian-rpc-test".into(),
            moniker: "test-validator".into(),
            earliest: Some(block_header()),
            latest: Some(block_header()),
            ..NodeStatus::default()
        })
    }

    async fn abci_info(&self) -> Result<Value, RpcError> {
        Ok(json!({"version": "0.1.0", "last_block_height": "9", "last_block_app_hash": "AQI="}))
    }

    async fn query(
        &self,
        path: String,
        data: Vec<u8>,
        height: i64,
        prove: bool,
    ) -> Result<Value, RpcError> {
        Ok(json!({
            "code": 0, "value": BASE64.encode(path), "key": BASE64.encode(data),
            "height": height.to_string(), "proof_test": prove
        }))
    }

    async fn submit(
        &self,
        tx: Vec<u8>,
        _permit: SubmissionPermit,
    ) -> Result<ExecutionResult, RpcError> {
        if let Some(submissions) = &self.submissions {
            submissions.send(tx.clone()).unwrap();
        }
        if let Some(release) = &self.release_admission {
            release.notified().await;
        }
        if tx == b"bad" {
            return Ok(ExecutionResult {
                code: 4,
                log: "rejected".into(),
                ..ExecutionResult::default()
            });
        }
        Ok(ExecutionResult::default())
    }

    async fn block(&self, height: Option<u64>) -> Result<Option<Block>, RpcError> {
        if height.is_some_and(|height| height != 9) {
            return Ok(None);
        }
        Ok(Some(Block {
            height: 9,
            hash: [1; 32],
            time: "2026-12-07T04:12:34.123Z".into(),
            previous_hash: Some([2; 32]),
            previous_app_hash: vec![3; 32],
            app_hash: vec![4; 32],
            proposer_address: "05".repeat(20),
            txs: vec![b"7b7d".to_vec()],
            tx_results: vec![execution_result()],
            events: vec![json!({"type": "block", "attributes": []})],
            validator_updates: vec![],
        }))
    }

    async fn transaction(&self, hash: [u8; 32]) -> Result<Option<Tx>, RpcError> {
        let bytes = b"7b7d".to_vec();
        Ok((hash == hash_bytes(&bytes)).then(|| Tx {
            height: 9,
            index: 0,
            bytes,
            result: execution_result(),
        }))
    }

    async fn unconfirmed(&self, limit: Option<usize>) -> Result<Value, RpcError> {
        if limit.is_some() {
            return Err(RpcError::unknown("unconfirmed_txs"));
        }
        Ok(json!({"n_txs": "17", "total": "17", "total_bytes": "991"}))
    }

    async fn genesis(&self) -> Result<Value, RpcError> {
        Ok(json!({"chain_id": "xian-rpc-test"}))
    }
}

fn execution_result() -> ExecutionResult {
    ExecutionResult {
        data: b"{}".to_vec(),
        gas_used: 11,
        events: vec![json!({"type": "transfer", "attributes": []})],
        ..ExecutionResult::default()
    }
}

fn connection() -> Arc<Rpc<TestChain>> {
    Arc::new(Rpc::new(Arc::new(TestChain::default())))
}

#[tokio::test]
async fn legacy_form_broadcast_preserves_submitted_ascii_and_commits() {
    let request = Request::builder()
        .method(Method::POST)
        .uri(Uri::from_static("/broadcast_tx_commit"))
        .header(
            header::CONTENT_TYPE,
            HeaderValue::from_static("application/x-www-form-urlencoded"),
        )
        .body(axum::body::Body::from("tx=%227b7d%22"))
        .unwrap();
    let response = call(request).await;
    assert_eq!(response["result"]["hash"], hash_hex(hash_bytes(b"7b7d")));
    assert_eq!(response["result"]["height"], "9");
    assert_eq!(response["result"]["tx_result"]["code"], 0);
    assert_eq!(response["result"]["tx_result"]["data"], "e30=");
}

#[tokio::test]
async fn compact_json_rpc_submission_decodes_bytes_and_reports_admission() {
    let payload = json!({
        "jsonrpc": "2.0", "id": "request-14", "method": "broadcast_tx_sync",
        "params": {"tx": BASE64.encode(b"\0\xff")}
    });
    let response = call(json_request(payload)).await;
    assert_eq!(response["id"], "request-14");
    assert_eq!(response["result"]["code"], 0);
    assert_eq!(response["result"]["hash"], hash_hex(hash_bytes(b"\0\xff")));
}

#[tokio::test]
async fn query_path_preserves_url_encoded_state_key() {
    let request = Request::builder()
        .method(Method::POST)
        .uri("/abci_query?path=%22%2Fget%2Ftest%3Aa%2Bb%26c%23d%25e%3Bf%22&height=18&prove=false")
        .body(axum::body::Body::empty())
        .unwrap();
    let response = call(request).await;
    assert_eq!(
        response["result"]["response"]["value"],
        BASE64.encode("/get/test:a+b&c#d%e;f")
    );
    assert_eq!(response["result"]["response"]["height"], "18");
    assert_eq!(response["result"]["response"]["proof_test"], false);
}

#[tokio::test]
async fn block_and_results_expose_distinct_app_hashes_and_same_order() {
    let rpc = connection();
    let request = json!({"height": "9"});
    let params = request.as_object().unwrap();
    let block = rpc.dispatch("block", params, Encoding::Json).await.unwrap();
    let results = rpc
        .dispatch("block_results", params, Encoding::Json)
        .await
        .unwrap();
    assert_eq!(block["block"]["header"]["app_hash"], "03".repeat(32));
    assert_eq!(block["block"]["header"]["chain_id"], "xian-rpc-test");
    assert_eq!(
        block["block"]["data"]["txs"],
        json!([BASE64.encode(b"7b7d")])
    );
    assert_eq!(results["app_hash"], BASE64.encode([4; 32]));
    assert_eq!(results["txs_results"][0]["events"][0]["type"], "transfer");
    assert_eq!(results["finalize_block_events"][0]["type"], "block");
}

#[tokio::test]
async fn missing_hash_matches_sdk_receipt_retry_shape() {
    let rpc = connection();
    let missing = "AB".repeat(32);
    let params = json!({"hash": format!("0x{missing}")});
    let error = rpc
        .dispatch("tx", params.as_object().unwrap(), Encoding::Url)
        .await
        .unwrap_err();
    assert_eq!(error.code, -32603);
    assert_eq!(error.data, format!("tx ({missing}) not found"));
}

fn block_header() -> BlockHeader {
    BlockHeader {
        height: 9,
        hash: [1; 32],
        time: "2026-12-07T04:12:34.123Z".into(),
        app_hash: vec![4; 32],
    }
}

fn json_request(payload: Value) -> Request {
    Request::post("/")
        .header(header::CONTENT_TYPE, "application/json")
        .body(Body::from(payload.to_string()))
        .unwrap()
}

async fn call(request: Request) -> Value {
    let response = router(Arc::new(TestChain::default()))
        .oneshot(request)
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    let bytes = to_bytes(response.into_body(), MAX_BODY_BYTES)
        .await
        .unwrap();
    serde_json::from_slice(&bytes).unwrap()
}

#[tokio::test]
async fn rejected_commit_returns_check_without_a_transaction_receipt() {
    let response = call(json_request(json!({
        "jsonrpc": "2.0", "id": 8, "method": "broadcast_tx_commit",
        "params": {"tx": BASE64.encode("bad")}
    })))
    .await;
    assert_eq!(response["result"]["height"], "0");
    assert_eq!(response["result"]["check_tx"]["code"], 4);
    assert_eq!(response["result"]["check_tx"]["log"], "rejected");
    assert!(response["result"]["tx_result"].is_null());
}

#[tokio::test]
async fn status_uses_committed_height_and_blockchain_lists_recent_blocks() {
    let status = call(Request::get("/status").body(Body::empty()).unwrap()).await;
    assert_eq!(status["result"]["node_info"]["network"], "xian-rpc-test");
    assert_eq!(status["result"]["sync_info"]["latest_block_height"], "9");
    assert_eq!(
        status["result"]["sync_info"]["latest_app_hash"],
        "04".repeat(32)
    );

    let list = call(
        Request::get("/blockchain?minHeight=1&maxHeight=9")
            .body(Body::empty())
            .unwrap(),
    )
    .await;
    assert_eq!(list["result"]["last_height"], "9");
    assert_eq!(
        list["result"]["block_metas"][0]["block_id"]["hash"],
        "01".repeat(32)
    );
}

#[tokio::test]
async fn unknown_method_and_invalid_hash_return_distinct_json_rpc_errors() {
    let unknown = call(json_request(
        json!({"jsonrpc": "2.0", "id": 7, "method": "typo"}),
    ))
    .await;
    assert_eq!(unknown["id"], 7);
    assert_eq!(unknown["error"]["code"], -32601);

    let invalid = call(
        Request::get("/tx?hash=0xwrong")
            .body(Body::empty())
            .unwrap(),
    )
    .await;
    assert_eq!(invalid["error"]["code"], -32602);
}

#[tokio::test]
async fn transaction_lookup_accepts_the_binary_hash_in_json_rpc() {
    let tx = b"7b7d";
    let hash = hash_bytes(tx);
    let response = call(json_request(json!({
        "jsonrpc": "2.0", "id": 4, "method": "tx",
        "params": {"hash": BASE64.encode(hash)}
    })))
    .await;
    assert_eq!(response["result"]["hash"], hash_hex(hash));
    assert_eq!(response["result"]["tx"], BASE64.encode(tx));
    assert_eq!(response["result"]["tx_result"]["code"], 0);
}

#[tokio::test]
async fn read_capabilities_have_distinct_results() {
    let health = call(Request::get("/health").body(Body::empty()).unwrap()).await;
    assert_eq!(health["result"], json!({}));

    let genesis = call(Request::get("/genesis").body(Body::empty()).unwrap()).await;
    assert_eq!(genesis["result"]["genesis"]["chain_id"], "xian-rpc-test");

    for path in [
        "/net_info",
        "/validators?height=9&page=1&per_page=5",
        "/unconfirmed_txs?limit=5",
    ] {
        let unsupported = call(Request::get(path).body(Body::empty()).unwrap()).await;
        assert_eq!(unsupported["error"]["code"], -32601);
    }
}

#[tokio::test]
async fn query_data_decoding_applies_transport_encoding() {
    let root_response = call(json_request(json!({
        "jsonrpc": "2.0", "id": 13, "method": "abci_query",
        "params": {"path": "/test", "data": "AgM="}
    })))
    .await;
    assert_eq!(root_response["result"]["response"]["key"], "AgM=");
    assert_eq!(root_response["result"]["response"]["height"], "0");
    assert_eq!(root_response["result"]["response"]["proof_test"], false);

    let url_response = call(
        Request::get("/abci_query?path=/test&data=0x0203")
            .body(Body::empty())
            .unwrap(),
    )
    .await;
    assert_eq!(url_response["result"]["response"]["key"], "AgM=");
}

#[tokio::test]
async fn async_broadcast_returns_before_admission_and_respects_backpressure() {
    let (observed, mut pending) = tokio::sync::mpsc::unbounded_channel();
    let release = Arc::new(tokio::sync::Notify::new());
    let rpc = Rpc {
        backend: Arc::new(TestChain {
            submissions: Some(observed),
            release_admission: Some(Arc::clone(&release)),
        }),
        admission: Arc::new(Semaphore::new(1)),
        admission_waiters: Arc::new(Semaphore::new(1)),
        admission_bytes: Arc::new(Semaphore::new(MAX_PENDING_SUBMISSION_BYTES)),
    };
    let params = json!({"tx": BASE64.encode("next")});
    let params = params.as_object().unwrap();

    let response = timeout(
        Duration::from_secs(1),
        rpc.dispatch("broadcast_tx_async", params, Encoding::Json),
    )
    .await
    .unwrap()
    .unwrap();
    assert_eq!(response["hash"], hash_hex(hash_bytes(b"next")));
    assert_eq!(pending.recv().await.unwrap(), b"next");

    let error = rpc
        .dispatch("broadcast_tx_async", params, Encoding::Json)
        .await
        .unwrap_err();
    assert_eq!(error.status, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(error.code, -32000);
    release.notify_one();
}

#[tokio::test]
async fn block_lookup_does_not_replace_a_missing_explicit_height_with_latest() {
    let response = call(Request::get("/block?height=1").body(Body::empty()).unwrap()).await;
    assert_eq!(response["error"]["data"], "block (1) not found");
}

#[tokio::test]
async fn wrong_json_rpc_version_and_malformed_json_are_rejected() {
    let wrong_version = call(json_request(json!({
        "jsonrpc": "1.0", "id": 9, "method": "status",
    })))
    .await;
    assert_eq!(wrong_version["error"]["code"], -32600);
    assert!(wrong_version["id"].is_null());

    let malformed = call(
        Request::post("/")
            .header(header::CONTENT_TYPE, "application/json")
            .body(Body::from("{"))
            .unwrap(),
    )
    .await;
    assert_eq!(malformed["error"]["code"], -32700);
}

#[tokio::test]
async fn non_json_http_body_is_an_invalid_rpc_request() {
    let plain = call(Request::post("/").body(Body::from("hello")).unwrap()).await;
    assert_eq!(plain["error"]["code"], -32600);
}

#[tokio::test]
async fn abci_info_reports_the_application_checkpoint() {
    let request = Request::builder()
        .uri("/abci_info")
        .body(Body::empty())
        .unwrap();
    let response = call(request).await;
    assert!(response.get("error").is_none(), "{response}");
    assert_eq!(response["result"]["response"]["version"], "0.1.0");
    assert_eq!(response["result"]["response"]["last_block_height"], "9");
    assert_eq!(
        response["result"]["response"]["last_block_app_hash"],
        "AQI="
    );
}

#[tokio::test]
async fn mempool_count_reports_pending_transactions_without_payloads() {
    let request = Request::builder()
        .uri("/num_unconfirmed_txs")
        .body(Body::empty())
        .unwrap();
    let response = call(request).await;
    assert_eq!(response["result"]["n_txs"], "17", "{response}");
    assert!(response["result"].get("txs").is_none(), "{response}");
}

#[tokio::test]
async fn sync_submissions_wait_in_the_bounded_rpc_queue_during_a_block() {
    use crate::abci::{Application, wire};
    use crate::backend::Backend;
    use crate::config::Genesis;
    use crate::consensus::{Address, PrivateKey, Validator, ValidatorSet};
    use crate::store::Store;
    use prost::Message;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::UnixListener;
    use tokio::sync::{broadcast, mpsc};
    use tokio::task::JoinSet;

    const SUBMISSIONS: u8 = 72;
    let home = tempfile::tempdir().unwrap();
    let socket = home.path().join("abci.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    let server = tokio::spawn(async move {
        let (mut stream, _) = listener.accept().await.unwrap();
        for _ in 0..SUBMISSIONS {
            let length = stream.read_u8().await.unwrap();
            let mut payload = vec![0; usize::from(length)];
            stream.read_exact(&mut payload).await.unwrap();
            assert!(matches!(
                wire::Request::decode(payload.as_slice()).unwrap().value,
                Some(wire::request::Value::CheckTx(_))
            ));
            let response = wire::Response {
                value: Some(wire::response::Value::CheckTx(
                    wire::ResponseCheckTx::default(),
                )),
            };
            stream
                .write_all(&response.encode_length_delimited_to_vec())
                .await
                .unwrap();
        }
    });
    let application = Application::connect(&socket).await.unwrap();
    let public = PrivateKey::from([5; 32]).public_key();
    let genesis = Genesis {
        document: json!({"chain_id": "test"}),
        chain_id: "test".into(),
        time_nanos: 1,
        domain: [0; 32],
        expected_app_hash: None,
        validators: ValidatorSet::new(vec![Validator::new(public, 1)]).unwrap(),
        block_bytes: 4096,
    };
    let (network, _requests) = mpsc::channel(1);
    let (outbound, _relay) = broadcast::channel(1);
    let backend = Arc::new(Backend::new(
        application,
        Store::open(home.path()).unwrap(),
        genesis,
        (
            Address::from_public_key(&public),
            "peer".into(),
            "test".into(),
        ),
        network,
        outbound,
    ));
    let block = backend.app().lock().await;
    let service = router(backend.clone());
    let mut pending = JoinSet::new();
    for index in 0..SUBMISSIONS {
        let service = service.clone();
        let request = json_request(json!({
            "jsonrpc": "2.0", "id": index, "method": "broadcast_tx_sync",
            "params": {"tx": BASE64.encode([index])}
        }));
        pending.spawn(async move { service.oneshot(request).await.unwrap() });
    }
    assert!(
        timeout(Duration::from_millis(100), pending.join_next())
            .await
            .is_err(),
        "a submission was rejected instead of waiting for the application"
    );
    drop(block);
    for _ in 0..SUBMISSIONS {
        let reply = timeout(Duration::from_secs(2), pending.join_next())
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        assert_eq!(reply.status(), StatusCode::OK);
        let payload = to_bytes(reply.into_body(), 8192).await.unwrap();
        let json: Value = serde_json::from_slice(&payload).unwrap();
        assert_eq!(json["result"]["code"], 0, "{json}");
    }
    server.await.unwrap();

    let _block = backend.app().lock().await;
    timeout(
        Duration::from_secs(1),
        backend.admit_peer(bytes::Bytes::from_static(&[0])),
    )
    .await
    .expect("an already admitted peer transaction waited for the application");
}

#[tokio::test]
async fn submission_byte_budget_preserves_capacity_for_smaller_transactions() {
    let rpc = Rpc {
        backend: Arc::new(TestChain::default()),
        admission: Arc::new(Semaphore::new(1)),
        admission_waiters: Arc::new(Semaphore::new(1)),
        admission_bytes: Arc::new(Semaphore::new(3)),
    };
    let oversized = json!({"tx": BASE64.encode("four")});
    let error = rpc
        .dispatch(
            "broadcast_tx_sync",
            oversized.as_object().unwrap(),
            Encoding::Json,
        )
        .await
        .unwrap_err();
    assert_eq!(error.status, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(error.data, "transaction submission byte budget is full");
    let small = json!({"tx": BASE64.encode("ok")});
    let reply = rpc
        .dispatch(
            "broadcast_tx_sync",
            small.as_object().unwrap(),
            Encoding::Json,
        )
        .await
        .unwrap();
    assert_eq!(reply["code"], 0);
}

#[tokio::test]
async fn synchronous_submission_wait_queue_has_a_count_limit() {
    let rpc = Arc::new(Rpc {
        backend: Arc::new(TestChain::default()),
        admission: Arc::new(Semaphore::new(1)),
        admission_waiters: Arc::new(Semaphore::new(1)),
        admission_bytes: Arc::new(Semaphore::new(MAX_PENDING_SUBMISSION_BYTES)),
    });
    let working = rpc.admission.clone().acquire_owned().await.unwrap();
    let queue = rpc.clone();
    let waiter = tokio::spawn(async move {
        let params = json!({"tx": BASE64.encode("ok")});
        queue
            .dispatch(
                "broadcast_tx_sync",
                params.as_object().unwrap(),
                Encoding::Json,
            )
            .await
    });
    timeout(Duration::from_secs(1), async {
        while rpc.admission_waiters.available_permits() != 0 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .expect("the first submission did not enter the wait queue");
    let params = json!({"tx": BASE64.encode("full")});
    let error = rpc
        .dispatch(
            "broadcast_tx_sync",
            params.as_object().unwrap(),
            Encoding::Json,
        )
        .await
        .unwrap_err();
    assert_eq!(error.status, StatusCode::SERVICE_UNAVAILABLE);
    assert_eq!(error.data, "transaction submission wait queue is full");
    drop(working);
    assert_eq!(waiter.await.unwrap().unwrap()["code"], 0);
}
