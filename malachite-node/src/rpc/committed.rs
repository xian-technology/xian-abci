use super::*;

const MAX_PAGE_BLOCKS: u64 = 4;
const MAX_WAIT_MS: u64 = 10_000;

struct PageRequest {
    after: u64,
    limit: u64,
    wait: Duration,
}

impl PageRequest {
    fn parse(params: &Params, latest: u64) -> Result<Self, RpcError> {
        let after = integer_param(params, "after_height")?.unwrap_or(latest);
        let limit = integer_param(params, "limit")?.unwrap_or(1);
        let wait_ms = integer_param(params, "wait_ms")?.unwrap_or(0);
        if !(1..=MAX_PAGE_BLOCKS).contains(&limit) || wait_ms > MAX_WAIT_MS {
            return Err(RpcError::invalid(
                "committed block request exceeds its limits",
            ));
        }
        Ok(Self {
            after,
            limit,
            wait: Duration::from_millis(wait_ms),
        })
    }

    fn end(&self, earliest: u64, latest: u64) -> Result<u64, RpcError> {
        let after = self.after;
        if after > latest || after.saturating_add(1) < earliest {
            return Err(RpcError::invalid(format!(
                "committed block cursor {after} is outside the available history ({earliest}–{latest})"
            )));
        }
        Ok(latest.min(after.saturating_add(self.limit)))
    }
}

impl<B: RpcBackend> Rpc<B> {
    pub(super) async fn committed_blocks(&self, params: &Params) -> Result<Value, RpcError> {
        let _slot = self
            .feed_requests
            .try_acquire()
            .map_err(|_| RpcError::unavailable("too many pending committed block requests"))?;
        let mut commits = self.backend.committed_heights();
        let mut status = self.backend.status().await?;
        let latest = header_height(status.latest.as_ref());
        let request = PageRequest::parse(params, latest)?;
        if request.after == latest && !request.wait.is_zero() {
            wait_after(&mut commits, request.after, request.wait).await?;
            status = self.backend.status().await?;
        }
        self.committed_page(request, status).await
    }

    async fn committed_page(
        &self,
        request: PageRequest,
        status: NodeStatus,
    ) -> Result<Value, RpcError> {
        let earliest = header_height(status.earliest.as_ref());
        let latest = header_height(status.latest.as_ref());
        let end = request.end(earliest, latest)?;
        let mut blocks = Vec::new();
        for height in (request.after..end).map(|height| height + 1) {
            let block = self.published_block(height).await?;
            let mut item = block.rpc_block(&status.chain_id);
            item["block_results"] = block.rpc_results();
            blocks.push(item);
        }
        Ok(json!({
            "chain_id": status.chain_id,
            "earliest_height": earliest.to_string(),
            "latest_height": latest.to_string(),
            "next_after_height": end.to_string(),
            "blocks": blocks,
        }))
    }

    pub(super) async fn published_block(&self, height: u64) -> Result<Block, RpcError> {
        self.backend
            .block(Some(height))
            .await?
            .ok_or_else(|| RpcError::backend(format!("committed block {height} is unavailable")))
    }
}

async fn wait_after(
    commits: &mut watch::Receiver<u64>,
    after: u64,
    wait: Duration,
) -> Result<(), RpcError> {
    timeout(wait, async {
        while *commits.borrow_and_update() <= after {
            next_commit(commits).await?;
        }
        Ok(())
    })
    .await
    .unwrap_or(Ok(()))
}

pub(super) async fn next_commit(commits: &mut watch::Receiver<u64>) -> Result<(), RpcError> {
    commits
        .changed()
        .await
        .map_err(|_| RpcError::unavailable("committed block notification channel is closed"))
}
