"""Issue #63: unparseable amounts must not skip ApprovalRule, and an
unwritable audit trace must fail before the side effect, not after."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from airframe import (
    ApprovalDecision,
    ApprovalRule,
    AuditWriteError,
    BudgetTracker,
    Delegation,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)
from airframe.telemetry import AirframeTracer

UNPARSEABLE = ["99999x", "lots", "", {"value": 99999}, [99999], object()]


# --- 1. Unparseable amounts skip ApprovalRule -------------------------


@pytest.mark.parametrize("amount", UNPARSEABLE)
def test_rule_matches_unparseable_amount(amount) -> None:
    rule = ApprovalRule("refund_payment", "amount_inr", gt=5000)
    assert rule.matches("refund_payment", {"amount_inr": amount})


def test_rule_lt_matches_unparseable_amount() -> None:
    rule = ApprovalRule("refund_payment", "amount_inr", lt=100)
    assert rule.matches("refund_payment", {"amount_inr": "99999x"})


def test_rule_parseable_amounts_unchanged() -> None:
    rule = ApprovalRule("refund_payment", "amount_inr", gt=5000)
    assert rule.matches("refund_payment", {"amount_inr": "99999"})
    assert rule.matches("refund_payment", {"amount_inr": Decimal("99999")})
    assert not rule.matches("refund_payment", {"amount_inr": 100})
    assert not rule.matches("refund_payment", {"amount_inr": "100"})
    # Absent argument / bool semantics preserved (#61): not a bypass.
    # Present-but-None is different: see test below.
    assert not rule.matches("refund_payment", {})
    assert not rule.matches("refund_payment", {"amount_inr": True})
    assert not rule.matches("other_tool", {"amount_inr": "99999x"})


def test_rule_equals_unchanged_by_unparseable() -> None:
    rule = ApprovalRule("set_mode", "mode", equals="danger")
    assert rule.matches("set_mode", {"mode": "danger"})
    assert not rule.matches("set_mode", {"mode": "safe"})
    assert not rule.matches("set_mode", {"mode": None})


def test_rule_matches_present_none_amount() -> None:
    # A tool may treat None as "no limit"; present-but-None cannot prove
    # it is under the threshold, so it requires approval like any other
    # unparseable amount. Absent argument still does not match.
    gt_rule = ApprovalRule("refund_payment", "amount_inr", gt=5000)
    lt_rule = ApprovalRule("refund_payment", "amount_inr", lt=100)
    assert gt_rule.matches("refund_payment", {"amount_inr": None})
    assert lt_rule.matches("refund_payment", {"amount_inr": None})
    assert not gt_rule.matches("refund_payment", {})
    assert not lt_rule.matches("refund_payment", {})


def test_none_amount_requires_approval_end_to_end() -> None:
    calls: list[Any] = []
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
        ),
        approval_callback=lambda _req: False,
        trace=False,
    )

    @harness.govern
    def refund_payment(amount_inr: Any) -> str:
        calls.append(amount_inr)
        return "refunded"

    with pytest.raises(GovernanceDenied) as excinfo:
        refund_payment(amount_inr=None)
    assert excinfo.value.kind is DenialReason.APPROVAL_REJECTED
    assert calls == []

    decision = harness.check("refund_payment", {"amount_inr": None})
    assert not decision.allowed
    assert decision.requires_approval
    assert decision.reason_code is DenialReason.APPROVAL_REQUIRED


@pytest.mark.parametrize("amount", ["99999x", {"value": 99999}, [99999]])
def test_unparseable_amount_requires_approval_end_to_end(amount) -> None:
    calls: list[Any] = []
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
        ),
        approval_callback=lambda _req: False,
        trace=False,
    )

    @harness.govern
    def refund_payment(amount_inr: Any) -> str:
        calls.append(amount_inr)
        return "refunded"

    with pytest.raises(GovernanceDenied) as excinfo:
        refund_payment(amount_inr=amount)
    assert excinfo.value.kind is DenialReason.APPROVAL_REJECTED
    assert calls == []  # never executed without approval


def test_unparseable_amount_check_agrees_with_call() -> None:
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
        ),
        approval_callback=lambda _req: True,
        trace=False,
    )

    @harness.govern
    def refund_payment(amount_inr: Any) -> str:
        return "refunded"

    decision = harness.check("refund_payment", {"amount_inr": "99999x"})
    assert not decision.allowed
    assert decision.requires_approval
    assert decision.reason_code is DenialReason.APPROVAL_REQUIRED


def test_unparseable_amount_delegation_ceiling_denies() -> None:
    # Same shape at the ceiling: unverifiable amount fails closed.
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
    )
    decision = ApprovalDecision(
        approved=True,
        approver="ops",
        delegation=Delegation(max_amount=10000),
    )
    with pytest.raises(Exception, match="could be verified|fail-closed"):
        gate.request_approval(
            "refund_payment",
            lambda _req: decision,
            tool_name="refund_payment",
            arguments={"amount_inr": "99999x"},
        )


def test_unparseable_amount_step_up_triggers() -> None:
    # Same shape at the step-up threshold: cannot prove below it.
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=10000,
    )
    assert gate.requires_approval(
        "refund_payment", {"amount_inr": "99999x"}
    )


# --- 2. Audit failure after the side effect ---------------------------


def _unwritable_tracer(tmp_path) -> AirframeTracer:
    # trace_dir under a regular file: mkdir/open fails like a
    # read-only filesystem, on any platform/user (root ignores chmod).
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    return AirframeTracer(trace_dir=blocker / "traces")


def test_unwritable_trace_fails_before_execution(tmp_path) -> None:
    tracer = _unwritable_tracer(tmp_path)
    harness = Harness(allowed_tools=["pay"], trace=tracer)
    calls: list[int] = []

    @harness.govern
    def pay() -> str:
        calls.append(1)
        return "ok"

    with pytest.raises(AuditWriteError) as excinfo:
        pay()
    assert calls == []  # fail closed before any side effect
    message = str(excinfo.value)
    assert str(tracer.trace_file) in message
    assert "trace=False" in message


def test_unwritable_trace_retry_never_executes(tmp_path) -> None:
    # The double-execute shape: a retrying framework calls again.
    harness = Harness(
        allowed_tools=["pay"], trace=_unwritable_tracer(tmp_path)
    )
    calls: list[int] = []

    @harness.govern
    def pay() -> str:
        calls.append(1)
        return "ok"

    for _ in range(3):
        with pytest.raises(AuditWriteError):
            pay()
    assert calls == []


def test_unwritable_trace_fails_before_budget_reserve(tmp_path) -> None:
    budget = BudgetTracker(max_cost_usd=1.0)
    harness = Harness(
        allowed_tools=["pay"],
        budget=budget,
        estimated_cost_usd=0.5,
        trace=_unwritable_tracer(tmp_path),
    )

    @harness.govern
    def pay() -> str:
        return "ok"

    with pytest.raises(AuditWriteError):
        pay()
    assert budget.total_cost_usd == 0.0
    assert budget.reserved_cost_usd == 0.0
    assert budget.active_reservations_count == 0


def test_writable_trace_still_lazy_until_first_call(tmp_path) -> None:
    tracer = AirframeTracer(trace_dir=tmp_path / "traces")
    harness = Harness(allowed_tools=["pay"], trace=tracer)

    @harness.govern
    def pay() -> str:
        return "ok"

    assert not tracer.trace_file.exists()  # construction creates nothing
    assert pay() == "ok"
    assert tracer.trace_file.exists()


def test_trace_false_opt_out_unaffected(tmp_path) -> None:
    harness = Harness(allowed_tools=["pay"], trace=False)

    @harness.govern
    def pay() -> str:
        return "ok"

    assert pay() == "ok"
