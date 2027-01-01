"""Real ABCI/storage migration rehearsals. All keys are ephemeral test keys."""

import asyncio
import base64
import copy
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import pytest
from nacl.signing import SigningKey
from xian_accounts import hybrid
from xian_runtime_types.decimal import ContractingDecimal

from abci.malachite.v1.types_pb2 import (
    RequestFinalizeBlock,
    RequestPrepareProposal,
    RequestProcessProposal,
)
from xian.account_registry import POLICY_KEY, RECORD_PREFIX, AccountRegistry
from xian.fee_policy import ChiMinimums, TxFeePolicy
from xian.services.bds.reindex import BdsReindexer
from xian.simulator import TransactionSimulator
from xian.state_export import export_state, import_state, load_exported_state
from xian.state_root import compute_driver_state_root
from xian.utils.encoding import canonical_json_text, encode_transaction_bytes
from xian.xian_abci import Xian


def pair():
    ed = SigningKey.generate()
    public, secret = hybrid.backend().generate_keypair()
    return hybrid.PublicKeys(bytes(ed.verify_key), public), (bytes(ed), secret)


def record(epoch=0):
    active, active_secret = pair()
    recovery, recovery_secret = pair()
    return hybrid.AccountRecord(epoch, active, recovery), active_secret, recovery_secret


def proof(keys, epoch, message, secret, role="transaction"):
    return hybrid.sign(
        keys, epoch, message, ed_seed=secret[0], pq_secret=secret[1], role=role
    ).hex()


def wire(tx):
    return encode_transaction_bytes(canonical_json_text(tx))


@pytest.mark.usefixtures("node_fixture")
class TestAccountRegistry(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = await Xian.create(constants=self.constants)
        self.app.tx_fee_policy = TxFeePolicy.free_metered()
        self.addAsyncCleanup(self.app.close)
        self.addCleanup(self.app.client.close)
        self.old = SigningKey.generate()
        self.sender = bytes(self.old.verify_key).hex()
        self.driver = self.app.client.raw_driver
        self.initial = {
            "chi_cost.S:value": 20,
            f"currency.balances:{self.sender}": ContractingDecimal(50000),
            f"con_token.balances:{self.sender}": 99,
            f"con_token.approvals:{self.sender}:spender": 15,
            "con_owned.owner": self.sender,
            f"__n.{self.sender}:": 3,
        }
        for key, value in self.initial.items():
            self.driver.set(key, value)
        self.driver.set(POLICY_KEY, {"version": 1, "enrollment_open": True, "transition_chi": 1000})
        self.driver.commit()
        self.app.state_root_cache.rebuild_from_driver(self.driver)
        self.current, self.active, self.recovery = record()
        self.height = 1

    def payload(self, nonce=4):
        return {
            "sender": self.sender,
            "nonce": nonce,
            "chain_id": self.app.chain_id,
            "chi_supplied": 1000,
            "contract": "currency",
            "function": "transfer",
            "kwargs": {"to": "receiver", "amount": 1},
        }

    def legacy(self, nonce=4):
        payload = self.payload(nonce)
        return {
            "payload": payload,
            "metadata": {
                "signature": self.old.sign(canonical_json_text(payload).encode()).signature.hex()
            },
        }

    def hybrid_tx(self, nonce=5, current=None, secret=None):
        current, secret = current or self.current, secret or self.active
        payload = self.payload(nonce)
        return {
            "payload": payload,
            "metadata": {
                "tx_format": hybrid.TX_FORMAT,
                "auth": {
                    "scheme": hybrid.SCHEME,
                    "signature": proof(
                        current.active, current.epoch, canonical_json_text(payload).encode(), secret
                    ),
                },
            },
        }

    def transition(
        self,
        operation="enroll",
        nonce=4,
        candidate=None,
        active=None,
        recovery=None,
        current=None,
        authority=None,
        *,
        budget=1000,
    ):
        candidate = candidate or self.current
        active, recovery = active or self.active, recovery or self.recovery
        payload = self.payload(nonce)
        payload.update(
            chi_supplied=budget,
            contract="_accounts",
            function=operation,
            kwargs={"record": candidate.to_dict()},
        )
        message = canonical_json_text(payload).encode()
        if operation == "enroll":
            signature = self.old.sign(hybrid.enrollment_transcript(message)).signature.hex()
            scheme = hybrid.ENROLL_SCHEME
        else:
            current = current or self.current
            signature = proof(
                current.recovery, current.epoch, message, authority or self.recovery, "authority"
            )
            scheme = hybrid.SCHEME
        return {
            "payload": payload,
            "metadata": {
                "tx_format": hybrid.TX_FORMAT,
                "auth": {
                    "scheme": scheme,
                    "signature": signature,
                    "active_proof": proof(
                        candidate.active, candidate.epoch, message, active, "new_active"
                    ),
                    "recovery_proof": proof(
                        candidate.recovery, candidate.epoch, message, recovery, "new_recovery"
                    ),
                },
            },
        }

    async def finalize(self, txs, commit=True):
        response = await self.app._finalize_block(
            RequestFinalizeBlock(
                height=self.height, txs=[wire(t) for t in txs], hash=bytes([self.height]) * 32
            )
        )
        if commit:
            await self.app.commit()
            self.height += 1
        return response

    async def enroll(self):
        response = await self.finalize([self.transition()])
        self.assertEqual(response.tx_results[0].code, 0, response.tx_results[0].data)

    def supply_estimated_chi(self, payload):
        estimate = TransactionSimulator(
            client=self.app.client, chain_id=self.app.chain_id, charge_fees=False
        ).simulate(payload)
        self.assertEqual(estimate["status"], 0, estimate)
        payload["chi_supplied"] = estimate["chi_used"]

    async def test_enrollment_preserves_identity_balances_permissions_and_nonce(self):
        before = compute_driver_state_root(self.driver)
        tx = self.transition()
        self.assertEqual((await self.app.check_tx(wire(self.legacy()))).code, 0)
        self.assertEqual((await self.app.check_tx(wire(tx))).code, 0)
        self.assertIsNone(self.driver.get(RECORD_PREFIX + self.sender))
        proposal = await self.app._process_proposal(RequestProcessProposal(txs=[wire(tx)]))
        self.assertEqual(proposal.status, 1)
        response = await self.finalize([tx], commit=False)
        self.assertEqual(response.tx_results[0].code, 0, response.tx_results[0].data)
        self.assertNotEqual(response.app_hash, before)
        # Finalize stages the record; mempool queries still see committed state.
        self.assertIsNone(self.driver.get(RECORD_PREFIX + self.sender))
        pending = wire(self.legacy(5))
        self.assertEqual((await self.app.check_tx(pending)).code, 0)
        await self.app.commit()
        self.height += 1
        for key, value in self.initial.items():
            self.assertEqual(self.driver.get(key), 4 if key.startswith("__n.") else value)
        self.assertEqual(self.driver.get(RECORD_PREFIX + self.sender), self.current.to_dict())
        self.assertEqual((await self.app.check_tx(pending, recheck=True)).code, 1)
        self.assertEqual((await self.app.check_tx(pending)).code, 1)
        self.assertEqual((await self.app.check_tx(wire(self.hybrid_tx()))).code, 0)
        self.assertEqual(compute_driver_state_root(self.driver), response.app_hash)
        self.assertIsNone(self.driver.get(RECORD_PREFIX + self.sender.swapcase()))

    async def test_proposal_and_finalize_block_old_key_after_enrollment(self):
        txs = [self.transition(), self.legacy(5), self.hybrid_tx()]
        prepared = await self.app.prepare_proposal(
            RequestPrepareProposal(max_tx_bytes=1_000_000, txs=[wire(t) for t in txs])
        )
        self.assertEqual(list(prepared.txs), [wire(txs[0])])
        rejected = await self.app._process_proposal(
            RequestProcessProposal(txs=[wire(t) for t in txs[:2]])
        )
        self.assertEqual(rejected.status, 2)
        response = await self.finalize(txs)
        self.assertEqual([r.code for r in response.tx_results], [0, 1, 1])
        self.assertEqual(self.app.nonce_storage.get_nonce(self.sender), 4)

    async def test_governed_size_minimum_covers_full_account_proofs(self):
        self.app.tx_fee_policy = TxFeePolicy.from_chain_state(
            TxFeePolicy.free_metered().to_state(), ChiMinimums().to_state()
        )
        self.assertIn("minimum", (await self.app.check_tx(wire(self.transition()))).log)
        enrollment = self.transition(budget=4096)
        self.assertEqual((await self.finalize([enrollment])).tx_results[0].code, 0)
        candidate, active, recovery = record(1)
        for operation in ("rotate", "recover"):
            tx = self.transition(operation, 5, candidate, active, recovery, budget=4096)
            raw = wire(tx)
            self.assertGreater(len(raw), 16 * 1000)
            self.assertEqual((await self.app.check_tx(raw)).code, 0)

    async def test_recovery_rotation_and_replay(self):
        await self.enroll()
        next_record, active, recovery = record(1)
        recover = self.transition("recover", 5, next_record, active, recovery)
        response = await self.finalize([recover])
        self.assertEqual(response.tx_results[0].code, 0, response.tx_results[0].data)
        self.assertEqual((await self.app.check_tx(wire(self.hybrid_tx(6)))).code, 1)
        self.assertEqual(
            (await self.app.check_tx(wire(self.hybrid_tx(6, next_record, active)))).code, 0
        )
        self.assertEqual((await self.app.check_tx(wire(recover))).code, 1)
        third, a3, r3 = record(2)
        rotate = self.transition("rotate", 6, third, a3, r3, next_record, recovery)
        response = await self.finalize([rotate])
        self.assertEqual(response.tx_results[0].code, 0, response.tx_results[0].data)
        self.assertEqual(self.driver.get(RECORD_PREFIX + self.sender), third.to_dict())
        self.assertEqual(self.driver.get(f"currency.balances:{self.sender}"), 50000)

    async def test_active_authority_cannot_replace_the_recovery_key(self):
        await self.enroll()
        candidate, new_active, new_recovery = record(1)
        for operation in ("rotate", "recover"):
            with self.subTest(operation=operation):
                tx = self.transition(operation, 5, candidate, new_active, new_recovery)
                tx["metadata"]["auth"]["signature"] = proof(
                    self.current.active,
                    self.current.epoch,
                    canonical_json_text(tx["payload"]).encode(),
                    self.active,
                    "authority",
                )
                raw = wire(tx)
                self.assertEqual((await self.app.check_tx(raw)).code, 1)
                prepared = await self.app.prepare_proposal(
                    RequestPrepareProposal(max_tx_bytes=1_000_000, txs=[raw])
                )
                self.assertEqual(list(prepared.txs), [])
                proposal = await self.app._process_proposal(RequestProcessProposal(txs=[raw]))
                self.assertEqual(proposal.status, 2)
                result = await self.finalize([tx])
                self.assertEqual(result.tx_results[0].code, 1)
                self.assertEqual(self.app.nonce_storage.get_nonce(self.sender), 4)
                self.assertEqual(
                    self.driver.get(RECORD_PREFIX + self.sender), self.current.to_dict()
                )

    async def test_distinct_spends_reuse_only_the_exact_validated_committed_record(self):
        await self.enroll()
        backend = hybrid.AccountRecord
        with patch.object(backend, "from_dict", wraps=backend.from_dict) as parser:
            for nonce in (5, 6, 7):
                self.assertEqual((await self.app.check_tx(wire(self.hybrid_tx(nonce)))).code, 0)
            self.assertEqual(parser.call_count, 1)
            fresh, active, _ = record(1)
            self.driver.set(RECORD_PREFIX + self.sender, fresh.to_dict())
            self.driver.commit()
            self.assertEqual((await self.app.check_tx(wire(self.hybrid_tx(5)))).code, 1)
            self.assertEqual(
                (await self.app.check_tx(wire(self.hybrid_tx(5, fresh, active)))).code, 0
            )
            self.assertEqual(parser.call_count, 2)

    async def test_failed_proofs_never_modify_state_or_reserve_nonce(self):
        good = self.transition()
        mutations = [
            lambda t: t["payload"].update(nonce=5),
            lambda t: t["payload"].update(chain_id="another-chain"),
            lambda t: t["payload"].update(sender=self.sender.swapcase()),
            lambda t: t["payload"].update(chi_supplied=1001),
            lambda t: t["metadata"]["auth"].update(
                recovery_proof=t["metadata"]["auth"]["active_proof"]
            ),
            lambda t: t["metadata"]["auth"].update(active_proof="00" * hybrid.AUTH_BYTES),
            lambda t: t["metadata"]["auth"].update(signature="00" * 64),
            lambda t: t["metadata"].update(signature="00" * 64),
            lambda t: t["metadata"]["auth"].update(public_key=bytes(self.old.verify_key).hex()),
            lambda t: t["payload"]["kwargs"]["record"].update(epoch=True),
            lambda t: t["payload"]["kwargs"]["record"].update(version=True),
        ]
        before = self.driver.items()
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                bad = copy.deepcopy(good)
                mutate(bad)
                self.assertEqual((await self.app.check_tx(wire(bad))).code, 1)
                self.assertEqual(self.app.nonce_storage.get_next_nonce(self.sender), 4)
                self.assertEqual(self.driver.items(), before)
        self.assertEqual((await self.app.check_tx(wire(good))).code, 0)

    async def test_disabled_and_closed_enrollment_preserve_legacy_access(self):
        for policy in [None, {"version": 1, "enrollment_open": False, "transition_chi": 1000}]:
            self.driver.set(POLICY_KEY, policy)
            self.driver.commit()
            self.assertEqual((await self.app.check_tx(wire(self.transition()))).code, 1)
            self.assertEqual((await self.app.check_tx(wire(self.legacy()))).code, 0)
        self.assertIsNone(self.driver.get(RECORD_PREFIX + self.sender))

    async def test_invalid_admission_burst_preserves_funds_and_nonce(self):
        good = self.transition()
        stale_nonce = self.transition(nonce=3)
        bad_proof = copy.deepcopy(good)
        bad_proof["metadata"]["auth"]["signature"] = "00" * 64
        corpus = [wire(stale_nonce), wire(bad_proof), b"not-hex", b"5b" * 2000]
        before = self.driver.items()
        for index in range(128):
            self.assertEqual((await self.app.check_tx(corpus[index % len(corpus)])).code, 1)
        self.assertEqual(self.driver.items(), before)
        self.assertEqual(self.app.nonce_storage.get_next_nonce(self.sender), 4)
        self.assertEqual((await self.app.check_tx(wire(good))).code, 0)
        response = await self.finalize([good])
        self.assertEqual(response.tx_results[0].code, 0)
        self.assertEqual(self.driver.get(f"currency.balances:{self.sender}"), 50000)
        self.assertEqual((await self.app.check_tx(wire(self.hybrid_tx()))).code, 0)

    async def test_cached_enrollment_distinguishes_a_missing_record_from_empty_bytes(self):
        raw = wire(self.transition())
        self.assertEqual((await self.app.check_tx(raw)).code, 0)
        environment, _ = self.driver.committed_storage()
        key = (RECORD_PREFIX + self.sender).encode()
        environment.write([(key, b"")])
        self.assertNotEqual((await self.app.check_tx(raw, recheck=True)).code, 0)
        proposal = RequestProcessProposal(txs=[raw])
        self.assertEqual((await self.app._process_proposal(proposal)).status, 2)
        environment.write([(key, None)])
        self.assertEqual((await self.app.check_tx(raw)).code, 0)

    async def test_missing_policy_or_corrupt_record_cannot_restore_legacy_authority(self):
        await self.enroll()
        for value in [self.current.to_dict(), {}, "invalid"]:
            self.driver.set(RECORD_PREFIX + self.sender, value)
            self.driver.set(POLICY_KEY, None)
            self.driver.commit()
            self.assertEqual((await self.app.check_tx(wire(self.legacy(5)))).code, 1)
            self.assertEqual((await self.app.check_tx(wire(self.hybrid_tx()))).code, 1)

    async def test_export_import_and_restart_preserve_registry_and_funds(self):
        await self.enroll()
        with tempfile.TemporaryDirectory() as directory:
            path = export_state(
                output_dir=Path(directory), storage_home=self.constants.STORAGE_HOME
            )
            exported = load_exported_state(path)
            with tempfile.TemporaryDirectory() as restored:
                import_state(exported_state=exported, storage_home=Path(restored))
                from contracting.storage.driver import Driver

                driver = Driver(storage_home=Path(restored))
                self.assertEqual(driver.get(RECORD_PREFIX + self.sender), self.current.to_dict())
                self.assertEqual(driver.get(f"currency.balances:{self.sender}"), 50000)
                self.assertEqual(driver.get(f"__n.{self.sender}:"), 4)
                AccountRegistry(driver, self.app.chain_id).authorize(self.hybrid_tx())
                with self.assertRaises(Exception):
                    AccountRegistry(driver, self.app.chain_id).authorize(self.legacy(5))
        # Construct a new node against the committed database.
        await self.app.close()
        self.app.client.close()
        self.app = await Xian.create(constants=self.constants)
        self.addAsyncCleanup(self.app.close)
        self.addCleanup(self.app.client.close)
        self.app.tx_fee_policy = TxFeePolicy.free_metered()
        self.assertEqual((await self.app.check_tx(wire(self.hybrid_tx()))).code, 0)

    async def test_insufficient_execution_funds_preserve_authorization(self):
        self.app.tx_fee_policy = TxFeePolicy.paid_metered()
        self.driver.set(f"currency.balances:{self.sender}", 0)
        self.driver.commit()
        response = await self.finalize([self.transition()])
        self.assertEqual(response.tx_results[0].code, 1)
        self.assertIsNone(self.driver.get(RECORD_PREFIX + self.sender))
        self.assertEqual(self.app.nonce_storage.get_nonce(self.sender), 4)

    async def test_commit_failure_is_retryable_without_partial_enrollment(self):
        tx = self.transition()
        response = await self.finalize([tx], commit=False)
        self.assertEqual(response.tx_results[0].code, 0)
        with patch.object(
            self.driver._store, "commit_overlay", side_effect=OSError("injected commit failure")
        ):
            with self.assertRaises(OSError):
                await self.app.commit()
        self.assertIsNone(self.driver._store.get(RECORD_PREFIX + self.sender))
        self.assertEqual(self.driver._store.get(f"__n.{self.sender}:"), 3)
        await self.app.commit()
        self.assertEqual(
            self.driver._store.get(RECORD_PREFIX + self.sender), self.current.to_dict()
        )
        self.assertEqual(self.driver._store.get(f"__n.{self.sender}:"), 4)

    async def test_hybrid_spending_keeps_contract_signer_and_existing_token_balance(self):
        # A source-backed VM token using the existing account identity as its key.
        source = """balances = Hash(default_value=0)
last_signer = Variable()
@export
def transfer(to: str, amount: int):
    assert balances[ctx.caller] >= amount
    balances[ctx.caller] -= amount
    balances[to] += amount
    last_signer.set(ctx.signer)
"""
        self.driver.set_contract_from_source(name="con_migration_token", source=source)
        self.driver.set(f"con_migration_token.balances:{self.sender}", 99)
        self.driver.commit()
        self.app.state_root_cache.rebuild_from_driver(self.driver)
        await self.enroll()
        tx = self.hybrid_tx()
        tx["payload"]["contract"] = "con_migration_token"
        self.supply_estimated_chi(tx["payload"])
        tx["metadata"]["auth"]["signature"] = proof(
            self.current.active, 0, canonical_json_text(tx["payload"]).encode(), self.active
        )
        response = await self.finalize([tx])
        self.assertEqual(response.tx_results[0].code, 0, response.tx_results[0].data)
        self.assertEqual(self.driver.get(f"con_migration_token.balances:{self.sender}"), 98)
        self.assertEqual(self.driver.get("con_migration_token.balances:receiver"), 1)
        self.assertEqual(self.driver.get("con_migration_token.last_signer"), self.sender)

    async def test_paid_enrollment_deducts_only_the_configured_fee(self):
        self.app.tx_fee_policy = TxFeePolicy.paid_metered()
        self.driver.set("chi_cost.S:value", 20)
        self.driver.commit()
        # Isolate fee accounting from the chain's separately configured reward distribution.
        await self.enroll()
        self.assertEqual(self.driver.get(f"currency.balances:{self.sender}"), 49950)
        self.assertEqual(self.driver.get("con_owned.owner"), self.sender)

    async def test_closed_enrollment_does_not_disable_spending_or_recovery(self):
        await self.enroll()
        self.driver.set(
            POLICY_KEY, {"version": 1, "enrollment_open": False, "transition_chi": 1000}
        )
        self.driver.commit()
        self.assertEqual((await self.app.check_tx(wire(self.hybrid_tx()))).code, 0)
        candidate, a, r = record(1)
        tx = self.transition("recover", 5, candidate, a, r)
        response = await self.finalize([tx])
        self.assertEqual(response.tx_results[0].code, 0, response.tx_results[0].data)

    async def test_recovery_commit_failure_restart_and_stale_backups(self):
        await self.enroll()
        candidate, active, recovery = record(1)
        tx = self.transition("recover", 5, candidate, active, recovery)
        response = await self.finalize([tx], commit=False)
        self.assertEqual(response.tx_results[0].code, 0)
        with patch.object(self.driver._store, "commit_overlay", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                await self.app.commit()
        # Durable state keeps the entire prior authorization and nonce on failure.
        self.assertEqual(
            self.driver._store.get(RECORD_PREFIX + self.sender), self.current.to_dict()
        )
        self.assertEqual(self.driver._store.get(f"__n.{self.sender}:"), 4)
        await self.app.commit()
        await self.app.close()
        self.app.client.close()
        self.app = await Xian.create(constants=self.constants)
        self.addAsyncCleanup(self.app.close)
        self.addCleanup(self.app.client.close)
        self.app.tx_fee_policy = TxFeePolicy.free_metered()
        self.driver = self.app.client.raw_driver
        self.height += 1
        self.assertEqual(self.driver.get(RECORD_PREFIX + self.sender), candidate.to_dict())
        self.assertEqual(
            (await self.app.check_tx(wire(self.hybrid_tx(6, candidate, active)))).code, 0
        )
        third, a3, r3 = record(2)
        for stale in [
            self.legacy(6),
            self.hybrid_tx(6),
            self.transition("recover", 6, third, a3, r3),
            self.transition("rotate", 6, third, a3, r3),
        ]:
            self.assertEqual((await self.app.check_tx(wire(stale))).code, 1)
        # The current recovery backup remains usable after restart and enrollment closure.
        self.driver.set(
            POLICY_KEY, {"version": 1, "enrollment_open": False, "transition_chi": 1000}
        )
        self.driver.commit()
        response = await self.finalize(
            [self.transition("recover", 6, third, a3, r3, candidate, recovery)]
        )
        self.assertEqual(response.tx_results[0].code, 0, response.tx_results[0].data)
        self.assertEqual(self.driver.get(RECORD_PREFIX + self.sender), third.to_dict())
        for key, value in self.initial.items():
            if not key.startswith("__n."):
                self.assertEqual(self.driver.get(key), value)

    async def test_failed_recovery_fee_keeps_current_keys_and_can_retry_with_next_nonce(self):
        await self.enroll()
        self.app.tx_fee_policy = TxFeePolicy.paid_metered()
        self.driver.set("chi_cost.S:value", 20)
        self.driver.set(f"currency.balances:{self.sender}", 0)
        self.driver.commit()
        candidate, active, recovery = record(1)
        response = await self.finalize([self.transition("recover", 5, candidate, active, recovery)])
        self.assertEqual(response.tx_results[0].code, 1)
        self.assertEqual(self.driver.get(RECORD_PREFIX + self.sender), self.current.to_dict())
        self.assertEqual(self.app.nonce_storage.get_nonce(self.sender), 5)
        # Funding the same identity is enough; no old key or transfer to a new address is required.
        self.driver.set(f"currency.balances:{self.sender}", 100)
        self.driver.commit()
        self.assertEqual((await self.app.check_tx(wire(self.hybrid_tx(6)))).code, 0)
        response = await self.finalize([self.transition("recover", 6, candidate, active, recovery)])
        self.assertEqual(response.tx_results[0].code, 0, response.tx_results[0].data)
        self.assertEqual(self.driver.get(RECORD_PREFIX + self.sender), candidate.to_dict())
        self.assertEqual(self.driver.get(f"currency.balances:{self.sender}"), 50)
        self.assertEqual(self.driver.get(f"con_token.balances:{self.sender}"), 99)
        self.assertEqual(self.driver.get("con_owned.owner"), self.sender)

    async def test_registry_absence_has_explicit_wire_marker(self):
        from abci.malachite.v1.types_pb2 import RequestQuery

        response = await self.app.query(RequestQuery(path="/get/" + RECORD_PREFIX + self.sender))
        self.assertEqual(response.code, 0)
        self.assertEqual(response.value, b"\x00")
        await self.enroll()
        response = await self.app.query(RequestQuery(path="/get/" + RECORD_PREFIX + self.sender))
        self.assertEqual(response.code, 0)
        self.assertEqual(json.loads(response.value), self.current.to_dict())

    async def test_binary_payment_binds_record_and_header_before_admission(self):
        self.driver.set(POLICY_KEY, {"version": 2, "transition_chi": 1000})
        self.driver.set(RECORD_PREFIX + self.sender, self.current.to_dict())
        self.driver.commit()
        # Admission verifies the fee payer. The record is only a structural
        # fixture, since the proof itself is checked at execution.
        record_bytes = b"XMP1\x02" + bytes(97236)
        payload = dict(
            self.payload(),
            contract="con_native_shielded_pool",
            function="pay",
            chi_supplied=44000,
            kwargs={"record": base64.b64encode(record_bytes).decode()},
        )
        message = canonical_json_text(payload).encode()
        sig = bytes.fromhex(proof(self.current.active, 0, message, self.active))
        raw = hybrid.compact_transaction(message, sig)
        self.assertEqual((await self.app.check_tx(raw)).code, 0)
        changed = bytearray(raw)
        changed[len(hybrid.COMPACT_TAG) + hybrid.AUTH_BYTES + 100] ^= 1
        for bad in (
            bytes(changed),
            raw.replace(b'"chi_supplied":44000', b'"chi_supplied":44001'),
            hybrid.COMPACT_TAG + sig + message,
        ):
            self.assertNotEqual((await self.app.check_tx(bad)).code, 0)
            proposal = await self.app._process_proposal(RequestProcessProposal(txs=[bad]))
            self.assertEqual(proposal.status, 2)

    def compact_spend(self, nonce):
        tx = self.hybrid_tx(nonce)
        return hybrid.compact_transaction(
            canonical_json_text(tx["payload"]).encode(),
            bytes.fromhex(tx["metadata"]["auth"]["signature"]),
        )

    async def test_admitted_account_transactions_name_their_sender_and_nonce(self):
        from xian.methods.check_tx import check_executing_parent

        self.driver.set(POLICY_KEY, {"version": 2, "transition_chi": 1000})
        self.driver.set(RECORD_PREFIX + self.sender, self.current.to_dict())
        self.driver.commit()
        spend = self.compact_spend(7)
        # The first check verifies the proof; the second hits the native cache.
        for _ in range(2):
            response = await self.app.check_tx(spend)
            self.assertEqual(response.code, 0, response.log)
            self.assertEqual((response.sender, response.nonce), (self.sender, 7))
        storage = self.driver.committed_storage()
        response = check_executing_parent(self.app, spend, storage)
        self.assertEqual((response.code, response.sender, response.nonce), (0, self.sender, 7))

    async def test_strict_genesis_accepts_compact_spends_and_refuses_legacy(self):
        self.app.strict_accounts = True
        self.driver.set(POLICY_KEY, {"version": 2, "transition_chi": 1000})
        self.driver.set(RECORD_PREFIX + self.sender, self.current.to_dict())
        self.driver.commit()
        compact = self.compact_spend(7)
        classical = wire(self.legacy())
        for recheck in (False, True):
            spend = await self.app.check_tx(compact, recheck=recheck)
            self.assertEqual((spend.code, spend.sender, spend.nonce), (0, self.sender, 7))
            legacy = await self.app.check_tx(classical, recheck=recheck)
            self.assertNotEqual(legacy.code, 0)
            self.assertIn("Hybrid authorization required", legacy.log)

    async def test_compact_admission_does_not_require_room_in_the_cache(self):
        from xian_vm_core import TransactionAdmissionCache

        from xian.methods.check_tx import check_executing_parent

        self.driver.set(POLICY_KEY, {"version": 2, "transition_chi": 1000})
        self.driver.set(RECORD_PREFIX + self.sender, self.current.to_dict())
        self.driver.commit()
        spend = self.compact_spend(7)
        self.app.transaction_admission_cache = TransactionAdmissionCache(
            self.app.chain_id, max_entries=1, max_bytes=len(spend), check_transfer_amount=False
        )
        storage = self.driver.committed_storage()
        for response in (
            await self.app.check_tx(spend),
            check_executing_parent(self.app, spend, storage),
        ):
            self.assertEqual((response.code, response.sender, response.nonce), (0, self.sender, 7))
        self.assertEqual(self.app.transaction_admission_cache.stats()["entries"], 0)
        self.app.nonce_storage.set_nonce(self.sender, 7)
        self.driver.commit()
        self.assertNotEqual((await self.app.check_tx(spend, recheck=True)).code, 0)
        self.assertNotEqual(check_executing_parent(self.app, spend, storage).code, 0)

    async def test_repeated_spends_follow_committed_policy_and_same_epoch_key_replacement(self):
        self.driver.set(POLICY_KEY, {"version": 2, "transition_chi": 1000})
        self.driver.set(RECORD_PREFIX + self.sender, self.current.to_dict())
        self.driver.commit()
        spends = [self.compact_spend(nonce) for nonce in (4, 5)]
        proposal = RequestProcessProposal(txs=spends)
        for raw in spends:
            self.assertEqual((await self.app.check_tx(raw)).code, 0)
        self.assertEqual((await self.app._process_proposal(proposal)).status, 1)

        replacement, _, _ = record(self.current.epoch)
        self.driver.set(RECORD_PREFIX + self.sender, replacement.to_dict())
        self.driver.commit()
        self.assertEqual((await self.app._process_proposal(proposal)).status, 2)
        self.driver.set(RECORD_PREFIX + self.sender, self.current.to_dict())
        self.driver.set(
            POLICY_KEY, {"version": 1, "transition_chi": 1000, "enrollment_open": False}
        )
        self.driver.commit()
        self.assertEqual((await self.app._process_proposal(proposal)).status, 2)

    async def test_strict_nonce_jump_applies_to_cached_spends_and_recovery(self):
        self.driver.set(POLICY_KEY, {"version": 2, "transition_chi": 1000})
        self.driver.set(RECORD_PREFIX + self.sender, self.current.to_dict())
        self.driver.commit()
        limit, beyond = map(self.compact_spend, (1027, 1028))
        self.assertEqual((await self.app.check_tx(limit)).code, 0)
        self.assertNotEqual((await self.app.check_tx(beyond)).code, 0)
        candidate, active, recovery = record(1)
        for nonce, accepted in ((1027, True), (1028, False)):
            change = wire(self.transition("recover", nonce, candidate, active, recovery))
            self.assertEqual((await self.app.check_tx(change)).code == 0, accepted)
        self.app.nonce_storage.set_nonce(self.sender, 4)
        self.driver.commit()
        self.assertEqual((await self.app.check_tx(beyond, recheck=True)).code, 0)

    async def test_adjacent_compact_nonce_jumps_follow_included_spends(self):
        self.driver.set(POLICY_KEY, {"version": 2, "transition_chi": 1000})
        self.driver.set(RECORD_PREFIX + self.sender, self.current.to_dict())
        self.driver.commit()
        a, b, c, far = map(self.compact_spend, (1027, 1028, 2051, 3076))
        prepared = await self.app.prepare_proposal(
            RequestPrepareProposal(txs=[a, c, far, b], max_tx_bytes=100000)
        )
        self.assertEqual(list(prepared.txs), [a, b, c])
        accepted = await self.app._process_proposal(RequestProcessProposal(txs=prepared.txs))
        self.assertEqual(accepted.status, 1)

    async def test_proposer_orders_adjacent_compact_spends_after_relay_inversion(self):
        self.driver.set(POLICY_KEY, {"version": 2, "transition_chi": 1000})
        self.driver.set(RECORD_PREFIX + self.sender, self.current.to_dict())
        self.driver.commit()

        compact = self.compact_spend
        stale, low, middle, high = map(compact, (3, 4, 5, 7))
        for raw in (middle, high, low):
            self.assertEqual((await self.app.check_tx(raw)).code, 0)
        limit = len(low) + len(middle) + len(high)
        prepared = await self.app.prepare_proposal(
            RequestPrepareProposal(txs=[middle, stale, middle, high, low], max_tx_bytes=limit)
        )
        self.assertEqual(list(prepared.txs), [low, middle, high])
        accepted = await self.app._process_proposal(RequestProcessProposal(txs=prepared.txs))
        self.assertEqual(accepted.status, 1)
        rejected = await self.app._process_proposal(RequestProcessProposal(txs=[middle, low]))
        self.assertEqual(rejected.status, 2)

        # The proposer may not move the low spend across a different sender.
        other = "ab" * 32
        self.driver.set(RECORD_PREFIX + other, self.current.to_dict())
        self.driver.commit()
        with patch.object(self, "sender", other):
            unrelated = compact(1)
        prepared = await self.app.prepare_proposal(
            RequestPrepareProposal(txs=[high, low, unrelated, middle], max_tx_bytes=100000)
        )
        self.assertEqual(list(prepared.txs), [low, high, unrelated])

        # An authorized key change remains a barrier even for a lower nonce.
        candidate, active, recovery = record(1)
        change = wire(self.transition("recover", 8, candidate, active, recovery))
        prepared = await self.app.prepare_proposal(
            RequestPrepareProposal(txs=[high, middle, change, low], max_tx_bytes=100000)
        )
        self.assertEqual(list(prepared.txs), [middle, high, change])

    def test_committed_parent_during_execution_defers_unsafe_checks(self):
        from types import SimpleNamespace

        from xian.methods.check_tx import check_executing_parent

        self.driver.set(POLICY_KEY, {"version": 2, "transition_chi": 1000})
        self.driver.set(RECORD_PREFIX + self.sender, self.current.to_dict())
        self.driver.commit()
        spend = self.hybrid_tx(5)
        raw = hybrid.compact_transaction(
            canonical_json_text(spend["payload"]).encode(),
            bytes.fromhex(spend["metadata"]["auth"]["signature"]),
        )
        storage = self.driver.committed_storage()
        self.assertIsNone(check_executing_parent(self.app, b"{}", storage))
        # Neither an unsupported cache nor a native live-check miss may
        # fall through into the driver's pending block overlay.
        for cache in (
            None,
            SimpleNamespace(chain_id="other"),
            SimpleNamespace(chain_id=self.app.chain_id, check_account_live=lambda *a, **k: False),
        ):
            with patch.object(self.app, "transaction_admission_cache", cache):
                self.assertIsNone(check_executing_parent(self.app, raw, storage))

    async def test_contract_blocks_do_not_compete_with_admission(self):
        from xian.methods.finalize_block import _run_transactions

        transfer = {"tx": {"payload": self.payload()}}
        swap = {"tx": {"payload": dict(self.payload(), contract="con_dex", function="swap")}}
        token = {"tx": {"payload": dict(self.payload(), contract="con_token")}}
        approval = {"tx": {"payload": dict(self.payload(), function="approve")}}
        for entries in ([swap], [token], [approval], [transfer, swap], [transfer, {"error": {}}]):
            with patch(
                "xian.methods.finalize_block._execute_block_transactions",
                side_effect=lambda *a, **k: threading.get_ident(),
            ):
                worker = await _run_transactions(self.app, entries, height=2, block_hash="aa")
                self.assertEqual(worker, threading.get_ident())
                self.assertIsNone(self.app._admission_parent)

    async def test_compact_admission_uses_committed_parent_during_execution(self):
        self.driver.set(POLICY_KEY, {"version": 2, "transition_chi": 1000})
        self.driver.set(RECORD_PREFIX + self.sender, self.current.to_dict())
        self.driver.commit()
        spend = self.hybrid_tx(5)
        raw = hybrid.compact_transaction(
            canonical_json_text(spend["payload"]).encode(),
            bytes.fromhex(spend["metadata"]["auth"]["signature"]),
        )
        entered = threading.Event()
        release = threading.Event()

        def run(*args, **kwargs):
            entered.set()
            assert release.wait(5)
            return []

        from xian.methods.finalize_block import _run_transactions

        async def execute():
            async with self.app._state_transition_lock:
                await _run_transactions(self.app, [{"tx": spend}], height=2, block_hash="aa")

        self.driver.set(f"__n.{self.sender}:", 7)
        with patch("xian.methods.finalize_block._execute_block_transactions", run):
            block = asyncio.create_task(execute())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                self.assertEqual((await asyncio.wait_for(self.app.check_tx(raw), 1)).code, 0)
                bad = bytearray(raw)
                bad[50] ^= 1
                self.assertNotEqual(
                    (await asyncio.wait_for(self.app.check_tx(bytes(bad)), 1)).code, 0
                )
                recheck = asyncio.create_task(self.app.check_tx(raw, recheck=True))
                block.cancel()
                await asyncio.sleep(0)
                self.assertFalse(recheck.done())
                self.assertTrue(self.app._state_transition_lock.locked())
            finally:
                release.set()
                await asyncio.gather(block, return_exceptions=True)
        self.assertTrue(block.cancelled())
        await asyncio.wait_for(recheck, 1)
        self.driver.commit()
        self.assertNotEqual((await self.app.check_tx(raw)).code, 0)

    async def test_strict_recheck_reuses_authentication_and_reads_live_state(self):
        self.app.tx_fee_policy = TxFeePolicy.paid_metered()
        self.driver.set(POLICY_KEY, {"version": 2, "transition_chi": 1000})
        self.driver.set(RECORD_PREFIX + self.sender, self.current.to_dict())
        self.driver.commit()
        spend = self.hybrid_tx()
        raw = hybrid.compact_transaction(
            canonical_json_text(spend["payload"]).encode(),
            bytes.fromhex(spend["metadata"]["auth"]["signature"]),
        )
        # 1,000 chi at 20 chi/XIAN leaves zero spendable after fee reservation.
        self.driver.set(f"currency.balances:{self.sender}", 50)
        self.driver.commit()
        with patch(
            "xian.methods.check_tx._validate_live", side_effect=AssertionError("cold fallback")
        ):
            self.assertEqual((await self.app.check_tx(raw)).code, 0)
        with patch(
            "xian_vm_core.decode_account_candidate", side_effect=AssertionError("redundant decode")
        ):
            proposal = await self.app.prepare_proposal(
                RequestPrepareProposal(txs=[raw], max_tx_bytes=len(raw))
            )
            self.assertEqual(list(proposal.txs), [raw])
            self.driver.set(RECORD_PREFIX + self.sender, None)
            self.driver.commit()
            proposal = await self.app.prepare_proposal(
                RequestPrepareProposal(txs=[raw], max_tx_bytes=len(raw))
            )
            self.assertEqual(list(proposal.txs), [])
            self.driver.set(RECORD_PREFIX + self.sender, self.current.to_dict())
            self.driver.commit()
            self.assertEqual((await self.app.check_tx(raw, recheck=True)).code, 0)
            self.driver.set(f"currency.balances:{self.sender}", 0)
            self.driver.commit()
            self.assertNotEqual((await self.app.check_tx(raw, recheck=True)).code, 0)
            self.driver.set(f"currency.balances:{self.sender}", 50000)
            self.driver.set("chi_cost.S:value", 0)
            self.driver.commit()
            self.assertNotEqual((await self.app.check_tx(raw, recheck=True)).code, 0)
            self.driver.set("chi_cost.S:value", 20)
            self.driver.commit()
            self.app.tx_fee_policy = TxFeePolicy.from_chain_state(
                TxFeePolicy.paid_metered().to_state(), ChiMinimums(250, 2).to_state()
            )
            self.assertNotEqual((await self.app.check_tx(raw, recheck=True)).code, 0)
            self.app.tx_fee_policy = TxFeePolicy.paid_metered(max_tx_chi=999)
            self.assertNotEqual((await self.app.check_tx(raw, recheck=True)).code, 0)
            self.app.tx_fee_policy = TxFeePolicy.paid_metered()
            self.assertEqual((await self.app.check_tx(raw, recheck=True)).code, 0)
            self.app.nonce_storage.set_nonce(self.sender, 5)
            self.driver.commit()
            self.assertNotEqual((await self.app.check_tx(raw, recheck=True)).code, 0)
        self.app.nonce_storage.set_nonce(self.sender, 4)
        fresh, _, _ = record(1)
        self.driver.set(RECORD_PREFIX + self.sender, fresh.to_dict())
        self.driver.commit()
        self.assertNotEqual((await self.app.check_tx(raw, recheck=True)).code, 0)
        self.driver.set(RECORD_PREFIX + self.sender, self.current.to_dict())
        self.driver.set(
            POLICY_KEY, {"version": 1, "enrollment_open": False, "transition_chi": 1000}
        )
        self.driver.commit()
        self.assertNotEqual((await self.app.check_tx(raw, recheck=True)).code, 0)

    async def finalize_raw(self, raw):
        response = await self.app._finalize_block(
            RequestFinalizeBlock(height=self.height, txs=[raw], hash=bytes([self.height]) * 32)
        )
        await self.app.commit()
        self.height += 1
        return response

    def index(self, raw, response):
        """What the index service stores for ``raw``, read back from the block."""
        reindexer = BdsReindexer(bds=None, block_source=None, state_patch_manager=None)
        result = response.tx_results[0]
        return reindexer._build_transaction_payload(
            tx_index=0,
            chain_id=self.app.chain_id,
            tx_b64=base64.b64encode(raw),
            tx_result_rpc={
                "code": result.code,
                "data": base64.b64encode(result.data),
                "gas_used": str(result.gas_used),
            },
        )

    async def test_strict_chain_uses_key_commitment_for_new_accounts(self):
        from xian.fee_policy import CHI_MINIMUMS_KEY

        self.app.tx_fee_policy = TxFeePolicy.from_chain_state(
            TxFeePolicy.free_metered().to_state(), ChiMinimums().to_state()
        )
        self.driver.set(CHI_MINIMUMS_KEY, ChiMinimums().to_state())
        self.driver.set(POLICY_KEY, {"version": 2, "transition_chi": 4096})
        self.driver.commit()
        self.app.state_root_cache.rebuild_from_driver(self.driver)
        self.assertEqual((await self.app.check_tx(wire(self.legacy()))).code, 1)
        self.assertEqual((await self.app.check_tx(wire(self.transition()))).code, 1)
        self.sender = hybrid.account_address(self.current)
        first = self.payload(0)
        message = canonical_json_text(first).encode()
        frame = bytes.fromhex(proof(self.current.active, 0, message, self.active, "opening"))
        opening = hybrid.opening_transaction(self.current, message, frame)
        self.assertEqual((await self.app.check_tx(opening)).code, 0)
        self.assertEqual(self.index(opening, await self.finalize_raw(opening)).payload, first)
        self.assertEqual(
            self.driver.value_from_disk(RECORD_PREFIX + self.sender), self.current.to_dict()
        )
        self.driver.set_contract_from_source(
            name="con_strict",
            source="owner = Variable()\n@export\ndef remember():\n    owner.set(ctx.signer)\n",
        )
        self.driver.commit()
        self.app.state_root_cache.rebuild_from_driver(self.driver)
        spend = self.hybrid_tx()
        spend["payload"].update(contract="con_strict", function="remember", kwargs={})
        self.supply_estimated_chi(spend["payload"])
        signed_payload = canonical_json_text(spend["payload"]).encode()
        spend["metadata"]["auth"]["signature"] = proof(
            self.current.active, 0, signed_payload, self.active
        )
        self.assertEqual((await self.app.check_tx(wire(spend))).code, 1)
        compact = bytes.fromhex(spend["metadata"]["auth"]["signature"])
        compact = b"XIAN\x01" + compact + canonical_json_text(spend["payload"]).encode()
        self.assertEqual((await self.app.check_tx(compact)).code, 0)
        self.assertEqual(
            (await self.app._process_proposal(RequestProcessProposal(txs=[compact]))).status, 1
        )
        self.assertEqual(
            (await self.app._process_proposal(RequestProcessProposal(txs=[wire(spend)]))).status, 2
        )
        for offset in (
            len(hybrid.COMPACT_TAG) + hybrid.HEADER_BYTES,
            len(hybrid.COMPACT_TAG) + hybrid.AUTH_BYTES - 1,
        ):
            damaged = bytearray(compact)
            damaged[offset] ^= 1
            self.assertEqual((await self.app.check_tx(bytes(damaged))).code, 1)
        response = await self.app._finalize_block(
            RequestFinalizeBlock(height=self.height, txs=[compact], hash=b"x" * 32)
        )
        self.assertEqual(len(response.tx_results), 1)
        self.assertEqual(response.tx_results[0].code, 0, response.tx_results[0].data)
        indexed = self.index(compact, response)
        self.assertEqual(indexed.envelope, spend)
        self.assertEqual(indexed.tx_result["hash"], hashlib.sha256(compact).hexdigest().upper())
        await self.app.commit()
        self.assertEqual(self.app.nonce_storage.get_nonce(self.sender), 5)
        self.assertEqual(self.driver.get("con_strict.owner"), self.sender)
