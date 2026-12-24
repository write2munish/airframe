"""Developer front door: structured denials, fail-closed defaults,
dry-run check, requires_approval, loop-safe sync, Phase 0 bugs."""

from __future__ import annotations

import asyncio
import math
from typing import Literal

import pytest
from pydantic import BaseModel

from airframe import (
    ALLOW_ALL_TOOLS,
    AirframeTracer,
    ApprovalRequest,
    ApprovalRule,
    BudgetTracker,
    DenialReason,
    ExecutableGuard,
    GovernanceDenied,
    GuardViolationError,
    Harness,
    HumanApprovalGate,
    RegexSensor,
)
from airframe.tools import ToolRegistry, ToolRunner


def _harness(tmp_path, **kw):
    kw.setdefault("tracer", AirframeTracer(trace_dir=tmp_path))
    return Harness(**kw)


def test_top_level_exports():
    assert AirframeTracer and RegexSensor and ExecutableGuard
    assert GuardViolationError and ApprovalRequest and DenialReason


def test_allowlist_required_and_empty_denies(tmp_path):
    with pytest.raises((TypeError, ValueError)):
        Harness()  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="allowed_tools is required"):
        Harness(allowed_tools=None)  # type: ignore[arg-type]
    harness = _harness(tmp_path, allowed_tools=[])

    @harness.govern
    def get_balance(account_id: str) -> dict:
        return {"balance": 1}

    with pytest.raises(GovernanceDenied) as err:
        get_balance("a")
    assert err.value.kind is DenialReason.NOT_ALLOWLISTED
    assert err.value.reason_code is DenialReason.NOT_ALLOWLISTED
    assert err.value.tool == "get_balance"
    assert err.value.trace_id


def test_structured_approval_request_and_old_string_callback(tmp_path):
    seen = []

    def callback(request):
        seen.append(request)
        return False

    harness = _harness(
        tmp_path,
        allowed_tools=["refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
        ),
        approval_callback=callback,
    )

    @harness.govern
    def refund_payment(account_id: str, amount_inr: float) -> dict:
        return {"refunded": amount_inr}

    with pytest.raises(GovernanceDenied) as err:
        refund_payment("a", 9000)
    assert err.value.kind is DenialReason.APPROVAL_REJECTED
    request = seen[0]
    assert isinstance(request, ApprovalRequest)
    assert request.tool == "refund_payment"
    assert request.arguments == {"account_id": "a", "amount_inr": 9000.0}
    assert str(request).startswith("refund_payment {")  # old text shape


def test_check_dry_run_and_requires_approval(tmp_path):
    calls = []
    harness = _harness(
        tmp_path,
        allowed_tools=["get_balance", "refund_payment"],
        budget=BudgetTracker(max_cost_usd=0.01),
        estimated_cost_usd=0.05,
        approval_callback=lambda request: True,
    )

    @harness.govern
    def get_balance(account_id: str) -> dict:
        calls.append(1)
        return {}

    @harness.govern(requires_approval=True)
    def refund_payment(account_id: str, amount_inr: float) -> dict:
        calls.append(1)
        return {}

    denied = harness.check("delete_everything", {})
    assert not denied.allowed
    assert denied.reason_code is DenialReason.NOT_ALLOWLISTED
    budget = harness.check("get_balance", {"account_id": "a"})
    assert budget.reason_code is DenialReason.BUDGET_EXCEEDED
    approval = harness.check(
        "refund_payment", {"account_id": "a", "amount_inr": 1}
    )
    # Budget check precedes approval; use a funded harness for approval.
    assert approval.reason_code is DenialReason.BUDGET_EXCEEDED
    funded = _harness(
        tmp_path, allowed_tools=["refund2"],
        approval_callback=lambda request: False,
    )

    @funded.govern(requires_approval=True)
    def refund2(account_id: str, amount_inr: float) -> dict:
        calls.append(1)
        return {}

    decision = funded.check("refund2", {"account_id": "a", "amount_inr": 1})
    assert decision.requires_approval and not decision.allowed
    assert decision.reason_code is DenialReason.APPROVAL_REQUIRED
    with pytest.raises(GovernanceDenied) as err:
        refund2("a", 1)
    assert err.value.kind is DenialReason.APPROVAL_REJECTED
    assert calls == []  # check() and denial never executed


def test_sync_governed_inside_running_loop(tmp_path):
    harness = _harness(tmp_path, allowed_tools=["get_balance"])

    @harness.govern
    def get_balance(account_id: str) -> dict:
        return {"account_id": account_id}

    async def main():
        return get_balance("a")  # sync wrapper inside a running loop

    assert asyncio.run(main()) == {"account_id": "a"}


def test_trace_default_on_and_opt_out(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    harness = Harness(allowed_tools=["get_balance"])
    assert harness.tracer is not None
    assert Harness(allowed_tools=[], trace=False).tracer is None


def test_nan_budget_rejected():
    with pytest.raises(ValueError):
        BudgetTracker(max_cost_usd=math.nan)
    budget = BudgetTracker(max_cost_usd=1.0)
    with pytest.raises(ValueError):
        budget.reserve(estimated_cost_usd=math.nan)
    with pytest.raises(ValueError):
        budget.reserve(estimated_cost_usd=math.inf)
    with pytest.raises(ValueError):
        ApprovalRule("refund_payment", "amount_inr", gt=math.nan)


class _Addr(BaseModel):
    city: str
    pin: int


def test_literal_default_not_skipped_and_nested_model_preserved():
    def pick(mode: Literal["a", "b"] = "a") -> str:
        return mode

    def ship(addr: _Addr) -> str:
        return type(addr).__name__

    registry = ToolRegistry()
    registry.register(pick)
    registry.register(ship)
    runner = ToolRunner(registry=registry, allowed_tools=ALLOW_ALL_TOOLS)
    assert asyncio.run(runner.execute("pick", {"mode": "b"})).output == "b"
    bad = asyncio.run(runner.execute("pick", {"mode": "zzz"}))
    assert not bad.success
    assert bad.reason_code is DenialReason.VALIDATION_ERROR
    unknown = asyncio.run(runner.execute("pick", {"nope": 1}))
    assert not unknown.success  # extra args no longer pass through
    nested = asyncio.run(
        runner.execute("ship", {"addr": {"city": "BLR", "pin": 560001}})
    )
    assert nested.output == "_Addr"


def test_runner_denial_reason_codes():
    registry = ToolRegistry()
    registry.register(lambda x: x, name="echo")
    runner = ToolRunner(registry=registry, allowed_tools=[])
    result = asyncio.run(runner.execute("echo", {"x": 1}))
    assert result.reason_code is DenialReason.NOT_ALLOWLISTED
    # Allowlist first (matches Harness.check): unregistered +
    # non-allowlisted is NOT_ALLOWLISTED, not TOOL_NOT_FOUND.
    missing = asyncio.run(runner.execute("nope", {}))
    assert missing.reason_code is DenialReason.NOT_ALLOWLISTED
    runner_all = ToolRunner(
        registry=registry, allowed_tools=ALLOW_ALL_TOOLS
    )
    missing_all = asyncio.run(runner_all.execute("nope", {}))
    assert missing_all.reason_code is DenialReason.TOOL_NOT_FOUND
