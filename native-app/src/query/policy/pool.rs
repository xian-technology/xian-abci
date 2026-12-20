//! Ledger pages read by public append index from one committed parent.
use super::{Context, V, dict, int, text};
use crate::matrict::{FLAG, ID, POOL, SUITE};

type Answer = Result<V, String>;

#[derive(Default)]
struct Ledger {
    pool_id: Option<V>,
    notes: u64,
    serials: u64,
}

fn ledger(ctx: &Context<'_>) -> Result<Ledger, String> {
    if ctx.get(FLAG)? != V::Bool(true) {
        return Ok(Ledger::default());
    }
    let notes = count(ctx, "note_count")?;
    if notes > 1 << 32 {
        return Err(String::new());
    }
    Ok(Ledger {
        pool_id: Some(ctx.get(ID)?),
        notes,
        serials: count(ctx, "serial_count")?,
    })
}

pub(super) fn query(ctx: &Context<'_>) -> Answer {
    let Ledger {
        pool_id,
        notes,
        serials,
    } = ledger(ctx)?;
    let enabled = pool_id.is_some();
    let checkpoint = &ctx.app.store.committed().checkpoint;
    let mut fields = vec![
        (text("chain_id"), text(&ctx.app.genesis.chain_id)),
        (text("pool_id"), pool_id.unwrap_or(V::None)),
        (text("suite"), text(SUITE)),
        (text("enabled"), V::Bool(enabled)),
        (text("height"), int(checkpoint.height)),
        (text("app_hash"), text(hex::encode(&checkpoint.app_hash))),
        (text("note_count"), int(notes)),
        (text("serial_count"), int(serials)),
    ];
    match ctx.key {
        "status" if ctx.parts.len() == 2 => (),
        "notes" => fields.extend(page(ctx, notes, 16, note)?),
        "serials" => fields.extend(page(ctx, serials, 128, serial)?),
        _ => return Err(String::new()),
    }
    Ok(V::Dict(fields))
}

fn count(ctx: &Context<'_>, name: &str) -> Result<u64, String> {
    let V::Int(n) = ctx.get(&format!("{POOL}.{name}"))? else {
        return Err(String::new());
    };
    u64::try_from(n).map_err(|_| String::new())
}

fn page(
    ctx: &Context<'_>,
    total: u64,
    default: u64,
    row: fn(&Context<'_>, u64) -> Answer,
) -> Result<[(V, V); 3], String> {
    if ctx.parts.len() != 2 + ctx.params.len()
        || ctx
            .params
            .keys()
            .any(|key| !matches!(*key, "start" | "limit"))
    {
        return Err(String::new());
    }
    let start = argument(ctx, "start", 0, 0..=total)?;
    let limit = argument(ctx, "limit", default, 1..=default * 2)?;
    let end = (start + limit).min(total);
    let rows = (start..end)
        .map(|i| row(ctx, i))
        .collect::<Result<_, _>>()?;
    Ok([
        (text("start"), int(start)),
        (text("next"), int(end)),
        (text(ctx.key), V::List(rows)),
    ])
}

// The pool only accepts canonical ASCII decimal indices, unlike /keys.
fn argument(
    ctx: &Context<'_>,
    name: &str,
    default: u64,
    range: std::ops::RangeInclusive<u64>,
) -> Result<u64, String> {
    let Some(raw) = ctx.params.get(name) else {
        return Ok(default);
    };
    raw.parse::<u64>()
        .ok()
        .filter(|n| raw.len() <= 11 && range.contains(n) && n.to_string() == *raw)
        .ok_or_else(String::new)
}

fn note(ctx: &Context<'_>, index: u64) -> Answer {
    let value = ctx.get(&format!("{POOL}.notes:{index}"))?;
    let V::Dict(delivery) = ctx.get(&format!("{POOL}.deliveries:{index}"))? else {
        return Err(String::new());
    };
    if !matches!(value, V::String(_)) {
        return Err(String::new());
    }
    let field = |name| {
        delivery
            .iter()
            .find(|(k, _)| matches!(k, V::String(s) if s == name))
            .map(|(_, v)| v.clone())
            .ok_or_else(String::new)
    };
    Ok(dict([
        ("index", int(index)),
        ("note", value),
        ("delivery", field("packet")?),
        ("output_index", field("output_index")?),
    ]))
}

fn serial(ctx: &Context<'_>, index: u64) -> Answer {
    let V::String(value) = ctx.get(&format!("{POOL}.serial_index:{index}"))? else {
        return Err(String::new());
    };
    if value.len() != 64
        || !value
            .bytes()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    {
        return Err(String::new());
    }
    Ok(text(value))
}
