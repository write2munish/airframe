"""Auth-method allowlist (#54): step-up auth, SMS is not a passkey."""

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


def make_harness(callback, gate=None, tracer=None):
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
    refund, calls = make_harness(lambda _a: decision("sms_otp"))
    with pytest.raises(GovernanceDenied, match="not allowed") as err:
        refund("a", 20_000)
    assert "hardware_key" in str(err.value)
    assert "passkey" in str(err.value)
    assert calls == []


def test_passkey_allowed_above_threshold():
    refund, calls = make_harness(lambda _a: decision("passkey"))
    assert refund("a", 20_000)["refunded"] == 20_000
    assert calls == [20_000]


def test_below_threshold_unaffected():
    refund, calls = make_harness(lambda _a: decision("sms_otp"))
    assert refund("a", 8_000)["refunded"] == 8_000
    # Exactly at the threshold is not above it.
    assert refund("a", 10_000)["refunded"] == 10_000
    assert calls == [8_000, 10_000]


def test_missing_method_denied_fail_closed():
    refund, calls = make_harness(lambda _a: decision(None))
    with pytest.raises(GovernanceDenied, match="no auth_method"):
        refund("a", 20_000)
    assert calls == []


def test_bool_callback_denied_when_allowlist_applies():
    # A bool carries no method; with an allowlist configured that
    # cannot prove step-up auth, so it denies. Below the threshold
    # the same bool callback keeps working.
    refund, calls = make_harness(lambda _a: True)
    assert refund("a", 8_000)["refunded"] == 8_000
    with pytest.raises(GovernanceDenied, match="no auth_method"):
        refund("a", 20_000)
    assert calls == [8_000]


def test_allowlist_without_threshold_applies_to_every_approval():
    gate = step_up_gate(auth_method_amount_threshold=None)
    refund, calls = make_harness(lambda _a: decision("sms_otp"), gate=gate)
    with pytest.raises(GovernanceDenied, match="not allowed"):
        refund("a", 8_000)
    assert calls == []


def test_no_allowlist_bool_and_sms_unaffected():
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)],
        _clock=lambda: NOW,
    )
    refund, calls = make_harness(lambda _a: True, gate=gate)
    assert refund("a", 20_000)["refunded"] == 20_000
    refund2, calls2 = make_harness(lambda _a: decision("sms_otp"), gate=gate)
    assert refund2("a", 20_000)["refunded"] == 20_000
    assert calls and calls2


def test_method_names_compare_case_insensitively():
    gate = step_up_gate(allowed_auth_methods={"Passkey"})
    refund, calls = make_harness(lambda _a: decision("PASSKEY"), gate=gate)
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
    refund, calls = make_harness(lambda _a: decision("sms_otp"), gate=gate)
    with pytest.raises(GovernanceDenied, match="not allowed"):
        refund("a", 8_000)
    assert calls == []
    refund2, _calls2 = make_harness(lambda _a: decision("hardware_key"), gate=gate)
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
    refund, calls = make_harness(lambda _a: decision("hardware_key"), gate=gate)
    with pytest.raises(GovernanceDenied, match=r"required: \{passkey\}"):
        refund("a", 20_000)
    assert calls == []
    refund2, _c = make_harness(lambda _a: decision("passkey"), gate=gate)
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
    refund, calls = make_harness(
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
    refund2, _c = make_harness(lambda _a: decision("passkey"), tracer=tracer2)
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
    refund, calls = make_harness(lambda _a: decision("sms_otp"), gate=gate)
    with pytest.raises(GovernanceDenied, match="not allowed"):
        refund("a", 20_000)
    assert calls == []
    refund2, calls2 = make_harness(lambda _a: decision("passkey"), gate=gate)
    assert refund2("a", 20_000)["refunded"] == 20_000
    assert calls2 == [20_000]
    # Below the threshold no approval is demanded at all.
    refund3, calls3 = make_harness(lambda _a: decision("sms_otp"), gate=gate)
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
    refund, calls = make_harness(lambda _a: decision("sms_otp"), gate=gate)
    with pytest.raises(GovernanceDenied, match="not allowed"):
        refund("a", -20_000)
    assert calls == []
    refund2, calls2 = make_harness(
        lambda _a: decision("passkey", ceiling=10_000), gate=gate
    )
    with pytest.raises(GovernanceDenied, match="exceeds delegation ceiling"):
        refund2("a", -20_000)
    assert calls2 == []


def test_non_string_auth_method_denies_instead_of_crashing():
    refund, calls = make_harness(
        lambda _a: ApprovalDecision(
            approver="munish", auth_method=123,  # type: ignore[arg-type]
            authenticated_at=NOW - 20,
        )
    )
    with pytest.raises(GovernanceDenied, match="approval_callback raised"):
        refund("a", 20_000)
    assert calls == []
