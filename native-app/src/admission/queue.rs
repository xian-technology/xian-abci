//! Queue checks never advance a sender. Packing advances accepted senders
//! and charges block capacity, leaving balances to execution.
use super::{Batch, Failure, Progress, Wire, account_wire, committed_nonce, decode, read, sender};
use crate::wire::ResponseCheckTx;
use anyhow::{Context, Result};
use serde_json::Value;
use xian_fastpath_core::compact_account::charged_bytes;
use xian_vm_core::VmValue;
use xian_vm_core::validator::{
    CHI_RATE_KEY, Gap, ProposalOrder, check_chi, check_reservation, validate_nonce,
};

// The local application profile uses Xian's default raw transaction limit.
const MAX_TX_BYTES: usize = 4 * 1024 * 1024;

impl Batch<'_> {
    pub(crate) fn check_tx(&self, raw: &[u8], strict: bool) -> Result<ResponseCheckTx> {
        let reason = match self.live(raw, strict) {
            // The node keeps one pending transaction per sender and nonce.
            Ok((sender, nonce)) => {
                return Ok(ResponseCheckTx {
                    sender,
                    nonce,
                    ..Default::default()
                });
            }
            Err(Failure::Host(error)) => return Err(error),
            Err(Failure::Classical) => "Account authorization requires hybrid signatures".into(),
            Err(Failure::Decode(reason) | Failure::Invalid(reason)) => reason,
        };
        Ok(ResponseCheckTx {
            code: 1,
            log: format!("TransactionException: {reason}"),
            ..Default::default()
        })
    }

    fn live(&self, raw: &[u8], strict: bool) -> Result<(String, u64), Failure> {
        if raw.starts_with(super::private_fee::PREFIX) {
            let (document, _) = self.private_frame(raw)?;
            let sender = sender(&document)?;
            self.eligibility(&document["payload"], sender, raw.len())?;
            return Ok((sender.into(), 0));
        }
        if strict && !account_wire(raw) {
            return Err(Failure::Invalid("Hybrid authorization required".into()));
        }
        if raw.len() > MAX_TX_BYTES {
            return Err(Failure::Invalid(format!(
                "Transaction exceeds maximum configured size of {MAX_TX_BYTES} bytes"
            )));
        }
        let (document, wire) = decode(raw, self.chain_id)?;
        let current = self.rules(&document, &wire)?;
        // Anybody can make addresses for free. One without money is not worth
        // a proof. The order for a known account stays proof first.
        if matches!(wire, Wire::Opening(_)) {
            let live = self.eligible(&document, raw)?;
            self.prove(&document, &wire, current)?;
            return Ok(live);
        }
        self.prove(&document, &wire, current)?;
        self.eligible(&document, raw)
    }

    fn eligible(&self, document: &Value, raw: &[u8]) -> Result<(String, u64), Failure> {
        let sender = sender(document)?;
        let (nonce, supplied) =
            self.eligibility(&document["payload"], sender, charged_bytes(raw))?;
        if self.limits.paid {
            self.reserve(sender, supplied)?;
        }
        Ok((sender.to_owned(), nonce))
    }

    fn eligibility(
        &self,
        payload: &Value,
        sender: &str,
        size: usize,
    ) -> Result<(u64, u64), Failure> {
        let nonce = payload["nonce"].as_u64().context("missing nonce")?;
        validate_nonce(nonce, committed_nonce(self.view, sender)?).map_err(Failure::Invalid)?;
        let supplied = payload["chi_supplied"].as_u64().context("missing budget")?;
        check_chi(
            supplied,
            self.limits.minimums.required(size),
            Some(self.limits.tx),
        )
        .map_err(Failure::Invalid)?;
        Ok((nonce, supplied))
    }

    fn reserve(&self, sender: &str, supplied: u64) -> Result<(), Failure> {
        let balance = read(self.view, &format!("currency.balances:{sender}"))?;
        // A state patch can leave another value behind. Execution refuses it too.
        if !matches!(balance, None | Some(VmValue::Int(_) | VmValue::Decimal(_))) {
            return Err(Failure::Invalid("Sender balance is not a number.".into()));
        }
        let rate = read(self.view, CHI_RATE_KEY)?.context("missing chi rate")?;
        check_reservation(balance.as_ref(), rate, supplied)
            .context("invalid committed chi rate")?
            .map_err(Failure::Invalid)
    }

    /// `hold` runs parallel to `raws`: a held candidate may not skip a nonce.
    pub(crate) fn select(
        mut self,
        raws: Vec<Vec<u8>>,
        max_bytes: i64,
        hold: &[bool],
    ) -> Result<Vec<Vec<u8>>> {
        let mut left = usize::try_from(max_bytes).unwrap_or_default();
        let mut order = ProposalOrder::default();
        for (index, raw) in raws.into_iter().enumerate() {
            if left == 0 || self.chi == u128::from(self.limits.block) {
                break;
            }
            let size = raw.len();
            if size > left.min(MAX_TX_BYTES) {
                continue;
            }
            let gap = match hold.get(index) {
                Some(true) => Gap::Hold,
                _ => Gap::Allow,
            };
            match self.pack(raw, gap, &mut order) {
                Ok(true) => left -= size,
                Err(Failure::Host(error)) => return Err(error),
                Ok(false) | Err(_) => continue,
            }
        }
        Ok(order.finish())
    }

    fn pack(
        &mut self,
        raw: Vec<u8>,
        gap: Gap,
        order: &mut ProposalOrder<Vec<u8>>,
    ) -> Result<bool, Failure> {
        if raw.starts_with(super::private_fee::PREFIX) {
            let (doc, claims) = self.private_frame(&raw)?;
            let total = self.budget(&doc["payload"], self.limits.minimums.required(raw.len()))?;
            if !order.try_include(sender(&doc)?, 0, false, gap, raw, |s| {
                committed_nonce(self.view, s)
            })? {
                return Ok(false);
            }
            self.private_claims.extend(claims);
            self.chi = total;
            return Ok(true);
        }
        let (document, wire) = decode(&raw, self.chain_id)?;
        let compact = wire.compact();
        let payload = &document["payload"];
        let total = self.budget(payload, self.limits.minimums.required(charged_bytes(&raw)))?;
        let transition = self.authorize(&document, &wire)?.is_some();
        let sender = sender(&document)?;
        let nonce = payload["nonce"].as_u64().context("missing nonce")?;
        if !order.try_include(sender, nonce, compact, gap, raw, |s| {
            committed_nonce(self.view, s)
        })? {
            return Ok(false);
        }
        if transition {
            self.latest
                .insert(sender.to_owned(), Progress::Transitioned);
        }
        self.chi = total;
        Ok(true)
    }
}
