use super::*;
use xian_vm_core::lmdb_env::MAX_STORAGE_KEY_BYTES;

// Pinned with xian.utils.block.stage_genesis_state and BlockState.write_values.
// Storage keeps dictionary order even where the JSON value is otherwise equivalent.
#[test]
fn values_are_decoded_and_written_like_the_python_driver() {
    let rows = read(r#"{"genesis":[
        {"key":"currency.data","value":{"z":[true,null,"Δ👑"],"x":{"__time__":[2024,2,29]},"a":{"__fixed__":"0.1234"}}},
        {"key":"contract.total","value":{"__big_int__":"9007199254740992"}},
        {"key":"contract.bytes","value":{"__bytes__":"FF 33"}}
    ],"rewards":[{"key":"reward.time","value":{"__delta__":[0,86401]}}]}"#.as_bytes()).unwrap();
    let expected = [
        (
            "currency.data",
            r#"{"z":[true,null,"\u0394\ud83d\udc51"],"x":{"__time__":[2024,2,29,0,0,0,0]},"a":{"__fixed__":"0.1234"}}"#,
        ),
        ("contract.total", r#"{"__big_int__":"9007199254740992"}"#),
        ("contract.bytes", r#"{"__bytes__":"ff33"}"#),
        ("reward.time", r#"{"__delta__":[1,1]}"#),
    ];
    for (key, value) in expected {
        assert_eq!(
            rows.lookup(key).unwrap().as_deref(),
            Some(value.as_bytes()),
            "{key}"
        );
    }
}

#[test]
fn exported_nonce_suffix_is_verbatim_and_rewards_are_last() {
    let rows = read(
        br#"{
        "rewards":[{"key":"__n.a:","value":9},{"key":"con.a","value":null}],
        "nonces":[{"key":"a:","value":4},{"key":"b:","value":5}],
        "genesis":[{"key":"con.a","value":1},{"key":"__n.b:","value":3}]
    }"#,
    )
    .unwrap();
    assert_eq!(rows.items("").count(), 3);
    assert_eq!(
        rows.lookup("__n.a:").unwrap().as_deref(),
        Some(b"9".as_slice())
    );
    assert_eq!(
        rows.lookup("__n.b:").unwrap().as_deref(),
        Some(b"5".as_slice())
    );
    assert_eq!(rows.lookup("con.a"), Some(&None));
}

#[test]
fn invalid_rows_are_rejected_even_when_overwritten() {
    for input in [
        r#"{"genesis":[{"key":"a","value":-0},{"key":"a","value":1}]}"#,
        r#"{"genesis":[{"key":"a","value":1.1}]}"#,
        r#"{"genesis":[{"value":4}]}"#,
        r#"{"genesis":[{"key":"a"}]}"#,
        r#"{"rewards":[{"key":"a","value":{"__fixed__":"1.0"}}]}"#,
        r#"{"nonces":[{"key":"a:","value":{"__big_int__":"9007199254740992"}}]}"#,
    ] {
        assert!(read(input.as_bytes()).is_err(), "{input}");
    }
}

#[test]
fn nonce_key_size_counts_prefix_and_utf8_bytes() {
    let nonce =
        |key| serde_json::to_vec(&serde_json::json!({"nonces":[{"key":key,"value":1}]})).unwrap();
    let key = "a".repeat(MAX_STORAGE_KEY_BYTES - "__n.".len() - 1);
    read(&nonce(format!("{key}:"))).unwrap();
    assert!(read(&nonce(format!("{key}é"))).is_err());
}
