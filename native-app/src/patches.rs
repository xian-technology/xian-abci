//! Governed patches run after validator selection and before protocol changes
//! and evidence retention.
mod inventory;
mod rules;
pub(crate) use inventory::{Inventory, wire_json};

use crate::system::{evidence, get, stage_value, write};
use anyhow::{Context, Result, bail, ensure};
use inventory::{Bundle, Plan};
use xian_vm_core::{
    VmValue as V,
    validator::{BlockMeta, StateView, is_truthy},
};

#[cfg(test)]
mod tests;

struct Execution<'a> {
    prefix: String,
    plan: &'a Plan,
    hash: String,
}

/// The hash under which the chain applied the patch `id`.
pub(crate) fn applied(view: &StateView, id: &str) -> Result<Option<String>> {
    let field = |name| get(view, &format!("governance.patches:{id}:{name}"));
    Ok(match (field("status")?, field("bundle_hash")?) {
        (V::String(status), V::String(hash)) if status == "applied" => Some(hash),
        _ => None,
    })
}

impl Inventory {
    /// Resolve every approval against one post-transaction snapshot, then
    /// apply in patch ID order. A later policy check sees earlier writes.
    /// On any error the caller discards the entire uncommitted block view.
    pub(crate) fn apply(&self, view: &StateView, height: i64, meta: &BlockMeta) -> Result<i64> {
        let mut plan = Vec::new();
        for id in scheduled(view, height)? {
            let prefix = format!("governance.patches:{id}:");
            if get(view, &format!("{prefix}status"))? != V::String("approved".into()) {
                continue;
            }
            let bundle = self
                .get(&id)
                .with_context(|| format!("missing approved patch {id}"))?;
            plan.push(
                resolve(view, height, meta, prefix, bundle)
                    .with_context(|| format!("invalid approval for {id}"))?,
            );
        }
        let mut required = 0;
        for execution in plan {
            required = required.max(execution.stage(view, height, meta)?);
        }
        Ok(required)
    }
}

pub(crate) fn scheduled(view: &StateView, height: impl std::fmt::Display) -> Result<Vec<String>> {
    // StateView merges LMDB and pending writes in key order. Collect IDs
    // before reading other keys so no nested LMDB read occurs in the scan.
    let prefix = format!("governance.scheduled_patches:{height}:");
    let mut ids = Vec::new();
    view.visit_prefix(&prefix, &mut |key, flag| {
        if is_truthy(&flag) {
            ids.push(key[prefix.len()..].to_owned());
        }
        true
    })
    .map_err(anyhow::Error::msg)?;
    Ok(ids)
}

fn resolve<'a>(
    view: &StateView,
    height: i64,
    meta: &BlockMeta,
    prefix: String,
    bundle: &'a Bundle,
) -> Result<Execution<'a>> {
    let field = |name| get(view, &format!("{prefix}{name}"));
    ensure!(
        bundle.governance_contract == "governance",
        "wrong governance contract"
    );
    if let Some(chain) = &bundle.chain_id {
        ensure!(
            meta.chain_id == V::String(chain.clone()),
            "wrong patch chain"
        );
    }
    ensure!(
        bundle.activation_height == u64::try_from(height)?,
        "wrong bundle height"
    );
    ensure!(
        field("activation_height")? == V::Int(height.into()),
        "wrong approval height"
    );
    ensure!(
        field("bundle_hash")? == V::String(bundle.bundle_hash.clone()),
        "bundle hash mismatch"
    );
    let V::Int(proposal) = field("proposal_id")? else {
        bail!("missing patch proposal ID")
    };
    // Only a patch for a committed height is recorded as applied.
    let plan = bundle.plan.as_ref().context("patch was applied before")?;
    let hash = bundle.execution_hash(plan, proposal.try_into()?, is_truthy(&field("emergency")?));
    Ok(Execution { prefix, plan, hash })
}

impl Execution<'_> {
    fn stage(self, view: &StateView, height: i64, meta: &BlockMeta) -> Result<i64> {
        let changes = &self.plan.changes;
        // A deployment after the vote can cause this, so it must not stop the chain.
        let stored = |key: &str| view.get(key).map_err(anyhow::Error::msg);
        if let Some(failure) = self.plan.import_failure(stored)? {
            let patch = self.prefix.trim_end_matches(':');
            eprintln!("ERROR state patch {patch} is rejected, not applied: {failure}");
            write(
                view,
                &format!("{}status", self.prefix),
                V::String("rejected".into()),
            )?;
            return Ok(0);
        }
        rules::check(view, changes)?;
        let mut required = 0;
        for (key, value) in changes {
            if key == evidence::PERIOD {
                required = evidence::required(value)?;
            }
            stage_value(view, key, value)?;
        }
        for (name, value) in [
            ("status", V::String("applied".into())),
            ("applied_block_height", V::Int(height.into())),
            ("applied_block_hash", meta.hash.clone()),
            ("applied_at_nanos", V::Int(meta.nanos.into())),
            ("execution_hash", V::String(self.hash)),
        ] {
            write(view, &format!("{}{name}", self.prefix), value)?;
        }
        Ok(required)
    }
}
