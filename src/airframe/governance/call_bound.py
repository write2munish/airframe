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

import hashlib
import hmac
import math
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Literal

from airframe.governance.errors import (
    ApprovalRejectedError,
    DenialReason,
    safe_json_dumps,
)

DEFAULT_APPROVAL_TOKEN_TTL_SECONDS = 300.0  # 5 minutes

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
    raw_args = dict(arguments or {})
    if resolver is not None:
        try:
            resolved_args = dict(resolver(tool_name, raw_args))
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
    """SHA-256 hex digest of the canonical call payload (single path with display)."""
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
    serialised = safe_json_dumps(payload).encode("utf-8")
    return hashlib.sha256(serialised).hexdigest()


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
    __slots__ = ("token", "consumed", "outcome")

    def __init__(self, token: CallBoundApprovalToken) -> None:
        self.token = token
        self.consumed = False
        self.outcome: ApprovalOutcome | None = None


class CallBoundApprovalStore:
    """Thread-safe in-process ledger for single-use call-bound approval tokens.

    Tracks token issuance, atomic single-use consumption, policy-version
    re-verification, and execution outcome states (separate from approval
    state) keyed by ``token_id`` and optional ``idempotency_key``.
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
        bound_hash = (
            call_hash
            if call_hash is not None
            else compute_call_hash(
                tool_name,
                arguments,
                resolver=resolver,
                policy_version=policy_version,
            )
        )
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
            if bound_hash in self._unknown_call_hashes:
                raise ApprovalRejectedError(
                    "Call outcome is UNKNOWN for this exact call; "
                    "reconcile upstream status before issuing a new approval "
                    "(never re-approve an unknown-outcome call)",
                    reason_code=DenialReason.APPROVAL_REUSED,
                    tool=tool_name,
                )
            self._entries[token.token_id] = _TokenEntry(token)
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
            entry.outcome = ApprovalOutcome(
                token_id=entry.token.token_id,
                call_hash=entry.token.call_hash,
                idempotency_key=entry.token.idempotency_key,
                state="pending",
                updated_at=now,
            )
            return entry.token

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
            else:
                self._unknown_call_hashes.discard(entry.token.call_hash)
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
