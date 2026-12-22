"""Governance, circuit breakers, and unified budget tracking for autonomous agent runs."""

from __future__ import annotations

import re
import threading
import time
import uuid
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Callable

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
    """Raised when a human rejects a flagged high-risk operation."""
    pass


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


@dataclass(frozen=True)
class ApprovalRule:
    """Argument-aware approval: require a human when a tool argument
    crosses a threshold, e.g. ApprovalRule("refund_payment", "amount_inr", gt=5000).
    """

    tool: str
    argument: str
    gt: float | None = None
    lt: float | None = None
    equals: Any = None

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
        if self.gt is not None and value > self.gt:
            return True
        return self.lt is not None and value < self.lt


class HumanApprovalGate:
    """Flags destructive actions and requests human confirmation.

    Matching is on the action/tool name only, normalised across
    snake_case, camelCase and hyphenated forms. Argument values are
    never pattern-matched (``{"date_format": "ISO"}`` is not destructive);
    use ApprovalRule for argument-aware thresholds.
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
    ) -> None:
        self.sensitive_patterns = sensitive_patterns or self.DEFAULT_SENSITIVE_PATTERNS
        self.rules = rules or []

    @staticmethod
    def _normalise(name: str) -> str:
        spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
        return spaced.replace("_", " ").replace("-", " ")

    def requires_approval(
        self,
        command_or_action: str,
        arguments: dict[str, Any] | None = None,
    ) -> bool:
        """True if the action name is sensitive or an ApprovalRule matches.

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
            return any(rule.matches(name, arguments) for rule in self.rules)
        return False

    def request_approval(
        self,
        action_description: str,
        approval_callback: Callable[[str], bool],
    ) -> bool:
        """Request confirmation for an action via approval_callback."""
        approved = approval_callback(action_description)
        if not approved:
            raise ApprovalRejectedError(
                f"Operation rejected by human operator: '{action_description}'"
            )
        return True
