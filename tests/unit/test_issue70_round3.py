"""Issue #70 reviewer round 3: executed-marker for execution errors,
stall rendering, amount-detection fail-open holes, typo warnings,
false denials, traversal sharing, huge numbers, bare strings."""

from __future__ import annotations

import asyncio
import time
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from pydantic import BaseModel

from airframe import (
    ALLOW_ALL_TOOLS,
    ApprovalDecision,
    ApprovalRule,
    Delegation,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
    StallDetectedError,
    StallDetector,
)
from airframe.harness import denial_is_error, denial_text
from airframe.integrations.mcp import govern_mcp_session
from airframe.telemetry import AirframeTracer
from airframe.tools import ToolRegistry
from airframe.tools.scoper import ScopedToolInjector

HUGE = 10**5000


# --- 29 execution error / stall reads EXECUTED --------------------------

def test_execution_error_reads_executed_not_denied() -> None:
    harness = Harness(allowed_tools=["charge"], trace=False)

    @harness.govern
    def charge(amount: float) -> dict[str, bool]:
        raise TimeoutError("gateway timeout after charge")

    with pytest.raises(GovernanceDenied) as excinfo:
        charge(amount=5)
    err = excinfo.value
    assert err.kind is DenialReason.EXECUTION_ERROR
    assert err.executed is True
    text = denial_text(err)
    assert text.startswith("EXECUTED")
    assert "already ran" in text
    assert "do NOT retry blindly" in text
    assert not text.startswith("DENIED")


async def test_mcp_execution_error_and_stall_read_executed() -> None:
    class Session:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            raise TimeoutError("charged then timeout")

    harness = Harness(
        allowed_tools=["charge"], trace=False,
        stall_detector=StallDetector(stall_threshold=2),
    )
    governed = govern_mcp_session(Session(), harness=harness)

    def text_of(result: Any) -> tuple[bool, str]:
        if isinstance(result, dict):
            return result["isError"], result["content"][0]["text"]
        return getattr(result, "is_error", getattr(result, "isError", None)), result.content[0].text

    is_error, text = text_of(await governed.call_tool("charge", {"amount": 5}))
    assert is_error is True
    assert text.startswith("EXECUTED")
    assert "[execution_error]" in text
    # Second identical failure trips the stall detector: rendered,
    # not raised through the adapter, and still EXECUTED.
    is_error, text = text_of(await governed.call_tool("charge", {"amount": 5}))
    assert is_error is True
    assert text.startswith("EXECUTED")
    assert "[stall_detected]" in text


def test_stall_denial_text_not_executed() -> None:
    text = denial_text(StallDetectedError("stalled", executed=False))
    assert text.startswith("DENIED")
    assert "[stall_detected]" in text
    assert "did not execute" in text


async def test_mcp_executed_success_is_not_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Session:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"refund_id": "r1"}

    tracer = AirframeTracer(trace_dir=tmp_path / "traces")
    governed = govern_mcp_session(
        Session(), allowed_tools=["refund"], trace=tracer
    )
    assert await governed.call_tool("refund", {}) == {"refund_id": "r1"}

    def boom(record: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tracer, "record_span", boom)
    result = await governed.call_tool("refund", {})
    if isinstance(result, dict):
        is_error, text = result["isError"], result["content"][0]["text"]
    else:
        is_error, text = getattr(result, "is_error", getattr(result, "isError", None)), result.content[0].text
    # Executed successfully: isError=False so clients do not retry.
    assert is_error is False
    assert text.startswith("EXECUTED")
    assert "Do NOT retry" in text


def test_denial_is_error_variants() -> None:
    from airframe import AuditWriteError
    from airframe.tools import ToolExecutionResult

    ok = AuditWriteError("x", result=ToolExecutionResult(
        tool_name="t", success=True, output=1, executed=True))
    assert denial_is_error(ok) is False
    failed = AuditWriteError("x", result=ToolExecutionResult(
        tool_name="t", success=False, error="boom", executed=True,
        reason_code=DenialReason.EXECUTION_ERROR))
    assert denial_is_error(failed) is True
    assert denial_is_error(AuditWriteError("x")) is True


# --- 33 amount detection fail-open --------------------------------------

@dataclass
class _PayDC:
    amount: float


class _PayNT(NamedTuple):
    amount: float


def test_dataclass_and_namedtuple_amounts_bind() -> None:
    rule = ApprovalRule("refund", "amount", gt=5000)
    assert rule.matches("refund", {"payment": _PayDC(9_999_999)})
    assert rule.matches("refund", {"payment": _PayNT(9_999_999)})
    assert not rule.matches("refund", {"payment": _PayDC(100)})


def test_depth_cutoff_fails_closed() -> None:
    deep: dict[str, Any] = {"amount": 9_999_999}
    for _ in range(12):
        deep = {"x": deep}
    rule = ApprovalRule("refund", "amount", gt=5000)
    assert rule.matches("refund", deep)
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=10_000,
    )
    assert gate.requires_approval("refund", deep)
    # Delegation ceiling cannot verify a hidden amount: deny.
    with pytest.raises(Exception) as excinfo:
        HumanApprovalGate().request_approval(
            "refund",
            lambda _r: ApprovalDecision(
                approver="m", delegation=Delegation(max_amount=100)),
            tool_name="refund", arguments=deep,
        )
    assert getattr(excinfo.value, "reason_code", None) is (
        DenialReason.DELEGATION_CEILING
    )


def test_camelcase_and_non_token_amount_names() -> None:
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=10_000,
    )
    for args in (
        {"totalAmount": 9_999_999},
        {"priceCents": 9_999_999},
        {"value_inr": 9_999_999},
        {"refund_inr": 9_999_999},
        {"payout": 9_999_999},
        {"principal": 9_999_999},
        {"fee": 9_999_999},
        {"amt": 9_999_999},
        {"transfer_value": 9_999_999},
    ):
        assert gate.requires_approval("refund", args), args
    rule = ApprovalRule("refund", "totalAmount", gt=5000)
    assert rule.matches("refund", {"payment": {"totalAmount": 9000}})


# --- 34 false denials ----------------------------------------------------

def test_price_id_and_count_are_not_amounts() -> None:
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=100,
    )
    assert not gate.requires_approval("charge", {"price_id": "price_abc"})
    assert not gate.requires_approval("charge", {"total_count": 9_999_999})
    assert not gate.requires_approval("charge", {"amount_type": "full"})
    assert not gate.requires_approval("charge", {"fee_waived": True})


def test_minor_units_compare_raw_in_auto_detection() -> None:
    # Reverted (#70 blockers): x0.01 normalisation made a
    # cents-denominated threshold 100x laxer. Raw comparison
    # over-triggers beside a major-unit amount but fails closed.
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=100,
    )
    assert gate.requires_approval(
        "charge", {"amount": 5, "amount_cents": 900})
    assert gate.requires_approval("charge", {"amount_cents": 20_000})
    assert not gate.requires_approval("charge", {"amount_cents": 90})
    # Delegation ceiling likewise raw.
    with pytest.raises(Exception) as excinfo:
        HumanApprovalGate().request_approval(
            "charge",
            lambda _r: ApprovalDecision(
                approver="m", delegation=Delegation(max_amount=100)),
            tool_name="charge",
            arguments={"amount": 5, "amount_cents": 900},
        )
    assert getattr(excinfo.value, "reason_code", None) is (
        DenialReason.DELEGATION_CEILING
    )
    # Explicitly named minor-unit rule compares raw.
    rule = ApprovalRule("charge", "amount_cents", gt=500_000)
    assert rule.matches("charge", {"amount_cents": 900_000})
    assert not rule.matches("charge", {"amount_cents": 900})


# --- 32 typo warnings ------------------------------------------------------

class _Payment(BaseModel):
    amount: float


def _govern_with_rule(rule: ApprovalRule) -> list[warnings.WarningMessage]:
    harness = Harness(
        allowed_tools=ALLOW_ALL_TOOLS,
        approval_gate=HumanApprovalGate(rules=[rule]),
        trace=False,
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")

        @harness.govern
        def refund(payment: _Payment) -> dict[str, bool]:
            return {"ok": True}

    # Only this feature's warnings: unrelated warnings (e.g. a
    # ResourceWarning from an earlier test's garbage, whose GC
    # timing differs across Python versions) must not flake this.
    return [
        w for w in caught
        if issubclass(w.category, UserWarning)
        and "ApprovalRule" in str(w.message)
    ]


def test_typo_warnings_nested_and_dotted() -> None:
    # Plain name matching a nested field: no false positive.
    assert _govern_with_rule(ApprovalRule("refund", "amount", gt=5)) == []
    assert _govern_with_rule(
        ApprovalRule("refund", "payment.amount", gt=5)) == []
    # Dotted tail typo warns.
    caught = _govern_with_rule(
        ApprovalRule("refund", "payment.amout", gt=5))
    assert any("payment.amout" in str(w.message) for w in caught)
    # Plain typo warns.
    caught = _govern_with_rule(ApprovalRule("refund", "amout", gt=5))
    assert any("amout" in str(w.message) for w in caught)


def test_typo_warning_allow_all_tool_name() -> None:
    harness = Harness(
        allowed_tools=ALLOW_ALL_TOOLS,
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_paymnt", "amount", gt=5)]),
        trace=False,
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")

        @harness.govern
        def refund_payment(amount: float) -> dict[str, bool]:
            return {"ok": True}

    assert any("refund_paymnt" in str(w.message) for w in caught)


async def test_mcp_typo_warning_from_observed_payload() -> None:
    class Session:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"ok": True}

    governed = govern_mcp_session(
        Session(), allowed_tools=["refund"], trace=False,
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund", "amout", gt=5)]),
        approval_callback=lambda _r: True,
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert await governed.call_tool("refund", {"amount": 5}) == {"ok": True}
    assert any("amout" in str(w.message) for w in caught)


def test_openai_typo_warning_from_schema() -> None:
    pytest.importorskip("agents")
    from agents import function_tool

    from airframe.integrations.openai_agents import govern_tools

    @function_tool
    def refund_payment_r3(amount_inr: float) -> dict:
        """Refund."""
        return {"ok": True}

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        govern_tools(
            [refund_payment_r3], allowed_tools=["refund_payment_r3"],
            approval_gate=HumanApprovalGate(rules=[
                ApprovalRule("refund_payment_r3", "amout_inr", gt=5)]),
            approval_callback=lambda _r: True, trace=False,
        )
    assert any("amout_inr" in str(w.message) for w in caught)


# --- 35 traversal once ------------------------------------------------------

def test_traversal_shared_across_rules() -> None:
    rules = [ApprovalRule("t", f"arg{i}", gt=5) for i in range(20)]
    gate = HumanApprovalGate(rules=rules)
    args = {"items": [{"x": i} for i in range(200_000)]}
    start = time.perf_counter()
    assert gate.requires_approval("t", args) is False
    # Was 2.81s with per-rule traversal; shared scan is well under.
    assert time.perf_counter() - start < 1.5


# --- 30 huge numbers --------------------------------------------------------

def test_huge_int_no_crash_anywhere() -> None:
    harness = Harness(
        allowed_tools=["x"], trace=False,
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("x", "amount", gt=5)]),
        approval_callback=lambda _r: True,
        stall_detector=StallDetector(),
    )

    @harness.govern
    def x(amount: Any) -> int:
        return 1

    assert x(amount=HUGE) == 1
    with pytest.raises(ValueError):
        ApprovalRule("x", "amount", gt=HUGE)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Harness(allowed_tools=["x"], trace=False,
                estimated_cost_usd=HUGE)  # type: ignore[arg-type]


# --- 31 bare strings / sensitive_patterns=[] --------------------------------

def test_bare_strings_and_empty_sensitive_patterns(tmp_path: Path) -> None:
    tools_file = tmp_path / "tools.py"
    tools_file.write_text("def pay():\n    return 1\n")
    registry = ToolRegistry()
    with pytest.raises(ValueError, match="allowed_names"):
        registry.load_from_file(tools_file, allowed_names="pay")  # type: ignore[arg-type]
    registry.load_from_file(tools_file, allowed_names=["pay"])
    with pytest.raises(ValueError, match="names"):
        registry.list_specs("pay")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="tool_names"):
        ScopedToolInjector(registry).bind_phase("execution", "pay")  # type: ignore[arg-type]
    # Explicit [] disables defaults instead of re-enabling them.
    gate = HumanApprovalGate(sensitive_patterns=[])
    assert gate.sensitive_patterns == []
    assert not gate.requires_approval("delete_everything")
    assert HumanApprovalGate().requires_approval("delete_everything")


def test_async_execution_error_executed() -> None:
    harness = Harness(allowed_tools=["charge"], trace=False)

    @harness.govern
    async def charge(amount: float) -> dict[str, bool]:
        raise TimeoutError("timeout")

    with pytest.raises(GovernanceDenied) as excinfo:
        asyncio.run(charge(amount=5))
    assert excinfo.value.executed is True
