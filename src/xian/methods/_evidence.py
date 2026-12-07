"""
Validator-evidence handling for ``finalize_block``.

Factored out of ``finalize_block.py`` so the evidence / slashing path can be
reasoned about in isolation. The module is private to the ``xian.methods``
package (underscore prefix) — callers should go through
``finalize_block.finalize_block``.
"""

import hashlib

from loguru import logger

from tendermint.abci.types_pb2 import MisbehaviorType
from xian.app_logging import build_log_fields
from xian.evidence_policy import EVIDENCE_POLICY_KEY, EvidencePolicy
from xian.utils.block import get_committed_latest_block
from xian.validator_keys import ADDRESS_PREFIX, consensus_address

SYSTEM_EVIDENCE_SENDER = "__evidence_penalty_driver__"
MISBEHAVIOR_TYPE_NAMES = {
    1: "DUPLICATE_VOTE",
    2: "LIGHT_CLIENT_ATTACK",
}


def _member_address(suite, member, read) -> bytes | None:
    try:
        return consensus_address(suite.member_key(member, read))
    except ValueError:
        return None


def active_validator_keys_by_address(self) -> dict[bytes, str]:
    """Liveness resolves only the bounded active set, never lifetime history."""
    read = self.client.raw_driver.get
    suite = self.validator_handler.suite
    keys = {}
    for member in read("validators.active_validators") or []:
        address = _member_address(suite, member, read)
        if address is not None:
            keys[address] = member
    return keys


def _resolve_misbehaving_validator_key(self, validator_address: bytes) -> str | None:
    if len(validator_address) != 20:
        return None
    read = self.client.raw_driver.get
    member = read(ADDRESS_PREFIX + validator_address.hex())
    return (
        member
        if _member_address(self.validator_handler.suite, member, read) == validator_address
        else None
    )


def _misbehavior_type_name(raw_type: int) -> str | None:
    return MISBEHAVIOR_TYPE_NAMES.get(int(raw_type))


def _misbehavior_evidence_id(misbehavior, validator_key: str) -> str:
    evidence_time = getattr(misbehavior, "time", None)
    seconds = getattr(evidence_time, "seconds", 0)
    nanos = getattr(evidence_time, "nanos", 0)
    validator_address = bytes(getattr(misbehavior.validator, "address", b""))
    raw_evidence_id = (
        f"{_misbehavior_type_name(misbehavior.type)}:{validator_key}:"
        f"{validator_address.hex()}:{misbehavior.height}:"
        f"{seconds}:{nanos}:{misbehavior.total_voting_power}"
    )
    return hashlib.sha256(raw_evidence_id.encode("utf-8")).hexdigest()


def _unexpired_native_evidence(self, entries):
    driver = self.client.raw_driver
    parent = get_committed_latest_block(driver)
    policy = EvidencePolicy.from_state(driver.value_from_disk(EVIDENCE_POLICY_KEY))
    limits = policy.effective_limits(nanos=parent["nanos"], height=parent["height"])
    for evidence in entries:
        if evidence.type != MisbehaviorType.DUPLICATE_VOTE or not evidence.HasField("time"):
            continue
        age_blocks = parent["height"] - evidence.height
        age_nanos = parent["nanos"] - evidence.time.ToNanoseconds()
        # Evidence remains live until both committed limits have elapsed.
        if (
            0 < evidence.height <= parent["height"]
            and age_nanos >= 0
            and (
                age_blocks <= limits["max_age_num_blocks"]
                or age_nanos <= limits["max_age_duration"]
            )
        ):
            yield evidence


def maybe_apply_evidence_penalties(self, req, *, height: int) -> bool:
    """
    Apply slashing penalties for any validator misbehavior recorded in the
    ABCI FinalizeBlock request. Returns True if any penalty wrote state.
    """
    misbehavior_entries = list(getattr(req, "misbehavior", []) or [])
    if len(misbehavior_entries) == 0:
        return False
    if getattr(self, "malachite", False):
        misbehavior_entries = _unexpired_native_evidence(self, misbehavior_entries)

    any_applied = False
    for misbehavior in misbehavior_entries:
        infraction_type = _misbehavior_type_name(misbehavior.type)
        if infraction_type is None:
            logger.bind(
                **build_log_fields(
                    stage="finalize_evidence",
                    block_height=height,
                    block_hash=self.current_block_meta["hash"],
                    extra={"misbehavior_type": int(misbehavior.type)},
                )
            ).warning("Ignoring unsupported validator misbehavior type")
            continue

        validator_key = _resolve_misbehaving_validator_key(
            self,
            bytes(misbehavior.validator.address),
        )
        if validator_key is None:
            logger.bind(
                **build_log_fields(
                    stage="finalize_evidence",
                    block_height=height,
                    block_hash=self.current_block_meta["hash"],
                    extra={
                        "misbehavior_type": infraction_type,
                        "validator_address": bytes(misbehavior.validator.address).hex(),
                    },
                )
            ).warning("Could not resolve validator key for misbehavior evidence")
            continue

        if _apply_evidence_penalty(
            self, misbehavior, validator_key, infraction_type, height=height
        ):
            any_applied = True

    return any_applied


def _apply_evidence_penalty(
    self, misbehavior, validator_key: str, infraction_type: str, *, height: int
) -> bool:
    """Run one evidence penalty system transaction; True if it wrote state."""
    evidence_id = _misbehavior_evidence_id(misbehavior, validator_key)
    evidence_tx = {
        "payload": {
            "sender": SYSTEM_EVIDENCE_SENDER,
            "contract": "validators",
            "function": "apply_evidence_penalty",
            "kwargs": {
                "member": validator_key,
                "infraction_type": infraction_type,
                "evidence_id": evidence_id,
                "evidence_height": misbehavior.height,
            },
            "chi_supplied": 0,
        },
        "metadata": {
            "signature": f"evidence-penalty:{evidence_id}",
        },
        "b_meta": self.current_block_meta,
    }
    tx_result = self.tx_processor.process_system_tx(evidence_tx).get("tx_result")
    log_fields = {
        "stage": "finalize_evidence",
        "block_height": height,
        "block_hash": self.current_block_meta["hash"],
    }
    if tx_result is None or tx_result.get("status") != 0:
        logger.bind(
            **build_log_fields(
                **log_fields,
                status=(tx_result or {}).get("status"),
                extra={
                    "misbehavior_type": infraction_type,
                    "validator_key": validator_key,
                },
            )
        ).warning("Evidence penalty did not apply")
        return False

    state_write_count = len(tx_result.get("state", []))
    if state_write_count == 0:
        return False
    logger.bind(
        **build_log_fields(
            **log_fields,
            extra={
                "misbehavior_type": infraction_type,
                "validator_key": validator_key,
                "state_write_count": state_write_count,
            },
        )
    ).info("Applied validator evidence penalty")
    return True
