//! Bundle files mix untyped metadata with tagged state values. Keep tags
//! intact until the canonical change is ready for the VM's stored-value reader.
use anyhow::{Context, Result, bail};
use serde_json::Value;
use xian_vm_core::{VmValue, validator::write_json};

pub(super) struct Object<'a> {
    fields: &'a [(VmValue, VmValue)],
}

impl<'a> Object<'a> {
    pub fn read(value: &'a VmValue) -> Result<Self> {
        let VmValue::Dict(fields) = value else {
            bail!("expected a patch object")
        };
        Ok(Self { fields })
    }

    pub fn get(&self, name: &str) -> Option<&'a VmValue> {
        self.fields
            .iter()
            .find_map(|(k, v)| matches!(k, VmValue::String(s) if s == name).then_some(v))
    }

    pub fn text(&self, name: &str, default: Option<&'a str>) -> Result<&'a str> {
        let value = match self.get(name) {
            None => default,
            Some(VmValue::String(s)) => Some(s.as_str()),
            _ => None,
        };
        value
            .filter(|s| !s.is_empty())
            .with_context(|| format!("invalid patch {name}"))
    }

    pub fn unsigned(&self, name: &str) -> Result<u64> {
        let Some(VmValue::Int(n)) = self.get(name) else {
            bail!("invalid patch {name}")
        };
        Ok(n.try_into()?)
    }

    pub fn metadata(&self, name: &str) -> Result<Value> {
        self.get(name)
            .map_or_else(|| Ok(Value::String(String::new())), json)
    }
}

pub(crate) fn json(value: &VmValue) -> Result<Value> {
    match value {
        VmValue::List(items) => items
            .iter()
            .map(json)
            .collect::<Result<_>>()
            .map(Value::Array),
        VmValue::Dict(items) => items
            .iter()
            .map(entry)
            .collect::<Result<_>>()
            .map(Value::Object),
        _ => scalar(value),
    }
}

fn scalar(value: &VmValue) -> Result<Value> {
    Ok(match value {
        VmValue::None => Value::Null,
        VmValue::Bool(b) => Value::Bool(*b),
        VmValue::String(s) => Value::String(s.clone()),
        VmValue::Int(n) => Value::from(i64::try_from(n)?),
        _ => bail!("expected untyped patch JSON"),
    })
}

fn entry((key, value): &(VmValue, VmValue)) -> Result<(String, Value)> {
    let VmValue::String(name) = key else {
        bail!("expected a patch JSON key")
    };
    Ok((name.clone(), json(value)?))
}

pub(super) fn canonical(mut value: Value) -> String {
    value.sort_all_objects();
    let mut text = String::new();
    write_json(&mut text, &value);
    text
}
