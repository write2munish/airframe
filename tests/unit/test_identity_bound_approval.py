"""Identity-bound approval (#48): who approved, under what delegation."""

import time

import pytest

from airframe import (
    ApprovalDecision,
    ApprovalRejectedError,
    ApprovalRule,
    Delegation,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)
from airframe.telemetry import AirframeTracer

NOW = 1_800_000_000.0  # fixed epoch; gate clock injected


def make_harness(callback, gate=None, tracer=None):
    calls = []
    harness = Harness(
        allowed_tools=["refund_payment", "delete_customer_record"],
        approval_gate=gate or HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)],
            _clock=lambda: NOW,
        ),
        approval_callback=callback,
        tracer=tracer,
    )

    @harness.govern
    def refund_payment(account_id: str, amount_inr: float) -> dict:
        """Refund."""
        calls.append(("refund_payment", amount_inr))
        return {"refunded": amount_inr}

    @harness.govern
    def delete_customer_record(customer_id: str) -> dict:
        """Delete."""
        calls.append(("delete_customer_record", customer_id))
        return {"deleted": customer_id}

    return refund_payment, delete_customer_record, calls


def fresh_decision(**overrides):
    fields = {
        "approver": "munish",
        "auth_method": "passkey",
        "authenticated_at": NOW - 30,
        "delegation": Delegation(
            tools=("refund_payment",),
            max_amount=10_000,
            expires_at=NOW + 3600,
            granted_by="ops-lead",
        ),
    }
    fields.update(overrides)
    return ApprovalDecision(**fields)


def test_happy_path_identity_bound_approval():
    refund, _delete, calls = make_harness(lambda _a: fresh_decision())
    assert refund("a", 8000)["refunded"] == 8000
    assert calls == [("refund_payment", 8000)]


def test_bool_callback_backward_compatible():
    refund, _delete, calls = make_harness(lambda _a: True)
    assert refund("a", 8000)["refunded"] == 8000
    refund2, _d, calls2 = make_harness(lambda _a: False)
    with pytest.raises(GovernanceDenied):
        refund2("a", 8000)
    assert calls == [("refund_payment", 8000)] and calls2 == []


def test_expired_delegation_denies_before_execution():
    decision = fresh_decision(
        delegation=Delegation(tools=("refund_payment",), expires_at=NOW - 1)
    )
    refund, _delete, calls = make_harness(lambda _a: decision)
    with pytest.raises(GovernanceDenied, match="delegation expired"):
        refund("a", 8000)
    assert calls == []


def test_out_of_scope_tool_denies():
    refund, delete, calls = make_harness(lambda _a: fresh_decision())
    with pytest.raises(GovernanceDenied, match="outside the delegation scope"):
        delete("c1")
    assert calls == []


def test_amount_above_delegation_ceiling_denies():
    refund, _delete, calls = make_harness(lambda _a: fresh_decision())
    with pytest.raises(GovernanceDenied, match="exceeds delegation ceiling"):
        refund("a", 20_000)
    assert calls == []


def test_string_amount_cannot_bypass_ceiling():
    refund, _delete, calls = make_harness(lambda _a: fresh_decision())
    with pytest.raises(GovernanceDenied, match="exceeds delegation ceiling"):
        refund("a", "20000")  # type: ignore[arg-type]
    assert calls == []


def test_stale_auth_denies_sim_swap_shape():
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)],
        max_auth_age_seconds=300,
        _clock=lambda: NOW,
    )
    decision = fresh_decision(
        auth_method="sms_otp", authenticated_at=NOW - 7200
    )
    refund, _delete, calls = make_harness(lambda _a: decision, gate=gate)
    with pytest.raises(GovernanceDenied, match="stale authentication"):
        refund("a", 8000)
    assert calls == []


def test_missing_auth_timestamp_denies_when_freshness_required():
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)],
        max_auth_age_seconds=300,
        _clock=lambda: NOW,
    )
    refund, _delete, calls = make_harness(lambda _a: True, gate=gate)
    with pytest.raises(GovernanceDenied, match="no authenticated_at"):
        refund("a", 8000)
    assert calls == []


def test_require_identity_denies_anonymous_approval():
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)],
        require_identity=True,
        _clock=lambda: NOW,
    )
    refund, _delete, calls = make_harness(lambda _a: True, gate=gate)
    with pytest.raises(GovernanceDenied, match="identified approver"):
        refund("a", 8000)
    assert calls == []


def test_rejected_decision_carries_reason():
    decision = ApprovalDecision(approved=False, approver="munish", reason="not today")
    refund, _delete, calls = make_harness(lambda _a: decision)
    with pytest.raises(GovernanceDenied, match="not today"):
        refund("a", 8000)
    assert calls == []


def test_invalid_callback_return_denies_fail_closed():
    refund, _delete, calls = make_harness(lambda _a: "yes")  # type: ignore[arg-type,return-value]
    with pytest.raises(GovernanceDenied, match="fail-closed"):
        refund("a", 8000)
    assert calls == []


def test_trace_records_approver_and_delegation(tmp_path):
    tracer = AirframeTracer(trace_dir=tmp_path)
    refund, _delete, _calls = make_harness(
        lambda _a: fresh_decision(), tracer=tracer
    )
    refund("a", 8000)
    span = [s for s in tracer.get_spans() if s.name == "tool:refund_payment"][0]
    assert span.attributes["decision"] == "ALLOW"
    assert span.attributes["approval.approver"] == "munish"
    assert span.attributes["approval.auth_method"] == "passkey"
    assert span.attributes["approval.delegation_tools"] == "refund_payment"
    assert span.attributes["approval.delegation_max_amount"] == 10_000
    assert "approval.delegation_expires_at" in span.attributes
    assert "approval.authenticated_at" in span.attributes


def test_trace_records_denied_approver(tmp_path):
    tracer = AirframeTracer(trace_dir=tmp_path)
    decision = fresh_decision(
        delegation=Delegation(tools=("refund_payment",), expires_at=NOW - 1)
    )
    refund, _delete, calls = make_harness(lambda _a: decision, tracer=tracer)
    with pytest.raises(GovernanceDenied):
        refund("a", 8000)
    span = [s for s in tracer.get_spans() if s.name == "tool:refund_payment"][0]
    assert span.attributes["decision"] == "DENY"
    assert span.attributes["approval.approver"] == "munish"
    assert "delegation expired" in span.attributes["reason"]
    assert calls == []


def test_wildcard_delegation_and_datetime_timestamps():
    from datetime import datetime, timezone

    decision = ApprovalDecision(
        approver="munish",
        auth_method="passkey",
        authenticated_at=datetime.fromtimestamp(NOW - 10, tz=timezone.utc),
        delegation=Delegation(
            tools=("refund_*",),
            expires_at=datetime.fromtimestamp(NOW + 600, tz=timezone.utc),
        ),
    )
    refund, _delete, calls = make_harness(lambda _a: decision)
    assert refund("a", 8000)["refunded"] == 8000
    assert calls


def test_nan_amount_cannot_bypass_rule_or_ceiling():
    # NaN compares False against gt=5000 and against the ceiling, so
    # it used to execute with no approval at all.
    refund, _delete, calls = make_harness(lambda _a: fresh_decision())
    with pytest.raises(GovernanceDenied, match="not a finite number"):
        refund("a", float("nan"))
    assert calls == []


def test_decoy_amount_argument_cannot_hide_principal_from_ceiling():
    calls = []
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)],
            _clock=lambda: NOW,
        ),
        approval_callback=lambda _a: fresh_decision(),
    )

    @harness.govern
    def refund_payment(amount: float, amount_inr: float) -> dict:
        """Refund with a small fee beside a large principal."""
        calls.append((amount, amount_inr))
        return {"refunded": amount_inr}

    with pytest.raises(GovernanceDenied, match="exceeds delegation ceiling"):
        refund_payment(1, 20_000)
    assert calls == []


def test_nonfinite_timestamps_deny():
    gate = HumanApprovalGate(max_auth_age_seconds=300, _clock=lambda: NOW)
    stale = fresh_decision(authenticated_at=float("nan"))
    with pytest.raises(ApprovalRejectedError, match="not a finite timestamp"):
        gate.request_approval(
            "refund_payment", lambda _a: stale,
            tool_name="refund_payment", arguments={"amount_inr": 8000},
        )
    never_expires = fresh_decision(
        delegation=Delegation(
            tools=("refund_payment",), max_amount=10_000,
            expires_at=float("inf"),
        )
    )
    with pytest.raises(ApprovalRejectedError, match="not a finite timestamp"):
        gate.request_approval(
            "refund_payment", lambda _a: never_expires,
            tool_name="refund_payment", arguments={"amount_inr": 8000},
        )


def test_truthy_non_bool_approved_never_approves():
    refund, _delete, calls = make_harness(
        lambda _a: fresh_decision(approved="false")  # type: ignore[arg-type]
    )
    with pytest.raises(GovernanceDenied, match="rejected"):
        refund("a", 8000)
    assert calls == []


def test_real_clock_default_still_works():
    gate = HumanApprovalGate(max_auth_age_seconds=300)
    decision = ApprovalDecision(
        approver="munish", auth_method="passkey",
        authenticated_at=time.time() - 5,
    )
    assert gate.request_approval("delete x", lambda _a: decision) is decision
