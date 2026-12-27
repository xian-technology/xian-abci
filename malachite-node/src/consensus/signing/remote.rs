//! Single-session signer service. The Unix socket is the authorization boundary.

use std::io;
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Weak};
use std::time::{Duration, Instant};

use anyhow::{Context, Result, bail, ensure};
use clap::Args;
use serde::{Deserialize, Serialize};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{UnixListener, UnixStream};
use tokio::sync::{Mutex, watch};
use tokio::time::timeout;

use super::{
    Address, BlockId, Bytes, Height, PrivateKey, Proposal, Purpose, Round, SIGNING_PREFIX,
    Signature, SigningFence, Step, ValidatorProof, VoteType, XianContext, record,
    valid_proposal_scope, valid_scope,
};
use crate::config::{Genesis, generate_seed, output_directory, read_seed};
use crate::consensus::{SignatureSuite, VoteBody};
use crate::gossip::accept;

const VERSION: u8 = 1;
const KEY: &str = "validator.key";
const JOURNAL: &str = "validator.key.signing.redb";
const SOCKET: &str = "signer.sock";
const FRAME_LIMIT: usize = 64 * 1024;
const DEADLINE: Duration = Duration::from_secs(3);
/// The node asks for its peer proof this often, so that both sides notice a
/// dead tunnel even when there is nothing to sign.
const KEEP_ALIVE: Duration = Duration::from_secs(5);
/// A live owner is heard within `KEEP_ALIVE` and `DEADLINE`. After this time
/// without a word a standby takes its place.
const MAX_SILENCE: Duration = Duration::from_secs(15);

#[derive(Args)]
pub struct SignerHome {
    /// A private directory on the signing host.
    #[arg(long)]
    home: PathBuf,
    /// The agreed Xian genesis file.
    #[arg(long)]
    genesis: PathBuf,
    /// The approved validator node's public libp2p peer ID.
    #[arg(long)]
    peer_id: multiaddr::PeerId,
}

fn staged_key(home: &Path, suite: SignatureSuite) -> PathBuf {
    home.join(format!("provisioning-{}.key", suite.genesis_name()))
}

pub fn signer_keygen(home: &Path, suite: SignatureSuite) -> Result<serde_json::Value> {
    std::fs::DirBuilder::new().mode(0o700).create(home)?;
    let result = (|| {
        let report = generate_seed(&staged_key(home, suite), Some(suite))?;
        std::fs::File::open(output_directory(home))?.sync_all()?;
        Ok(report)
    })();
    if result.is_err() {
        let _ = std::fs::remove_dir_all(home);
    }
    result
}

pub fn signer_init(args: &SignerHome) -> Result<serde_json::Value> {
    let genesis = Genesis::read(&args.genesis)?;
    require_private_directory(&args.home)?;
    let active = args.home.join(KEY);
    require_absent(&active)?;
    let staged = staged_key(&args.home, genesis.validators.suite());
    let key = PrivateKey::from_seed(genesis.validators.suite(), *read_seed(&staged)?);
    let public = key.public_key();
    let address = Address::from_public_key(&public);
    let _fence = SigningFence::open(
        &args.home.join(JOURNAL),
        genesis.domain,
        address,
        &args.peer_id.to_bytes(),
        false,
    )?;
    require_absent(&active)?;
    // Publish the only active key name after its exact journal binding is durable.
    std::fs::File::open(&args.home)?.sync_all()?;
    std::fs::rename(staged, &active)?;
    std::fs::File::open(&args.home)?.sync_all()?;
    Ok(serde_json::json!({
        "genesis_domain": hex::encode(genesis.domain),
        "validator_address": address.to_string(),
        "validator_public_key": hex::encode(public.as_bytes()),
        "peer_id": args.peer_id.to_string(),
        "socket": args.home.join(SOCKET),
    }))
}

fn require_absent(path: &Path) -> Result<()> {
    match std::fs::symlink_metadata(path) {
        Ok(_) => bail!("signer home already holds an active validator key"),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(error.into()),
    }
}

fn require_private_directory(path: &Path) -> Result<()> {
    let home = std::fs::symlink_metadata(path)?;
    ensure!(
        home.is_dir() && home.permissions().mode() & 0o077 == 0,
        "signer home must be a private directory (mode 0700)"
    );
    Ok(())
}

pub async fn signer_serve(args: &SignerHome) -> Result<()> {
    let genesis = Genesis::read(&args.genesis)?;
    require_private_directory(&args.home)?;
    let peer = args.peer_id.to_bytes();
    let key = PrivateKey::from_seed(
        genesis.validators.suite(),
        *read_seed(&args.home.join(KEY))?,
    );
    let server = Server::open(&args.home.join(JOURNAL), genesis.domain, peer, key)?;
    let path = args.home.join(SOCKET);
    let listener = bind(&path).await?;
    let result = tokio::select! {
        () = server.run(listener) => Ok(()),
        result = tokio::signal::ctrl_c() => result.map_err(Into::into),
    };
    let _ = std::fs::remove_file(path);
    result
}

async fn bind(path: &Path) -> Result<UnixListener> {
    match std::fs::symlink_metadata(path) {
        Ok(existing) => {
            ensure!(
                existing.file_type().is_socket(),
                "signer socket path is occupied"
            );
            match UnixStream::connect(path).await {
                Ok(_) => bail!("signer socket is already active"),
                Err(error) if error.kind() == io::ErrorKind::ConnectionRefused => {
                    std::fs::remove_file(path)?;
                }
                Err(error) => return Err(error.into()),
            }
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error.into()),
    }
    let listener = UnixListener::bind(path)?;
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600))?;
    Ok(listener)
}

#[derive(Serialize, Deserialize)]
pub enum SignerStart {
    First,
    WalRestart,
    CertifiedCheckpoint,
}

#[derive(Serialize, Deserialize)]
struct Hello {
    version: u8,
    domain: [u8; 32],
    address: Address,
    peer: Vec<u8>,
    head: u64,
    start: SignerStart,
}

#[derive(Serialize, Deserialize)]
enum Request {
    Consensus(#[serde(with = "serde_bytes")] Vec<u8>),
    PeerProof(Vec<u8>),
}

#[derive(Clone)]
pub(super) struct Client {
    session: Arc<Mutex<Option<Session>>>,
    failure: watch::Receiver<bool>,
}

struct Session {
    stream: UnixStream,
    failure: watch::Sender<bool>,
}

impl Drop for Session {
    fn drop(&mut self) {
        self.failure.send_replace(true);
    }
}

impl Client {
    pub async fn connect(
        socket: &Path,
        domain: [u8; 32],
        address: Address,
        peer: Vec<u8>,
        head: u64,
        start: SignerStart,
    ) -> Result<Self> {
        let stream = timeout(DEADLINE, async {
            let mut stream = UnixStream::connect(socket).await?;
            send(
                &mut stream,
                &Hello {
                    version: VERSION,
                    domain,
                    address,
                    peer: peer.clone(),
                    head,
                    start,
                },
            )
            .await?;
            response::<()>(&mut stream).await?;
            Ok::<_, anyhow::Error>(stream)
        })
        .await
        .context("timed out connecting to the validator signer")?
        .context("opening exclusive validator signer session")?;
        let (notify, failure) = watch::channel(false);
        let session = Arc::new(Mutex::new(Some(Session {
            stream,
            failure: notify,
        })));
        tokio::spawn(keep_alive(Arc::downgrade(&session), peer));
        Ok(Self { session, failure })
    }

    pub fn failure(&self) -> watch::Receiver<bool> {
        self.failure.clone()
    }

    pub async fn sign(&self, bytes: &[u8]) -> Result<Signature> {
        exchange(&self.session, Request::Consensus(bytes.to_vec())).await
    }

    pub async fn peer_proof(&self, peer: &[u8]) -> Result<Signature> {
        exchange(&self.session, Request::PeerProof(peer.to_vec())).await
    }
}

async fn exchange(session: &Mutex<Option<Session>>, request: Request) -> Result<Signature> {
    let mut session = session.lock().await;
    // A cancelled or timed-out exchange invalidates the session. A later
    // request must never read the cancelled exchange's response.
    let mut active = session
        .take()
        .context("validator signer session is closed; restart the node")?;
    let reply = timeout(DEADLINE, async {
        send(&mut active.stream, &request).await?;
        receive::<Result<Signature, String>>(&mut active.stream).await
    })
    .await
    .context("timed out waiting for the validator signer")??;
    *session = Some(active);
    reply.map_err(anyhow::Error::msg)
}

/// Ends with the client or with the first failed exchange, which has already
/// reported the lost session.
async fn keep_alive(session: Weak<Mutex<Option<Session>>>, peer: Vec<u8>) {
    loop {
        tokio::time::sleep(KEEP_ALIVE).await;
        let Some(session) = session.upgrade() else {
            return;
        };
        if let Err(error) = exchange(&session, Request::PeerProof(peer.clone())).await {
            tracing::warn!(%error, "validator signer session lost");
            return;
        }
    }
}

struct Server {
    domain: [u8; 32],
    address: Address,
    peer: Vec<u8>,
    key: PrivateKey,
    fence: SigningFence,
    max_silence: Duration,
}

impl Server {
    fn open(journal: &Path, domain: [u8; 32], peer: Vec<u8>, key: PrivateKey) -> Result<Self> {
        let address = Address::from_public_key(&key.public_key());
        let fence = SigningFence::open(journal, domain, address, &peer, true)?;
        Ok(Self {
            domain,
            peer,
            address,
            fence,
            key,
            max_silence: MAX_SILENCE,
        })
    }

    async fn run(&self, listener: UnixListener) {
        let mut standby = None;
        loop {
            let stream = match standby.take() {
                Some(stream) => stream,
                None => accept(|cx| listener.poll_accept(cx)).await.0,
            };
            let heard = std::sync::Mutex::new(Instant::now());
            let mut session = std::pin::pin!(self.session(stream, &heard));
            loop {
                tokio::select! {
                    // Release an ended owner before considering a queued connection.
                    biased;
                    result = &mut session => {
                        if let Err(error) = result {
                            tracing::debug!(%error, "validator signer session closed");
                        }
                        break;
                    }
                    // A standby cannot evict the current signing owner, unless
                    // that one is gone and only its tunnel remains open.
                    (stream, _) = accept(|cx| listener.poll_accept(cx)) => {
                        if heard.lock().unwrap().elapsed() > self.max_silence {
                            tracing::warn!("a new node replaces a silent validator signer session");
                            standby = Some(stream);
                            break;
                        }
                    }
                }
            }
        }
    }

    async fn session(
        &self,
        mut stream: UnixStream,
        heard: &std::sync::Mutex<Instant>,
    ) -> Result<()> {
        let hello = timeout(DEADLINE, receive::<Hello>(&mut stream)).await??;
        let checked = self.check_owner(hello);
        send(&mut stream, &checked.as_ref().map_err(ToString::to_string)).await?;
        checked?;
        loop {
            let request = receive::<Request>(&mut stream).await?;
            *heard.lock().unwrap() = Instant::now();
            let reply = self.sign(request).map_err(|error| error.to_string());
            timeout(DEADLINE, send(&mut stream, &reply)).await??;
        }
    }

    fn check_owner(&self, hello: Hello) -> Result<()> {
        ensure!(
            hello.version == VERSION,
            "unsupported validator signer protocol"
        );
        ensure!(
            (hello.domain, hello.address, hello.peer.as_slice())
                == (self.domain, self.address, self.peer.as_slice()),
            "validator signer identity or genesis differs from its stored binding"
        );
        match hello.start {
            SignerStart::First => self.fence.check_start(hello.head, false),
            SignerStart::WalRestart => self.fence.check_start(hello.head, true),
            SignerStart::CertifiedCheckpoint => self.fence.record_certified_checkpoint(hello.head),
        }
    }

    fn sign(&self, request: Request) -> Result<Signature> {
        match request {
            Request::Consensus(bytes) => {
                let (step, height, round) = scope(self.domain, self.address, &bytes)?;
                record(&self.fence, step, height, round, &bytes)?;
                Ok(self.key.sign(&bytes)?)
            }
            Request::PeerProof(peer) => {
                ensure!(
                    peer == self.peer,
                    "validator proof requested for an unapproved peer"
                );
                let public = self.key.public_key();
                let bytes = ValidatorProof::<XianContext>::signing_bytes(public.as_bytes(), &peer);
                Ok(self.key.sign(&bytes)?)
            }
        }
    }
}

fn scope(domain: [u8; 32], address: Address, bytes: &[u8]) -> Result<(Step, Height, Round)> {
    let bytes = bytes
        .strip_prefix(SIGNING_PREFIX)
        .context("invalid signing prefix")?;
    let body = bytes
        .strip_prefix(&domain)
        .context("invalid signing domain")?;
    let (&purpose, body) = body.split_first().context("missing signature purpose")?;
    let (step, height, round, author, valid) = match purpose {
        p if p == Purpose::Part as u8 => {
            let (height, round, valid_round, author, _): (Height, Round, Round, Address, BlockId) =
                canonical(body)?;
            (
                Step::Part,
                height,
                round,
                author,
                valid_proposal_scope(height, round, valid_round),
            )
        }
        p if p == Purpose::Proposal as u8 => {
            let proposal: Proposal = canonical(body)?;
            (
                Step::Proposal,
                proposal.height,
                proposal.round,
                proposal.proposer,
                valid_proposal_scope(proposal.height, proposal.round, proposal.pol_round),
            )
        }
        p if p == Purpose::Vote as u8 => {
            let vote: VoteBody = canonical(body)?;
            let step = match vote.vote_type {
                VoteType::Prevote => Step::Prevote,
                VoteType::Precommit => Step::Precommit,
            };
            (
                step,
                vote.height,
                vote.round,
                vote.validator,
                valid_scope(vote.height, vote.round),
            )
        }
        p if p == Purpose::VoteExtension as u8 => {
            let (height, round, _, author, _): (Height, Round, BlockId, Address, Bytes) =
                canonical(body)?;
            (
                Step::VoteExtension,
                height,
                round,
                author,
                valid_scope(height, round),
            )
        }
        _ => bail!("unknown consensus signature purpose"),
    };
    ensure!(
        valid && author == address,
        "invalid consensus scope for this signer"
    );
    Ok((step, height, round))
}

fn canonical<T: Serialize + serde::de::DeserializeOwned>(bytes: &[u8]) -> Result<T> {
    let value = postcard::from_bytes(bytes)?;
    ensure!(
        postcard::to_allocvec(&value)? == bytes,
        "noncanonical signing payload"
    );
    Ok(value)
}

async fn send(stream: &mut UnixStream, message: &impl Serialize) -> Result<()> {
    let bytes = postcard::to_allocvec(message)?;
    ensure!(
        bytes.len() <= FRAME_LIMIT,
        "validator signer frame is too large"
    );
    stream.write_u32(bytes.len().try_into()?).await?;
    stream.write_all(&bytes).await?;
    Ok(())
}

async fn receive<T: serde::de::DeserializeOwned>(stream: &mut UnixStream) -> Result<T> {
    let size = stream.read_u32().await? as usize;
    ensure!(size <= FRAME_LIMIT, "validator signer frame is too large");
    let mut buffer = vec![0; size];
    stream.read_exact(&mut buffer).await?;
    let (value, rest) = postcard::take_from_bytes(&buffer)?;
    ensure!(
        rest.is_empty(),
        "validator signer frame contains unexpected data"
    );
    Ok(value)
}

async fn response<T: serde::de::DeserializeOwned>(stream: &mut UnixStream) -> Result<T> {
    receive::<Result<T, String>>(stream)
        .await?
        .map_err(anyhow::Error::msg)
}

#[cfg(test)]
mod tests {
    use malachitebft_core_types::NilOrVal;
    use malachitebft_signing::Signer;

    use super::super::signing_bytes;
    use super::*;
    use crate::consensus::{SignatureSuite, Vote, VoteBody, XianSigner};

    fn vote_at(height: u64, author: Address, id: u8) -> Vote {
        Vote {
            body: VoteBody {
                height: Height(height),
                round: Round::ZERO,
                validator: author,
                value: NilOrVal::Val(BlockId([id; 32])),
                vote_type: VoteType::Prevote,
            },
            extension: None,
        }
    }

    fn vote(author: Address, id: u8) -> Vote {
        vote_at(1, author, id)
    }

    #[tokio::test]
    async fn clean_signer_handoff_accepts_the_next_session() {
        let dir = tempfile::tempdir().unwrap();
        let socket = dir.path().join(SOCKET);
        let journal = dir.path().join(JOURNAL);
        let domain = [1; 32];
        let peer = b"approved-peer".to_vec();
        let key = PrivateKey::from_seed(SignatureSuite::Ed25519, [7; 32]);
        let public = key.public_key();
        let address = Address::from_public_key(&public);
        drop(SigningFence::open(&journal, domain, address, &peer, false).unwrap());
        let server = Server::open(&journal, domain, peer.clone(), key).unwrap();
        let listener = bind(&socket).await.unwrap();
        let running = tokio::spawn(async move { server.run(listener).await });
        let connect = || {
            Client::connect(
                &socket,
                domain,
                address,
                peer.clone(),
                0,
                SignerStart::First,
            )
        };

        let mut active = connect().await.unwrap();
        for _ in 0..20 {
            drop(active);
            active = connect()
                .await
                .expect("closed owner must yield its session");
        }
        running.abort();
        let _ = running.await;
    }

    #[tokio::test]
    async fn signer_survives_a_failing_listener() {
        let dir = tempfile::tempdir().unwrap();
        let journal = dir.path().join(JOURNAL);
        let key = PrivateKey::from_seed(SignatureSuite::Ed25519, [7; 32]);
        let address = Address::from_public_key(&key.public_key());
        drop(SigningFence::open(&journal, [1; 32], address, b"peer", false).unwrap());
        let server = Server::open(&journal, [1; 32], b"peer".to_vec(), key).unwrap();
        // A readable socket that does not listen: every accept on it fails.
        let (connected, mut client) = UnixStream::pair().unwrap();
        client.write_all(b"x").await.unwrap();
        let connected = std::os::fd::OwnedFd::from(connected.into_std().unwrap());
        let listener = UnixListener::from_std(connected.into()).unwrap();
        let serving = timeout(Duration::from_secs(1), server.run(listener)).await;
        assert!(serving.is_err(), "an accept error ended the signer");
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn a_late_answer_is_never_read_as_the_next_signature() {
        let dir = tempfile::tempdir().unwrap();
        let socket = dir.path().join(SOCKET);
        let key = PrivateKey::from_seed(SignatureSuite::Ed25519, [7; 32]);
        let address = Address::from_public_key(&key.public_key());
        let listener = bind(&socket).await.unwrap();
        // This signer answers its first request after the node stopped waiting.
        let late = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            receive::<Hello>(&mut stream).await.unwrap();
            send(&mut stream, &Ok::<_, String>(())).await.unwrap();
            let Request::Consensus(bytes) = receive(&mut stream).await.unwrap() else {
                panic!("expected a consensus request")
            };
            tokio::time::sleep(DEADLINE + Duration::from_millis(300)).await;
            let signature = key.sign(&bytes).unwrap();
            let sent = send(&mut stream, &Ok::<_, String>(signature)).await;
            (sent.is_ok(), receive::<Request>(&mut stream).await.is_ok())
        });
        let client = Client::connect(
            &socket,
            [1; 32],
            address,
            b"peer".to_vec(),
            0,
            SignerStart::First,
        )
        .await
        .unwrap();
        let mut failure = client.failure();
        // The second request queues behind the first and must not see its answer.
        let (first, second) = tokio::join!(client.sign(b"first"), async {
            tokio::time::sleep(Duration::from_millis(50)).await;
            client.sign(b"second").await
        });
        let reason = |result: Result<Signature>| result.err().unwrap().to_string();
        assert!(reason(first).contains("timed out waiting"));
        assert!(reason(second).contains("session is closed"));
        timeout(DEADLINE, failure.wait_for(|&failed| failed))
            .await
            .unwrap()
            .unwrap();
        let (_, second_request) = late.await.unwrap();
        assert!(!second_request, "a request followed a missed answer");
    }

    fn serve_first_owner(home: &Path, max_silence: Duration) {
        let domain = [1; 32];
        let key = PrivateKey::from_seed(SignatureSuite::MlDsa65, [7; 32]);
        let address = Address::from_public_key(&key.public_key());
        let journal = home.join(JOURNAL);
        drop(SigningFence::open(&journal, domain, address, b"peer", false).unwrap());
        let mut server = Server::open(&journal, domain, b"peer".to_vec(), key).unwrap();
        server.max_silence = max_silence;
        let listener = UnixListener::bind(home.join(SOCKET)).unwrap();
        tokio::spawn(async move { server.run(listener).await });
    }

    async fn own(home: &Path) -> Result<Client> {
        let key = PrivateKey::from_seed(SignatureSuite::MlDsa65, [7; 32]);
        let address = Address::from_public_key(&key.public_key());
        let (peer, start) = (b"peer".to_vec(), SignerStart::First);
        Client::connect(&home.join(SOCKET), [1; 32], address, peer, 0, start).await
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn a_standby_replaces_only_an_owner_that_fell_silent() {
        let home = tempfile::tempdir().unwrap();
        serve_first_owner(home.path(), Duration::from_millis(500));
        let lost = own(home.path()).await.unwrap();
        assert!(own(home.path()).await.is_err());
        tokio::time::sleep(Duration::from_millis(600)).await;
        let replacement = own(home.path()).await.unwrap();
        replacement.peer_proof(b"peer").await.unwrap();
        assert!(lost.peer_proof(b"peer").await.is_err());
    }

    /// Several nodes with the validator's identity push each other out while the signer restarts.
    #[tokio::test(flavor = "multi_thread")]
    async fn changing_sessions_never_release_two_payloads_for_one_vote() {
        let home = tempfile::tempdir().unwrap();
        let key = PrivateKey::from_seed(SignatureSuite::Ed25519, [7; 32]);
        let address = Address::from_public_key(&key.public_key());
        let journal = home.path().join(JOURNAL);
        drop(SigningFence::open(&journal, [1; 32], address, b"peer", false).unwrap());
        let released = Arc::new(std::sync::Mutex::new(std::collections::BTreeMap::new()));
        let nodes: Vec<_> = (0..4u8)
            .map(|node| {
                let (home, released) = (home.path().to_owned(), released.clone());
                tokio::spawn(async move {
                    for turn in 0u64.. {
                        let start = SignerStart::WalRestart;
                        let socket = home.join(SOCKET);
                        let peer = b"peer".to_vec();
                        let Ok(session) =
                            Client::connect(&socket, [1; 32], address, peer, 1000, start).await
                        else {
                            tokio::time::sleep(Duration::from_millis(1)).await;
                            continue;
                        };
                        for next in [0, 1, 1, 0] {
                            // Every node asks for the last released height or the one after.
                            let last = released
                                .lock()
                                .unwrap()
                                .last_key_value()
                                .map_or(0, |v| *v.0);
                            let height = (last + next).max(1);
                            let body = vote_at(height, address, node).body;
                            let bytes = signing_bytes([1; 32], Purpose::Vote, &body).unwrap();
                            // An impatient node drops its request at any point.
                            let patience = Duration::from_millis(5 + 15 * (turn % 5));
                            if let Ok(Ok(_)) = timeout(patience, session.sign(&bytes)).await {
                                let mut released = released.lock().unwrap();
                                assert_eq!(*released.entry(height).or_insert(node), node);
                            }
                        }
                    }
                })
            })
            .collect();
        for _ in 0..12 {
            let mut server =
                Server::open(&journal, [1; 32], b"peer".to_vec(), key.clone()).unwrap();
            server.max_silence = Duration::from_millis(10);
            let listener = bind(&home.path().join(SOCKET)).await.unwrap();
            let _ = timeout(Duration::from_millis(250), server.run(listener)).await;
        }
        for node in nodes {
            assert!(!node.is_finished(), "a second payload was released");
            node.abort();
        }
        let released = released.lock().unwrap();
        let owners: std::collections::BTreeSet<_> = released.values().collect();
        assert!(released.len() > 20 && owners.len() > 1, "{released:?}");
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn an_owner_with_nothing_to_sign_keeps_its_session() {
        let home = tempfile::tempdir().unwrap();
        let max_silence = KEEP_ALIVE + Duration::from_millis(500);
        serve_first_owner(home.path(), max_silence);
        let owner = own(home.path()).await.unwrap();
        tokio::time::sleep(max_silence + Duration::from_millis(100)).await;
        assert!(own(home.path()).await.is_err());
        owner.peer_proof(b"peer").await.unwrap();
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn exclusive_remote_signer_retains_conflict_fence_after_restart() {
        let dir = tempfile::tempdir().unwrap();
        let socket = dir.path().join(SOCKET);
        let journal = dir.path().join(JOURNAL);
        let domain = [1; 32];
        let peer = b"approved-peer".to_vec();
        let key = PrivateKey::from_seed(SignatureSuite::MlDsa65, [7; 32]);
        let public = key.public_key();
        let address = Address::from_public_key(&public);

        let services = || Server::open(&journal, domain, peer.clone(), key.clone());
        assert!(services().is_err());
        drop(SigningFence::open(&journal, domain, address, &peer, false).unwrap());
        let server = services().unwrap();
        let listener = bind(&socket).await.unwrap();
        let running = tokio::spawn(async move { server.run(listener).await });
        let signer = |head, start| {
            XianSigner::connect_remote(&socket, domain, public.clone(), peer.clone(), head, start)
        };
        let active = signer(0, SignerStart::First).await.unwrap();
        let observer = active.observer();
        assert!(observer.status(None).session_up);
        assert_eq!(
            observer.status(None).mode,
            crate::consensus::telemetry::Mode::Remote
        );
        assert!(
            signer(0, SignerStart::First).await.is_err(),
            "standby signed concurrently"
        );
        assert!(active.sign_vote(vote(Address([5; 20]), 8)).await.is_err());
        let expected = XianSigner::new(domain, key.clone())
            .sign_vote(vote(address, 8))
            .await
            .unwrap()
            .unwrap();
        let signature = active.sign_vote(vote(address, 8)).await.unwrap().unwrap();
        assert_eq!(
            expected.signature.as_bytes(),
            signature.signature.as_bytes()
        );
        assert_eq!(observer.status(None).last_prevote_height, 1);
        assert_eq!(observer.status(None).failures_total, 0);
        assert!(active.sign_vote(vote(address, 9)).await.is_err());
        assert_eq!(observer.status(None).failures_total, 1);
        assert!(
            active
                .sign_validator_proof(public.as_bytes().to_vec(), b"other-peer".to_vec())
                .await
                .is_err()
        );

        running.abort();
        let _ = running.await;
        let mut failure = active.remote_signer_failure().unwrap();
        assert!(active.sign_vote(vote(address, 8)).await.is_err());
        failure.wait_for(|&failed| failed).await.unwrap();
        assert!(!observer.status(None).session_up);
        assert_eq!(observer.status(None).failures_total, 2);
        assert_eq!(observer.status(None).last_prevote_height, 1);
        let server = services().unwrap();
        let listener = bind(&socket).await.unwrap();
        let running = tokio::spawn(async move { server.run(listener).await });
        assert!(
            signer(0, SignerStart::First).await.is_err(),
            "used signer accepted a blank validator store"
        );
        assert!(signer(0, SignerStart::CertifiedCheckpoint).await.is_err());
        let restarted = signer(0, SignerStart::WalRestart).await.unwrap();
        let restart_status = restarted.observer().status(None);
        assert!(restart_status.session_up);
        assert_eq!(restart_status.last_prevote_height, 0);
        assert_eq!(restart_status.failures_total, 0);
        assert!(restarted.sign_vote(vote(address, 9)).await.is_err());
        let retry = restarted
            .sign_vote(vote(address, 8))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(retry.signature.as_bytes(), expected.signature.as_bytes());
        drop(restarted);
        // A fresh store requires a certified height at or beyond the last signed one.
        let replacement = timeout(DEADLINE, async {
            loop {
                if let Ok(replacement) = signer(1, SignerStart::CertifiedCheckpoint).await {
                    break replacement;
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        assert!(replacement.sign_vote(vote(address, 8)).await.is_err());
        assert!(replacement.sign_vote(vote_at(2, address, 8)).await.is_ok());
        running.abort();
        let _ = running.await;
        let server = services().unwrap();
        assert!(server.fence.check_start(0, true).is_err());
    }

    #[test]
    fn remote_consensus_payload_rejects_foreign_domain_and_trailing_bytes() {
        let domain = [1; 32];
        let address = Address([2; 20]);
        let signed =
            super::super::signing_bytes(domain, Purpose::Vote, &vote(address, 9).body).unwrap();
        assert!(scope(domain, address, &signed).is_ok());
        assert!(scope([3; 32], address, &signed).is_err());
        let mut malformed = signed;
        malformed.push(0);
        assert!(scope(domain, address, &malformed).is_err());
    }
}
