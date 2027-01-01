//! Unsigned simulation inputs. The payload hash excludes the nonce, but the
//! fee estimate must size the exact envelope the caller would sign.
mod decode;
#[cfg(test)]
mod tests;

use crate::patches::wire_json;
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sha3::{Digest, Sha3_256};
use xian_fastpath_core::{ACCOUNT_TX_FORMAT, canonical_json, compact_account as compact};
use xian_vm_core::{
    VmValue as V,
    validator::{ascii_json_size, call_kwargs, decode_stored_value, parse_wire_json, write_json},
};

const NAMED_ARGUMENTS: &str = "simulation payload kwargs must be a JSON object";

#[derive(Clone, Copy)]
pub enum Envelope {
    Legacy,
    Registered,
    Compact,
}

pub(crate) struct Input {
    pub payload: V,
    pub sender: String,
    pub contract: String,
    pub function: String,
    pub kwargs: Vec<(String, V)>,
    pub nonce: Option<u64>,
    pub hash: String,
}

pub fn decode(encoded: &[u8], hex_path: bool) -> Result<Input, String> {
    let source = decode::document(encoded, hex_path)?;
    normalize(normalized_source(&source)?)
}

fn normalize(raw: &Value) -> Result<Input, String> {
    let sender = field(raw, "sender")?;
    let contract = field(raw, "contract")?;
    let function = field(raw, "function")?;
    let nonce = nonce(raw)?;
    let mut call =
        json!({"sender":sender,"contract":contract,"function":function,"kwargs":raw["kwargs"]});
    if call["kwargs"].is_null() {
        call["kwargs"] = json!({});
    }
    call.sort_all_objects();
    let hash = payload_hash(&call);
    // Invalid wrapper tags make the entire ABCI response unencodable,
    // including the payload that a simulation failure would echo. A valid
    // one spells a single value instead of named arguments.
    let kwargs = call_kwargs(&call["kwargs"]).ok_or_else(|| {
        let single = canonical(&call["kwargs"])
            .is_ok_and(|kwargs| decode_stored_value(kwargs.as_bytes()).is_ok());
        if single {
            NAMED_ARGUMENTS.to_owned()
        } else {
            String::new()
        }
    })?;
    let payload = echoed(call, nonce)?;
    Ok(Input {
        payload,
        sender,
        contract,
        function,
        kwargs,
        nonce,
        hash,
    })
}

fn normalized_source(source: &Value) -> Result<&Value, String> {
    if !source.is_object() {
        return Err("simulation payload must be a JSON object".into());
    }
    let raw = source.get("payload").unwrap_or(source);
    if !raw.is_object() {
        return Err("simulation payload must resolve to a JSON object".into());
    }
    if !matches!(raw["kwargs"], Value::Null | Value::Object(_)) {
        return Err(NAMED_ARGUMENTS.into());
    }
    Ok(raw)
}

fn payload_hash(call: &Value) -> String {
    let mut ascii = String::new();
    write_json(&mut ascii, call);
    hex::encode(Sha3_256::digest(ascii.as_bytes()))
}

fn echoed(mut call: Value, nonce: Option<u64>) -> Result<V, String> {
    if let Some(number) = nonce {
        call["nonce"] = number.into();
    }
    parse_wire_json(canonical(&call)?.as_bytes()).map_err(|_| String::new())
}

fn field(payload: &Value, name: &str) -> Result<String, String> {
    payload[name]
        .as_str()
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .ok_or_else(|| format!("simulation payload missing {name}"))
}

fn nonce(payload: &Value) -> Result<Option<u64>, String> {
    match &payload["nonce"] {
        Value::Null => Ok(None),
        number => number
            .as_u64()
            .map(Some)
            .ok_or_else(|| "simulation payload nonce must be a non-negative integer".into()),
    }
}

fn canonical(value: &Value) -> Result<String, String> {
    canonical_json(value).map_err(|err| err.to_string())
}

impl Input {
    pub fn sizes(
        &self,
        chain_id: &str,
        nonce: u64,
        supplied: u64,
        envelope: Envelope,
    ) -> Result<(usize, usize), String> {
        let mut call = wire_json(&self.payload).map_err(|err| err.to_string())?;
        call["chain_id"] = chain_id.into();
        call["nonce"] = nonce.into();
        call["chi_supplied"] = supplied.into();
        let metadata = match envelope {
            Envelope::Compact => return self.compact_size(&call),
            Envelope::Legacy => json!({"signature":"0".repeat(128)}),
            Envelope::Registered => json!({
                "tx_format": ACCOUNT_TX_FORMAT,
                "auth":{"scheme":"ed25519_ml_dsa_65_v1", "signature":"0".repeat(2*compact::FRAME_BYTES)}
            }),
        };
        let document = canonical(&json!({"metadata":metadata,"payload":call}))?;
        let charged = ascii_json_size(&document) + tag_size(nonce) + tag_size(supplied);
        Ok((charged, 2 * document.len()))
    }

    fn compact_size(&self, call: &Value) -> Result<(usize, usize), String> {
        let mut body = canonical(call)?.len();
        if body > compact::MAX_PAYLOAD_BYTES {
            return Err("invalid hybrid payload size/type".into());
        }
        if let Some((magic, size)) = compact::pool_record(&self.contract, &self.function) {
            // The compact encoding replaces the canonical Base64 text with
            // an empty string and sends the decoded record before the JSON.
            body = body - payment_text_size(&self.kwargs, magic, size)? + size;
        }
        let size = compact::TAG.len() + compact::FRAME_BYTES + body;
        Ok((size, size))
    }
}

// encode_wire wraps large integers in the VM document only. All other
// numbers in the original payload were already checked by parse_wire_json.
fn tag_size(value: u64) -> usize {
    if value >= 1 << 53 {
        r#"{"__big_int__":""}"#.len()
    } else {
        0
    }
}

fn payment_text_size(kwargs: &[(String, V)], magic: &[u8], size: usize) -> Result<usize, String> {
    let [(name, value)] = kwargs else {
        return Err("unexpected or missing fields".into());
    };
    if name != "record" {
        return Err("unexpected or missing fields".into());
    }
    let invalid = "invalid private payment record";
    let V::String(text) = value else {
        return Err(invalid.into());
    };
    let raw = STANDARD.decode(text).map_err(|e| match e {
        base64::DecodeError::InvalidByte(..) => "Only base64 data is allowed",
        base64::DecodeError::InvalidLastSymbol(..) => "noncanonical private payment",
        _ => "Incorrect padding",
    })?;
    if raw.len() != size || !raw.starts_with(magic) {
        return Err(invalid.into());
    }
    Ok(text.len())
}
