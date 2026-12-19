from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import cache

from xian_vm_core import runtime_info, validated_chi_rate

from xian.exceptions import TransactionException
from xian.execution_policy import VM_EXECUTION_MODE

PAID_METERED = "paid_metered"
FREE_METERED = "free_metered"
SYSTEM_UNMETERED = "system_unmetered"

DEFAULT_TX_FEE_MODE = PAID_METERED
# Hard chi caps that hold in every chain fee mode. Chi is the only
# deterministic bound on execution time, so these caps bound how long one
# transaction, and one block, can keep every later transaction waiting.
DEFAULT_MAX_TX_CHI = 200_000
DEFAULT_MAX_BLOCK_CHI = 500_000
# Upper bound for a genesis-chosen block cap: 20x the default, which is tens of
# seconds of execution per block even at fair prices. Larger values are a
# misconfiguration, not a policy.
MAX_BLOCK_CHI_LIMIT = 10_000_000

SUPPORTED_TX_FEE_MODES = frozenset({PAID_METERED, FREE_METERED})

# Consensus records. Keep the three-field cap record stable for clients that
# validate its schema. Both records are rooted, and governed together.
FEE_POLICY_KEY = "__fee_policy"
CHI_MINIMUMS_KEY = "__chi_minimums"
FEE_POLICY_FIELDS = ("tx_fee_mode", "max_tx_chi", "max_block_chi")


def normalize_tx_fee_mode(mode: object | None) -> str:
    normalized = str(mode or DEFAULT_TX_FEE_MODE).strip().lower()
    if normalized not in SUPPORTED_TX_FEE_MODES:
        raise ValueError(f"tx_fee_mode must be one of {sorted(SUPPORTED_TX_FEE_MODES)}")
    return normalized


def _positive_int(value: object, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be an integer greater than zero")
    return value


@cache
def vm_max_tx_chi() -> int:
    """Per-transaction chi ceiling the installed VM enforces for the node's profile."""
    ceiling = runtime_info(VM_EXECUTION_MODE).get("max_tx_chi")
    if type(ceiling) is not int or ceiling <= 0:
        raise ValueError("the installed VM does not report its per-transaction chi ceiling")
    return ceiling


def _validate_chi_caps(max_tx_chi: object, max_block_chi: object) -> None:
    _positive_int(max_tx_chi, name="max_tx_chi")
    _positive_int(max_block_chi, name="max_block_chi")
    if max_block_chi < max_tx_chi:
        raise ValueError("max_block_chi must be greater than or equal to max_tx_chi")
    if max_block_chi > MAX_BLOCK_CHI_LIMIT:
        raise ValueError(f"max_block_chi must not exceed {MAX_BLOCK_CHI_LIMIT} chi")
    ceiling = vm_max_tx_chi()
    if max_tx_chi > ceiling:
        raise ValueError(f"max_tx_chi {max_tx_chi} exceeds the VM ceiling of {ceiling} chi")


CHI_RATE_KEY = "chi_cost.S:value"
# ``validated_chi_rate`` (vm-core) is the block executor's chi rate rule: a
# positive integer whose ContractingDecimal fee arithmetic can represent it
# (at most 10**61 - 1); anything else raises ValueError naming the value.


def chain_chi_rate(client) -> int:
    """The chain's chi price (chi per native token), from chi_cost.S:value.

    Genesis seeds the rate and only the validators contract (or a governed
    state patch) changes it, so it is chain state like ``__fee_policy``:
    admission, execution and simulation all read it here. A missing or
    invalid rate is a broken chain, not a reason to guess a price, so it is
    refused (the node halts); genesis and state patches refuse to write one.
    """
    return validated_chi_rate(
        client.get_var(contract="chi_cost", variable="S", arguments=["value"])
    )


def fee_policy_state(settings: Mapping[str, object] | None = None) -> dict[str, object]:
    """Canonical ``__fee_policy`` genesis value for the given settings."""
    return TxFeePolicy.from_settings(settings).to_state()


@dataclass(frozen=True, slots=True)
class ChiMinimums:
    """Minimum metered chi, including the complete signed wire envelope."""

    min_tx_chi: int = 250
    bytes_per_chi: int = 16

    def __post_init__(self):
        _positive_int(self.min_tx_chi, name="min_tx_chi")
        _positive_int(self.bytes_per_chi, name="bytes_per_chi")
        if self.min_tx_chi > vm_max_tx_chi() or self.bytes_per_chi > 8 * 1024 * 1024:
            raise ValueError("chi minimums exceed the VM or block byte ceiling")

    @classmethod
    def from_state(cls, value: object) -> "ChiMinimums":
        if not isinstance(value, Mapping) or set(value) != {"min_tx_chi", "bytes_per_chi"}:
            raise ValueError("invalid chain chi minimums (__chi_minimums)")
        return cls(**value)

    def to_state(self) -> dict[str, int]:
        return {"min_tx_chi": self.min_tx_chi, "bytes_per_chi": self.bytes_per_chi}

    def required(self, wire_bytes: int) -> int:
        return max(self.min_tx_chi, (wire_bytes + self.bytes_per_chi - 1) // self.bytes_per_chi)


@dataclass(frozen=True, slots=True)
class TxFeePolicy:
    mode: str
    meter_execution: bool
    charge_fees: bool
    distribute_fee_rewards: bool
    require_chi_balance: bool
    # Set exactly for metered (chain) policies; system work is unmetered.
    max_tx_chi: int | None = None
    max_block_chi: int | None = None
    # Cap-only policies are used to parse __fee_policy and for standalone VM calls.
    minimums: ChiMinimums | None = None

    def __post_init__(self) -> None:
        if self.meter_execution:
            _validate_chi_caps(self.max_tx_chi, self.max_block_chi)
            if self.minimums and self.minimums.min_tx_chi > self.max_tx_chi:
                raise ValueError("min_tx_chi exceeds max_tx_chi")

    @classmethod
    def from_chain_state(cls, fees: object, minimums: object) -> "TxFeePolicy":
        return replace(cls.from_state(fees), minimums=ChiMinimums.from_state(minimums))

    def minimum_chi(self, wire_bytes: int) -> int:
        return self.minimums.required(wire_bytes) if self.meter_execution and self.minimums else 0

    @classmethod
    def from_settings(cls, settings: Mapping[str, object] | None) -> "TxFeePolicy":
        """Build a chain policy from genesis settings, filling default caps."""
        payload = dict(settings or {})
        unknown = sorted(set(payload) - set(FEE_POLICY_FIELDS))
        if unknown:
            raise ValueError(f"unknown fee policy settings: {', '.join(unknown)}")
        return cls.metered(
            normalize_tx_fee_mode(payload.get("tx_fee_mode")),
            max_tx_chi=payload.get("max_tx_chi", DEFAULT_MAX_TX_CHI),
            max_block_chi=payload.get("max_block_chi", DEFAULT_MAX_BLOCK_CHI),
        )

    @classmethod
    def from_state(cls, value: object) -> "TxFeePolicy":
        """Read the consensus ``__fee_policy`` value; it must be canonical."""
        if not isinstance(value, Mapping):
            raise ValueError("chain state has no valid fee policy (__fee_policy)")
        policy = cls.from_settings(value)
        if policy.to_state() != dict(value):
            raise ValueError("chain fee policy (__fee_policy) is not canonical")
        return policy

    def to_state(self) -> dict[str, object]:
        if self.mode not in SUPPORTED_TX_FEE_MODES:
            raise ValueError(f"{self.mode} is not a chain fee policy")
        return {
            "tx_fee_mode": self.mode,
            "max_tx_chi": self.max_tx_chi,
            "max_block_chi": self.max_block_chi,
        }

    @classmethod
    def metered(
        cls,
        mode: str,
        *,
        max_tx_chi: int = DEFAULT_MAX_TX_CHI,
        max_block_chi: int = DEFAULT_MAX_BLOCK_CHI,
    ) -> "TxFeePolicy":
        """A chain policy; paid mode charges and rewards fees, free mode does not."""
        mode = normalize_tx_fee_mode(mode)
        paid = mode == PAID_METERED
        return cls(
            mode=mode,
            meter_execution=True,
            charge_fees=paid,
            distribute_fee_rewards=paid,
            require_chi_balance=paid,
            max_tx_chi=max_tx_chi,
            max_block_chi=max_block_chi,
        )

    @classmethod
    def paid_metered(cls, **caps: int) -> "TxFeePolicy":
        return cls.metered(PAID_METERED, **caps)

    @classmethod
    def free_metered(cls, **caps: int) -> "TxFeePolicy":
        return cls.metered(FREE_METERED, **caps)

    @classmethod
    def system_unmetered(cls) -> "TxFeePolicy":
        return cls(
            mode=SYSTEM_UNMETERED,
            meter_execution=False,
            charge_fees=False,
            distribute_fee_rewards=False,
            require_chi_balance=False,
        )

    def tx_chi_supplied(self, tx: dict) -> int:
        payload = tx.get("payload") if isinstance(tx, dict) else None
        if not isinstance(payload, dict):
            raise TransactionException("Transaction payload is missing")
        try:
            chi_supplied = int(payload.get("chi_supplied") or 0)
        except (TypeError, ValueError) as exc:
            raise TransactionException("Transaction chi_supplied is invalid") from exc
        if chi_supplied < 0:
            raise TransactionException("Transaction chi_supplied is invalid")
        return chi_supplied

    def validate_tx(self, tx: dict, *, wire_bytes: int = 0) -> None:
        chi_supplied = self.tx_chi_supplied(tx)
        # Metered user transactions must supply an explicit positive budget;
        # internal system transactions use a separate unmetered policy.
        if not self.meter_execution:
            return
        if chi_supplied <= 0:
            raise TransactionException("Transaction chi_supplied must be greater than zero")
        minimum = self.minimum_chi(wire_bytes)
        if chi_supplied < minimum:
            raise TransactionException(
                f"Transaction chi_supplied {chi_supplied} is below the minimum of {minimum} chi"
            )
        if chi_supplied > self.max_tx_chi:
            raise TransactionException(
                f"Transaction chi_supplied {chi_supplied} exceeds the chain's "
                f"per-transaction limit of {self.max_tx_chi} chi"
            )

    def fits_block(self, total_chi_supplied: int) -> bool:
        return not self.meter_execution or total_chi_supplied <= self.max_block_chi

    def validate_block_total(self, total_chi_supplied: int) -> None:
        if not self.fits_block(total_chi_supplied):
            raise TransactionException(
                f"Block chi_supplied {total_chi_supplied} would exceed the chain's "
                f"per-block limit of {self.max_block_chi} chi"
            )


def resolve_chain_fee_policy(
    *, committed_value: object, genesis: Mapping | None, committed_minimums: object = None
) -> TxFeePolicy:
    """Read both governed records from the same source, including before InitChain."""
    if committed_value is not None:
        return TxFeePolicy.from_chain_state(committed_value, committed_minimums)
    abci_genesis = (genesis or {}).get("abci_genesis", genesis) or {}
    entries = abci_genesis.get("genesis", []) if isinstance(abci_genesis, Mapping) else []

    def unique(key):
        values = [
            entry.get("value")
            for entry in entries
            if isinstance(entry, Mapping) and entry.get("key") == key
        ]
        if len(values) != 1:
            raise ValueError(f"genesis must contain exactly one fee policy entry ({key})")
        return values[0]

    return TxFeePolicy.from_chain_state(unique(FEE_POLICY_KEY), unique(CHI_MINIMUMS_KEY))
