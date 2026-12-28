"""Atomic budget reservations, expiry/TTL reclamation, and budget-approval lifecycle."""

from __future__ import annotations

import asyncio
import math
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction

import pytest
from conftest import FakeClock

from airframe import (
    ApprovalDecision,
    ApprovalRejectedError,
    ApprovalRule,
    Budget,
    BudgetExceededError,
    BudgetTracker,
    Delegation,
    HumanApprovalGate,
)
from airframe.governance.approval import _to_epoch
from airframe.governance.errors import DenialReason
from airframe.telemetry import AirframeTracer

# --------------------------------------------------------------------------
# Section: budget_reservation_expiry
# --------------------------------------------------------------------------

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


# --------------------------------------------------------------------------
# Section: issue70_final_budget_approval
# --------------------------------------------------------------------------

HUGE = 10**400
NOW = 1_800_000_000.0




# ---------------------------------------------------------------- budget


def test_record_usage_respects_active_reservation_cost():
    budget = BudgetTracker(max_cost_usd=1.00)
    budget.reserve(estimated_cost_usd=0.80)
    # 0.30 fits the committed-only view but not committed+reserved.
    with pytest.raises(BudgetExceededError):
        budget.record_usage(0, 0, cost_usd=0.30)
    # Commit-then-raise: the actual spend stays booked, hold intact.
    assert budget.total_cost_usd == pytest.approx(0.30)
    assert budget.reserved_cost_usd == pytest.approx(0.80)
    assert budget.active_reservations_count == 1


def test_record_usage_respects_active_reservation_tokens():
    budget = BudgetTracker(max_tokens=100)
    budget.reserve(estimated_tokens=80)
    with pytest.raises(BudgetExceededError):
        budget.record_usage(30, 0)
    assert budget.total_tokens == 30
    assert budget.reserved_tokens == 80


def test_record_usage_within_committed_plus_reserved_passes():
    budget = BudgetTracker(max_cost_usd=1.00, max_tokens=100)
    budget.reserve(estimated_tokens=80, estimated_cost_usd=0.80)
    budget.record_usage(20, 0, cost_usd=0.20)  # exactly at both caps
    assert budget.effective_cost_usd == pytest.approx(1.00)
    assert budget.effective_tokens == 100


def test_record_usage_after_hold_released_uses_freed_budget():
    budget = BudgetTracker(max_cost_usd=1.00)
    hold = budget.reserve(estimated_cost_usd=0.80)
    budget.release(hold)
    budget.record_usage(0, 0, cost_usd=0.90)
    assert budget.total_cost_usd == pytest.approx(0.90)


def test_failed_reconcile_ceiling_keeps_hold_and_totals_then_retries():
    budget = BudgetTracker(max_cost_usd=1.00)
    hold = budget.reserve(estimated_cost_usd=0.60, label="a")
    other = budget.reserve(estimated_cost_usd=0.40, label="b")
    # Actual 0.70 + other hold 0.40 > cap: nothing commits, hold kept.
    with pytest.raises(BudgetExceededError):
        budget.reconcile(hold, 0, 0, cost_usd=0.70)
    assert budget.total_cost_usd == 0.0
    assert budget.active_reservations_count == 2
    assert budget.reserved_cost_usd == pytest.approx(1.00)
    # Retry the identical reconcile once the other hold frees budget.
    budget.release(other)
    budget.reconcile(hold, 0, 0, cost_usd=0.70)
    assert budget.total_cost_usd == pytest.approx(0.70)
    assert budget.active_reservations_count == 0


def test_failed_reconcile_tokens_keeps_hold():
    budget = BudgetTracker(max_tokens=100)
    hold = budget.reserve(estimated_tokens=60)
    budget.reserve(estimated_tokens=40)
    with pytest.raises(BudgetExceededError):
        budget.reconcile(hold, 70, 0)
    assert budget.total_tokens == 0
    assert budget.reserved_tokens == 100
    assert budget.active_reservations_count == 2


@pytest.mark.parametrize(
    "usage",
    [
        (True, 0, 0.0),
        (0, "5", 0.0),
        (0, 0, "0.10"),
        (0, 0, True),
        (HUGE, 0, 0.0),
        (0, 0, HUGE),
        (0, 0, math.nan),
        (0, 0, math.inf),
        (-1, 0, 0.0),
        (0, 0, -0.01),
        (1.5, 0, 0.0),
        (None, 0, 0.0),
    ],
)
def test_invalid_reconcile_usage_keeps_hold_and_totals(usage):
    budget = BudgetTracker(max_cost_usd=1.00, max_tokens=100)
    hold = budget.reserve(estimated_tokens=10, estimated_cost_usd=0.50)
    with pytest.raises(ValueError):
        budget.reconcile(hold, *usage)
    assert budget.total_tokens == 0
    assert budget.total_cost_usd == 0.0
    assert budget.active_reservations_count == 1
    assert budget.reserved_cost_usd == pytest.approx(0.50)


@pytest.mark.parametrize(
    "usage",
    [(True, 0, 0.0), ("5", 0, 0.0), (0, 0, "0.10"), (HUGE, 0, 0.0),
     (0, 0, HUGE), (0, 0, math.nan), (-1, 0, 0.0)],
)
def test_invalid_record_usage_mutates_nothing(usage):
    budget = BudgetTracker(max_cost_usd=1.00, max_tokens=100)
    budget.record_usage(10, 5, cost_usd=0.10)
    with pytest.raises(ValueError):
        budget.record_usage(*usage)
    assert budget.total_tokens == 15
    assert budget.total_cost_usd == pytest.approx(0.10)


def test_reconcile_after_expiry_still_commits_actual():
    clock = FakeClock()
    budget = BudgetTracker(
        max_cost_usd=1.00, reservation_ttl_seconds=60, _clock=clock
    )
    hold = budget.reserve(estimated_cost_usd=0.80)
    clock.advance(61)
    budget.reconcile(hold, 0, 0, cost_usd=0.30)
    assert budget.total_cost_usd == pytest.approx(0.30)
    assert budget.reserved_cost_usd == 0.0
    assert budget.remaining_cost_usd == pytest.approx(0.70)


def test_reconcile_after_expiry_over_ceiling_commits_nothing():
    clock = FakeClock()
    budget = BudgetTracker(
        max_cost_usd=1.00, reservation_ttl_seconds=60, _clock=clock
    )
    hold = budget.reserve(estimated_cost_usd=0.80)
    clock.advance(61)
    budget.reserve(estimated_cost_usd=0.90)  # freed budget re-promised
    with pytest.raises(BudgetExceededError):
        budget.reconcile(hold, 0, 0, cost_usd=0.30)
    assert budget.total_cost_usd == 0.0


def test_reconcile_none_is_atomic_against_holds():
    budget = BudgetTracker(max_cost_usd=1.00)
    budget.reserve(estimated_cost_usd=0.80)
    with pytest.raises(BudgetExceededError):
        budget.reconcile(None, 0, 0, cost_usd=0.30)
    assert budget.total_cost_usd == 0.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_tokens": True},
        {"max_tokens": "100"},
        {"max_tokens": 1.5},
        {"max_tokens": HUGE},
        {"max_tokens": -1},
        {"max_cost_usd": True},
        {"max_cost_usd": "1.00"},
        {"max_cost_usd": HUGE},
        {"max_cost_usd": math.nan},
        {"max_cost_usd": math.inf},
        {"max_cost_usd": -1.0},
        {"reservation_ttl_seconds": True},
        {"reservation_ttl_seconds": "60"},
        {"reservation_ttl_seconds": HUGE},
        {"reservation_ttl_seconds": math.inf},
        {"budget": "not-a-budget"},
    ],
)
def test_budget_tracker_constructor_rejects_bad_types(kwargs):
    with pytest.raises(ValueError):
        BudgetTracker(**kwargs)


def test_budget_and_scalar_caps_together_raise():
    with pytest.raises(ValueError, match="not both"):
        BudgetTracker(budget=Budget(max_cost_usd=1.0), max_cost_usd=2.0)
    with pytest.raises(ValueError, match="not both"):
        BudgetTracker(budget=Budget(), max_tokens=100)
    # Each form alone still works.
    assert BudgetTracker(budget=Budget(max_cost_usd=1.0)).max_cost_usd == 1.0
    assert BudgetTracker(max_cost_usd=2.0).max_cost_usd == 2.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_tokens": True},
        {"max_tokens": "100"},
        {"max_tokens": HUGE},
        {"max_cost_usd": "1.00"},
        {"max_cost_usd": True},
        {"max_cost_usd": HUGE},
        {"max_cost_usd": math.nan},
    ],
)
def test_budget_model_rejects_bad_cap_types(kwargs):
    with pytest.raises(ValueError):
        Budget(**kwargs)


def test_budget_decimal_and_fraction_caps_normalise():
    budget = BudgetTracker(
        max_cost_usd=Decimal("1.50"), reservation_ttl_seconds=Fraction(90, 1)
    )
    assert budget.max_cost_usd == 1.50
    assert budget.reservation_ttl_seconds == 90.0
    assert Budget(max_cost_usd=Decimal("2.00")).max_cost_usd == 2.00


@pytest.mark.parametrize(
    "kwargs",
    [
        {"estimated_tokens": True},
        {"estimated_tokens": "10"},
        {"estimated_tokens": HUGE},
        {"estimated_tokens": 1.5},
        {"estimated_cost_usd": True},
        {"estimated_cost_usd": "0.10"},
        {"estimated_cost_usd": HUGE},
        {"estimated_cost_usd": math.nan},
        {"estimated_cost_usd": 0.10, "ttl_seconds": "60"},
        {"estimated_cost_usd": 0.10, "ttl_seconds": True},
        {"estimated_cost_usd": 0.10, "label": 42},
    ],
)
def test_reserve_rejects_bad_types_without_mutating(kwargs):
    budget = BudgetTracker(max_cost_usd=1.00, max_tokens=100)
    with pytest.raises(ValueError):
        budget.reserve(**kwargs)
    assert budget.active_reservations_count == 0
    assert budget.reserved_cost_usd == 0.0
    assert budget.reserved_tokens == 0


def test_reserve_decimal_cost_and_renew_release_type_checks():
    budget = BudgetTracker(max_cost_usd=1.00)
    hold = budget.reserve(estimated_cost_usd=Decimal("0.40"))
    assert hold.cost_usd == 0.40
    with pytest.raises(ValueError):
        budget.renew(hold, ttl_seconds="60")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        budget.release("not-a-reservation")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        budget.reconcile("not-a-reservation", 0, 0)  # type: ignore[arg-type]
    assert budget.active_reservations_count == 1


# -------------------------------------------------------------- approval


@pytest.mark.parametrize(
    "kwargs",
    [
        {"gt": "5000"},
        {"gt": True},
        {"gt": math.nan},
        {"gt": math.inf},
        {"gt": HUGE},
        {"gt": object()},
        {"lt": "100"},
        {"lt": False},
        {"lt": -math.inf},
    ],
)
def test_approval_rule_threshold_types_validated_at_construction(kwargs):
    with pytest.raises(ValueError):
        ApprovalRule("refund", "amount", **kwargs)


def test_approval_rule_thresholds_normalise_to_float():
    rule = ApprovalRule(
        "refund", "amount", gt=Decimal("5000"), lt=Fraction(10000, 1)
    )
    assert rule.gt == 5000.0
    assert rule.lt == 10000.0
    assert rule.matches("refund", {"amount": 6000})
    assert ApprovalRule("refund", "amount", lt=Decimal("100")).matches(
        "refund", {"amount": 50}
    )


def test_predicate_less_rule_matches_every_call_to_tool():
    # allowed_auth_methods-only rule: always approval + strong method.
    rule = ApprovalRule(
        "refund", "amount", allowed_auth_methods={"passkey"}
    )
    assert rule.matches("refund", {"amount": 1})
    assert rule.matches("refund", {})
    assert not rule.matches("other_tool", {"amount": 1})
    gate = HumanApprovalGate(
        sensitive_patterns=[], rules=[rule]
    )
    assert gate.requires_approval("refund", {"amount": 1})
    with pytest.raises(ApprovalRejectedError) as exc:
        gate.request_approval(
            "refund", lambda _r: True,
            tool_name="refund", arguments={"amount": 1},
        )
    assert exc.value.reason_code is DenialReason.AUTH_METHOD_NOT_ALLOWED
    decision = gate.request_approval(
        "refund",
        lambda _r: ApprovalDecision(approver="m", auth_method="passkey"),
        tool_name="refund", arguments={"amount": 1},
    )
    assert decision.approved


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_amount": "100"},
        {"max_amount": True},
        {"max_amount": -1},
        {"max_amount": math.nan},
        {"max_amount": math.inf},
        {"max_amount": HUGE},
        {"expires_at": "not-a-date"},
        {"expires_at": True},
        {"expires_at": math.inf},
        {"expires_at": math.nan},
        {"expires_at": HUGE},
        {"expires_at": object()},
        {"granted_by": 42},
        {"amount_argument": 42},
        {"amount_argument": "  "},
    ],
)
def test_delegation_fields_validated_at_construction(kwargs):
    with pytest.raises(ValueError):
        Delegation(**kwargs)


def test_delegation_normalises_amount_and_expiry_forms():
    by_decimal = Delegation(max_amount=Decimal("100"))
    assert by_decimal.max_amount == 100.0
    iso = Delegation(expires_at="2030-01-01T00:00:00Z")
    assert iso.expires_at == datetime(
        2030, 1, 1, tzinfo=timezone.utc
    ).timestamp()
    naive = Delegation(expires_at=datetime(2030, 1, 1))
    assert naive.expires_at == iso.expires_at  # naive read as UTC
    epoch = Delegation(expires_at=NOW)
    assert epoch.expires_at == NOW


@pytest.mark.parametrize(
    "kwargs",
    [
        {"approved": "false"},
        {"approved": 1},
        {"approved": None},
        {"approver": 42},
        {"auth_method": 42},
        {"reason": 42},
        {"authenticated_at": "not-a-date"},
        {"authenticated_at": True},
        {"authenticated_at": object()},
        {"delegation": {"max_amount": 100}},
        {"required_auth_methods": "passkey"},
    ],
)
def test_approval_decision_fields_validated_at_construction(kwargs):
    with pytest.raises(ValueError):
        ApprovalDecision(**kwargs)


def test_approval_decision_timestamp_forms_normalise_to_epoch():
    iso = ApprovalDecision(authenticated_at="2030-01-01T00:00:00+00:00")
    assert iso.authenticated_at == datetime(
        2030, 1, 1, tzinfo=timezone.utc
    ).timestamp()
    assert ApprovalDecision(
        authenticated_at=datetime(2030, 1, 1)
    ).authenticated_at == iso.authenticated_at
    assert ApprovalDecision(authenticated_at=NOW).authenticated_at == NOW
    # Non-finite epoch: construction accepts, gate denies STALE_AUTH.
    gate = HumanApprovalGate(max_auth_age_seconds=300, _clock=lambda: NOW)
    with pytest.raises(ApprovalRejectedError) as exc:
        gate.request_approval(
            "delete",
            lambda _r: ApprovalDecision(
                approver="m", authenticated_at=math.nan
            ),
            tool_name="delete", arguments={},
        )
    assert exc.value.reason_code is DenialReason.STALE_AUTH


def test_to_epoch_never_raw_crashes():
    assert _to_epoch(None) is None
    assert _to_epoch(NOW) == NOW
    assert math.isnan(_to_epoch("not-a-date"))
    assert math.isnan(_to_epoch(object()))
    assert math.isnan(_to_epoch(True))
    assert _to_epoch(HUGE) == math.inf
    assert _to_epoch("2030-01-01T00:00:00Z") == datetime(
        2030, 1, 1, tzinfo=timezone.utc
    ).timestamp()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_auth_age_seconds": "300"},
        {"max_auth_age_seconds": True},
        {"max_auth_age_seconds": 0},
        {"max_auth_age_seconds": -5},
        {"max_auth_age_seconds": math.inf},
        {"max_auth_age_seconds": HUGE},
        {"require_identity": "yes"},
        {"require_identity": 1},
        {
            "allowed_auth_methods": {"passkey"},
            "auth_method_amount_threshold": "10000",
        },
        {
            "allowed_auth_methods": {"passkey"},
            "auth_method_amount_threshold": True,
        },
        {
            "allowed_auth_methods": {"passkey"},
            "auth_method_amount_threshold": -1,
        },
        {"auth_method_amount_argument": 42},
        {"auth_method_amount_argument": "  "},
    ],
)
def test_gate_constructor_types_validated(kwargs):
    with pytest.raises(ValueError):
        HumanApprovalGate(**kwargs)


def test_gate_constructor_normalises_decimal_numbers():
    gate = HumanApprovalGate(
        max_auth_age_seconds=Decimal("300"),
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=Decimal("10000"),
    )
    assert gate.max_auth_age_seconds == 300.0
    assert gate.auth_method_amount_threshold == 10000.0


def test_callback_raising_denies_invalid_approval_without_leaking():
    def boom(_request):
        raise RuntimeError("secret-amount-12345")

    with pytest.raises(ApprovalRejectedError) as exc:
        HumanApprovalGate().request_approval(
            "delete", boom, tool_name="delete", arguments={}
        )
    assert exc.value.reason_code is DenialReason.INVALID_APPROVAL
    assert "RuntimeError" in str(exc.value)
    assert "secret-amount-12345" not in str(exc.value)


def test_callback_constructing_invalid_decision_denies():
    # approved="false" now raises at construction inside the callback;
    # the gate converts it to a typed denial, never an approval.
    with pytest.raises(ApprovalRejectedError) as exc:
        HumanApprovalGate().request_approval(
            "delete",
            lambda _r: ApprovalDecision(approved="false"),  # type: ignore[arg-type]
            tool_name="delete", arguments={},
        )
    assert exc.value.reason_code is DenialReason.INVALID_APPROVAL


def test_async_callback_denies_with_clear_message():
    async def approve(_request):
        return True

    with pytest.raises(ApprovalRejectedError, match="awaitable") as exc:
        HumanApprovalGate().request_approval(
            "delete", approve, tool_name="delete", arguments={}
        )
    assert exc.value.reason_code is DenialReason.INVALID_APPROVAL


@pytest.mark.parametrize(
    "exc_type", [asyncio.CancelledError, KeyboardInterrupt, SystemExit]
)
def test_callback_cancellation_and_interrupts_propagate(exc_type):
    def interrupt(_request):
        raise exc_type()

    with pytest.raises(exc_type):
        HumanApprovalGate().request_approval(
            "delete", interrupt, tool_name="delete", arguments={}
        )
