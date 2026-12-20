//! Committed contract metadata. Prefer the actual stored IR over source.
//! A page seeks past whole namespaces, so an individual map cannot fill it.

mod archive;
mod metadata;

use super::{Context, V, dict, int, text};

pub(super) fn query(ctx: &Context<'_>) -> Result<V, String> {
    match ctx.route {
        "contracts" => archive::listing(ctx),
        "contracts_page" => archive::page(ctx),
        "contract_source" => ctx.get(&format!("{}.__source__", ctx.key)),
        "contract_ir" => ctx.get(&format!("{}.__xian_ir_v1__", ctx.key)),
        "contract_info" => info(ctx),
        "contract_methods" | "contract_vars" => metadata::describe(ctx),
        _ => Err(String::new()),
    }
}

fn info(ctx: &Context<'_>) -> Result<V, String> {
    let get = |field: &str| ctx.get(&format!("{}.__{field}__", ctx.key));
    let owner = match get("owner")? {
        V::String(s) if s.is_empty() => V::None,
        other => other,
    };
    Ok(dict([
        ("name", text(ctx.key)),
        ("owner", owner),
        ("developer", get("developer")?),
        ("deployer", get("deployer")?),
        ("initiator", get("initiator")?),
        (
            "submitted_at",
            submitted(ctx, ctx.key)?.map_or(V::None, text),
        ),
        ("has_source", V::Bool(!matches!(get("source")?, V::None))),
    ]))
}

fn submitted(ctx: &Context<'_>, name: &str) -> Result<Option<String>, String> {
    let V::DateTime(t) = ctx.get(&format!("{name}.__submitted__"))? else {
        return Ok(None);
    };
    Ok(Some(format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}Z",
        t.year(),
        t.month(),
        t.day(),
        t.hour(),
        t.minute(),
        t.second()
    )))
}
