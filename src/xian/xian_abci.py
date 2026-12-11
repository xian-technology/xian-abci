# ruff: noqa: E402
import asyncio
import gc
import importlib
import os
import signal
import sys
import time
from argparse import ArgumentParser
from collections import Counter, OrderedDict
from dataclasses import replace
from pathlib import Path


def _refuse_optimized_python() -> None:
    # Refuse to boot under PYTHONOPTIMIZE / -O. The interpreter strips assert
    # statements and __debug__-guarded blocks; many of those guard
    # consensus-critical invariants (private-method gating, balance/stamp
    # caps, hash-key delimiter and size limits, contract-size cap). A
    # validator running with optimization on would silently diverge from the
    # rest of the network.
    if not __debug__:
        sys.stderr.write(
            "xian-abci refuses to run with PYTHONOPTIMIZE / python -O: "
            "assert statements guard consensus-critical invariants and "
            "stripping them produces divergent state. Re-run without -O.\n"
        )
        sys.exit(2)


def _require_runtime_feature_support(runtime_features: dict) -> None:
    """Refuse to boot a chain whose runtime features this node cannot execute."""
    from xian.runtime_features import (
        RuntimeFeatureUnsupportedError,
        require_runtime_feature_support,
    )

    try:
        require_runtime_feature_support(runtime_features)
    except RuntimeFeatureUnsupportedError as exc:
        sys.stderr.write(f"xian-abci refuses to run: {exc}\n")
        sys.exit(2)


_refuse_optimized_python()

from contracting.local import ContractingClient
from loguru import logger
from xian_accounts import hybrid

from abci import __version__ as software_version
from abci.malachite.v1 import application_pb2 as malachite_wire
from abci.malachite_server import MalachiteApplicationServer
from abci.server import ABCIServer
from abci.utils import get_logger
from tendermint.abci.types_pb2 import (
    ResponseApplySnapshotChunk,
    ResponseListSnapshots,
    ResponseLoadSnapshotChunk,
    ResponseOfferSnapshot,
    ResponseProcessProposal,
)
from xian import malachite_application
from xian.account_registry import validate_persisted_account_policy
from xian.app_logging import (
    build_log_fields,
    configure_logging,
    log_level_includes,
)
from xian.constants import Constants
from xian.evidence_policy import (
    validate_committed_evidence_policy,
    validate_genesis_evidence_policy,
)
from xian.execution_engine import build_vm_runtime
from xian.execution_policy import (
    VM_EXECUTION_MODE,
    current_execution_policy,
    initialize_execution_policy,
    validate_genesis_execution_policy,
    validate_persisted_execution_policy,
)
from xian.fee_policy import (
    FEE_POLICY_KEY,
    TxFeePolicy,
    resolve_chain_fee_policy,
)
from xian.log_safety import error_fields
from xian.mempool_policy import validate_comet_mempool_mode
from xian.methods import (
    check_tx,
    commit,
    echo,
    finalize_block,
    info,
    init_chain,
    prepare_proposal,
    process_proposal,
    query,
)
from xian.metrics import MetricsService
from xian.node_config import validate_node_config
from xian.node_defaults import (
    DEFAULT_ABCI_PROXY_APP,
    DEFAULT_MAX_TX_BYTES,
    DEFAULT_RPC_LADDR,
    RUNTIME_DEFAULTS,
)
from xian.nonce import NonceStorage
from xian.perf import PerfTracker
from xian.processor import TxProcessor
from xian.runtime_features import (
    install_driver_runtime_features,
    require_runtime_feature_support,
    resolve_runtime_features,
)
from xian.services.bds.bds import BDS
from xian.simulator import QuerySimulationService
from xian.snapshot_restore_status import validate_snapshot_restore_complete
from xian.state_root import StateRootCache
from xian.state_sync_policy import validate_comet_state_sync_disabled
from xian.utils.block import (
    get_committed_latest_block,
    reconcile_latest_block,
)
from xian.utils.cometbft import (
    load_genesis_data,
    load_tendermint_config,
    load_xian_config,
    resolve_local_rpc_url,
)
from xian.utils.state_patches import StatePatchManager, resolve_state_patch_dir
from xian.utils.tx import create_transaction_admission_cache
from xian.validators import ValidatorHandler

get_logger("requests").setLevel(30)
get_logger("urllib3").setLevel(30)
get_logger("asyncio").setLevel(30)


def resolve_abci_socket_path(proxy_app: str | None) -> str:
    if proxy_app is None or proxy_app == "":
        return "/tmp/abci.sock"
    if not proxy_app.startswith("unix://"):
        raise ValueError(f"xian-abci only supports unix proxy_app values, got {proxy_app!r}")
    return proxy_app.removeprefix("unix://")


def load_module(module_path, original_module_path):
    """
    Inplace replace of a module with a new one and taking its name.
    """
    try:
        # Replace all functions in the original module with the new modules functions
        module = importlib.import_module(module_path)
        modified_original_module = importlib.import_module(original_module_path)
        for name in dir(module):
            if name.startswith("__"):
                continue
            setattr(modified_original_module, name, getattr(module, name))
        sys.modules[original_module_path] = modified_original_module
        del sys.modules[module_path]
        gc.collect()
        logger.info(f"Loaded module {module_path}")
    except Exception as e:
        raise Exception(f"Failed to load module {module_path}: {e}")


class Xian:
    def __init__(self, constants=Constants(), *, malachite: bool = False):
        self.constants = constants
        self.malachite = malachite
        validate_snapshot_restore_complete(constants.COMETBFT_HOME)
        try:
            self.cometbft_config = {} if malachite else load_tendermint_config(constants)
            self.xian_config = (
                {}
                if malachite and not constants.XIAN_CONFIG.exists()
                else load_xian_config(constants)
            )
            self.genesis = load_genesis_data(constants)
        except Exception as e:
            logger.bind(**error_fields(e)).error("Failed to load node configuration or genesis")
            raise SystemExit(1) from e

        xian_config = self.xian_config
        if malachite:
            # Multiple local applications can share a host. An exporter needs
            # its own explicit listener when enabled on such a node.
            xian_config.setdefault("metrics_enabled", False)
            malachite_application.validate_genesis(self.genesis)
        else:
            validate_comet_state_sync_disabled(self.cometbft_config)
            validate_comet_mempool_mode(self.cometbft_config)
        self.bds_config = validate_node_config(xian_config)
        genesis_accounts = validate_genesis_execution_policy(self.genesis)
        self.strict_accounts = genesis_accounts is not None and genesis_accounts.version == 2
        self.genesis_evidence_policy = validate_genesis_evidence_policy(self.genesis)
        validate_persisted_execution_policy(constants.STORAGE_HOME)
        self.execution_runtime = build_vm_runtime()
        self.execution_mode = self.execution_runtime.mode
        initialize_execution_policy(constants.STORAGE_HOME)
        self.client = ContractingClient(
            vm_profile=VM_EXECUTION_MODE,
            storage_home=constants.STORAGE_HOME,
        )
        try:
            from xian.matrict import persisted_profile

            persisted_profile(self.client.raw_driver, self.genesis)
            validate_persisted_account_policy(
                self.client.raw_driver, genesis_accounts, constants.LATEST_BLOCK_KEY
            )
        except ValueError:
            self.client.close()
            raise
        self._validate_client_evidence_policy()
        latest = reconcile_latest_block(
            self.client.raw_driver,
            constants.STORAGE_HOME,
        )
        try:
            self.runtime_feature_resolution = resolve_runtime_features(
                driver=self.client.raw_driver,
                genesis=self.genesis,
            )
        except ValueError as exc:
            logger.bind(**error_fields(exc)).error("Runtime feature resolution failed")
            raise SystemExit() from exc
        self.runtime_features = install_driver_runtime_features(
            self.client.raw_driver,
            self.runtime_feature_resolution,
        )
        _require_runtime_feature_support(self.runtime_features)
        self.state_root_cache = StateRootCache.from_driver(self.client.raw_driver)
        if malachite:
            try:
                malachite_application.validate_committed_state(
                    latest, self.state_root_cache.root_hash, self.genesis
                )
            except ValueError:
                self.client.close()
                raise
        self.chain_id = self.genesis.get("chain_id", None)
        if self.chain_id is None:
            raise ValueError("No value set for 'chain_id' in genesis block")
        self.transaction_admission_cache = create_transaction_admission_cache(self.chain_id)
        self.profiler = PerfTracker.from_env(
            cometbft_home=constants.COMETBFT_HOME,
            node_name=self.cometbft_config.get("moniker", ""),
            chain_id=self.chain_id,
            execution_mode=self.execution_mode,
        )
        self.validator_handler = ValidatorHandler(self)
        self.nonce_storage = NonceStorage(self.client)
        self._configure_transaction_processing(xian_config)
        try:
            self.tx_fee_policy = resolve_chain_fee_policy(
                committed_value=self.client.raw_driver.value_from_disk(FEE_POLICY_KEY),
                genesis=self.genesis,
            )
        except ValueError as exc:
            logger.bind(**error_fields(exc)).error("Fee policy resolution failed")
            raise SystemExit() from exc
        self.enable_tx_fee = self.tx_fee_policy.charge_fees
        self.simulation_max_chi = xian_config.get(
            "simulation_max_chi", RUNTIME_DEFAULTS.simulation_max_chi
        )
        self.simulator = QuerySimulationService(
            client=self.client,
            execution_runtime=self.execution_runtime,
            get_block_meta=self.committed_block_meta,
            chain_id=self.chain_id,
            enabled=xian_config.get("simulation_enabled", RUNTIME_DEFAULTS.simulation_enabled),
            max_concurrency=xian_config.get(
                "simulation_max_concurrency", RUNTIME_DEFAULTS.simulation_max_concurrency
            ),
            timeout_ms=xian_config.get(
                "simulation_timeout_ms", RUNTIME_DEFAULTS.simulation_timeout_ms
            ),
            max_chi=self.simulation_chi_budget(),
            charge_fees=self.tx_fee_policy.charge_fees,
        )
        self.current_block_meta: dict = None
        self.merkle_root_hash = None
        # FinalizeBlock leaves consensus writes pending until Commit, but
        # CometBFT flushes outstanding CheckTx requests before it calls Commit.
        # Stage those writes outside the live driver so CheckTx can drain
        # against committed state without deadlocking the commit boundary.
        self._state_transition_lock = asyncio.Lock()
        self._pending_commit_driver_state = None
        self.block_committed = asyncio.Event()

        self.bds_enabled = xian_config.get("bds_enabled", RUNTIME_DEFAULTS.bds_enabled)
        if self.bds_config.spool_dir is None:
            self.bds_config = replace(
                self.bds_config,
                spool_dir=str(constants.STORAGE_HOME / "bds-spool"),
            )
        if self.bds_config.rpc_url is None:
            self.bds_config = replace(
                self.bds_config,
                rpc_url=resolve_local_rpc_url(
                    str(self.cometbft_config.get("rpc", {}).get("laddr", DEFAULT_RPC_LADDR))
                ),
            )

        self.pruning_enabled = xian_config.get("pruning_enabled", RUNTIME_DEFAULTS.pruning_enabled)
        # If pruning is enabled, this is the number of blocks to keep history for
        self.blocks_to_keep = xian_config.get("blocks_to_keep", RUNTIME_DEFAULTS.blocks_to_keep)
        self.app_version = 1
        self.metrics_service = MetricsService.from_runtime_settings(self, xian_config)

        if self.genesis.get("abci_genesis", None) is None:
            raise ValueError("No value set for 'abci_genesis' in Tendermint genesis.json")

        self.current_block_rewards = {}
        # CheckTx refusals by error type since the last committed block.
        self.check_tx_rejections = Counter()

        self.state_patch_manager = StatePatchManager(
            self.client.raw_driver,
            chain_id=self.chain_id,
        )
        patch_dir_path = resolve_state_patch_dir(self.constants)

        logger.bind(
            **build_log_fields(
                stage="startup",
                extra={
                    "chain_id": self.chain_id,
                    "node_name": self.cometbft_config.get("moniker", ""),
                    "software_version": software_version,
                    **current_execution_policy(),
                    "execution_mode": self.execution_mode,
                    "bds_enabled": self.bds_enabled,
                    "tx_fee_mode": self.tx_fee_policy.mode,
                    "runtime_features": ",".join(sorted(self.runtime_features)),
                    "runtime_features_source": self.runtime_feature_resolution.source,
                    "simulation_enabled": self.simulator.enabled,
                    "transaction_trace_logging": (self.transaction_trace_logging),
                    "transaction_trace_debug_logging": (self.transaction_trace_debug_logging),
                    "transaction_trace_full_logging": (self.transaction_trace_full_logging),
                },
            )
        ).info("Initialized Xian runtime")

        if patch_dir_path.exists():
            logger.bind(
                **build_log_fields(
                    stage="startup",
                    extra={"state_patch_dir": str(patch_dir_path)},
                )
            ).info("Loading local state patch bundles")
            self.state_patch_manager.load_patches(str(patch_dir_path))
        else:
            logger.bind(
                **build_log_fields(
                    stage="startup",
                    extra={"state_patch_dir": str(patch_dir_path)},
                )
            ).warning("No local state patch bundle directory found")
            self.state_patch_manager.loaded = True

    def _validate_client_evidence_policy(self):
        try:
            validate_committed_evidence_policy(self.client.raw_driver)
        except ValueError:
            self.client.close()
            raise

    def _configure_transaction_processing(self, xian_config):
        try:
            configured_max_tx_bytes = int(
                self.cometbft_config.get("mempool", {}).get(
                    "max_tx_bytes",
                    DEFAULT_MAX_TX_BYTES,
                )
            )
        except (TypeError, ValueError):
            configured_max_tx_bytes = DEFAULT_MAX_TX_BYTES
        self.max_tx_bytes = max(configured_max_tx_bytes, 1)
        hybrid.backend()  # Mandatory verifier on every consensus participant.
        self.account_proof_cache = OrderedDict()
        self.app_log_level = str(
            xian_config.get("app_log_level", RUNTIME_DEFAULTS.app_log_level)
        ).upper()
        self.transaction_trace_logging = xian_config.get(
            "transaction_trace_logging", RUNTIME_DEFAULTS.transaction_trace_logging
        )
        self.transaction_trace_debug_logging = (
            self.transaction_trace_logging and log_level_includes(self.app_log_level, "DEBUG")
        )
        self.transaction_trace_full_logging = self.transaction_trace_logging and log_level_includes(
            self.app_log_level, "TRACE"
        )
        self.tx_processor = TxProcessor(
            client=self.client,
            profiler=self.profiler,
            trace_logging=self.transaction_trace_debug_logging,
        )

    @classmethod
    async def create(cls, constants=Constants(), *, malachite: bool = False):
        self = cls(constants=constants, malachite=malachite)
        if self.bds_enabled:
            self.bds = BDS(self.bds_config, profiler=self.profiler)
        return self

    async def start_runtime(self):
        if self.bds_enabled and hasattr(self, "bds"):
            self.bds.start(
                self.genesis,
                self.state_patch_manager,
                self.block_committed,
                self.committed_block_meta,
                native=self.malachite,
            )
        await self.metrics_service.start()

    def refresh_tx_fee_policy(self) -> TxFeePolicy:
        """Adopt the fee policy in committed state, e.g. after a governed patch."""
        committed_value = self.client.raw_driver.value_from_disk(FEE_POLICY_KEY)
        if committed_value is not None:
            self.tx_fee_policy = TxFeePolicy.from_state(committed_value)
            self.enable_tx_fee = self.tx_fee_policy.charge_fees
            self.simulator.charge_fees = self.tx_fee_policy.charge_fees
            self.simulator.max_chi = self.simulation_chi_budget()
        return self.tx_fee_policy

    def refresh_runtime_features(self) -> dict[str, bool]:
        """Adopt the runtime features in committed state, e.g. after a governed patch.

        Raises ``RuntimeFeatureUnsupportedError`` when this node cannot
        execute them, e.g. after importing a snapshot of a zk-enabled chain
        without the zk verifier.
        """
        resolution = resolve_runtime_features(driver=self.client.raw_driver, genesis=self.genesis)
        require_runtime_feature_support(resolution.features)
        self.runtime_feature_resolution = resolution
        self.runtime_features = install_driver_runtime_features(self.client.raw_driver, resolution)
        return self.runtime_features

    def simulation_chi_budget(self) -> int:
        """Chi a readonly simulation may spend: the chain's tx cap, lowered by an operator cap.

        An estimate above max_tx_chi would describe a transaction CheckTx refuses.
        """
        chain_cap = self.tx_fee_policy.max_tx_chi
        if self.simulation_max_chi is None:
            return chain_cap
        return min(self.simulation_max_chi, chain_cap)

    def committed_block_meta(self) -> dict:
        """Readonly calls use the durable state height/time, not an in-flight block.

        The commit marker's hash is an application root, not the CometBFT
        block hash. Omit it so readonly calls derive their stable query hash.
        """
        latest = get_committed_latest_block(self.client.raw_driver)
        return {"height": latest["height"], "nanos": latest["nanos"], "chain_id": self.chain_id}

    def _stage_pending_commit_driver_state(self):
        if self._pending_commit_driver_state is not None:
            raise RuntimeError("previous block has staged writes that were not committed")

        self._pending_commit_driver_state = self.client.raw_driver.detach_pending_state()

    def _restore_pending_commit_driver_state(self):
        staged_state = self._pending_commit_driver_state
        if staged_state is None:
            return

        self.client.raw_driver.attach_pending_state(staged_state)
        self._pending_commit_driver_state = None

    def _discard_pending_commit_driver_state(self):
        self._pending_commit_driver_state = None
        self.client.raw_driver.rollback()
        self.current_block_meta = None
        self.merkle_root_hash = None
        self.current_block_rewards = {}

    async def echo(self, req):
        """
        Echo a string to test an ABCI client/server implementation
        """
        async with self._state_transition_lock:
            return await echo.echo(self, req)

    async def info(self, req):
        """
        Called every time the application starts
        Return information about the application state.
        """
        res = await info.info(self, req)
        return res

    async def malachite_info(self, req) -> malachite_wire.ApplicationInfo:
        async with self._state_transition_lock:
            return malachite_wire.ApplicationInfo(
                info=await info.info(self, req),
                committed_block_id=malachite_application.committed_block_id(self.client.raw_driver),
            )

    async def init_chain(self, req):
        """Called once upon genesis."""
        async with self._state_transition_lock:
            return await init_chain.init_chain(self, req)

    async def check_tx(self, raw_tx, *, recheck=False):
        """
        Technically optional - not involved in processing blocks.
        Guardian of the mempool: every node runs CheckTx before letting a transaction into its local mempool.
        The transaction may come from an external user or another node
        """
        queued_at = time.perf_counter_ns() if self.profiler.enabled else None
        async with self._state_transition_lock:
            if queued_at is not None:
                self.profiler.observe("check_tx_lock_wait", time.perf_counter_ns() - queued_at)
            return await self._check_tx(raw_tx, recheck=recheck)

    async def _check_tx(self, raw_tx, *, recheck):
        metric = "check_tx_recheck" if recheck else "check_tx_new"
        with self.profiler.scope("check_tx"), self.profiler.scope(metric):
            return await check_tx.check_tx(self, raw_tx)

    async def recheck_decided_batch(self, request) -> malachite_wire.RecheckResult:
        if len(request.transactions) > malachite_application.MAX_RECHECK_TRANSACTIONS:
            raise ValueError("Malachite recheck batch exceeds the transaction limit")
        async with self._state_transition_lock:
            malachite_application.check_parent(self.client.raw_driver, request.checkpoint)
            return malachite_wire.RecheckResult(
                codes=[(await self._check_tx(tx, recheck=True)).code for tx in request.transactions]
            )

    async def finalize_block(self, req):
        """
        Contains the fields of the newly decided block.
        This method is equivalent to the call sequence BeginBlock, [DeliverTx], and EndBlock in the previous version of ABCI.
        """
        async with self._state_transition_lock:
            if self.malachite:
                self._validate_decided_block(req)
            return await self._finalize_block(req)

    def _validate_decided_block(self, req):
        error = malachite_application.block_request_error(self.client.raw_driver, req)
        if error is not None:
            raise ValueError(error)
        if self._pending_commit_driver_state is not None:
            raise ValueError("Malachite block is already finalized and awaiting Commit")

    async def finalize_decided_block(self, request):
        async with self._state_transition_lock:
            malachite_application.check_parent(self.client.raw_driver, request.parent)
            self._validate_decided_block(request.block)
            return await self._finalize_block(request.block)

    async def _finalize_block(self, req):
        self.profiler.start_block(req.height, len(req.txs))
        try:
            with self.profiler.scope("finalize_block", block_scoped=True):
                res = await finalize_block.finalize_block(self, req)
            if self.profiler.enabled and self.transaction_admission_cache is not None:
                self.profiler.set_block_metadata(
                    admission_cache=self.transaction_admission_cache.stats()
                )
            self.profiler.end_block(app_hash=res.app_hash.hex())
            return res
        except Exception as exc:
            self._discard_pending_commit_driver_state()
            self.state_root_cache.rollback()
            self.profiler.end_block(error=f"{type(exc).__name__}: {exc}")
            raise

    async def commit(self):
        """
        Signal the Application to persist the application state. Application is expected to persist its state at the end of this call, before calling ResponseCommit.
        """
        async with self._state_transition_lock:
            return await self._commit()

    async def _commit(self, *, consensus_block_id: str | None = None):
        with self.profiler.scope("commit"):
            response = await commit.commit(self, consensus_block_id=consensus_block_id)
            self.block_committed.set()
            return response

    async def commit_decided_block(self, request) -> malachite_wire.Checkpoint:
        async with self._state_transition_lock:
            checkpoint = malachite_application.expected_commit(self, request)
            if self.current_block_meta is not None:
                await self._commit(consensus_block_id=request.block_id.hex())
            return checkpoint

    async def process_proposal(self, req):
        """
        Contains all information on the proposed block needed to fully execute it.
        """
        async with self._state_transition_lock:
            if self.malachite and malachite_application.block_request_error(
                self.client.raw_driver, req
            ):
                return ResponseProcessProposal(status=ResponseProcessProposal.REJECT)
            with self.profiler.scope("process_proposal"):
                res = await process_proposal.process_proposal(self, req)
        return res

    async def prepare_proposal(self, req):
        """
        RequestPrepareProposal contains a preliminary set of transactions txs that CometBFT retrieved from the mempool, called raw proposal. The Application can modify this set and return a modified set of transactions via ResponsePrepareProposal.txs .
        """
        async with self._state_transition_lock:
            with self.profiler.scope("block_packing"):
                res = await prepare_proposal.prepare_proposal(self, req)
        return res

    async def list_snapshots(self, req):
        del req
        return ResponseListSnapshots()

    async def offer_snapshot(self, req):
        del req
        return ResponseOfferSnapshot(result=ResponseOfferSnapshot.ABORT)

    async def load_snapshot_chunk(self, req):
        del req
        return ResponseLoadSnapshotChunk()

    async def apply_snapshot_chunk(self, req):
        del req
        return ResponseApplySnapshotChunk(result=ResponseApplySnapshotChunk.ABORT)

    async def query(self, req):
        """
        Query the application state
        Request Ex. http://localhost:26657/abci_query?path="path"
        """
        # The query method holds the state-transition lock while it reads node
        # state and releases it before slow work such as readonly simulation.
        return await query.query(self, req)

    async def close(self):
        self.simulator.close()
        await self.metrics_service.close()
        if self.bds_enabled and hasattr(self, "bds"):
            await self.bds.close()
        self.client.close()


def _arguments(argv: list[str] | None):
    parser = ArgumentParser(description="Run the Xian application server.")
    parser.add_argument(
        "--malachite-home", type=Path, help="Home directory for a fresh Malachite node"
    )
    parser.add_argument("--socket", help="Private Unix socket for the Malachite node")
    parser.add_argument(
        "--inspect-malachite-lmdb", type=Path, help="Verify a stopped native application store"
    )
    args = parser.parse_args(argv)
    if args.inspect_malachite_lmdb is not None and (args.malachite_home or args.socket):
        parser.error("--inspect-malachite-lmdb is separate from application server mode")
    if (args.malachite_home is None) != (args.socket is None) or args.socket == "":
        parser.error("--malachite-home and --socket must be used together")
    return args


def main(argv: list[str] | None = None) -> int:
    _refuse_optimized_python()
    args = _arguments(argv)
    if args.inspect_malachite_lmdb is not None:
        import json

        from xian.full_node_store import inspect_malachite_lmdb

        print(json.dumps(inspect_malachite_lmdb(args.inspect_malachite_lmdb)))
        return 0
    malachite = args.malachite_home is not None
    if malachite:
        os.umask(0o077)
    constants = Constants(args.malachite_home)
    configure_logging(constants)

    # Register signal handlers
    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    app = asyncio.run(Xian.create(constants=constants, malachite=malachite))
    socket_path = (
        args.socket
        if malachite
        else resolve_abci_socket_path(
            str(app.cometbft_config.get("proxy_app", DEFAULT_ABCI_PROXY_APP))
        )
    )
    server = MalachiteApplicationServer if malachite else ABCIServer
    return server(
        app=app,
        socket_path=socket_path,
    ).run()


def signal_handler(signum, frame):
    logger.info("Shutting down...")
    logger.remove()
    sys.exit(0)


if __name__ == "__main__":
    raise SystemExit(main())
