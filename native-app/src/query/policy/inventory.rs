use super::super::integer;
use super::{Context, V, dict, int, text};
use crate::patches;
use std::path::Path;
use xian_vm_core::validator::is_truthy;

fn path(value: &Path) -> Result<V, String> {
    value.to_str().map(text).ok_or_else(String::new)
}

pub(super) fn local(ctx: &Context<'_>) -> Result<V, String> {
    let mut entries = Vec::new();
    for (id, bundle) in ctx.app.patches.entries() {
        entries.push(dict([
            ("patch_id", text(id)),
            ("activation_height", int(bundle.activation_height)),
            ("governance_contract", text(&bundle.governance_contract)),
            ("bundle_hash", text(&bundle.bundle_hash)),
            ("summary", bundle.summary.clone()),
            ("uri", bundle.uri.clone()),
            ("chain_id", bundle.chain_id.as_ref().map_or(V::None, text)),
            ("change_count", int(bundle.authored_count as i128)),
            ("file_path", path(&bundle.file_path)?),
        ]));
    }
    Ok(V::List(entries))
}

pub(super) fn scheduled(ctx: &Context<'_>) -> Result<V, String> {
    let height = integer(ctx.key).ok_or_else(String::new)?;
    let ids = patches::scheduled(&ctx.view, height).map_err(|_| String::new())?;
    let mut entries = Vec::new();
    for id in ids {
        let status = ctx.get(&format!("governance.patches:{id}:status"))?;
        if matches!(&status, V::String(s) if s == "approved" || s == "applied") {
            entries.push(record(ctx, &id, height, status)?);
        }
    }
    Ok(V::List(entries))
}

fn metadata(value: V) -> V {
    if is_truthy(&value) { value } else { text("") }
}

// Listing includes applied records and reports missing files. Activation
// instead requires a matching local bundle for every approved patch.
fn record(ctx: &Context<'_>, id: &str, height: i128, status: V) -> Result<V, String> {
    let field = |name| ctx.get(&format!("governance.patches:{id}:{name}"));
    let (proposal, hash) = identity(
        field("proposal_id")?,
        field("bundle_hash")?,
        field("activation_height")?,
        height,
    )?;
    let local = ctx.app.patches.get(id);
    Ok(dict([
        ("patch_id", text(id)),
        ("proposal_id", proposal),
        ("bundle_hash", hash),
        ("activation_height", int(height)),
        ("governance_contract", text("governance")),
        ("summary", metadata(field("summary")?)),
        ("uri", metadata(field("uri")?)),
        ("emergency", V::Bool(is_truthy(&field("emergency")?))),
        ("status", status),
        ("local_bundle_available", V::Bool(local.is_some())),
        (
            "local_file_path",
            local.map_or(Ok(V::None), |bundle| path(&bundle.file_path))?,
        ),
    ]))
}

fn identity(proposal: V, hash: V, activation: V, height: i128) -> Result<(V, V), String> {
    if !matches!(proposal, V::Int(_) | V::Bool(_))
        || !matches!(&hash, V::String(s) if !s.is_empty())
        || activation != int(height)
    {
        return Err(String::new());
    }
    Ok((proposal, hash))
}
