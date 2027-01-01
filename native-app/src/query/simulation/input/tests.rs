use super::*;
use xian_vm_core::validator::parse_wire_json;

fn failed(data: &[u8], path: bool) -> String {
    decode(data, path).err().unwrap()
}

#[test]
fn normalization_and_size_match_python_with_optional_nonce() {
    let source = br#"{"payload":{"sender":"s","contract":"a","function":"f","kwargs":null,"nonce":700,"chain_id":"ignored","chi_supplied":66}}"#;
    let input = decode(source, false).unwrap();
    let expected =
        parse_wire_json(br#"{"contract":"a","function":"f","kwargs":{},"nonce":700,"sender":"s"}"#)
            .unwrap();
    assert_eq!(input.payload, expected);
    assert_eq!(input.nonce, Some(700));
    assert_eq!(
        input.hash,
        "fa9919353628356cde72355f9b1a0a60ccb2949568935880256ef2db4e4beb7b"
    );
    assert_eq!(
        input.sizes("local", 700, 1000, Envelope::Legacy).unwrap(),
        (275, 550)
    );
    assert_eq!(
        input
            .sizes("local", 700, 1000, Envelope::Registered)
            .unwrap(),
        (7020, 14040)
    );
    assert_eq!(
        input.sizes("local", 700, 1000, Envelope::Compact).unwrap(),
        (3513, 3513)
    );
}

#[test]
fn canonical_size_and_argument_order_use_different_encodings() {
    let source = r#"{"sender":"s","contract":"a","function":"f","kwargs":{"z":{"d":1,"b":2},"a":{"__fixed__":"0.5"},"note":"😀ä€"}}"#;
    let input = decode(hex::encode(source).as_bytes(), true).unwrap();
    assert_eq!(
        input.hash,
        "39f87116afd76aca09357bfa1636fb92ca923628267faa47590151a0ab2c68f4"
    );
    assert_eq!(input.nonce, None);
    assert_eq!(input.kwargs[0].0, "a");
    assert!(matches!(input.kwargs[0].1, V::Decimal(_)));
    let V::Dict(nested) = &input.kwargs[2].1 else {
        panic!("missing sorted object")
    };
    assert_eq!(nested[0].0, V::String("b".into()));
    assert_eq!(
        input.sizes("local", 7, 1000, Envelope::Legacy).unwrap(),
        (348, 666)
    );
    assert_eq!(
        input.sizes("local", 7, 1000, Envelope::Registered).unwrap(),
        (7093, 14156)
    );
    assert_eq!(
        input.sizes("local", 7, 1000, Envelope::Compact).unwrap(),
        (3571, 3571)
    );
}

#[test]
fn failures_preserve_reference_error_order() {
    for (json, error) in [
        ("[]", "simulation payload must be a JSON object"),
        (
            r#"{"payload":null}"#,
            "simulation payload must resolve to a JSON object",
        ),
        (
            r#"{"kwargs":[]}"#,
            "simulation payload kwargs must be a JSON object",
        ),
        (r#"{"sender":""}"#, "simulation payload missing sender"),
        (
            r#"{"sender":"s","contract":"a","function":"f","nonce":false}"#,
            "simulation payload nonce must be a non-negative integer",
        ),
        (
            r#"{"sender":"s","contract":"a","function":"f","nonce":-1}"#,
            "simulation payload nonce must be a non-negative integer",
        ),
        (
            "-0",
            "V2 JSON requires canonical safe integers or __big_int__",
        ),
        ("1.2", "V2 fractional JSON numbers require __fixed__"),
        ("bad", "Expecting value: line 1 column 1 (char 0)"),
        (
            "{",
            "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
        ),
    ] {
        assert_eq!(failed(json.as_bytes(), false), error, "{json}");
    }
}

#[test]
fn byte_and_hex_limits_are_inclusive() {
    let mut raw = br#"{"sender":"s","contract":"a","function":"f"}"#.to_vec();
    raw.resize(131_072, b' ');
    assert!(decode(&raw, false).is_ok());
    assert!(decode(hex::encode(&raw).as_bytes(), true).is_ok());
    raw.push(b' ');
    let message = "simulation payload exceeds 131072 bytes";
    assert_eq!(failed(&raw, false), message);
    assert_eq!(failed(hex::encode(raw).as_bytes(), true), message);
    assert_eq!(
        failed(b"0", true),
        "fromhex() arg must contain an even number of hexadecimal digits"
    );
    assert_eq!(
        failed(b"7b 0 ", true),
        "non-hexadecimal number found in fromhex() arg at position 4"
    );
    assert_eq!(failed(b"7b 7d", true), "simulation payload missing sender");
}

#[test]
fn signed_compact_payload_limit_applies_after_filling_header() {
    let source = json!({"sender":"s","contract":"a","function":"f"});
    let input = decode(source.to_string().as_bytes(), false).unwrap();
    let chain = "x".repeat(compact::MAX_PAYLOAD_BYTES - 100);
    assert_eq!(
        input.sizes(&chain, 7, 1000, Envelope::Compact).unwrap(),
        (134478, 134478)
    );
    assert_eq!(
        input
            .sizes(&(chain + "x"), 7, 1000, Envelope::Compact)
            .unwrap_err(),
        "invalid hybrid payload size/type"
    );
}

fn payment(function: &str, kwargs: Value) -> Result<(usize, usize), String> {
    let call = json!({"sender":"s","contract":"con_native_shielded_pool","function":function,"kwargs":kwargs});
    decode(call.to_string().as_bytes(), false)?.sizes("local", 7, 1000, Envelope::Compact)
}

#[test]
fn binary_payment_charges_decoded_record_instead_of_base64() {
    for (name, tag, size) in [("deposit", 1, 20281), ("withdraw", 3, 97742)] {
        let mut raw = b"XMP1".to_vec();
        raw.push(tag);
        raw.resize(size, 0);
        let wire = 3544 + name.len() + size;
        assert_eq!(
            payment(name, json!({"record":STANDARD.encode(&raw)})).unwrap(),
            (wire, wire)
        );
        assert!(payment("pay", json!({"record":STANDARD.encode(&raw)})).is_err());
    }
    let mut record = compact::PAY_MAGIC.to_vec();
    record.resize(compact::PAY_BYTES, b'Q');
    assert_eq!(
        payment("pay", json!({"record":STANDARD.encode(&record)})).unwrap(),
        (100788, 100788)
    );
    record[0] = 0;
    assert_eq!(
        payment("pay", json!({"record":STANDARD.encode(&record)})).unwrap_err(),
        "invalid private payment record"
    );
    assert_eq!(
        payment("pay", json!({"record":STANDARD.encode(compact::PAY_MAGIC)})).unwrap_err(),
        "invalid private payment record"
    );
    assert_eq!(
        payment("pay", json!({"record":3})).unwrap_err(),
        "invalid private payment record"
    );
    assert_eq!(
        payment("pay", json!({"record":"%%%"})).unwrap_err(),
        "Only base64 data is allowed"
    );
    assert_eq!(
        payment("pay", json!({})).unwrap_err(),
        "unexpected or missing fields"
    );
    assert_eq!(
        payment("pay", json!({"other":3})).unwrap_err(),
        "unexpected or missing fields"
    );
    assert!(payment("other", json!({})).is_ok());
}

#[test]
fn syntax_diagnostics_use_characters_and_the_original_position() {
    for (json, error) in [
        ("not-json", "Expecting value: line 1 column 1 (char 0)"),
        (
            "\n[1, ]",
            "Illegal trailing comma before end of array: line 2 column 3 (char 3)",
        ),
        (
            r#"{"a":2,}"#,
            "Illegal trailing comma before end of object: line 1 column 7 (char 6)",
        ),
        (r#"{"é":}"#, "Expecting value: line 1 column 6 (char 5)"),
        ("true x", "Extra data: line 1 column 6 (char 5)"),
        (
            r#"{"a":NaN}"#,
            "V2 fractional JSON numbers require __fixed__",
        ),
        ("-Infinity", "V2 fractional JSON numbers require __fixed__"),
        ("[1", "Expecting ',' delimiter: line 1 column 3 (char 2)"),
        (
            r#"{"a""#,
            "Expecting ':' delimiter: line 1 column 5 (char 4)",
        ),
        (
            r#"{"a"#,
            "Unterminated string starting at: line 1 column 2 (char 1)",
        ),
        (r#""a\J""#, r#"Invalid \escape: line 1 column 3 (char 2)"#),
    ] {
        assert_eq!(failed(json.as_bytes(), false), error, "{json}");
    }
    assert_eq!(
        failed(&[0xff], false),
        "'utf-8' codec can't decode byte 0xff in position 0: invalid start byte"
    );
    assert_eq!(
        failed(b"7b\x0b7d", true),
        "simulation payload missing sender"
    );
}

#[test]
fn malformed_tokens_and_utf8_match_client_diagnostics() {
    for (json, expected) in [
        ("0e", "Extra data: line 1 column 2 (char 1)"),
        ("[1.]", "Expecting ',' delimiter: line 1 column 3 (char 2)"),
        (
            r#"{"a":1,"#,
            "Expecting property name enclosed in double quotes: line 1 column 8 (char 7)",
        ),
        (
            r#""\uGHZZ""#,
            r"Invalid \uXXXX escape: line 1 column 3 (char 2)",
        ),
        (
            r#"{"a" 0}"#,
            "Expecting ':' delimiter: line 1 column 6 (char 5)",
        ),
        (
            r#"{a:0}"#,
            "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
        ),
        (
            r#"{"a":"b""#,
            "Expecting ',' delimiter: line 1 column 9 (char 8)",
        ),
        ("[1 2]", "Expecting ',' delimiter: line 1 column 4 (char 3)"),
        ("[", "Expecting value: line 1 column 2 (char 1)"),
        ("[1,", "Expecting value: line 1 column 4 (char 3)"),
        (
            "\"a\t\"",
            "Invalid control character at: line 1 column 3 (char 2)",
        ),
    ] {
        assert_eq!(failed(json.as_bytes(), false), expected, "{json}");
    }
    assert_eq!(
        failed(b"\xe1\x9b", false),
        "'utf-8' codec can't decode bytes in position 0-1: unexpected end of data"
    );
    assert_eq!(
        failed(b"\xc3\xff", false),
        "'utf-8' codec can't decode byte 0xc3 in position 0: invalid continuation byte"
    );
    assert_eq!(
        failed("g😀".as_bytes(), true),
        "non-hexadecimal number found in fromhex() arg at position 1"
    );
}

#[test]
fn next_nonce_past_safe_json_boundary_changes_only_the_vm_size() {
    // Committed nonces can reach the limit even though the simulator
    // refuses a request containing an untagged larger number.
    let input = decode(br#"{"sender":"s","contract":"a","function":"f"}"#, false).unwrap();
    let next = 1 << 53;
    assert_eq!(
        input.sizes("local", 7, next, Envelope::Legacy).unwrap(),
        (303, 570)
    );
    assert_eq!(
        input
            .sizes("local", next - 1, 1000, Envelope::Legacy)
            .unwrap(),
        (288, 576)
    );
    assert_eq!(
        input.sizes("local", next, 1000, Envelope::Legacy).unwrap(),
        (306, 576)
    );
    assert_eq!(
        input
            .sizes("local", next, 1000, Envelope::Registered)
            .unwrap(),
        (7051, 14066)
    );
    assert_eq!(
        input.sizes("local", next, 1000, Envelope::Compact).unwrap(),
        (3526, 3526)
    );
}
