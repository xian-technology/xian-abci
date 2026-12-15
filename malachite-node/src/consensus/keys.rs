use std::borrow::Cow;
use std::fmt;
use std::io;
use std::sync::Arc;

use curve25519_dalek_ng::{edwards::CompressedEdwardsY, traits::IsIdentity};
use libcrux_ml_dsa::ml_dsa_65::{
    MLDSA65Signature, MLDSA65SigningKey, MLDSA65VerificationKey, generate_key_pair, sign, verify,
};
use malachitebft_core_types::SigningScheme;
use malachitebft_signing::Error as SigningError;
use malachitebft_signing_ed25519::{
    PrivateKey as EdPrivateKey, PublicKey as EdPublicKey, Signature as EdSignature,
};
use serde::de::Error as _;
use serde::{Deserialize, Deserializer, Serialize, Serializer};
use zeroize::Zeroize;

use super::codec::invalid_data;

const ML_DSA_PUBLIC_BYTES: usize = 1952;
const ML_DSA_SIGNATURE_BYTES: usize = 3309;

#[derive(Clone, Copy, Debug, Eq, Ord, PartialEq, PartialOrd, Serialize, Deserialize)]
pub enum SignatureSuite {
    Ed25519,
    MlDsa65,
}

struct SuiteProperties {
    name: &'static str,
    key_type: &'static str,
    max_validators: usize,
    public_bytes: usize,
    signature_bytes: usize,
}

impl SignatureSuite {
    const ALL: [Self; 2] = [Self::Ed25519, Self::MlDsa65];

    const fn properties(self) -> SuiteProperties {
        match self {
            Self::Ed25519 => SuiteProperties {
                name: "ed25519",
                key_type: "tendermint/PubKeyEd25519",
                max_validators: 256,
                public_bytes: 32,
                signature_bytes: 64,
            },
            Self::MlDsa65 => SuiteProperties {
                name: "ml_dsa_65",
                key_type: "cometbft/PubKeyMlDsa65",
                max_validators: 64,
                public_bytes: ML_DSA_PUBLIC_BYTES,
                signature_bytes: ML_DSA_SIGNATURE_BYTES,
            },
        }
    }

    pub const fn genesis_name(self) -> &'static str {
        self.properties().name
    }

    pub const fn genesis_key_type(self) -> &'static str {
        self.properties().key_type
    }

    pub const fn max_validators(self) -> usize {
        self.properties().max_validators
    }

    fn from_encoded_size(len: usize, size: impl Fn(SuiteProperties) -> usize) -> io::Result<Self> {
        Self::ALL
            .into_iter()
            .find(|suite| len == size(suite.properties()))
            .ok_or_else(|| invalid_data("unsupported validator key material length"))
    }
}

#[derive(Clone, Eq, Ord, PartialEq, PartialOrd)]
enum KeyMaterial<Ed, Ml> {
    Ed25519(Ed),
    MlDsa65(Ml),
}

impl<Ed, Ml> KeyMaterial<Ed, Ml> {
    const fn suite(&self) -> SignatureSuite {
        match self {
            Self::Ed25519(_) => SignatureSuite::Ed25519,
            Self::MlDsa65(_) => SignatureSuite::MlDsa65,
        }
    }
}

#[derive(Clone)]
pub struct PrivateKey(KeyMaterial<EdPrivateKey, Arc<MlDsa65Key>>);

struct MlDsa65Key {
    secret: MLDSA65SigningKey,
    public: Arc<[u8; ML_DSA_PUBLIC_BYTES]>,
}

impl Drop for MlDsa65Key {
    fn drop(&mut self) {
        self.secret.as_mut_slice().zeroize();
    }
}

impl PrivateKey {
    pub fn from_seed(suite: SignatureSuite, mut seed: [u8; 32]) -> Self {
        let kind = match suite {
            SignatureSuite::Ed25519 => KeyMaterial::Ed25519(EdPrivateKey::from(seed)),
            SignatureSuite::MlDsa65 => {
                let key = generate_key_pair(seed);
                KeyMaterial::MlDsa65(Arc::new(MlDsa65Key {
                    secret: key.signing_key,
                    public: Arc::new(*key.verification_key.as_ref()),
                }))
            }
        };
        seed.zeroize();
        Self(kind)
    }

    pub const fn suite(&self) -> SignatureSuite {
        self.0.suite()
    }

    pub fn public_key(&self) -> PublicKey {
        PublicKey(match &self.0 {
            KeyMaterial::Ed25519(key) => KeyMaterial::Ed25519(key.public_key()),
            KeyMaterial::MlDsa65(key) => KeyMaterial::MlDsa65(key.public.clone()),
        })
    }

    pub(super) fn sign(&self, message: &[u8]) -> Result<Signature, SigningError> {
        match &self.0 {
            KeyMaterial::Ed25519(key) => Ok(Signature(KeyMaterial::Ed25519(
                key.sign(message).to_bytes(),
            ))),
            KeyMaterial::MlDsa65(key) => {
                // Pure ML-DSA-65 with an empty FIPS 204 context. The caller
                // supplies a domain-separated preimage. FIPS 204 deterministic
                // signing keeps repeated consensus signing inputs stable.
                let signature = sign(&key.secret, message, &[], [0; 32]).map_err(|error| {
                    SigningError::from_source(format!("ML-DSA-65 signing failed: {error:?}"))
                })?;
                // Check on the signing host, before even a remote client sees the proof.
                let proof = Signature(KeyMaterial::MlDsa65(Arc::new(*signature.as_ref())));
                if !self.public_key().verifies(message, &proof) {
                    return Err(SigningError::from_source(
                        "ML-DSA-65 signature self-check failed",
                    ));
                }
                Ok(proof)
            }
        }
    }
}

impl From<[u8; 32]> for PrivateKey {
    fn from(seed: [u8; 32]) -> Self {
        Self::from_seed(SignatureSuite::Ed25519, seed)
    }
}

#[derive(Clone, Eq, PartialEq)]
pub struct PublicKey(KeyMaterial<EdPublicKey, Arc<[u8; ML_DSA_PUBLIC_BYTES]>>);

impl PublicKey {
    pub fn decode(suite: SignatureSuite, bytes: &[u8]) -> io::Result<Self> {
        match suite {
            SignatureSuite::Ed25519 => Self::from_bytes(
                bytes
                    .try_into()
                    .map_err(|_| invalid_data("invalid Ed25519 public key length"))?,
            ),
            SignatureSuite::MlDsa65 => Ok(Self(KeyMaterial::MlDsa65(Arc::new(
                bytes
                    .try_into()
                    .map_err(|_| invalid_data("invalid ML-DSA-65 public key length"))?,
            )))),
        }
    }

    pub fn from_bytes(bytes: [u8; 32]) -> io::Result<Self> {
        check_ed25519(bytes)?;
        let key = EdPublicKey::from_bytes(bytes).map_err(invalid_data)?;
        Ok(Self(KeyMaterial::Ed25519(key)))
    }

    pub const fn suite(&self) -> SignatureSuite {
        self.0.suite()
    }

    pub fn as_bytes(&self) -> &[u8] {
        match &self.0 {
            KeyMaterial::Ed25519(key) => key.as_bytes(),
            KeyMaterial::MlDsa65(key) => key.as_slice(),
        }
    }

    pub(super) fn verifies(&self, message: &[u8], signature: &Signature) -> bool {
        match (&self.0, &signature.0) {
            (KeyMaterial::Ed25519(key), KeyMaterial::Ed25519(raw)) => {
                key.verify(message, &EdSignature::from_bytes(*raw)).is_ok()
            }
            (KeyMaterial::MlDsa65(key), KeyMaterial::MlDsa65(raw)) => verify(
                &MLDSA65VerificationKey::new(**key),
                message,
                &[],
                &MLDSA65Signature::new(**raw),
            )
            .is_ok(),
            _ => false,
        }
    }
}

fn check_ed25519(bytes: [u8; 32]) -> io::Result<()> {
    let compressed = CompressedEdwardsY(bytes);
    let point = compressed
        .decompress()
        .ok_or_else(|| invalid_data("validator public key is not an Edwards point"))?;
    // The upstream signature API accepts ZIP 215 encodings. Validator identities
    // require a canonical, non-identity point in the prime-order subgroup.
    if point.compress() != compressed || point.is_identity() || !point.is_torsion_free() {
        return Err(invalid_data(
            "validator public key is not a canonical prime-order key",
        ));
    }
    Ok(())
}

#[derive(Clone, Eq, Ord, PartialEq, PartialOrd)]
pub struct Signature(KeyMaterial<[u8; 64], Arc<[u8; ML_DSA_SIGNATURE_BYTES]>>);

impl Signature {
    fn decode(suite: SignatureSuite, bytes: &[u8]) -> io::Result<Self> {
        Ok(Self(match suite {
            SignatureSuite::Ed25519 => KeyMaterial::Ed25519(
                bytes
                    .try_into()
                    .map_err(|_| invalid_data("invalid Ed25519 signature length"))?,
            ),
            SignatureSuite::MlDsa65 => KeyMaterial::MlDsa65(Arc::new(
                bytes
                    .try_into()
                    .map_err(|_| invalid_data("invalid ML-DSA-65 signature length"))?,
            )),
        }))
    }

    pub const fn suite(&self) -> SignatureSuite {
        self.0.suite()
    }

    pub fn as_bytes(&self) -> &[u8] {
        match &self.0 {
            KeyMaterial::Ed25519(raw) => raw,
            KeyMaterial::MlDsa65(raw) => raw.as_slice(),
        }
    }
}

#[derive(Serialize, Deserialize)]
struct WireKeyMaterial<'a> {
    suite: SignatureSuite,
    #[serde(borrow, with = "serde_bytes")]
    bytes: Cow<'a, [u8]>,
}

macro_rules! implement_wire_key_material {
    ($material:ty) => {
        impl fmt::Debug for $material {
            fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter
                    .debug_struct(stringify!($material))
                    .field("suite", &self.suite())
                    .finish_non_exhaustive()
            }
        }

        impl Serialize for $material {
            fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
                WireKeyMaterial {
                    suite: self.suite(),
                    bytes: Cow::Borrowed(self.as_bytes()),
                }
                .serialize(serializer)
            }
        }

        impl<'de> Deserialize<'de> for $material {
            fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
                let material = WireKeyMaterial::deserialize(deserializer)?;
                Self::decode(material.suite, &material.bytes).map_err(D::Error::custom)
            }
        }
    };
}

implement_wire_key_material!(PublicKey);
implement_wire_key_material!(Signature);

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct XianSigningScheme;

impl SigningScheme for XianSigningScheme {
    type DecodingError = io::Error;
    type Signature = Signature;
    type PublicKey = PublicKey;
    type PrivateKey = PrivateKey;

    // Malachite's validator proof length-prefixes the standard raw key.
    fn decode_public_key(bytes: &[u8]) -> io::Result<PublicKey> {
        let suite = SignatureSuite::from_encoded_size(bytes.len(), |suite| suite.public_bytes)?;
        PublicKey::decode(suite, bytes)
    }

    fn encode_public_key(key: &PublicKey) -> Vec<u8> {
        key.as_bytes().to_vec()
    }

    fn decode_signature(bytes: &[u8]) -> io::Result<Signature> {
        let suite = SignatureSuite::from_encoded_size(bytes.len(), |suite| suite.signature_bytes)?;
        Signature::decode(suite, bytes)
    }

    fn encode_signature(signature: &Signature) -> Vec<u8> {
        signature.as_bytes().to_vec()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mldsa_signer_rejects_mismatched_key_material_before_releasing_a_signature() {
        let mut signer = PrivateKey::from_seed(SignatureSuite::MlDsa65, [1; 32]);
        let KeyMaterial::MlDsa65(key) = &mut signer.0 else {
            unreachable!()
        };
        // Model a fault in the signing host's key material.
        Arc::get_mut(key).unwrap().public = Arc::new([0; ML_DSA_PUBLIC_BYTES]);
        assert!(signer.sign(b"validator message").is_err());
    }
}
