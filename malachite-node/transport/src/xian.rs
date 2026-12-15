//! Xian's fixed TCP profile. Pins can be revoked in place but never added at runtime.
//! The TLS CertificateVerify signature covers the transcript, including ALPN.
use std::{
    collections::BTreeMap,
    io,
    sync::{Arc, OnceLock},
};

use ::aws_lc_rs::signature::{KeyPair, ML_DSA_65_SIGNING, PqdsaKeyPair};
use futures::{AsyncRead, AsyncWrite, future::Either};
use futures_rustls::{TlsAcceptor, TlsConnector, TlsStream};
use libp2p_identity::PeerId;
use rustls::{
    ClientConfig, DigitallySignedStruct, DistinguishedName, Error, ServerConfig, SignatureScheme,
    client::{
        AlwaysResolvesClientRawPublicKeys, Resumption,
        danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier},
    },
    crypto::{aws_lc_rs, verify_tls13_signature_with_raw_key},
    pki_types::{
        CertificateDer, PrivatePkcs8KeyDer, ServerName, SubjectPublicKeyInfoDer, UnixTime,
    },
    server::{
        AlwaysResolvesServerRawPublicKeys, NoServerSessionStorage,
        danger::{ClientCertVerified, ClientCertVerifier},
    },
    sign::CertifiedKey,
};
use sha2::{Digest, Sha256};

pub use crate::session::Session;
use tokio_util::sync::CancellationToken;

pub type Pin = [u8; 32];
pub type Stream<T> = Either<T, Box<Session<T>>>;
pub(crate) static CONSENSUS: OnceLock<Option<Profile>> = OnceLock::new();

pub fn install_consensus(profile: Option<Profile>) -> io::Result<()> {
    CONSENSUS
        .set(profile)
        .map_err(|_| io::Error::other("peer transport already installed"))
}

fn pin(spki: &[u8]) -> Pin {
    Sha256::digest(spki).into()
}

#[derive(Debug)]
struct Member {
    id: PeerId,
    revoked: CancellationToken,
}

#[derive(Debug)]
struct Roster(BTreeMap<Pin, Member>);

impl Roster {
    fn lookup(
        &self,
        leaf: &CertificateDer<'_>,
        chain: &[CertificateDer<'_>],
    ) -> Result<&Member, Error> {
        if !chain.is_empty() {
            return Err(Error::General("expected one raw peer key".into()));
        }
        self.0
            .get(&pin(leaf.as_ref()))
            .filter(|member| !member.revoked.is_cancelled())
            .ok_or_else(|| Error::General("untrusted peer key".into()))
    }
}

// Both directions use the same pinned raw public keys and the same rustls
// signature verifier. A matching pin alone never authenticates the handshake.
macro_rules! peer_proof {
    () => {
        fn requires_raw_public_keys(&self) -> bool {
            true
        }

        fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
            vec![SignatureScheme::ML_DSA_65]
        }

        fn verify_tls12_signature(
            &self,
            _: &[u8],
            _: &CertificateDer<'_>,
            _: &DigitallySignedStruct,
        ) -> Result<HandshakeSignatureValid, Error> {
            Err(Error::General("TLS 1.3 required".into()))
        }

        fn verify_tls13_signature(
            &self,
            message: &[u8],
            key: &CertificateDer<'_>,
            signature: &DigitallySignedStruct,
        ) -> Result<HandshakeSignatureValid, Error> {
            if signature.scheme != SignatureScheme::ML_DSA_65 {
                return Err(Error::General("ML-DSA-65 required".into()));
            }
            verify_tls13_signature_with_raw_key(
                message,
                &SubjectPublicKeyInfoDer::from(key.as_ref()),
                signature,
                &aws_lc_rs::default_provider().signature_verification_algorithms,
            )
        }
    };
}

impl ServerCertVerifier for Roster {
    peer_proof!();

    fn verify_server_cert(
        &self,
        key: &CertificateDer<'_>,
        chain: &[CertificateDer<'_>],
        _: &ServerName<'_>,
        _: &[u8],
        _: UnixTime,
    ) -> Result<ServerCertVerified, Error> {
        self.lookup(key, chain)?;
        Ok(ServerCertVerified::assertion())
    }
}

impl ClientCertVerifier for Roster {
    peer_proof!();

    fn root_hint_subjects(&self) -> &[DistinguishedName] {
        &[]
    }

    fn verify_client_cert(
        &self,
        key: &CertificateDer<'_>,
        chain: &[CertificateDer<'_>],
        _: UnixTime,
    ) -> Result<ClientCertVerified, Error> {
        self.lookup(key, chain)?;
        Ok(ClientCertVerified::assertion())
    }
}

#[derive(Clone)]
pub struct Identity {
    key: Arc<CertifiedKey>,
    header_len: usize,
}

impl Identity {
    pub fn from_seed(seed: &[u8; 32]) -> io::Result<Self> {
        let pair = PqdsaKeyPair::from_seed(&ML_DSA_65_SIGNING, seed)
            .map_err(|_| io::Error::other("invalid ML-DSA seed"))?;
        let der = pair
            .to_pkcs8v1()
            .map_err(|_| io::Error::other("cannot encode ML-DSA key"))?;
        let key = aws_lc_rs::default_provider()
            .key_provider
            .load_private_key(PrivatePkcs8KeyDer::from(der.as_ref().to_vec()).into())
            .map_err(io::Error::other)?;
        let spki = key
            .public_key()
            .ok_or_else(|| io::Error::other("missing peer SPKI"))?;
        // Use the provider's canonical SPKI prefix for all ML-DSA-65 keys.
        let header_len = spki
            .as_ref()
            .strip_suffix(pair.public_key().as_ref())
            .ok_or_else(|| io::Error::other("unexpected ML-DSA public key encoding"))?
            .len();
        Ok(Self {
            header_len,
            key: Arc::new(CertifiedKey::new(
                vec![CertificateDer::from(spki.as_ref().to_vec())],
                key,
            )),
        })
    }

    pub fn pin(&self) -> Pin {
        pin(self.key.cert[0].as_ref())
    }

    /// Convert a raw ML-DSA-65 validator key to the same pin used on the wire.
    pub fn ml_dsa_65_pin(&self, raw: &[u8]) -> io::Result<Pin> {
        let spki = self.key.cert[0].as_ref();
        if raw.len() != spki.len() - self.header_len {
            return Err(io::Error::other("wrong ML-DSA-65 public key length"));
        }
        Ok(Sha256::new()
            .chain_update(&spki[..self.header_len])
            .chain_update(raw)
            .finalize()
            .into())
    }
}

#[derive(Clone)]
pub struct Profile {
    client: TlsConnector,
    server: TlsAcceptor,
    roster: Arc<Roster>,
    protocol: Vec<u8>,
}

impl Profile {
    pub fn new(
        identity: &Identity,
        peers: BTreeMap<Pin, PeerId>,
        domain: [u8; 32],
        service: &'static str,
    ) -> Result<Self, Error> {
        let roster = Arc::new(Roster(
            peers
                .into_iter()
                .map(|(pin, id)| {
                    (
                        pin,
                        Member {
                            id,
                            revoked: CancellationToken::new(),
                        },
                    )
                })
                .collect(),
        ));
        let protocol = [service.as_bytes(), &domain].concat();
        let mut provider = aws_lc_rs::default_provider();
        provider.kx_groups = vec![aws_lc_rs::kx_group::X25519MLKEM768];
        provider.cipher_suites = vec![aws_lc_rs::cipher_suite::TLS13_AES_256_GCM_SHA384];
        let provider = Arc::new(provider);
        let mut server = ServerConfig::builder_with_provider(provider.clone())
            .with_protocol_versions(&[&rustls::version::TLS13])?
            .with_client_cert_verifier(roster.clone())
            .with_cert_resolver(Arc::new(AlwaysResolvesServerRawPublicKeys::new(
                identity.key.clone(),
            )));
        server.send_tls13_tickets = 0;
        server.session_storage = Arc::new(NoServerSessionStorage {});
        server.alpn_protocols = vec![protocol.clone()];
        let mut client = ClientConfig::builder_with_provider(provider)
            .with_protocol_versions(&[&rustls::version::TLS13])?
            .dangerous()
            .with_custom_certificate_verifier(roster.clone())
            .with_client_cert_resolver(Arc::new(AlwaysResolvesClientRawPublicKeys::new(
                identity.key.clone(),
            )));
        client.resumption = Resumption::disabled();
        client.enable_sni = false;
        client.alpn_protocols = vec![protocol.clone()];
        Ok(Self {
            client: Arc::new(client).into(),
            server: Arc::new(server).into(),
            roster,
            protocol,
        })
    }

    /// Revocation applies to all clones, existing sessions and future handshakes.
    pub fn revoke(&self, pin: Pin) -> Option<PeerId> {
        let member = self.roster.0.get(&pin)?;
        if member.revoked.is_cancelled() {
            return None;
        }
        member.revoked.cancel();
        Some(member.id)
    }

    fn authenticated<T>(&self, stream: TlsStream<T>) -> io::Result<(PeerId, Stream<T>)> {
        let session = stream.get_ref().1;
        if session.protocol_version() != Some(rustls::ProtocolVersion::TLSv1_3)
            || session.negotiated_cipher_suite().map(|suite| suite.suite())
                != Some(rustls::CipherSuite::TLS13_AES_256_GCM_SHA384)
            || session
                .negotiated_key_exchange_group()
                .map(|group| group.name())
                != Some(aws_lc_rs::kx_group::X25519MLKEM768.name())
            || !matches!(
                session.handshake_kind(),
                Some(
                    rustls::HandshakeKind::Full | rustls::HandshakeKind::FullWithHelloRetryRequest
                )
            )
        {
            return Err(io::Error::other("unexpected peer TLS handshake profile"));
        }
        if session.alpn_protocol() != Some(&self.protocol) {
            return Err(io::Error::other("peer service or genesis mismatch"));
        }
        let Some([cert]) = session.peer_certificates() else {
            return Err(io::Error::other("missing peer public key"));
        };
        let peer = self.roster.lookup(cert, &[]).map_err(io::Error::other)?;
        Ok((
            peer.id,
            Either::Right(Box::new(Session::new(stream, peer.revoked.clone()))),
        ))
    }

    pub async fn accept<T: AsyncRead + AsyncWrite + Unpin>(
        &self,
        socket: T,
    ) -> io::Result<(PeerId, Stream<T>)> {
        self.authenticated(self.server.accept(socket).await?.into())
    }

    pub async fn connect<T: AsyncRead + AsyncWrite + Unpin>(
        &self,
        socket: T,
    ) -> io::Result<(PeerId, Stream<T>)> {
        let name = ServerName::try_from("peer.invalid").map_err(io::Error::other)?;
        self.authenticated(self.client.connect(name, socket).await?.into())
    }
}
