"""Issue #46: budget reservation expiry (TTL, sweep, late reconcile safety)."""

import pytest

from airframe import BudgetExceededError, BudgetTracker
from airframe.telemetry import AirframeTracer


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_expired_reservation_releases_budget_for_previously_denied_call():
    clock = FakeClock()
    budget = BudgetTracker(max_cost_usd=1.00, reservation_ttl_seconds=60, _clock=clock)
    budget.reserve(estimated_cost_usd=0.80, label="hung call")
    with pytest.raises(BudgetExceededError):
        budget.reserve(estimated_cost_usd=0.50, label="next call")
    clock.advance(61)
    # Lazy sweep on reserve reclaims the hung hold; the denied call now fits.
    reservation = budget.reserve(estimated_cost_usd=0.50, label="next call")
    assert reservation.cost_usd == 0.50
    assert budget.remaining_cost_usd == pytest.approx(0.50)


def test_late_reconcile_after_expiry_does_not_inflate_budget():
    clock = FakeClock()
    budget = BudgetTracker(max_cost_usd=1.00, reservation_ttl_seconds=60, _clock=clock)
    reservation = budget.reserve(estimated_cost_usd=0.80)
    clock.advance(61)
    assert budget.remaining_cost_usd == pytest.approx(1.00)  # swept by check
    budget.reconcile(reservation, input_tokens=0, output_tokens=0, cost_usd=0.30)
    # Only actual spend committed; no double credit of the $0.80 hold.
    assert budget.total_cost_usd == pytest.approx(0.30)
    assert budget.remaining_cost_usd == pytest.approx(0.70)


def test_late_refund_after_expiry_is_idempotent_no_double_credit():
    clock = FakeClock()
    budget = BudgetTracker(max_cost_usd=1.00, reservation_ttl_seconds=60, _clock=clock)
    reservation = budget.reserve(estimated_cost_usd=0.80)
    clock.advance(61)
    assert budget.refund(reservation) is False  # already released by expiry
    assert budget.remaining_cost_usd == pytest.approx(1.00)
    assert budget.refund(reservation) is False
    assert budget.remaining_cost_usd == pytest.approx(1.00)


def test_non_expired_behaviour_unchanged():
    clock = FakeClock()
    budget = BudgetTracker(max_cost_usd=1.00, reservation_ttl_seconds=60, _clock=clock)
    reservation = budget.reserve(estimated_cost_usd=0.40)
    clock.advance(59)
    assert budget.active_reservations_count == 1
    assert budget.remaining_cost_usd == pytest.approx(0.60)
    budget.reconcile(reservation, input_tokens=0, output_tokens=0, cost_usd=0.30)
    assert budget.remaining_cost_usd == pytest.approx(0.70)


def test_expiry_emits_audit_span_and_callback(tmp_path):
    clock = FakeClock()
    tracer = AirframeTracer(trace_dir=tmp_path)
    expired_labels: list[str] = []
    budget = BudgetTracker(
        max_cost_usd=1.00,
        reservation_ttl_seconds=60,
        tracer=tracer,
        on_reservation_expired=lambda r: expired_labels.append(r.label),
        _clock=clock,
    )
    budget.reserve(estimated_cost_usd=0.80, label="hung call")
    clock.advance(61)
    released = budget.sweep_expired()
    assert [r.label for r in released] == ["hung call"]
    assert expired_labels == ["hung call"]
    spans = [s for s in tracer.get_spans() if s.name == "budget:reservation_expired"]
    assert len(spans) == 1
    assert spans[0].attributes["decision"] == "EXPIRED"
    assert spans[0].attributes["label"] == "hung call"
    assert spans[0].attributes["cost_usd"] == pytest.approx(0.80)


def test_ttl_can_be_disabled_and_overridden_per_reservation():
    clock = FakeClock()
    budget = BudgetTracker(max_cost_usd=1.00, reservation_ttl_seconds=None, _clock=clock)
    budget.reserve(estimated_cost_usd=0.80)
    clock.advance(10_000)
    assert budget.active_reservations_count == 1  # never expires

    budget2 = BudgetTracker(max_cost_usd=1.00, reservation_ttl_seconds=3600, _clock=clock)
    budget2.reserve(estimated_cost_usd=0.80, ttl_seconds=10)
    clock.advance(11)
    assert budget2.active_reservations_count == 0
    assert budget2.remaining_cost_usd == pytest.approx(1.00)


def test_invalid_ttl_rejected():
    with pytest.raises(ValueError):
        BudgetTracker(max_cost_usd=1.00, reservation_ttl_seconds=0)
    budget = BudgetTracker(max_cost_usd=1.00)
    with pytest.raises(ValueError):
        budget.reserve(estimated_cost_usd=0.10, ttl_seconds=-5)


def test_renew_extends_active_hold():
    clock = FakeClock()
    budget = BudgetTracker(max_cost_usd=1.00, reservation_ttl_seconds=60, _clock=clock)
    reservation = budget.reserve(estimated_cost_usd=0.80)
    clock.advance(50)
    budget.renew(reservation)
    clock.advance(50)  # past original expiry, inside renewed window
    assert budget.active_reservations_count == 1
    assert budget.remaining_cost_usd == pytest.approx(0.20)


def test_renew_after_expiry_re_reserves_when_budget_free():
    clock = FakeClock()
    budget = BudgetTracker(max_cost_usd=1.00, reservation_ttl_seconds=60, _clock=clock)
    reservation = budget.reserve(estimated_cost_usd=0.80)
    clock.advance(61)
    budget.renew(reservation)
    assert budget.active_reservations_count == 1
    assert budget.remaining_cost_usd == pytest.approx(0.20)
    budget.reconcile(reservation, input_tokens=0, output_tokens=0, cost_usd=0.80)
    assert budget.total_cost_usd == pytest.approx(0.80)


def test_renew_after_expiry_denies_when_budget_taken():
    clock = FakeClock()
    budget = BudgetTracker(max_cost_usd=1.00, reservation_ttl_seconds=60, _clock=clock)
    reservation = budget.reserve(estimated_cost_usd=0.80)
    clock.advance(61)
    other = budget.reserve(estimated_cost_usd=0.80, label="other")
    budget.reconcile(other, input_tokens=0, output_tokens=0, cost_usd=0.80)
    with pytest.raises(BudgetExceededError):
        budget.renew(reservation)


def test_slow_approval_past_ttl_denies_before_execution():
    """Approval outliving the TTL must deny pre-execution, not fail at
    reconcile after the tool's side effect (retry would execute twice)."""
    from airframe import GovernanceDenied, Harness

    clock = FakeClock()
    budget = BudgetTracker(max_cost_usd=1.00, reservation_ttl_seconds=60, _clock=clock)
    executed: list[str] = []

    def delete_customer_record(customer_id: str) -> str:
        executed.append(customer_id)
        return "deleted"

    def slow_approval(action: str) -> bool:
        clock.advance(61)
        other = budget.reserve(estimated_cost_usd=0.80, label="other")
        budget.reconcile(other, input_tokens=0, output_tokens=0, cost_usd=0.80)
        return True

    harness = Harness(
        allowed_tools=["delete_customer_record"],
        approval_callback=slow_approval,
        budget=budget,
        estimated_cost_usd=0.80,
    )
    with pytest.raises(GovernanceDenied):
        harness.wrap(delete_customer_record)(customer_id="c1")
    assert executed == []
    assert budget.total_cost_usd == pytest.approx(0.80)


def test_slow_approval_past_ttl_executes_when_budget_still_free():
    from airframe import Harness

    clock = FakeClock()
    budget = BudgetTracker(max_cost_usd=1.00, reservation_ttl_seconds=60, _clock=clock)
    executed: list[str] = []

    def delete_customer_record(customer_id: str) -> str:
        executed.append(customer_id)
        return "deleted"

    def slow_approval(action: str) -> bool:
        clock.advance(61)
        return True

    harness = Harness(
        allowed_tools=["delete_customer_record"],
        approval_callback=slow_approval,
        budget=budget,
        estimated_cost_usd=0.80,
    )
    assert harness.wrap(delete_customer_record)(customer_id="c1") == "deleted"
    assert executed == ["c1"]
    assert budget.total_cost_usd == pytest.approx(0.80)
