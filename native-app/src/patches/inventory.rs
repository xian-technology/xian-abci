//! Resolve local bundles once at startup. Governance approves the authored
//! changes. Execution commits the normalized source and generated IR as well.
use std::{
    collections::BTreeMap,
    fs,
    path::{Path, PathBuf},
};

use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use xian_compiler_core::{
    CompileOptions, XIAN_VM_V2_PROFILE, compile_contract_artifact, compiler_error_message,
};
use xian_vm_core::{
    VmValue, XIAN_VM_MAX_TRANSACTION_CHI, import_failure, load_failure, parse_module_ir,
    validator::{decode_stored_value, parse_wire_json},
};

use super::rules;
use crate::system::validate_checkpoint_markers;
use wire::Object;
pub(crate) use wire::json as wire_json;
mod wire;

const VERSION: u64 = 1;

#[derive(Default)]
pub(crate) struct Inventory {
    bundles: BTreeMap<String, Bundle>,
}

pub(crate) struct Bundle {
    id: String,
    pub activation_height: u64,
    pub chain_id: Option<String>,
    pub governance_contract: String,
    pub bundle_hash: String,
    pub summary: VmValue,
    pub uri: VmValue,
    pub file_path: PathBuf,
    pub authored_count: usize,
    /// None for a file the chain records as applied: it is identified by its
    /// hash and neither judged nor compiled again.
    pub plan: Option<Plan>,
}

/// What a judged bundle writes, with normalized source and generated IR.
pub(crate) struct Plan {
    pub changes: BTreeMap<String, VmValue>,
    documents: Vec<Value>,
}

fn files(path: &Path) -> Result<Vec<PathBuf>> {
    if !path.try_exists()? {
        return Ok(vec![]);
    }
    if path.is_file() {
        return Ok(vec![path.to_owned()]);
    }
    let mut files = Vec::new();
    for entry in fs::read_dir(path)? {
        let entry = entry?;
        if entry.file_name().as_encoded_bytes().ends_with(b".json") {
            files.push(entry.path());
        }
    }
    files.sort();
    Ok(files)
}

impl Inventory {
    /// `applied` gives the hash under which the chain applied a patch ID.
    pub fn load(dir: &Path, applied: impl Fn(&str) -> Result<Option<String>>) -> Result<Self> {
        let mut inventory = Self::default();
        for path in files(dir)? {
            let b = Bundle::read(&path, &applied)
                .with_context(|| format!("invalid state patch {}", path.display()))?;
            ensure!(
                !inventory.bundles.contains_key(&b.id),
                "duplicate patch ID {}",
                b.id
            );
            inventory.bundles.insert(b.id.clone(), b);
        }
        Ok(inventory)
    }

    pub fn entries(&self) -> impl Iterator<Item = (&String, &Bundle)> {
        self.bundles.iter()
    }

    pub fn get(&self, id: &str) -> Option<&Bundle> {
        self.bundles.get(id)
    }
}

fn patch_id(text: &str) -> Result<String> {
    ensure!((3..=128).contains(&text.len()), "invalid patch ID length");
    ensure!(
        text.bytes()
            .all(|c| matches!(c, b'a'..=b'z' | b'0'..=b'9' | b'_' | b'-')),
        "invalid patch ID character"
    );
    ensure!(!text.starts_with(['_', '-']), "invalid patch ID prefix");
    Ok(text.to_owned())
}

fn hash(value: Value) -> String {
    hex::encode(Sha256::digest(wire::canonical(value)))
}

fn identity(root: &Object) -> Result<(String, u64)> {
    ensure!(
        root.unsigned("version")? == VERSION,
        "unsupported patch version"
    );
    let id = patch_id(root.text("patch_id", None)?)?;
    let height = root.unsigned("activation_height")?;
    ensure!(height > 0, "invalid activation height");
    Ok((id, height))
}

fn target(root: &Object) -> Result<(String, Option<String>)> {
    let governance_contract = root
        .text("governance_contract", Some("governance"))?
        .to_owned();
    let chain_id = match root.get("chain_id") {
        None | Some(VmValue::None) => None,
        _ => Some(root.text("chain_id", None)?.to_owned()),
    };
    Ok((governance_contract, chain_id))
}

impl Bundle {
    fn read(path: &Path, applied: impl Fn(&str) -> Result<Option<String>>) -> Result<Self> {
        let document = parse_wire_json(&fs::read(path)?).map_err(|e| anyhow::anyhow!("{e}"))?;
        let root = Object::read(&document)?;
        let (id, activation_height) = identity(&root)?;
        let (governance_contract, chain_id) = target(&root)?;
        let changes = authored(&root)?;
        let metadata = |name| {
            root.get(name)
                .cloned()
                .unwrap_or_else(|| VmValue::String(String::new()))
        };
        let summary = metadata("summary");
        let uri = metadata("uri");
        let bundle_hash = hash(json!({
            "version": VERSION,
            "patch_id": id,
            "activation_height": activation_height,
            "governance_contract": governance_contract,
            "chain_id": chain_id,
            "summary": wire::json(&summary)?,
            "uri": wire::json(&uri)?,
            "changes": changes.values().map(|change| &change.document).collect::<Vec<_>>(),
        }));
        let judged = applied(&id)?.as_ref() != Some(&bundle_hash);
        Ok(Self {
            id,
            activation_height,
            chain_id,
            governance_contract,
            bundle_hash,
            summary,
            uri,
            file_path: path.canonicalize()?,
            // The inventory reports authored edits, before source compilation
            // adds generated IR to the execution plan.
            authored_count: changes.len(),
            plan: judged.then(|| Plan::judged(changes)).transpose()?,
        })
    }

    pub fn execution_hash(&self, plan: &Plan, proposal_id: u64, emergency: bool) -> String {
        hash(json!({
            "activation_height": self.activation_height,
            "bundle_hash": self.bundle_hash,
            "changes": plan.documents,
            "emergency": emergency,
            "governance_contract": self.governance_contract,
            "patch_id": self.id,
            "proposal_id": proposal_id,
        }))
    }
}

/// An authored change: the document its bundle hash covers and its typed value.
struct Change {
    document: Value,
    value: VmValue,
}

/// The changes as the bundle hash covers them, whatever a release thinks of them.
fn authored(root: &Object) -> Result<BTreeMap<String, Change>> {
    let Some(VmValue::List(items)) = root.get("changes") else {
        bail!("missing patch changes")
    };
    ensure!(!items.is_empty(), "empty patch changes");
    let mut changes = BTreeMap::new();
    for item in items {
        let item = Object::read(item)?;
        let key = item.text("key", None)?;
        let value = wire::json(item.get("value").unwrap_or(&VmValue::None))?;
        let typed = decode_stored_value(wire::canonical(value.clone()).as_bytes())
            .map_err(|e| anyhow::anyhow!("{e}"))?;
        let document = json!({"key": key, "value": value, "comment": item.metadata("comment")?});
        let change = Change {
            document,
            value: typed,
        };
        let previous = changes.insert(key.to_owned(), change);
        ensure!(previous.is_none(), "duplicate patch key {key}");
    }
    Ok(changes)
}

const IR: &str = ".__xian_ir_v1__";

impl Plan {
    /// Refuse changes that this release would not apply, and compile the source.
    fn judged(authored: BTreeMap<String, Change>) -> Result<Self> {
        let mut expanded = BTreeMap::new();
        for (key, change) in authored {
            rules::validate(&key, &change.value)?;
            match key.split_once('.') {
                Some((contract, "__source__")) => {
                    let (source, ir) = compile(contract, change)?;
                    expanded.insert(format!("{contract}{IR}"), ir);
                    expanded.insert(key, source);
                }
                _ => {
                    expanded.insert(key, change);
                }
            }
        }
        validate_checkpoint_markers(|key| expanded.get(key).map(|change| &change.value))?;
        let mut plan = Self {
            changes: BTreeMap::new(),
            documents: Vec::with_capacity(expanded.len()),
        };
        for (key, change) in expanded {
            plan.documents.push(change.document);
            plan.changes.insert(key, change.value);
        }
        if let Some(failure) = plan.import_failure(|_| Ok(None))? {
            bail!("invalid source patch: {failure}");
        }
        Ok(plan)
    }

    /// Why no call of a patched contract could prepare its imports, such as a
    /// cycle. `stored` reads what the chain holds.
    pub fn import_failure(
        &self,
        stored: impl Fn(&str) -> Result<Option<VmValue>>,
    ) -> Result<Option<String>> {
        for contract in self.changes.keys().filter_map(|key| key.strip_suffix(IR)) {
            let failure = import_failure(contract, |name| {
                let key = format!("{name}{IR}");
                let ir = match self.changes.get(&key) {
                    Some(patched) => Some(patched.clone()),
                    None => stored(&key)?,
                };
                Ok::<_, anyhow::Error>(match ir {
                    Some(VmValue::String(ir)) => Some(ir),
                    _ => None,
                })
            })?;
            if failure.is_some() {
                return Ok(failure);
            }
        }
        Ok(None)
    }
}

/// The normalized source and the generated IR of a source change.
fn compile(contract: &str, change: Change) -> Result<(Change, Change)> {
    let mut document = change.document;
    // The generated IR comment must be independent of object field order.
    let comment = document["comment"]
        .as_str()
        .context("source patch comment must be plain text")?;
    let comment = format!("Persisted VM IR for {comment}");
    let VmValue::String(source) = change.value else {
        bail!("invalid patch value")
    };
    let options = CompileOptions {
        vm_profile: XIAN_VM_V2_PROFILE.to_owned(),
    };
    let artifact = compile_contract_artifact(contract, &source, &options).map_err(|e| {
        anyhow::anyhow!(
            "invalid source patch for {contract}: {}",
            compiler_error_message(&e)
        )
    })?;
    let module = parse_module_ir(&artifact.vm_ir_json)?;
    if let Some(failure) = load_failure(module, XIAN_VM_MAX_TRANSACTION_CHI) {
        bail!("invalid source patch for {contract}: contract cannot load: {failure}");
    }
    let ir = Change {
        document: json!({
            "key": format!("{contract}{IR}"),
            "value": artifact.vm_ir_json,
            "comment": comment,
        }),
        value: VmValue::String(artifact.vm_ir_json),
    };
    document["value"] = Value::String(artifact.source.clone());
    let source = Change {
        document,
        value: VmValue::String(artifact.source),
    };
    Ok((source, ir))
}

#[cfg(test)]
mod tests;
