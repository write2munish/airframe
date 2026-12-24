"""Atomic budget gating: reserve / reconcile / refund, TTL expiry."""

from __future__ import annotations

import logging
import math
import numbers
import threading
import time
import uuid
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Callable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from airframe.governance.errors import BudgetExceededError, StallDetectedError

logger = logging.getLogger(__name__)


def _finite(value: float) -> bool:
    """math.isfinite that survives huge ints (OverflowError)."""
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


# A single token amount/cap beyond int64 range is a caller bug (or an
# agent-supplied absurdity), not a budget: rejecting it up front keeps
# every later comparison/format safe from OverflowError and the int
# string-conversion digit limit (#70).
_MAX_TOKEN_AMOUNT = 2**63 - 1


def _validate_token_amount(value: Any, field: str) -> int:
    """Strict token count: a real int (never bool/str/float), in range.

    Every invalid shape raises ``ValueError`` — never a raw
    ``TypeError``/``OverflowError`` from a comparison or conversion
    deep inside the tracker (#70).
    """
    if isinstance(value, bool) or not isinstance(value, numbers.Integral):
        raise ValueError(
            f"{field} must be an integer token count, "
            f"got {type(value).__name__}"
        )
    amount = int(value)
    if amount < 0 or amount > _MAX_TOKEN_AMOUNT:
        raise ValueError(
            f"{field} must be between 0 and {_MAX_TOKEN_AMOUNT}"
        )
    return amount


def _validate_money_amount(value: Any, field: str) -> float:
    """Strict USD amount: int/float/Decimal/Fraction, finite, >= 0.

    Bool and numeric strings are rejected (a ``"1.00"`` cap silently
    coerced — or crashing a later comparison — is a config bug), and
    a finite magnitude too large for float (``10**400``) raises
    ``ValueError`` instead of a raw ``OverflowError`` (#70).
    """
    if isinstance(value, bool) or not isinstance(
        value, (numbers.Real, Decimal)
    ):
        raise ValueError(
            f"{field} must be a number, got {type(value).__name__}"
        )
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{field} must be finite and >= 0")
    elif not _finite(value):  # type: ignore[arg-type]
        raise ValueError(f"{field} must be finite and >= 0")
    if value < 0:
        raise ValueError(f"{field} must be finite and >= 0")
    try:
        return float(value)
    except OverflowError:
        raise ValueError(
            f"{field} is too large to represent as a USD amount"
        ) from None


def _validate_ttl(value: Any, field: str) -> float:
    """Strict TTL seconds: numeric (never bool/str), finite, > 0."""
    if isinstance(value, bool) or not isinstance(
        value, (numbers.Real, Decimal)
    ):
        raise ValueError(
            f"{field} must be a number of seconds or None, "
            f"got {type(value).__name__}"
        )
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{field} must be positive or None")
    elif not _finite(value):  # type: ignore[arg-type]
        raise ValueError(f"{field} must be positive or None")
    if value <= 0:
        raise ValueError(f"{field} must be positive or None")
    try:
        return float(value)
    except OverflowError:
        raise ValueError(f"{field} is too large") from None


if TYPE_CHECKING:
    from airframe.telemetry import AirframeTracer


class Budget(BaseModel):
    """Enforced budget ceilings for BudgetTracker (tokens and/or USD)."""

    # extra="forbid": a typo'd cap (max_cost=...) must raise, not
    # silently drop the ceiling.
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    max_tokens: int = Field(default=150_000, description="Maximum total tokens allowed before halting.")
    max_cost_usd: float | None = Field(
        default=None,
        alias="max_budget_usd",
        description="Maximum spend ceiling in USD.",
    )

    # Pydantic would happily coerce Budget(max_tokens="100") / True->1;
    # a cap is policy, so its type is validated strictly (#70) with
    # the same rules BudgetTracker's scalar arguments get.
    @field_validator("max_tokens", mode="before")
    @classmethod
    def _validate_max_tokens(cls, value: Any) -> int:
        return _validate_token_amount(value, "max_tokens")

    @field_validator("max_cost_usd", mode="before")
    @classmethod
    def _validate_max_cost_usd(cls, value: Any) -> float | None:
        if value is None:
            return None
        return _validate_money_amount(value, "max_cost_usd")


@dataclass(frozen=True)
class BudgetReservation:
    """In-flight budget hold debited atomically before spawning a task or invoking a model."""

    reservation_id: str
    tokens: int = 0
    cost_usd: float = 0.0
    label: str = ""
    expires_at: float | None = None  # monotonic clock; None = never expires

    def __post_init__(self) -> None:
        # A hand-built/forged reservation must not corrupt the
        # tracker's reserved totals when it is renewed/reconciled.
        if not isinstance(self.reservation_id, str) or not self.reservation_id:
            raise ValueError("reservation_id must be a non-empty string")
        object.__setattr__(
            self, "tokens", _validate_token_amount(self.tokens, "tokens")
        )
        object.__setattr__(
            self, "cost_usd", _validate_money_amount(self.cost_usd, "cost_usd")
        )
        if not isinstance(self.label, str):
            raise ValueError("label must be a string")
        if self.expires_at is not None:
            expires = self.expires_at
            if isinstance(expires, bool) or not isinstance(
                expires, (numbers.Real, Decimal)
            ):
                raise ValueError("expires_at must be a number or None")
            try:
                expires_float = float(expires)
            except OverflowError:
                raise ValueError("expires_at is too large") from None
            if not math.isfinite(expires_float):
                raise ValueError("expires_at must be finite or None")
            object.__setattr__(self, "expires_at", expires_float)


class BudgetTracker:
    """Monitors token usage and financial spend, enforcing hard budget ceilings via atomic reservations."""

    def __init__(
        self,
        max_tokens: int | None = None,
        max_cost_usd: float | None = None,
        budget: Budget | None = None,
        reservation_ttl_seconds: float | None = 300.0,
        pin_ttl_seconds: float | None = None,
        tracer: AirframeTracer | None = None,
        on_reservation_expired: Callable[[BudgetReservation], None] | None = None,
        _clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``reservation_ttl_seconds``: holds not reconciled/refunded within
        this window expire and release back to the budget (lazy sweep on the
        next reserve/check; no background thread). ``None`` disables expiry.
        A hung call or dead process therefore cannot lock budget forever.

        ``pin_ttl_seconds``: bounded execution deadline for a pinned
        (in-flight) hold; see ``pin()``. ``None`` (default) derives
        it as 10x ``reservation_ttl_seconds``.

        Caps come from ``budget`` XOR the scalar ``max_tokens`` /
        ``max_cost_usd`` arguments: passing both used to silently drop
        the scalars, so it now raises. Cap types are strict (bool/str
        caps raise ``ValueError``; a NaN ceiling would compare False
        against every spend and silently uncap the budget).
        """
        if budget is not None and not isinstance(budget, Budget):
            raise ValueError(
                f"budget must be a Budget or None, got {type(budget).__name__}"
            )
        if budget is not None and (
            max_tokens is not None or max_cost_usd is not None
        ):
            raise ValueError(
                "pass caps via budget= or max_tokens=/max_cost_usd=, "
                "not both (the scalar caps would be silently dropped)"
            )
        if budget is not None:
            # Re-validate: Budget fields are mutable after construction.
            self.max_tokens: int | None = _validate_token_amount(
                budget.max_tokens, "max_tokens"
            )
            self.max_cost_usd: float | None = (
                None
                if budget.max_cost_usd is None
                else _validate_money_amount(budget.max_cost_usd, "max_cost_usd")
            )
        else:
            self.max_tokens = (
                None
                if max_tokens is None
                else _validate_token_amount(max_tokens, "max_tokens")
            )
            self.max_cost_usd = (
                None
                if max_cost_usd is None
                else _validate_money_amount(max_cost_usd, "max_cost_usd")
            )
        self.reservation_ttl_seconds = (
            None
            if reservation_ttl_seconds is None
            else _validate_ttl(
                reservation_ttl_seconds, "reservation_ttl_seconds"
            )
        )
        self.pin_ttl_seconds = (
            None
            if pin_ttl_seconds is None
            else _validate_ttl(pin_ttl_seconds, "pin_ttl_seconds")
        )
        if on_reservation_expired is not None and not callable(
            on_reservation_expired
        ):
            raise ValueError("on_reservation_expired must be callable or None")
        if not callable(_clock):
            raise ValueError("_clock must be callable")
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
        """Audit-trace expiry events. Called WITHOUT self._lock held.

        Guarded (#61): the holds are already released, so a tracer or
        callback failure must not break the reserve/check that swept
        them — but it is logged, never swallowed silently.
        """
        for r in expired:
            if self.tracer is not None:
                try:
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
                except Exception:
                    logger.exception(
                        "failed to audit-trace reservation expiry %s",
                        r.reservation_id,
                    )
            if self.on_reservation_expired is not None:
                try:
                    self.on_reservation_expired(r)
                except Exception:
                    logger.exception(
                        "on_reservation_expired callback failed for %s",
                        r.reservation_id,
                    )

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
        # Validate before any mutation (incl. the expiry sweep):
        # bool/str/huge estimates raise ValueError, never raw
        # TypeError/OverflowError from a comparison (#70).
        est_tokens = _validate_token_amount(
            estimated_tokens, "estimated_tokens"
        )
        est_cost = _validate_money_amount(
            estimated_cost_usd, "estimated_cost_usd"
        )
        if not isinstance(label, str):
            raise ValueError("label must be a string")
        ttl = (
            _validate_ttl(ttl_seconds, "ttl_seconds")
            if ttl_seconds is not None
            else self.reservation_ttl_seconds
        )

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
                if not math.isfinite(projected_cost):
                    # Uncapped, but finite inputs summed past float
                    # range: never let reserved totals go inf.
                    raise ValueError(
                        "estimated_cost_usd would overflow the reserved total"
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
        if not isinstance(reservation, BudgetReservation):
            raise ValueError(
                "reservation must be a BudgetReservation, "
                f"got {type(reservation).__name__}"
            )
        # Re-validate the hold's amounts: a forged reservation
        # (object.__setattr__ past the frozen dataclass) must not
        # re-reserve a bool/str/huge amount.
        hold_tokens = _validate_token_amount(reservation.tokens, "tokens")
        hold_cost = _validate_money_amount(reservation.cost_usd, "cost_usd")
        ttl = (
            _validate_ttl(ttl_seconds, "ttl_seconds")
            if ttl_seconds is not None
            else self.reservation_ttl_seconds
        )
        expired: list[BudgetReservation] = []
        try:
            with self._lock:
                expired = self._sweep_expired_locked()
                now = self._clock()
                active = self._active_reservations.get(
                    reservation.reservation_id
                )
                if active is not None:
                    # Extend the stored hold, not the caller's copy:
                    # its amounts are what reserved totals reflect.
                    renewed = replace(
                        active,
                        expires_at=(now + ttl) if ttl is not None else None,
                    )
                    self._active_reservations[reservation.reservation_id] = renewed
                    return renewed
                if reservation.expires_at is None or reservation.expires_at > now:
                    raise ValueError("reservation is not active; cannot renew")
                # Expired and swept: re-reserve the same amount or deny.
                projected_tokens = (
                    self.total_tokens + self.reserved_tokens + hold_tokens
                )
                if self.max_tokens is not None and projected_tokens > self.max_tokens:
                    raise BudgetExceededError(
                        f"Token budget exceeded on reservation renew: "
                        f"{projected_tokens} > {self.max_tokens} ceiling."
                    )
                projected_cost = (
                    self.total_cost_usd + self.reserved_cost_usd + hold_cost
                )
                if (
                    self.max_cost_usd is not None
                    and projected_cost > self.max_cost_usd + 1e-12
                ):
                    raise BudgetExceededError(
                        f"Cost budget exceeded on reservation renew: "
                        f"${projected_cost:.4f} > ${self.max_cost_usd:.4f} ceiling."
                    )
                if not math.isfinite(projected_cost):
                    raise ValueError(
                        "reservation cost would overflow the reserved total"
                    )
                renewed = replace(
                    reservation,
                    tokens=hold_tokens,
                    cost_usd=hold_cost,
                    expires_at=(now + ttl) if ttl is not None else None,
                )
                self._active_reservations[reservation.reservation_id] = renewed
                self.reserved_tokens += hold_tokens
                self.reserved_cost_usd += hold_cost
                return renewed
        finally:
            self._emit_expired(expired)

    def pin(
        self,
        reservation: BudgetReservation | None,
        *,
        ttl_seconds: float | None = None,
    ) -> bool:
        """Extend a hold's expiry while its call is executing (#70).

        TTL expiry reclaims holds from hung/abandoned calls, but a
        call known to be in flight must keep its budget: expiring
        mid-run freed the hold, another call reserved against it,
        and the pair overspent the ceiling. Pinning therefore moves
        the expiry to a bounded execution deadline — it must not
        clear it: a hung sync worker (whose thread cannot be
        killed) otherwise locks its budget permanently, defeating
        TTL reclaim (#70 round 6). The deadline is ``ttl_seconds``
        if given, else the tracker's ``pin_ttl_seconds``, else
        10x ``reservation_ttl_seconds``; only when both TTLs are
        ``None`` (expiry explicitly disabled) is the hold unbounded.
        Past the deadline the lazy sweep reclaims the hold and
        emits the expiry event; a worker that later finishes still
        settles (late reconcile commits actuals, late refund is a
        no-op), so the overspend window is bounded by the deadline,
        not permanent. Returns False if the hold is not active.
        """
        if reservation is None:
            return False
        if not isinstance(reservation, BudgetReservation):
            raise ValueError(
                "reservation must be a BudgetReservation or None, "
                f"got {type(reservation).__name__}"
            )
        if ttl_seconds is not None:
            deadline_ttl: float | None = _validate_ttl(
                ttl_seconds, "ttl_seconds"
            )
        elif self.pin_ttl_seconds is not None:
            deadline_ttl = self.pin_ttl_seconds
        elif self.reservation_ttl_seconds is not None:
            deadline_ttl = 10.0 * self.reservation_ttl_seconds
        else:
            deadline_ttl = None
        with self._lock:
            active = self._active_reservations.get(
                reservation.reservation_id
            )
            if active is None:
                return False
            self._active_reservations[reservation.reservation_id] = replace(
                active,
                expires_at=(
                    None
                    if deadline_ttl is None
                    else self._clock() + deadline_ttl
                ),
            )
            return True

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

    def _check_effective_ceiling_locked(
        self,
        effective_tokens: int,
        effective_cost_usd: float,
        *,
        context: str,
        committed_tokens: int,
        reserved_tokens: int,
        committed_cost_usd: float,
        reserved_cost_usd: float,
    ) -> None:
        """Raise if committed+reserved would cross a ceiling (#70).

        Ceilings bind the *effective* total: in-flight holds are
        already promised budget, so usage that only fits by ignoring
        them is an overspend, not headroom.
        """
        if self.max_tokens is not None and effective_tokens > self.max_tokens:
            raise BudgetExceededError(
                f"Token budget exceeded on {context}: {effective_tokens} "
                f"(committed={committed_tokens}, "
                f"reserved={reserved_tokens}) > {self.max_tokens} ceiling."
            )
        if (
            self.max_cost_usd is not None
            and effective_cost_usd > self.max_cost_usd + 1e-12
        ):
            raise BudgetExceededError(
                f"Cost budget exceeded on {context}: "
                f"${effective_cost_usd:.4f} "
                f"(committed=${committed_cost_usd:.4f}, "
                f"reserved=${reserved_cost_usd:.4f}) "
                f"> ${self.max_cost_usd:.4f} ceiling."
            )

    @staticmethod
    def _validate_usage(
        input_tokens: int, output_tokens: int, cost_usd: float
    ) -> tuple[int, int, float]:
        """Validate actual usage before any mutation (#70).

        Invalid usage (bool/str/huge/non-finite/negative) raises
        ``ValueError`` and must leave totals and holds untouched.
        """
        return (
            _validate_token_amount(input_tokens, "input_tokens"),
            _validate_token_amount(output_tokens, "output_tokens"),
            _validate_money_amount(cost_usd, "cost_usd"),
        )

    def _commit_locked(
        self, input_tokens: int, output_tokens: int, cost_usd: float
    ) -> None:
        self.total_input_tokens += input_tokens
        self.total_output_tokens += output_tokens
        self.total_tokens += input_tokens + output_tokens
        self.total_cost_usd += cost_usd

    def release(self, reservation: BudgetReservation | None) -> bool:
        """Release an unspent pre-flight reservation back to available budget (idempotent)."""
        if reservation is None:
            return False
        if not isinstance(reservation, BudgetReservation):
            raise ValueError(
                "reservation must be a BudgetReservation or None, "
                f"got {type(reservation).__name__}"
            )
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
        """Atomically settle a reservation against actual consumption.

        The hold is popped and the actuals committed only if the
        resulting effective total (new committed + *other* active
        holds) fits the ceilings. A failed reconcile — invalid usage
        (``ValueError``) or ceiling exceeded
        (``BudgetExceededError``) — mutates nothing: totals are
        unchanged and the hold stays active, so the caller can retry
        the same reconcile once other holds release/expire instead of
        double-committing or losing the hold (#70).

        Safe after expiry: if the hold already expired and was swept,
        only actual consumption is committed — the budget is never
        credited twice. (If that late actual no longer fits, nothing
        is committed either; use ``record_usage`` to book spend that
        must be recorded even past the ceiling.)
        """
        if reservation is not None and not isinstance(
            reservation, BudgetReservation
        ):
            raise ValueError(
                "reservation must be a BudgetReservation or None, "
                f"got {type(reservation).__name__}"
            )
        # Validate before the sweep/pop: invalid usage keeps the hold.
        in_tokens, out_tokens, cost = self._validate_usage(
            input_tokens, output_tokens, cost_usd
        )
        expired: list[BudgetReservation] = []
        try:
            with self._lock:
                expired = self._sweep_expired_locked()
                active = (
                    self._active_reservations.get(reservation.reservation_id)
                    if reservation is not None
                    else None
                )
                # This hold is being settled, so it no longer counts
                # as reserved; every other hold still does.
                other_reserved_tokens = self.reserved_tokens - (
                    active.tokens if active is not None else 0
                )
                other_reserved_cost = self.reserved_cost_usd - (
                    active.cost_usd if active is not None else 0.0
                )
                new_committed_tokens = (
                    self.total_tokens + in_tokens + out_tokens
                )
                new_committed_cost = self.total_cost_usd + cost
                if not math.isfinite(new_committed_cost):
                    raise ValueError(
                        "cost_usd would overflow the committed total"
                    )
                # Check BEFORE popping/committing: on raise the hold
                # and totals are exactly as they were.
                self._check_effective_ceiling_locked(
                    new_committed_tokens + other_reserved_tokens,
                    new_committed_cost + other_reserved_cost,
                    context="reconcile",
                    committed_tokens=new_committed_tokens,
                    reserved_tokens=other_reserved_tokens,
                    committed_cost_usd=new_committed_cost,
                    reserved_cost_usd=other_reserved_cost,
                )
                if reservation is not None:
                    self._pop_reservation_locked(reservation)
                self._commit_locked(in_tokens, out_tokens, cost)
        finally:
            self._emit_expired(expired)

    def record_usage(
        self,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float = 0.0,
    ) -> None:
        """Record unreserved consumption, respecting active holds.

        The ceiling check is committed + reserved + new usage: usage
        that only fits by ignoring in-flight reservations raises
        ``BudgetExceededError`` instead of silently overspending
        against budget already promised to those holds (#70).

        Semantics on raise (unchanged from the original
        commit-then-check): the actual usage *stays committed* —
        the spend happened, and un-recording it would make the books
        lie and free budget that is already gone. Reservations are
        untouched. Invalid usage (``ValueError``) commits nothing.
        """
        in_tokens, out_tokens, cost = self._validate_usage(
            input_tokens, output_tokens, cost_usd
        )
        expired: list[BudgetReservation] = []
        try:
            with self._lock:
                expired = self._sweep_expired_locked()
                if not math.isfinite(self.total_cost_usd + cost):
                    raise ValueError(
                        "cost_usd would overflow the committed total"
                    )
                self._commit_locked(in_tokens, out_tokens, cost)
                self._check_effective_ceiling_locked(
                    self.total_tokens + self.reserved_tokens,
                    self.total_cost_usd + self.reserved_cost_usd,
                    context="record_usage",
                    committed_tokens=self.total_tokens,
                    reserved_tokens=self.reserved_tokens,
                    committed_cost_usd=self.total_cost_usd,
                    reserved_cost_usd=self.reserved_cost_usd,
                )
        finally:
            self._emit_expired(expired)

class StallDetector:
    """Per-tool circuit breaker for repetitive executed failures.

    Scope is per tool (#70 round 6): one tool's failure streak
    opens only that tool's breaker. A single global breaker let
    junk calls (e.g. three non-allowlisted names from a
    prompt-injected agent) lock out every healthy tool on a shared
    harness, and policy denials counted toward the streak while
    validation errors did not. ToolRunner therefore records only
    *executed* outcomes here — allowlist / tool-not-found /
    validation / approval / budget denials never count — and a
    success resets only its own tool's streak.

    Once a tool trips (``stall_threshold`` consecutive executed
    failures, varying arguments included), its calls deny before
    execution for ``cooldown_seconds``. After the cooldown the
    breaker is half-open: one trial call is admitted (concurrent
    calls still deny); a trial success closes the breaker, a
    trial failure reopens it for another cooldown. ``reset()``
    (optionally per tool) is the operator override. With
    ``cooldown_seconds=0`` the breaker is half-open immediately,
    so each next call is the trial.
    """

    _MAX_TRACKED_TOOLS = 1024

    def __init__(
        self,
        stall_threshold: int = 3,
        cooldown_seconds: float = 60.0,
        _clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if (
            isinstance(stall_threshold, bool)
            or not isinstance(stall_threshold, numbers.Integral)
            or stall_threshold < 1
        ):
            raise ValueError("stall_threshold must be an integer >= 1")
        if (
            isinstance(cooldown_seconds, bool)
            or not isinstance(cooldown_seconds, (numbers.Real, Decimal))
            or not _finite(cooldown_seconds)
            or cooldown_seconds < 0
        ):
            raise ValueError(
                "cooldown_seconds must be a finite number >= 0"
            )
        if not callable(_clock):
            raise ValueError("_clock must be callable")
        self.stall_threshold: int = int(stall_threshold)
        self.cooldown_seconds: float = float(cooldown_seconds)
        self._clock: Callable[[], float] = _clock
        self._lock: threading.Lock = threading.Lock()
        # tool -> [consecutive_failures, open_until, trial_until,
        #          last_signature, same_signature_failures]
        # trial_until bounds the half-open claim: a trial that is
        # cancelled or denied downstream and never records an
        # outcome cannot wedge the breaker half-open forever.
        self._tools: dict[str, list[Any]] = {}

    @staticmethod
    def _tool_key(
        action_signature: str, tool_name: str | None
    ) -> str:
        if tool_name:
            return tool_name
        # Direct-API signatures are conventionally "tool:detail";
        # scope by the prefix so alternating tools do not share a
        # streak. A bare signature is its own scope.
        return action_signature.split(":", 1)[0].strip() or action_signature

    def _state_locked(self, tool: str) -> list[Any]:
        state = self._tools.get(tool)
        if state is None:
            if len(self._tools) >= self._MAX_TRACKED_TOOLS:
                # Bound memory against invented tool names: evict
                # the oldest closed breaker; open ones stay.
                now = self._clock()
                for key, value in list(self._tools.items()):
                    if value[1] is None or value[1] <= now:
                        del self._tools[key]
                        break
            state = [0, None, None, None, 0]
            self._tools[tool] = state
        return state

    def _is_open_locked(self, state: list[Any]) -> bool:
        return (
            state[0] >= self.stall_threshold
            and state[1] is not None
            and self._clock() < state[1]
        )

    @property
    def is_open(self) -> bool:
        """True if any tool's breaker is open (in cooldown)."""
        with self._lock:
            return any(
                self._is_open_locked(s) for s in self._tools.values()
            )

    def is_open_for(self, tool_name: str) -> bool:
        """True if ``tool_name``'s breaker denies right now.

        Pure query (no trial claimed): ``Harness.check`` uses it so
        the dry run agrees with ``call`` without consuming the
        half-open trial.
        """
        with self._lock:
            state = self._tools.get(tool_name)
            if state is None or state[0] < self.stall_threshold:
                return False
            if self._is_open_locked(state):
                return True
            # Cooldown elapsed: half-open. Denies only while the
            # single trial call is already in flight (bounded).
            return state[2] is not None and self._clock() < state[2]

    def reset(self, tool_name: str | None = None) -> None:
        """Close breaker(s): one tool, or all (operator override)."""
        with self._lock:
            if tool_name is None:
                self._tools.clear()
            else:
                self._tools.pop(tool_name, None)

    def check(
        self, tool_name: str | None = None, *, claim_trial: bool = False
    ) -> None:
        """Raise StallDetectedError if the breaker denies this call.

        With ``tool_name``, only that tool's breaker is consulted.
        ``claim_trial=True`` (the execution path) claims the single
        half-open trial after cooldown; concurrent calls deny until
        the trial's outcome is recorded.
        """
        with self._lock:
            if tool_name is None:
                for tool, state in self._tools.items():
                    if self._is_open_locked(state):
                        raise StallDetectedError(
                            f"Agent stalled: circuit open for tool "
                            f"'{tool}' after {state[0]} consecutive "
                            f"failures; denying before execution "
                            f"until cooldown elapses or reset()"
                        )
                return
            tool_state = self._tools.get(tool_name)
            if tool_state is None or tool_state[0] < self.stall_threshold:
                return
            if self._is_open_locked(tool_state) or (
                tool_state[2] is not None
                and self._clock() < tool_state[2]
            ):
                raise StallDetectedError(
                    f"Agent stalled: circuit open for tool "
                    f"'{tool_name}' after {tool_state[0]} consecutive "
                    f"failures; denying before execution until "
                    f"cooldown elapses or reset()"
                )
            if claim_trial and self.cooldown_seconds > 0:
                tool_state[2] = self._clock() + self.cooldown_seconds

    def record_attempt(
        self,
        action_signature: str,
        success: bool,
        error_message: str | None = None,
        *,
        tool_name: str | None = None,
    ) -> None:
        """Record an executed outcome; trip/reopen on failure streak.

        Raises StallDetectedError when this failure trips the
        tool's breaker (or fails its half-open trial), so adapters
        render the executed failure as a stall, not a plain error.
        """
        normalized_sig = action_signature.strip()
        tool = self._tool_key(normalized_sig, tool_name)
        with self._lock:
            state = self._state_locked(tool)
            state[2] = None  # trial, if any, has an outcome now
            if success:
                state[0] = 0
                state[1] = None
                state[3] = None
                state[4] = 0
                return
            if state[3] == normalized_sig:
                state[4] += 1
            else:
                state[3] = normalized_sig
                state[4] = 1
            state[0] += 1
            if state[0] >= self.stall_threshold:
                state[1] = self._clock() + self.cooldown_seconds
                failures, same = state[0], state[4]
                raise StallDetectedError(
                    f"Agent stalled: {failures} consecutive failures "
                    f"of tool '{tool}' without progress (last action "
                    f"'{normalized_sig}', same-signature streak "
                    f"{same}).\n"
                    f"Last error: {error_message or 'Unknown'}"
                )
