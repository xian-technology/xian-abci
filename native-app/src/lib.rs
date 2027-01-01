//! Experimental offline replica for certified restore and proposal rehearsal.
mod admission;
mod genesis;
pub mod inspection;
mod matrict;
mod patches;
pub mod protocol;
mod query;
mod receipt;
mod store;
mod system;
mod transport;
mod wire {
    include!(concat!(env!("OUT_DIR"), "/xian.malachite.v1.rs"));
}

use anyhow::{Context, Result, bail, ensure};
use genesis::{Genesis, timestamp};
pub use genesis::{check_home, create, prepare_snapshot};
use std::{os::unix::net::UnixListener, path::Path, sync::Arc};
use store::Store;
use wire::{request::Value as Request, response::Value as Reply};
use xian_vm_core::{
    VmValue,
    validator::{
        BlockExecutor, BlockMeta, BlockPolicy, StateView, Stop, encode_stored_value, nonce_key,
    },
};

/// `xian-replay --version`: the build and the protocols it implements. A
/// release build lists `supported_protocols: [1]` and no test protocols.
pub fn version() -> String {
    use xian_vm_core::protocols::{PROTOCOL_STOP_EXIT_CODE, newest_release, protocol_ids};
    let list = |ids: Vec<u32>| {
        let ids: Vec<_> = ids.iter().map(u32::to_string).collect();
        format!("[{}]", ids.join(", "))
    };
    format!(
        "xian-replay {}\nsupported_protocols: {}\ntest_protocols: {}\n\
         newest_release_protocol: {}\nprotocol_stop_exit_code: {PROTOCOL_STOP_EXIT_CODE}\n",
        env!("XIAN_ABCI_VERSION"),
        list(protocol_ids(|_| true)),
        list(protocol_ids(|protocol| protocol.test)),
        newest_release().id,
    )
}

fn valid_ed25519(raw: [u8; 32]) -> bool {
    use curve25519_dalek_ng::{edwards::CompressedEdwardsY, traits::IsIdentity};
    // Same canonical public key requirement as malachite-node/consensus/keys.rs.
    let compressed = CompressedEdwardsY(raw);
    compressed
        .decompress()
        .is_some_and(|p| p.compress() == compressed && !p.is_identity() && p.is_torsion_free())
}

// The private store lock must be held before removing a stale socket.
fn listen(home: &Path) -> Result<UnixListener> {
    use std::os::unix::fs::FileTypeExt;
    let socket = home.join("replay.sock");
    if socket
        .symlink_metadata()
        .is_ok_and(|m| m.file_type().is_socket())
    {
        std::fs::remove_file(&socket)?;
    }
    Ok(UnixListener::bind(socket)?)
}

/// Tie the lifetime of the admission connection to one consensus session.
pub fn serve(home: &Path) -> Result<()> {
    let mut app = Replica::open(home)?;
    let listener = listen(home)?;
    let chain = app.genesis.chain_id.clone();
    let strict = app.genesis.strict_accounts();
    let env = Arc::new(app.store.committed_store().clone());
    let result = transport::serve_pair(
        listener,
        |tx| {
            let view = StateView::new(env.clone(), Default::default());
            check_tx(&view, &chain, strict, tx)
        },
        |request| app.dispatch(request),
    );
    std::fs::remove_file(home.join("replay.sock"))?;
    result
}

fn check_tx(
    view: &StateView,
    chain: &str,
    strict: bool,
    tx: &[u8],
) -> Result<wire::ResponseCheckTx> {
    admission::Batch::for_chain(view, chain)?.check_tx(tx, strict)
}

pub fn run(home: &Path) -> Result<()> {
    let mut app = Replica::open(home)?;
    let listener = listen(home)?;
    let (stream, _) = listener.accept()?;
    // One writer, one session. A crash during execution leaves no listener.
    drop(listener);
    std::fs::remove_file(home.join("replay.sock"))?;
    transport::serve(stream, |request| app.handle(request))
}

struct Replica {
    simulations: query::Workers,
    patches: patches::Inventory,
    genesis: Genesis,
    store: Store,
    notice: protocol::Notice,
}

impl Replica {
    fn open(home: &Path) -> Result<Self> {
        let mut genesis = Genesis::read(home)?;
        let store = Store::open(&home.join("xian/lmdb"))?;
        // Refuse a height this build cannot run before opening any socket.
        if store.initialized() {
            let view = store.view();
            genesis.check_identity(&view)?;
            genesis.check(store.committed(), admission::strict(&view)?)?;
            admission::policy(&view, store.committed().checkpoint.height + 1)?;
        } else if let Some(schedule) = genesis.schedule()? {
            protocol::runnable(&schedule, 0)?;
        }
        let view = store.view();
        let patches = patches::Inventory::load(&home.join("config/state-patches"), |id| {
            patches::applied(&view, id)
        })?;
        drop(view);
        Ok(Self {
            simulations: Default::default(),
            genesis,
            patches,
            store,
            notice: Default::default(),
        })
    }

    fn dispatch(&mut self, request: Request) -> Result<transport::Dispatch> {
        if let Request::Query(req) = request {
            return Ok(query::query(self, &req));
        }
        self.handle(request).map(transport::Dispatch::Ready)
    }

    fn handle(&mut self, request: Request) -> Result<Reply> {
        match request {
            Request::InitChain(req) => self
                .genesis
                .initialize(&mut self.store, &req)
                .map(Reply::InitChain),
            Request::FinalizeBlock(req) => self.finalize(req).map(Reply::FinalizeBlock),
            Request::CommitBlock(req) => self.commit(&req).map(Reply::CommitBlock),
            other => self.read(other),
        }
    }

    fn read(&self, request: Request) -> Result<Reply> {
        match request {
            Request::Info(_) => self.info().map(Reply::Info),
            Request::CheckTx(req) => check_tx(
                &self.store.view(),
                &self.genesis.chain_id,
                self.genesis.strict_accounts(),
                &req.tx,
            )
            .map(Reply::CheckTx),
            Request::RecheckBatch(req) => self.recheck(req),
            Request::PrepareProposal(req) => {
                admission::Batch::for_chain(&self.store.view(), &self.genesis.chain_id)?
                    .select(req.txs, req.max_tx_bytes, &req.hold)
                    .map(|txs| Reply::PrepareProposal(wire::ResponsePrepareProposal { txs }))
            }
            Request::ProcessProposal(req) => Ok(Reply::ProcessProposal(self.process(req))),
            _ => bail!("unsupported request during offline replay"),
        }
    }

    /// Persist the block, then stop when this build cannot run the next
    /// height. The stop replaces the reply; a restart refuses the same way.
    fn commit(&mut self, req: &wire::CommitBlock) -> Result<wire::Checkpoint> {
        let checkpoint = self.store.commit(req)?;
        let schedule = protocol::committed(&self.store.view())?;
        let status = protocol::runnable(&schedule, checkpoint.height)?;
        if let Some(warning) = self.notice.due(&status) {
            eprintln!("WARNING {warning}");
        }
        Ok(checkpoint)
    }

    fn recheck(&self, req: wire::RecheckBatch) -> Result<Reply> {
        if req.transactions.len() > 16 {
            return Ok(Reply::Error(
                "Malachite recheck batch exceeds the transaction limit".into(),
            ));
        }
        let parent = &self.store.committed().checkpoint;
        if parent.app_hash.len() != 32 || req.checkpoint.as_ref() != Some(parent) {
            return Ok(Reply::Error(
                "Malachite checkpoint disagrees with committed application state".into(),
            ));
        }
        let view = self.store.view();
        let batch = admission::Batch::for_chain(&view, &self.genesis.chain_id)?;
        let strict = self.genesis.strict_accounts();
        let codes = req
            .transactions
            .iter()
            .map(|tx| Ok(batch.check_tx(tx, strict)?.code))
            .collect::<Result<_>>()?;
        Ok(Reply::RecheckBatch(wire::RecheckResult { codes }))
    }

    fn info(&self) -> Result<wire::ApplicationInfo> {
        let marker = self.store.committed();
        Ok(wire::ApplicationInfo {
            chain_id: self.genesis.chain_id.clone(),
            committed_block_id: marker.block_id.clone(),
            time_nanos: marker.nanos,
            info: Some(wire::ResponseInfo {
                last_block_height: marker.checkpoint.height.try_into()?,
                last_block_app_hash: marker.checkpoint.app_hash.clone(),
                app_version: 1,
                version: env!("XIAN_ABCI_VERSION").into(),
                ..Default::default()
            }),
        })
    }

    fn meta(
        &self,
        height: i64,
        hash: &[u8],
        time: Option<prost_types::Timestamp>,
    ) -> Result<BlockMeta> {
        // ProcessProposal converts block errors into REJECT. A failed
        // FinalizeBlock instead ends the private session.
        ensure!(self.store.initialized(), "block received before InitChain");
        let parent = self.store.committed();
        ensure!(
            height > 0 && u64::try_from(height - 1)? == parent.checkpoint.height,
            "unexpected block height"
        );
        ensure!(hash.len() == 32, "invalid block ID");
        let nanos = timestamp(time)?;
        ensure!(
            u64::try_from(nanos)? > parent.nanos,
            "block time must advance"
        );
        Ok(BlockMeta {
            height: VmValue::Int(height.into()),
            hash: VmValue::String(hex::encode(hash)),
            nanos,
            chain_id: VmValue::String(self.genesis.chain_id.clone()),
        })
    }

    fn process(&self, req: wire::RequestProcessProposal) -> wire::ResponseProcessProposal {
        use wire::response_process_proposal::ProposalStatus;
        let result = self.meta(req.height, &req.hash, req.time).and_then(|meta| {
            let view = self.store.view();
            protocol::protocol_for(&protocol::committed(&view)?, req.height.try_into()?)?;
            admission::process(&view, &meta, &req.txs)
        });
        let status = match result {
            Ok(()) => ProposalStatus::Accept,
            Err(error) => {
                eprintln!("proposal at height {} rejected: {error:#}", req.height);
                ProposalStatus::Reject
            }
        };
        wire::ResponseProcessProposal {
            status: status.into(),
        }
    }

    fn finalize(&mut self, request: wire::FinalizeBlock) -> Result<wire::ResponseFinalizeBlock> {
        let parent = self.store.committed();
        ensure!(
            request.parent.as_ref() == Some(&parent.checkpoint),
            "wrong parent checkpoint"
        );
        let block = request.block.context("missing block")?;
        let meta = self.meta(block.height, &block.hash, block.time)?;
        let view = self.store.view();
        // A height this build cannot run stops before executing anything.
        let policy = admission::policy(&view, block.height.try_into()?)?;
        let mut result = self.execute(&view, &meta, &block, &policy)?;
        let point = self
            .store
            .stage(view, &block.hash, meta.nanos.try_into()?)?;
        result.app_hash = point.app_hash;
        Ok(result)
    }

    fn execute(
        &self,
        view: &StateView,
        meta: &BlockMeta,
        block: &wire::RequestFinalizeBlock,
        policy: &BlockPolicy,
    ) -> Result<wire::ResponseFinalizeBlock> {
        let parent = self.store.committed();
        let mut services = system::before(view, meta, block, parent.nanos.try_into()?, policy)?;
        // Admission always sees committed policy and nonces. Execution also
        // sees this block's system writes and earlier paid transactions.
        let batch = admission::admit(&self.store.view(), meta, &block.txs)?;
        let tx_results = execute_batch(
            BlockExecutor::new(view.clone(), policy.clone()),
            meta,
            &batch,
            &mut services,
        )?;
        stage_nonces(view, batch)?;
        let (validator_updates, params) = services.after(&self.patches)?;
        Ok(wire::ResponseFinalizeBlock {
            events: receipt::system(view)?,
            tx_results,
            validator_updates,
            consensus_param_updates: Some(params),
            ..Default::default()
        })
    }
}

fn execute_batch(
    executor: BlockExecutor,
    meta: &BlockMeta,
    batch: &[admission::Entry],
    services: &mut system::System<'_>,
) -> Result<Vec<wire::ExecTxResult>> {
    let mut tx_results = Vec::with_capacity(batch.len());
    for (index, entry) in batch.iter().enumerate() {
        let entry = match entry {
            Ok(entry) => entry,
            Err(message) => {
                tx_results.push(receipt::refused(message));
                continue;
            }
        };
        let next = batch
            .get(index + 1)
            .and_then(|row| row.as_ref().ok())
            .map(|row| &row.tx);
        let outcome = executor
            .execute_with_next(&entry.tx, next)
            .map_err(|Stop::Fault(message)| anyhow::Error::msg(message))?;
        services.observe(&outcome)?;
        tx_results.push(receipt::paid(&entry.document, meta, &outcome)?);
    }
    Ok(tx_results)
}

fn stage_nonces(view: &StateView, batch: Vec<admission::Entry>) -> Result<()> {
    let mut overlay = view
        .overlay()
        .lock()
        .map_err(|_| anyhow::anyhow!("poisoned overlay"))?;
    for entry in batch.into_iter().flatten() {
        if entry.document["metadata"].get("private_fee_v1").is_some() {
            continue;
        }
        let key = nonce_key(entry.tx.sender());
        let value = encode_stored_value(&VmValue::Int(entry.nonce.into()))
            .map_err(|error| anyhow::anyhow!("{error}"))?;
        overlay.write(&key, Some(value.into()));
    }
    Ok(())
}

#[cfg(test)]
mod version_tests {
    #[test]
    fn version_lists_the_protocols_of_this_build() {
        let text = super::version();
        assert!(text.starts_with("xian-replay "), "{text}");
        let lines: Vec<_> = text.lines().skip(1).collect();
        #[cfg(not(feature = "test-protocols"))]
        let expected = ["supported_protocols: [1]", "test_protocols: []"];
        #[cfg(feature = "test-protocols")]
        let expected = ["supported_protocols: [1, 2]", "test_protocols: [2]"];
        assert_eq!(lines[..2], expected);
        assert_eq!(
            lines[2..],
            ["newest_release_protocol: 1", "protocol_stop_exit_code: 86"]
        );
    }
}
