use super::MAX_STORAGE_KEY_BYTES;

// Percent escapes apply only to this cursor, not to the full ABCI path.
// Preserve literal '+' and incomplete escapes, as urllib.parse.unquote does.
pub(super) fn parse(raw: &str) -> Result<String, String> {
    // unquote decodes each ASCII run independently, so character offsets
    // for malformed escapes are relative to the run, not the entire path.
    let mut name = String::new();
    let mut start = 0;
    for (pos, ch) in raw.char_indices().filter(|(_, c)| !c.is_ascii()) {
        name.push_str(&unescape(&raw[start..pos])?);
        name.push(ch);
        start = pos + ch.len_utf8();
    }
    name.push_str(&unescape(&raw[start..])?);
    if name.len() > MAX_STORAGE_KEY_BYTES || name.contains(['.', '/', '\0']) {
        return Err(
            "Contract cursor must be a bounded namespace without dot, slash or NUL.".into(),
        );
    }
    Ok(name)
}

fn unescape(raw: &str) -> Result<String, String> {
    let mut bytes = raw.as_bytes();
    let mut decoded = Vec::with_capacity(bytes.len());
    while let Some((&first, rest)) = bytes.split_first() {
        if let [b'%', a, b, tail @ ..] = bytes
            && let (Some(high), Some(low)) = (digit(*a), digit(*b))
        {
            decoded.push(high * 16 + low);
            bytes = tail;
        } else {
            decoded.push(first);
            bytes = rest;
        }
    }
    String::from_utf8(decoded).map_err(invalid_utf8)
}

fn digit(byte: u8) -> Option<u8> {
    (byte as char).to_digit(16).map(|d| d as u8)
}

fn invalid_utf8(error: std::string::FromUtf8Error) -> String {
    let e = error.utf8_error();
    let start = e.valid_up_to();
    let byte = error.as_bytes()[start];
    let length = e.error_len().unwrap_or(error.as_bytes().len() - start);
    let reason = match e.error_len() {
        None => "unexpected end of data",
        Some(_) if (0xc2..=0xf4).contains(&byte) => "invalid continuation byte",
        Some(_) => "invalid start byte",
    };
    let detail = if length == 1 {
        format!("byte 0x{byte:02x} in position {start}")
    } else {
        format!("bytes in position {start}-{}", start + length - 1)
    };
    format!("'utf-8' codec can't decode {detail}: {reason}")
}
