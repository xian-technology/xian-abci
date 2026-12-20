//! Committed evidence and retention limits, patch inventory and pool ledger pages.

use super::{Context, V, dict, int, text};
use crate::system::evidence;

mod inventory;
mod pool;

pub(super) fn query(ctx: &Context<'_>) -> Result<V, String> {
    match ctx.route {
        "evidence_policy" | "retention_policy" => limits(ctx),
        "state_patch_bundles" => inventory::local(ctx),
        "scheduled_state_patches" => inventory::scheduled(ctx),
        "matrict" => pool::query(ctx),
        _ => Err(String::new()),
    }
}

fn checkpoint(ctx: &Context<'_>, retention: bool) -> Result<(i64, i64), String> {
    if ctx.parts.len() != 1 {
        return Err(format!("{} does not accept path arguments", ctx.route));
    }
    if !ctx.app.store.initialized() {
        return Err("evidence policy requires a valid committed block marker".into());
    }
    let marker = ctx.app.store.committed();
    if retention && marker.block_id.is_empty() {
        return Err("evidence policy committed consensus block ID must be lowercase 64-hex".into());
    }
    let height = i64::try_from(marker.checkpoint.height).map_err(|_| String::new())?;
    if height == 0 {
        return Err(format!(
            "evidence policy committed height must be an integer in [1, {}]",
            i64::MAX
        ));
    }
    let nanos = i64::try_from(marker.nanos).map_err(|_| String::new())?;
    Ok((height, nanos))
}

fn limits(ctx: &Context<'_>) -> Result<V, String> {
    let retention = ctx.route == "retention_policy";
    let marker = ctx.app.store.committed();
    let (height, nanos) = checkpoint(ctx, retention)?;
    let (blocks, duration, bytes) =
        evidence::committed_limits(&ctx.view, height, nanos).map_err(|e| e.to_string())?;
    let mut fields = vec![
        (text("schema_version"), int(1)),
        (text("height"), text(height.to_string())),
        (
            text("app_hash"),
            text(hex::encode(&marker.checkpoint.app_hash)),
        ),
        (text("last_block_nanos"), text(nanos.to_string())),
        (
            text("evidence"),
            dict([
                ("max_age_num_blocks", text(blocks.to_string())),
                ("max_age_duration", text(duration.to_string())),
                ("max_bytes", text(bytes.to_string())),
            ]),
        ),
    ];
    if retention {
        fields.push((text("block_hash"), text(hex::encode(&marker.block_id))));
        fields.push((text("indexed_height"), V::None));
    }
    Ok(V::Dict(fields))
}

#[cfg(test)]
mod pool_tests;
