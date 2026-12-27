use std::collections::BTreeMap;

use axum::extract::ws::{Message, WebSocket, WebSocketUpgrade};
use axum::response::{IntoResponse, Response};
use tokio::time::{Instant, MissedTickBehavior, interval_at};

use super::event_filter::Filter;
use super::*;

pub(super) const MAX_CONNECTIONS: usize = 64;
/// Subscribers that hold a block and its JSON copy at the same time. A slow one
/// is dropped after `SEND_TIMEOUT`, so the others wait only briefly.
pub(super) const MAX_PUBLISHERS: usize = 8;
const MAX_SUBSCRIPTIONS: usize = 32;
const MAX_REQUEST_BYTES: usize = 32 * 1024;
const MAX_LAG_BLOCKS: u64 = 64;
pub(super) const SEND_TIMEOUT: Duration = Duration::from_secs(2);
/// A client that answers neither of two pings has vanished. Without them, one
/// whose filter never matches would keep its connection for ever.
pub(super) const PING_INTERVAL: Duration = Duration::from_secs(30);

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

struct Subscription {
    id: Value,
    filter: Filter,
    after_height: u64,
}

async fn serve<B: RpcBackend>(rpc: &Rpc<B>, socket: &mut WebSocket) -> Result<(), RpcError> {
    let mut commits = rpc.backend.committed_heights();
    let mut subscriptions = BTreeMap::new();
    let mut cursor = 0;
    let mut pings = interval_at(Instant::now() + rpc.ping_interval, rpc.ping_interval);
    // After a long publication, a burst of late pings would leave no time to answer.
    pings.set_missed_tick_behavior(MissedTickBehavior::Delay);
    let mut unanswered = 0;
    let chain_id = rpc.backend.status().await?.chain_id;

    loop {
        let latest = *commits.borrow_and_update();
        if !subscriptions.is_empty() && latest > cursor {
            if latest - cursor > MAX_LAG_BLOCKS {
                return Err(RpcError::unavailable("event subscriber fell behind"));
            }
            let next_height = cursor + 1;
            let _publishing = rpc
                .publishers
                .acquire()
                .await
                .map_err(|_| RpcError::unavailable("event publishing is closed"))?;
            let read = rpc.block_read().await?;
            let block = rpc.published_block(next_height).await?;
            drop(read);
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
            message = socket.recv() => {
                unanswered = 0;
                match message {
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
                }
            }
            _ = pings.tick() => {
                if unanswered == 2 {
                    return Err(RpcError::unavailable("event subscriber stopped answering"));
                }
                unanswered += 1;
                send(socket, Message::Ping(Default::default())).await?;
            }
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
        Ok(request) if request.is_valid() => request,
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
    send_reply(socket, request.id.0, result).await
}

fn update_subscriptions(
    request: &JsonRequest,
    subscriptions: &mut BTreeMap<String, Subscription>,
    height: u64,
) -> Result<(), RpcError> {
    match request.method.as_str() {
        "subscribe" | "unsubscribe" => {
            let query = text_param(&request.params.0, "query")?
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
                    id: request.id.0.clone(),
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
            let indexes = if let Filter::Contract(filter) = &subscription.filter {
                let matching = filter.matching_indexes(result);
                if matching.is_empty() {
                    continue;
                }
                Some(matching)
            } else {
                None
            };
            let mut value = json!({"TxResult": {
                "height": block.height.to_string(), "index": index, "tx": BASE64.encode(bytes),
                "result": result.rpc_value(),
            }});
            if let Some(indexes) = indexes {
                value["TxResult"]["matchedEventIndexes"] = json!(indexes);
            }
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
    // Only the text stays in memory while a slow client reads it.
    let text = {
        let (_, Json(body)) = reply(id, result);
        body.to_string()
    };
    send(socket, Message::Text(text.into())).await
}

async fn send(socket: &mut WebSocket, message: Message) -> Result<(), RpcError> {
    timeout(SEND_TIMEOUT, socket.send(message))
        .await
        .map_err(|_| RpcError::unavailable("websocket send timed out"))?
        .map_err(|_| RpcError::unavailable("websocket is closed"))
}
