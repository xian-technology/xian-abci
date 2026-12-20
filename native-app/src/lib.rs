//! Experimental replica application. Only the certified restore sequence
//! is supported. A failed operation ends the session and drops staged state.
mod admission;
mod genesis;
mod patches;
mod receipt;
mod store;
mod system;
mod transport;
mod wire {
    include!(concat!(env!("OUT_DIR"), "/xian.malachite.v1.rs"));
}

use anyhow::{Context, Result, bail, ensure};
use genesis::{Genesis, timestamp};
use std::{os::unix::net::UnixListener, path::Path};
use store::Store;
use wire::{request::Value as Request, response::Value as Reply};
use xian_vm_core::{
    VmValue,
    validator::{
        BlockExecutor, BlockMeta, BlockPolicy, StateView, Stop, encode_stored_value, nonce_key,
    },
};

fn valid_ed25519(raw: [u8; 32]) -> bool {
    use curve25519_dalek_ng::{edwards::CompressedEdwardsY, traits::IsIdentity};
    // Same canonical public key requirement as malachite-node/consensus/keys.rs.
    let compressed = CompressedEdwardsY(raw);
    compressed
        .decompress()
        .is_some_and(|p| p.compress() == compressed && !p.is_identity() && p.is_torsion_free())
}

pub fn run(home: &Path) -> Result<()> {
    let mut app = Replica::open(home)?;
    let socket = home.join("replay.sock");
    let listener = UnixListener::bind(&socket)?;
    let (stream, _) = listener.accept()?;
    // One writer, one session. A crash during execution leaves no listener.
    drop(listener);
    std::fs::remove_file(socket)?;
    transport::serve(stream, |request| app.handle(request))
}

struct Replica {
    patches: patches::Inventory,
    chain_id: String,
    store: Store,
}

impl Replica {
    fn open(home: &Path) -> Result<Self> {
        let genesis = Genesis::read(home)?;
        let store = Store::open(&home.join("xian/lmdb"))?;
        let view = store.view();
        genesis.check(store.committed(), admission::strict(&view)?)?;
        admission::policy(&view)?;
        Ok(Self {
            chain_id: genesis.chain_id,
            patches: patches::Inventory::load(&home.join("config/state-patches"))?,
            store,
        })
    }

    fn handle(&mut self, request: Request) -> Result<Reply> {
        match request {
            Request::Info(_) => self.info().map(Reply::Info),
            Request::InitChain(req) => self.init(&req).map(Reply::InitChain),
            Request::ProcessProposal(req) => Ok(Reply::ProcessProposal(self.process(req))),
            Request::FinalizeBlock(req) => self.finalize(req).map(Reply::FinalizeBlock),
            Request::CommitBlock(req) => self.store.commit(&req).map(Reply::CommitBlock),
            _ => bail!("unsupported request during offline replay"),
        }
    }

    fn info(&self) -> Result<wire::ApplicationInfo> {
        let marker = self.store.committed();
        Ok(wire::ApplicationInfo {
            chain_id: self.chain_id.clone(),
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

    fn init(&self, request: &wire::RequestInitChain) -> Result<wire::ResponseInitChain> {
        let parent = self.store.committed();
        let view = self.store.view();
        let validators = system::genesis_validators(&view)?;
        let params = system::consensus_params(
            &view,
            parent.checkpoint.height.try_into()?,
            parent.nanos.try_into()?,
        )?;
        genesis::validate_request(request, &self.chain_id, parent, &validators, &params)?;
        Ok(wire::ResponseInitChain {
            validators,
            app_hash: parent.checkpoint.app_hash.clone(),
            consensus_params: Some(params),
        })
    }

    fn meta(
        &self,
        height: i64,
        hash: &[u8],
        time: Option<prost_types::Timestamp>,
    ) -> Result<BlockMeta> {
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
            chain_id: VmValue::String(self.chain_id.clone()),
        })
    }

    fn process(&self, req: wire::RequestProcessProposal) -> wire::ResponseProcessProposal {
        use wire::response_process_proposal::ProposalStatus;
        let result = self
            .meta(req.height, &req.hash, req.time)
            .and_then(|meta| admission::process(&self.store.view(), &meta, &req.txs));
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
        let policy = admission::policy(&view)?;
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
    for entry in batch {
        let entry = match entry {
            Ok(entry) => entry,
            Err(message) => {
                tx_results.push(receipt::refused(message));
                continue;
            }
        };
        let outcome = executor
            .execute(&entry.tx)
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
        let key = nonce_key(entry.tx.sender());
        let value = encode_stored_value(&VmValue::Int(entry.nonce.into()))
            .map_err(|error| anyhow::anyhow!("{error}"))?;
        overlay.write(&key, Some(value.into()));
    }
    Ok(())
}
