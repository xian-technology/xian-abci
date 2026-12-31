"""First transactions of new accounts through the real application. Test keys only."""

import json
import unittest
from collections import OrderedDict
from unittest.mock import patch

import pytest
from test_account_registry import proof, record, wire
from xian_accounts import hybrid
from xian_runtime_types.decimal import ContractingDecimal
from xian_vm_core import LmdbStorageError

from abci.malachite.v1.types_pb2 import (
    RequestFinalizeBlock,
    RequestPrepareProposal,
    RequestProcessProposal,
)
from xian.account_registry import POLICY_KEY, RECORD_PREFIX, AccountRegistry
from xian.fee_policy import CHI_MINIMUMS_KEY, ChiMinimums, TxFeePolicy
from xian.methods.check_tx import check_executing_parent
from xian.simulator import TransactionSimulator
from xian.utils.encoding import canonical_json_text
from xian.xian_abci import Xian

KEYS_AT = len(hybrid.OPENING_TAG) + hybrid.AUTH_BYTES
REFUSED = "Account authorization failed: "


class Account:
    def __init__(self, chain_id):
        self.record, self.active, self.recovery = record()
        self.address = hybrid.account_address(self.record)
        self.chain_id = chain_id

    def call(self, nonce=0, **changes):
        call = {
            "sender": self.address,
            "nonce": nonce,
            "chain_id": self.chain_id,
            "chi_supplied": 1000,
            "contract": "con_note",
            "function": "remember",
            "kwargs": {},
        }
        return canonical_json_text({**call, **changes}).encode()

    def opening(self, nonce=0, role="opening", **changes):
        payload = self.call(nonce, **changes)
        frame = bytes.fromhex(proof(self.record.active, 0, payload, self.active, role))
        return hybrid.OPENING_TAG + frame + self.record.opening_keys() + payload

    def spend(self, nonce=0, role="transaction", **changes):
        payload = self.call(nonce, **changes)
        return hybrid.compact_transaction(
            payload, bytes.fromhex(proof(self.record.active, 0, payload, self.active, role))
        )

    def rotation(self, nonce):
        following, active, recovery = record(1)
        payload = self.call(
            nonce,
            chi_supplied=5000,
            contract="_accounts",
            function="rotate",
            kwargs={"record": following.to_dict()},
        )
        auth = {
            "scheme": hybrid.SCHEME,
            "signature": proof(self.record.recovery, 0, payload, self.recovery, "authority"),
            "active_proof": proof(following.active, 1, payload, active, "new_active"),
            "recovery_proof": proof(following.recovery, 1, payload, recovery, "new_recovery"),
        }
        return wire(
            {
                "payload": json.loads(payload),
                "metadata": {"tx_format": hybrid.TX_FORMAT, "auth": auth},
            }
        )


@pytest.mark.usefixtures("node_fixture")
class TestAccountOpening(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = await Xian.create(constants=self.constants)
        self.app.tx_fee_policy = TxFeePolicy.from_chain_state(
            TxFeePolicy.paid_metered().to_state(), ChiMinimums().to_state()
        )
        self.addAsyncCleanup(self.app.close)
        self.addCleanup(self.app.client.close)
        self.driver = self.app.client.raw_driver
        self.driver.set("chi_cost.S:value", 1000)
        self.driver.set(CHI_MINIMUMS_KEY, ChiMinimums().to_state())
        self.driver.set(POLICY_KEY, {"version": 2, "transition_chi": 1000})
        self.driver.set_contract_from_source(
            name="con_note",
            source=(
                "last = Variable()\n"
                "@export\ndef remember():\n    last.set(ctx.signer)\n"
                "@export\ndef refuse():\n    assert False, 'no'\n"
                "@export\ndef spin():\n    while True:\n        pass\n"
            ),
        )
        self.account = self.new_account()
        self.height = 1

    def new_account(self, balance=100):
        account = Account(self.app.chain_id)
        self.fund(account, balance)
        return account

    def fund(self, account, balance):
        amount = None if balance is None else ContractingDecimal(balance)
        self.driver.set(f"currency.balances:{account.address}", amount)
        self.driver.commit()
        self.app.state_root_cache.rebuild_from_driver(self.driver)

    def stored(self, account=None):
        account = account or self.account
        return self.driver.value_from_disk(RECORD_PREFIX + account.address)

    async def check(self, raw):
        response = await self.app.check_tx(raw)
        return response.log if response.code else None

    async def finalize(self, *raws):
        response = await self.app._finalize_block(
            RequestFinalizeBlock(height=self.height, txs=raws, hash=bytes([self.height]) * 32)
        )
        await self.app.commit()
        self.height += 1
        return [(r.code, json.loads(r.data)) for r in response.tx_results]

    async def test_a_new_account_sends_without_registration(self):
        account = self.account
        first, second, later = account.opening(0), account.opening(1), account.spend(2)
        for raw in (first, second):
            self.assertIsNone(await self.check(raw))
        self.assertIn("hybrid account required", await self.check(later))
        prepared = await self.app.prepare_proposal(
            RequestPrepareProposal(txs=[second, first, later], max_tx_bytes=100_000)
        )
        self.assertEqual(list(prepared.txs), [first, second])
        proposal = await self.app._process_proposal(RequestProcessProposal(txs=prepared.txs))
        self.assertEqual(proposal.status, 1)
        (code, receipt), (code_2, receipt_2) = await self.finalize(*prepared.txs)
        self.assertEqual((code, code_2), (0, 0), (receipt, receipt_2))
        self.assertEqual(self.stored(), account.record.to_dict())
        # Only the first of the two wrote the record.
        key = RECORD_PREFIX + account.address
        self.assertIn(key, [write["key"] for write in receipt["state"]])
        self.assertNotIn(key, [write["key"] for write in receipt_2["state"]])
        # A pending opening stays good beside the ordinary form.
        self.assertIsNone(await self.check(account.opening(3)))
        self.assertIsNone(await self.check(later))
        results = await self.finalize(later, account.opening(3), account.rotation(4))
        self.assertEqual([code for code, _ in results], [0, 0, 0], results)
        self.assertEqual(self.stored()["epoch"], 1)
        self.assertIn("other keys", await self.check(account.opening(5)))
        self.assertIn("signature", await self.check(account.spend(5)))

    async def test_the_first_transaction_costs_what_a_later_one_costs(self):
        # A price of two bytes per chi makes the keys worth 1,984 chi.
        minimums = ChiMinimums(250, 2)
        self.driver.set(CHI_MINIMUMS_KEY, minimums.to_state())
        self.app.tx_fee_policy = TxFeePolicy.from_chain_state(
            TxFeePolicy.paid_metered().to_state(), minimums.to_state()
        )
        self.fund(self.account, 100)
        budget = minimums.required(len(self.account.spend(0, chi_supplied=9999))) + 50
        used = []
        for nonce, form in enumerate(["opening", "spend"]):
            raw = getattr(self.account, form)(nonce, chi_supplied=budget)
            low = getattr(self.account, form)(nonce, chi_supplied=budget - 51)
            self.assertIn(f"below the minimum of {budget - 50} chi", await self.check(low))
            self.assertIsNone(await self.check(raw))
            [(code, receipt)] = await self.finalize(raw)
            self.assertEqual(code, 0, receipt)
            used.append(receipt["chi_used"])
        self.assertEqual(used[0], used[1])

    async def test_the_estimate_is_the_exact_price_of_both(self):
        minimums = ChiMinimums(250, 8)
        self.driver.set(CHI_MINIMUMS_KEY, minimums.to_state())
        self.app.tx_fee_policy = TxFeePolicy.from_chain_state(
            TxFeePolicy.paid_metered().to_state(), minimums.to_state()
        )
        self.fund(self.account, 100)
        prices = []
        for nonce, form in enumerate(["opening", "spend"]):
            call = json.loads(self.account.call(nonce))
            estimate = TransactionSimulator(
                client=self.app.client, chain_id=self.app.chain_id
            ).simulate(call)
            self.assertEqual(estimate["status"], 0, estimate)
            prices.append(estimate["chi_used"])
            raw = getattr(self.account, form)(nonce, chi_supplied=prices[-1])
            self.assertIsNone(await self.check(raw))
            [(code, receipt)] = await self.finalize(raw)
            self.assertEqual((code, receipt["chi_used"]), (0, prices[-1]), receipt)
        self.assertEqual(prices[0], prices[1])

    async def test_a_failed_call_that_paid_still_stores_the_keys(self):
        for function in ("refuse", "spin", "missing"):
            account = self.new_account()
            [(code, receipt)] = await self.finalize(account.opening(function=function))
            self.assertEqual(code, 1, receipt)
            self.assertGreaterEqual(receipt["chi_used"], 250)
            self.assertEqual(self.stored(account), account.record.to_dict())
            self.assertIsNone(await self.check(account.spend(1)))

    async def test_an_unpaid_opening_stores_nothing(self):
        for balance in (None, 0, "0.999"):
            account = self.new_account(balance)
            self.assertIn("cannot cover", await self.check(account.opening()))
            [(code, receipt)] = await self.finalize(account.opening())
            self.assertEqual(code, 1)
            self.assertIn("does not have enough chi", receipt["result"])
            self.assertIsNone(self.stored(account))

    async def test_each_signature_has_one_wire_form(self):
        account, other = self.account, self.new_account()
        opening, spend = account.opening(1), account.spend(1)
        keys = account.record.opening_keys()
        foreign = "not the address of the carried account keys"
        await self.finalize(self.account.opening())
        cases = [
            # The keys taken from an opening, or added to a spend.
            (hybrid.COMPACT_TAG + opening[5:KEYS_AT] + opening[KEYS_AT + len(keys) :], "signature"),
            (hybrid.OPENING_TAG + spend[5:KEYS_AT] + keys + spend[KEYS_AT:], "signature"),
            (account.opening(1, "transaction"), "signature"),
            (account.opening(1, "new_active"), "signature"),
            (account.spend(1, "opening"), "signature"),
            (opening.replace(keys, other.record.opening_keys()), foreign),
            (account.opening(1, sender=other.address), foreign),
            (account.opening(1, chain_id="other"), "Wrong chain_id"),
            (account.opening(0), "nonce"),
        ]
        for raw, reason in cases:
            self.assertIn(reason, await self.check(raw))
            proposal = await self.app._process_proposal(RequestProcessProposal(txs=[raw]))
            self.assertEqual(proposal.status, 2, reason)
        results = await self.finalize(*[raw for raw, _ in cases])
        for (code, receipt), (_, reason) in zip(results, cases, strict=True):
            self.assertEqual(code, 1)
            self.assertIn(reason, receipt["error"])
        self.assertEqual(self.app.nonce_storage.get_nonce(account.address), 0)

    async def test_nobody_registers_a_new_account(self):
        account = self.account
        create = json.loads(
            account.call(chi_supplied=5000, contract="_accounts", function="create")
        )
        create["kwargs"] = {"record": account.record.to_dict()}
        message = canonical_json_text(create).encode()
        auth = {
            "scheme": "xian_account_create_v1",
            "signature": proof(account.record.active, 0, message, account.active, "new_active"),
            "recovery_proof": proof(
                account.record.recovery, 0, message, account.recovery, "new_recovery"
            ),
        }
        registration = wire(
            {"payload": create, "metadata": {"tx_format": hybrid.TX_FORMAT, "auth": auth}}
        )
        self.assertIn("needs no registration", await self.check(registration))
        self.driver.set(POLICY_KEY, {"version": 1, "enrollment_open": True, "transition_chi": 1000})
        self.driver.commit()
        self.assertIn("unsupported registry operation", await self.check(registration))
        self.assertIn("incorrect wire encoding", await self.check(account.opening()))
        self.driver.set(POLICY_KEY, None)
        self.driver.commit()
        self.assertIn("inactive account registry", await self.check(account.opening()))

    async def test_an_address_without_money_costs_no_signature_check(self):
        poor = self.new_account(None)
        with patch("xian.account_registry.verify_account_proof", side_effect=AssertionError):
            self.assertIn("cannot cover", await self.check(poor.opening()))
            self.assertIn("nonce", await self.check(self.account.opening(1024)))
            self.assertIn("below the minimum", await self.check(poor.opening(chi_supplied=1)))
            # A pending block write sends the check through the driver instead.
            self.driver.set("con_note.last", "pending")
            self.assertIn("cannot cover", await self.check(poor.opening()))

    async def test_a_refused_signature_is_refused_again(self):
        account = self.account
        forged = account.opening(role="transaction")
        for _ in range(2):
            self.assertIn("signature", await self.check(forged))
        # The keys of a known account are there: its signature is checked first.
        await self.finalize(account.opening())
        self.assertIn("signature", await self.check(account.spend(0, role="opening")))

    async def test_parent_read_fault_waits_for_an_ordinary_check(self):
        raw = self.account.opening()
        storage = self.driver.committed_storage()
        with patch(
            "xian.account_registry.AccountRegistry._record",
            side_effect=LmdbStorageError("transient read failure"),
        ):
            self.assertIsNone(check_executing_parent(self.app, raw, storage))
        self.assertEqual((await self.app.check_tx(raw)).code, 0)

    async def test_a_check_against_the_parent_leaves_the_rest_for_later(self):
        storage = self.driver.committed_storage()
        # The native check does not judge a nonce that is not a plain number.
        irregular = self.new_account()
        self.driver.set(f"__n.{irregular.address}:", "none")
        self.driver.commit()
        self.assertIsNone(check_executing_parent(self.app, irregular.opening(), storage))
        self.assertEqual(check_executing_parent(self.app, self.account.opening(), storage).code, 0)

    def test_the_policy_names_the_wire_form(self):
        account = self.account
        chain = self.app.chain_id
        payload = json.loads(account.call())
        classical = {"payload": payload, "metadata": {"signature": ""}}
        modern = {"payload": payload, "metadata": {"tx_format": hybrid.TX_FORMAT}}
        opening, document = account.opening(), wire(modern)
        inactive, encoding = "inactive account registry", "incorrect wire encoding"
        cases = [
            # stored policy, strict genesis, chain, transaction, wire bytes, refusal
            (None, False, chain, classical, None, None),
            (1, False, chain, classical, None, None),
            (2, False, chain, classical, None, "hybrid authorization required"),
            (None, True, chain, classical, None, "hybrid authorization required"),
            (None, True, chain, modern, opening, inactive),
            (1, False, chain, modern, document, None),
            (1, True, chain, modern, document, inactive),
            (2, False, chain, modern, opening, None),
            (2, True, chain, modern, opening, None),
            (2, True, chain, modern, document, encoding),
            (2, True, "other", modern, opening, inactive),
        ]
        for version, strict, chain_id, tx, raw, refusal in cases:
            policy = {"version": version, "transition_chi": 1000}
            if version == 1:
                policy["enrollment_open"] = True
            self.driver.set(POLICY_KEY, policy if version else None)
            self.driver.commit()
            registry = AccountRegistry(self.driver, chain_id, strict_genesis=strict)
            with self.subTest(version=version, strict=strict, refusal=refusal):
                if refusal is None:
                    registry.check_rules(tx, raw)
                else:
                    with self.assertRaisesRegex(Exception, refusal):
                        registry.check_rules(tx, raw)

    def test_the_proof_cache_forgets_the_oldest(self):
        proofs = OrderedDict.fromkeys(range(8191))
        for oldest, account in enumerate((self.account, self.new_account())):
            tx = {
                "payload": json.loads(account.call()),
                "metadata": {"tx_format": hybrid.TX_FORMAT, "auth": {}},
            }
            registry = AccountRegistry(self.driver, self.app.chain_id, proofs)
            registry.verify(tx, account.opening())
            self.assertEqual((len(proofs), next(iter(proofs))), (8192, oldest))
