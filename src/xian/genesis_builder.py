from __future__ import annotations

import hashlib
import json
import re
import tempfile
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contracting.artifacts import build_contract_artifacts
from contracting.local import BUILTIN_SUBMISSION_SOURCE_PATH
from contracting.runtime_features import normalize_runtime_features
from contracting.storage.driver import Driver
from google.protobuf.timestamp_pb2 import Timestamp
from xian_accounts import Ed25519Account
from xian_runtime_types.encoding import decode_wire_numbers, encode, encode_wire, loads_wire_json
from xian_runtime_types.time import Datetime
from xian_vm_core import execute_tx, schedule_check_genesis, schedule_protocol_for

from xian.account_registry import POLICY_KEY, RegistryPolicy, require_custody, stage_account_genesis
from xian.config_paths import (
    resolve_contracts_dir as resolve_configs_contracts_dir,
)
from xian.evidence_policy import (
    DEFAULT_EVIDENCE_PARAMS,
    EVIDENCE_POLICY_KEY,
    UNBONDING_PERIOD_KEY,
    EvidencePolicy,
    evidence_checkpoint_height,
    evidence_checkpoint_nanos,
    genesis_evidence_policy,
    genesis_time_nanos,
    required_evidence_duration,
    validate_genesis_evidence_policy,
)
from xian.execution_engine import (
    build_vm_runtime,
    vm_call_context,
)
from xian.execution_policy import (
    EXECUTION_POLICY_KEY,
    PUBLIC_SCHEDULE_LIMITS,
    VM_EXECUTION_MODE,
    ScheduleLimits,
    initial_schedule_text,
    schedule_text,
    write_schedule,
)
from xian.fee_policy import (
    CHI_MINIMUMS_KEY,
    CHI_RATE_KEY,
    FEE_POLICY_KEY,
    ChiMinimums,
    TxFeePolicy,
    fee_policy_state,
    validated_chi_rate,
)
from xian.runtime_features import genesis_runtime_feature_entries
from xian.state_root import StateRootCache
from xian.validator_keys import (
    ValidatorSuite,
    consensus_address,
    state_suite,
    validate_genesis_validator_keys,
)

TEMPLATE_ARG_PATTERN = re.compile(r"%%(.*?)%%")
DEFAULT_CONSENSUS_PARAMS = {
    "block": {
        "max_bytes": str(8 * 1024 * 1024),
    },
    "evidence": {key: str(value) for key, value in DEFAULT_EVIDENCE_PARAMS.items()},
    "validator": {
        "pub_key_types": ["ed25519"],
    },
}
GENESIS_DEPLOYER = "sys"
# Who deployed a contract. Every genesis contract names the deployer here.
DEPLOYMENT_RECORDS = (".__developer__", ".__deployer__", ".__initiator__")
DEFAULT_PRESET_GENESIS_PRIVATE_KEY = (
    "1111111111111111111111111111111111111111111111111111111111111111"
)


def hash_state_changes(state_changes: list[dict[str, Any]]) -> str:
    ordered_state_changes = sorted(state_changes, key=lambda item: item["key"])
    digest = hashlib.sha3_256()
    digest.update(encode(ordered_state_changes, vm_profile=VM_EXECUTION_MODE).encode("utf-8"))
    return digest.hexdigest()


def resolve_contracts_dir(contracts_dir: Path | None = None) -> Path:
    if contracts_dir is not None:
        return contracts_dir.resolve()
    return resolve_configs_contracts_dir()


def _check_bundle_keys(pairs):
    seen = set()
    for key, _ in pairs:
        if key in seen:
            raise ValueError(f"duplicate contract bundle key {key!r}")
        seen.add(key)


def load_contract_bundle_config(
    network: str,
    *,
    contracts_dir: Path | None = None,
) -> dict[str, Any]:
    resolved_contracts_dir = resolve_contracts_dir(contracts_dir)
    config_path = resolved_contracts_dir / f"contracts_{network}.json"
    with open(config_path, "r", encoding="utf-8") as handle:
        raw = handle.read()
    # Check keys before the wire decoder collapses repeated custody records.
    json.loads(raw, object_pairs_hook=_check_bundle_keys)
    return loads_wire_json(raw)


def normalize_genesis_time(value: str | None = None) -> str:
    """Normalize an aware ISO timestamp to UTC, or sample the current UTC time."""
    instant = datetime.now(timezone.utc) if value is None else datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("genesis_time must include a timezone")
    utc = instant.astimezone(timezone.utc)
    normalized = utc.isoformat(timespec="microseconds").replace("+00:00", "Z")
    if value is not None:
        nanos = genesis_time_nanos(value) % 1_000_000_000
        if nanos % 1000:
            return utc.isoformat(timespec="seconds").removesuffix("+00:00") + f".{nanos:09d}Z"
    return normalized


def parse_genesis_time(value: str | None = None) -> Datetime:
    """Parse an aware ISO timestamp as the UTC time used by contract constructors."""
    instant = datetime.fromisoformat(normalize_genesis_time(value))
    return Datetime(
        instant.year,
        instant.month,
        instant.day,
        hour=instant.hour,
        minute=instant.minute,
        second=instant.second,
        microsecond=instant.microsecond,
    )


def _stage_native_submission_contract(driver: Driver, *, submission_time: Datetime) -> None:
    source = BUILTIN_SUBMISSION_SOURCE_PATH.read_text(encoding="utf-8")
    artifacts = build_contract_artifacts(
        module_name="submission",
        source=source,
        vm_profile=VM_EXECUTION_MODE,
    )
    driver.set_contract(
        name="submission",
        source=artifacts["source"],
        vm_ir_json=artifacts["vm_ir_json"],
        timestamp=submission_time,
    )


def _deploy_native_genesis_contract(
    *,
    driver: Driver,
    contract_name: str,
    source: str,
    owner: str | None,
    constructor_args: dict[str, Any] | None,
    submission_time: Datetime,
) -> None:
    call = {
        "sender": GENESIS_DEPLOYER,
        "contract_name": "submission",
        "function_name": "submit_contract",
        "kwargs": {
            "name": contract_name,
            "code": source,
            "owner": owner,
            "constructor_args": decode_wire_numbers(constructor_args or {}),
        },
        # Genesis counts as block 0, before the first block of the chain.
        "environment": {"now": submission_time, "block_num": 0},
    }
    # A system call in Rust, unmetered and without fees, staged into the
    # driver's pending state as a block stages it, under the protocol of the
    # staged genesis schedule.
    environment, overlay = driver.committed_storage()
    output = execute_tx(
        environment,
        overlay,
        **{key: call[key] for key in ("sender", "contract_name", "function_name", "kwargs")},
        context=vm_call_context(**call),
        meter=False,
        protected_keys=(EXECUTION_POLICY_KEY,),
        protocol=schedule_protocol_for(schedule_text(driver.get(EXECUTION_POLICY_KEY)), 1),
    )
    if output.status_code != 0:
        raise ValueError(f"Failed to deploy genesis contract {contract_name}: {output.result}")


def _find_validators_contract(contract_config: dict[str, Any]) -> dict[str, Any]:
    for contract in contract_config["contracts"]:
        if contract.get("name") == "validators":
            return contract
    raise ValueError("contract bundle does not define validators seed data")


def render_template_values(value: Any, substitutions: dict[str, str]) -> Any:
    if isinstance(value, str):
        match = TEMPLATE_ARG_PATTERN.search(value)
        if match is None:
            return value
        replacement = substitutions[match.group(1)]
        return value.replace(match.group(0), replacement)

    if isinstance(value, list):
        return [render_template_values(item, substitutions) for item in value]

    if isinstance(value, dict):
        return {key: render_template_values(item, substitutions) for key, item in value.items()}

    return value


def _genesis_contract_name(contract: dict[str, Any], substitutions: dict[str, str]) -> str:
    contract_name = render_template_values(contract["name"], substitutions)
    if contract.get("submit_as") is not None:
        contract_name = render_template_values(contract["submit_as"], substitutions)
    return contract_name


def _bundle_accounts(bundle: dict, policy: dict | None, records: dict | None):
    """The policy, the records and the old addresses that may still enroll."""
    if "account_registry" not in bundle:
        return policy, records, []
    if policy is not None or records is not None:
        raise ValueError("cannot override a bundle account_registry")
    registry = bundle["account_registry"]
    if (
        not isinstance(registry, dict)
        or registry.keys() - {"legacy"} != {"policy", "records"}
        or not isinstance(registry["records"], dict)
    ):
        raise ValueError("bundle account_registry requires policy and records objects")
    listed = registry.get("legacy", [])
    if (
        not isinstance(listed, list)
        or not all(isinstance(address, str) for address in listed)
        or len(set(listed)) != len(listed)
    ):
        raise ValueError("bundle account_registry legacy must be a list of unique addresses")
    if RegistryPolicy.parse(registry["policy"]).version != 2:
        raise ValueError("bundle account_registry requires strict policy v2")
    return registry["policy"], registry["records"], listed


def deploy_bundle_contracts(
    driver: Driver,
    *,
    founder_private_key: str,
    network: str,
    contracts_dir: Path,
    constructor_overrides: dict[str, dict[str, Any]] | None = None,
    runtime_features: dict[str, Any] | None = None,
    matrict_pool_id: str | None = None,
    private_fees: bool = False,
    single_proof_fees: bool = False,
    submission_time: Datetime | None = None,
    fee_policy: dict[str, Any] | None = None,
    account_policy: dict[str, Any] | None = None,
    account_records: dict[str, dict] | None = None,
) -> None:
    """Stage submission and deploy a network bundle's contracts into ``driver``.

    The writes stay pending in the driver so callers can layer further state
    on top before ``finalize_genesis_block`` hashes and signs the result.
    """
    resolved_runtime_features = normalize_runtime_features(runtime_features)
    from xian.matrict import ID, PRIVATE_FEES, SINGLE_PROOF_FEES
    from xian.runtime_features import require_runtime_feature_support

    require_runtime_feature_support(resolved_runtime_features)
    if type(single_proof_fees) is not bool or (single_proof_fees and private_fees is not True):
        raise ValueError("single-proof fees require private fees")
    if type(private_fees) is not bool or (
        private_fees and not resolved_runtime_features.get("matrict")
    ):
        raise ValueError("private fees require an enabled native pool")
    if resolved_runtime_features.get("matrict"):
        if (
            not isinstance(matrict_pool_id, str)
            or not re.fullmatch("[0-9a-f]{64}", matrict_pool_id)
            or matrict_pool_id == "0" * 64
        ):
            raise ValueError("enabled native XIAN pool requires a unique 32-byte pool ID")
        driver.set(ID, matrict_pool_id)
        if private_fees:
            driver.set(PRIVATE_FEES, True)
        if single_proof_fees:
            driver.set(SINGLE_PROOF_FEES, True)
    elif matrict_pool_id is not None:
        raise ValueError("disabled native XIAN pool cannot accept a pool ID")
    resolved_fee_policy = fee_policy_state(fee_policy)
    # Refuses a native runtime of another execution policy.
    build_vm_runtime()
    if submission_time is None:
        submission_time = parse_genesis_time()
    _stage_native_submission_contract(driver, submission_time=submission_time)

    contract_config = load_contract_bundle_config(
        network,
        contracts_dir=contracts_dir,
    )

    policy, records, listed = _bundle_accounts(contract_config, account_policy, account_records)
    write_schedule(driver, initial_schedule_text(bundle_schedule_limits(contract_config)))
    _deploy_bundle_sources(
        driver,
        contract_config,
        contracts_dir,
        founder_private_key,
        constructor_overrides,
        submission_time,
    )

    for entry in genesis_runtime_feature_entries(resolved_runtime_features):
        driver.set(entry["key"], entry["value"])
    minimums = ChiMinimums().to_state()
    TxFeePolicy.from_chain_state(resolved_fee_policy, minimums)
    driver.set(FEE_POLICY_KEY, resolved_fee_policy)
    driver.set(CHI_MINIMUMS_KEY, minimums)
    _require_chi_rate(driver)
    _refuse_deployer_roles(driver)
    stage_account_genesis(driver, policy, records, listed)


def bundle_schedule_limits(bundle: dict) -> ScheduleLimits:
    """The schedule limits a bundle pins (``execution_schedule``), else the public ones."""
    if "execution_schedule" not in bundle:
        return PUBLIC_SCHEDULE_LIMITS
    limits = bundle["execution_schedule"]
    if (
        not isinstance(limits, dict)
        or limits.keys() != {"min_lead_blocks", "cancel_cutoff_blocks"}
        or any(type(value) is not int for value in limits.values())
    ):
        raise ValueError(
            "bundle execution_schedule requires integer min_lead_blocks and cancel_cutoff_blocks"
        )
    return ScheduleLimits(**limits)


def _deploy_bundle_sources(
    driver: Driver,
    contract_config: dict,
    contracts_dir: Path,
    founder_private_key: str,
    constructor_overrides: dict[str, dict[str, Any]] | None,
    submission_time: Datetime,
) -> None:
    wallet = Ed25519Account(founder_private_key)
    substitutions = {
        "founder_privkey": founder_private_key,
        "founder_private_key": founder_private_key,
        "founder_public_key": wallet.public_key,
    }
    extension = contract_config["extension"]

    for contract in contract_config["contracts"]:
        contract_name = _genesis_contract_name(contract, substitutions)

        contract_path = contracts_dir / (
            render_template_values(contract["name"], substitutions) + extension
        )
        code = contract_path.read_text(encoding="utf-8")
        owner = render_template_values(contract.get("owner"), substitutions)
        constructor_args = render_template_values(contract.get("constructor_args"), substitutions)
        override_args = (
            constructor_overrides.get(contract_name) or constructor_overrides.get(contract["name"])
            if constructor_overrides is not None
            else None
        )
        if override_args:
            if constructor_args is None:
                constructor_args = {}
            constructor_args.update(override_args)

        if not driver.has_contract(contract_name):
            _deploy_native_genesis_contract(
                driver=driver,
                contract_name=contract_name,
                source=code,
                owner=owner,
                constructor_args=constructor_args,
                submission_time=submission_time,
            )


def _require_chi_rate(driver: Driver) -> None:
    """Refuse a genesis whose chi rate the node cannot price fees with: it
    would halt on the first paid transaction (``validated_chi_rate``)."""
    try:
        validated_chi_rate(driver.get(CHI_RATE_KEY))
    except ValueError as exc:
        raise ValueError(f"genesis: {exc}") from exc


def _refuse_deployer_roles(driver: Driver) -> None:
    """Refuse a contract that gave its deployer a role or a balance: genesis
    contracts are deployed by "sys", an account nobody can sign for."""
    for key, value in driver.pending_items():
        if key.endswith(DEPLOYMENT_RECORDS):
            continue
        if value == GENESIS_DEPLOYER or GENESIS_DEPLOYER in key.split(":")[1:]:
            raise ValueError(
                f"genesis: {key} belongs to {GENESIS_DEPLOYER!r}, for which nobody can sign; "
                "name an account in the contract's constructor_args"
            )


def _stage_genesis_evidence_policy(driver: Driver, *, nanos: int | None, height: int) -> None:
    explicit_nanos = nanos
    if nanos is None:
        submitted = driver.get("submission.__submitted__")
        nanos = (
            genesis_time_nanos(submitted._datetime.isoformat() + "Z")
            if submitted is not None
            else 0
        )
    configured_days = driver.get(UNBONDING_PERIOD_KEY)
    days = 0 if configured_days is None else configured_days
    policy = EvidencePolicy.seed(days, nanos=nanos, height=height)
    previous_evidence = driver.get(EVIDENCE_POLICY_KEY)
    if previous_evidence is not None:
        policy = EvidencePolicy.from_state(previous_evidence)
        if explicit_nanos is not None and explicit_nanos != policy.growth_start_nanos:
            raise ValueError("explicit genesis time disagrees with existing evidence policy anchor")
        if required_evidence_duration(days) > policy.target_max_age_duration:
            raise ValueError("existing evidence policy does not cover staged unbonding_period_days")
    driver.set(EVIDENCE_POLICY_KEY, policy.to_state())


def finalize_genesis_block(
    driver: Driver,
    *,
    founder_private_key: str | None,
    number: int | str = "0",
    nanos: int | None = None,
) -> dict[str, Any]:
    """Commit pending writes as a signed genesis block.

    An existing evidence record owns its original time; an explicit ``nanos``
    must agree. Without a record, infer omitted time from staged submission
    metadata, or use literal epoch zero for a minimal manually staged state.
    """
    _stage_genesis_evidence_policy(
        driver, nanos=nanos, height=evidence_checkpoint_height({"number": number})
    )
    checkpoint_nanos = EvidencePolicy.from_state(driver.get(EVIDENCE_POLICY_KEY)).growth_start_nanos
    # A bundle staged its schedule; other staged state gets the public one.
    staged_schedule = driver.get(EXECUTION_POLICY_KEY)
    if staged_schedule is None:
        write_schedule(driver, initial_schedule_text())
    else:
        schedule_check_genesis(schedule_text(staged_schedule))
    genesis_block = {
        "hash": "",
        "number": str(number),
        "nanos": checkpoint_nanos,
        "genesis": [],
        "origin": {
            "signature": "",
            "sender": "",
        },
    }

    driver.commit()
    for key, value in driver.items().items():
        genesis_block["genesis"].append({"key": key, "value": value})
    genesis_block["genesis"] = sorted(
        genesis_block["genesis"],
        key=lambda item: item["key"],
    )
    genesis_block["hash"] = StateRootCache.from_driver(driver).root_hash.hex()
    if founder_private_key:
        wallet = Ed25519Account(founder_private_key)
        genesis_block["origin"]["sender"] = wallet.public_key
        genesis_block["origin"]["signature"] = wallet.sign_msg(
            hash_state_changes(genesis_block["genesis"])
        )
    from xian.execution_policy import validate_genesis_execution_policy

    validate_genesis_execution_policy(genesis_block)
    return genesis_block


def _build_genesis_block(
    *,
    founder_private_key: str,
    network: str,
    contracts_dir: Path,
    storage_home: Path,
    constructor_overrides: dict[str, dict[str, Any]] | None = None,
    runtime_features: dict[str, Any] | None = None,
    matrict_pool_id: str | None = None,
    private_fees: bool = False,
    single_proof_fees: bool = False,
    fee_policy: dict[str, Any] | None = None,
    account_policy: dict[str, Any] | None = None,
    account_records: dict[str, dict] | None = None,
    genesis_time: str | None = None,
) -> dict[str, Any]:
    resolved_genesis_time = normalize_genesis_time(genesis_time)
    submission_time = parse_genesis_time(resolved_genesis_time)
    with Driver(vm_profile=VM_EXECUTION_MODE, storage_home=storage_home) as driver:
        # Staged deployment preserves existing contracts and skips their constructors.
        existing, _ = driver.scan_keys_from_disk(limit=1)
        if existing:
            raise ValueError("A fresh genesis build requires an empty storage home")
        deploy_bundle_contracts(
            driver,
            founder_private_key=founder_private_key,
            network=network,
            contracts_dir=contracts_dir,
            constructor_overrides=constructor_overrides,
            runtime_features=runtime_features,
            matrict_pool_id=matrict_pool_id,
            private_fees=private_fees,
            single_proof_fees=single_proof_fees,
            fee_policy=fee_policy,
            submission_time=submission_time,
            account_policy=account_policy,
            account_records=account_records,
        )
        account_policy = driver.get(POLICY_KEY)
        if account_policy is not None and RegistryPolicy.parse(account_policy).version == 2:
            # This signature is historical export metadata. Strict genesis trust
            # comes from independently authenticated genesis bytes.
            founder_private_key = None
        nanos = genesis_time_nanos(resolved_genesis_time)
        return finalize_genesis_block(driver, founder_private_key=founder_private_key, nanos=nanos)


def build_genesis_block(
    *,
    founder_private_key: str,
    network: str = "local",
    contracts_dir: Path | None = None,
    storage_home: Path | None = None,
    constructor_overrides: dict[str, dict[str, Any]] | None = None,
    runtime_features: dict[str, Any] | None = None,
    matrict_pool_id: str | None = None,
    private_fees: bool = False,
    single_proof_fees: bool = False,
    fee_policy: dict[str, Any] | None = None,
    account_policy: dict[str, Any] | None = None,
    account_records: dict[str, dict] | None = None,
    genesis_time: str | None = None,
) -> dict[str, Any]:
    resolved_contracts_dir = resolve_contracts_dir(contracts_dir)

    if storage_home is not None:
        return _build_genesis_block(
            founder_private_key=founder_private_key,
            network=network,
            contracts_dir=resolved_contracts_dir,
            storage_home=storage_home.resolve(),
            constructor_overrides=constructor_overrides,
            runtime_features=runtime_features,
            matrict_pool_id=matrict_pool_id,
            private_fees=private_fees,
            single_proof_fees=single_proof_fees,
            fee_policy=fee_policy,
            account_policy=account_policy,
            account_records=account_records,
            genesis_time=genesis_time,
        )

    with tempfile.TemporaryDirectory() as tmp_dir:
        return _build_genesis_block(
            founder_private_key=founder_private_key,
            network=network,
            contracts_dir=resolved_contracts_dir,
            storage_home=Path(tmp_dir),
            constructor_overrides=constructor_overrides,
            runtime_features=runtime_features,
            matrict_pool_id=matrict_pool_id,
            private_fees=private_fees,
            single_proof_fees=single_proof_fees,
            fee_policy=fee_policy,
            account_policy=account_policy,
            account_records=account_records,
            genesis_time=genesis_time,
        )


def build_validator_genesis_entry_from_public_key(
    *,
    public_key_hex: str,
    power: int | str = 10,
    name: str = "",
    key_type: str = "ed25519",
) -> dict[str, Any]:
    suite = ValidatorSuite.from_name(key_type)
    raw = suite.decode_hex(public_key_hex)
    return {
        "address": consensus_address(raw).hex().upper(),
        "pub_key": suite.json_key(raw),
        "power": str(power),
        "name": name,
    }


def _local_validator_entry(validator: dict[str, Any]) -> dict[str, Any]:
    name = validator.get("name", "")
    power = validator.get("power", 10)
    return build_validator_genesis_entry_from_public_key(
        public_key_hex=validator["validator_public_key_hex"],
        key_type=validator.get("validator_key_type", "ed25519"),
        power=power,
        name=name,
    )


def derive_genesis_validators_from_bundle(
    *,
    network: str,
    contracts_dir: Path | None = None,
    validator_power: int | str | None = None,
) -> list[dict[str, Any]]:
    contract_config = load_contract_bundle_config(
        network,
        contracts_dir=contracts_dir,
    )
    validators_contract = _find_validators_contract(contract_config)
    constructor_args = validators_contract.get("constructor_args") or {}
    genesis_nodes = constructor_args.get("genesis_nodes")
    if not isinstance(genesis_nodes, list) or not genesis_nodes:
        raise ValueError("contract bundle validators seed data must define genesis_nodes")

    configured_powers = constructor_args.get("genesis_powers") or {}
    default_node_power = constructor_args.get("default_node_power", 10)

    configured_keys = constructor_args.get("genesis_consensus_keys")
    suite = ValidatorSuite.ML_DSA_65 if configured_keys is not None else ValidatorSuite.ED25519
    return [
        build_validator_genesis_entry_from_public_key(
            public_key_hex=(member if suite is ValidatorSuite.ED25519 else configured_keys[member]),
            key_type=suite.key_type,
            power=(
                validator_power
                if validator_power is not None
                else configured_powers.get(member, default_node_power)
            ),
        )
        for member in genesis_nodes
    ]


def _require_fresh_genesis(abci_genesis: dict[str, Any]) -> None:
    if evidence_checkpoint_height(abci_genesis) != 0:
        raise ValueError("Malachite requires a fresh genesis at application height zero")


def build_network_genesis(
    *,
    chain_id: str,
    abci_genesis: dict[str, Any],
    validators: list[dict[str, Any]] | None = None,
    genesis_time: str | None = None,
) -> dict[str, Any]:
    _require_fresh_genesis(abci_genesis)
    evidence_policy = genesis_evidence_policy(abci_genesis)
    if genesis_time is None:
        timestamp = Timestamp()
        timestamp.FromNanoseconds(evidence_checkpoint_nanos(abci_genesis, evidence_policy))
        genesis_time = timestamp.ToJsonString()
    resolved_genesis_time = normalize_genesis_time(genesis_time)
    consensus_params = deepcopy(DEFAULT_CONSENSUS_PARAMS)
    state = {entry["key"]: entry["value"] for entry in abci_genesis["genesis"]}
    consensus_params["validator"] = {"pub_key_types": [state_suite(state.get).key_type]}
    consensus_params["evidence"] = evidence_policy.consensus_json(
        nanos=genesis_time_nanos(resolved_genesis_time),
        height=0,
    )

    genesis = {
        "genesis_time": resolved_genesis_time,
        "chain_id": chain_id,
        "initial_height": "1",
        "consensus_params": consensus_params,
        "validators": validators or [],
        "app_hash": str(abci_genesis.get("hash", "")),
        "abci_genesis": abci_genesis,
    }
    validate_genesis_evidence_policy(genesis)
    validate_genesis_validator_keys(genesis)
    return genesis


def build_single_validator_genesis(
    *,
    chain_id: str,
    validator_public_key_hex: str,
    validator_key_type: str = "ed25519",
    founder_private_key: str,
    network: str = "local",
    validator_name: str = "",
    validator_power: int | str = 10,
    registration_fee: int = 100000,
    contracts_dir: Path | None = None,
    runtime_features: dict[str, Any] | None = None,
    matrict_pool_id: str | None = None,
    private_fees: bool = False,
    single_proof_fees: bool = False,
    fee_policy: dict[str, Any] | None = None,
    account_policy: dict[str, Any] | None = None,
    account_records: dict[str, dict] | None = None,
    genesis_time: str | None = None,
) -> dict[str, Any]:
    founder_wallet = Ed25519Account(founder_private_key)
    return build_local_network_genesis(
        chain_id=chain_id,
        founder_private_key=founder_private_key,
        validators=[
            {
                "account_public_key": founder_wallet.public_key,
                "name": validator_name,
                "power": validator_power,
                "validator_public_key_hex": validator_public_key_hex,
                "validator_key_type": validator_key_type,
            }
        ],
        network=network,
        registration_fee=registration_fee,
        contracts_dir=contracts_dir,
        runtime_features=runtime_features,
        matrict_pool_id=matrict_pool_id,
        private_fees=private_fees,
        single_proof_fees=single_proof_fees,
        fee_policy=fee_policy,
        account_policy=account_policy,
        account_records=account_records,
        genesis_time=genesis_time,
    )


def _local_validator_seed(
    validators: list[dict[str, Any]],
    seeded_args: dict[str, Any],
    registration_fee: int,
    *,
    founder: str,
    strict_accounts: bool,
    account_records: dict[str, dict] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    nodes = []
    entries = []
    powers = {}
    reward_keys = {}
    for validator in validators:
        member = validator["account_public_key"]
        entry = _local_validator_entry(validator)
        nodes.append(member)
        entries.append(entry)
        powers[member] = int(entry["power"])
        reward_keys[member] = validator.get("reward_key") or member
    if strict_accounts:
        require_custody([founder, *nodes, *reward_keys.values()], account_records or {})
    overrides = {"genesis_nodes": nodes, "genesis_registration_fee": registration_fee}
    # The standard local bundle sets power_mode and leaves both optional
    # maps empty. Minimal test contracts can accept just the two base args.
    if "power_mode" in seeded_args or "genesis_powers" in seeded_args:
        overrides["genesis_powers"] = powers
    if "power_mode" in seeded_args or "genesis_reward_keys" in seeded_args:
        overrides["genesis_reward_keys"] = reward_keys
    return entries, overrides


def _local_currency_args(bundle: dict, founder: str) -> dict:
    """Redirect only the designated preset allocation on a fresh localnet."""
    for contract in bundle["contracts"]:
        if contract["name"] != "currency" or "local_founder_account" not in contract:
            continue
        preset = contract["local_founder_account"]
        balances = contract["constructor_args"]["initial_balances"].copy()
        if preset not in balances:
            raise ValueError("Missing local founder allocation in currency.initial_balances")
        amount = balances.pop(preset)
        if founder in balances:
            raise ValueError("Duplicate founder allocation in currency.initial_balances")
        balances[founder] = amount
        return {"initial_balances": balances}
    return {}


def _local_founder_roles(bundle: dict, founder: str) -> dict[str, dict[str, str]]:
    """The preset founder's roles, such as managing a registry, on a fresh localnet."""
    presets = [
        contract["local_founder_account"]
        for contract in bundle["contracts"]
        if "local_founder_account" in contract
    ]
    return {
        contract["name"]: {name: founder for name, value in args.items() if value in presets}
        for contract in bundle["contracts"]
        if (args := contract.get("constructor_args"))
    }


def build_local_network_genesis(
    *,
    chain_id: str,
    founder_private_key: str,
    validators: list[dict[str, Any]],
    network: str = "local",
    registration_fee: int = 100000,
    contracts_dir: Path | None = None,
    runtime_features: dict[str, Any] | None = None,
    matrict_pool_id: str | None = None,
    private_fees: bool = False,
    single_proof_fees: bool = False,
    fee_policy: dict[str, Any] | None = None,
    account_policy: dict[str, Any] | None = None,
    account_records: dict[str, dict] | None = None,
    validator_constructor_overrides: dict[str, Any] | None = None,
    genesis_time: str | None = None,
) -> dict[str, Any]:
    if not validators:
        raise ValueError("at least one validator is required")
    resolved_genesis_time = normalize_genesis_time(genesis_time)

    contract_config = load_contract_bundle_config(
        network,
        contracts_dir=contracts_dir,
    )
    validators_contract = _find_validators_contract(contract_config)
    seeded_validator_args = validators_contract.get("constructor_args") or {}
    founder_wallet = Ed25519Account(founder_private_key)
    strict_accounts = (
        account_policy is not None and RegistryPolicy.parse(account_policy).version == 2
    )
    validator_entries, validator_overrides = _local_validator_seed(
        validators,
        seeded_validator_args,
        registration_fee,
        founder=founder_wallet.public_key,
        strict_accounts=strict_accounts,
        account_records=account_records,
    )
    genesis_nodes = validator_overrides["genesis_nodes"]
    if validator_constructor_overrides:
        validator_overrides.update(validator_constructor_overrides)
    public_keys = [entry["pub_key"] for entry in validator_entries]
    suites = {ValidatorSuite.from_json_key(key) for key in public_keys}
    if len(suites) != 1:
        raise ValueError("genesis must allow exactly one validator key type")
    suite = suites.pop()
    if strict_accounts and suite is not ValidatorSuite.ML_DSA_65:
        raise ValueError("strict genesis requires ML-DSA-65 validators")
    if suite is ValidatorSuite.ML_DSA_65:
        validator_overrides.update(
            genesis_consensus_keys={
                member: suite.decode_json(key).hex()
                for member, key in zip(genesis_nodes, public_keys, strict=True)
            },
        )
    abci_genesis = build_genesis_block(
        founder_private_key=founder_private_key,
        network=network,
        contracts_dir=contracts_dir,
        constructor_overrides={
            **_local_founder_roles(contract_config, founder_wallet.public_key),
            "currency": _local_currency_args(contract_config, founder_wallet.public_key),
            "foundation": {"vk": founder_wallet.public_key},
            "validators": dict(validator_overrides),
        },
        runtime_features=runtime_features,
        matrict_pool_id=matrict_pool_id,
        private_fees=private_fees,
        single_proof_fees=single_proof_fees,
        fee_policy=fee_policy,
        account_policy=account_policy,
        account_records=account_records,
        genesis_time=resolved_genesis_time,
    )
    return build_network_genesis(
        chain_id=chain_id,
        abci_genesis=abci_genesis,
        validators=validator_entries,
        genesis_time=resolved_genesis_time,
    )


def build_bundle_network_genesis(
    *,
    chain_id: str,
    network: str,
    contracts_dir: Path | None = None,
    genesis_time: str | None = None,
    runtime_features: dict[str, Any] | None = None,
    matrict_pool_id: str | None = None,
    private_fees: bool = False,
    single_proof_fees: bool = False,
    fee_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if genesis_time is None:
        # Operators build a shared bundle network's genesis independently, so
        # sampling each operator's clock would give every node another chain.
        raise ValueError("bundle network genesis requires an explicit genesis_time")
    resolved_genesis_time = normalize_genesis_time(genesis_time)
    abci_genesis = build_genesis_block(
        founder_private_key=DEFAULT_PRESET_GENESIS_PRIVATE_KEY,
        network=network,
        contracts_dir=contracts_dir,
        runtime_features=runtime_features,
        matrict_pool_id=matrict_pool_id,
        private_fees=private_fees,
        single_proof_fees=single_proof_fees,
        fee_policy=fee_policy,
        genesis_time=resolved_genesis_time,
    )
    abci_genesis["origin"] = {"sender": "", "signature": ""}
    return build_network_genesis(
        chain_id=chain_id,
        abci_genesis=abci_genesis,
        validators=derive_genesis_validators_from_bundle(
            network=network,
            contracts_dir=contracts_dir,
        ),
        genesis_time=resolved_genesis_time,
    )


def write_genesis_block(path: Path, genesis_block: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(encode_wire(genesis_block, vm_profile=VM_EXECUTION_MODE))


def update_network_genesis(genesis_path: Path, *, abci_genesis: dict[str, Any]) -> None:
    with open(genesis_path, "r", encoding="utf-8") as handle:
        network_genesis = loads_wire_json(handle.read())

    _require_fresh_genesis(abci_genesis)
    network_genesis["abci_genesis"] = abci_genesis
    network_genesis["initial_height"] = "1"
    network_genesis["app_hash"] = str(abci_genesis.get("hash", ""))
    network_genesis.setdefault("consensus_params", deepcopy(DEFAULT_CONSENSUS_PARAMS))[
        "evidence"
    ] = genesis_evidence_policy(abci_genesis).consensus_json(
        nanos=genesis_time_nanos(network_genesis["genesis_time"]),
        height=0,
    )

    validate_genesis_evidence_policy(network_genesis)
    validate_genesis_validator_keys(network_genesis)
    with open(genesis_path, "w", encoding="utf-8") as handle:
        handle.write(encode_wire(network_genesis, vm_profile=VM_EXECUTION_MODE))
