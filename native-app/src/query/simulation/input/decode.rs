use super::{Value, parse_wire_json, wire_json};
use std::borrow::Cow;

const MAX_BYTES: usize = 131_072;
const SIZE_ERROR: &str = "simulation payload exceeds 131072 bytes";

pub(super) fn document(encoded: &[u8], hex_path: bool) -> Result<Value, String> {
    let raw = if hex_path {
        Cow::Owned(from_hex(encoded)?)
    } else {
        Cow::Borrowed(encoded)
    };
    if raw.len() > MAX_BYTES {
        return Err(SIZE_ERROR.into());
    }
    let document = parse_wire_json(&raw).map_err(|err| diagnosis(&raw, err.to_string()))?;
    wire_json(&document).map_err(|err| err.to_string())
}

fn from_hex(encoded: &[u8]) -> Result<Vec<u8>, String> {
    if encoded.len() > 2 * MAX_BYTES {
        return Err(SIZE_ERROR.into());
    }
    if let Some(i) = encoded.iter().position(|byte| !byte.is_ascii()) {
        return Err(bad_digit(i));
    }
    let mut pairs = Vec::with_capacity(encoded.len());
    for (i, &byte) in encoded.iter().enumerate() {
        if pairs.len().is_multiple_of(2) && (byte.is_ascii_whitespace() || byte == 11) {
            continue;
        }
        if !byte.is_ascii_hexdigit() {
            return Err(bad_digit(i));
        }
        pairs.push(byte);
    }
    hex::decode(pairs)
        .map_err(|_| "fromhex() arg must contain an even number of hexadecimal digits".into())
}

fn bad_digit(i: usize) -> String {
    format!("non-hexadecimal number found in fromhex() arg at position {i}")
}

// The V2 parser owns acceptance. For malformed JSON only, locate the
// offending token and report the character offsets used by json.loads.
fn diagnosis(raw: &[u8], error: String) -> String {
    if error.starts_with("V2 ") {
        return error;
    }
    let s = match std::str::from_utf8(raw) {
        Ok(text) => text.trim_start_matches('\u{feff}'),
        Err(err) => return invalid_utf8(raw, err),
    };
    let Err(err) = serde_json::from_str::<Value>(s) else {
        return error;
    };
    let at = position(s, &err);
    if s[at..].starts_with("NaN") || s[at..].starts_with("Infinity") {
        return "V2 fractional JSON numbers require __fixed__".into();
    }
    let (msg, pos) = syntax(s, at, &err.to_string());
    let prefix = &s[..pos];
    let row = prefix.matches('\n').count() + 1;
    let column = prefix.rsplit('\n').next().unwrap_or("").chars().count() + 1;
    format!(
        "{msg}: line {row} column {column} (char {})",
        prefix.chars().count()
    )
}

fn position(s: &str, err: &serde_json::Error) -> usize {
    let line = s
        .split_inclusive('\n')
        .take(err.line().saturating_sub(1))
        .map(str::len)
        .sum::<usize>();
    let at = if err.is_eof() {
        s.len()
    } else {
        line + err.column().saturating_sub(1)
    };
    s.floor_char_boundary(at.min(s.len()))
}

fn invalid_utf8(raw: &[u8], err: std::str::Utf8Error) -> String {
    let pos = err.valid_up_to();
    let reason = match err.error_len() {
        None => "unexpected end of data",
        Some(_) if (0xc2..=0xf4).contains(&raw[pos]) => "invalid continuation byte",
        Some(_) => "invalid start byte",
    };
    let count = err.error_len().unwrap_or(raw.len() - pos);
    let span = if count == 1 {
        format!("byte 0x{:02x} in position {pos}", raw[pos])
    } else {
        format!("bytes in position {pos}-{}", pos + count - 1)
    };
    format!("'utf-8' codec can't decode {span}: {reason}")
}

const KEY: &str = "Expecting property name enclosed in double quotes";
const COMMA: &str = "Expecting ',' delimiter";
const COLON: &str = "Expecting ':' delimiter";
const EXPECT: &str = "Expecting value";

fn syntax(s: &str, at: usize, err: &str) -> (&'static str, usize) {
    let before = &s[..at];
    match err.split(" at line ").next().unwrap_or("") {
        "expected ident" => (EXPECT, before.trim_end_matches(char::is_alphabetic).len()),
        "trailing characters" => ("Extra data", at),
        "trailing comma" => comma(before, s[at..].starts_with(']')),
        "key must be a string" => (KEY, at),
        "expected `:`" => (COLON, at),
        "invalid escape" => escape(before),
        "EOF while parsing a string" => (
            "Unterminated string starting at",
            before.rfind('"').unwrap_or(at),
        ),
        _ => token(before, err),
    }
}

fn comma(before: &str, array: bool) -> (&'static str, usize) {
    let msg = if array {
        "Illegal trailing comma before end of array"
    } else {
        "Illegal trailing comma before end of object"
    };
    (msg, before.rfind(',').unwrap_or(before.len()))
}

fn escape(before: &str) -> (&'static str, usize) {
    let start = before.rfind('\\').unwrap_or(before.len());
    if before[start..].starts_with(r"\u") {
        (r"Invalid \uXXXX escape", start + 1)
    } else {
        (r"Invalid \escape", start)
    }
}

fn token(before: &str, err: &str) -> (&'static str, usize) {
    let at = before.len();
    let prefix = before.trim_end();
    if err.starts_with("control character") {
        return ("Invalid control character at", at);
    }
    if err.starts_with("EOF while parsing an object") {
        return (object_end(prefix), at);
    }
    if err.starts_with("EOF while parsing a list") && !prefix.ends_with('[') {
        return (COMMA, at);
    }
    if err.starts_with("expected `,`") {
        return (COMMA, at);
    }
    if prefix.ends_with(',') && prefix.rfind(['[', '{']) == prefix.rfind('{') {
        return (KEY, at);
    }
    number(before)
}

fn object_end(before: &str) -> &'static str {
    if before.ends_with('{') {
        return KEY;
    }
    if let Some(without_end) = before.strip_suffix('"') {
        let start = without_end.rfind('"').unwrap_or(0);
        if !before[..start].trim_end().ends_with(':') {
            return COLON;
        }
    }
    COMMA
}

// An incomplete fraction or exponent leaves the integer prefix as a
// complete JSON token in Python. Its enclosing delimiter is then missing.
fn number(before: &str) -> (&'static str, usize) {
    let head = before.trim_end_matches(['.', 'e', 'E', '-', '+']);
    let stem = head.trim_end_matches(|c: char| c.is_ascii_digit());
    if stem.len() != head.len() {
        let msg = if stem.trim().is_empty() {
            "Extra data"
        } else {
            COMMA
        };
        return (msg, head.len());
    }
    let start = before
        .trim_end_matches(|c: char| c.is_ascii_alphabetic() || c == '-')
        .len();
    (EXPECT, start)
}
