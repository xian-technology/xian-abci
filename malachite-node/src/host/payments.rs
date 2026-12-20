//! Local proposal preference only. Validation belongs to the application.
use bytes::Bytes;
use serde::Deserialize;
use std::collections::HashMap;

#[derive(Deserialize)]
struct Call {
    sender: String,
    nonce: u64,
    contract: String,
    function: String,
}

// Only inspect already admitted candidates. The node stays independent
// of the VM and never reconstructs or modifies the signed transaction.
fn hint(raw: &[u8]) -> Option<Call> {
    #[derive(Deserialize)]
    struct Envelope {
        payload: Call,
    }

    // The compact v1 payload follows the fixed account authorization frame.
    // Binary private payments and unfamiliar formats form ordering barriers.
    if let Some(frame) = raw.strip_prefix(b"XIAN\x01") {
        return serde_json::from_slice(frame.get(3401..)?).ok();
    }
    let decoded = hex::decode(raw).ok()?;
    Some(serde_json::from_slice::<Envelope>(&decoded).ok()?.payload)
}

// Keep only the original positions on the usual, already ordered path.
fn place(txs: &mut [Bytes], slots: Vec<(usize, u64)>) {
    if slots.is_sorted_by_key(|&(_, nonce)| nonce) {
        return;
    }
    let mut entries: Vec<_> = slots
        .iter()
        .map(|&(slot, nonce)| (nonce, std::mem::take(&mut txs[slot])))
        .collect();
    // Stable ties keep the first candidate for a duplicated nonce first.
    entries.sort_by_key(|entry| entry.0);
    for ((slot, _), (_, raw)) in slots.into_iter().zip(entries) {
        txs[slot] = raw;
    }
}

pub(super) fn order(txs: &mut [Bytes]) {
    let mut groups = HashMap::<String, Vec<(usize, u64)>>::new();
    for slot in 0..txs.len() {
        let Some(call) = hint(&txs[slot]) else {
            for group in std::mem::take(&mut groups).into_values() {
                place(txs, group);
            }
            continue;
        };
        if call.contract == "currency" && call.function == "transfer" {
            groups
                .entry(call.sender)
                .or_default()
                .push((slot, call.nonce));
        } else if let Some(group) = groups.remove(&call.sender) {
            // Never cross this sender's other calls, including key changes.
            place(txs, group);
        }
    }
    for group in groups.into_values() {
        place(txs, group);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn call(sender: &str, nonce: u64, contract: &str, function: &str, compact: bool) -> Bytes {
        let payload =
            json!({"sender":sender,"nonce":nonce,"contract":contract,"function":function});
        if compact {
            let mut raw = b"XIAN\x01".to_vec();
            raw.resize(3406, 0);
            raw.extend(payload.to_string().as_bytes());
            raw.into()
        } else {
            hex::encode(json!({"payload":payload}).to_string()).into()
        }
    }

    fn pay(sender: &str, nonce: u64, compact: bool) -> Bytes {
        call(sender, nonce, "currency", "transfer", compact)
    }

    #[test]
    fn reversed_payments_keep_sender_slots_and_first_duplicate() {
        for compact in [false, true] {
            let a = pay("A", 13, compact);
            let b = pay("B", 8, compact);
            let c = pay("A", 12, compact);
            let d = pay("B", 2, compact);
            let e = pay("A", 12, compact);
            let mut batch = [a.clone(), b.clone(), c.clone(), d.clone(), e.clone()];
            order(&mut batch);
            assert_eq!(batch[0].as_ptr(), c.as_ptr());
            assert_eq!(batch[2].as_ptr(), e.as_ptr());
            assert_eq!(batch, [c, d, e, b, a]);
            let once = batch.clone();
            order(&mut batch);
            assert_eq!(batch, once);
        }
    }

    #[test]
    fn unrelated_calls_stay_in_place_and_do_not_block_other_senders() {
        let other = call("B", 3, "other", "work", true);
        let mut batch = [pay("A", 13, true), other.clone(), pay("A", 12, true)];
        order(&mut batch);
        assert_eq!(batch, [pay("A", 12, true), other, pay("A", 13, true)]);
    }

    #[test]
    fn preserve_gaps_and_stop_at_other_calls_or_unknown_formats() {
        for boundary in [
            call("A", 14, "_accounts", "rotate", false),
            call("A", 14, "currency", "approve", true),
            call("A", 14, "other", "transfer", true),
            Bytes::from_static(b"XIAN\x01"),
            Bytes::from_static(b"ff"),
            Bytes::from_static(b"new-format"),
        ] {
            let mut batch = [
                pay("A", 13, false),
                boundary.clone(),
                pay("A", 12, false),
                pay("A", 8, false),
            ];
            order(&mut batch);
            assert_eq!(
                batch,
                [
                    pay("A", 13, false),
                    boundary,
                    pay("A", 8, false),
                    pay("A", 12, false)
                ]
            );
        }
    }
}
