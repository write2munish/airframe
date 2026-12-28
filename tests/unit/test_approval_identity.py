"""Identity-bound approvals, delegations, auth-method allowlists, and pending fixes."""

from __future__ import annotations

import asyncio
import logging
import os
import time
import warnings
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest
from pydantic import BaseModel

from airframe import (
    ApprovalDecision,
    ApprovalRejectedError,
    ApprovalRule,
    AuditWriteError,
    BudgetTracker,
    Delegation,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)
from airframe.telemetry import AirframeTracer, load_trace
from airframe.tools import ToolRegistry

# --------------------------------------------------------------------------
# Section: identity_bound_approval
# --------------------------------------------------------------------------

NOW = 1_800_000_000.0  # fixed epoch; gate clock injected


def _make_identity_harness(callback, gate=None, tracer=None):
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
    refund, _delete, calls = _make_identity_harness(lambda _a: fresh_decision())
    assert refund("a", 8000)["refunded"] == 8000
    assert calls == [("refund_payment", 8000)]


def test_bool_callback_backward_compatible():
    refund, _delete, calls = _make_identity_harness(lambda _a: True)
    assert refund("a", 8000)["refunded"] == 8000
    refund2, _d, calls2 = _make_identity_harness(lambda _a: False)
    with pytest.raises(GovernanceDenied):
        refund2("a", 8000)
    assert calls == [("refund_payment", 8000)] and calls2 == []


def test_expired_delegation_denies_before_execution():
    decision = fresh_decision(
        delegation=Delegation(tools=("refund_payment",), expires_at=NOW - 1)
    )
    refund, _delete, calls = _make_identity_harness(lambda _a: decision)
    with pytest.raises(GovernanceDenied, match="delegation expired"):
        refund("a", 8000)
    assert calls == []


def test_out_of_scope_tool_denies():
    refund, delete, calls = _make_identity_harness(lambda _a: fresh_decision())
    with pytest.raises(GovernanceDenied, match="outside the delegation scope"):
        delete("c1")
    assert calls == []


def test_amount_above_delegation_ceiling_denies():
    refund, _delete, calls = _make_identity_harness(lambda _a: fresh_decision())
    with pytest.raises(GovernanceDenied, match="exceeds delegation ceiling"):
        refund("a", 20_000)
    assert calls == []


def test_string_amount_cannot_bypass_ceiling():
    refund, _delete, calls = _make_identity_harness(lambda _a: fresh_decision())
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
    refund, _delete, calls = _make_identity_harness(lambda _a: decision, gate=gate)
    with pytest.raises(GovernanceDenied, match="stale authentication"):
        refund("a", 8000)
    assert calls == []


def test_missing_auth_timestamp_denies_when_freshness_required():
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)],
        max_auth_age_seconds=300,
        _clock=lambda: NOW,
    )
    refund, _delete, calls = _make_identity_harness(lambda _a: True, gate=gate)
    with pytest.raises(GovernanceDenied, match="no authenticated_at"):
        refund("a", 8000)
    assert calls == []


def test_require_identity_denies_anonymous_approval():
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)],
        require_identity=True,
        _clock=lambda: NOW,
    )
    refund, _delete, calls = _make_identity_harness(lambda _a: True, gate=gate)
    with pytest.raises(GovernanceDenied, match="identified approver"):
        refund("a", 8000)
    assert calls == []


def test_rejected_decision_carries_reason():
    decision = ApprovalDecision(approved=False, approver="munish", reason="not today")
    refund, _delete, calls = _make_identity_harness(lambda _a: decision)
    with pytest.raises(GovernanceDenied, match="not today"):
        refund("a", 8000)
    assert calls == []


def test_invalid_callback_return_denies_fail_closed():
    refund, _delete, calls = _make_identity_harness(lambda _a: "yes")  # type: ignore[arg-type,return-value]
    with pytest.raises(GovernanceDenied, match="fail-closed"):
        refund("a", 8000)
    assert calls == []


def test_trace_records_approver_and_delegation(tmp_path):
    tracer = AirframeTracer(trace_dir=tmp_path)
    refund, _delete, _calls = _make_identity_harness(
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
    refund, _delete, calls = _make_identity_harness(lambda _a: decision, tracer=tracer)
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
    refund, _delete, calls = _make_identity_harness(lambda _a: decision)
    assert refund("a", 8000)["refunded"] == 8000
    assert calls


def test_nan_amount_cannot_bypass_rule_or_ceiling():
    # NaN compares False against gt=5000 and against the ceiling, so
    # it used to execute with no approval at all.
    refund, _delete, calls = _make_identity_harness(lambda _a: fresh_decision())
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
    # Non-finite delegation expiry is a construction error now:
    # use expires_at=None for a standing delegation.
    with pytest.raises(ValueError, match="finite"):
        Delegation(
            tools=("refund_payment",), max_amount=10_000,
            expires_at=float("inf"),
        )


def test_truthy_non_bool_approved_never_approves():
    refund, _delete, calls = _make_identity_harness(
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
    result = gate.request_approval("delete x", lambda _a: decision)
    assert result.approved is True
    assert result.approver == "munish"
    assert result.auth_method == "passkey"
    assert result.consumed is True
    assert result.approval_token is not None


# --------------------------------------------------------------------------
# Section: auth_method_allowlist
# --------------------------------------------------------------------------

STRONG = {"passkey", "hardware_key"}


def step_up_gate(**overrides):
    fields = {
        "rules": [ApprovalRule("refund_payment", "amount_inr", gt=5000)],
        "allowed_auth_methods": STRONG,
        "auth_method_amount_threshold": 10_000,
        "_clock": lambda: NOW,
    }
    fields.update(overrides)
    return HumanApprovalGate(**fields)


def _make_step_up_harness(callback, gate=None, tracer=None):
    calls = []
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=gate or step_up_gate(),
        approval_callback=callback,
        tracer=tracer,
    )

    @harness.govern
    def refund_payment(account_id: str, amount_inr: float) -> dict:
        """Refund."""
        calls.append(amount_inr)
        return {"refunded": amount_inr}

    return refund_payment, calls


def decision(method, ceiling=50_000):
    return ApprovalDecision(
        approver="munish",
        auth_method=method,
        authenticated_at=NOW - 20,  # fresh: strength, not age, is the issue
        delegation=Delegation(
            tools=("refund_payment",), max_amount=ceiling,
            expires_at=NOW + 3600,
        ),
    )


def test_sms_otp_denied_above_threshold_before_execution():
    refund, calls = _make_step_up_harness(lambda _a: decision("sms_otp"))
    with pytest.raises(GovernanceDenied, match="not allowed") as err:
        refund("a", 20_000)
    assert "hardware_key" in str(err.value)
    assert "passkey" in str(err.value)
    assert calls == []


def test_passkey_allowed_above_threshold():
    refund, calls = _make_step_up_harness(lambda _a: decision("passkey"))
    assert refund("a", 20_000)["refunded"] == 20_000
    assert calls == [20_000]


def test_below_threshold_unaffected():
    refund, calls = _make_step_up_harness(lambda _a: decision("sms_otp"))
    assert refund("a", 8_000)["refunded"] == 8_000
    # Exactly at the threshold is not above it.
    assert refund("a", 10_000)["refunded"] == 10_000
    assert calls == [8_000, 10_000]


def test_missing_method_denied_fail_closed():
    refund, calls = _make_step_up_harness(lambda _a: decision(None))
    with pytest.raises(GovernanceDenied, match="no auth_method"):
        refund("a", 20_000)
    assert calls == []


def test_bool_callback_denied_when_allowlist_applies():
    # A bool carries no method; with an allowlist configured that
    # cannot prove step-up auth, so it denies. Below the threshold
    # the same bool callback keeps working.
    refund, calls = _make_step_up_harness(lambda _a: True)
    assert refund("a", 8_000)["refunded"] == 8_000
    with pytest.raises(GovernanceDenied, match="no auth_method"):
        refund("a", 20_000)
    assert calls == [8_000]


def test_allowlist_without_threshold_applies_to_every_approval():
    gate = step_up_gate(auth_method_amount_threshold=None)
    refund, calls = _make_step_up_harness(lambda _a: decision("sms_otp"), gate=gate)
    with pytest.raises(GovernanceDenied, match="not allowed"):
        refund("a", 8_000)
    assert calls == []


def test_no_allowlist_bool_and_sms_unaffected():
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)],
        _clock=lambda: NOW,
    )
    refund, calls = _make_step_up_harness(lambda _a: True, gate=gate)
    assert refund("a", 20_000)["refunded"] == 20_000
    refund2, calls2 = _make_step_up_harness(lambda _a: decision("sms_otp"), gate=gate)
    assert refund2("a", 20_000)["refunded"] == 20_000
    assert calls and calls2


def test_method_names_compare_case_insensitively():
    gate = step_up_gate(allowed_auth_methods={"Passkey"})
    refund, calls = _make_step_up_harness(lambda _a: decision("PASSKEY"), gate=gate)
    assert refund("a", 20_000)["refunded"] == 20_000
    assert calls == [20_000]


def test_rule_level_allowlist():
    gate = HumanApprovalGate(
        rules=[ApprovalRule(
            "refund_payment", "amount_inr", gt=5000,
            allowed_auth_methods=STRONG,
        )],
        _clock=lambda: NOW,
    )
    refund, calls = _make_step_up_harness(lambda _a: decision("sms_otp"), gate=gate)
    with pytest.raises(GovernanceDenied, match="not allowed"):
        refund("a", 8_000)
    assert calls == []
    refund2, _calls2 = _make_step_up_harness(lambda _a: decision("hardware_key"), gate=gate)
    assert refund2("a", 8_000)["refunded"] == 8_000


def test_gate_and_rule_allowlists_intersect():
    gate = HumanApprovalGate(
        rules=[ApprovalRule(
            "refund_payment", "amount_inr", gt=5000,
            allowed_auth_methods={"passkey", "sms_otp"},
        )],
        allowed_auth_methods=STRONG,
        auth_method_amount_threshold=10_000,
        _clock=lambda: NOW,
    )
    # Above threshold: only passkey satisfies both policies.
    refund, calls = _make_step_up_harness(lambda _a: decision("hardware_key"), gate=gate)
    with pytest.raises(GovernanceDenied, match=r"required: \{passkey\}"):
        refund("a", 20_000)
    assert calls == []
    refund2, _c = _make_step_up_harness(lambda _a: decision("passkey"), gate=gate)
    assert refund2("a", 20_000)["refunded"] == 20_000


def test_unverifiable_amount_cannot_prove_below_threshold():
    gate = step_up_gate()
    with pytest.raises(ApprovalRejectedError, match="not allowed"):
        gate.request_approval(
            "refund_payment", lambda _a: decision("sms_otp"),
            tool_name="refund_payment", arguments={"account_id": "a"},
        )


def test_decoy_amount_cannot_hide_principal_from_threshold():
    calls = []
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=step_up_gate(),
        approval_callback=lambda _a: decision("sms_otp"),
    )

    @harness.govern
    def refund_payment(amount: float, amount_inr: float) -> dict:
        """Refund with a small fee beside a large principal."""
        calls.append((amount, amount_inr))
        return {"refunded": amount_inr}

    with pytest.raises(GovernanceDenied, match="not allowed"):
        refund_payment(1, 20_000)
    assert calls == []


def test_trace_records_required_vs_presented(tmp_path):
    tracer = AirframeTracer(trace_dir=tmp_path)
    refund, calls = _make_step_up_harness(
        lambda _a: decision("sms_otp"), tracer=tracer
    )
    with pytest.raises(GovernanceDenied):
        refund("a", 20_000)
    span = [s for s in tracer.get_spans() if s.name == "tool:refund_payment"][0]
    assert span.attributes["decision"] == "DENY"
    assert span.attributes["approval.auth_method"] == "sms_otp"
    assert span.attributes["approval.required_auth_methods"] == "hardware_key,passkey"
    assert calls == []

    tracer2 = AirframeTracer(trace_dir=tmp_path)
    refund2, _c = _make_step_up_harness(lambda _a: decision("passkey"), tracer=tracer2)
    refund2("a", 20_000)
    span2 = [s for s in tracer2.get_spans() if s.name == "tool:refund_payment"][0]
    assert span2.attributes["decision"] == "ALLOW"
    assert span2.attributes["approval.auth_method"] == "passkey"
    assert span2.attributes["approval.required_auth_methods"] == "hardware_key,passkey"


def test_invalid_allowlist_config_rejected():
    with pytest.raises(ValueError, match="at least one method"):
        HumanApprovalGate(allowed_auth_methods=set())
    with pytest.raises(ValueError, match="not a single string"):
        HumanApprovalGate(allowed_auth_methods="passkey")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="requires allowed_auth_methods"):
        HumanApprovalGate(auth_method_amount_threshold=10_000)
    with pytest.raises(ValueError, match="finite"):
        HumanApprovalGate(
            allowed_auth_methods=STRONG,
            auth_method_amount_threshold=float("nan"),
        )
    with pytest.raises(ValueError, match="at least one method"):
        ApprovalRule("refund_payment", "amount_inr", gt=1,
                     allowed_auth_methods=[])


def test_step_up_threshold_triggers_approval_without_a_rule():
    # The docs snippet configures the gate alone — no ApprovalRule,
    # and refund_payment is not a sensitive name. The threshold must
    # still stop a high-value call, or step-up auth approves nothing.
    gate = HumanApprovalGate(
        allowed_auth_methods=STRONG,
        auth_method_amount_threshold=10_000,
        _clock=lambda: NOW,
    )
    refund, calls = _make_step_up_harness(lambda _a: decision("sms_otp"), gate=gate)
    with pytest.raises(GovernanceDenied, match="not allowed"):
        refund("a", 20_000)
    assert calls == []
    refund2, calls2 = _make_step_up_harness(lambda _a: decision("passkey"), gate=gate)
    assert refund2("a", 20_000)["refunded"] == 20_000
    assert calls2 == [20_000]
    # Below the threshold no approval is demanded at all.
    refund3, calls3 = _make_step_up_harness(lambda _a: decision("sms_otp"), gate=gate)
    assert refund3("a", 8_000)["refunded"] == 8_000
    assert calls3 == [8_000]


def test_negative_amount_cannot_slip_under_threshold_or_ceiling():
    # A negative refund is a charge: magnitude binds, sign does not
    # exempt. Covers the step-up trigger and the delegation ceiling.
    gate = HumanApprovalGate(
        allowed_auth_methods=STRONG,
        auth_method_amount_threshold=10_000,
        _clock=lambda: NOW,
    )
    refund, calls = _make_step_up_harness(lambda _a: decision("sms_otp"), gate=gate)
    with pytest.raises(GovernanceDenied, match="not allowed"):
        refund("a", -20_000)
    assert calls == []
    refund2, calls2 = _make_step_up_harness(
        lambda _a: decision("passkey", ceiling=10_000), gate=gate
    )
    with pytest.raises(GovernanceDenied, match="exceeds delegation ceiling"):
        refund2("a", -20_000)
    assert calls2 == []


def test_non_string_auth_method_denies_instead_of_crashing():
    refund, calls = _make_step_up_harness(
        lambda _a: ApprovalDecision(
            approver="munish", auth_method=123,  # type: ignore[arg-type]
            authenticated_at=NOW - 20,
        )
    )
    with pytest.raises(GovernanceDenied, match="approval_callback raised"):
        refund("a", 20_000)
    assert calls == []


# --------------------------------------------------------------------------
# Section: issue61_pending_fixes
# --------------------------------------------------------------------------

# --- 1. Decimal / numeric bypass -------------------------------------


@pytest.mark.parametrize(
    "amount",
    [Decimal("99999"), Decimal("-99999"), Fraction(99999), 99999, "99999"],
)
def test_approval_rule_matches_decimal_and_real(amount) -> None:
    rule = ApprovalRule("refund_payment", "amount_inr", gt=5000)
    assert rule.matches("refund_payment", {"amount_inr": amount})
    assert not rule.matches(
        "refund_payment", {"amount_inr": Decimal("100")}
    )


@pytest.mark.parametrize(
    "amount", [Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")]
)
def test_approval_rule_decimal_nonfinite_forces_gate(amount) -> None:
    rule = ApprovalRule("refund_payment", "amount_inr", gt=5000)
    assert rule.matches("refund_payment", {"amount_inr": amount})


def test_decimal_amount_end_to_end_denied_without_approval() -> None:
    calls: list[Decimal] = []
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
        ),
        approval_callback=lambda _req: False,
        trace=False,
    )

    @harness.govern
    def refund_payment(amount_inr: Decimal) -> Decimal:
        calls.append(amount_inr)
        return amount_inr

    with pytest.raises(GovernanceDenied):
        refund_payment(amount_inr=Decimal("99999"))
    assert calls == []
    assert refund_payment(amount_inr=Decimal("100")) == Decimal("100")


def test_decimal_delegation_ceiling_and_step_up() -> None:
    gate = HumanApprovalGate()
    decision = ApprovalDecision(
        approved=True,
        approver="munish",
        delegation=Delegation(max_amount=Decimal("10000")),  # type: ignore[arg-type]
    )
    with pytest.raises(Exception, match="delegation ceiling"):
        gate.request_approval(
            "refund_payment", lambda _req: decision,
            tool_name="refund_payment",
            arguments={"amount_inr": Decimal("99999")},
        )
    # Under the ceiling, a Decimal amount verifies fine.
    gate.request_approval(
        "refund_payment", lambda _req: decision,
        tool_name="refund_payment",
        arguments={"amount_inr": Decimal("500")},
    )

    step_up = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=Decimal("10000"),  # type: ignore[arg-type]
    )
    assert step_up.requires_approval(
        "refund_payment", {"amount_inr": Decimal("99999")}
    )
    assert not step_up.requires_approval(
        "refund_payment", {"amount_inr": Decimal("500")}
    )


@pytest.mark.parametrize("amount", [Decimal("NaN"), Decimal("Infinity")])
def test_decimal_nonfinite_denied_fail_closed(amount) -> None:
    gate = HumanApprovalGate()
    with pytest.raises(Exception, match="not a finite number"):
        gate.request_approval(
            "pay", lambda _req: True, tool_name="pay",
            arguments={"amount": amount},
        )


def test_bool_is_not_an_amount() -> None:
    rule = ApprovalRule("pay", "amount", gt=0)
    assert not rule.matches("pay", {"amount": True})


# --- 2. Default-on tracing cost ---------------------------------------


def test_tracer_lazy_file_and_no_fsync_per_span(tmp_path, monkeypatch) -> None:
    fsyncs: list[int] = []
    monkeypatch.setattr(os, "fsync", lambda fd: fsyncs.append(fd))
    trace_dir = tmp_path / "traces"
    tracer = AirframeTracer(trace_dir=trace_dir)
    assert not trace_dir.exists()  # nothing created until first span
    with tracer.start_span("a"):
        pass
    with tracer.start_span("b"):
        pass
    assert tracer.trace_file.exists()
    assert fsyncs == []  # buffered append, no per-span fsync
    assert [s.name for s in load_trace(tracer.trace_file)] == ["a", "b"]
    tracer.flush()
    assert len(fsyncs) == 1
    tracer.close()
    assert len(fsyncs) == 2


def test_tracer_fsync_opt_in(tmp_path, monkeypatch) -> None:
    fsyncs: list[int] = []
    monkeypatch.setattr(os, "fsync", lambda fd: fsyncs.append(fd))
    tracer = AirframeTracer(trace_dir=tmp_path, fsync=True)
    with tracer.start_span("a"):
        pass
    assert len(fsyncs) == 1
    tracer.close()


def test_tracer_bounded_spans(tmp_path) -> None:
    tracer = AirframeTracer(trace_dir=tmp_path, max_spans=3)
    for i in range(10):
        with tracer.start_span(f"s{i}"):
            pass
    assert [s.name for s in tracer.get_spans()] == ["s7", "s8", "s9"]
    # The file keeps everything.
    assert len(load_trace(tracer.trace_file)) == 10
    tracer.close()


def test_unused_harness_creates_no_trace_file(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    Harness(allowed_tools=["x"])
    assert not (tmp_path / ".airframe").exists()


# --- 3. Carried over ---------------------------------------------------


def test_langgraph_async_only_tool() -> None:
    pytest.importorskip("langchain_core")
    from langchain_core.tools import StructuredTool

    from airframe.integrations.langgraph import govern_tools

    async def afoo(x: int) -> int:
        return x + 1

    tool = StructuredTool.from_function(
        coroutine=afoo, name="afoo", description="async only"
    )
    assert tool.func is None
    governed = govern_tools([tool], allowed_tools=["afoo"], tracer=False)
    assert asyncio.run(governed[0].ainvoke({"x": 2})) == 3
    assert governed[0].invoke({"x": 1}) == 2


class _BadTracer(AirframeTracer):
    def record_span(self, record) -> None:  # type: ignore[override]
        raise OSError("disk full")


def test_failed_audit_write_after_execution_keeps_commit(tmp_path) -> None:
    budget = BudgetTracker(max_cost_usd=1.0)
    harness = Harness(
        allowed_tools=["pay"], budget=budget, estimated_cost_usd=0.5,
        trace=_BadTracer(trace_dir=tmp_path),
    )
    calls: list[int] = []

    @harness.govern
    def pay() -> str:
        calls.append(1)
        return "ok"

    with pytest.raises(AuditWriteError) as excinfo:
        pay()
    assert calls == [1]  # executed
    assert excinfo.value.result is not None
    assert excinfo.value.result.success
    # Commit stands: spend that happened is not refunded.
    assert budget.total_cost_usd == pytest.approx(0.5)
    assert budget.reserved_cost_usd == 0.0
    assert budget.active_reservations_count == 0


def test_failed_audit_write_on_denial_refunds(tmp_path) -> None:
    budget = BudgetTracker(max_cost_usd=1.0)
    harness = Harness(
        allowed_tools=["delete_record"], budget=budget,
        estimated_cost_usd=0.5, approval_callback=lambda _req: False,
        trace=_BadTracer(trace_dir=tmp_path),
    )

    @harness.govern
    def delete_record() -> str:
        return "gone"

    with pytest.raises(AuditWriteError):
        delete_record()
    assert budget.total_cost_usd == 0.0
    assert budget.reserved_cost_usd == 0.0


def test_emit_expired_guarded(tmp_path, caplog) -> None:
    budget = BudgetTracker(
        max_cost_usd=1.0, reservation_ttl_seconds=0.01,
        tracer=_BadTracer(trace_dir=tmp_path),
    )
    budget.reserve(estimated_cost_usd=0.5)
    time.sleep(0.02)
    with caplog.at_level(logging.ERROR):
        expired = budget.sweep_expired()  # must not raise
    assert len(expired) == 1
    assert budget.reserved_cost_usd == 0.0
    assert "reservation expiry" in caplog.text  # logged, not silent


def test_security_md_current() -> None:
    import airframe

    text = (Path(__file__).parents[2] / "SECURITY.md").read_text()
    major_minor = ".".join(airframe.__version__.split(".")[:2])
    assert f"{major_minor}.x" in text
    assert "0.1.x" not in text


# --- 4. Small ----------------------------------------------------------


def test_trace_canonical_tracer_deprecated_alias(tmp_path) -> None:
    tracer = AirframeTracer(trace_dir=tmp_path)
    assert Harness(allowed_tools=["x"], trace=tracer).tracer is tracer
    assert Harness(allowed_tools=["x"], trace=False).tracer is None
    with pytest.warns(DeprecationWarning, match="tracer="):
        assert Harness(allowed_tools=["x"], tracer=tracer).tracer is tracer
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with pytest.raises(ValueError, match="only one of trace="):
            Harness(allowed_tools=["x"], trace=False, tracer=tracer)
    with pytest.raises(ValueError, match="trace must be"):
        Harness(allowed_tools=["x"], trace="yes")  # type: ignore[arg-type]


def test_registry_errors_logged_not_swallowed(caplog) -> None:
    registry = ToolRegistry()

    def fn(x: int) -> int:
        return x

    registry.register(fn)
    with caplog.at_level(logging.WARNING):
        specs = registry.list_specs(["fn", "typo_tool"])
    assert [s.name for s in specs] == ["fn"]
    assert "typo_tool" in caplog.text


def test_governance_denied_default_kind() -> None:
    assert GovernanceDenied("boom").kind is DenialReason.DENIED


class _Item(BaseModel):
    amount: Decimal


def test_check_and_call_coerce_identically() -> None:

    harness = Harness(
        allowed_tools=["refund"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund", "amount", gt=5000)]
        ),
        approval_callback=lambda _req: False,
        trace=False,
    )
    seen: list[tuple[object, object]] = []

    @harness.govern
    def refund(item: _Item, amount: Decimal = Decimal("0")) -> str:
        seen.append((item, amount))
        return "ok"

    decision = harness.check(
        "refund", {"item": {"amount": "5"}, "amount": "100"}
    )
    assert decision.allowed
    assert isinstance(decision.arguments["item"], _Item)
    assert decision.arguments["amount"] == Decimal("100")
    assert refund(item={"amount": "5"}, amount="100") == "ok"  # type: ignore[arg-type]
    assert isinstance(seen[0][0], _Item)

    # Decimal string amount: check and call both see the rule match.
    decision = harness.check(
        "refund", {"item": {"amount": "5"}, "amount": "99999"}
    )
    assert decision.requires_approval
    with pytest.raises(GovernanceDenied):
        refund(item={"amount": "5"}, amount="99999")  # type: ignore[arg-type]
