import pytest

from xian.runtime_features import require_runtime_feature_support


def test_historical_pairing_chain_requires_pinned_release():
    with pytest.raises(RuntimeError, match="historical release"):
        require_runtime_feature_support({"zk": True, "matrict": False})


@pytest.mark.parametrize("value", [None, 1, "true"])
def test_capability_requires_exact_boolean_in_genesis(value):
    from xian.matrict import validate_genesis

    with pytest.raises(ValueError, match="boolean"):
        validate_genesis({"genesis": [{"key": "__runtime_features.matrict", "value": value}]}, None)


def test_pool_id_cannot_enable_without_capability():
    from xian.matrict import validate_genesis

    with pytest.raises(ValueError, match="disabled"):
        validate_genesis({"genesis": [{"key": "__matrict_pool_id", "value": "ab" * 32}]}, None)


def test_full_simulation_body_and_legacy_hex_share_the_same_bound():
    from xian.simulator import MAX_SIMULATION_PAYLOAD_BYTES, decode_simulation_payload

    # Full sized MatRiCT spends carry roughly 130 kB of standard base64.
    prefix = b'{"contract":"con_native_shielded_pool","function":"pay","kwargs":{"record":"'
    suffix = b'"}}'
    payload = prefix + b"A" * (MAX_SIMULATION_PAYLOAD_BYTES - len(prefix) - len(suffix)) + suffix
    assert decode_simulation_payload(payload) == decode_simulation_payload(payload.hex())
    for over in (payload + b" ", (payload + b" ").hex()):
        with pytest.raises(ValueError, match="exceeds"):
            decode_simulation_payload(over)


@pytest.mark.parametrize(
    "key",
    [
        "__runtime_features.matrict",
        "__matrict_pool_id",
        "con_native_shielded_pool.notes:0",
        "con_native_shielded_pool.serials:00",
        "con_native_shielded_pool.__source__",
        "currency.balances:con_native_shielded_pool",
        "currency.approvals:con_native_shielded_pool:other",
    ],
)
def test_governance_cannot_replace_pool_identity_escrow_or_history(key, tmp_path):
    from xian.utils.state_patches import _validate_patch_key

    with pytest.raises(ValueError, match="immutable"):
        _validate_patch_key(tmp_path / "proposal.json", key)


def test_ledger_pages_have_one_committed_anchor_and_never_query_wallet_identifiers():
    from types import SimpleNamespace

    from xian.matrict import FLAG, ID, POOL, ledger_page
    from xian.methods.query import QueryContext

    state = {
        FLAG: True,
        ID: "12" * 32,
        "__latest_block": {"height": 7, "hash": "34" * 32, "nanos": 7},
        POOL + ".note_count": 1,
        POOL + ".serial_count": 1,
        POOL + ".notes:0": "public-note",
        POOL + ".deliveries:0": {"output_index": 1, "packet": "public-packet"},
        POOL + ".serial_index:0": "56" * 32,
    }
    driver = SimpleNamespace(value_from_disk=state.get)
    app = SimpleNamespace(chain_id="local", client=SimpleNamespace(raw_driver=driver))

    def page(key, params):
        parts = ["matrict", key] + [k + "=" + v for k, v in params.items()]
        return ledger_page(
            QueryContext(app=app, path_parts=parts, params=params, route="matrict", key=key)
        )

    assert page("status", {})["height"] == 7
    notes = page("notes", {"start": "0", "limit": "1"})
    assert notes["notes"] == [
        {"index": 0, "note": "public-note", "delivery": "public-packet", "output_index": 1}
    ]
    spent = page("serials", {"start": "0", "limit": "256"})
    assert spent["serials"] == ["56" * 32]
    assert notes["app_hash"] == spent["app_hash"] == "34" * 32
    assert notes["next"] == spent["next"] == 1
    assert page("notes", {"start": "1"})["notes"] == []
    from base64 import b64decode

    from xian.state_root import StateRootCache

    app.state_root_cache = StateRootCache()
    with pytest.raises(ValueError):
        page("status", {"proof": "1"})
    state["__latest_block"]["hash"] = app.state_root_cache.rebuild(state.items()).hex()
    for kind, size in (("status", 4), ("notes", 2), ("serials", 1)):
        proofs = page(kind, {"proof": "1"})["proofs"]
        assert len(proofs) == size
        assert all(len(b64decode(path, validate=True)) % 32 == 0 for path in proofs)
    for params in (
        {"proof": "0"},
        {"start": "2"},
        {"start": "01"},
        {"limit": "0"},
        {"limit": "33"},
        {"owner": "secret"},
    ):
        with pytest.raises(ValueError):
            page("notes", params)


@pytest.mark.parametrize(
    "operation,tag,size", [("deposit", 1, 20281), ("pay", 2, 97241), ("withdraw", 3, 97742)]
)
def test_strict_simulation_charges_exact_physical_compact_bytes(operation, tag, size):
    from base64 import b64encode

    from xian_accounts.hybrid import AUTH_BYTES, COMPACT_TAG

    from xian.simulator import _estimated_transaction_size, _SpendEnvelope
    from xian.utils.encoding import canonical_json_text

    record = b"XMP1" + bytes([tag]) + bytes(size - 5)
    payload = {
        "contract": "con_native_shielded_pool",
        "sender": "ab" * 32,
        "function": operation,
        "kwargs": {"record": b64encode(record).decode()},
    }
    signed_payload = {**payload, "chain_id": "local", "nonce": 12, "chi_supplied": 80000}
    header = dict(signed_payload, kwargs={"record": ""})
    wire = COMPACT_TAG + bytes(AUTH_BYTES) + record + canonical_json_text(header).encode()
    assert _estimated_transaction_size(
        payload, chain_id="local", nonce=12, chi_supplied=80000, envelope=_SpendEnvelope.COMPACT
    ) == (len(wire), len(wire))


def test_private_fees_are_an_explicit_immutable_genesis_choice(tmp_path):
    from xian.matrict import validate_checkpoint_identity
    from xian.utils.state_patches import _validate_patch_key

    key = "con_native_shielded_pool.private_fees_v1"
    with pytest.raises(ValueError, match="immutable"):
        _validate_patch_key(tmp_path / "proposal.json", key)
    with pytest.raises(ValueError, match="identity"):
        validate_checkpoint_identity({key: True}.get, {"genesis": []})
