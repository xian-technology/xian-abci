import time
import unittest
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from contracting.local import ContractingClient
from xian_runtime_types.decimal import ContractingDecimal
from xian_runtime_types.time import Datetime

from xian.config_paths import resolve_contracts_dir
from xian.processor import TxProcessor
from xian.fee_policy import TxFeePolicy
from xian.utils.tx import transaction_bytes

CONTRACTS_DIR = resolve_contracts_dir()


def process_tx(processor, tx, fee_policy=None):
    """The block executor's response for ``tx`` alone in a block (unmetered
    unless ``fee_policy`` says otherwise)."""
    [response] = processor.process_block(
        [tx], [transaction_bytes(tx)], fee_policy=fee_policy or TxFeePolicy.system_unmetered()
    )
    return response


def submission_kwargs_for_file(f):
    # Get the file name only by splitting off directories
    split = f.split("/")
    split = split[-1]

    # Now split off the .s
    split = split.split(".")
    contract_name = split[0]

    with open(f) as file:
        contract_code = file.read()

    return {
        "name": f"con_{contract_name}",
        "code": contract_code,
    }


TEST_SUBMISSION_KWARGS = {
    "sender": "stu",
    "contract_name": "submission",
    "function_name": "submit_contract",
}

node_1 = "7fa496ca2438e487cc45a8a27fd95b2efe373223f7b72868fbab205d686be48e"
node_2 = "dff5d54d9c3cdb04d279c3c0a123d6a73a94e0725d7eac955fdf87298dbe45a6"
node_3 = "6d2476cd66fa277b6077c76cdcd92733040dada2e12a28c3ebb08af44e12be76"
node_4 = "b4d1967e6264bbcd61fd487caf3cafaffdc34be31d0994bf02afdcc2056c053c"
node_5 = "db21a73137672f075f9a8ee142a1aa4839a5deb28ef03a10f3e7e16c87db8f24"
# Validator identities are canonical lowercase 64-hex keys.
NEW_NODE = "aa" * 32


def create_block_meta(dt: datetime = datetime.now()):
    # Get the current time in nanoseconds
    nanos = int(time.mktime(dt.timetuple()) * 1e9 + dt.microsecond * 1e3)
    # Mock b_meta dictionary with current nanoseconds
    return {
        "nanos": nanos,  # Current nanoseconds timestamp
        "height": 123456,  # Example block number
        "chain_id": "test-chain",  # Example chain ID
        "hash": "abc123def456",  # Example block hash
    }


@pytest.mark.usefixtures("node_fixture")
class MyTestCase(unittest.TestCase):
    def setUp(self):
        self.c = ContractingClient(vm_profile="xian_vm_v2", storage_home=self.constants.STORAGE_HOME)
        self.addCleanup(self.c.close)
        self.tx_processor = TxProcessor(client=self.c, protocol=1)
        self.c.flush()
        self.d = self.c.raw_driver

        currency_contract_path = CONTRACTS_DIR / "currency.s.py"
        dao_contract_path = CONTRACTS_DIR / "dao.s.py"
        rewards_contract_path = CONTRACTS_DIR / "rewards.s.py"
        chi_cost_contract_path = CONTRACTS_DIR / "chi_cost.s.py"
        members_contract_path = CONTRACTS_DIR / "validators.s.py"
        foundation_contract_path = CONTRACTS_DIR / "foundation.s.py"

        with open(currency_contract_path) as f:
            contract = f.read()
        balances = {node: 100_000 for node in (node_1, node_2, node_3, node_4, node_5)}
        balances[NEW_NODE] = 1_000_000
        balances["dao"] = "33333333.3"
        self.c.submit(contract, name="currency", constructor_args={"initial_balances": balances})

        with open(dao_contract_path) as f:
            contract = f.read()
        self.c.submit(contract, name="dao")
        self.c.submit((CONTRACTS_DIR / "time_checkpoints.s.py").read_text(), name="time_checkpoints")

        with open(rewards_contract_path) as f:
            contract = f.read()
        self.c.submit(contract, name="rewards", owner="validators")
        self.d.set(
            key="rewards.S:value",
            value=[
                ContractingDecimal("0.88"),
                ContractingDecimal("0.01"),
                ContractingDecimal("0.01"),
                ContractingDecimal("0.1"),
            ],
        )

        with open(chi_cost_contract_path) as f:
            contract = f.read()
        self.c.submit(contract, name="chi_cost", owner="validators")
        self.d.set(key="chi_cost.S:value", value=20)

        self.c.submit((CONTRACTS_DIR / "validator_penalties.s.py").read_text(), name="validator_penalties")

        with open(members_contract_path) as f:
            contract = f.read()
        self.c.submit(
            contract,
            name="validators",
            constructor_args={
                "genesis_registration_fee": 100000,
                "max_validators": 6,
                "genesis_nodes": [
                    node_1,
                    node_2,
                    node_3,
                    node_4,
                    node_5,
                ],
            },
        )

        with open(foundation_contract_path) as f:
            contract = f.read()
        self.c.submit(
            contract,
            name="foundation",
            constructor_args={"vk": node_1},
        )

        self.currency = self.c.get_contract_proxy("currency")
        self.dao = self.c.get_contract_proxy("dao")
        self.rewards = self.c.get_contract_proxy("rewards")
        self.chi_cost = self.c.get_contract_proxy("chi_cost")
        self.validators = self.c.get_contract_proxy("validators")
        self.keep_time(1)

    def keep_time(self, height):
        """What a node does at the start of each block."""
        self.c.get_contract_proxy("time_checkpoints").process_time_anchors(
            signer="__time_checkpoints__",
            environment={"block_num": height, "now": Datetime(*datetime.now().timetuple()[:6])},
        )

    def tearDown(self):
        self.d.flush_full()

    def register(self):
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": NEW_NODE,
                    "contract": "currency",
                    "function": "approve",
                    "kwargs": {"amount": 100000, "to": "validators"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": {"nanos": 0, "hash": "0x0", "height": 0, "chain_id": "test-chain"},
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": NEW_NODE,
                    "contract": "validators",
                    "function": "register",
                    "kwargs": {},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": {"nanos": 0, "hash": "0x0", "height": 0, "chain_id": "test-chain"},
            }
        )

    def unregister(self):
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": NEW_NODE,
                    "contract": "validators",
                    "function": "unregister",
                    "kwargs": {},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": {"nanos": 0, "hash": "0x0", "height": 0, "chain_id": "test-chain"},
            }
        )

    def vote_in(self):
        block_meta = create_block_meta(datetime.now())
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_1,
                    "contract": "validators",
                    "function": "propose_vote",
                    "kwargs": {"type_of_vote": "add_member", "arg": NEW_NODE},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_2,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_3,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_4,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )

    def vote_out(self, block_meta=None):
        if block_meta is None:
            block_meta = create_block_meta(datetime.now())
        vote = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_1,
                    "contract": "validators",
                    "function": "propose_vote",
                    "kwargs": {
                        "type_of_vote": "remove_member",
                        "arg": NEW_NODE,
                    },
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        # breakpoint()
        vote2 = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_2,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 2, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        vote3 = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_3,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 2, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        vote4 = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_4,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 2, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        vote5 = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_5,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 2, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        return [vote, vote2, vote3, vote4, vote5]

    def vote_jail(self, block_meta=None):
        if block_meta is None:
            block_meta = create_block_meta(datetime.now())
        vote = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_1,
                    "contract": "validators",
                    "function": "propose_vote",
                    "kwargs": {
                        "type_of_vote": "jail_member",
                        "arg": {"member": NEW_NODE, "reason": "maintenance"},
                    },
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        vote2 = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_2,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 2, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        vote3 = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_3,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 2, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        vote4 = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_4,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 2, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        vote5 = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_5,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 2, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        return [vote, vote2, vote3, vote4, vote5]

    def vote_unjail(self, block_meta=None):
        if block_meta is None:
            block_meta = create_block_meta(datetime.now())
        vote = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_1,
                    "contract": "validators",
                    "function": "propose_vote",
                    "kwargs": {
                        "type_of_vote": "unjail_member",
                        "arg": NEW_NODE,
                    },
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        vote2 = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_2,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 3, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        vote3 = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_3,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 3, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        vote4 = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_4,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 3, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        return [vote, vote2, vote3, vote4]

    def vote_slash(self, block_meta=None, slash_bps=2500, reason="equivocation"):
        if block_meta is None:
            block_meta = create_block_meta(datetime.now())
        vote = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_1,
                    "contract": "validators",
                    "function": "propose_vote",
                    "kwargs": {
                        "type_of_vote": "slash_member",
                        "arg": {
                            "member": NEW_NODE,
                            "slash_bps": slash_bps,
                            "reason": reason,
                        },
                    },
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        proposal_id = self.validators.total_votes.get()
        votes = [vote]
        for sender in [node_2, node_3, node_4, node_5]:
            votes.append(
                process_tx(
                    self.tx_processor,
                    tx={
                        "payload": {
                            "sender": sender,
                            "contract": "validators",
                            "function": "vote",
                            "kwargs": {"proposal_id": proposal_id, "vote": "yes"},
                            "chi_supplied": 1000,
                        },
                        "metadata": {"signature": "abc"},
                        "b_meta": block_meta,
                    }
                )
            )
        return votes

    def vote_in_and_unregister(self):
        block_meta = create_block_meta(datetime.now())
        vote = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_1,
                    "contract": "validators",
                    "function": "propose_vote",
                    "kwargs": {"type_of_vote": "add_member", "arg": NEW_NODE},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        self.unregister()
        vote2 = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_2,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        vote3 = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_3,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        vote4 = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_4,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        return [vote, vote2, vote3, vote4]

    def vote_chi_cost(self):
        block_meta = create_block_meta(datetime.now())
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_1,
                    "contract": "validators",
                    "function": "propose_vote",
                    "kwargs": {"type_of_vote": "chi_cost_change", "arg": 30},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_2,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_3,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_4,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )

    def vote_reward_change(self):
        block_meta = create_block_meta(datetime.now())
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_1,
                    "contract": "validators",
                    "function": "propose_vote",
                    "kwargs": {
                        "type_of_vote": "reward_change",
                        "arg": [{"__fixed__": "0.7"}, 0, 0, {"__fixed__": "0.3"}],
                    },
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_3,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_4,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_2,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )

    def vote_dao_payout(self):
        block_meta = create_block_meta(datetime.now())
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_1,
                    "contract": "validators",
                    "function": "propose_vote",
                    "kwargs": {
                        "type_of_vote": "dao_payout",
                        "arg": {"amount": 100000, "to": NEW_NODE, "contract_name": "currency"},
                    },
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_2,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_3,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_4,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )

    def vote_reg_fee_change(self):
        block_meta = create_block_meta(datetime.now())
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_1,
                    "contract": "validators",
                    "function": "propose_vote",
                    "kwargs": {
                        "type_of_vote": "change_registration_fee",
                        "arg": 200000,
                    },
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_2,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_3,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_4,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )

    def vote_types_change(self):
        block_meta = create_block_meta(datetime.now())
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_1,
                    "contract": "validators",
                    "function": "propose_vote",
                    "kwargs": {
                        "type_of_vote": "change_types",
                        "arg": [
                            "add_member",
                            "remove_member",
                            "jail_member",
                            "unjail_member",
                            "slash_member",
                            "set_member_power",
                            "change_registration_fee",
                            "chi_cost_change",
                            "change_types",
                            "update_policy",
                            "topic_vote",
                        ],
                    },
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_2,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_3,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_4,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )

    def announce_leave(self, block_meta=None):
        if block_meta is None:
            block_meta = create_block_meta(datetime.now())
        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": NEW_NODE,
                    "contract": "validators",
                    "function": "announce_leave",
                    "kwargs": {},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )

    def leave(self, block_meta=None):
        if block_meta is None:
            block_meta = create_block_meta(datetime.now() + timedelta(days=8))
        leave = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": NEW_NODE,
                    "contract": "validators",
                    "function": "leave",
                    "kwargs": {},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        return leave

    def test_register(self):
        self.register()
        self.assertEqual(self.validators.pending_registrations[NEW_NODE], True)
        self.assertEqual(self.currency.balances[NEW_NODE], 900000)

    def assert_stake_is_unbonding(self):
        """The registration payment waits like all own stake and is not paid back at once."""
        self.assertEqual(self.currency.balances[NEW_NODE], 900000)
        [unbond] = self.validators.get_pending_unbond_ids(owner=NEW_NODE)
        self.assertEqual(self.validators.get_pending_unbond(unbond_id=unbond)["amount"], 100000)

    def test_unregister(self):
        self.register()
        self.unregister()
        self.assertEqual(self.validators.pending_registrations[NEW_NODE], False)
        self.assert_stake_is_unbonding()

    def test_register_propose_unregister_and_validate(self):
        self.register()
        self.assertEqual(self.validators.pending_registrations[NEW_NODE], True)
        self.assertEqual(self.currency.balances[NEW_NODE], 900000)

        res = self.vote_in_and_unregister()

        # A proposal whose member withdrew is rejected when it would
        # finalize; the vote returns the final record instead of failing.
        final_vote = res[3].get("tx_result")
        assert final_vote["status"] == 0
        assert final_vote["result"]["finalized"] is True
        assert final_vote["result"]["status"] == "rejected"

        self.assertEqual(self.validators.pending_registrations[NEW_NODE], False)
        self.assert_stake_is_unbonding()

        nodes = self.validators.active_validators.get()
        self.assertNotIn(
            NEW_NODE,
            nodes,
            "The node should not be in the list of validators after unregistering.",
        )

    def test_vote_in_node(self):
        self.register()
        self.vote_in()
        self.assertEqual(self.validators.votes[1]["yes"], 4)
        self.assertEqual(self.validators.votes[1]["no"], 0)
        self.assertEqual(self.validators.votes[1]["finalized"], True)
        nodes = self.validators.active_validators.get()
        self.assertIn(NEW_NODE, nodes)

    def test_validator_governance_vote_records_and_events(self):
        block_meta = create_block_meta(datetime.now())
        proposal = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_1,
                    "contract": "validators",
                    "function": "propose_vote",
                    "kwargs": {
                        "type_of_vote": "topic_vote",
                        "arg": {"topic": "governance-ui-read-model"},
                    },
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        self.assertEqual(
            [
                event["event"]
                for event in proposal["tx_result"]["events"]
                if event["event"].startswith("ValidatorProposal")
            ],
            ["ValidatorProposalSubmitted", "ValidatorProposalVoted"],
        )
        self.assertEqual(
            self.validators.get_vote_record(proposal_id=1, voter=node_1),
            {
                "proposal_id": 1,
                "voter": node_1,
                "vote": "yes",
                "weight": 10,
            },
        )
        self.assertEqual(
            self.validators.get_vote_voter_snapshot(proposal_id=1),
            [node_1, node_2, node_3, node_4, node_5],
        )

        for voter in [node_2, node_3]:
            process_tx(
                self.tx_processor,
                tx={
                    "payload": {
                        "sender": voter,
                        "contract": "validators",
                        "function": "vote",
                        "kwargs": {"proposal_id": 1, "vote": "yes"},
                        "chi_supplied": 1000,
                    },
                    "metadata": {"signature": "abc"},
                    "b_meta": block_meta,
                }
            )

        approval = process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_4,
                    "contract": "validators",
                    "function": "vote",
                    "kwargs": {"proposal_id": 1, "vote": "yes"},
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": block_meta,
            }
        )
        self.assertEqual(self.validators.votes[1]["status"], "approved")
        self.assertEqual(
            [
                event["event"]
                for event in approval["tx_result"]["events"]
                if event["event"].startswith("ValidatorProposal")
            ],
            ["ValidatorProposalVoted", "ValidatorProposalApproved"],
        )
        self.assertEqual(
            self.validators.get_vote_records(proposal_id=1)[3],
            {
                "proposal_id": 1,
                "voter": node_4,
                "vote": "yes",
                "weight": 10,
            },
        )

    def test_vote_out_node(self):
        self.register()
        self.vote_in()
        self.vote_out()
        self.assertEqual(self.validators.votes[2]["yes"], 5)
        self.assertEqual(self.validators.votes[2]["no"], 0)
        self.assertEqual(self.validators.votes[2]["finalized"], True)
        nodes = self.validators.active_validators.get()
        self.assertNotIn(NEW_NODE, nodes)

    def test_announce_leave(self):
        self.register()
        self.vote_in()
        self.announce_leave()

    def test_leave(self):
        self.register()
        self.vote_in()
        self.announce_leave()
        self.leave()
        self.assertEqual(self.validators.pending_leave[NEW_NODE], False)

    def test_leave_not_pending(self):
        self.register()
        leave_res = self.leave().get("tx_result").get("result")
        self.assertEqual(leave_res, "AssertionError('Not pending.')")

    def test_expired_proposal(self):
        proposal_block_meta = create_block_meta(datetime.now())
        expired_block_meta = create_block_meta(datetime.now() + timedelta(days=8))

        # Propose

        process_tx(
            self.tx_processor,
            tx={
                "payload": {
                    "sender": node_1,
                    "contract": "validators",
                    "function": "propose_vote",
                    "kwargs": {
                        "type_of_vote": "change_registration_fee",
                        "arg": 200000,
                    },
                    "chi_supplied": 1000,
                },
                "metadata": {"signature": "abc"},
                "b_meta": proposal_block_meta,
            }
        )

        expired_vote_res = (
            process_tx(
                self.tx_processor,
                tx={
                    "payload": {
                        "sender": node_2,
                        "contract": "validators",
                        "function": "vote",
                        "kwargs": {"proposal_id": 1, "vote": "yes"},
                        "chi_supplied": 1000,
                    },
                    "metadata": {"signature": "abc"},
                    "b_meta": expired_block_meta,
                }
            )
            .get("tx_result")
            .get("result")
        )
        self.assertEqual(expired_vote_res, "AssertionError('Proposal expired.')")

    def test_force_leave(self):
        self.register()
        self.vote_in()
        self.vote_out()
        self.assertEqual(self.validators.pending_leave[NEW_NODE], False)
        self.assertEqual(self.validators.statuses[NEW_NODE], "removed")
        self.assert_stake_is_unbonding()

    def test_jail_member(self):
        self.register()
        self.vote_in()
        self.vote_jail()
        self.assertNotIn(NEW_NODE, self.validators.active_validators.get())
        self.assertEqual(self.validators.statuses[NEW_NODE], "approved")
        self.assertEqual(self.validators.jailed[NEW_NODE], True)
        self.assertEqual(self.currency.balances[NEW_NODE], 900000)

    def test_unjail_member(self):
        self.register()
        self.vote_in()
        self.vote_jail()
        self.vote_unjail()
        self.assertEqual(self.validators.jailed[NEW_NODE], False)
        self.assertEqual(self.validators.statuses[NEW_NODE], "approved")
        self.assertNotIn(NEW_NODE, self.validators.active_validators.get())

    def test_slash_member(self):
        self.register()
        self.vote_in()
        self.currency.approve(amount=200, to="validators", signer=NEW_NODE)
        self.validators.bond_self(amount=200, signer=NEW_NODE)

        dao_balance_before = self.currency.balances["dao"]
        self.vote_slash()

        # The registration payment of 100,000 is own stake as well.
        self.assertEqual(self.validators.self_bond[NEW_NODE], 75150)
        self.assertEqual(self.validators.total_slashed[NEW_NODE], 25050)
        self.assertEqual(self.currency.balances["dao"], dao_balance_before + 25050)
        self.assertEqual(self.validators.votes[2]["status"], "approved")
        self.assertEqual(self.validators.votes[2]["result"]["slash_amount"], 25050)

    def test_leave_unbonds_the_stake(self):
        self.register()
        self.vote_in()
        self.announce_leave()
        self.leave()
        self.assert_stake_is_unbonding()

    def test_force_leave_unbonds_the_stake(self):
        self.register()
        self.vote_in()
        self.vote_out()
        self.assert_stake_is_unbonding()

    def test_leave_before_pending_period_passed(self):
        self.register()
        self.vote_in()
        self.announce_leave()
        leave_res = self.leave(create_block_meta(datetime.now())).get("tx_result").get("result")
        self.assertEqual(
            leave_res,
            "AssertionError('Leave announcement period not over.')",
        )

    def test_chi_rate_vote(self):
        self.assertEqual(self.chi_cost.S["value"], 20)
        self.vote_chi_cost()
        self.assertEqual(self.validators.votes[1]["yes"], 4)
        self.assertEqual(self.validators.votes[1]["no"], 0)
        self.assertEqual(self.validators.votes[1]["finalized"], True)
        self.assertEqual(self.chi_cost.S["value"], 30)

    def test_reward_change_vote(self):
        self.assertEqual(
            self.rewards.S["value"],
            [Decimal("0.88"), Decimal("0.01"), Decimal("0.01"), Decimal("0.1")],
        )
        self.vote_reward_change()
        self.assertEqual(self.validators.votes[1]["yes"], 4)
        self.assertEqual(self.validators.votes[1]["no"], 0)
        self.assertEqual(self.validators.votes[1]["finalized"], True)
        self.assertEqual(self.rewards.S["value"], [Decimal("0.7"), 0, 0, Decimal("0.3")])

    def test_dao_payout(self):
        self.assertEqual(self.currency.balances[NEW_NODE], 1000000)
        self.vote_dao_payout()
        self.assertEqual(self.validators.votes[1]["yes"], 4)
        self.assertEqual(self.validators.votes[1]["no"], 0)
        self.assertEqual(self.validators.votes[1]["finalized"], True)
        # Approved, but it runs only seven days after the next block.
        self.assertEqual(self.currency.balances[NEW_NODE], 1000000)
        self.keep_time(create_block_meta()["height"] + 1)
        for days, paid in ((6, 0), (8, 100000)):
            process_tx(
                self.tx_processor,
                tx={
                    "payload": {
                        "sender": NEW_NODE,
                        "contract": "dao",
                        "function": "pay",
                        "kwargs": {"proposal_id": 1},
                        "chi_supplied": 1000,
                    },
                    "metadata": {"signature": "abc"},
                    "b_meta": create_block_meta(datetime.now() + timedelta(days=days)),
                }
            )
            self.assertEqual(self.currency.balances[NEW_NODE], 1000000 + paid)

    def test_reg_fee_change(self):
        self.assertEqual(self.validators.registration_fee.get(), 100000)
        self.vote_reg_fee_change()
        self.assertEqual(self.validators.votes[1]["yes"], 4)
        self.assertEqual(self.validators.votes[1]["no"], 0)
        self.assertEqual(self.validators.votes[1]["finalized"], True)
        self.assertEqual(self.validators.registration_fee.get(), 200000)

    def test_types_change(self):
        self.assertEqual(
            self.validators.types.get(),
            [
                "add_member",
                "remove_member",
                "jail_member",
                "unjail_member",
                "slash_member",
                "set_member_power",
                "change_registration_fee",
                "chi_cost_change",
                "change_types",
                "update_policy",
                "reward_change",
                "dao_payout",
                "topic_vote",
            ],
        )
        self.vote_types_change()
        self.assertEqual(self.validators.votes[1]["yes"], 4)
        self.assertEqual(self.validators.votes[1]["no"], 0)
        self.assertEqual(self.validators.votes[1]["finalized"], True)
        self.assertEqual(
            self.validators.types.get(),
            [
                "add_member",
                "remove_member",
                "jail_member",
                "unjail_member",
                "slash_member",
                "set_member_power",
                "change_registration_fee",
                "chi_cost_change",
                "change_types",
                "update_policy",
                "topic_vote",
            ],
        )


if __name__ == "__main__":
    unittest.main()
