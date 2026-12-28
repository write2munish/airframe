"""Call-bound single-use approval tokens and WYSIWYS canonicalization (#52).

A human approval authorises one exact call — hashed from the tool name,
resolved canonical arguments, and policy version — single-use, with a
short TTL. Any field change, destination change behind an identifier,
replay, expiry, or policy-version drift denies before execution.

Over-ceiling approvals never raise ``BudgetTracker.max_cost_usd``: an
exception is scoped to the single bound call and recorded as such in
the audit trace.

Approval state and execution outcome state are kept separate so an
ambiguous timeout parks the call in ``"unknown"`` (keyed by
``idempotency_key``) rather than inviting a second approval/payment.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import math
import struct
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from types import MappingProxyType
from typing import Any, Callable, Literal

from airframe.governance.errors import (
    ApprovalRejectedError,
    DenialReason,
)

DEFAULT_APPROVAL_TOKEN_TTL_SECONDS = 300.0  # 5 minutes

#: Maximum nesting depth permitted during canonical call hashing (#104).
#: Payloads exceeding this depth fail closed with ``ApprovalRejectedError``
#: rather than truncating (which would allow hash collisions).
MAX_CANONICAL_HASH_DEPTH = 64

OutcomeState = Literal["pending", "succeeded", "failed_no_effect", "unknown"]
PayloadResolver = Callable[[str, dict[str, Any]], dict[str, Any]]

_VALID_OUTCOME_STATES: frozenset[str] = frozenset(
    {"pending", "succeeded", "failed_no_effect", "unknown"}
)


def _iso_utc(epoch: float) -> str | None:
    if not math.isfinite(epoch):
        return None
    try:
        return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _lp(data: bytes) -> bytes:
    """Unsigned 64-bit big-endian length prefix for unambiguous framing (#104)."""
    return len(data).to_bytes(8, "big") + data


def _normalize_idempotency_text(value: str) -> str:
    """Canonical form for unknown-outcome dedupe (#110): NFKC, strip, casefold."""
    return unicodedata.normalize("NFKC", value).strip().casefold()


def _canonical_encode(
    value: Any,
    *,
    tool_name: str,
    normalize_strings: bool = False,
    _depth: int = 0,
    _seen: set[int] | None = None,
) -> bytes:
    """Canonical, collision-free, length-prefixed typed encoding (#104).

    Distinguishes ``bool`` vs ``int``, ``int`` vs ``float`` vs ``Decimal`` vs
    ``str``, ``bytes`` vs ``bytearray`` vs ``str``, ``tuple`` vs ``list`` vs
    ``set`` vs ``frozenset``, ``date`` vs ``datetime``, ``Enum`` members, and
    dict key types (no key collapse). Arbitrarily large integers encode exact
    signed-magnitude bytes with no float coercion or digit-limit truncation.
    Depth past ``MAX_CANONICAL_HASH_DEPTH``, cycles, ``NaN`` floats, and
    unsupported objects fail closed with :class:`ApprovalRejectedError`.
    """
    if _depth > MAX_CANONICAL_HASH_DEPTH:
        raise ApprovalRejectedError(
            f"Call payload exceeds maximum hashing depth ({MAX_CANONICAL_HASH_DEPTH}); "
            "denying fail-closed",
            reason_code=DenialReason.INVALID_APPROVAL,
            tool=tool_name,
        )
    if value is None:
        return b"N"
    if isinstance(value, bool):
        return b"T" if value else b"F"
    if isinstance(value, int):
        sign = b"-" if value < 0 else b"+"
        mag = abs(value)
        nbytes = (mag.bit_length() + 7) // 8
        return b"I" + _lp(sign + mag.to_bytes(nbytes, "big"))
    if isinstance(value, float):
        if math.isnan(value):
            raise ApprovalRejectedError(
                "Call payload contains NaN float (not a finite number); denying fail-closed",
                reason_code=DenialReason.INVALID_APPROVAL,
                tool=tool_name,
            )
        return b"f" + struct.pack(">d", value)
    if isinstance(value, Decimal):
        dec_sign, digits, exp = value.as_tuple()
        sign_b = b"-" if dec_sign else b"+"
        digits_b = _lp(bytes(digits))
        if isinstance(exp, int):
            exp_sign = b"-" if exp < 0 else b"+"
            exp_mag = abs(exp)
            exp_nb = (exp_mag.bit_length() + 7) // 8
            exp_b = b"i" + _lp(exp_sign + exp_mag.to_bytes(exp_nb, "big"))
        else:
            # 'n' (qNaN), 'N' (sNaN), 'F' (Infinity)
            exp_b = b"s" + _lp(exp.encode("ascii"))
        return b"D" + sign_b + digits_b + exp_b
    if isinstance(value, str):
        text = _normalize_idempotency_text(value) if normalize_strings else value
        return b"S" + _lp(text.encode("utf-8", errors="surrogatepass"))
    if isinstance(value, bytes):
        return b"B" + _lp(value)
    if isinstance(value, bytearray):
        return b"Y" + _lp(bytes(value))
    if isinstance(value, datetime):
        return b"t" + _lp(value.isoformat().encode("utf-8"))
    if isinstance(value, date):
        return b"d" + _lp(value.isoformat().encode("utf-8"))
    if isinstance(value, uuid.UUID):
        return b"u" + value.bytes
    if isinstance(value, Enum):
        cls_id = f"{type(value).__module__}.{type(value).__qualname__}".encode("utf-8")
        return (
            b"U"
            + _lp(cls_id)
            + _lp(value.name.encode("utf-8"))
            + _canonical_encode(
                value.value,
                tool_name=tool_name,
                normalize_strings=normalize_strings,
                _depth=_depth + 1,
                _seen=_seen,
            )
        )

    seen = _seen if _seen is not None else set()
    obj_id = id(value)
    if isinstance(value, (list, tuple, set, frozenset, dict, MappingProxyType)):
        if obj_id in seen:
            raise ApprovalRejectedError(
                "Call payload contains a reference cycle; denying fail-closed",
                reason_code=DenialReason.INVALID_APPROVAL,
                tool=tool_name,
            )
        seen.add(obj_id)
        try:
            if isinstance(value, list):
                items = [
                    _canonical_encode(
                        v,
                        tool_name=tool_name,
                        normalize_strings=normalize_strings,
                        _depth=_depth + 1,
                        _seen=seen,
                    )
                    for v in value
                ]
                return b"L" + len(items).to_bytes(8, "big") + b"".join(items)
            if isinstance(value, tuple):
                items = [
                    _canonical_encode(
                        v,
                        tool_name=tool_name,
                        normalize_strings=normalize_strings,
                        _depth=_depth + 1,
                        _seen=seen,
                    )
                    for v in value
                ]
                return b"P" + len(items).to_bytes(8, "big") + b"".join(items)
            if isinstance(value, (set, frozenset)):
                tag = b"E" if isinstance(value, set) else b"Z"
                items = sorted(
                    _canonical_encode(
                        v,
                        tool_name=tool_name,
                        normalize_strings=normalize_strings,
                        _depth=_depth + 1,
                        _seen=seen,
                    )
                    for v in value
                )
                return tag + len(items).to_bytes(8, "big") + b"".join(items)
            # dict or MappingProxyType — encode typed keys without string collapse.
            pairs = sorted(
                (
                    _canonical_encode(
                        k,
                        tool_name=tool_name,
                        normalize_strings=normalize_strings,
                        _depth=_depth + 1,
                        _seen=seen,
                    ),
                    _canonical_encode(
                        v,
                        tool_name=tool_name,
                        normalize_strings=normalize_strings,
                        _depth=_depth + 1,
                        _seen=seen,
                    ),
                )
                for k, v in value.items()
            )
            return (
                b"M"
                + len(pairs).to_bytes(8, "big")
                + b"".join(kb + vb for kb, vb in pairs)
            )
        finally:
            seen.discard(obj_id)

    if is_dataclass(value) and not isinstance(value, type):
        if obj_id in seen:
            raise ApprovalRejectedError(
                "Call payload contains a reference cycle; denying fail-closed",
                reason_code=DenialReason.INVALID_APPROVAL,
                tool=tool_name,
            )
        seen.add(obj_id)
        try:
            cls_id = f"{type(value).__module__}.{type(value).__qualname__}".encode("utf-8")
            dc_map = {f.name: getattr(value, f.name) for f in fields(value)}
            return (
                b"C"
                + _lp(cls_id)
                + _canonical_encode(
                    dc_map,
                    tool_name=tool_name,
                    normalize_strings=normalize_strings,
                    _depth=_depth + 1,
                    _seen=seen,
                )
            )
        finally:
            seen.discard(obj_id)

    if hasattr(value, "model_dump") and callable(value.model_dump):
        if obj_id in seen:
            raise ApprovalRejectedError(
                "Call payload contains a reference cycle; denying fail-closed",
                reason_code=DenialReason.INVALID_APPROVAL,
                tool=tool_name,
            )
        seen.add(obj_id)
        try:
            cls_id = f"{type(value).__module__}.{type(value).__qualname__}".encode("utf-8")
            dumped = value.model_dump()
            return (
                b"G"
                + _lp(cls_id)
                + _canonical_encode(
                    dumped,
                    tool_name=tool_name,
                    normalize_strings=normalize_strings,
                    _depth=_depth + 1,
                    _seen=seen,
                )
            )
        finally:
            seen.discard(obj_id)

    raise ApprovalRejectedError(
        f"Unsupported argument type '{type(value).__name__}' in call hash; "
        "denying fail-closed",
        reason_code=DenialReason.INVALID_APPROVAL,
        tool=tool_name,
    )


def freeze_snapshot(value: Any, _depth: int = 0, _seen: set[int] | None = None) -> Any:
    """Return a deeply immutable snapshot of ``value`` (#105).

    Converts dicts to ``MappingProxyType``, lists to ``tuple``, and sets to
    ``frozenset`` so nested containers cannot be mutated through aliases.
    """
    if _depth > MAX_CANONICAL_HASH_DEPTH:
        return value
    if value is None or isinstance(value, (bool, int, float, str, bytes, Decimal, date, datetime, uuid.UUID, Enum)):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    seen = _seen if _seen is not None else set()
    obj_id = id(value)
    if isinstance(value, (dict, MappingProxyType)):
        if obj_id in seen:
            return value
        seen.add(obj_id)
        try:
            return MappingProxyType(
                {
                    freeze_snapshot(k, _depth + 1, seen): freeze_snapshot(v, _depth + 1, seen)
                    for k, v in value.items()
                }
            )
        finally:
            seen.discard(obj_id)
    if isinstance(value, (list, tuple)):
        if obj_id in seen:
            return value
        seen.add(obj_id)
        try:
            return tuple(freeze_snapshot(v, _depth + 1, seen) for v in value)
        finally:
            seen.discard(obj_id)
    if isinstance(value, (set, frozenset)):
        if obj_id in seen:
            return value
        seen.add(obj_id)
        try:
            return frozenset(freeze_snapshot(v, _depth + 1, seen) for v in value)
        finally:
            seen.discard(obj_id)
    try:
        return copy.deepcopy(value)
    except Exception:
        return value


def canonical_call_payload(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    resolver: PayloadResolver | None = None,
    policy_version: str | None = None,
) -> dict[str, Any]:
    """Single canonicalization path shared by display (WYSIWYS) and hashing.

    When ``resolver`` is provided, indirect identifiers (e.g.
    ``payee="vendor_102"``) are resolved to concrete destination fields
    *before* display and hashing, so swapping the backing account after
    approval invalidates the token.
    """
    try:
        raw_args = copy.deepcopy(dict(arguments or {}))
    except Exception as err:
        raise ApprovalRejectedError(
            "Call arguments cannot be snapshotted safely "
            f"({type(err).__name__}); denying fail-closed",
            reason_code=DenialReason.INVALID_APPROVAL,
            tool=tool_name,
        ) from err
    if resolver is not None:
        try:
            resolved_args = copy.deepcopy(dict(resolver(tool_name, raw_args)))
        except Exception as err:
            raise ApprovalRejectedError(
                "Destination resolver raised "
                f"{type(err).__name__}; denying fail-closed",
                reason_code=DenialReason.INVALID_APPROVAL,
                tool=tool_name,
            ) from err
    else:
        resolved_args = raw_args
    payload: dict[str, Any] = {
        "tool": tool_name,
        "arguments": resolved_args,
    }
    if policy_version is not None:
        payload["policy_version"] = policy_version
    return payload


def compute_call_hash(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    resolver: PayloadResolver | None = None,
    policy_version: str | None = None,
    _canonical_payload: dict[str, Any] | None = None,
) -> str:
    """SHA-256 hex digest of the canonical typed call encoding (#52, #104)."""
    payload = (
        _canonical_payload
        if _canonical_payload is not None
        else canonical_call_payload(
            tool_name,
            arguments,
            resolver=resolver,
            policy_version=policy_version,
        )
    )
    encoded = _canonical_encode(payload, tool_name=tool_name, normalize_strings=False)
    return hashlib.sha256(encoded).hexdigest()


def compute_idempotency_hash(
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    resolver: PayloadResolver | None = None,
    policy_version: str | None = None,
    _canonical_payload: dict[str, Any] | None = None,
) -> str:
    """Canonical idempotency digest for unknown-outcome dedupe (#110).

    Separate from :func:`compute_call_hash` so exact approval binding remains
    strict and collision-free (#104) while trivial variations (trailing
    whitespace, casing, NFKC equivalents) of an unknown-outcome call are
    blocked from re-executing.
    """
    payload = (
        _canonical_payload
        if _canonical_payload is not None
        else canonical_call_payload(
            tool_name,
            arguments,
            resolver=resolver,
            policy_version=policy_version,
        )
    )
    encoded = _canonical_encode(payload, tool_name=tool_name, normalize_strings=True)
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class CallBoundApprovalToken:
    """Single-use, expiring approval bound to one exact canonical call hash."""

    token_id: str
    call_hash: str
    tool_name: str
    issued_at: float
    expires_at: float
    approver: str | None = None
    auth_method: str | None = None
    policy_version: str | None = None
    over_ceiling_exception: bool = False
    idempotency_key: str | None = None

    def trace_attributes(self, *, consumed: bool = False) -> dict[str, Any]:
        """Audit-span attributes recording hash, approver, expiry, and consumption."""
        attrs: dict[str, Any] = {
            "approval.token_id": self.token_id,
            "approval.call_hash": self.call_hash,
            "approval.consumed": consumed,
            "approval.over_ceiling_exception": self.over_ceiling_exception,
        }
        expires_iso = _iso_utc(self.expires_at)
        if expires_iso is not None:
            attrs["approval.expires_at"] = expires_iso
        if self.approver is not None:
            attrs["approval.approver"] = self.approver
        if self.auth_method is not None:
            attrs["approval.auth_method"] = self.auth_method
        if self.policy_version is not None:
            attrs["approval.policy_version"] = self.policy_version
        if self.idempotency_key is not None:
            attrs["approval.idempotency_key"] = self.idempotency_key
        return attrs


@dataclass(frozen=True)
class ApprovalOutcome:
    """Execution outcome tracked separately from approval consumption."""

    token_id: str
    call_hash: str
    idempotency_key: str | None
    state: OutcomeState
    updated_at: float
    detail: str | None = None


class _TokenEntry:
    __slots__ = ("token", "consumed", "outcome", "snapshot", "idempotency_hash")

    def __init__(
        self,
        token: CallBoundApprovalToken,
        *,
        snapshot: Any = None,
        idempotency_hash: str | None = None,
    ) -> None:
        self.token = token
        self.consumed = False
        self.outcome: ApprovalOutcome | None = None
        self.snapshot = snapshot
        self.idempotency_hash = idempotency_hash


class CallBoundApprovalStore:
    """Thread-safe in-process ledger for single-use call-bound approval tokens.

    Tracks token issuance, atomic single-use consumption, frozen payload
    snapshots, policy-version re-verification, and execution outcome states
    (separate from approval state) keyed by ``token_id``, exact ``call_hash``,
    canonical ``idempotency_hash``, and optional ``idempotency_key``.
    """

    def __init__(
        self,
        *,
        default_ttl_seconds: float = DEFAULT_APPROVAL_TOKEN_TTL_SECONDS,
        _clock: Callable[[], float] = time.time,
    ) -> None:
        if (
            isinstance(default_ttl_seconds, bool)
            or not isinstance(default_ttl_seconds, (int, float))
            or not math.isfinite(default_ttl_seconds)
            or default_ttl_seconds <= 0
        ):
            raise ValueError("default_ttl_seconds must be a finite number > 0")
        if not callable(_clock):
            raise ValueError("_clock must be callable")
        self.default_ttl_seconds = float(default_ttl_seconds)
        self._clock = _clock
        self._lock = threading.Lock()
        self._entries: dict[str, _TokenEntry] = {}
        self._by_idempotency_key: dict[str, str] = {}
        self._unknown_call_hashes: set[str] = set()
        self._unknown_idempotency_hashes: set[str] = set()

    def issue(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        approver: str | None = None,
        auth_method: str | None = None,
        ttl_seconds: float | None = None,
        resolver: PayloadResolver | None = None,
        policy_version: str | None = None,
        over_ceiling_exception: bool = False,
        idempotency_key: str | None = None,
        call_hash: str | None = None,
    ) -> CallBoundApprovalToken:
        """Issue a fresh single-use approval token bound to the resolved call.

        When ``call_hash`` is supplied (e.g. ``request.call_hash`` captured
        *before* human review), the token binds that exact pre-review hash
        instead of re-resolving ``arguments`` after approval (item 88).
        """
        ttl = self.default_ttl_seconds if ttl_seconds is None else ttl_seconds
        if (
            isinstance(ttl, bool)
            or not isinstance(ttl, (int, float))
            or not math.isfinite(ttl)
            or ttl <= 0
        ):
            raise ValueError("ttl_seconds must be a finite number > 0")
        canon = canonical_call_payload(
            tool_name,
            arguments,
            resolver=resolver,
            policy_version=policy_version,
        )
        bound_hash = (
            call_hash
            if call_hash is not None
            else compute_call_hash(
                tool_name,
                arguments,
                _canonical_payload=canon,
            )
        )
        idem_hash = compute_idempotency_hash(
            tool_name,
            arguments,
            _canonical_payload=canon,
        )
        snapshot = freeze_snapshot(canon)
        now = self._clock()
        token = CallBoundApprovalToken(
            token_id=uuid.uuid4().hex,
            call_hash=bound_hash,
            tool_name=tool_name,
            issued_at=now,
            expires_at=now + float(ttl),
            approver=approver,
            auth_method=auth_method,
            policy_version=policy_version,
            over_ceiling_exception=bool(over_ceiling_exception),
            idempotency_key=idempotency_key,
        )
        with self._lock:
            if idempotency_key is not None:
                existing_id = self._by_idempotency_key.get(idempotency_key)
                if existing_id is not None:
                    existing = self._entries.get(existing_id)
                    if existing is not None and existing.outcome is not None and (
                        existing.outcome.state == "unknown"
                    ):
                        raise ApprovalRejectedError(
                            "Call outcome is UNKNOWN for this idempotency key; "
                            "reconcile upstream status before issuing a new approval "
                            "(never re-approve an unknown-outcome call)",
                            reason_code=DenialReason.APPROVAL_REUSED,
                            tool=tool_name,
                        )
            if (
                bound_hash in self._unknown_call_hashes
                or idem_hash in self._unknown_idempotency_hashes
            ):
                raise ApprovalRejectedError(
                    "Call outcome is UNKNOWN for this exact call; "
                    "reconcile upstream status before issuing a new approval "
                    "(never re-approve an unknown-outcome call)",
                    reason_code=DenialReason.APPROVAL_REUSED,
                    tool=tool_name,
                )
            self._entries[token.token_id] = _TokenEntry(
                token,
                snapshot=snapshot,
                idempotency_hash=idem_hash,
            )
            if idempotency_key is not None:
                self._by_idempotency_key[idempotency_key] = token.token_id
        return token

    def consume(
        self,
        token: CallBoundApprovalToken,
        *,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        resolver: PayloadResolver | None = None,
        current_policy_version: str | None = None,
    ) -> CallBoundApprovalToken:
        """Atomically verify and consume ``token`` for this exact call.

        Checks issuance, single-use status, TTL expiry, policy version,
        and constant-time call-hash match before marking consumed.
        Raises :class:`ApprovalRejectedError` with a specific
        :class:`DenialReason` on any failure.
        """
        if not isinstance(token, CallBoundApprovalToken):
            raise ApprovalRejectedError(
                "Approval token is not a CallBoundApprovalToken; denying fail-closed",
                reason_code=DenialReason.INVALID_APPROVAL,
                tool=tool_name,
            )
        canon = canonical_call_payload(
            tool_name,
            arguments,
            resolver=resolver,
            policy_version=current_policy_version,
        )
        expected_hash = compute_call_hash(
            tool_name,
            arguments,
            _canonical_payload=canon,
        )
        with self._lock:
            entry = self._entries.get(token.token_id)
            if entry is None or entry.token != token:
                raise ApprovalRejectedError(
                    "Approval token is unknown or tampered; denying fail-closed",
                    reason_code=DenialReason.INVALID_APPROVAL,
                    tool=tool_name,
                )
            if entry.consumed:
                raise ApprovalRejectedError(
                    f"Approval token '{token.token_id}' was already consumed "
                    "(single-use); request a fresh approval",
                    reason_code=DenialReason.APPROVAL_REUSED,
                    tool=tool_name,
                )
            now = self._clock()
            if now >= entry.token.expires_at:
                raise ApprovalRejectedError(
                    f"Approval token '{token.token_id}' expired at "
                    f"{_iso_utc(entry.token.expires_at)}; request a fresh approval",
                    reason_code=DenialReason.APPROVAL_EXPIRED,
                    tool=tool_name,
                )
            if entry.token.policy_version != current_policy_version:
                raise ApprovalRejectedError(
                    f"Policy version moved since approval "
                    f"(approved={entry.token.policy_version!r}, "
                    f"current={current_policy_version!r}); denying fail-closed",
                    reason_code=DenialReason.POLICY_VERSION_MISMATCH,
                    tool=tool_name,
                )
            if entry.token.tool_name != tool_name or not hmac.compare_digest(
                entry.token.call_hash, expected_hash
            ):
                raise ApprovalRejectedError(
                    "Call payload changed after approval (hash mismatch); "
                    "request a fresh approval for the exact call",
                    reason_code=DenialReason.APPROVAL_HASH_MISMATCH,
                    tool=tool_name,
                )
            entry.consumed = True
            if entry.idempotency_hash is None:
                entry.idempotency_hash = compute_idempotency_hash(
                    tool_name, arguments, _canonical_payload=canon
                )
            entry.outcome = ApprovalOutcome(
                token_id=entry.token.token_id,
                call_hash=entry.token.call_hash,
                idempotency_key=entry.token.idempotency_key,
                state="pending",
                updated_at=now,
            )
            return entry.token

    def verify_snapshot(
        self,
        token: CallBoundApprovalToken,
        *,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        resolver: PayloadResolver | None = None,
        current_policy_version: str | None = None,
    ) -> None:
        """Re-verify an already-consumed token's hash right before execution (#105).

        Detects post-consume mutations to caller-owned argument dicts/lists/sets
        before invoking the underlying tool.
        """
        expected_hash = compute_call_hash(
            tool_name,
            arguments,
            resolver=resolver,
            policy_version=current_policy_version,
        )
        with self._lock:
            entry = self._entries.get(token.token_id)
            if entry is None or entry.token != token:
                raise ApprovalRejectedError(
                    "Approval token is unknown or tampered; denying fail-closed",
                    reason_code=DenialReason.INVALID_APPROVAL,
                    tool=tool_name,
                )
            if entry.token.policy_version != current_policy_version:
                raise ApprovalRejectedError(
                    f"Policy version moved since approval "
                    f"(approved={entry.token.policy_version!r}, "
                    f"current={current_policy_version!r}); denying fail-closed",
                    reason_code=DenialReason.POLICY_VERSION_MISMATCH,
                    tool=tool_name,
                )
            if entry.token.tool_name != tool_name or not hmac.compare_digest(
                entry.token.call_hash, expected_hash
            ):
                raise ApprovalRejectedError(
                    "Call payload mutated after approval consumption (hash mismatch); "
                    "denying fail-closed",
                    reason_code=DenialReason.APPROVAL_HASH_MISMATCH,
                    tool=tool_name,
                )

    def get_snapshot(self, token_id: str) -> Any:
        """Return the deeply frozen canonical snapshot captured at issuance (#105)."""
        with self._lock:
            entry = self._entries.get(token_id)
            return entry.snapshot if entry is not None else None

    def record_outcome(
        self,
        token_id: str,
        state: OutcomeState,
        *,
        detail: str | None = None,
    ) -> ApprovalOutcome:
        """Record execution outcome separately from approval consumption."""
        if state not in _VALID_OUTCOME_STATES:
            raise ValueError(
                f"outcome state must be one of {sorted(_VALID_OUTCOME_STATES)}, "
                f"got {state!r}"
            )
        with self._lock:
            entry = self._entries.get(token_id)
            if entry is None:
                raise KeyError(f"Unknown approval token_id: {token_id!r}")
            outcome = ApprovalOutcome(
                token_id=entry.token.token_id,
                call_hash=entry.token.call_hash,
                idempotency_key=entry.token.idempotency_key,
                state=state,
                updated_at=self._clock(),
                detail=detail,
            )
            entry.outcome = outcome
            if state == "unknown":
                self._unknown_call_hashes.add(entry.token.call_hash)
                if entry.idempotency_hash is not None:
                    self._unknown_idempotency_hashes.add(entry.idempotency_hash)
            else:
                still_unknown_call = any(
                    e.token.call_hash == entry.token.call_hash
                    and e.outcome is not None
                    and e.outcome.state == "unknown"
                    for e in self._entries.values()
                )
                if not still_unknown_call:
                    self._unknown_call_hashes.discard(entry.token.call_hash)
                if entry.idempotency_hash is not None:
                    still_unknown_idem = any(
                        e.idempotency_hash == entry.idempotency_hash
                        and e.outcome is not None
                        and e.outcome.state == "unknown"
                        for e in self._entries.values()
                    )
                    if not still_unknown_idem:
                        self._unknown_idempotency_hashes.discard(entry.idempotency_hash)
            return outcome

    def get_outcome(self, token_id_or_idempotency_key: str) -> ApprovalOutcome | None:
        """Look up outcome state by ``token_id`` or ``idempotency_key``."""
        with self._lock:
            entry = self._entries.get(token_id_or_idempotency_key)
            if entry is None:
                mapped = self._by_idempotency_key.get(token_id_or_idempotency_key)
                entry = self._entries.get(mapped) if mapped is not None else None
            return entry.outcome if entry is not None else None

    def is_consumed(self, token_id: str) -> bool:
        with self._lock:
            entry = self._entries.get(token_id)
            return bool(entry is not None and entry.consumed)
