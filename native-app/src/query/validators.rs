//! Validator dashboard queries. Use the actual validator contract for live
//! views and the committed archive for proposal and ballot history.
mod votes;

use super::{Context, V, dict, int, integer, text};
use crate::admission::policy::EXECUTION;
use sha3::{Digest, Sha3_256};
use xian_vm_core::validator::{BlockPolicy, QueryCall};

type Answer = Result<V, String>;

pub(super) fn query(ctx: &Context<'_>) -> Answer {
    match ctx.route {
        "validators_pending_unbonds" => legacy_unbonds(ctx),
        "validators_pending_unbonds_page" => unbond_page(
            ctx,
            cursor(ctx, "Pending-unbond")?,
            ctx.bounded("limit", 100, 1, 100),
        ),
        "validators_open_votes" => votes::legacy(ctx),
        "validators_open_votes_page" => votes::page(ctx),
        "validators_vote" => votes::proposal(ctx),
        "validators_vote_records" => votes::ballots(ctx),
        _ => dashboard(ctx),
    }
}

fn dashboard(ctx: &Context<'_>) -> Answer {
    match ctx.route {
        "validators_policy" => view(ctx, "get_policy_config", vec![]),
        "validators_active" => view(ctx, "get_active_validators", vec![]),
        "validators_candidates" => view(ctx, "get_pending_candidates", vec![]),
        "validators_validator" => view(
            ctx,
            "get_validator",
            vec![("account".into(), text(ctx.key))],
        ),
        _ => Err(String::new()),
    }
}

fn field<'a>(value: &'a V, name: &str) -> &'a V {
    let V::Dict(entries) = value else {
        return &V::None;
    };
    entries
        .iter()
        .find_map(|(k, v)| matches!(k, V::String(s) if s == name).then_some(v))
        .unwrap_or(&V::None)
}

fn cursor(ctx: &Context<'_>, kind: &str) -> Result<Option<i128>, String> {
    let Some(raw) = ctx.params.get("cursor") else {
        return Ok(None);
    };
    integer(raw)
        .filter(|n| *n > 0)
        .map(Some)
        .ok_or_else(|| format!("{kind} cursor must be a positive integer."))
}

fn legacy_unbonds(ctx: &Context<'_>) -> Answer {
    let page = unbond_page(ctx, None, 100)?;
    if !matches!(field(&page, "next_cursor"), V::None) {
        return Err(
            "More than 100 pending unbonds; use /validators_pending_unbonds_page with its cursor."
                .into(),
        );
    }
    Ok(field(&page, "unbonds").clone())
}

fn unbond_page(ctx: &Context<'_>, cursor: Option<i128>, limit: usize) -> Answer {
    let kwargs = vec![
        ("owner".into(), text(ctx.key)),
        ("cursor".into(), cursor.map_or(V::None, int)),
        ("limit".into(), int(limit as i128)),
    ];
    match view(ctx, "get_pending_unbond_page", kwargs)? {
        page @ V::Dict(_) => Ok(page),
        _ => Err("Unable to read pending unbonds; check the owner and cursor.".into()),
    }
}

fn deployed(ctx: &Context<'_>) -> Result<bool, String> {
    Ok(ctx.view.contains("validators.__xian_ir_v1__")?
        || ctx.view.contains("validators.__source__")?)
}

fn view(ctx: &Context<'_>, function: &str, kwargs: Vec<(String, V)>) -> Answer {
    if !deployed(ctx).map_err(|_| String::new())? {
        return Ok(V::None);
    }
    let sender = if ctx.key.is_empty() {
        "__query__"
    } else {
        ctx.key
    };
    let meta = ctx.meta("query");
    let input = format!("query:{}:{}:{}", ctx.route, ctx.key, meta.nanos);
    let call = QueryCall {
        sender: sender.into(),
        contract: "validators".into(),
        function: function.into(),
        kwargs,
        input_hash: hex::encode(Sha3_256::digest(input)),
    };
    let policy = BlockPolicy {
        meter_execution: false,
        charge_fees: false,
        distribute_fee_rewards: false,
        protected_keys: vec![EXECUTION.into()],
        rules: &ctx.next_protocol()?.rules,
    };
    let run = call
        .execute(&ctx.view, &meta, policy, None)
        .map_err(|_| String::new())?;
    match (run.unprepared, run.status) {
        (true, _) => Err(String::new()),
        (_, 0) => Ok(run.result),
        _ => Ok(V::None),
    }
}
