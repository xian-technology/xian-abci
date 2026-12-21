//! The protocol schedule (`__execution_policy`) as the replica uses it: the
//! protocol each height runs, the stop when this build cannot run the next
//! height, and the governance step that admits or cancels upgrades at the
//! end of a block. The rules themselves live in `xian_vm_core::protocols`;
//! the Python application calls the same functions.
use std::fmt;

use anyhow::Result;
use serde_json::{Map, Value};
use xian_vm_core::{
    VmValue as V,
    protocols::{EXECUTION_POLICY_KEY, Protocol, Schedule, Status},
    validator::StateView,
};

use crate::system::{get, write};

/// The governance contract that marks approved protocol proposals.
const GOVERNANCE: &str = "governance";
/// The proposal fields a governance record carries, in this order.
const RECORD_FIELDS: [&str; 5] = [
    "kind",
    "status",
    "protocol",
    "activation_height",
    "components",
];
/// Blocks between two warnings about an upcoming unsupported protocol.
const WARNING_INTERVAL: u64 = 1_000;

/// This build cannot run the next height. The process logs it as
/// `protocol stop: {reason}` and exits with `PROTOCOL_STOP_EXIT_CODE`.
#[derive(Debug)]
pub struct Stop(pub String);

impl fmt::Display for Stop {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(formatter, "protocol stop: {}", self.0)
    }
}

impl std::error::Error for Stop {}

/// The stop anywhere in an error's chain.
pub fn stop_of(error: &anyhow::Error) -> Option<&Stop> {
    error.chain().find_map(|cause| cause.downcast_ref::<Stop>())
}

/// The schedule in `view`: committed, or staged by genesis or this block.
pub(crate) fn committed(view: &StateView) -> Result<Schedule> {
    Ok(Schedule::from_value(&get(view, EXECUTION_POLICY_KEY)?)?)
}

/// The protocol block `height` runs under, or the stop.
pub(crate) fn protocol_for(schedule: &Schedule, height: u64) -> Result<&'static Protocol> {
    schedule
        .protocol_for(height)
        .map_err(|reason| Stop(reason.to_string()).into())
}

/// The status after `committed_height`, or the stop.
pub(crate) fn runnable(schedule: &Schedule, committed_height: u64) -> Result<Status> {
    let status = schedule.status(committed_height);
    match &status.stop {
        Some(reason) => Err(Stop(reason.clone()).into()),
        None => Ok(status),
    }
}

/// The query text of an error: a stop answers with its schedule message.
pub(crate) fn query_error(error: &anyhow::Error) -> String {
    stop_of(error).map_or_else(|| error.to_string(), |stop| stop.0.clone())
}

/// Warns that an upcoming protocol is unsupported, at most every 1,000 blocks.
#[derive(Default)]
pub(crate) struct Notice {
    last: Option<u64>,
}

impl Notice {
    pub(crate) fn due(&mut self, status: &Status) -> Option<String> {
        let upgrade = status
            .next_upgrade
            .as_ref()
            .filter(|_| status.upgrade_required && status.stop.is_none())?;
        let height = status.committed_height;
        if self
            .last
            .is_some_and(|last| height < last.saturating_add(WARNING_INTERVAL))
        {
            return None;
        }
        self.last = Some(height);
        let supported = status
            .supported_protocols
            .iter()
            .map(u32::to_string)
            .collect::<Vec<_>>()
            .join(", ");
        Some(format!(
            "protocol {p} activates at height {h}; this build supports protocols {supported}; \
             install a release that supports protocol {p}",
            p = upgrade.protocol,
            h = upgrade.from_height,
        ))
    }
}

/// Apply the protocol proposals governance approved in block `height`:
/// write the new schedule and each proposal's status. Refusal reasons are
/// logged, never stored. Without markers nothing is read or written.
pub(crate) fn govern(view: &StateView, height: u64) -> Result<()> {
    let ids = marked(view, height)?;
    if ids.is_empty() {
        return Ok(());
    }
    let schedule = committed(view)?;
    let records = ids
        .into_iter()
        .map(|id| Ok((id, record(view, id)?)))
        .collect::<Result<_>>()?;
    let governed = schedule.apply_governance(height, records);
    if governed.schedule != schedule {
        write(view, EXECUTION_POLICY_KEY, governed.schedule.to_value())?;
    }
    for (id, status) in governed.statuses {
        write(
            view,
            &format!("{GOVERNANCE}.proposals:{id}:status"),
            V::String(status),
        )?;
    }
    for (id, reason) in governed.refusals {
        eprintln!("WARNING protocol proposal {id} refused: {reason}");
    }
    Ok(())
}

/// The proposal ids marked `True` for block `height`. Collect them before
/// reading other keys so no nested read happens during the scan.
fn marked(view: &StateView, height: u64) -> Result<Vec<u64>> {
    let prefix = format!("{GOVERNANCE}.protocol_changes:{height}:");
    let mut ids = Vec::new();
    view.visit_prefix(&prefix, &mut |key, flag| {
        let id = &key[prefix.len()..];
        if flag == V::Bool(true) && !id.is_empty() && id.bytes().all(|b| b.is_ascii_digit()) {
            ids.extend(id.parse::<u64>().ok());
        }
        true
    })
    .map_err(anyhow::Error::msg)?;
    Ok(ids)
}

fn record(view: &StateView, id: u64) -> Result<Value> {
    let mut fields = Map::new();
    for name in RECORD_FIELDS {
        let value = get(view, &format!("{GOVERNANCE}.proposals:{id}:{name}"))?;
        fields.insert(name.into(), json(&value));
    }
    Ok(Value::Object(fields))
}

/// A stored value as the record's JSON: text, numbers, booleans, null,
/// lists and string-keyed dictionaries cross; every other type is null.
fn json(value: &V) -> Value {
    match value {
        V::String(text) => Value::String(text.clone()),
        // Parse the decimal text as the Python record's JSON text is parsed.
        V::Int(number) => serde_json::from_str(&number.to_string()).unwrap_or(Value::Null),
        V::Bool(flag) => Value::Bool(*flag),
        V::List(items) => Value::Array(items.iter().map(json).collect()),
        V::Dict(entries) => entries
            .iter()
            .map(|(key, item)| match key {
                V::String(key) => Some((key.clone(), json(item))),
                _ => None,
            })
            .collect::<Option<Map<_, _>>>()
            .map_or(Value::Null, Value::Object),
        _ => Value::Null,
    }
}

#[cfg(test)]
pub(crate) mod tests;
