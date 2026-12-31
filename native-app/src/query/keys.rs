//! Exclusive disk-key pagination. The hexadecimal cursor also handles keys
//! whose suffix is ambiguous or contains path separators.
use super::{Context, V, dict, int, text};

/// Only two trailing options belong to the scan. Preserve every other slash.
pub(super) fn path_parts(mut prefix: &str) -> Vec<&str> {
    let mut parts = Vec::with_capacity(4);
    for _ in 0..2 {
        let Some((head, option)) = prefix.rsplit_once('/') else {
            break;
        };
        if !matches!(
            option.split_once('='),
            Some(("limit" | "after" | "after_hex", _))
        ) {
            break;
        }
        parts.push(option);
        prefix = head;
    }
    parts.extend([prefix, "keys"]);
    parts.reverse();
    parts
}

fn cursor(prefix: &str, after: &str) -> String {
    if after.starts_with(prefix) {
        return after.into();
    }
    let sep = if prefix.ends_with(':') { "" } else { ":" };
    format!("{prefix}{sep}{after}")
}

fn seek(ctx: &Context<'_>) -> Result<Option<String>, String> {
    let Some(encoded) = ctx.params.get("after_hex") else {
        return Ok(ctx
            .params
            .get("after")
            .filter(|s| !s.is_empty())
            .map(|s| cursor(ctx.key, s)));
    };
    if ctx.params.contains_key("after") {
        return Err("Use either after or after_hex for a key scan.".into());
    }
    let key = decode_cursor(encoded).ok_or("after_hex must encode a bounded UTF-8 storage key.")?;
    if !key.starts_with(ctx.key) {
        return Err("The after_hex key must match the scan prefix.".into());
    }
    Ok(Some(key))
}

fn decode_cursor(encoded: &str) -> Option<String> {
    if !(1..=2 * xian_vm_core::lmdb_env::MAX_STORAGE_KEY_BYTES).contains(&encoded.len()) {
        return None;
    }
    String::from_utf8(hex::decode(encoded).ok()?).ok()
}

fn suffix<'a>(prefix: &str, key: &'a str) -> &'a str {
    let rest = &key[prefix.len()..];
    if prefix.ends_with(':') {
        rest
    } else {
        rest.strip_prefix(':').unwrap_or(rest)
    }
}

pub(super) fn query(ctx: &Context<'_>) -> Result<V, String> {
    let prefix = ctx.key;
    if prefix.is_empty() {
        return Err("A key scan requires a prefix.".into());
    }
    let limit = ctx.bounded("limit", 100, 1, 200);
    let after = seek(ctx)?;
    let start = after.as_deref().unwrap_or(prefix);
    let mut keys = Vec::new();
    ctx.scan(start, |key, _| {
        if !key.starts_with(prefix) {
            return false;
        }
        if Some(key) != after.as_deref() {
            keys.push(key.to_owned());
        }
        keys.len() <= limit
    })?;
    let more = keys.len() > limit;
    keys.truncate(limit);
    let (next, encoded) = if let Some(last) = keys.last().filter(|_| more) {
        let short = suffix(prefix, last);
        let token = if short.is_empty() || cursor(prefix, short) != *last {
            last
        } else {
            short
        };
        (text(token), text(hex::encode(last)))
    } else {
        (V::None, V::None)
    };
    let items = keys.iter().map(|key| text(suffix(prefix, key))).collect();
    Ok(dict([
        ("prefix", text(prefix)),
        ("items", V::List(items)),
        ("limit", int(limit as i64)),
        (
            "after",
            ctx.params
                .get("after")
                .filter(|s| !s.is_empty())
                .map_or(V::None, |s| text(*s)),
        ),
        ("next_after", next),
        ("next_after_hex", encoded),
        ("has_more", V::Bool(more)),
    ]))
}
