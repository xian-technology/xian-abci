//! Holds back consensus after a start until enough peers can hear this node.

use std::time::Duration;

use malachitebft_app_channel::NetworkRequest;
use malachitebft_app_channel::app::engine::network::NetworkStateDump;
use tokio::sync::mpsc::Sender;

const POLL: Duration = Duration::from_millis(50);

/// Returns once a quorum can hear this node, or after `limit`.
///
/// Consensus sends its first proposal and votes once. Sent before the peers are
/// connected, they are lost until the rebroadcast several seconds later.
pub async fn wait_for_quorum(network: &Sender<NetworkRequest>, limit: Duration) {
    let connected = tokio::time::timeout(limit, async {
        loop {
            if let Ok(Some(state)) = NetworkRequest::dump_state(network).await
                && hears_quorum(&state)
            {
                return;
            }
            tokio::time::sleep(POLL).await;
        }
    });
    if connected.await.is_err() {
        tracing::warn!(
            ?limit,
            "starting consensus without a quorum of configured peers"
        );
    }
}

/// Assumes that the configured peers are the other validators and that all have
/// equal power. ML-DSA-65 validators do not prove their identity to peers.
fn hears_quorum(state: &NetworkStateDump) -> bool {
    let configured = &state.persistent_peer_ids;
    let connected = configured.iter().filter(|id| state.peers.contains_key(id));
    // More than two thirds of all validators, without this node itself.
    connected.count() >= 2 * (configured.len() + 1) / 3
}

#[cfg(test)]
mod tests {
    use std::collections::HashSet;
    use std::time::Instant;

    use malachitebft_app_channel::app::net::PeerId;
    use malachitebft_network::{LocalNodeInfo, PeerInfo, PeerType};
    use tokio::sync::mpsc;

    use super::*;

    const LONG: Duration = Duration::from_secs(60);
    const SHORT: Duration = Duration::from_millis(120);

    fn state(configured: &[PeerId], connected: &[PeerId]) -> NetworkStateDump {
        let address = "/ip4/127.0.0.1/tcp/1"
            .parse::<multiaddr::Multiaddr>()
            .unwrap();
        let peer = PeerInfo {
            moniker: String::new(),
            address: address.clone(),
            consensus_address: None,
            consensus_public_key: None,
            peer_type: PeerType::new(true, false),
            connection_direction: None,
            score: 0.0,
            topics: HashSet::new(),
            is_explicit: false,
        };
        NetworkStateDump {
            local_node: LocalNodeInfo {
                moniker: String::new(),
                peer_id: PeerId::random(),
                listen_addr: address,
                consensus_address: None,
                proof_bytes: None,
                is_validator: false,
                persistent_peers_only: false,
                subscribed_topics: HashSet::new(),
            },
            peers: connected.iter().map(|id| (*id, peer.clone())).collect(),
            validator_set: vec![],
            persistent_peer_ids: configured.to_vec(),
            persistent_peer_addrs: vec![],
        }
    }

    fn peers(count: usize) -> Vec<PeerId> {
        (0..count).map(|_| PeerId::random()).collect()
    }

    /// Answers each request with the next state and repeats the last one.
    /// Returns how many requests the wait needed.
    async fn requests_until_done(states: Vec<Option<NetworkStateDump>>, limit: Duration) -> usize {
        let (sender, mut requests) = mpsc::channel(1);
        let network = tokio::spawn(async move {
            let mut answered = 0;
            while let Some(request) = requests.recv().await {
                if let NetworkRequest::DumpState(reply) = request {
                    let _ = reply.send(states[answered.min(states.len() - 1)].clone());
                    answered += 1;
                }
            }
            answered
        });
        tokio::time::timeout(Duration::from_secs(10), wait_for_quorum(&sender, limit))
            .await
            .expect("the wait did not end");
        drop(sender);
        network.await.unwrap()
    }

    #[test]
    fn a_quorum_counts_this_node_and_its_configured_peers() {
        for (configured, needed) in [(0, 0), (1, 1), (2, 2), (3, 2), (4, 3), (6, 4), (9, 6)] {
            let ids = peers(configured);
            assert!(hears_quorum(&state(&ids, &ids[..needed])), "{configured}");
            if needed > 0 {
                assert!(
                    !hears_quorum(&state(&ids, &ids[..needed - 1])),
                    "{configured}"
                );
            }
        }
    }

    #[test]
    fn unknown_peers_do_not_count() {
        assert!(!hears_quorum(&state(&peers(4), &peers(4))));
    }

    #[tokio::test]
    async fn the_wait_ends_as_soon_as_a_quorum_is_connected() {
        let ids = peers(4);
        let states = vec![
            None,
            Some(state(&ids, &[])),
            Some(state(&ids, &ids[..2])),
            Some(state(&ids, &ids[..3])),
        ];
        assert_eq!(requests_until_done(states, LONG).await, 4);
    }

    #[tokio::test]
    async fn a_node_without_configured_peers_starts_at_once() {
        assert_eq!(
            requests_until_done(vec![Some(state(&[], &[]))], LONG).await,
            1
        );
    }

    #[tokio::test]
    async fn absent_peers_delay_a_start_only_up_to_the_limit() {
        let started = Instant::now();
        assert!(requests_until_done(vec![Some(state(&peers(4), &[]))], SHORT).await > 1);
        assert!(started.elapsed() >= SHORT);
    }

    #[tokio::test]
    async fn a_silent_or_stopped_network_cannot_block_a_start() {
        let (sender, requests) = mpsc::channel(1);
        tokio::time::timeout(LONG / 6, wait_for_quorum(&sender, SHORT))
            .await
            .expect("a silent network blocked the start");
        drop(requests);
        tokio::time::timeout(LONG / 6, wait_for_quorum(&sender, SHORT))
            .await
            .expect("a stopped network blocked the start");
    }
}
