use std::collections::BTreeMap;
use std::time::Instant;

use axum::body::{Body, to_bytes};
use axum::extract::Request;
use axum::http::{HeaderValue, Method, Uri};
use futures_util::{SinkExt, StreamExt};
use tokio_tungstenite::tungstenite::Message;

use tower::ServiceExt;

use super::*;

#[derive(Default)]
struct TestChain {
    submissions: Option<tokio::sync::mpsc::UnboundedSender<Vec<u8>>>,
    release_admission: Option<Arc<tokio::sync::Notify>>,
    commits: Option<watch::Sender<u64>>,
    // Block and transaction reads wait for a permit here.
    held_reads: Option<Arc<Semaphore>>,
    read_starts: std::sync::Mutex<Vec<Instant>>,
    protocol: Option<crate::protocol::ProtocolInfo>,
    // Size of the transaction in every block, or a small default.
    tx_bytes: usize,
}

impl TestChain {
    async fn stored_read(&self) {
        self.read_starts.lock().unwrap().push(Instant::now());
        if let Some(gate) = &self.held_reads {
            gate.acquire().await.unwrap().forget();
        }
    }
}

impl RpcBackend for TestChain {
    fn committed_heights(&self) -> watch::Receiver<u64> {
        self.commits
            .as_ref()
            .map_or_else(|| watch::channel(0).1, watch::Sender::subscribe)
    }

    async fn status(&self) -> Result<NodeStatus, RpcError> {
        let latest = self.commits.as_ref().map_or(9, |commits| *commits.borrow());
        Ok(NodeStatus {
            chain_id: "xian-rpc-test".into(),
            moniker: "test-validator".into(),
            earliest: Some(block_header()),
            latest: Some(BlockHeader {
                height: latest,
                ..block_header()
            }),
            ..NodeStatus::default()
        })
    }

    async fn protocol_info(&self, height: u64) -> Option<crate::protocol::ProtocolInfo> {
        assert_eq!(height, 9, "the latest committed height");
        self.protocol.clone()
    }

    async fn readiness(&self) -> Result<Value, RpcError> {
        let status = self.status().await?;
        let height = header_height(status.latest.as_ref());
        if height == 0 {
            Err(RpcError::unavailable(
                "consensus has no recent committed block",
            ))
        } else {
            Ok(json!({"height": height.to_string()}))
        }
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
        self.stored_read().await;
        let height = height.unwrap_or(9);
        if height < 9 || height > self.commits.as_ref().map_or(9, |commits| *commits.borrow()) {
            return Ok(None);
        }
        Ok(Some(Block {
            height,
            hash: [1; 32],
            time: "2026-12-07T04:12:34.123Z".into(),
            previous_hash: Some([2; 32]),
            previous_app_hash: vec![3; 32],
            app_hash: vec![4; 32],
            proposer_address: "05".repeat(20),
            txs: vec![match self.tx_bytes {
                0 => b"7b7d".to_vec(),
                size => vec![b'x'; size],
            }],
            evidence: vec![],
            tx_results: vec![execution_result()],
            events: vec![json!({"type": "block", "attributes": []})],
            validator_updates: vec![],
        }))
    }

    async fn signed_header(&self, height: Option<u64>) -> Result<Option<Value>, RpcError> {
        Ok(self.block(height).await?.map(|block| {
            json!({
                "header": block.rpc_header("xian-rpc-test"),
                "commit": {
                    "height": block.height.to_string(),
                    "block_id": {"hash": hash_hex(block.hash)},
                    "malachite": {"certificate": "AQID"},
                },
            })
        }))
    }

    async fn transaction(&self, hash: [u8; 32]) -> Result<Option<Tx>, RpcError> {
        self.stored_read().await;
        let latest = self.commits.as_ref().map_or(9, |commits| *commits.borrow());
        let (height, bytes) = if hash == hash_bytes(b"new") && latest >= 10 {
            (10, b"new".to_vec())
        } else if hash == hash_bytes(b"7b7d") {
            (9, b"7b7d".to_vec())
        } else {
            return Ok(None);
        };
        Ok(Some(Tx {
            height,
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

fn transfer(from: &str, to: &str) -> Value {
    json!({"type":"transfer","attributes":[
        {"key":"contract","value":"currency","index":true},
        {"key":"signer","value":"alice","index":true},
        {"key":"caller","value":"alice","index":true},
        {"key":"from","value":from,"index":true},
        {"key":"to","value":to,"index":true},
        {"key":"token.id","value":"42","index":true},
        {"key":"amount","value":"5","index":false}
    ]})
}

fn execution_result() -> ExecutionResult {
    ExecutionResult {
        data: b"{}".to_vec(),
        gas_used: 11,
        events: vec![
            json!({"type":"StateChange","attributes":[{"key":"contract","value":"currency","index":false}]}),
            transfer("alice", "bob"),
            transfer("carol", "dave"),
            transfer("bob", "dave"),
        ],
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
    assert_eq!(results["txs_results"][0]["events"][1]["type"], "transfer");
    assert_eq!(results["finalize_block_events"][0]["type"], "block");
}

#[tokio::test]
async fn committed_pages_resume_in_order_across_coalesced_commits() {
    let commits = watch::Sender::new(9);
    let rpc = Rpc::new(Arc::new(TestChain {
        commits: Some(commits.clone()),
        ..TestChain::default()
    }));
    let response = call(
        Request::get("/committed_blocks?after_height=8")
            .body(Body::empty())
            .unwrap(),
    )
    .await;
    let first = &response["result"];
    assert_eq!(
        first["blocks"][0]["block"]["header"]["app_hash"],
        "03".repeat(32)
    );
    assert_eq!(
        first["blocks"][0]["block_results"]["app_hash"],
        BASE64.encode([4; 32])
    );
    assert_eq!(first["next_after_height"], "9");

    let wait = async {
        let params = json!({"after_height": 9, "limit": 2, "wait_ms": 1000});
        rpc.committed_blocks(params.as_object().unwrap())
            .await
            .unwrap()
    };
    let publish = async {
        tokio::task::yield_now().await;
        commits.send_replace(11);
    };
    let (page, ()) = tokio::join!(wait, publish);
    assert_eq!(page["next_after_height"], "11");
    assert_eq!(page["blocks"][0]["block_results"]["height"], "10");
    assert_eq!(page["blocks"][1]["block_results"]["height"], "11");
    let tail = json!({"after_height": 11, "wait_ms": 1});
    let page = rpc
        .committed_blocks(tail.as_object().unwrap())
        .await
        .unwrap();
    assert_eq!(page["next_after_height"], "11");
    assert_eq!(page["blocks"], json!([]));
    for invalid in [
        json!({"after_height":12}),
        json!({"after_height":7}),
        json!({"limit":5}),
    ] {
        assert_eq!(
            rpc.committed_blocks(invalid.as_object().unwrap())
                .await
                .unwrap_err()
                .code,
            -32602
        );
    }
}

#[tokio::test]
async fn commit_waiter_seeks_index_only_after_notifications() {
    let commits = watch::Sender::new(9);
    let rpc = Rpc::new(Arc::new(TestChain {
        commits: Some(commits.clone()),
        ..TestChain::default()
    }));
    let hash = hash_bytes(b"new");
    let wait = async {
        timeout(Duration::from_secs(1), rpc.wait_for_tx(hash))
            .await
            .unwrap()
            .unwrap()
    };
    let publish = async {
        tokio::task::yield_now().await;
        commits.send_replace(10);
    };
    let (receipt, ()) = tokio::join!(wait, publish);
    assert_eq!(receipt.height, 10);
    assert_eq!(receipt.result, execution_result());
}

#[tokio::test]
async fn websocket_publishes_new_commits_to_existing_clients_in_subscription_order() {
    let commits = watch::Sender::new(9);
    let backend = Arc::new(TestChain {
        commits: Some(commits.clone()),
        ..TestChain::default()
    });
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("ws://{}/websocket", listener.local_addr().unwrap());
    let server = tokio::spawn(serve(listener, backend));

    let (mut socket, _) = tokio_tungstenite::connect_async(url).await.unwrap();
    for (id, query) in [
        (1, "xian.event='NewBlock'"),
        (2, "xian.event='Tx' AND transfer.contract='currency'"),
        (3, "xian.event='Tx' AND transfer.contract='other'"),
        (
            4,
            "xian.event='Tx' AND transfer.contract='currency' AND transfer.to='dave'",
        ),
        (
            5,
            "xian.event='Tx' AND transfer.contract='currency' AND transfer.from='alice' AND transfer.to='dave'",
        ),
        (
            6,
            "xian.event='Tx' AND transfer.contract='currency' AND transfer.amount='5'",
        ),
        (
            7,
            "xian.event='Tx' AND transfer.contract='currency' AND transfer.from='carol' AND transfer.to='dave' AND transfer.'token.id'='42'",
        ),
    ] {
        let command =
            json!({"jsonrpc": "2.0", "id": id, "method": "subscribe", "params": {"query": query}});
        socket
            .send(Message::Text(command.to_string().into()))
            .await
            .unwrap();
        let ack = socket_reply(&mut socket).await;
        assert_eq!(ack["id"], id);
        assert_eq!(ack["result"], json!({}));
    }
    for suffix in [
        " AND transfer.to='bob' OR transfer.to='dave'",
        " AND transfer.to='bob' AND transfer.to='dave'",
        " AND transfer.contract='other'",
        " AND other.to='alice'",
        " AND transfer.to='unterminated",
        " AND transfer.to=3",
        " AND transfer.a='' AND transfer.b='' AND transfer.c='' AND transfer.d=''",
    ] {
        let query = format!("xian.event='Tx' AND transfer.contract='currency'{suffix}");
        let command = json!({"jsonrpc":"2.0","id":9,"method":"subscribe","params":{"query":query}});
        socket
            .send(Message::Text(command.to_string().into()))
            .await
            .unwrap();
        assert_eq!(
            socket_reply(&mut socket).await["error"]["code"],
            -32602,
            "{suffix}"
        );
    }
    commits.send_replace(11);
    for height in ["10", "11"] {
        let new_block = socket_reply(&mut socket).await;
        assert_eq!(new_block["result"]["data"]["type"], "xian/event/NewBlock");
        assert_eq!(new_block["result"]["events"]["xian.event"][0], "NewBlock");
        assert_eq!(new_block["id"], 1);
        assert_eq!(
            new_block["result"]["data"]["value"]["block"]["header"]["height"],
            height
        );
        let transaction = socket_reply(&mut socket).await;
        assert_eq!(transaction["result"]["data"]["type"], "xian/event/Tx");
        assert_eq!(transaction["result"]["events"]["xian.event"][0], "Tx");
        assert_eq!(transaction["id"], 2);
        assert_eq!(
            transaction["result"]["data"]["value"]["TxResult"]["result"]["data"],
            "e30=" // The execution receipt contains the bytes of {}.
        );
        assert_eq!(
            transaction["result"]["data"]["value"]["TxResult"]["height"],
            height
        );
        assert_eq!(
            transaction["result"]["events"]["tx.hash"][0],
            hash_hex(hash_bytes(b"7b7d"))
        );
        let mut matches = BTreeMap::new();
        for _ in 0..2 {
            let tx = socket_reply(&mut socket).await;
            matches.insert(
                tx["id"].as_u64().unwrap(),
                tx["result"]["data"]["value"]["TxResult"]["matchedEventIndexes"].clone(),
            );
        }
        assert_eq!(
            matches,
            BTreeMap::from([(4, json!([1, 2])), (7, json!([1]))])
        );
    }
    socket.close(None).await.unwrap();
    server.abort();
}

#[tokio::test]
async fn a_subscriber_that_stops_answering_frees_its_connection() {
    let chain = TestChain {
        commits: Some(watch::Sender::new(9)),
        ..TestChain::default()
    };
    let rpc = Arc::new(Rpc {
        ping_interval: Duration::from_millis(100),
        ..Rpc::new(Arc::new(chain))
    });
    let service = Router::new()
        .route("/websocket", get(events::upgrade::<TestChain>))
        .with_state(rpc.clone());
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("ws://{}/websocket", listener.local_addr().unwrap());
    let server = tokio::spawn(axum::serve(listener, service).into_future());
    let (_vanished, _) = tokio_tungstenite::connect_async(&url).await.unwrap();
    let (mut quiet, _) = tokio_tungstenite::connect_async(&url).await.unwrap();

    // Reading a ping answers it. The quiet client never sends anything else.
    let listening = timeout(Duration::from_secs(2), async {
        while let Some(Ok(message)) = quiet.next().await {
            assert!(message.is_ping(), "{message:?}");
        }
    });
    assert!(listening.await.is_err(), "a listening client was dropped");
    assert_eq!(
        rpc.subscribers.available_permits(),
        events::MAX_CONNECTIONS - 1
    );
    server.abort();
}

#[tokio::test]
async fn a_subscriber_answers_its_pings_after_the_node_was_busy() {
    let commits = watch::Sender::new(9);
    let chain = TestChain {
        commits: Some(commits.clone()),
        ..TestChain::default()
    };
    let rpc = Arc::new(Rpc {
        ping_interval: Duration::from_millis(100),
        ..Rpc::new(Arc::new(chain))
    });
    let service = Router::new()
        .route("/websocket", get(events::upgrade::<TestChain>))
        .with_state(rpc.clone());
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("ws://{}/websocket", listener.local_addr().unwrap());
    let server = tokio::spawn(axum::serve(listener, service).into_future());
    let (mut socket, _) = tokio_tungstenite::connect_async(&url).await.unwrap();
    let command = json!({"jsonrpc": "2.0", "id": 1, "method": "subscribe",
        "params": {"query": "xian.event='NewBlock'"}});
    socket
        .send(Message::Text(command.to_string().into()))
        .await
        .unwrap();
    assert_eq!(socket_reply(&mut socket).await["result"], json!({}));

    // Other subscribers hold every publishing place while several pings fall due.
    let places = rpc
        .publishers
        .acquire_many(events::MAX_PUBLISHERS as u32)
        .await
        .unwrap();
    commits.send_replace(10);
    tokio::time::sleep(Duration::from_millis(450)).await;
    drop(places);

    let mut blocks = 0;
    let listening = timeout(Duration::from_secs(1), async {
        while let Some(Ok(message)) = socket.next().await {
            blocks += usize::from(message.is_text());
        }
    });
    assert!(listening.await.is_err(), "an answering client was dropped");
    assert_eq!(blocks, 1);
    server.abort();
}

async fn socket_reply(
    socket: &mut (impl StreamExt<Item = Result<Message, tokio_tungstenite::tungstenite::Error>> + Unpin),
) -> Value {
    let frame = timeout(Duration::from_secs(2), socket.next())
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    serde_json::from_str(frame.to_text().unwrap()).unwrap()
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
async fn stored_block_reads_share_one_bounded_set_of_slots_with_commits() {
    let gate = Arc::new(Semaphore::new(0));
    let rpc = Arc::new(Rpc::new(Arc::new(TestChain {
        held_reads: Some(gate.clone()),
        ..TestChain::default()
    })));
    let block = json!({"height": "9"});
    let tx = json!({"hash": BASE64.encode(hash_bytes(b"7b7d"))});
    let request = |method: &'static str| {
        let params = if method == "tx" { &tx } else { &block };
        let (rpc, params) = (rpc.clone(), params.as_object().unwrap().clone());
        async move { rpc.dispatch(method, &params, Encoding::Json).await }
    };
    let held: Vec<_> = ["block", "block_results", "tx"]
        .into_iter()
        .cycle()
        .take(MAX_FEED_REQUESTS)
        .map(|method| tokio::spawn(request(method)))
        .collect();
    tokio::time::timeout(Duration::from_secs(5), async {
        while rpc.feed_requests.available_permits() > 0 {
            tokio::task::yield_now().await;
        }
    })
    .await
    .expect("every held block or transaction read holds a slot");
    let started = rpc.backend.read_starts.lock().unwrap().len();
    assert_eq!(started, MAX_BLOCK_READS, "reads that hold blocks in memory");
    for method in [
        "block",
        "block_results",
        "tx",
        "commit",
        "committed_blocks",
        "blockchain",
        "validators",
    ] {
        let refused = tokio::time::timeout(Duration::from_secs(5), request(method))
            .await
            .unwrap_or_else(|_| panic!("{method} queued behind {MAX_FEED_REQUESTS} reads"));
        let error = refused.expect_err(method);
        assert_eq!(error.status, StatusCode::SERVICE_UNAVAILABLE, "{method}");
        assert_eq!(error.data, "too many pending committed block requests");
    }
    gate.add_permits(MAX_FEED_REQUESTS);
    for read in held {
        assert!(read.await.unwrap().is_ok());
    }
    gate.add_permits(1);
    assert!(request("block").await.is_ok());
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
            ..TestChain::default()
        }),
        admission: Arc::new(Semaphore::new(1)),
        admission_waiters: Arc::new(Semaphore::new(1)),
        admission_bytes: Arc::new(Semaphore::new(MAX_PENDING_SUBMISSION_BYTES)),
        commit_waiters: Semaphore::new(MAX_COMMIT_WAITERS),
        feed_requests: Semaphore::new(MAX_FEED_REQUESTS),
        block_reads: Semaphore::new(MAX_BLOCK_READS),
        publishers: Semaphore::new(events::MAX_PUBLISHERS),
        subscribers: Arc::new(Semaphore::new(events::MAX_CONNECTIONS)),
        ping_interval: events::PING_INTERVAL,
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
async fn readiness_reports_the_committed_height() {
    let response = call(Request::get("/ready").body(Body::empty()).unwrap()).await;
    assert_eq!(response["result"]["height"], "9");

    let response = router(Arc::new(TestChain {
        commits: Some(watch::Sender::new(0)),
        ..TestChain::default()
    }))
    .oneshot(Request::get("/ready").body(Body::empty()).unwrap())
    .await
    .unwrap();
    assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
}

#[tokio::test]
async fn committed_header_lookup_preserves_explicit_height_and_wallet_shape() {
    let response = call(
        Request::get("/commit?height=9")
            .body(Body::empty())
            .unwrap(),
    )
    .await;
    let signed = &response["result"]["signed_header"];
    assert_eq!(signed["header"]["chain_id"], "xian-rpc-test");
    assert_eq!(signed["header"]["height"], "9");
    assert_eq!(signed["header"]["app_hash"], "03".repeat(32));
    assert_eq!(signed["header"]["last_block_id"]["hash"], "02".repeat(32));
    assert_eq!(signed["commit"]["height"], "9");
    assert_eq!(signed["commit"]["block_id"]["hash"], "01".repeat(32));
    assert_eq!(signed["commit"]["malachite"]["certificate"], "AQID");
    assert!(signed["commit"].get("signatures").is_none());

    let missing = call(
        Request::get("/commit?height=8")
            .body(Body::empty())
            .unwrap(),
    )
    .await;
    assert_eq!(missing["error"]["data"], "commit (8) not found");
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
async fn sync_submissions_overlap_execution_but_wait_through_publication() {
    use crate::abci::{Application, wire};
    use crate::backend::Backend;
    use crate::config::Genesis;
    use crate::consensus::{PrivateKey, Validator, ValidatorSet, XianSigner};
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
        let length = stream.read_u8().await.unwrap();
        let mut frame = vec![0; usize::from(length)];
        stream.read_exact(&mut frame).await.unwrap();
        let Some(wire::request::Value::Open(open)) =
            wire::Request::decode(frame.as_slice()).unwrap().value
        else {
            panic!("missing consensus open")
        };
        assert_eq!(open.role, wire::Role::Consensus as i32);
        stream
            .write_all(
                &wire::Response {
                    value: Some(wire::response::Value::Open(open)),
                }
                .encode_length_delimited_to_vec(),
            )
            .await
            .unwrap();
        let (mut stream, _) = listener.accept().await.unwrap();
        for expected in 0..=SUBMISSIONS {
            let length = stream.read_u8().await.unwrap();
            let mut payload = vec![0; usize::from(length)];
            stream.read_exact(&mut payload).await.unwrap();
            let request = wire::Request::decode(payload.as_slice()).unwrap().value;
            let response = wire::Response {
                value: Some(match request {
                    Some(wire::request::Value::Open(open)) if expected == 0 => {
                        assert_eq!(open.role, wire::Role::Admission as i32);
                        wire::response::Value::Open(open)
                    }
                    Some(wire::request::Value::CheckTx(_)) if expected != 0 => {
                        wire::response::Value::CheckTx(wire::ResponseCheckTx::default())
                    }
                    _ => panic!("unexpected application frame: {request:?}"),
                }),
            };
            stream
                .write_all(&response.encode_length_delimited_to_vec())
                .await
                .unwrap();
        }
    });
    let application = Application::connect(&socket).await.unwrap();
    let signer = XianSigner::new([0; 32], PrivateKey::from([5; 32]));
    let public = signer.public_key().clone();
    let genesis = Genesis {
        document: json!({"chain_id": "test"}),
        chain_id: "test".into(),
        time_nanos: 1,
        domain: [0; 32],
        expected_app_hash: [0; 32],
        validators: ValidatorSet::new(vec![Validator::new(public, 1)]).unwrap(),
        block_bytes: 4096,
        evidence_bytes: 4096,
    };
    let (network, _requests) = mpsc::channel(1);
    let (outbound, _relay) = broadcast::channel(1);
    let admission = application.admission().await.unwrap();
    let backend = Arc::new(Backend::new(
        application,
        admission,
        Store::open(home.path()).unwrap(),
        genesis,
        (Some(&signer), "peer".into(), "test".into()),
        network,
        outbound,
    ));
    let _executing = backend.app("test").await;
    let publishing = backend.pause_admission().await;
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
    drop(publishing);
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

    let _publication = backend.pause_admission().await;
    timeout(
        Duration::from_secs(1),
        backend.admit_peer(bytes::Bytes::from_static(&[0]).into()),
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
        ..Rpc::new(Arc::new(TestChain::default()))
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
        ..Rpc::new(Arc::new(TestChain::default()))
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

#[tokio::test]
async fn empty_octet_stream_post_keeps_wallet_query_parameters() {
    // aiohttp sends this content type even when a POST has no body.
    let request = Request::post("/abci_query?path=%22/matrict/status%22")
        .header(header::CONTENT_TYPE, "application/octet-stream")
        .body(Body::empty())
        .unwrap();
    let result = call(request).await;
    assert_eq!(
        result["result"]["response"]["value"],
        BASE64.encode("/matrict/status")
    );
}

#[tokio::test]
async fn binary_broadcast_preserves_exact_bytes_and_json_rpc_results() {
    for mode in ["sync", "async", "commit"] {
        let method = format!("broadcast_tx_{mode}");
        // The test backend has a committed receipt for 7b7d only.
        let bytes: &'static [u8] = if mode == "commit" {
            b"7b7d"
        } else {
            b"XIAN\x01\x00\xff"
        };
        let request = Request::builder()
            .method(Method::POST)
            .uri(format!("/{method}"))
            .header(header::CONTENT_TYPE, "application/octet-stream")
            .body(axum::body::Body::from(bytes))
            .unwrap();
        let binary = call(request).await;
        let json = call(json_request(json!({"jsonrpc":"2.0","id":1,"method":method,
            "params":{"tx":BASE64.encode(bytes)}})))
        .await;
        assert_eq!(binary["result"]["hash"], hash_hex(hash_bytes(bytes)));
        assert_eq!(binary["result"], json["result"]);
    }
}

#[tokio::test]
async fn binary_broadcast_rejects_empty_or_ambiguous_submissions() {
    for (url, body) in [
        ("/broadcast_tx_sync", ""),
        ("/broadcast_tx_sync?tx=bad", "bytes"),
        ("/status", "bytes"),
    ] {
        let request = Request::post(url)
            .header(header::CONTENT_TYPE, "application/octet-stream")
            .body(Body::from(body))
            .unwrap();
        assert!(call(request).await["error"].is_object());
    }
}

#[tokio::test]
async fn status_distinguishes_a_replica_from_a_stalled_validator() {
    let response = call(Request::get("/status").body(Body::empty()).unwrap()).await;
    assert_eq!(
        response["result"]["signing"],
        json!({
            "mode":"replica", "expected":false, "session_up":false, "expected_since_height":0,
            "last_prevote_height":0, "last_precommit_height":0, "failures_total":0
        })
    );
}

#[tokio::test]
async fn signer_metrics_share_one_openmetrics_document_with_consensus() {
    let service = metrics_router(Arc::new(TestChain::default()));
    let response = service
        .oneshot(Request::get("/metrics").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    let bytes = to_bytes(response.into_body(), MAX_BODY_BYTES)
        .await
        .unwrap();
    let output = std::str::from_utf8(&bytes).unwrap();
    for line in [
        "xian_validator_head_height 9",
        "xian_validator_catching_up 0",
        "xian_validator_expected 0",
        "xian_validator_expected_since_height 0",
        "xian_validator_last_prevote_height 0",
        "xian_validator_last_precommit_height 0",
        "xian_validator_remote 0",
        "xian_validator_session_up 0",
        "# TYPE xian_validator_signing_failures counter",
        "xian_validator_signing_failures_total 0",
        "# EOF",
    ] {
        assert_eq!(output.lines().filter(|l| *l == line).count(), 1, "{line}");
    }
    let mut families = 0;
    for line in output
        .lines()
        .filter(|s| s.starts_with("# TYPE xian_validator_"))
    {
        let name = line.split_whitespace().nth(2).unwrap();
        let prefix = format!("# HELP {name} ");
        assert!(
            output.lines().any(|s| s
                .strip_prefix(&prefix)
                .is_some_and(|text| !text.trim().is_empty())),
            "{name}"
        );
        families += 1;
    }
    assert_eq!(families, 9);
    assert_eq!(output.lines().last(), Some("# EOF"));
}

#[tokio::test]
async fn store_integrity_failures_are_one_counter_family_labelled_by_reader() {
    let service = metrics_router(Arc::new(TestChain::default()));
    let response = service
        .oneshot(Request::get("/metrics").body(Body::empty()).unwrap())
        .await
        .unwrap();
    let bytes = to_bytes(response.into_body(), MAX_BODY_BYTES)
        .await
        .unwrap();
    let output = std::str::from_utf8(&bytes).unwrap();
    let family = "xian_store_integrity_failures";
    assert!(output.contains(&format!("# HELP {family} Stored block rows refused")));
    assert!(output.contains(&format!("# TYPE {family} counter\n")));
    for reader in ["rpc", "sync", "prune", "evidence"] {
        let sample = format!("{family}_total{{reader=\"{reader}\"}} ");
        let samples: Vec<_> = output.lines().filter(|l| l.starts_with(&sample)).collect();
        assert_eq!(samples.len(), 1, "{reader}");
        assert!(
            samples[0][sample.len()..].parse::<u64>().is_ok(),
            "{reader}"
        );
    }
    assert_eq!(output.lines().last(), Some("# EOF"));
}

fn upgrade_pending() -> TestChain {
    let status = br#"{"committed_height":9,"next_height":10,"next_upgrade":{"from_height":20000,"proposal_id":7,"protocol":2,"supported":false},"protocol":1,"stop":null,"supported":true,"supported_protocols":[1],"upgrade_required":true}"#;
    TestChain {
        protocol: Some(crate::protocol::ProtocolInfo::from_query(0, "dict", status).unwrap()),
        ..TestChain::default()
    }
}

async fn read(service: Router, path: &str) -> String {
    let response = service
        .oneshot(Request::get(path).body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    let bytes = to_bytes(response.into_body(), MAX_BODY_BYTES)
        .await
        .unwrap();
    String::from_utf8(bytes.to_vec()).unwrap()
}

#[tokio::test]
async fn status_reports_the_application_protocol_schedule() {
    let output = read(router(Arc::new(upgrade_pending())), "/status").await;
    let status: Value = serde_json::from_str(&output).unwrap();
    assert_eq!(
        status["result"]["protocol_info"],
        json!({"protocol":1,"supported_protocols":[1],
               "next_upgrade_height":"20000","next_upgrade_protocol":2,
               "next_upgrade_supported":false,"upgrade_required":true})
    );
    let unknown = call(Request::get("/status").body(Body::empty()).unwrap()).await;
    assert!(unknown["result"]["protocol_info"].is_null());
    assert!(unknown["result"].get("protocol_info").is_some());
}

#[tokio::test]
async fn status_names_the_release_the_node_was_built_from() {
    let status = call(Request::get("/status").body(Body::empty()).unwrap()).await;
    let source = include_str!("../../../src/abci/__init__.py");
    let version = status["result"]["node_info"]["version"].as_str().unwrap();
    let release = version.strip_prefix("xian-malachite/").unwrap();
    assert!(
        source.contains(&format!("__version__ = \"{release}\"")),
        "{version}"
    );
}

#[tokio::test]
async fn protocol_gauges_follow_the_application_schedule() {
    let output = read(metrics_router(Arc::new(upgrade_pending())), "/metrics").await;
    for line in [
        "xian_protocol 1",
        "xian_protocol_upgrade_height 20000",
        "xian_protocol_upgrade_supported 0",
        "# TYPE xian_protocol gauge",
    ] {
        assert_eq!(output.lines().filter(|l| *l == line).count(), 1, "{line}");
    }
    assert_eq!(output.lines().last(), Some("# EOF"));
    // Without an application answer the gauges are absent, not zero.
    let output = read(metrics_router(Arc::new(TestChain::default())), "/metrics").await;
    assert!(!output.contains("xian_protocol"));
}

#[tokio::test]
async fn requests_take_only_a_few_flat_parameters() {
    let send = |id: Value, params: Value| {
        call(json_request(
            json!({"jsonrpc": "2.0", "id": id, "method": "health", "params": params}),
        ))
    };
    let flat = json!({"a": 1, "b": -1, "c": 1.5, "d": "x", "e": null, "f": true, "height": "9"});
    assert_eq!(send(json!(4), flat).await["result"], json!({}));
    let many: serde_json::Map<_, _> = (0..17).map(|n| (n.to_string(), json!(n))).collect();
    let form = Request::post("/health")
        .header(header::CONTENT_TYPE, "application/x-www-form-urlencoded")
        .body(Body::from(
            (0..17).map(|n| format!("{n}=x&")).collect::<String>(),
        ))
        .unwrap();
    for refused in [
        send(json!(4), json!({"x": [0]})).await,
        send(json!(4), json!({"x": {}})).await,
        send(json!([0]), json!({})).await,
        send(json!(4), Value::Object(many)).await,
        call(form).await,
    ] {
        assert!(refused["error"]["code"].is_number(), "{refused}");
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn few_subscribers_hold_a_converted_block_at_the_same_time() {
    let commits = watch::Sender::new(9);
    let backend = Arc::new(TestChain {
        commits: Some(commits.clone()),
        tx_bytes: 1024 * 1024,
        ..TestChain::default()
    });
    // Fixed small buffers on both ends: a block never fits, on any system.
    let small_socket = || {
        let socket = tokio::net::TcpSocket::new_v4().unwrap();
        socket.set_send_buffer_size(16 * 1024).unwrap();
        socket.set_recv_buffer_size(16 * 1024).unwrap();
        socket
    };
    let listener = small_socket();
    listener.bind("127.0.0.1:0".parse().unwrap()).unwrap();
    let listener = listener.listen(16).unwrap();
    let address = listener.local_addr().unwrap();
    let url = format!("ws://{address}/websocket");
    let server = tokio::spawn(serve(listener, Arc::clone(&backend)));
    // These clients read their subscription reply and then nothing.
    let mut sockets = Vec::new();
    for _ in 0..12 {
        let stream = small_socket().connect(address).await.unwrap();
        let (mut socket, _) = tokio_tungstenite::client_async(&url, stream).await.unwrap();
        let command = json!({"jsonrpc": "2.0", "id": 1, "method": "subscribe",
            "params": {"query": "xian.event='NewBlock'"}});
        socket
            .send(Message::Text(command.to_string().into()))
            .await
            .unwrap();
        assert_eq!(socket_reply(&mut socket).await["result"], json!({}));
        sockets.push(socket);
    }
    commits.send_replace(10);
    let starts = timeout(Duration::from_secs(60), async {
        loop {
            let starts = backend.read_starts.lock().unwrap().clone();
            if starts.len() == sockets.len() {
                return starts;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    })
    .await
    .expect("a dropped subscriber frees its place for the next one");
    // A place is free only once a client that does not read has been dropped.
    for (holder, next) in starts.iter().zip(&starts[events::MAX_PUBLISHERS..]) {
        let waited = next.duration_since(*holder);
        assert!(waited >= events::SEND_TIMEOUT, "waited only {waited:?}");
    }
    server.abort();
}
