use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
use std::io;

use bytes::Bytes;
use curve25519_dalek_ng::{edwards::CompressedEdwardsY, traits::IsIdentity};
use malachitebft_core_types::{
    self as core, Context, LinearTimeouts, NilOrVal, Round, SignedExtension, VoteType,
};
use malachitebft_signing_ed25519::Ed25519;
pub use malachitebft_signing_ed25519::{PrivateKey, PublicKey};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

mod codec;
mod signing;
#[cfg(test)]
mod tests;

pub use codec::XianCodec;
use codec::{WireSignature, decode, encode, invalid_data};
pub use signing::{XianSigner, XianVerifier};

const BLOCK_PREFIX: &[u8] = b"xian-malachite-block-v1";
pub const MAX_BLOCK_TXS: usize = 8192;

#[derive(
    Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize,
)]
pub struct Height(pub u64);

impl fmt::Display for Height {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.0.fmt(formatter)
    }
}

impl core::Height for Height {
    const ZERO: Self = Self(0);
    const INITIAL: Self = Self(1);

    fn increment_by(&self, count: u64) -> Self {
        Self(self.0.saturating_add(count))
    }

    fn decrement_by(&self, count: u64) -> Option<Self> {
        self.0.checked_sub(count).map(Self)
    }

    fn as_u64(&self) -> u64 {
        self.0
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub struct Address(pub [u8; 20]);

impl Address {
    pub fn from_public_key(key: &PublicKey) -> Self {
        let hash = Sha256::digest(key.as_bytes());
        let mut address = [0; 20];
        address.copy_from_slice(&hash[..20]);
        Self(address)
    }
}

impl fmt::Display for Address {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(&hex::encode_upper(self.0))
    }
}

impl core::Address for Address {}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
pub struct BlockId(pub [u8; 32]);

impl BlockId {
    pub fn from_block_bytes(data: &[u8]) -> Self {
        let mut hash = Sha256::new();
        hash.update(BLOCK_PREFIX);
        hash.update(data);
        Self(hash.finalize().into())
    }
}

impl fmt::Display for BlockId {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(&hex::encode_upper(self.0))
    }
}

impl core::Value for BlockId {
    type Id = Self;

    fn id(&self) -> Self::Id {
        *self
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct BlockValue {
    pub height: u64,
    pub time_nanos: u64,
    pub proposer: Address,
    #[serde(with = "serde_bytes")]
    pub previous_app_hash: Vec<u8>,
    #[serde(with = "transaction_bytes")]
    pub txs: Vec<Vec<u8>>,
    pub previous_commit: Option<Vec<u8>>,
}

impl BlockValue {
    pub fn encode(&self) -> io::Result<Bytes> {
        encode(self)
    }

    pub fn decode(data: &[u8]) -> io::Result<Self> {
        let block: Self = decode(data)?;
        if block.encode()?.as_ref() != data {
            return Err(invalid_data("non-canonical block encoding"));
        }
        Ok(block)
    }

    #[cfg(test)]
    pub fn id(&self) -> BlockId {
        BlockId::from_block_bytes(&postcard::to_allocvec(self).expect("serializable block"))
    }
}

mod transaction_bytes {
    use std::fmt;

    use serde::de::{Error as _, SeqAccess, Visitor};
    use serde::ser::Error as _;
    use serde::{Deserializer, Serializer};
    use serde_bytes::{ByteBuf, Bytes};

    use super::MAX_BLOCK_TXS;

    const COUNT_LIMIT: &str = "block exceeds transaction count limit";

    pub fn serialize<S: Serializer>(txs: &[Vec<u8>], serializer: S) -> Result<S::Ok, S::Error> {
        if txs.len() > MAX_BLOCK_TXS {
            return Err(S::Error::custom(COUNT_LIMIT));
        }
        serializer.collect_seq(txs.iter().map(|tx| Bytes::new(tx)))
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<Vec<Vec<u8>>, D::Error> {
        deserializer.deserialize_seq(Transactions)
    }

    struct Transactions;

    impl<'de> Visitor<'de> for Transactions {
        type Value = Vec<Vec<u8>>;

        fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
            write!(formatter, "at most {MAX_BLOCK_TXS} block transactions")
        }

        fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
            let count = seq.size_hint().unwrap_or_default();
            if count > MAX_BLOCK_TXS {
                return Err(A::Error::custom(COUNT_LIMIT));
            }

            let mut txs = Vec::with_capacity(count);
            while let Some(tx) = seq.next_element::<ByteBuf>()? {
                if txs.len() == MAX_BLOCK_TXS {
                    return Err(A::Error::custom(COUNT_LIMIT));
                }
                txs.push(tx.into_vec());
            }
            Ok(txs)
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Proposal {
    height: Height,
    round: Round,
    value: BlockId,
    pol_round: Round,
    proposer: Address,
}

impl core::Proposal<XianContext> for Proposal {
    fn height(&self) -> Height {
        self.height
    }

    fn round(&self) -> Round {
        self.round
    }

    fn value(&self) -> &BlockId {
        &self.value
    }

    fn take_value(self) -> BlockId {
        self.value
    }

    fn pol_round(&self) -> Round {
        self.pol_round
    }

    fn validator_address(&self) -> &Address {
        &self.proposer
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProposalPart {
    pub height: Height,
    pub round: Round,
    pub valid_round: Round,
    pub proposer: Address,
    pub block: Bytes,
    signature: WireSignature,
}

impl core::ProposalPart<XianContext> for ProposalPart {
    fn is_first(&self) -> bool {
        true
    }

    fn is_last(&self) -> bool {
        true
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
struct VoteBody {
    height: Height,
    round: Round,
    value: NilOrVal<BlockId>,
    validator: Address,
    vote_type: VoteType,
}

#[derive(Clone, Debug)]
pub struct Vote {
    body: VoteBody,
    extension: Option<SignedExtension<XianContext>>,
}

impl PartialEq for Vote {
    fn eq(&self, other: &Self) -> bool {
        // Extensions are signed separately and may differ on WAL replay.
        self.body == other.body
    }
}

impl Eq for Vote {}

impl core::Vote<XianContext> for Vote {
    fn height(&self) -> Height {
        self.body.height
    }

    fn round(&self) -> Round {
        self.body.round
    }

    fn value(&self) -> &NilOrVal<BlockId> {
        &self.body.value
    }

    fn take_value(self) -> NilOrVal<BlockId> {
        self.body.value
    }

    fn vote_type(&self) -> VoteType {
        self.body.vote_type
    }

    fn validator_address(&self) -> &Address {
        &self.body.validator
    }

    fn extension(&self) -> Option<&SignedExtension<XianContext>> {
        self.extension.as_ref()
    }

    fn take_extension(&mut self) -> Option<SignedExtension<XianContext>> {
        self.extension.take()
    }

    fn extend(mut self, extension: SignedExtension<XianContext>) -> Self {
        self.extension = Some(extension);
        self
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(try_from = "WireValidator", into = "WireValidator")]
pub struct Validator {
    pub address: Address,
    pub public_key: PublicKey,
    pub power: u64,
}

impl Validator {
    pub fn new(public_key: PublicKey, power: u64) -> Self {
        Self {
            address: Address::from_public_key(&public_key),
            public_key,
            power,
        }
    }
}

fn check_validator_key(public_key: &PublicKey) -> io::Result<()> {
    let compressed = CompressedEdwardsY(*public_key.as_bytes());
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

impl core::Validator<XianContext> for Validator {
    fn address(&self) -> &Address {
        &self.address
    }

    fn public_key(&self) -> &PublicKey {
        &self.public_key
    }

    fn voting_power(&self) -> u64 {
        self.power
    }
}

#[derive(Clone, Serialize, Deserialize)]
struct WireValidator {
    public_key: [u8; 32],
    power: u64,
}

impl TryFrom<WireValidator> for Validator {
    type Error = io::Error;

    fn try_from(value: WireValidator) -> Result<Self, Self::Error> {
        let key = PublicKey::from_bytes(value.public_key).map_err(invalid_data)?;
        Ok(Self::new(key, value.power))
    }
}

impl From<Validator> for WireValidator {
    fn from(value: Validator) -> Self {
        Self {
            public_key: *value.public_key.as_bytes(),
            power: value.power,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(try_from = "Vec<Validator>", into = "Vec<Validator>")]
pub struct ValidatorSet {
    validators: Vec<Validator>,
    power: u64,
}

impl ValidatorSet {
    pub fn new(mut validators: Vec<Validator>) -> io::Result<Self> {
        if validators.is_empty() {
            return Err(invalid_data("the validator set is empty"));
        }
        let power = Self::validate(&validators)?;
        validators.sort_unstable_by_key(|v| (std::cmp::Reverse(v.power), v.address));
        Ok(Self { validators, power })
    }

    fn validate(validators: &[Validator]) -> io::Result<u64> {
        let mut known = BTreeSet::new();
        let mut total = 0u64;
        for validator in validators {
            if validator.address != Address::from_public_key(&validator.public_key) {
                return Err(invalid_data(
                    "validator address does not match the public key",
                ));
            }
            if validator.power == 0 || !known.insert(validator.address) {
                return Err(invalid_data("duplicate or zero-power validator"));
            }
            check_validator_key(&validator.public_key)?;
            total = total
                .checked_add(validator.power)
                .ok_or_else(|| invalid_data("total voting power is too large"))?;
        }
        Ok(total)
    }

    pub fn validators(&self) -> &[Validator] {
        &self.validators
    }

    pub fn apply_updates(&self, updates: Vec<Validator>) -> io::Result<Self> {
        if updates.is_empty() {
            return Ok(self.clone());
        }
        let mut validators = self
            .validators
            .iter()
            .map(|v| (v.address, *v))
            .collect::<BTreeMap<_, _>>();
        let mut updated = BTreeSet::new();
        for update in updates {
            if !updated.insert(update.address) {
                return Err(invalid_data("duplicate validator update"));
            }
            if update.power == 0 {
                validators.remove(&update.address);
            } else {
                validators.insert(update.address, update);
            }
        }
        Self::new(validators.into_values().collect())
    }
}

impl TryFrom<Vec<Validator>> for ValidatorSet {
    type Error = io::Error;

    fn try_from(value: Vec<Validator>) -> Result<Self, Self::Error> {
        Self::new(value)
    }
}

impl From<ValidatorSet> for Vec<Validator> {
    fn from(value: ValidatorSet) -> Self {
        value.validators
    }
}

impl core::ValidatorSet<XianContext> for ValidatorSet {
    fn count(&self) -> usize {
        self.validators.len()
    }

    fn total_voting_power(&self) -> u64 {
        self.power
    }

    fn get_by_address(&self, address: &Address) -> Option<&Validator> {
        self.validators.iter().find(|v| v.address == *address)
    }

    fn get_by_index(&self, index: usize) -> Option<&Validator> {
        self.validators.get(index)
    }
}

#[derive(Clone, Copy, Debug)]
pub struct XianContext;

impl Context for XianContext {
    type Address = Address;
    type Height = Height;
    type ProposalPart = ProposalPart;
    type Proposal = Proposal;
    type Validator = Validator;
    type ValidatorSet = ValidatorSet;
    type Timeouts = LinearTimeouts;
    type Value = BlockId;
    type Vote = Vote;
    type Extension = Bytes;
    type SigningScheme = Ed25519;

    fn select_proposer<'a>(
        &self,
        validators: &'a ValidatorSet,
        height: Height,
        round: Round,
    ) -> &'a Validator {
        let count = validators.validators.len() as u128;
        let offset = u128::from(height.0.saturating_sub(1));
        let round = u128::from(round.as_u32().expect("proposer requires a concrete round"));
        &validators.validators[((offset + round) % count) as usize]
    }

    fn new_proposal(
        &self,
        height: Height,
        round: Round,
        value: BlockId,
        pol_round: Round,
        address: Address,
    ) -> Proposal {
        Proposal {
            height,
            round,
            value,
            pol_round,
            proposer: address,
        }
    }

    fn new_prevote(
        &self,
        height: Height,
        round: Round,
        value: NilOrVal<BlockId>,
        address: Address,
    ) -> Vote {
        new_vote(height, round, value, address, VoteType::Prevote)
    }

    fn new_precommit(
        &self,
        height: Height,
        round: Round,
        value: NilOrVal<BlockId>,
        address: Address,
    ) -> Vote {
        new_vote(height, round, value, address, VoteType::Precommit)
    }
}

fn new_vote(
    height: Height,
    round: Round,
    value: NilOrVal<BlockId>,
    validator: Address,
    vote_type: VoteType,
) -> Vote {
    Vote {
        body: VoteBody {
            height,
            round,
            value,
            validator,
            vote_type,
        },
        extension: None,
    }
}
