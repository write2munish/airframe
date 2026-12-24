"""Issue #70 Med findings 01-05: overflow, executed-marker, bare-string
policy, typo'd rules, nested/minor-unit amounts."""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from airframe import (
    ApprovalDecision,
    ApprovalRule,
    AuditWriteError,
    Delegation,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)
from airframe.harness import denial_text
from airframe.integrations.mcp import govern_mcp_session
from airframe.telemetry import AirframeTracer
from airframe.tools import ToolExecutionResult

HUGE = 10**400


# --- 01 overflow -------------------------------------------------------

def test_huge_int_amount_rule_denies_not_crashes() -> None:
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount", gt=5000)]
    )
    assert gate.requires_approval(
        "refund_payment", {"amount": HUGE}
    )
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=gate,
        approval_callback=lambda _r: False,
        trace=False,
    )

    @harness.govern
    def refund_payment(amount: Any) -> dict[str, bool]:
        return {"ok": True}

    with pytest.raises(GovernanceDenied):
        refund_payment(amount=HUGE)


def test_huge_int_delegation_and_step_up() -> None:
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=10_000,
    )
    assert gate.requires_approval("refund_payment", {"amount": HUGE})
    with pytest.raises(Exception) as excinfo:
        gate.request_approval(
            "refund_payment",
            lambda _r: ApprovalDecision(
                approver="m", auth_method="passkey",
                delegation=Delegation(tools=("refund_payment",),
                                      max_amount=100),
            ),
            tool_name="refund_payment",
            arguments={"amount": HUGE},
        )
    assert getattr(excinfo.value, "reason_code", None) is (
        DenialReason.DELEGATION_CEILING
    )


# --- 02 executed marker --------------------------------------------------

def test_denial_text_executed_vs_not() -> None:
    executed = AuditWriteError(
        "disk full",
        result=ToolExecutionResult(
            tool_name="refund_payment", success=True,
            output={"refund_id": "r1"},
        ),
    )
    text = denial_text(executed)
    assert text.startswith("EXECUTED")
    assert "Do NOT retry" in text
    assert "r1" in text
    assert not text.startswith("DENIED")

    failed = AuditWriteError(
        "disk full",
        result=ToolExecutionResult(
            tool_name="refund_payment", success=False,
            error="gateway timeout",
            reason_code=DenialReason.EXECUTION_ERROR,
        ),
    )
    assert denial_text(failed).startswith("EXECUTED")
    assert "gateway timeout" in denial_text(failed)

    denied = AuditWriteError(
        "disk full",
        result=ToolExecutionResult(
            tool_name="refund_payment", success=False,
            error="not allowlisted",
            reason_code=DenialReason.NOT_ALLOWLISTED,
        ),
    )
    assert denial_text(denied).startswith("DENIED")
    assert "did not execute" in denial_text(denied)
    assert denial_text(AuditWriteError("disk full")).startswith("DENIED")


async def test_mcp_post_execution_audit_failure_says_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executed: list[str] = []

    class Session:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            executed.append(name)
            return {"refund_id": "r1"}

    tracer = AirframeTracer(trace_dir=tmp_path / "traces")
    governed = govern_mcp_session(
        Session(), allowed_tools=["refund_payment"], trace=tracer
    )
    assert await governed.call_tool("refund_payment", {}) == {
        "refund_id": "r1"
    }

    def boom(record: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tracer, "record_span", boom)
    result = await governed.call_tool("refund_payment", {})
    text = result["content"][0]["text"] if isinstance(result, dict) else (
        result.content[0].text
    )
    assert executed == ["refund_payment", "refund_payment"]
    assert text.startswith("EXECUTED")
    assert "Do NOT retry" in text
    assert "r1" in text


# --- 03 bare-string policy ----------------------------------------------

def test_bare_string_policy_fields_raise() -> None:
    with pytest.raises(ValueError, match="Delegation.tools"):
        Delegation(tools="refund_*")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="allowed_tools"):
        Harness(allowed_tools="get_balance", trace=False)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="sensitive_patterns"):
        HumanApprovalGate(sensitive_patterns="delete")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="rules"):
        HumanApprovalGate(
            rules=ApprovalRule("refund_payment", "amount", gt=1)  # type: ignore[arg-type]
        )
    # List/set forms normalise instead of failing open.
    assert Delegation(tools=["refund_*"]).tools == ("refund_*",)  # type: ignore[arg-type]
    harness = Harness(allowed_tools=("get_balance",), trace=False)  # type: ignore[arg-type]
    assert harness.runner.allowed_tools == ["get_balance"]


# --- 04 typo'd rule -------------------------------------------------------

def test_typo_rule_tool_and_argument_warn() -> None:
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_paymnt", "amount_inr", gt=5000)]
    )
    with pytest.warns(UserWarning, match="refund_paymnt"):
        Harness(
            allowed_tools=["refund_payment"], approval_gate=gate,
            trace=False,
        )

    gate2 = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amout_inr", gt=5000)]
    )
    harness = Harness(
        allowed_tools=["refund_payment"], approval_gate=gate2,
        trace=False,
    )
    with pytest.warns(UserWarning, match="amout_inr"):
        @harness.govern
        def refund_payment(amount_inr: float) -> dict[str, bool]:
            return {"ok": True}

    # Correct rule: no warning.
    gate3 = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
    )
    harness3 = Harness(
        allowed_tools=["refund_payment"], approval_gate=gate3,
        trace=False,
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        @harness3.govern
        def refund_payment2(amount_inr: float) -> dict[str, bool]:
            return {"ok": True}


# --- 05 nested / minor-unit amounts --------------------------------------

class _Payment(BaseModel):
    amount: float
    currency: str = "INR"


def test_nested_and_cents_amounts_bind() -> None:
    rule = ApprovalRule("refund_payment", "amount", gt=5000)
    assert rule.matches(
        "refund_payment", {"payment": _Payment(amount=9000)}
    )
    assert rule.matches(
        "refund_payment", {"payment": {"amount": 9000}}
    )
    assert not rule.matches(
        "refund_payment", {"payment": {"amount": 100}}
    )
    dotted = ApprovalRule("refund_payment", "payment.amount", gt=5000)
    assert dotted.matches(
        "refund_payment", {"payment": {"amount": 9000}}
    )

    cents = ApprovalRule("refund_payment", "amount_cents", gt=500_000)
    assert cents.matches("refund_payment", {"amount_cents": 900_000})

    # Delegation ceiling and step-up see nested / cents amounts too.
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=10_000,
    )
    assert gate.requires_approval(
        "refund_payment", {"payment": {"amount": 99_000}}
    )
    assert gate.requires_approval(
        "refund_payment", {"amount_cents": 2_000_000}
    )
    with pytest.raises(Exception) as excinfo:
        HumanApprovalGate().request_approval(
            "refund_payment",
            lambda _r: ApprovalDecision(
                approver="m",
                delegation=Delegation(max_amount=100),
            ),
            tool_name="refund_payment",
            arguments={"payment": _Payment(amount=9000)},
        )
    assert getattr(excinfo.value, "reason_code", None) is (
        DenialReason.DELEGATION_CEILING
    )
