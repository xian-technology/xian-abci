//! Run each estimate against a single pinned LMDB parent. The worker owns
//! the snapshot and every VM object, even if its client has gone away.
mod input;
mod workers;

use super::{Context, V, dict, encode, error, int, json, text};
use crate::{
    admission::policy::Limits,
    receipt,
    transport::Dispatch,
    wire::{ResponseQuery, response::Value as Reply},
};
use input::{Envelope, Input};
use sha3::{Digest, Sha3_256};
use std::sync::Arc;
use xian_vm_core::{
    lmdb_env::ReadSnapshot,
    validator::{
        BlockMeta, BlockPolicy, CHI_RATE_KEY, Estimate, QueryCall, StateView, TxOutcome,
        event_value, execution_fee, nonce_key, record_key, valid_chi_rate,
    },
};

pub(crate) use workers::Workers;

struct Payload {
    key: String,
    data: Vec<u8>,
    height: i64,
}

impl Payload {
    fn decode(&self) -> Result<Input, String> {
        if self.data.is_empty() {
            input::decode(self.key.as_bytes(), true)
        } else {
            input::decode(&self.data, false)
        }
    }

    fn reply(&self, value: V) -> ResponseQuery {
        encode(self.height, &self.key, value).unwrap_or_else(|e| error(self.height, e))
    }

    fn failure(&self, payload: V, message: String) -> ResponseQuery {
        self.reply(dict([
            ("payload", payload),
            ("status", int(1)),
            ("state", V::List(vec![])),
            ("chi_used", int(0)),
            ("result", text(message)),
        ]))
    }

    fn invalid(&self, reason: String) -> ResponseQuery {
        if reason.is_empty() {
            error(self.height, reason)
        } else {
            self.failure(V::None, format!("Simulation error: {reason}"))
        }
    }

    fn unavailable(&self, message: &str) -> ResponseQuery {
        match self.decode() {
            Ok(input) => self.failure(input.payload, message.into()),
            Err(reason) => self.invalid(reason),
        }
    }

    fn run(&self, snapshot: ReadSnapshot, chain: String, nanos: u64) -> ResponseQuery {
        let input = match self.decode() {
            Ok(input) => input,
            Err(reason) => return self.invalid(reason),
        };
        let view = StateView::new(Arc::new(snapshot), Default::default());
        // The next block's time is not known yet. Keep the committed one.
        let next = self.height as u64 + 1;
        let meta = super::meta("simulate", &chain, next, nanos);
        match simulate(&input, &view, &chain, &meta, next) {
            Ok(outcome) => self.reply(outcome),
            Err(reason) => self.failure(input.payload, format!("Simulation error: {reason}")),
        }
    }
}

pub(super) fn prepare(ctx: &Context<'_>, height: i64) -> Dispatch {
    if !matches!(
        (ctx.parts.len(), ctx.data.is_empty()),
        (2, true) | (1, false)
    ) {
        return Dispatch::Ready(Reply::Query(error(
            height,
            "supply a single simulation payload in data or path",
        )));
    }
    let payload = Arc::new(Payload {
        key: ctx.key.into(),
        data: ctx.data.to_vec(),
        height,
    });
    let store = &ctx.app.store;
    let nanos = store.committed().nanos;
    let chain = ctx.app.genesis.chain_id.clone();
    let env = store.committed_store();
    let run = payload.clone();
    let result = ctx
        .app
        .simulations
        .start(env, move |reader| run.run(reader, chain, nanos));
    let wait = match result {
        Ok(wait) => wait,
        Err(reason) => return Dispatch::Ready(Reply::Query(payload.unavailable(&reason))),
    };
    Dispatch::Later(Box::new(move || {
        let reply = wait().unwrap_or_else(|reason| payload.unavailable(&reason));
        Ok(Reply::Query(reply))
    }))
}

struct Trial<'a> {
    view: &'a StateView,
    input: &'a Input,
    chain: &'a str,
    meta: &'a BlockMeta,
    policy: BlockPolicy,
    limits: Limits,
    call: QueryCall,
    nonce: u64,
    envelope: Envelope,
}

/// Estimate a call as the next block, `next`, would run it.
fn simulate(
    input: &Input,
    view: &StateView,
    chain: &str,
    meta: &BlockMeta,
    next: u64,
) -> Result<V, String> {
    let limits = Limits::read(view).map_err(|e| e.to_string())?;
    let policy =
        crate::admission::policy(view, next).map_err(|e| crate::protocol::query_error(&e))?;
    let height = i64::try_from(next).map_err(|e| e.to_string())?;
    crate::system::clocks(view, meta, height, &policy).map_err(|e| e.to_string())?;
    let hash = Sha3_256::digest(format!("{}:{}", meta.nanos, input.hash));
    let call = QueryCall {
        sender: input.sender.clone(),
        contract: input.contract.clone(),
        function: input.function.clone(),
        input_hash: hex::encode(hash),
        kwargs: input.kwargs.clone(),
    };
    let nonce = match input.nonce {
        Some(n) => n,
        None => next_nonce(view, &input.sender)?,
    };
    let envelope = envelope(view, input, &limits)?;
    let trial = Trial {
        view,
        input,
        meta,
        chain,
        limits,
        policy,
        call,
        nonce,
        envelope,
    };
    let (chi, outcome) = estimate(|supply| trial.run(supply))?;
    response(&trial, chi, outcome)
}

fn next_nonce(view: &StateView, sender: &str) -> Result<u64, String> {
    match view.get(&nonce_key(sender))? {
        Some(V::Int(value)) => u64::try_from(value + 1i32).map_err(|_| "invalid nonce".into()),
        _ => Ok(0),
    }
}

fn envelope(view: &StateView, input: &Input, limits: &Limits) -> Result<Envelope, String> {
    if input.contract == "_accounts" {
        return Ok(Envelope::Legacy);
    }
    match limits.registry_version() {
        Some(2) => Ok(Envelope::Compact),
        Some(_) if view.contains(&record_key(&input.sender))? => Ok(Envelope::Registered),
        _ => Ok(Envelope::Legacy),
    }
}

impl Trial<'_> {
    fn run(&self, supplied: u64) -> Result<(u64, TxOutcome), String> {
        let (size_bytes, wire) =
            self.input
                .sizes(self.chain, self.nonce, supplied, self.envelope)?;
        let terms = Estimate {
            supplied,
            budget: self.limits.tx,
            minimum: self.limits.minimums.required(wire),
            size_bytes,
        };
        let run = self
            .call
            .execute(self.view, self.meta, self.policy.clone(), Some(terms))?;
        let used = u64::try_from(&run.chi_used).map_err(|_| "invalid chi usage")?;
        Ok((used, run))
    }
}

// Reservation and envelope length depend on the proposed supply. Follow the
// same eight probes as estimate_chi_supply, including the last lower trial.
fn estimate<T>(mut run: impl FnMut(u64) -> Result<(u64, T), String>) -> Result<(u64, T), String> {
    let mut supply = 1;
    let (mut used, mut outcome) = run(supply)?;
    for round in 1..8 {
        if used <= supply {
            return refine(run, supply, outcome, 8 - round);
        }
        supply = used;
        (used, outcome) = run(supply)?;
    }
    Ok((used.max(supply), outcome))
}

fn refine<T>(
    mut run: impl FnMut(u64) -> Result<(u64, T), String>,
    mut supply: u64,
    mut outcome: T,
    remaining: u64,
) -> Result<(u64, T), String> {
    for _ in 0..remaining.min(supply) {
        let (cost, lower) = run(supply - 1)?;
        if cost >= supply {
            break;
        }
        supply -= 1;
        outcome = lower;
    }
    Ok((supply, outcome))
}

fn response(trial: &Trial<'_>, chi: u64, outcome: TxOutcome) -> Result<V, String> {
    let rate = trial
        .view
        .get(CHI_RATE_KEY)?
        .and_then(valid_chi_rate)
        .ok_or("invalid chi rate")?;
    let (mode, cost) = if trial.policy.charge_fees {
        let fee = execution_fee(chi, &rate).ok_or("invalid simulation fee")?;
        ("paid_metered", fee.to_string())
    } else {
        ("free_metered", "0".into())
    };
    let result = if outcome.exception.is_some() || json(&outcome.result).is_err() {
        text(receipt::text::failure(&outcome))
    } else {
        outcome.result
    };
    let writes = outcome
        .writes
        .into_iter()
        .map(|(key, value)| dict([("key", text(key)), ("value", value)]))
        .collect();
    let events = outcome.events.iter().map(event_value).collect();
    Ok(dict([
        ("payload", trial.input.payload.clone()),
        ("status", int(outcome.status)),
        ("state", V::List(writes)),
        ("events", V::List(events)),
        ("chi_used", int(chi)),
        ("tx_fee_mode", text(mode)),
        ("max_tx_chi", int(trial.limits.tx)),
        ("chi_rate", text(rate.to_string())),
        ("estimated_fee", text(cost)),
        ("result", result),
    ]))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn estimate_retains_the_covering_run_and_stops_after_eight_trials() {
        let mut probes = vec![];
        let estimate_value = estimate(|supply| {
            probes.push(supply);
            Ok((if matches!(supply, 1 | 100) { 100 } else { 98 }, supply))
        })
        .unwrap();
        assert_eq!(estimate_value, (98, 98));
        assert_eq!(probes, [1, 100, 99, 98, 97]);
        assert_eq!(estimate(|s| Ok((s + 1, s))).unwrap(), (9, 8));
        assert_eq!(estimate(|s| Ok((0, s))).unwrap(), (0, 0));
        assert_eq!(
            estimate(|s| Ok((if s == 8 { 2 } else { s + 1 }, s))).unwrap(),
            (8, 8)
        );
        assert_eq!(
            estimate(|s| Ok((if s == 1 { 500 } else { 10 }, s))).unwrap(),
            (494, 494)
        );
        assert_eq!(
            estimate::<u64>(|_| Err("no state".into())).unwrap_err(),
            "no state"
        );
    }

    #[test]
    fn capacity_refusal_preserves_payload_and_invalid_input_takes_precedence() {
        let mut req = Payload {
            key: String::new(),
            height: 12,
            data: br#"{"sender":"a","contract":"b","function":"c"}"#.to_vec(),
        };
        let result = req.unavailable("busy");
        assert_eq!(result.height, 12);
        let doc: serde_json::Value = serde_json::from_slice(&result.value).unwrap();
        assert_eq!(doc["payload"]["sender"], "a");
        assert_eq!(doc["result"], "busy");
        req.data = b"{}".to_vec();
        let doc: serde_json::Value =
            serde_json::from_slice(&req.unavailable("busy").value).unwrap();
        assert!(doc["payload"].is_null());
        assert_eq!(
            doc["result"],
            "Simulation error: simulation payload missing sender"
        );
    }
}
