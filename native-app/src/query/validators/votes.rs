//! Bound work by IDs examined, even across a sparse proposal archive.
use super::{Answer, Context, V, cursor, dict, field, int, integer, text};
use xian_vm_core::validator::is_truthy;

const MAX_SCAN: usize = 1000;

fn total(ctx: &Context<'_>) -> Result<i128, String> {
    match ctx.get("validators.total_votes")? {
        V::Int(n) => n.try_into().map_err(|_| String::new()),
        missing if !is_truthy(&missing) => Ok(0),
        _ => Err(String::new()),
    }
}

fn vote(ctx: &Context<'_>, id: i128) -> Answer {
    let V::Dict(mut fields) = ctx.get(&format!("validators.votes:{id}"))? else {
        return Ok(V::None);
    };
    fields.retain(|(k, _)| !matches!(k, V::String(s) if s == "proposal_id"));
    fields.push((text("proposal_id"), int(id)));
    Ok(V::Dict(fields))
}

fn pending(record: &V) -> bool {
    matches!(field(record, "status"), V::String(s) if s == "pending")
        && !matches!(field(record, "finalized"), V::Bool(true))
}

fn scan(ctx: &Context<'_>, mut id: i128, limit: usize) -> Result<(Vec<V>, V), String> {
    let mut items = Vec::new();
    for _ in 0..MAX_SCAN {
        if id <= 0 || items.len() == limit {
            break;
        }
        let record = vote(ctx, id)?;
        if pending(&record) {
            items.push(record);
        }
        id -= 1;
    }
    let next = if id > 0 { int(id) } else { V::None };
    Ok((items, next))
}

pub(super) fn legacy(ctx: &Context<'_>) -> Answer {
    let count = total(ctx)?;
    if count > MAX_SCAN as i128 {
        return Err(
            "Proposal archive exceeds one bounded lookup; use /validators_open_votes_page.".into(),
        );
    }
    let (limit, offset) = ctx.pagination();
    let (items, _) = scan(ctx, count, MAX_SCAN)?;
    Ok(V::List(
        items.into_iter().skip(offset).take(limit).collect(),
    ))
}

pub(super) fn page(ctx: &Context<'_>) -> Answer {
    let cursor = cursor(ctx, "Proposal")?;
    let count = total(ctx)?;
    let start = cursor.unwrap_or(count);
    if start > count {
        return Err("Proposal cursor is beyond the current archive.".into());
    }
    let limit = ctx.bounded("limit", 25, 1, 100);
    let (items, next) = scan(ctx, start, limit)?;
    Ok(dict([
        ("items", V::List(items)),
        ("next_cursor", next),
        ("limit", int(limit as i128)),
    ]))
}

pub(super) fn proposal(ctx: &Context<'_>) -> Answer {
    vote(ctx, integer(ctx.key).ok_or_else(String::new)?)
}

fn voters(record: &V) -> &[V] {
    for name in ["member_snapshot", "voters"] {
        if let V::List(snapshot) = field(record, name) {
            return snapshot;
        }
    }
    &[]
}

pub(super) fn ballots(ctx: &Context<'_>) -> Answer {
    let id = integer(ctx.key).ok_or_else(String::new)?;
    let record = vote(ctx, id)?;
    let mut rows = Vec::new();
    for voter in voters(&record) {
        let V::String(name) = voter else { continue };
        let choice = ctx.get(&format!("validators.vote_records:{id}:{name}"))?;
        let weight = ctx.get(&format!("validators.vote_weights:{id}:{name}"))?;
        rows.push(dict([
            ("proposal_id", int(id)),
            ("voter", text(name)),
            ("vote", choice),
            ("weight", if is_truthy(&weight) { weight } else { int(0) }),
        ]));
    }
    Ok(V::List(rows))
}
