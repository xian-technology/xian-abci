# Chain Asset Ownership

`xian-abci` is the universal node runtime. Chain-specific assets are owned by the
sibling `xian-configs` repository.

## Current Source Of Truth

Active network assets live in `xian-configs`:

- `networks/<name>/manifest.json`
- `networks/<name>/genesis.json`
- `contracts/`

## Policy

- Do not add chain-specific genesis files, seed lists, snapshots, or product
  network metadata to `xian-abci`.
- Keep genesis resolution and contract loading pointed at canonical paths in
  `xian-configs`.

## Bundled account authority

A contract bundle can commit a top-level `account_registry` with 
`policy` and `records`. Use strict policy version 2 and a map from account
handles to public hybrid account records. An optional `legacy` list names the
old Ed25519 addresses that may enroll once. It needs `"enrollment_open": true` in
the policy. A funded address has a record or is listed, never both. The builder checks duplicate JSON
keys and refuses registry overrides. The network builder requires ML-DSA-65
consensus keys and checks custody for funded public keys, validator accounts
and their reward keys. For operator inputs see
[the bundle schema](../../xian-configs/contracts/README.md#validator-and-account-keys).

## Local validator configuration

With the standard local bundle, `build_local_network_genesis` supplies the
validator contract with the same powers as the consensus declaration.
Use `validator_constructor_overrides={"power_mode": "requested"}` for
unequal powers. Equal mode rejects powers that conflict with its policy.
Each validator's optional `reward_key` defaults to its account. Setting
a different recipient changes the committed state and the application hash.
Strict accounts require custody records for the recipient as well.

## Native private XIAN genesis

The native pool is disabled in ordinary local and public templates. To rehearse it on a fresh network, use the `local-matrict` bundle with strict version-two accounts, ML-DSA-65 validators, paid metering, and a unique nonzero 32-byte `matrict_pool_id` in lowercase hex. Set `runtime_features={"matrict":true,"zk":false}` in the public genesis builder inputs. The node verifies the canonical source and executable for both native currency and the pool. The escrow, public note index and spent-serial index must start empty.

For fresh Malachite development networks, `xian network localnet init
--genesis-profile matrict` supplies these inputs and creates owner-only local
signer files. `build_local_network_genesis` also accepts each validator's
`validator_public_key_hex` and `validator_key_type` directly for bootstrap
from an external signer. Wallet proof generation uses the verifier-matched
WASM prover shipped by the Xian JavaScript SDK.

The capability and scoped pool identifier are fixed by that genesis. Restore a running pool from its original genesis and a verified snapshot. Existing pairing-enabled chains require their pinned historical release for replay. New nodes reject an enabled historical pairing policy at startup. This release provides no state-patch mechanism to confer private balances or reinterpret earlier notes.
