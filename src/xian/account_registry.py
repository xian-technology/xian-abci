"""Account authority in committed chain state. Only authenticated native transitions write records."""

from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property, lru_cache
from hashlib import sha256
from re import fullmatch

from nacl.bindings import crypto_core_ed25519_is_valid_point
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey
from xian_accounts import hybrid
from xian_runtime_types.encoding import decode, decode_wire_numbers
from xian_vm_core import verify_account_proof

from xian.evidence_policy import evidence_checkpoint_height
from xian.exceptions import TransactionException
from xian.fee_policy import CHI_MINIMUMS_KEY, FEE_POLICY_KEY
from xian.utils.encoding import canonical_json_text

POLICY_KEY = "_accounts.policy"
RECORD_PREFIX = "_accounts.records:"
# An address of the previous network that may register its first keys once. Only
# genesis writes these entries. They stay after the address has a record.
LEGACY_PREFIX = "_accounts.legacy:"
BALANCE_PREFIX = "currency.balances:"
SYSTEM_CONTRACT = "_accounts"
# Canonical sorted JSON puts auth first. Both decoders independently validate
# the complete envelope; this prefix only selects a decoder.
COMPACT_PREFIX = hybrid.COMPACT_TAG
OPENING_PREFIX = hybrid.OPENING_TAG
COMPACT_PREFIXES = (COMPACT_PREFIX, OPENING_PREFIX)
ACCOUNT_WIRE_PREFIX = b'{"metadata":{"auth":'.hex().encode("ascii")


@dataclass(frozen=True, slots=True)
class RegistryPolicy:
    version: int
    # None on a strict network whose genesis has no enrollment at all.
    enrollment_open: bool | None
    transition_chi: int

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict) or type(value.get("version")) is not int:
            raise ValueError("invalid account registry policy")
        version = value["version"]
        if version not in (1, 2):
            raise ValueError("unsupported account registry policy")
        fields = {"version", "transition_chi"}
        if version == 1 or "enrollment_open" in value:
            fields.add("enrollment_open")
        hybrid.exact_dict(value, fields)
        if "enrollment_open" in fields and type(value["enrollment_open"]) is not bool:
            raise ValueError("invalid enrollment policy")
        cost = hybrid.uint64(value["transition_chi"])
        if cost == 0:
            raise ValueError("registry transition cost must be positive")
        return cls(version, value.get("enrollment_open"), cost)


def _account_setting(key):
    return isinstance(key, str) and (
        key.startswith("_accounts.")
        or key in {"__runtime_features.zk", FEE_POLICY_KEY, CHI_MINIMUMS_KEY}
    )


def _genesis_entries(state):
    entries = {}
    for entry in state.get("genesis", []):
        key = entry.get("key") if isinstance(entry, dict) else None
        if not _account_setting(key):
            continue
        if key in entries:
            raise ValueError(f"duplicate genesis key {key}")
        entries[key] = decode_wire_numbers(entry.get("value"))
    for entry in state.get("rewards", []):
        key = entry["key"]
        if _account_setting(key):
            raise ValueError("genesis rewards cannot override account registry, fee or zk policy")
    return entries


def _funded_accounts(items):
    for key, balance in items:
        if not isinstance(key, str) or not key.startswith(BALANCE_PREFIX):
            continue
        account = key[len(BALANCE_PREFIX) :]
        amount = decode_wire_numbers(balance) if isinstance(balance, dict) else balance
        canonical = account.strip().lower()
        if amount and fullmatch(r"[0-9a-f]{64}", canonical):
            if account != canonical:
                raise ValueError("funded genesis key must be canonical lowercase hex")
            yield account


def validate_account_genesis(state, *, checkpoint=False):
    entries = _genesis_entries(state)
    policy = RegistryPolicy.parse(entries[POLICY_KEY]) if POLICY_KEY in entries else None
    validate_policy_change(None, policy, entries.get("__runtime_features.zk", False))
    validate_transition_budget(policy, entries.get("__fee_policy"))
    records, listed = _validated_records(entries, policy)
    if policy is not None and policy.version == 2 and not checkpoint:
        _require_initial_custody(state, policy, records, listed)
    return policy


def _validated_records(entries, policy):
    """The addresses with a record and those listed for enrollment."""
    records, listed = set(), set()
    for key, value in entries.items():
        if key in {POLICY_KEY, "__runtime_features.zk", FEE_POLICY_KEY, CHI_MINIMUMS_KEY}:
            continue
        prefix, separator, address = key.partition(":")
        if (
            policy is None
            or prefix + separator not in {RECORD_PREFIX, LEGACY_PREFIX}
            or not fullmatch(r"[0-9a-f]{64}", address)
        ):
            raise ValueError("invalid genesis account registry entry")
        if key.startswith(RECORD_PREFIX):
            hybrid.AccountRecord.from_dict(value)
            records.add(address)
        else:
            _validate_listing(policy, address, value)
            listed.add(address)
    return records, listed


def _validate_listing(policy, address, value):
    if policy.version != 2 or policy.enrollment_open is None:
        raise ValueError("listed accounts require a strict policy with enrollment")
    if value is not True:
        raise ValueError(f"invalid listing of account {address}")
    # Nobody could ever sign for another point, so its balance would be lost.
    if not crypto_core_ed25519_is_valid_point(bytes.fromhex(address)):
        raise ValueError(f"listed account {address} is not a usable Ed25519 key")


def _require_initial_custody(state, policy, records, listed):
    # Positive-height recovery may include accounts funded before registration,
    # accounts with a record that were listed, and closed enrollment.
    if evidence_checkpoint_height(state) > 0:
        return
    if listed and not policy.enrollment_open:
        raise ValueError("listed accounts require open enrollment at genesis")
    if both := sorted(records & listed):
        raise ValueError(f"strict genesis has both a record and a listing for {', '.join(both)}")
    items = (
        (entry["key"], entry["value"])
        for section in ("genesis", "rewards")
        for entry in state.get(section, [])
    )
    require_custody(_funded_accounts(items), records | listed)


def validate_persisted_account_policy(driver, genesis_policy, marker_key):
    if driver.value_from_disk(marker_key) is None:
        return  # InitChain still has to install the rooted genesis state.
    stored = driver.committed_storage()[0].get(POLICY_KEY.encode())
    current = None if stored is None else RegistryPolicy.parse(decode(stored))
    validate_policy_change(genesis_policy, current, driver.value_from_disk("__runtime_features.zk"))


def require_custody(authorities, records):
    missing = sorted({key for key in authorities if key not in records})
    if missing:
        raise ValueError(f"strict genesis lacks account custody records for {', '.join(missing)}")


def stage_account_genesis(driver, policy, records, listed=()):
    records = records or {}
    if policy is None and not records and not listed:
        return
    entries = [{"key": POLICY_KEY, "value": policy}] if policy is not None else []
    entries.extend({"key": RECORD_PREFIX + key, "value": record} for key, record in records.items())
    entries.extend({"key": LEGACY_PREFIX + address, "value": True} for address in listed)
    parsed = validate_account_genesis(
        {
            "genesis": [
                *entries,
                {"key": "__fee_policy", "value": driver.get("__fee_policy")},
                {"key": "__runtime_features.zk", "value": driver.get("__runtime_features.zk")},
            ]
        }
    )
    if parsed is not None and parsed.version == 2:
        require_custody(
            _funded_accounts(driver.iter_items(BALANCE_PREFIX)), records.keys() | set(listed)
        )
    for entry in entries:
        driver.set(entry["key"], entry["value"])


def validate_transition_budget(policy, fees):
    from xian.fee_policy import DEFAULT_MAX_TX_CHI, TxFeePolicy

    if policy is not None:
        cap = DEFAULT_MAX_TX_CHI if fees is None else TxFeePolicy.from_state(fees).max_tx_chi
        if policy.transition_chi > cap:
            raise ValueError("registry transition exceeds the transaction chi cap")


def _require_still_strict(current, candidate):
    if candidate is None or candidate.version != 2:
        raise ValueError("strict account registry cannot return to legacy authorization")
    change = (current.enrollment_open, candidate.enrollment_open)
    if change[0] is not change[1] and change != (True, False):
        raise ValueError("strict enrollment can only be closed, never opened or removed")


def validate_policy_change(current, candidate, zk_enabled):
    if current is not None and current.version == 2:
        _require_still_strict(current, candidate)
    if candidate is not None and candidate.version == 2 and zk_enabled:
        raise ValueError("strict account registry requires disabled zk proofs")


ACCOUNT_PREFIXES = (*COMPACT_PREFIXES, ACCOUNT_WIRE_PREFIX)


def is_registry_transaction(tx):
    return (
        tx.get("metadata", {}).get("tx_format") == hybrid.TX_FORMAT
        and tx["payload"]["contract"] == SYSTEM_CONTRACT
    )


@contextmanager
def _account_refusals():
    try:
        yield
    except (ValueError, BadSignatureError) as exc:
        raise TransactionException(f"Account authorization failed: {exc}") from exc


@lru_cache(maxsize=256)
def _committed_record(stored):
    # Stored bytes, rather than the address or epoch, name this immutable parse.
    # Each entry retains about 8 KiB of JSON and 4 KiB of validated public keys.
    return hybrid.AccountRecord.from_dict(decode(stored))


class AccountRegistry:
    """One proposal, finalized block or CheckTx view, pinned to committed state."""

    def __init__(self, driver, chain_id, proofs=None, *, strict_genesis=False):
        self.environment = driver.committed_storage()[0]
        self.chain_id = chain_id
        self.strict_genesis = strict_genesis
        self._transitioned = set()
        self._records = {}
        self._proofs = proofs

    @cached_property
    def _stored_policy(self):
        return self.environment.get(POLICY_KEY.encode())

    @cached_property
    def policy(self):
        return (
            None
            if self._stored_policy is None
            else RegistryPolicy.parse(decode(self._stored_policy))
        )

    def committed_authority(self, sender):
        """The exact record and policy bytes read when authorizing this sender."""
        return self._record(sender), self._stored_policy

    def _record(self, sender):
        if sender not in self._records:
            self._records[sender] = self.environment.get((RECORD_PREFIX + sender).encode())
        return self._records[sender]

    def _listed(self, sender):
        stored = self.environment.get((LEGACY_PREFIX + sender).encode())
        return stored is not None and decode(stored) is True

    def accept(self, tx):
        if is_registry_transaction(tx):
            self._transitioned.add(tx["payload"]["sender"])

    def authorize(self, tx, raw=None):
        self.check_rules(tx, raw)
        self.verify(tx, raw)

    def check_rules(self, tx, raw=None):
        """Refuse what the policy and the committed record exclude, whoever signed it."""
        with _account_refusals():
            self._check_rules(tx, raw)

    def verify(self, tx, raw=None):
        """Check the signatures of a transaction that passed ``check_rules``."""
        if "tx_format" not in tx["metadata"]:
            return  # The native legacy decoder verified the signature.
        with _account_refusals():
            self._verify_current(tx, self._record(tx["payload"]["sender"]), raw)

    def _check_rules(self, tx, raw):
        sender = tx["payload"]["sender"]
        if sender in self._transitioned:
            raise ValueError("account key change requires the next committed block")
        current = self._record(sender)
        if "tx_format" not in tx["metadata"]:
            self._require_classical(current)
            return
        self._require_wire_form(tx, raw)
        if current is not None and _is_opening(raw):
            _require_opened_with(_opening_keys(raw), _committed_record(current))

    def _require_classical(self, current):
        strict = self.strict_genesis or (self.policy is not None and self.policy.version == 2)
        if strict or current is not None:
            raise ValueError("hybrid authorization required")

    def _require_wire_form(self, tx, raw):
        policy = self.policy
        if (
            policy is None
            or (self.strict_genesis and policy.version != 2)
            or tx["payload"]["chain_id"] != self.chain_id
        ):
            raise ValueError("inactive account registry or incorrect chain")
        compact = raw is not None and raw.startswith(COMPACT_PREFIXES)
        if compact != (policy.version == 2 and not is_registry_transaction(tx)):
            raise ValueError("incorrect wire encoding for committed account policy")

    def _verify_current(self, tx, current, raw):
        # Cache only a positive proof for the exact wire bytes, record and policy.
        # The block barrier, current authority, fee and nonce checks always run.
        if self._proofs is None or raw is None:
            self._verify_signatures(tx, current, raw)
            return
        key = (sha256(raw).digest(), sha256(current or b"").digest(), self.policy)
        if key in self._proofs:
            self._proofs.move_to_end(key)
            return
        self._verify_signatures(tx, current, raw)
        self._proofs[key] = None
        if len(self._proofs) > 8192:
            self._proofs.popitem(last=False)

    def _verify_signatures(self, tx, current, raw):
        payload, auth = tx["payload"], tx["metadata"]["auth"]
        record = None if current is None else _committed_record(current)
        if _is_opening(raw):
            _verify_opening(raw)
        elif is_registry_transaction(tx):
            _verify_transition(payload, auth, record, self.policy, self._listed(payload["sender"]))
        else:
            _verify_spend(payload, auth, record, raw)


def _payload_bytes(payload):
    message = canonical_json_text(payload).encode("utf-8")
    if len(message) > hybrid.MAX_PAYLOAD_BYTES:
        raise ValueError("hybrid payload exceeds size limit")
    return message


def _verified(keys, epoch, message, signature, role):
    """The VM's account proof verifier, the one the native application uses."""
    return verify_account_proof(keys.ed25519, keys.ml_dsa_65, epoch, role, message, signature)


_FRAME_END = len(COMPACT_PREFIX) + hybrid.AUTH_BYTES
_KEYS_END = _FRAME_END + hybrid.OPENING_KEY_BYTES


def _is_opening(raw):
    return raw is not None and raw.startswith(OPENING_PREFIX)


def _opening_keys(raw):
    return raw[_FRAME_END:_KEYS_END]


def _require_opened_with(keys, record):
    """A second opening may land after the first. It cannot bring other keys."""
    if record.epoch != 0 or record.opening_keys() != keys:
        raise ValueError("the account already has other keys")


def _compact_message(raw, start):
    """The signed JSON of a compact wire whose body starts at ``start``. The
    native decoder already verified the frame and the canonical payload."""
    body = raw[start:]
    return hybrid.signed_payload(body) if body.startswith(hybrid.PAY_MAGIC) else body


def _verify_opening(raw):
    """The carried active pair signed. The native decoder matched the keys to the sender."""
    keys = hybrid.AccountRecord.from_opening_keys(_opening_keys(raw)).active
    signature = raw[len(OPENING_PREFIX) : _FRAME_END]
    if not _verified(keys, 0, _compact_message(raw, _KEYS_END), signature, "opening"):
        raise ValueError("invalid hybrid transaction signature")


def _verify_spend(payload, auth, current, raw):
    hybrid.exact_dict(auth, {"scheme", "signature"})
    if current is None or auth["scheme"] != hybrid.SCHEME:
        raise ValueError("hybrid account required")
    if raw is not None and raw.startswith(COMPACT_PREFIX):
        signature = raw[len(COMPACT_PREFIX) : _FRAME_END]
        message = _compact_message(raw, _FRAME_END)
    else:
        signature = hybrid.hex_bytes(auth["signature"], hybrid.AUTH_BYTES)
        message = _payload_bytes(payload)
    if not _verified(current.active, current.epoch, message, signature, "transaction"):
        raise ValueError("invalid hybrid transaction signature")


def _require_transition(payload, current, policy, listed):
    """Whether this account may make this change now, before any proof is read."""
    operation = payload["function"]
    if operation not in {"create", "enroll", "rotate", "recover"}:
        raise ValueError("unsupported registry operation")
    if operation == "create" and policy.version == 2:
        raise ValueError(
            "a new account needs no registration, its first transaction carries its keys"
        )
    if payload["chi_supplied"] < policy.transition_chi:
        raise ValueError("insufficient registry chi budget")
    if operation == "enroll" and not policy.enrollment_open:
        raise ValueError("legacy enrollment is unavailable")
    if (current is None) != (operation in {"create", "enroll"}):
        raise ValueError("invalid account transition for current authority")
    if operation == "enroll" and policy.version == 2 and not listed:
        raise ValueError("account is not listed for enrollment")


def _verify_transition(payload, auth, current, policy, listed):
    _require_transition(payload, current, policy, listed)
    operation = payload["function"]
    fields = {"scheme", "signature", "recovery_proof"}
    if operation != "create":
        fields.add("active_proof")
    hybrid.exact_dict(auth, fields)
    hybrid.exact_dict(payload["kwargs"], {"record"})
    candidate = hybrid.AccountRecord.from_dict(decode_wire_numbers(payload["kwargs"]["record"]))
    if candidate.epoch != (0 if current is None else current.epoch + 1):
        raise ValueError("invalid next key epoch")
    active_field = "signature" if operation == "create" else "active_proof"
    active = hybrid.hex_bytes(auth[active_field], hybrid.AUTH_BYTES)
    recovery = hybrid.hex_bytes(auth["recovery_proof"], hybrid.AUTH_BYTES)
    message = _payload_bytes(payload)
    sender = payload["sender"]
    if operation == "create":
        if auth["scheme"] != hybrid.CREATE_SCHEME or sender != hybrid.account_address(candidate):
            raise ValueError("invalid self-certifying account address or scheme")
    else:
        _verify_authority(auth, sender, message, current, candidate)
    if not _verified(candidate.active, candidate.epoch, message, active, "new_active"):
        raise ValueError("invalid active possession proof")
    if not _verified(candidate.recovery, candidate.epoch, message, recovery, "new_recovery"):
        raise ValueError("invalid recovery possession proof")


def _verify_authority(auth, sender, message, current, candidate):
    if current is None:
        if auth["scheme"] != hybrid.ENROLL_SCHEME:
            raise ValueError("invalid enrollment scheme")
        old_ed, old_pq = {bytes.fromhex(sender)}, set()
        VerifyKey(bytes.fromhex(sender)).verify(
            hybrid.enrollment_transcript(message), hybrid.hex_bytes(auth["signature"], 64)
        )
    else:
        if auth["scheme"] != hybrid.SCHEME:
            raise ValueError("invalid authority scheme")
        old_ed = {current.active.ed25519, current.recovery.ed25519}
        old_pq = {current.active.ml_dsa_65, current.recovery.ml_dsa_65}
        signature = hybrid.hex_bytes(auth["signature"], hybrid.AUTH_BYTES)
        if not _verified(current.recovery, current.epoch, message, signature, "authority"):
            raise ValueError("invalid current recovery authority")
    if any(
        keys.ed25519 in old_ed or keys.ml_dsa_65 in old_pq
        for keys in (candidate.active, candidate.recovery)
    ):
        raise ValueError("replacement keys must be fresh")


def registry_for_app(app):
    return AccountRegistry(
        app.client.raw_driver,
        app.chain_id,
        app.account_proof_cache,
        strict_genesis=app.strict_accounts,
    )
