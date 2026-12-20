from abci.malachite.v1.types_pb2 import ResponseInitChain
from xian.evidence_policy import (
    evidence_checkpoint_height,
    genesis_time_nanos,
    validate_genesis_evidence_policy,
    validate_init_evidence_request,
)
from xian.execution_policy import validate_genesis_execution_policy
from xian.malachite_application import initialize as initialize_malachite_genesis


async def init_chain(self, req) -> ResponseInitChain:
    abci_genesis_state = self.genesis["abci_genesis"]
    validate_genesis_execution_policy(abci_genesis_state)
    evidence_policy = validate_genesis_evidence_policy(self.genesis)
    genesis_nanos = genesis_time_nanos(self.genesis["genesis_time"])
    genesis_height = evidence_checkpoint_height(abci_genesis_state)
    validate_init_evidence_request(req, evidence_policy, nanos=genesis_nanos, height=genesis_height)
    state_root, validators = initialize_malachite_genesis(self, req, nanos=genesis_nanos)

    return ResponseInitChain(
        consensus_params=evidence_policy.consensus_params(
            nanos=genesis_nanos, height=genesis_height
        ),
        app_hash=state_root,
        validators=validators,
    )
