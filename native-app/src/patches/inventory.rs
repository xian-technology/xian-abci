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
    VmValue, XIAN_VM_MAX_TRANSACTION_CHI, load_failure, parse_module_ir,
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
    pub changes: Vec<(String, VmValue)>,
    pub summary: VmValue,
    pub uri: VmValue,
    pub file_path: PathBuf,
    pub authored_count: usize,
    applied: Vec<Value>,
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
    pub fn load(dir: &Path) -> Result<Self> {
        let mut inventory = Self::default();
        for path in files(dir)? {
            let b = Bundle::read(&path)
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
    fn read(path: &Path) -> Result<Self> {
        let document = parse_wire_json(&fs::read(path)?).map_err(|e| anyhow::anyhow!("{e}"))?;
        let root = Object::read(&document)?;
        let (id, activation_height) = identity(&root)?;
        let (governance_contract, chain_id) = target(&root)?;
        let changes = Changes::read(&root)?;
        // The inventory reports authored edits, before source compilation
        // adds generated IR to the execution plan.
        let authored_count = changes.authored.len();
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
            "changes": changes.authored.into_values().collect::<Vec<_>>(),
        }));
        let (applied, changes) = changes
            .expanded
            .into_iter()
            .map(|(key, (doc, value))| (doc, (key, value)))
            .unzip();
        Ok(Self {
            id,
            activation_height,
            chain_id,
            governance_contract,
            bundle_hash,
            summary,
            uri,
            file_path: path.canonicalize()?,
            authored_count,
            changes,
            applied,
        })
    }

    pub fn execution_hash(&self, proposal_id: u64, emergency: bool) -> String {
        hash(json!({
            "activation_height": self.activation_height,
            "bundle_hash": self.bundle_hash,
            "changes": self.applied,
            "emergency": emergency,
            "governance_contract": self.governance_contract,
            "patch_id": self.id,
            "proposal_id": proposal_id,
        }))
    }
}

#[derive(Default)]
struct Changes {
    authored: BTreeMap<String, Value>,
    expanded: BTreeMap<String, (Value, VmValue)>,
}

impl Changes {
    fn read(root: &Object) -> Result<Self> {
        let Some(VmValue::List(items)) = root.get("changes") else {
            bail!("missing patch changes")
        };
        ensure!(!items.is_empty(), "empty patch changes");
        let mut changes = Self::default();
        for item in items {
            changes.add(&Object::read(item)?)?;
        }
        validate_checkpoint_markers(|key| changes.expanded.get(key).map(|(_, value)| value))?;
        Ok(changes)
    }

    fn add(&mut self, change: &Object) -> Result<()> {
        let key = change.text("key", None)?;
        ensure!(
            !self.authored.contains_key(key),
            "duplicate patch key {key}"
        );
        let value = wire::json(change.get("value").unwrap_or(&VmValue::None))?;
        let typed = decode_stored_value(wire::canonical(value.clone()).as_bytes())
            .map_err(|e| anyhow::anyhow!("{e}"))?;
        rules::validate(key, &typed)?;
        let mut doc = json!({"key": key, "value": value, "comment": change.metadata("comment")?});
        self.authored.insert(key.to_owned(), doc.clone());
        let applied = match key.split_once('.') {
            Some((contract, "__source__")) => self.compile(contract, change, &mut doc)?,
            _ => typed,
        };
        self.expanded.insert(key.to_owned(), (doc, applied));
        Ok(())
    }

    fn compile(&mut self, contract: &str, change: &Object, doc: &mut Value) -> Result<VmValue> {
        // The generated IR comment must be independent of object field order.
        let comment = doc["comment"]
            .as_str()
            .context("source patch comment must be plain text")?;
        let options = CompileOptions {
            vm_profile: XIAN_VM_V2_PROFILE.to_owned(),
        };
        let source = change.text("value", None)?;
        let artifact = compile_contract_artifact(contract, source, &options).map_err(|e| {
            anyhow::anyhow!(
                "invalid source patch for {contract}: {}",
                compiler_error_message(&e)
            )
        })?;
        let module = parse_module_ir(&artifact.vm_ir_json)?;
        if let Some(failure) = load_failure(module, XIAN_VM_MAX_TRANSACTION_CHI) {
            bail!("invalid source patch for {contract}: contract cannot load: {failure}");
        }
        let key = format!("{contract}.__xian_ir_v1__");
        let ir = json!({
            "key": key,
            "value": artifact.vm_ir_json,
            "comment": format!("Persisted VM IR for {comment}"),
        });
        doc["value"] = Value::String(artifact.source.clone());
        self.expanded
            .insert(key, (ir, VmValue::String(artifact.vm_ir_json)));
        Ok(VmValue::String(artifact.source))
    }
}

#[cfg(test)]
mod tests;
