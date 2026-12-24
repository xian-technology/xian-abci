//! Match the Python boundary's str(value), event_attribute_text and safe_repr.
//! An event stringifies decimals, times and bytes before formatting containers.
//! State changes and exception arguments retain their original types.

use anyhow::{Result, bail};
use xian_vm_core::VmValue;
use xian_vm_core::validator::{TxOutcome, bytes_repr, escape_character};

pub(crate) fn state(value: &VmValue) -> Result<String> {
    render(value, false, false)
}

pub(super) fn event(value: &VmValue) -> Result<String> {
    render(value, true, false)
}

pub(crate) fn failure(outcome: &TxOutcome) -> String {
    let repr = match (&outcome.result, &outcome.exception) {
        (VmValue::String(_), Some(exc)) if supported(&exc.name) => {
            let args = exc.args.iter().map(exception_arg).collect::<Vec<_>>();
            format!("{}({})", exc.name, args.join(", "))
        }
        (value, _) => exception_arg(value),
    };
    let text = match repr.split_once(" at 0x") {
        Some((prefix, _)) => format!("{prefix}>"),
        None => repr,
    };
    text.chars().take(1024).collect()
}

fn supported(name: &str) -> bool {
    matches!(
        name,
        "AssertionError"
            | "TypeError"
            | "ValueError"
            | "RuntimeError"
            | "Exception"
            | "KeyError"
            | "IndexError"
    )
}

// exception_to_py substitutes the VM's display string for arguments that
// cannot cross the language boundary (for example a range).
fn exception_arg(value: &VmValue) -> String {
    render(value, false, true).unwrap_or_else(|_| quoted(&value.to_string()))
}

pub(crate) fn quoted(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut repr = String::new();
    repr.push(quote);
    for ch in text.chars() {
        if super::printable::added_since_vm(ch) {
            repr.push(ch);
        } else {
            escape_character(&mut repr, ch, quote);
        }
    }
    repr.push(quote);
    repr
}

fn sequence(items: &[VmValue], event: bool) -> Result<String> {
    let parts: Result<Vec<_>> = items.iter().map(|item| render(item, event, true)).collect();
    Ok(parts?.join(", "))
}

fn render(value: &VmValue, event: bool, nested: bool) -> Result<String> {
    match value {
        VmValue::List(items) => Ok(format!("[{}]", sequence(items, event)?)),
        VmValue::Dict(entries) => {
            let mut fields = Vec::with_capacity(entries.len());
            for (key, value) in entries {
                fields.push(format!(
                    "{}: {}",
                    render(key, false, true)?,
                    render(value, event, true)?
                ));
            }
            Ok(format!("{{{}}}", fields.join(", ")))
        }
        VmValue::Tuple(items) => {
            let close = if items.len() == 1 { ",)" } else { ")" };
            Ok(format!("({}{}", sequence(items, false)?, close))
        }
        VmValue::Set(items) if !items.is_empty() => Ok(format!("{{{}}}", sequence(items, false)?)),
        VmValue::FrozenSet(items) if !items.is_empty() => {
            Ok(format!("frozenset({{{}}})", sequence(items, false)?))
        }
        _ => scalar(value, event, nested),
    }
}

fn scalar(value: &VmValue, event: bool, nested: bool) -> Result<String> {
    let text = match value {
        VmValue::String(s) => s.clone(),
        VmValue::ContractHandle(handle) => handle.module.clone(),
        VmValue::TypeMarker(name) => name.clone(),
        VmValue::Decimal(_) | VmValue::DateTime(_) if event => value.to_string(),
        VmValue::Bytes(bytes) if event => {
            String::from_utf8(bytes.clone()).unwrap_or_else(|_| bytes_repr(bytes))
        }
        _ => return atom(value),
    };
    Ok(if nested { quoted(&text) } else { text })
}

fn atom(value: &VmValue) -> Result<String> {
    match value {
        VmValue::Bytes(bytes) => Ok(bytes_repr(bytes)),
        VmValue::ByteArray(bytes) => {
            // CPython bytearray escapes apostrophes even with double quotes.
            let mut repr = bytes_repr(bytes);
            if repr.starts_with("b\"") {
                repr = repr.replace('\'', "\\'");
            }
            Ok(format!("bytearray({repr})"))
        }
        VmValue::None
        | VmValue::Bool(_)
        | VmValue::Int(_)
        | VmValue::Decimal(_)
        | VmValue::DateTime(_)
        | VmValue::TimeDelta(_)
        | VmValue::Set(_)
        | VmValue::FrozenSet(_) => Ok(value.to_string()),
        _ => bail!("unsupported VM value in receipt attribute"),
    }
}

#[cfg(test)]
mod tests {
    use sha2::{Digest, Sha256};

    #[test]
    fn repr_matches_python_314_for_every_unicode_scalar() {
        // Reference, computed with CPython 3.14 (Unicode 16.0).
        // hashlib.sha256("".join(repr(chr(i)) for i in range(0x110000)
        //     if not 0xd800 <= i <= 0xdfff).encode()).hexdigest()
        let mut digest = Sha256::new();
        for ch in (0..=0x10ffff).filter_map(char::from_u32) {
            digest.update(super::quoted(ch.encode_utf8(&mut [0; 4])));
        }
        assert_eq!(
            hex::encode(digest.finalize()),
            "ab2965c9f08f6cd6b1ee068dd448e44ccca27d6929011cc7b78aca63a7a0e7db"
        );
    }
}
