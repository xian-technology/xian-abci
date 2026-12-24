use super::*;
use prost::Message;
use serde_json::json;
use xian_vm_core::{VmDecimal, VmEvent, VmException};

fn text(value: &str) -> VmValue {
    VmValue::String(value.to_owned())
}

fn meta() -> BlockMeta {
    BlockMeta {
        nanos: 1_790_000_000_000_000_000,
        height: VmValue::Int(5.into()),
        hash: text("ab"),
        chain_id: text("local"),
    }
}

fn document() -> Value {
    json!({
        "metadata": {"signature": "abc"},
        "payload": {"nonce": 0, "kwargs": {"memo": "é\n\x7f👑"}}
    })
}

fn outcome() -> TxOutcome {
    TxOutcome {
        status: 0,
        result: text("done"),
        exception: None,
        writes: vec![("coin.balances:bob".into(), amount())],
        events: vec![],
        chi_used: 23.into(),
        rewards: None,
        chi_rate: None,
        output_writes: 1,
        contract_costs: vec![],
        unprepared: false,
    }
}

fn amount() -> VmValue {
    VmValue::Decimal(VmDecimal::from_str_literal("1.23450").unwrap())
}

// Digests cover the entire ExecTxResult serialized by the Python application
// via tx_hash_from_tx, encode_abci_json and _build_tx_events.
#[test]
fn transfer_includes_indexed_fields_and_state_before_contract_events() {
    let mut tx = outcome();
    tx.events.push(VmEvent {
        contract: "coin".into(),
        event: "Transfer".into(),
        caller: text("alice"),
        signer: text("alice"),
        data_indexed: vec![("to".into(), text("bob"))],
        data: vec![(
            "nested".into(),
            VmValue::List(vec![
                amount(),
                VmValue::Bytes(vec![255, b'\'']),
                VmValue::Bool(true),
            ]),
        )],
    });
    let wire = paid(&document(), &meta(), &tx).unwrap();
    assert_eq!(wire.events[0].attributes[0].key, "coin_balances__bob");
    assert_eq!(
        wire.events[1].attributes[4].value,
        r#"['1.2345', 'b"\\xff\'"', True]"#
    );
    assert_eq!(
        hex::encode(Sha3_256::digest(wire.encode_to_vec())),
        "606b2d13cae8fbf23426f7b740507709b545be0a2e62dca3721f3f8cbd22ea44"
    );
}

#[test]
fn failure_keeps_fee_write_in_data_only_and_reports_structured_exception() {
    let tx = TxOutcome {
        status: 1,
        result: text("ignored"),
        exception: Some(VmException {
            name: "AssertionError".into(),
            args: vec![
                text("can't"),
                VmValue::List(vec![VmValue::Bool(true), VmValue::None]),
                VmValue::Bytes(vec![255, b'\'']),
            ],
        }),
        ..outcome()
    };
    let wire = paid(&document(), &meta(), &tx).unwrap();
    assert!(wire.events.is_empty());
    assert_eq!(
        hex::encode(Sha3_256::digest(wire.encode_to_vec())),
        "d3efa2a1b2d8dfa49ba4019dbd556ddfccd2c20189210f343f446b9057d5ceac"
    );
}

#[test]
fn early_timestamp_uses_untagged_number_and_no_writes_emit_no_event() {
    let tx = TxOutcome {
        writes: vec![],
        ..outcome()
    };
    let wire = paid(&document(), &BlockMeta { nanos: 1, ..meta() }, &tx).unwrap();
    let data: Value = serde_json::from_slice(&wire.data).unwrap();
    assert!(wire.events.is_empty());
    assert_eq!(
        data["hash"],
        "8f988b7288e3b390115561c328081ce645d397dddf95e555b9ff43f174f5ac7a"
    );
}

#[test]
fn nested_event_conversion_stops_at_tuples_and_sets() {
    let v = VmValue::Dict(vec![(
        text("q"),
        VmValue::List(vec![
            amount(),
            VmValue::Bytes(b"can't".to_vec()),
            VmValue::Tuple(vec![amount()]),
            VmValue::Set(vec![amount()]),
            VmValue::FrozenSet(vec![amount()]),
            VmValue::Set(vec![]),
            VmValue::FrozenSet(vec![]),
        ]),
    )]);
    let tx = TxOutcome {
        writes: vec![("coin.memo".into(), v.clone())],
        events: vec![VmEvent {
            contract: "coin".into(),
            event: "Event".into(),
            caller: text("origin"),
            signer: text("sender"),
            data_indexed: vec![],
            data: vec![("payload".into(), v)],
        }],
        ..outcome()
    };
    let wire = paid(&document(), &meta(), &tx).unwrap();
    assert_eq!(
        wire.events[0].attributes[0].value,
        r#"{'q': [1.2345, b"can't", (1.2345,), {1.2345}, frozenset({1.2345}), set(), frozenset()]}"#
    );
    assert_eq!(
        wire.events[1].attributes[3].value,
        r#"{'q': ['1.2345', "can't", (1.2345,), {1.2345}, frozenset({1.2345}), set(), frozenset()]}"#
    );
}

fn failure_result(message: &str, name: &str, args: Vec<VmValue>) -> String {
    let tx = TxOutcome {
        status: 1,
        result: text(message),
        exception: Some(VmException {
            name: name.into(),
            args,
        }),
        ..outcome()
    };
    let wire = paid(&document(), &meta(), &tx).unwrap();
    let data: Value = serde_json::from_slice(&wire.data).unwrap();
    data["result"].as_str().unwrap().into()
}

#[test]
fn opaque_errors_remain_quoted_and_follow_safe_repr_limits() {
    assert_eq!(
        failure_result("ValueError('bad') at 0xff", "Custom", vec![]),
        r#""ValueError('bad')>"#
    );
    assert_eq!(
        failure_result(&format!("{} at 0xff", "a".repeat(2000)), "Custom", vec![]),
        format!("'{}", "a".repeat(1023))
    );
    let unicode = "é".repeat(1024);
    assert_eq!(
        failure_result(&unicode, "Custom", vec![]),
        format!("'{}", "é".repeat(1023))
    );
    assert_eq!(
        failure_result("ignored", "RuntimeError", vec![]),
        "RuntimeError()"
    );
}

#[test]
fn exception_args_follow_python_quoting_with_non_string_dict_keys() {
    let args = vec![
        VmValue::Dict(vec![(
            VmValue::Bytes(b"key".to_vec()),
            VmValue::ByteArray(vec![255]),
        )]),
        VmValue::Tuple(vec![text("both'\""), text("line\n\x01")]),
        VmValue::DeploymentHandle,
    ];
    assert_eq!(
        failure_result("ignored", "KeyError", args),
        r#"KeyError({b'key': bytearray(b'\xff')}, ('both\'"', 'line\n\x01'), '<Contract deployment helper>')"#
    );
}

#[test]
fn exception_uses_public_names_for_contract_and_type_handles() {
    let contract = VmValue::ContractHandle(xian_vm_core::VmContractHandle {
        module: "coin".into(),
        origin: "unrelated".into(),
    });
    let args = vec![
        contract,
        VmValue::TypeMarker("str".into()),
        VmValue::Dict(vec![(text("detail"), text("bad"))]),
    ];
    assert_eq!(
        failure_result("ignored", "TypeError", args),
        "TypeError('coin', 'str', {'detail': 'bad'})"
    );
}

#[test]
fn codec_errors_abort_receipt_construction() {
    let bad_meta = BlockMeta {
        chain_id: VmValue::DeploymentHandle,
        ..meta()
    };
    assert!(paid(&document(), &bad_meta, &outcome()).is_err());
    let bad_result = TxOutcome {
        result: VmValue::DeploymentHandle,
        ..outcome()
    };
    assert!(paid(&document(), &meta(), &bad_result).is_err());
}

#[test]
fn bytearray_and_bytes_escape_apostrophes_differently() {
    let args = vec![VmValue::ByteArray(vec![39]), VmValue::Bytes(vec![39])];
    assert_eq!(
        failure_result("ignored", "Exception", args),
        r#"Exception(bytearray(b"\'"), b"'")"#
    );
}

#[test]
fn refusal_matches_python_json_and_leaves_other_fields_unset() {
    let data = br#"{"error": "a \"\\\n\u007f\u00e9\ud83d\udc51"}"#;
    assert_eq!(
        refused("a \"\\\n\x7fé👑"),
        ExecTxResult {
            code: 1,
            data: data.to_vec().into(),
            ..Default::default()
        }
    );
}
