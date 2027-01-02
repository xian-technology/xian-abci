"""Build the strict chain matching the shipped two-note deposit fixture."""

from abci_methods.test_account_registry import proof, record
from abci_node import FOUNDER, GENESIS_TIME
from pqcrypto.sign import ml_dsa_65
from test_matrict_deposit import CHAIN, POOL_ID, RECORD
from test_native_accounts import FOUNDER_ID, VALIDATOR_ID
from xian_accounts import hybrid

from xian.genesis_builder import build_local_network_genesis
from xian.matrict import POOL
from xian.utils.encoding import canonical_json_text


def pool_genesis(*, private_fees=False, single_proof_fees=False, chain_id=CHAIN, pool_id=POOL_ID):
    keys = record()
    validator = {
        "account_public_key": VALIDATOR_ID,
        "validator_key_type": "ml_dsa_65",
        "validator_public_key_hex": ml_dsa_65.generate_keypair()[0].hex(),
    }
    genesis = build_local_network_genesis(
        chain_id=chain_id,
        founder_private_key=FOUNDER.private_key,
        validators=[validator],
        genesis_time=GENESIS_TIME,
        network="local-matrict",
        runtime_features={"zk": False, "matrict": True},
        matrict_pool_id=pool_id,
        private_fees=private_fees,
        single_proof_fees=single_proof_fees,
        account_policy={"version": 2, "transition_chi": 4096},
        account_records={FOUNDER_ID: keys[0].to_dict(), VALIDATOR_ID: record()[0].to_dict()},
    )
    return genesis, keys


def signed(keys, nonce, contract, function, kwargs, *, chi=50_000, chain_id=CHAIN):
    payload = dict(
        sender=FOUNDER_ID,
        chain_id=chain_id,
        nonce=nonce,
        contract=contract,
        function=function,
        kwargs=kwargs,
        chi_supplied=chi,
    )
    message = canonical_json_text(payload).encode()
    current, active, _ = keys
    signature = proof(current.active, current.epoch, message, active)
    return hybrid.compact_transaction(message, bytes.fromhex(signature))


def approval(keys):
    return signed(keys, 0, "currency", "approve", {"amount": 1000, "to": POOL})


def mint(keys, nonce=1, **options):
    return signed(keys, nonce, POOL, "deposit", {"record": RECORD}, **options)
