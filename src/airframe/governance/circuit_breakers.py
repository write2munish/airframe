"""Governance, circuit breakers, and unified budget tracking for autonomous agent runs."""

from __future__ import annotations

import fnmatch
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Iterable

if TYPE_CHECKING:
    from airframe.telemetry import AirframeTracer

from pydantic import BaseModel, ConfigDict, Field


class GovernanceError(RuntimeError):
    """Base exception for agent governance and circuit breaker violations."""
    pass


class BudgetExceededError(GovernanceError):
    """Raised when token or dollar budget ceilings are breached."""
    pass


class StallDetectedError(GovernanceError):
    """Raised when an agent is caught in an infinite loop or repetitive failure pattern."""
    pass


class RecursionDepthExceededError(GovernanceError):
    """Raised when sub-agent delegation exceeds the maximum allowed nesting depth."""
    pass


class ApprovalRejectedError(GovernanceError):
    """Raised when a human rejects a flagged high-risk operation.

    ``decision`` carries the identity-bound ApprovalDecision when one
    was returned, so the audit trace can record who was denied and why
    even though the call never executed.
    """

    def __init__(
        self, message: str, decision: ApprovalDecision | None = None
    ) -> None:
        super().__init__(message)
        self.decision = decision


class Budget(BaseModel):
    """Unified resource quotas and circuit breakers for workflows and agents.

    Eliminates duplicated budget schemas between workflow manifests and agent blueprints.
    Workflow defines default limits; individual agent blueprints can override.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    max_tokens: int = Field(default=150_000, description="Maximum total tokens allowed before halting.")
    max_turns: int = Field(default=20, description="Maximum turn iterations allowed.")
    timeout_seconds: int = Field(default=600, description="Max wall-clock seconds before timing out.")
    max_cost_usd: float | None = Field(
        default=None,
        alias="max_budget_usd",
        description="Maximum spend ceiling in USD.",
    )
    stall_threshold: int = Field(default=3, description="Consecutive failure count to trip stall detector.")

    def merge_with_override(self, override: Budget | None) -> Budget:
        """Create a merged budget where non-default override values take precedence."""
        if override is None:
            return self.model_copy()
        data = self.model_dump()
        override_data = override.model_dump(exclude_unset=True)
        data.update(override_data)
        return Budget.model_validate(data)


# Alias for backward compatibility
AgentBudget = Budget
GovernanceSpec = Budget


@dataclass(frozen=True)
class BudgetReservation:
    """In-flight budget hold debited atomically before spawning a task or invoking a model."""

    reservation_id: str
    tokens: int = 0
    cost_usd: float = 0.0
    label: str = ""
    expires_at: float | None = None  # monotonic clock; None = never expires


class BudgetTracker:
    """Monitors token usage and financial spend, enforcing hard budget ceilings via atomic reservations."""

    def __init__(
        self,
        max_tokens: int | None = None,
        max_cost_usd: float | None = None,
        budget: Budget | None = None,
        reservation_ttl_seconds: float | None = 300.0,
        tracer: AirframeTracer | None = None,
        on_reservation_expired: Callable[[BudgetReservation], None] | None = None,
        _clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``reservation_ttl_seconds``: holds not reconciled/refunded within
        this window expire and release back to the budget (lazy sweep on the
        next reserve/check; no background thread). ``None`` disables expiry.
        A hung call or dead process therefore cannot lock budget forever.
        """
        if reservation_ttl_seconds is not None and reservation_ttl_seconds <= 0:
            raise ValueError("reservation_ttl_seconds must be positive or None")
        self.max_tokens: int | None = budget.max_tokens if budget else max_tokens
        self.max_cost_usd: float | None = budget.max_cost_usd if budget else max_cost_usd
        self.reservation_ttl_seconds = reservation_ttl_seconds
        self.tracer = tracer
        self.on_reservation_expired = on_reservation_expired
        self._clock = _clock

        self._lock = threading.Lock()
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.total_tokens = 0
        self.total_cost_usd = 0.0
        self.reserved_tokens = 0
        self.reserved_cost_usd = 0.0
        self._active_reservations: dict[str, BudgetReservation] = {}

    @property
    def effective_tokens(self) -> int:
        """Return total committed plus currently reserved in-flight tokens."""
        with self._lock:
            expired = self._sweep_expired_locked()
            value = self.total_tokens + self.reserved_tokens
        self._emit_expired(expired)
        return value

    @property
    def effective_cost_usd(self) -> float:
        """Return total committed plus currently reserved in-flight spend in USD."""
        with self._lock:
            expired = self._sweep_expired_locked()
            value = self.total_cost_usd + self.reserved_cost_usd
        self._emit_expired(expired)
        return value

    @property
    def remaining_tokens(self) -> int | None:
        """Return remaining token headroom after committed and reserved holds, or None if uncapped."""
        if self.max_tokens is None:
            return None
        with self._lock:
            expired = self._sweep_expired_locked()
            value = max(0, self.max_tokens - (self.total_tokens + self.reserved_tokens))
        self._emit_expired(expired)
        return value

    @property
    def remaining_cost_usd(self) -> float | None:
        """Return remaining USD headroom after committed and reserved holds, or None if uncapped."""
        if self.max_cost_usd is None:
            return None
        with self._lock:
            expired = self._sweep_expired_locked()
            value = max(0.0, self.max_cost_usd - (self.total_cost_usd + self.reserved_cost_usd))
        self._emit_expired(expired)
        return value

    @property
    def active_reservations_count(self) -> int:
        """Return number of un-reconciled in-flight reservations."""
        with self._lock:
            expired = self._sweep_expired_locked()
            value = len(self._active_reservations)
        self._emit_expired(expired)
        return value

    def _sweep_expired_locked(self) -> list[BudgetReservation]:
        """Release expired holds back to budget. Caller holds self._lock."""
        now = self._clock()
        expired = [
            r for r in self._active_reservations.values()
            if r.expires_at is not None and r.expires_at <= now
        ]
        for r in expired:
            self._pop_reservation_locked(r)
        return expired

    def _emit_expired(self, expired: list[BudgetReservation]) -> None:
        """Audit-trace expiry events. Called WITHOUT self._lock held."""
        for r in expired:
            if self.tracer is not None:
                with self.tracer.start_span(
                    "budget:reservation_expired", kind="tool",
                    attributes={"event": "reservation_expired"},
                ) as span:
                    span.set_attribute("decision", "EXPIRED")
                    span.set_attribute("reservation_id", r.reservation_id)
                    span.set_attribute("label", r.label)
                    span.set_attribute("tokens", r.tokens)
                    span.set_attribute("cost_usd", r.cost_usd)
                    span.set_attribute(
                        "reason", "reservation TTL elapsed before reconcile/refund; "
                        "hold released back to budget",
                    )
            if self.on_reservation_expired is not None:
                self.on_reservation_expired(r)

    def sweep_expired(self) -> list[BudgetReservation]:
        """Release any expired reservations now; returns those released.

        Sweeping also happens lazily on reserve/check/reconcile, so calling
        this explicitly is optional (e.g. from a periodic health check).
        """
        with self._lock:
            expired = self._sweep_expired_locked()
        self._emit_expired(expired)
        return expired

    def reserve(
        self,
        estimated_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
        *,
        label: str = "",
        ttl_seconds: float | None = None,
    ) -> BudgetReservation:
        """Atomically verify remaining headroom and debit a pre-flight reservation.

        ``ttl_seconds`` overrides the tracker's reservation TTL for this
        hold only. Expired holds are swept first, so budget locked by a
        hung call is reclaimed before the headroom check.
        """
        if ttl_seconds is not None and ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        est_tokens = max(0, int(estimated_tokens))
        est_cost = max(0.0, float(estimated_cost_usd))
        ttl = ttl_seconds if ttl_seconds is not None else self.reservation_ttl_seconds

        expired: list[BudgetReservation] = []
        try:
            with self._lock:
                expired = self._sweep_expired_locked()
                projected_tokens = self.total_tokens + self.reserved_tokens + est_tokens
                if self.max_tokens is not None and projected_tokens > self.max_tokens:
                    raise BudgetExceededError(
                        f"Token budget exceeded on pre-flight reserve: {projected_tokens} "
                        f"(committed={self.total_tokens}, reserved={self.reserved_tokens}, "
                        f"requested={est_tokens}) > {self.max_tokens} ceiling."
                    )

                projected_cost = self.total_cost_usd + self.reserved_cost_usd + est_cost
                if self.max_cost_usd is not None and projected_cost > self.max_cost_usd + 1e-12:
                    raise BudgetExceededError(
                        f"Cost budget exceeded on pre-flight reserve: ${projected_cost:.4f} "
                        f"(committed=${self.total_cost_usd:.4f}, reserved=${self.reserved_cost_usd:.4f}, "
                        f"requested=${est_cost:.4f}) > ${self.max_cost_usd:.4f} ceiling."
                    )

                reservation = BudgetReservation(
                    reservation_id=uuid.uuid4().hex,
                    tokens=est_tokens,
                    cost_usd=est_cost,
                    label=label,
                    expires_at=(self._clock() + ttl) if ttl is not None else None,
                )
                self._active_reservations[reservation.reservation_id] = reservation
                self.reserved_tokens += est_tokens
                self.reserved_cost_usd += est_cost
                return reservation

        finally:
            self._emit_expired(expired)

    def renew(
        self,
        reservation: BudgetReservation,
        *,
        ttl_seconds: float | None = None,
    ) -> BudgetReservation:
        """Re-validate an in-flight hold before the governed call executes.

        A hold can expire while a human approval is pending (the default
        TTL is 300s; humans are slower). Without re-validation the call
        would execute on a released hold and only fail at reconcile —
        after its side effect, inviting a retry that executes twice.

        Atomically: if the hold is still active, extend its expiry; if it
        expired and was swept, re-reserve the same amount, raising
        ``BudgetExceededError`` if the freed budget has since been taken
        so the caller can deny *before* execution. Raises ``ValueError``
        for a reservation that is not in flight (already refunded or
        reconciled before expiry).
        """
        if ttl_seconds is not None and ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        ttl = ttl_seconds if ttl_seconds is not None else self.reservation_ttl_seconds
        expired: list[BudgetReservation] = []
        try:
            with self._lock:
                expired = self._sweep_expired_locked()
                now = self._clock()
                if reservation.reservation_id in self._active_reservations:
                    renewed = replace(
                        reservation,
                        expires_at=(now + ttl) if ttl is not None else None,
                    )
                    self._active_reservations[reservation.reservation_id] = renewed
                    return renewed
                if reservation.expires_at is None or reservation.expires_at > now:
                    raise ValueError("reservation is not active; cannot renew")
                # Expired and swept: re-reserve the same amount or deny.
                projected_tokens = (
                    self.total_tokens + self.reserved_tokens + reservation.tokens
                )
                if self.max_tokens is not None and projected_tokens > self.max_tokens:
                    raise BudgetExceededError(
                        f"Token budget exceeded on reservation renew: "
                        f"{projected_tokens} > {self.max_tokens} ceiling."
                    )
                projected_cost = (
                    self.total_cost_usd + self.reserved_cost_usd + reservation.cost_usd
                )
                if (
                    self.max_cost_usd is not None
                    and projected_cost > self.max_cost_usd + 1e-12
                ):
                    raise BudgetExceededError(
                        f"Cost budget exceeded on reservation renew: "
                        f"${projected_cost:.4f} > ${self.max_cost_usd:.4f} ceiling."
                    )
                renewed = replace(
                    reservation,
                    expires_at=(now + ttl) if ttl is not None else None,
                )
                self._active_reservations[reservation.reservation_id] = renewed
                self.reserved_tokens += reservation.tokens
                self.reserved_cost_usd += reservation.cost_usd
                return renewed
        finally:
            self._emit_expired(expired)

    def _pop_reservation_locked(self, reservation: BudgetReservation) -> bool:
        """Remove an active reservation while holding self._lock (idempotent)."""
        active = self._active_reservations.pop(reservation.reservation_id, None)
        if active is None:
            return False
        self.reserved_tokens = max(0, self.reserved_tokens - active.tokens)
        self.reserved_cost_usd = max(0.0, self.reserved_cost_usd - active.cost_usd)
        if not self._active_reservations:
            self.reserved_tokens = 0
            self.reserved_cost_usd = 0.0
        return True

    def _commit_and_check_locked(
        self,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float = 0.0,
    ) -> None:
        """Commit actual usage while holding self._lock and validate budget ceilings."""
        self.total_input_tokens += input_tokens
        self.total_output_tokens += output_tokens
        self.total_tokens += input_tokens + output_tokens
        self.total_cost_usd += cost_usd

        if self.max_tokens is not None and self.total_tokens > self.max_tokens:
            raise BudgetExceededError(
                f"Token budget exceeded: {self.total_tokens} > {self.max_tokens} ceiling."
            )

        if self.max_cost_usd is not None and self.total_cost_usd > self.max_cost_usd + 1e-12:
            raise BudgetExceededError(
                f"Cost budget exceeded: ${self.total_cost_usd:.4f} > ${self.max_cost_usd:.4f} ceiling."
            )

    def release(self, reservation: BudgetReservation | None) -> bool:
        """Release an unspent pre-flight reservation back to available budget (idempotent)."""
        if reservation is None:
            return False
        with self._lock:
            expired = self._sweep_expired_locked()
            released = self._pop_reservation_locked(reservation)
        self._emit_expired(expired)
        # False if it had already expired: hold was released by the sweep,
        # so a late refund must not credit the budget a second time.
        return released

    def refund(self, reservation: BudgetReservation | None) -> bool:
        """Refund an unspent reservation after a failed or cancelled call (alias for release)."""
        return self.release(reservation)

    def reconcile(
        self,
        reservation: BudgetReservation | None,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float = 0.0,
    ) -> None:
        """Release reservation, commit actual consumption, and verify hard ceilings.

        Safe after expiry: if the hold already expired and was swept, the
        pop is a no-op and only actual consumption is committed — the
        budget is never credited twice.
        """
        expired: list[BudgetReservation] = []
        try:
            with self._lock:
                expired = self._sweep_expired_locked()
                if reservation is not None:
                    self._pop_reservation_locked(reservation)
                self._commit_and_check_locked(
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cost_usd=cost_usd,
                )
        finally:
            self._emit_expired(expired)

    def record_usage(
        self,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float = 0.0,
    ) -> None:
        """Record token consumption and check against budget ceilings."""
        expired: list[BudgetReservation] = []
        try:
            with self._lock:
                expired = self._sweep_expired_locked()
                self._commit_and_check_locked(
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cost_usd=cost_usd,
                )
        finally:
            self._emit_expired(expired)


class StallDetector:
    """Detects repetitive tool-call loops and consecutive recurring failure traps."""

    def __init__(self, stall_threshold: int = 3) -> None:
        self.stall_threshold = stall_threshold
        self._last_signature: str | None = None
        self._consecutive_failures = 0

    def record_attempt(
        self,
        action_signature: str,
        success: bool,
        error_message: str | None = None,
    ) -> None:
        """Record an attempted action and trip circuit breaker if repeating failures occur."""
        normalized_sig = action_signature.strip()

        if success:
            self._consecutive_failures = 0
            self._last_signature = None
            return

        # Failure occurred
        if self._last_signature == normalized_sig:
            self._consecutive_failures += 1
        else:
            self._last_signature = normalized_sig
            self._consecutive_failures = 1

        if self._consecutive_failures >= self.stall_threshold:
            raise StallDetectedError(
                f"Agent stalled: Action '{normalized_sig}' failed {self._consecutive_failures} "
                f"consecutive times without progress.\nLast error: {error_message or 'Unknown'}"
            )


class RecursionLimiter:
    """Enforces maximum sub-agent nesting depth to prevent runaway agent spawning trees."""

    def __init__(self, max_depth: int = 2) -> None:
        self.max_depth = max_depth

    def check_depth(self, current_depth: int) -> None:
        """Verify that spawning another sub-agent does not exceed the depth limit."""
        if current_depth > self.max_depth:
            raise RecursionDepthExceededError(
                f"Sub-agent delegation depth {current_depth} exceeds maximum ceiling of {self.max_depth}."
            )


def _normalise_auth_methods(
    methods: Iterable[str] | None,
) -> tuple[str, ...] | None:
    """Validate/normalise an auth-method allowlist. None = no restriction.

    Method names compare case-insensitively (``Passkey`` == ``passkey``)
    and are stored sorted for deterministic reasons and traces. An empty
    allowlist would deny every approval, so it is a config error.
    """
    if methods is None:
        return None
    if isinstance(methods, str):
        raise ValueError(
            "allowed_auth_methods must be a collection of method names, "
            "not a single string"
        )
    normalised = set()
    for method in methods:
        if not isinstance(method, str) or not method.strip():
            raise ValueError(
                f"allowed_auth_methods entries must be non-empty strings, "
                f"got {method!r}"
            )
        normalised.add(method.strip().lower())
    if not normalised:
        raise ValueError(
            "allowed_auth_methods must name at least one method; "
            "use None for no restriction"
        )
    return tuple(sorted(normalised))


@dataclass(frozen=True)
class ApprovalRule:
    """Argument-aware approval: require a human when a tool argument
    crosses a threshold, e.g. ApprovalRule("refund_payment", "amount_inr", gt=5000).

    ``allowed_auth_methods`` adds step-up authentication to the rule:
    when the rule matches, the approver must have authenticated with
    one of those methods (e.g. ``{"passkey", "hardware_key"}``), so a
    fresh SMS OTP is not enough for a high-value refund.
    """

    tool: str
    argument: str
    gt: float | None = None
    lt: float | None = None
    equals: Any = None
    allowed_auth_methods: Iterable[str] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "allowed_auth_methods",
            _normalise_auth_methods(self.allowed_auth_methods),
        )

    def matches(self, tool_name: str, arguments: dict[str, Any]) -> bool:
        if tool_name != self.tool or self.argument not in arguments:
            return False
        value = arguments[self.argument]
        if self.equals is not None:
            return bool(value == self.equals)
        if isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                return False
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return False
        if not math.isfinite(value):
            # NaN compares False against every threshold, so without this
            # a NaN amount would slip past the rule entirely. Force the
            # approval gate, which denies non-finite amounts outright.
            return True
        if self.gt is not None and value > self.gt:
            return True
        return self.lt is not None and value < self.lt


def _to_epoch(value: datetime | float | int | None) -> float | None:
    """Normalise a timestamp to epoch seconds. Naive datetimes are UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    return float(value)


def _iso(epoch: float | None) -> str | None:
    if epoch is None or not math.isfinite(epoch):
        return None
    try:
        return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


@dataclass(frozen=True)
class Delegation:
    """The mandate an approver acts under: which tools, up to what
    amount, until when. ``tools=None`` means any tool; entries may use
    ``*`` wildcards. ``max_amount=None`` means no amount ceiling; when
    set, the amount is read from ``amount_argument`` (auto-detected
    from common names like ``amount_inr`` when not given, binding the
    largest amount-like argument present) and a call whose amount
    cannot be verified — including a non-finite amount — is denied,
    fail closed.
    ``expires_at=None`` is a standing delegation.
    """

    tools: tuple[str, ...] | None = None
    max_amount: float | None = None
    amount_argument: str | None = None
    expires_at: datetime | float | None = None
    granted_by: str | None = None

    def covers_tool(self, tool_name: str) -> bool:
        if self.tools is None:
            return True
        return any(fnmatch.fnmatchcase(tool_name, pattern) for pattern in self.tools)


@dataclass(frozen=True)
class ApprovalDecision:
    """Identity-bound approval: who approved, how they authenticated,
    how fresh that authentication is, and under what delegation.

    Return this from ``approval_callback`` instead of a plain bool to
    get gate validation (expired delegation, out-of-scope tool, amount
    above ceiling, stale auth) and an audit trace that names the
    approver. Plain bool returns keep working unchanged. Never put
    secrets (tokens, OTPs) in these fields — they land in the trace.
    """

    approved: bool = True
    approver: str | None = None
    auth_method: str | None = None
    authenticated_at: datetime | float | None = None
    delegation: Delegation | None = None
    reason: str | None = None
    # Set by the gate (not the callback) when an auth-method allowlist
    # applies to this call, so the trace records required vs presented.
    required_auth_methods: tuple[str, ...] | None = None

    def trace_attributes(self) -> dict[str, Any]:
        """Audit-span attributes. Identity and mandate, never secrets."""
        attrs: dict[str, Any] = {}
        if self.approver is not None:
            attrs["approval.approver"] = self.approver
        if self.auth_method is not None:
            attrs["approval.auth_method"] = self.auth_method
        if self.required_auth_methods is not None:
            attrs["approval.required_auth_methods"] = ",".join(
                self.required_auth_methods
            )
        authenticated = _iso(_to_epoch(self.authenticated_at))
        if authenticated is not None:
            attrs["approval.authenticated_at"] = authenticated
        if self.delegation is not None:
            delegation = self.delegation
            if delegation.tools is not None:
                attrs["approval.delegation_tools"] = ",".join(delegation.tools)
            if delegation.max_amount is not None:
                attrs["approval.delegation_max_amount"] = delegation.max_amount
            expires = _iso(_to_epoch(delegation.expires_at))
            if expires is not None:
                attrs["approval.delegation_expires_at"] = expires
            if delegation.granted_by is not None:
                attrs["approval.delegation_granted_by"] = delegation.granted_by
        return attrs


# Amount argument names auto-detected for delegation ceilings.
_AMOUNT_ARGUMENTS = (
    "amount", "amount_inr", "amount_usd", "amount_eur", "total_amount",
    "total", "value", "price", "cost", "cost_usd",
)


class HumanApprovalGate:
    """Flags destructive actions and requests human confirmation.

    Matching is on the action/tool name only, normalised across
    snake_case, camelCase and hyphenated forms. Argument values are
    never pattern-matched (``{"date_format": "ISO"}`` is not destructive);
    use ApprovalRule for argument-aware thresholds.

    Identity-bound approval (#48): when the callback returns an
    ApprovalDecision, the gate validates it before execution — expired
    delegation, out-of-scope tool and amount above the delegation
    ceiling deny. ``max_auth_age_seconds`` additionally denies stale
    authentication (the SIM-swap shape: a perfectly enforced gate
    approving for the wrong person on an old session), and
    ``require_identity=True`` denies approvals that name no approver.
    Both are opt-in; plain bool callbacks are unaffected unless set.

    Auth-method allowlist (#54): ``allowed_auth_methods`` ranks method
    strength, which freshness alone does not — a fresh SMS OTP is not
    a passkey. With ``auth_method_amount_threshold`` the allowlist is
    step-up auth, applying only above that amount (payments style);
    without it, it applies to every approval. A matching
    ``ApprovalRule(allowed_auth_methods=...)`` narrows further; gate
    and rule allowlists intersect. When an allowlist applies, an
    approval presenting no method — including a plain bool callback —
    denies fail-closed.
    """

    DEFAULT_SENSITIVE_PATTERNS = [
        r"\brm\s+-[rf]{1,2}\b",
        r"\bdelete\b",
        r"\bdrop\s+(table|database|schema)\b",
        r"\bpush\s+--force\b",
        r"\bformat\s+(disk|drive|volume)\b",
        r"\bshutdown\b",
        r"\b(wire\s+transfer|payout|chargeback)\b",
        r"\b(destroy|purge|wipe|terminate)\b",
    ]

    def __init__(
        self,
        sensitive_patterns: list[str] | None = None,
        rules: list[ApprovalRule] | None = None,
        max_auth_age_seconds: float | None = None,
        require_identity: bool = False,
        allowed_auth_methods: Iterable[str] | None = None,
        auth_method_amount_threshold: float | None = None,
        auth_method_amount_argument: str | None = None,
        _clock: Callable[[], float] = time.time,
    ) -> None:
        if max_auth_age_seconds is not None and (
            not math.isfinite(max_auth_age_seconds) or max_auth_age_seconds <= 0
        ):
            raise ValueError("max_auth_age_seconds must be positive or None")
        if auth_method_amount_threshold is not None:
            if allowed_auth_methods is None:
                raise ValueError(
                    "auth_method_amount_threshold requires allowed_auth_methods"
                )
            if (
                not math.isfinite(auth_method_amount_threshold)
                or auth_method_amount_threshold < 0
            ):
                raise ValueError(
                    "auth_method_amount_threshold must be finite and >= 0"
                )
        self.sensitive_patterns = sensitive_patterns or self.DEFAULT_SENSITIVE_PATTERNS
        self.rules = rules or []
        self.max_auth_age_seconds = max_auth_age_seconds
        self.require_identity = require_identity
        self.allowed_auth_methods = _normalise_auth_methods(allowed_auth_methods)
        self.auth_method_amount_threshold = auth_method_amount_threshold
        self.auth_method_amount_argument = auth_method_amount_argument
        self._clock = _clock

    @staticmethod
    def _normalise(name: str) -> str:
        spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
        return spaced.replace("_", " ").replace("-", " ")

    def requires_approval(
        self,
        command_or_action: str,
        arguments: dict[str, Any] | None = None,
    ) -> bool:
        """True if the action name is sensitive, an ApprovalRule matches,
        or the step-up auth threshold is crossed.

        ``command_or_action`` is the tool/action name. For backwards
        compatibility a full action string is accepted, but only its
        first token (the name) is matched when arguments are given.
        """
        name = command_or_action.split()[0] if arguments is not None else command_or_action
        normalised = self._normalise(name)
        # Shell-style tools: the command argument IS the action.
        if arguments and isinstance(arguments.get("command"), str):
            normalised += " " + arguments["command"]
        for pattern in self.sensitive_patterns:
            if re.search(pattern, normalised, flags=re.IGNORECASE):
                return True
        if arguments is not None:
            if any(rule.matches(name, arguments) for rule in self.rules):
                return True
            return self._step_up_triggered(arguments)
        return False

    def _step_up_triggered(self, arguments: dict[str, Any]) -> bool:
        """True when the auth-method amount threshold demands approval.

        The threshold is a trigger, not just a validator: a gate
        configured with only ``allowed_auth_methods`` +
        ``auth_method_amount_threshold`` (no ApprovalRule, tool name
        not sensitive) must still stop a high-value call, or "above
        10,000 only strong methods approve" approves nothing at all.
        Magnitude binds, so a negative amount cannot slip under.
        An amount-like argument that is present but unverifiable
        (non-finite, unparseable) cannot prove it is below the
        threshold, so it triggers too; no amount argument at all
        does not — a balance check is not a high-value call.
        """
        if (
            self.allowed_auth_methods is None
            or self.auth_method_amount_threshold is None
        ):
            return False
        amount = self._call_amount(self.auth_method_amount_argument, arguments)
        if amount is not None:
            return abs(amount) > self.auth_method_amount_threshold
        names = (
            (self.auth_method_amount_argument,)
            if self.auth_method_amount_argument
            else _AMOUNT_ARGUMENTS
        )
        return any(
            name in arguments and arguments[name] is not None for name in names
        )

    def request_approval(
        self,
        action_description: str,
        approval_callback: Callable[[str], bool | ApprovalDecision],
        tool_name: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> ApprovalDecision:
        """Request confirmation via approval_callback and validate it.

        The callback may return a plain bool (unchanged behaviour) or
        an ApprovalDecision carrying approver identity, auth freshness
        and delegation. Every denial raises ApprovalRejectedError
        before execution, with the reason and the decision attached
        for the audit trace.
        """
        raw = approval_callback(action_description)
        if isinstance(raw, bool):
            decision = ApprovalDecision(approved=raw)
        elif isinstance(raw, ApprovalDecision):
            decision = raw
        else:
            raise ApprovalRejectedError(
                "approval_callback must return bool or ApprovalDecision, "
                f"got {type(raw).__name__}; denying fail-closed"
            )
        # Stamp what this call required so ALLOW and DENY traces both
        # record required vs presented method. The gate owns this
        # field; a callback-supplied value is overwritten/cleared.
        required = self._required_auth_methods(tool_name, arguments or {})
        if required is not None or decision.required_auth_methods is not None:
            decision = replace(decision, required_auth_methods=required)
        if decision.approved is not True:
            # Only a literal True approves: a truthy non-bool such as
            # "false" must never read as a yes.
            detail = f": {decision.reason}" if decision.reason else ""
            raise ApprovalRejectedError(
                f"Operation rejected by human operator: '{action_description}'{detail}",
                decision=decision,
            )
        self._validate_decision(decision, tool_name, arguments or {})
        return decision

    def _required_auth_methods(
        self, tool_name: str | None, arguments: dict[str, Any]
    ) -> tuple[str, ...] | None:
        """Auth methods this call demands, or None if unrestricted.

        Gate allowlist (step-up above the amount threshold when set;
        an amount that cannot be verified cannot prove it is below
        the threshold, so the allowlist applies — fail closed) and
        matching-rule allowlists intersect: every applicable policy
        must be satisfied.
        """
        required: set[str] | None = None

        def narrow(methods: tuple[str, ...]) -> None:
            nonlocal required
            required = set(methods) if required is None else required & set(methods)

        if self.allowed_auth_methods is not None:
            if self.auth_method_amount_threshold is None:
                narrow(self.allowed_auth_methods)
            else:
                amount = self._call_amount(
                    self.auth_method_amount_argument, arguments
                )
                if (
                    amount is None
                    or abs(amount) > self.auth_method_amount_threshold
                ):
                    narrow(self.allowed_auth_methods)
        if tool_name is not None:
            for rule in self.rules:
                if rule.allowed_auth_methods is not None and rule.matches(
                    tool_name, arguments
                ):
                    narrow(rule.allowed_auth_methods)  # type: ignore[arg-type]
        if required is None:
            return None
        return tuple(sorted(required))

    def _validate_decision(
        self,
        decision: ApprovalDecision,
        tool_name: str | None,
        arguments: dict[str, Any],
    ) -> None:
        """Identity, freshness and delegation checks. Deny = raise."""
        now = self._clock()

        def deny(reason: str) -> None:
            raise ApprovalRejectedError(
                f"Approval denied before execution: {reason}", decision=decision
            )

        approver = decision.approver if isinstance(decision.approver, str) else ""
        if self.require_identity and not approver.strip():
            deny("gate requires an identified approver, decision names none")

        # A non-finite amount compares False against every ceiling and
        # threshold, so it can never be verified — deny it outright,
        # delegation or not.
        for name in _AMOUNT_ARGUMENTS:
            if name in arguments and self._is_nonfinite_amount(arguments[name]):
                deny(
                    f"amount argument '{name}' is not a finite number; "
                    "denying fail-closed"
                )

        if self.max_auth_age_seconds is not None:
            authenticated_at = _to_epoch(decision.authenticated_at)
            if authenticated_at is not None and not math.isfinite(authenticated_at):
                deny("authenticated_at is not a finite timestamp; refusing to trust it")
            if authenticated_at is None:
                deny(
                    "gate requires auth freshness "
                    f"(max {self.max_auth_age_seconds:.0f}s) but the decision "
                    "carries no authenticated_at"
                )
            age = now - authenticated_at  # type: ignore[operator]
            if age < -60:
                deny("authenticated_at is in the future; refusing to trust it")
            if age > self.max_auth_age_seconds:
                deny(
                    f"stale authentication: approver authenticated {age:.0f}s ago, "
                    f"gate allows {self.max_auth_age_seconds:.0f}s "
                    f"(auth_method={decision.auth_method or 'unknown'}) — "
                    "re-authenticate and approve again"
                )

        required_methods = decision.required_auth_methods
        if required_methods is not None:
            presented = (
                decision.auth_method.strip().lower()
                if isinstance(decision.auth_method, str)
                else ""
            )
            required_text = ", ".join(required_methods) or "(none — conflicting allowlists)"
            if not presented:
                deny(
                    "gate requires auth method in "
                    f"{{{required_text}}} but the approval carries no "
                    "auth_method; denying fail-closed"
                )
            if presented not in required_methods:
                deny(
                    f"auth method '{decision.auth_method}' is not allowed "
                    f"for this call; required: {{{required_text}}} — "
                    "re-authenticate with a stronger method and approve again"
                )

        delegation = decision.delegation
        if delegation is None:
            return
        expires_at = _to_epoch(delegation.expires_at)
        if expires_at is not None and not math.isfinite(expires_at):
            deny(
                "delegation expires_at is not a finite timestamp; "
                "use None for a standing delegation"
            )
        if expires_at is not None and expires_at <= now:
            deny(
                f"delegation expired at {_iso(expires_at)}; "
                f"approver {decision.approver or 'unknown'} no longer holds this mandate"
            )
        if tool_name is not None and not delegation.covers_tool(tool_name):
            deny(
                f"tool '{tool_name}' is outside the delegation scope "
                f"{list(delegation.tools or ())}"
            )
        if delegation.max_amount is not None:
            if not math.isfinite(delegation.max_amount):
                deny("delegation max_amount is not a finite number")
            amount = self._call_amount(delegation.amount_argument, arguments)
            if amount is None:
                deny(
                    "delegation caps amount at "
                    f"{delegation.max_amount} but no amount argument could be "
                    "verified for this call; denying fail-closed"
                )
            elif abs(amount) > delegation.max_amount:
                deny(
                    f"amount {amount} exceeds delegation ceiling "
                    f"{delegation.max_amount}"
                )

    @staticmethod
    def _is_nonfinite_amount(value: Any) -> bool:
        if isinstance(value, str):
            try:
                value = float(value)
            except ValueError:
                return False
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and not math.isfinite(value)
        )

    @staticmethod
    def _call_amount(
        amount_argument: str | None, arguments: dict[str, Any]
    ) -> float | None:
        names = (amount_argument,) if amount_argument else _AMOUNT_ARGUMENTS
        amounts: list[float] = []
        for name in names:
            if name is None or name not in arguments:
                continue
            value = arguments[name]
            if isinstance(value, str):
                try:
                    value = float(value)
                except ValueError:
                    return None
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if not math.isfinite(value):
                    return None
                amounts.append(float(value))
            else:
                return None
        if not amounts:
            return None
        # Auto-detection can match several amount-like arguments (a
        # small ``amount`` fee beside a large ``amount_inr`` principal).
        # The ceiling must bind the largest of them by magnitude,
        # never whichever name happens to be checked first, and a
        # negative principal must not hide behind a small positive fee.
        return max(amounts, key=abs)
