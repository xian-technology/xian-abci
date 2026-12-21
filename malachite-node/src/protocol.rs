//! The application's protocol schedule as the node reports it: the
//! `protocol_info` of `/status`, the protocol gauges, and the stop an
//! application reports when this release cannot run the next height.
use std::fmt::{self, Write as _};

use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

/// The exit code of a node whose application cannot run the next height
/// (`xian_vm_core::protocols::PROTOCOL_STOP_EXIT_CODE`).
pub const PROTOCOL_STOP_EXIT_CODE: i32 = 86;
/// How an application's stop begins (`protocol stop: {reason}`).
const STOP_PREFIX: &str = "protocol stop: ";
/// The application query that reports the protocol status.
pub const STATUS_QUERY: &str = "/protocol_status";

/// The application refused a request because this release cannot run the
/// next height. The node exits with `PROTOCOL_STOP_EXIT_CODE`.
#[derive(Debug)]
pub struct ApplicationStop(pub String);

impl fmt::Display for ApplicationStop {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(formatter, "application stopped: {}", self.0)
    }
}

impl std::error::Error for ApplicationStop {}

impl ApplicationStop {
    /// The stop in an application error reply, if it is one.
    pub fn from_reply(error: &str) -> Option<Self> {
        error
            .starts_with(STOP_PREFIX)
            .then(|| Self(error.to_owned()))
    }
}

/// The stop anywhere in an error's chain.
pub fn stop_of(error: &anyhow::Error) -> Option<&ApplicationStop> {
    error
        .chain()
        .find_map(|cause| cause.downcast_ref::<ApplicationStop>())
}

/// What `/status` and the metrics report about the protocol schedule.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ProtocolInfo {
    pub protocol: u32,
    pub supported_protocols: Vec<u32>,
    pub next_upgrade_height: Option<u64>,
    pub next_upgrade_protocol: Option<u32>,
    pub next_upgrade_supported: Option<bool>,
    pub upgrade_required: bool,
}

/// The fields of the application's `/protocol_status` the node uses.
#[derive(Deserialize)]
struct Status {
    protocol: u32,
    supported_protocols: Vec<u32>,
    next_upgrade: Option<Upgrade>,
    upgrade_required: bool,
}

#[derive(Deserialize)]
struct Upgrade {
    from_height: u64,
    protocol: u32,
    supported: bool,
}

impl ProtocolInfo {
    /// Read the value of a successful `/protocol_status` dict query.
    pub fn from_query(code: u32, info: &str, value: &[u8]) -> Result<Self> {
        ensure!(
            code == 0 && info == "dict",
            "application protocol status query failed"
        );
        let status: Status =
            serde_json::from_slice(value).context("invalid application protocol status")?;
        let upgrade = status.next_upgrade.as_ref();
        Ok(Self {
            protocol: status.protocol,
            supported_protocols: status.supported_protocols,
            next_upgrade_height: upgrade.map(|upgrade| upgrade.from_height),
            next_upgrade_protocol: upgrade.map(|upgrade| upgrade.protocol),
            next_upgrade_supported: upgrade.map(|upgrade| upgrade.supported),
            upgrade_required: status.upgrade_required,
        })
    }

    /// The `/status` object; heights are strings as in `sync_info`.
    pub fn rpc_value(&self) -> Value {
        json!({
            "protocol": self.protocol,
            "supported_protocols": self.supported_protocols,
            "next_upgrade_height": self.next_upgrade_height.map(|height| height.to_string()),
            "next_upgrade_protocol": self.next_upgrade_protocol,
            "next_upgrade_supported": self.next_upgrade_supported,
            "upgrade_required": self.upgrade_required,
        })
    }

    /// The protocol gauges, in the OpenMetrics text format.
    pub fn metrics(&self) -> String {
        let gauges = [
            (
                "xian_protocol",
                "Protocol of the next height.",
                u64::from(self.protocol),
            ),
            (
                "xian_protocol_upgrade_height",
                "Height of the next scheduled protocol upgrade (0 if none).",
                self.next_upgrade_height.unwrap_or(0),
            ),
            (
                "xian_protocol_upgrade_supported",
                "Whether this release implements the next scheduled protocol (1 if none).",
                u64::from(self.next_upgrade_supported.unwrap_or(true)),
            ),
        ];
        let mut output = String::new();
        for (name, help, value) in gauges {
            writeln!(output, "# HELP {name} {help}").unwrap();
            writeln!(output, "# TYPE {name} gauge").unwrap();
            writeln!(output, "{name} {value}").unwrap();
        }
        output
    }
}

/// The last protocol status read from the application, by its committed
/// height, so `/status` and metrics query the application at most once per
/// committed block.
#[derive(Default)]
pub struct Cache(std::sync::Mutex<Option<(u64, ProtocolInfo)>>);

impl Cache {
    pub fn get(&self, height: u64) -> Option<ProtocolInfo> {
        let cached = self.0.lock().expect("protocol status cache");
        cached
            .as_ref()
            .filter(|(at, _)| *at == height)
            .map(|(_, info)| info.clone())
    }

    pub fn put(&self, height: u64, info: ProtocolInfo) {
        *self.0.lock().expect("protocol status cache") = Some((height, info));
    }
}

#[cfg(test)]
mod tests;
