import hashlib
from types import SimpleNamespace
from unittest.mock import Mock

from google.protobuf.timestamp_pb2 import Timestamp

from tendermint.abci.types_pb2 import Misbehavior, MisbehaviorType, RequestFinalizeBlock, Validator
from xian.evidence_policy import DAY_NS, EVIDENCE_POLICY_KEY, EvidencePolicy
from xian.methods._evidence import (
    _resolve_misbehaving_validator_key,
    maybe_apply_evidence_penalties,
)
from xian.validator_keys import ValidatorSuite

KEY = "12" * 32
ADDRESS = hashlib.sha256(bytes.fromhex(KEY)).digest()[:20]


def app_with_reader(read):
    return SimpleNamespace(
        client=SimpleNamespace(raw_driver=SimpleNamespace(get=read)),
        validator_handler=SimpleNamespace(suite=ValidatorSuite.ED25519),
    )


def test_historical_evidence_uses_a_direct_consensus_address_index():
    state = {f"validators.consensus_keys:{ADDRESS.hex()}": KEY}
    read = Mock(side_effect=lambda key: state.get(key))
    app = app_with_reader(read)

    assert _resolve_misbehaving_validator_key(app, ADDRESS) == KEY
    read.assert_called_once_with(f"validators.consensus_keys:{ADDRESS.hex()}")


def test_liveness_only_reads_the_bounded_active_set_not_lifetime_registry():
    from xian.methods._evidence import active_validator_keys_by_address

    def read(key):
        assert key == "validators.active_validators"
        return [None, "bad", KEY]

    app = app_with_reader(read)
    assert active_validator_keys_by_address(app) == {ADDRESS: KEY}


def test_an_inconsistent_address_index_cannot_penalize_another_identity():
    read = Mock(return_value="34" * 32)
    app = app_with_reader(read)
    assert _resolve_misbehaving_validator_key(app, ADDRESS) is None
    assert _resolve_misbehaving_validator_key(app, b"") is None


def test_native_penalty_requires_evidence_live_at_the_committed_parent(monkeypatch):
    policy = EvidencePolicy.seed(
        0,
        params={
            "max_age_num_blocks": 1,
            "max_age_duration": DAY_NS,
            "max_bytes": 1000,
        },
        height=4,
    )
    state = {
        f"validators.consensus_keys:{ADDRESS.hex()}": KEY,
        EVIDENCE_POLICY_KEY: policy.to_state(),
        "__latest_block": {"hash": "ab" * 32, "height": 10, "nanos": 3 * DAY_NS},
    }
    app = app_with_reader(state.get)
    app.malachite = True
    app.client.raw_driver.value_from_disk = state.get
    apply = Mock(return_value=True)
    monkeypatch.setattr("xian.methods._evidence._apply_evidence_penalty", apply)

    def evidence(height, days):
        return Misbehavior(
            type=MisbehaviorType.DUPLICATE_VOTE,
            validator=Validator(address=ADDRESS, power=10),
            height=height,
            time=Timestamp(seconds=days * 86400),
            total_voting_power=40,
        )

    expired = evidence(3, 1)
    height_current = evidence(4, 1)
    time_current = evidence(3, 2)
    parent_block = evidence(10, 3)
    no_time = evidence(10, 3)
    no_time.ClearField("time")
    other_infraction = evidence(10, 3)
    other_infraction.type = MisbehaviorType.LIGHT_CLIENT_ATTACK
    request = RequestFinalizeBlock(
        misbehavior=[
            expired,
            evidence(0, 3),
            evidence(11, 3),
            evidence(10, 4),
            no_time,
            other_infraction,
            height_current,
            time_current,
            parent_block,
        ]
    )
    assert maybe_apply_evidence_penalties(app, request, height=11)
    assert [call.args[1] for call in apply.call_args_list] == [
        height_current,
        time_current,
        parent_block,
    ]
