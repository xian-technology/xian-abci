use std::collections::BTreeMap;

use axum::extract::ws::{Message, WebSocket, WebSocketUpgrade};
use axum::response::{IntoResponse, Response};

use super::*;

pub(super) const MAX_CONNECTIONS: usize = 64;
const MAX_SUBSCRIPTIONS: usize = 32;
const MAX_REQUEST_BYTES: usize = 4_096;
const MAX_LAG_BLOCKS: u64 = 64;
const SEND_TIMEOUT: Duration = Duration::from_secs(2);

pub(super) async fn upgrade<B: RpcBackend>(
    State(rpc): State<Arc<Rpc<B>>>,
    socket: WebSocketUpgrade,
) -> Response {
    let Ok(connection) = rpc.subscribers.clone().try_acquire_owned() else {
        return RpcError::unavailable("too many websocket connections")
            .reply(Value::Null)
            .into_response();
    };
    socket
        .max_message_size(MAX_REQUEST_BYTES)
        .max_frame_size(MAX_REQUEST_BYTES)
        .on_upgrade(move |mut socket| async move {
            let _connection = connection;
            if let Err(error) = serve(&rpc, &mut socket).await {
                tracing::debug!(?error, "websocket subscription ended");
            }
        })
}

#[derive(Debug, PartialEq)]
enum Filter {
    NewBlock,
    Tx,
    Contract { event: String, contract: String },
}

impl Filter {
    fn parse(query: &str) -> Result<Self, RpcError> {
        match query {
            "xian.event='NewBlock'" => return Ok(Self::NewBlock),
            "xian.event='Tx'" => return Ok(Self::Tx),
            _ => {}
        }
        if let Some((event, contract)) = query
            .strip_prefix("xian.event='Tx' AND ")
            .and_then(|predicate| predicate.split_once(".contract="))
            .and_then(|(event, contract)| {
                Some((event, contract.strip_prefix('\'')?.strip_suffix('\'')?))
            })
            && !event.is_empty()
            && !contract.is_empty()
            && !contract.contains('\'')
        {
            return Ok(Self::Contract {
                event: event.into(),
                contract: contract.into(),
            });
        }
        Err(RpcError::invalid("unsupported event subscription query"))
    }

    fn matches_tx(&self, result: &ExecutionResult) -> bool {
        match self {
            Self::NewBlock => false,
            Self::Tx => true,
            Self::Contract { event, contract } => result.events.iter().any(|entry| {
                entry["type"].as_str() == Some(event)
                    && entry["attributes"].as_array().is_some_and(|attributes| {
                        attributes.iter().any(|attribute| {
                            attribute["key"] == "contract"
                                && attribute["value"].as_str() == Some(contract)
                        })
                    })
            }),
        }
    }
}

struct Subscription {
    id: Value,
    filter: Filter,
    after_height: u64,
}

async fn serve<B: RpcBackend>(rpc: &Rpc<B>, socket: &mut WebSocket) -> Result<(), RpcError> {
    let mut commits = rpc.backend.committed_heights();
    let mut subscriptions = BTreeMap::new();
    let mut cursor = 0;
    let chain_id = rpc.backend.status().await?.chain_id;

    loop {
        let latest = *commits.borrow_and_update();
        if !subscriptions.is_empty() && latest > cursor {
            if latest - cursor > MAX_LAG_BLOCKS {
                return Err(RpcError::unavailable("event subscriber fell behind"));
            }
            let next_height = cursor + 1;
            let block = rpc.published_block(next_height).await?;
            timeout(
                SEND_TIMEOUT,
                publish(socket, &subscriptions, &block, &chain_id),
            )
            .await
            .map_err(|_| RpcError::unavailable("event subscriber could not keep up"))??;
            cursor = next_height;
            continue;
        }

        tokio::select! {
            message = socket.recv() => match message {
                Some(Ok(Message::Text(text))) => {
                    let was_empty = subscriptions.is_empty();
                    let height = *commits.borrow();
                    command(socket, &text, &mut subscriptions, height).await?;
                    if was_empty {
                        cursor = height;
                    }
                }
                Some(Ok(Message::Close(_))) | Some(Err(_)) | None => return Ok(()),
                _ => {}
            },
            changed = committed::next_commit(&mut commits) => changed?,
        }
    }
}

async fn command(
    socket: &mut WebSocket,
    message: &str,
    subscriptions: &mut BTreeMap<String, Subscription>,
    height: u64,
) -> Result<(), RpcError> {
    let request = match serde_json::from_str::<JsonRequest>(message) {
        Ok(request) if request.jsonrpc == "2.0" && valid_id(&request.id) => request,
        _ => {
            return send_reply(
                socket,
                Value::Null,
                Err(RpcError::new(
                    -32600,
                    "Invalid request",
                    "expected a JSON-RPC 2.0 request",
                )),
            )
            .await;
        }
    };
    let result = update_subscriptions(&request, subscriptions, height).map(|()| json!({}));
    send_reply(socket, request.id, result).await
}

fn update_subscriptions(
    request: &JsonRequest,
    subscriptions: &mut BTreeMap<String, Subscription>,
    height: u64,
) -> Result<(), RpcError> {
    match request.method.as_str() {
        "subscribe" | "unsubscribe" => {
            let query = text_param(&request.params, "query")?
                .ok_or_else(|| RpcError::invalid("subscription query is required"))?;
            if request.method == "unsubscribe" {
                subscriptions.remove(&query);
                return Ok(());
            }
            let filter = Filter::parse(&query)?;
            if !subscriptions.contains_key(&query) && subscriptions.len() >= MAX_SUBSCRIPTIONS {
                return Err(RpcError::unavailable("too many event subscriptions"));
            }
            subscriptions.insert(
                query,
                Subscription {
                    id: request.id.clone(),
                    filter,
                    after_height: height,
                },
            );
        }
        "unsubscribe_all" => subscriptions.clear(),
        _ => return Err(RpcError::unknown(&request.method)),
    }
    Ok(())
}

async fn publish(
    socket: &mut WebSocket,
    subscriptions: &BTreeMap<String, Subscription>,
    block: &Block,
    chain_id: &str,
) -> Result<(), RpcError> {
    for (query, subscription) in subscriptions {
        if block.height <= subscription.after_height {
            continue;
        }
        if subscription.filter == Filter::NewBlock {
            let value = block.rpc_block(chain_id);
            send_event(
                socket,
                &subscription.id,
                query,
                "NewBlock",
                value,
                json!({"xian.event": ["NewBlock"]}),
            )
            .await?;
            continue;
        }
        for (index, (bytes, result)) in block.txs.iter().zip(&block.tx_results).enumerate() {
            if !subscription.filter.matches_tx(result) {
                continue;
            }
            let value = json!({"TxResult": {
                "height": block.height.to_string(), "index": index, "tx": BASE64.encode(bytes),
                "result": result.rpc_value(),
            }});
            let events = json!({"xian.event": ["Tx"], "tx.hash": [hash_hex(hash_bytes(bytes))], "tx.height": [block.height.to_string()]});
            send_event(socket, &subscription.id, query, "Tx", value, events).await?;
        }
    }
    Ok(())
}

async fn send_event(
    socket: &mut WebSocket,
    id: &Value,
    query: &str,
    kind: &str,
    value: Value,
    events: Value,
) -> Result<(), RpcError> {
    send_reply(
        socket,
        id.clone(),
        Ok(json!({
            "query": query,
            "data": {"type": format!("xian/event/{kind}"), "value": value},
            "events": events,
        })),
    )
    .await
}

async fn send_reply(
    socket: &mut WebSocket,
    id: Value,
    result: Result<Value, RpcError>,
) -> Result<(), RpcError> {
    let (_, Json(body)) = reply(id, result);
    timeout(
        SEND_TIMEOUT,
        socket.send(Message::Text(body.to_string().into())),
    )
    .await
    .map_err(|_| RpcError::unavailable("websocket send timed out"))?
    .map_err(|_| RpcError::unavailable("websocket is closed"))
}
