//! Exact matches on one emitted LogEvent. Parse once when subscribing.
use std::collections::BTreeMap;

use serde_json::Value;

use super::{ExecutionResult, RpcError};

#[derive(Debug, PartialEq)]
pub(super) enum Filter {
    NewBlock,
    Tx,
    Contract(ContractFilter),
}

impl Filter {
    pub(super) fn parse(query: &str) -> Result<Self, RpcError> {
        match query {
            "xian.event='NewBlock'" => Ok(Self::NewBlock),
            "xian.event='Tx'" => Ok(Self::Tx),
            _ => query.strip_prefix("xian.event='Tx' AND ")
                .and_then(ContractFilter::parse)
                .map(Self::Contract)
                .ok_or_else(|| RpcError::invalid("invalid event query: expected an event contract and up to three distinct indexed field equalities")),
        }
    }
}

#[derive(Debug, PartialEq)]
pub(super) struct ContractFilter {
    event: String,
    contract: String,
    fields: BTreeMap<String, String>,
}

impl ContractFilter {
    fn parse(mut input: &str) -> Option<Self> {
        let event = name(&mut input)?;
        input = input.strip_prefix(".contract=")?;
        let contract = quoted(&mut input)?;
        if contract.trim().is_empty() {
            return None;
        }
        let fields = parse_fields(input, &event)?;
        Some(Self {
            event,
            contract,
            fields,
        })
    }

    pub(super) fn matching_indexes(&self, result: &ExecutionResult) -> Vec<usize> {
        // Receipt indexes count LogEvents only. The optional StateChange
        // has no indexed contract header and is absent from the receipt list.
        result
            .events
            .iter()
            .filter_map(|entry| {
                let attrs = entry["attributes"].as_array()?;
                let header = attrs.first()?;
                (header["key"] == "contract" && header["index"] == true)
                    .then_some((&entry["type"], attrs))
            })
            .enumerate()
            .filter_map(|(i, (kind, attrs))| {
                (kind == &self.event
                    && attrs[0]["value"] == self.contract
                    && self.matches_fields(attrs))
                .then_some(i)
            })
            .collect()
    }

    fn matches_fields(&self, attrs: &[Value]) -> bool {
        // finalize_block emits contract, signer and caller before user fields.
        // Never let metadata satisfy a same-named contract parameter.
        self.fields.iter().all(|(key, value)| {
            attrs
                .iter()
                .skip(3)
                .any(|a| a["index"] == true && a["key"] == *key && a["value"] == *value)
        })
    }
}

fn parse_fields(mut input: &str, event: &str) -> Option<BTreeMap<String, String>> {
    let mut fields = BTreeMap::new();
    while !input.is_empty() {
        input = input.strip_prefix(" AND ")?;
        if fields.len() == 3 || name(&mut input)? != event {
            return None;
        }
        let (key, value) = field(&mut input)?;
        if fields.insert(key, value).is_some() {
            return None;
        }
    }
    Some(fields)
}

fn field(input: &mut &str) -> Option<(String, String)> {
    *input = input.strip_prefix('.')?;
    // A user field called contract is written as .'contract'.
    if input.starts_with("contract=") {
        return None;
    }
    let key = name(input)?;
    *input = input.strip_prefix('=')?;
    Some((key, quoted(input)?))
}

fn name(input: &mut &str) -> Option<String> {
    if input.starts_with('\'') {
        return quoted(input).filter(|s| !s.trim().is_empty());
    }
    let end = input.find(|c: char| !c.is_ascii_alphanumeric() && c != '_')?;
    let (word, rest) = input.split_at(end);
    *input = rest;
    (!word.is_empty()).then(|| word.to_owned())
}

// Consume the literal before looking for AND so separators inside values
// (including quotes and backslashes) cannot introduce another predicate.
fn quoted(input: &mut &str) -> Option<String> {
    let mut chars = input.strip_prefix('\'')?.chars();
    let mut value = String::new();
    loop {
        match chars.next()? {
            '\'' => {
                *input = chars.as_str();
                return Some(value);
            }
            '\\' => value.push(chars.next().filter(|c| matches!(c, '\'' | '\\'))?),
            c => value.push(c),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn escaped_literals_and_reserved_names_select_only_indexed_user_fields() {
        let result = ExecutionResult {
            events: vec![json!({"type": "My Event", "attributes": [
                {"key":"contract","value":"demo","index":true},
                {"key":"signer","value":"alice","index":true},
                {"key":"caller","value":"alice","index":true},
                {"key":"contract","value":"x' AND y\\猫","index":true},
                {"key":"caller","value":"","index":true}
            ]})],
            ..Default::default()
        };
        let query = r"'My Event'.contract='demo' AND 'My Event'.'contract'='x\' AND y\\猫' AND 'My Event'.caller=''";
        assert_eq!(
            ContractFilter::parse(query)
                .unwrap()
                .matching_indexes(&result),
            [0]
        );
        for key in ["caller", "signer", "missing"] {
            let query = format!("'My Event'.contract='demo' AND 'My Event'.{key}='alice'");
            assert!(
                ContractFilter::parse(&query)
                    .unwrap()
                    .matching_indexes(&result)
                    .is_empty()
            );
        }
        assert!(ContractFilter::parse(r"Foo.contract='demo' AND Foo.x='bad\q'").is_none());
    }
}
