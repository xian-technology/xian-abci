//! Paid results on the private Malachite wire. The VM owns receipt JSON.
//! The application adds a block-specific hash, failure text and event attributes.

use crate::wire::{Event, EventAttribute, ExecTxResult};
use anyhow::{Error, Result};
use serde_json::Value;
use sha3::{Digest, Sha3_256};
use xian_vm_core::validator::{
    BlockMeta, StateView, TxOutcome, encode_receipt, encode_stored_value, write_json,
};
use xian_vm_core::{VmEvent, VmValue};

mod printable;
pub(crate) mod text;

// Python's json.dumps({"error": message}) includes one space after the
// colon and escapes non-ASCII text. These bytes are part of the decision.
pub(crate) fn refused(message: &str) -> ExecTxResult {
    let mut data = String::from(r#"{"error": "#);
    write_json(&mut data, &Value::String(message.into()));
    data.push('}');
    ExecTxResult {
        code: 1,
        data: data.into_bytes().into(),
        ..Default::default()
    }
}

pub(crate) fn paid(
    document: &Value,
    meta: &BlockMeta,
    outcome: &TxOutcome,
) -> Result<ExecTxResult> {
    let code = u32::try_from(outcome.status)?;
    let hash = tx_hash(document, meta)?;
    let (events, failure) = if code == 0 {
        (events(outcome)?, None)
    } else {
        (vec![], Some(text::failure(outcome)))
    };
    Ok(ExecTxResult {
        code,
        data: encode_receipt(&hash, outcome, failure.as_deref())
            .map_err(|error| Error::msg(error.to_string()))?
            .into(),
        events,
        ..Default::default()
    })
}

/// The block's receipt for what the chain itself changed, if anything.
pub(crate) fn system(view: &StateView) -> Result<Vec<Event>> {
    let receipt = view.take_chain_receipt().map_err(Error::msg)?;
    Ok(receipt
        .map(|receipt| Event {
            r#type: "SystemReceipt".into(),
            attributes: vec![attribute("data", receipt, false)],
        })
        .into_iter()
        .collect())
}

// tx_hash_from_tx hashes sorted ASCII JSON with b_meta. The admitted document
// already uses V2 number tags. Encode the new fields through the same codec,
// including the __big_int__ wrapper for present-day nanosecond timestamps.
fn tx_hash(document: &Value, meta: &BlockMeta) -> Result<String> {
    let block = VmValue::Dict(vec![
        (VmValue::String("chain_id".into()), meta.chain_id.clone()),
        (VmValue::String("hash".into()), meta.hash.clone()),
        (VmValue::String("height".into()), meta.height.clone()),
        (
            VmValue::String("nanos".into()),
            VmValue::Int(meta.nanos.into()),
        ),
    ]);
    let mut tx = document.clone();
    tx["b_meta"] = serde_json::from_slice(
        &encode_stored_value(&block).map_err(|error| Error::msg(error.to_string()))?,
    )?;
    tx.sort_all_objects();
    let mut encoded = String::new();
    write_json(&mut encoded, &tx);
    Ok(hex::encode(Sha3_256::digest(encoded.as_bytes())))
}

fn attribute(key: &str, value: String, index: bool) -> EventAttribute {
    EventAttribute {
        key: key.into(),
        value,
        index,
    }
}

fn events(outcome: &TxOutcome) -> Result<Vec<Event>> {
    let mut events = Vec::new();
    if !outcome.writes.is_empty() {
        let mut attributes = Vec::with_capacity(outcome.writes.len());
        for (key, value) in &outcome.writes {
            let translated = key.replace('.', "_").replace(':', "__");
            attributes.push(attribute(&translated, text::state(value)?, false));
        }
        events.push(Event {
            r#type: "StateChange".into(),
            attributes,
        });
    }
    for event in &outcome.events {
        events.push(contract_event(event)?);
    }
    Ok(events)
}

fn contract_event(event: &VmEvent) -> Result<Event> {
    let mut attributes = vec![
        attribute("contract", event.contract.clone(), true),
        attribute("signer", text::state(&event.signer)?, true),
        attribute("caller", text::state(&event.caller)?, true),
    ];
    for (fields, indexed) in [(&event.data_indexed, true), (&event.data, false)] {
        for (key, value) in fields {
            attributes.push(attribute(key, text::event(value)?, indexed));
        }
    }
    Ok(Event {
        r#type: event.event.clone(),
        attributes,
    })
}

#[cfg(test)]
mod tests;
