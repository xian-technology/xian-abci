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

## Native private XIAN genesis

The native pool is disabled in ordinary local and public templates. To rehearse it on a fresh network, use the `local-matrict` bundle with strict version-two accounts, ML-DSA-65 validators, paid metering, and a unique nonzero 32-byte `matrict_pool_id` in lowercase hex. Set `runtime_features={"matrict":true,"zk":false}` in the public genesis builder inputs. The node verifies the canonical source and executable for both native currency and the pool. The escrow, public note index and spent-serial index must start empty.

For fresh Malachite development networks, `xian network localnet init
--genesis-profile matrict` supplies these inputs and creates owner-only local
signer files. `build_local_network_genesis` also accepts each validator's
`validator_public_key_hex` and `validator_key_type` directly for bootstrap
from an external signer. Wallet proof generation uses the verifier-matched
WASM prover shipped by the Xian JavaScript SDK.

The capability and scoped pool identifier are fixed by that genesis. Restore a running pool from its original genesis and a verified snapshot. Existing pairing-enabled chains require their pinned historical release for replay. New nodes reject an enabled historical pairing policy at startup. This release provides no state-patch mechanism to confer private balances or reinterpret earlier notes.
