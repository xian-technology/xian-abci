use std::{
    collections::{BTreeMap, BTreeSet},
    io,
    net::SocketAddr,
    path::PathBuf,
    sync::Arc,
};

use anyhow::{Result, bail, ensure};
use libp2p_noise::xian::{Identity, Profile, Stream};
use malachitebft_app_channel::app::types::Keypair;
use multiaddr::{Multiaddr, PeerId, Protocol};
use serde::Deserialize;
use tokio::net::TcpStream;
use tokio::sync::{Semaphore, SemaphorePermit};
use tokio_util::compat::{Compat, FuturesAsyncReadCompatExt, TokioAsyncReadCompatExt};

use crate::{
    config::{Genesis, MAX_VALIDATORS, NodeKeys, Settings, read_seed},
    consensus::{PrivateKey, PublicKey, SignatureSuite, ValidatorSet},
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PeerTls {
    pub key: PathBuf,
    peers: Vec<Binding>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Binding {
    peer_id: String,
    pin: String,
    relay: Option<SocketAddr>,
}

pub struct Transport {
    pub pin: Option<String>,
    pub consensus: Option<Profile>,
    pub relay: Link,
    // Bound to this immutable set of peer pins. Revocations are permanent.
    checked_keys: Vec<PublicKey>,
    network_key: PublicKey,
    peer_key: Option<(Identity, PublicKey)>,
}

impl Transport {
    /// Local safety policy only. The validator set is already certified and
    /// must never depend on the contents of this node's private roster.
    pub fn enforce(&mut self, validators: &ValidatorSet) -> Result<()> {
        let keys = validators.validators().iter().map(|v| &v.public_key);
        for (index, public) in keys.clone().enumerate() {
            // Compare complete keys, never addresses or voting weights. A moved
            // key may be rechecked. A replacement must always be checked.
            if self.checked_keys.get(index) == Some(public) {
                continue;
            }
            ensure!(
                public != &self.network_key,
                "validator key matches local network seed. Rotate the network key"
            );
            let Some((identity, local)) = &self.peer_key else {
                continue;
            };
            ensure!(
                public != local,
                "validator key matches local TLS seed. Rotate the peer TLS key"
            );
            if public.suite() == SignatureSuite::MlDsa65 {
                let pin = identity.ml_dsa_65_pin(public.as_bytes())?;
                if let Some(relay) = &self.relay.tls {
                    relay.profile.revoke(pin);
                }
                if let Some(peer) = self
                    .consensus
                    .as_ref()
                    .and_then(|profile| profile.revoke(pin))
                {
                    tracing::warn!(%peer, "peer TLS key reused for validator signing. Replace the peer key and update the roster");
                }
            }
        }
        // Commit only after every key passed. A failed set must never be trusted.
        self.checked_keys.clear();
        self.checked_keys.extend(keys.cloned());
        Ok(())
    }
}

#[derive(Clone)]
pub struct Link {
    pub domain: [u8; 32],
    tls: Option<Arc<Relay>>,
}

struct Relay {
    profile: Profile,
    expected: BTreeMap<SocketAddr, PeerId>,
    inbound: BTreeMap<PeerId, (SocketAddr, Semaphore)>,
}

impl Relay {
    fn new(profile: Profile, expected: BTreeMap<SocketAddr, PeerId>) -> Self {
        let inbound = expected
            .iter()
            .map(|(&addr, &id)| (id, (addr, Semaphore::new(1))))
            .collect();
        Self {
            profile,
            expected,
            inbound,
        }
    }
}

fn check_tcp(addr: &Multiaddr, secure: bool, listener: bool) -> Result<()> {
    let mut parts = addr.iter();
    let local = match parts.next() {
        Some(Protocol::Ip4(ip)) => ip.is_loopback(),
        Some(Protocol::Ip6(ip)) => ip.is_loopback(),
        _ => bail!("expected a literal IP address"),
    };
    ensure!(secure || local, "non-loopback peers require peer_tls");
    ensure!(
        matches!(parts.next(), Some(Protocol::Tcp(_))),
        "only TCP peers supported"
    );
    match parts.next() {
        None if listener || !secure => (),
        Some(Protocol::P2p(_)) if !listener && parts.next().is_none() => (),
        _ => bail!("expected /ip.../tcp/port listener and /p2p/id peers"),
    }
    Ok(())
}

impl Settings {
    pub fn check_endpoints(&self) -> Result<()> {
        let secure = self.peer_tls.is_some();
        for (i, addr) in std::iter::once(&self.p2p_addr)
            .chain(&self.peers)
            .enumerate()
        {
            check_tcp(addr, secure, i == 0)?;
        }
        ensure!(
            secure
                || std::iter::once(&self.mempool_addr)
                    .chain(&self.mempool_peers)
                    .all(|addr| addr.ip().is_loopback()),
            "non-loopback relay requires peer_tls"
        );
        Ok(())
    }

    pub fn transport(&self, keys: &NodeKeys, genesis: &Genesis) -> Result<Transport> {
        self.check_endpoints()?;
        let domain = genesis.domain;
        ensure!(
            genesis
                .validators
                .validators()
                .iter()
                .all(|v| v.public_key != keys.network_as_validator),
            "network and genesis validator keys must be independent"
        );
        let Some(config) = &self.peer_tls else {
            ensure!(
                genesis.validators.suite() == SignatureSuite::Ed25519,
                "ML-DSA networks require peer_tls even on loopback"
            );
            return Ok(Transport {
                checked_keys: Vec::new(),
                network_key: keys.network_as_validator.clone(),
                peer_key: None,
                pin: None,
                consensus: None,
                relay: Link { domain, tls: None },
            });
        };
        let seed = read_seed(&config.key)?;
        let identity = Identity::from_seed(&seed)?;
        let local = keys.network.public().to_peer_id();
        ensure!(
            Keypair::ed25519_from_bytes(*seed)?.public().to_peer_id() != local,
            "peer TLS and network keys must be independent"
        );
        let peer_as_validator =
            PrivateKey::from_seed(genesis.validators.suite(), *seed).public_key();
        let mut forbidden = BTreeSet::new();
        for public in genesis
            .validators
            .validators()
            .iter()
            .map(|v| &v.public_key)
            .chain(&keys.validator_public)
        {
            ensure!(
                *public != peer_as_validator,
                "peer TLS and validator keys must be independent"
            );
            if public.suite() == SignatureSuite::MlDsa65 {
                forbidden.insert(identity.ml_dsa_65_pin(public.as_bytes())?);
            }
        }
        let (consensus, relay) = config.profiles(&identity, local, self, domain, &forbidden)?;
        Ok(Transport {
            checked_keys: Vec::new(),
            pin: Some(hex::encode(identity.pin())),
            network_key: keys.network_as_validator.clone(),
            peer_key: Some((identity, peer_as_validator)),
            consensus: Some(consensus),
            relay: Link {
                domain,
                tls: Some(Arc::new(relay)),
            },
        })
    }
}

impl PeerTls {
    fn profiles(
        &self,
        identity: &Identity,
        local: PeerId,
        settings: &Settings,
        domain: [u8; 32],
        forbidden: &BTreeSet<[u8; 32]>,
    ) -> Result<(Profile, Relay)> {
        ensure!(self.peers.len() <= MAX_VALIDATORS, "too many pinned peers");
        let mut ids = BTreeSet::new();
        let mut pins = BTreeMap::new();
        let mut relays = BTreeMap::new();
        let mut expected = BTreeMap::new();
        let local_pin = identity.pin();
        for binding in &self.peers {
            let id = binding.peer_id.parse::<PeerId>()?;
            let mut pin = [0; 32];
            hex::decode_to_slice(&binding.pin, &mut pin)?;
            ensure!(
                !forbidden.contains(&pin),
                "peer TLS pin belongs to a validator signing key"
            );
            ensure!(id != local && ids.insert(id), "duplicate or local peer ID");
            ensure!(
                pin != local_pin && pins.insert(pin, id).is_none(),
                "duplicate or local peer TLS pin"
            );
            if let Some(addr) = binding.relay {
                ensure!(expected.insert(addr, id).is_none(), "duplicate relay");
                relays.insert(pin, id);
            }
        }
        for peer in &settings.peers {
            ensure!(
                matches!(peer.iter().last(),Some(Protocol::P2p(id)) if ids.contains(&id)),
                "unpinned consensus peer"
            );
        }
        ensure!(
            settings
                .mempool_peers
                .iter()
                .all(|addr| expected.contains_key(addr)),
            "unpinned relay"
        );
        Ok((
            Profile::new(identity, pins, domain, "xian-consensus-v1")?,
            Relay::new(
                Profile::new(identity, relays, domain, "xian-relay-v1")?,
                expected,
            ),
        ))
    }
}

type Socket = Compat<Stream<Compat<TcpStream>>>;

impl Link {
    pub fn inbound_peers(&self, fallback: usize) -> usize {
        self.tls.as_ref().map_or(fallback, |tls| tls.inbound.len())
    }

    pub async fn accept(
        &self,
        stream: TcpStream,
    ) -> io::Result<(Socket, Option<(SocketAddr, SemaphorePermit<'_>)>)> {
        let stream = stream.compat();
        let Some(tls) = &self.tls else {
            return Ok((futures_util::future::Either::Left(stream).compat(), None));
        };
        let (peer, secured) = tls.profile.accept(stream).await?;
        let (source, limit) = tls
            .inbound
            .get(&peer)
            .ok_or_else(|| io::Error::other("unexpected relay identity"))?;
        let permit = limit
            .try_acquire()
            .map_err(|_| io::Error::other("duplicate relay connection"))?;
        Ok((secured.compat(), Some((*source, permit))))
    }

    pub async fn connect(&self, stream: TcpStream, target: SocketAddr) -> io::Result<Socket> {
        let stream = stream.compat();
        let Some(tls) = &self.tls else {
            return Ok(futures_util::future::Either::Left(stream).compat());
        };
        let (peer, secured) = tls.profile.connect(stream).await?;
        if tls.expected.get(&target) != Some(&peer) {
            return Err(io::Error::other("unexpected relay identity"));
        }
        Ok(secured.compat())
    }
}

#[cfg(test)]
impl From<[u8; 32]> for Link {
    fn from(domain: [u8; 32]) -> Self {
        Self { domain, tls: None }
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use libp2p_core::{
        UpgradeInfo,
        upgrade::{InboundConnectionUpgrade, OutboundConnectionUpgrade},
    };
    use tokio::{
        io::{AsyncReadExt, AsyncWriteExt},
        net::TcpListener,
        time::{Duration, timeout},
    };

    fn peer(seed: u8) -> PeerId {
        Keypair::ed25519_from_bytes([seed; 32])
            .unwrap()
            .public()
            .to_peer_id()
    }

    fn profile(own: u8, other: u8, domain: u8, service: &'static str) -> Profile {
        let local = Identity::from_seed(&[own; 32]).unwrap();
        let remote = Identity::from_seed(&[other; 32]).unwrap();
        Profile::new(
            &local,
            BTreeMap::from([(remote.pin(), peer(other))]),
            [domain; 32],
            service,
        )
        .unwrap()
    }

    pub fn relay(own: u8, other: u8, target: SocketAddr) -> Link {
        Link {
            domain: [8; 32],
            tls: Some(Arc::new(Relay::new(
                profile(own, other, 8, "xian-relay-v1"),
                BTreeMap::from([(target, peer(other))]),
            ))),
        }
    }

    #[tokio::test]
    async fn handshake_requires_both_pins_same_genesis_and_same_service() {
        let client = profile(1, 2, 8, "xian-consensus-v1");
        for (server, success) in [
            (profile(2, 1, 8, "xian-consensus-v1"), true),
            (profile(2, 3, 8, "xian-consensus-v1"), false),
            (profile(3, 1, 8, "xian-consensus-v1"), false),
            (profile(2, 1, 9, "xian-consensus-v1"), false),
            (profile(2, 1, 8, "xian-relay-v1"), false),
        ] {
            let (a, b) = tokio::io::duplex(64 * 1024);
            let (outbound, inbound) = timeout(Duration::from_secs(3), async {
                tokio::join!(client.connect(a.compat()), server.accept(b.compat()))
            })
            .await
            .unwrap();
            assert_eq!(inbound.is_ok(), success);
            if success {
                let (id, stream) = outbound.unwrap();
                assert_eq!(id, peer(2));
                assert_eq!(inbound.unwrap().0, peer(1));
                let futures_util::future::Either::Right(tls) = stream else {
                    panic!("cleartext")
                };
                let session = tls.session();
                assert_eq!(
                    u16::from(session.negotiated_key_exchange_group().unwrap().name()),
                    0x11ec
                );
                assert_eq!(
                    u16::from(session.negotiated_cipher_suite().unwrap().suite()),
                    0x1302
                );
                assert_eq!(u16::from(session.protocol_version().unwrap()), 0x0304);
            }
        }
    }

    #[tokio::test]
    async fn encrypted_relay_rejects_plaintext_hello() {
        use tokio::io::AsyncWriteExt;
        let server = profile(2, 1, 8, "xian-relay-v1");
        let (mut client, incoming) = tokio::io::duplex(4096);
        client.write_all(b"XIANTX01").await.unwrap();
        client.write_all(&[8; 32]).await.unwrap();
        client.shutdown().await.unwrap();
        assert!(server.accept(incoming.compat()).await.is_err());
    }

    #[tokio::test]
    async fn relay_admits_one_inbound_connection_per_authenticated_identity() {
        let socket = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = socket.local_addr().unwrap();
        let client = relay(1, 2, addr);
        let server = relay(2, 1, addr);
        let connect = || async {
            let outgoing = TcpStream::connect(addr).await.unwrap();
            let incoming = socket.accept().await.unwrap().0;
            tokio::join!(client.connect(outgoing, addr), server.accept(incoming))
        };
        let (sent, received) = connect().await;
        let first = (sent.unwrap(), received.unwrap());
        assert_eq!(first.1.1.as_ref().unwrap().0, addr);
        assert!(connect().await.1.is_err());
        drop(first);
        assert!(connect().await.1.is_ok());
    }

    #[tokio::test]
    async fn relay_checks_expected_identity_before_sending() {
        let socket = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = socket.local_addr().unwrap();
        let mut client = relay(1, 2, addr);
        Arc::get_mut(client.tls.as_mut().unwrap())
            .unwrap()
            .expected
            .insert(addr, peer(3));
        let server = relay(2, 1, addr);
        let outgoing = TcpStream::connect(addr).await.unwrap();
        let incoming = socket.accept().await.unwrap().0;
        let (sent, _) = tokio::join!(client.connect(outgoing, addr), server.accept(incoming));
        assert!(matches!(sent,Err(e) if e.to_string()=="unexpected relay identity"));
    }

    type Consensus<T> = Result<(PeerId, libp2p_noise::Output<T>), libp2p_noise::Error>;
    type Wire = libp2p_noise::xian::Stream<Compat<tokio::io::DuplexStream>>;

    /// Two ends with the TLS key pinned to `peer(1)`; `network` is the inner identity.
    async fn consensus_link(network: &Keypair) -> (Consensus<Wire>, Consensus<Wire>) {
        static INSTALLED: std::sync::Once = std::sync::Once::new();
        INSTALLED.call_once(|| {
            let profile = profile(1, 1, 8, "xian-consensus-v1");
            libp2p_noise::xian::install_consensus(Some(profile)).unwrap();
        });
        let config = libp2p_noise::Config::new(network).unwrap();
        let name = "/xian/tls-noise/1";
        assert_eq!(config.protocol_info().collect::<Vec<_>>(), [name]);
        let (a, b) = tokio::io::duplex(64 * 1024);
        tokio::join!(
            config.clone().upgrade_outbound(a.compat(), name),
            config.upgrade_inbound(b.compat(), name)
        )
    }

    #[tokio::test(start_paused = true)]
    async fn a_consensus_peer_that_falls_silent_is_dropped() {
        let network = Keypair::ed25519_from_bytes([1; 32]).unwrap();
        let (outbound, inbound) = consensus_link(&network).await;
        let mut local = outbound.unwrap().1.compat();
        let mut remote = inbound.unwrap().1.compat();
        // The engine pings each peer every 5 seconds, so a live one is never silent.
        let pings = async {
            for _ in 0..20 {
                tokio::time::sleep(Duration::from_secs(5)).await;
                remote.write_all(b"x").await.unwrap();
                remote.flush().await.unwrap();
            }
        };
        let mut received = [0; 20];
        let (read, ()) = tokio::join!(local.read_exact(&mut received), pings);
        read.expect("a live peer keeps its connection");
        // Nothing arrives any more, but the connection was never closed.
        let read = timeout(Duration::from_secs(60), local.read_u8()).await;
        let error = read
            .expect("a silent peer keeps its connection")
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        drop(remote);
    }

    #[tokio::test]
    async fn consensus_refuses_noise_id_different_from_tls_binding() {
        // Simulate two endpoints offering the same TLS key with a different
        // inner network identity. Both sides must independently reject it.
        let (outbound, inbound) = consensus_link(&Keypair::generate_ed25519()).await;
        for result in [outbound, inbound] {
            assert!(
                matches!(result,Err(libp2p_noise::Error::Io(e)) if e.to_string().contains("Noise identity differs"))
            );
        }
    }
}

#[cfg(test)]
mod rotation_tests {
    use super::*;
    use crate::consensus::{Validator, ValidatorSet};
    use tokio::{
        io::{AsyncReadExt, AsyncWriteExt},
        time::{Duration, timeout},
    };

    fn validators(seed: u8) -> ValidatorSet {
        let public = PrivateKey::from_seed(SignatureSuite::MlDsa65, [seed; 32]).public_key();
        ValidatorSet::new(vec![Validator::new(public, 1)]).unwrap()
    }

    fn replica(remote: &Identity, other: &Identity) -> Result<Transport> {
        let home = tempfile::tempdir()?;
        let key = home.path().join("peer");
        let network = home.path().join("network");
        let config = home.path().join("node.json");
        for (path, seed) in [(&key, 1), (&network, 2)] {
            use std::os::unix::fs::PermissionsExt;
            std::fs::write(path, hex::encode([seed; 32]))?;
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600))?;
        }
        let id = || Keypair::generate_ed25519().public().to_peer_id();
        let data = serde_json::json!({
            "network_key":network,"genesis_path":"genesis.json","data_dir":"data","abci_addr":"app.sock",
            "rpc_addr":"127.0.0.1:8001","p2p_addr":"/ip4/127.0.0.1/tcp/8002","mempool_addr":"127.0.0.1:8003",
            "peer_tls":{"key":key,"peers":[
                {"peer_id":id().to_string(),"pin":hex::encode(remote.pin()),"relay":"127.0.0.1:8010"},
                {"peer_id":id().to_string(),"pin":hex::encode(other.pin()),"relay":"127.0.0.1:8020"}
            ]}
        });
        std::fs::write(&config, data.to_string())?;
        let settings = Settings::read(&config)?;
        let keys = settings.keys(SignatureSuite::MlDsa65)?;
        let path = home.path().join("genesis.json");
        std::fs::write(&path, crate::config::test_genesis_document().to_string())?;
        let mut genesis = Genesis::read(&path)?;
        genesis.validators = validators(5);
        settings.transport(&keys, &genesis)
    }

    #[tokio::test]
    async fn scheduled_key_reuse_disconnects_only_the_affected_peer() -> Result<()> {
        let local = Identity::from_seed(&[1; 32])?;
        let remote = Identity::from_seed(&[3; 32])?;
        let other = Identity::from_seed(&[4; 32])?;
        for relay in [false, true] {
            let mut transport = replica(&remote, &other)?;
            let (server, service) = if relay {
                (
                    transport.relay.tls.as_ref().unwrap().profile.clone(),
                    "xian-relay-v1",
                )
            } else {
                (transport.consensus.clone().unwrap(), "xian-consensus-v1")
            };
            let domain = transport.relay.domain;
            let connect = |who: &Identity| {
                let client = Profile::new(
                    who,
                    BTreeMap::from([(
                        local.pin(),
                        Keypair::generate_ed25519().public().to_peer_id(),
                    )]),
                    domain,
                    service,
                )
                .unwrap();
                let server = server.clone();
                async move {
                    let (a, b) = tokio::io::duplex(64 * 1024);
                    tokio::join!(client.connect(a.compat()), server.accept(b.compat()))
                }
            };
            let (client, server_stream) = connect(&remote).await;
            let _client = client?;
            check_revocation(&mut transport, server_stream?.1.compat()).await?;
            transport.enforce(&validators(6))?;
            assert!(connect(&remote).await.1.is_err());
            assert!(connect(&other).await.1.is_ok());
        }
        Ok(())
    }

    async fn check_revocation(
        transport: &mut Transport,
        socket: impl tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin,
    ) -> Result<()> {
        transport.enforce(&validators(6))?;
        let (mut reader, mut writer) = tokio::io::split(socket);
        let mut buf = [0; 1];
        let payload = vec![42; 256 * 1024];
        let mut read = Box::pin(reader.read(&mut buf));
        let mut write = Box::pin(writer.write_all(&payload));
        // The other end deliberately never drains the duplex stream.
        assert!(timeout(Duration::from_millis(10), &mut read).await.is_err());
        assert!(
            timeout(Duration::from_millis(10), &mut write)
                .await
                .is_err()
        );
        transport.enforce(&validators(3))?;
        let (r, w) = timeout(Duration::from_secs(1), async { tokio::join!(read, write) }).await?;
        assert_eq!(r.unwrap_err().kind(), io::ErrorKind::PermissionDenied);
        assert_eq!(w.unwrap_err().kind(), io::ErrorKind::PermissionDenied);
        assert!(reader.read(&mut buf).await.is_err());
        assert!(writer.write_all(b"x").await.is_err());
        assert!(writer.flush().await.is_err());
        assert!(writer.shutdown().await.is_err());
        Ok(())
    }

    #[test]
    fn only_successfully_checked_keys_are_reused() -> Result<()> {
        let mut transport = replica(
            &Identity::from_seed(&[3; 32])?,
            &Identity::from_seed(&[4; 32])?,
        )?;
        let safe = validators(6);
        transport.enforce(&safe)?;
        let key = safe.validators()[0].public_key.clone();
        let reweighted = ValidatorSet::new(vec![Validator::new(key.clone(), 42)])?;
        transport.enforce(&reweighted)?;
        assert_eq!(transport.checked_keys, std::slice::from_ref(&key));
        for bad in [1, 2, 1] {
            let unsafe_set = ValidatorSet::new(vec![
                Validator::new(key.clone(), 42),
                validators(bad).validators()[0].clone(),
            ])?;
            assert!(transport.enforce(&unsafe_set).is_err());
            assert_eq!(transport.checked_keys, std::slice::from_ref(&key));
        }
        transport.enforce(&validators(7))?;
        assert_ne!(transport.checked_keys, [key]);
        Ok(())
    }

    #[test]
    fn scheduled_validator_cannot_use_either_local_seed() -> Result<()> {
        let mut transport = replica(
            &Identity::from_seed(&[3; 32])?,
            &Identity::from_seed(&[4; 32])?,
        )?;
        for (seed, role) in [(1, "TLS"), (2, "network")] {
            let error = transport.enforce(&validators(seed)).unwrap_err();
            assert!(error.to_string().contains(role));
        }
        Ok(())
    }
}
