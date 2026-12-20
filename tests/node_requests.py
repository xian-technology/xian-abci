"""Construct the native genesis request from a test node home."""

def init_request(genesis):
    from google.protobuf.timestamp_pb2 import Timestamp

    from abci.malachite.v1.types_pb2 import RequestInitChain, ValidatorParams
    from xian.evidence_policy import validate_genesis_evidence_policy
    from xian.validator_keys import ValidatorSuite

    time = Timestamp()
    time.FromJsonString(genesis["genesis_time"])
    policy = validate_genesis_evidence_policy(genesis)
    params = policy.consensus_params(nanos=time.ToNanoseconds(), height=0)
    suite = ValidatorSuite.from_genesis(genesis)
    params.validator.CopyFrom(ValidatorParams(pub_key_types=[suite.key_type]))
    req = RequestInitChain(
        chain_id=genesis["chain_id"], time=time, initial_height=1, consensus_params=params
    )
    for member in genesis["validators"]:
        req.validators.add(
            pub_key=suite.proto_key(suite.decode_json(member["pub_key"])),
            power=int(member["power"]),
        )
    return req
