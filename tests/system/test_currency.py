import os
import unittest

from contracting.local import ContractingClient

from xian.config_paths import resolve_contracts_dir


class TestCurrencyContract(unittest.TestCase):
    def setUp(self):

        # Called before every test, bootstraps the environment.
        self.chain_id = "test-chain"
        self.environment = {
            "chain_id": self.chain_id
        }
        self.deployer_vk = "xian-deployer"

        self.client = ContractingClient(vm_profile="xian_vm_v2", environment=self.environment)
        self.addCleanup(self.client.close)
        self.client.flush()

        self.contracts_dir = str(resolve_contracts_dir())

        currency_path = os.path.join(self.contracts_dir, "currency.s.py")
        with open(currency_path) as f:
            code = f.read()
            self.client.submit(code, name="currency", constructor_args={"vk": self.deployer_vk})

        self.currency = self.client.get_contract_proxy("currency")

    def tearDown(self):
        # Called after every test, ensures each test starts with a clean slate and is isolated from others
        self.client.flush()

    def test_balance_of(self):
        # GIVEN
        receiver = 'receiver_account'
        self.currency.balances[receiver] = 100000000000000

        # WHEN
        balance = self.currency.balance_of(address=receiver, signer="sys")

        # THEN
        self.assertEqual(balance, 100000000000000)

    def test_initial_balance(self):
        # GIVEN the initial setup
        # WHEN checking the initial balance
        sys_balance = self.currency.balances[self.deployer_vk]
        # THEN the balance should be as expected
        self.assertEqual(sys_balance, 5555555.55 + 5555555.55)

    def test_initial_team_lock_and_dao_balances(self):
        self.assertEqual(self.currency.balances["team_lock"], 16666666.65 + 49999999.95)
        self.assertEqual(self.currency.balances["dao"], 33333333.3)

    def test_intermediate_stream_accounts_are_empty(self):
        self.assertEqual(self.currency.balance_of(address="team_vesting", signer="sys"), 0)
        self.assertEqual(self.currency.balance_of(address="dao_funding_stream", signer="sys"), 0)

    def test_transfer(self):
        # GIVEN a transfer setup
        self.currency.transfer(amount=100, to="bob", signer=self.deployer_vk)
        # WHEN checking balances after transfer
        bob_balance = self.currency.balances["bob"]
        sys_balance = self.currency.balances[self.deployer_vk]
        # THEN the balances should reflect the transfer correctly
        self.assertEqual(bob_balance, 100)
        self.assertEqual(sys_balance, 5555555.55 + 5555555.55 - 100)

    def test_change_metadata(self):
        # GIVEN a non-operator trying to change metadata
        with self.assertRaises(Exception):
            self.currency.change_metadata(
                key="token_name", value="NEW TOKEN", signer="bob"
            )
        # WHEN the operator changes metadata
        self.currency.change_metadata(key="token_name", value="NEW TOKEN", signer="team_lock")
        new_name = self.currency.metadata["token_name"]
        # THEN the metadata should be updated correctly
        self.assertEqual(new_name, "NEW TOKEN")

    def test_change_metadata_cannot_replace_sensitive_authority_keys(self):
        for key in ("operator", "total_supply"):
            with self.subTest(key=key):
                original = self.currency.metadata[key]
                with self.assertRaises(Exception):
                    self.currency.change_metadata(
                        key=key,
                        value="attacker",
                        signer="team_lock",
                    )
                self.assertEqual(self.currency.metadata[key], original)

    def test_governance_controls_currency_operator(self):
        with self.assertRaises(AssertionError):
            self.currency.set_operator(new_operator="ops", signer="team_lock")
        self.currency.set_operator(new_operator="ops", signer="governance")
        self.assertEqual(self.currency.metadata["operator"], "ops")

    def test_approve_and_allowance(self):
        # GIVEN an approval setup
        self.currency.approve(amount=500, to="eve", signer="sys")
        # WHEN checking the allowance
        allowance = self.currency.approvals["sys", "eve"]
        # THEN the allowance should be set correctly
        self.assertEqual(allowance, 500)

    def test_transfer_from_without_approval(self):
        # GIVEN an attempt to transfer without approval
        # WHEN the transfer is attempted
        # THEN it should fail
        with self.assertRaises(Exception):
            self.currency.transfer_from(
                amount=100, to="bob", main_account="sys", signer="bob"
            )

    def test_transfer_from_with_approval(self):
        # GIVEN a setup with approval
        self.currency.approve(amount=200, to="bob", signer=self.deployer_vk)
        # WHEN transferring with approval
        self.currency.transfer_from(
            amount=100, to="bob", main_account=self.deployer_vk, signer="bob"
        )
        bob_balance = self.currency.balances["bob"]
        sys_balance = self.currency.balances[self.deployer_vk]
        remaining_allowance = self.currency.approvals[self.deployer_vk, "bob"]
        # THEN the balances and allowance should reflect the transfer
        self.assertEqual(bob_balance, 100)
        self.assertEqual(sys_balance, 5555555.55 + 5555555.55 - 100)
        self.assertEqual(remaining_allowance, 100)

    def test_approve_overwrites_previous_allowance(self):
        # GIVEN an initial approval setup
        self.currency.approve(amount=500, to="eve", signer="sys")
        initial_allowance = self.currency.approvals["sys", "eve"]
        self.assertEqual(initial_allowance, 500)
        
        # WHEN a new approval is made
        self.currency.approve(amount=200, to="eve", signer="sys")
        new_allowance = self.currency.approvals["sys", "eve"]
        
        # THEN the new allowance should overwrite the old one
        self.assertEqual(new_allowance, 200)

    def test_permit_rejects_raw_signatures_without_touching_allowance(self):
        owner = "ab" * 32
        self.currency.approve(amount=2, to="dex", signer=owner)
        with self.assertRaisesRegex(AssertionError, "Invalid account permit"):
            self.currency.permit(
                owner=owner,
                spender="dex",
                amount=10,
                nonce=0,
                deadline="2099-01-01 00:00:00",
                signature="aa" * 64,
                signer="relay",
            )
        self.assertEqual(self.currency.approvals[owner, "dex"], 2)
        self.assertIsNone(self.currency.quick_read("permit_nonces", owner))


if __name__ == "__main__":
    unittest.main()
