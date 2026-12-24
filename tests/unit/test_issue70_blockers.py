"""Issue #70 release blockers: regressions from rounds 2-3 fixes."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import warnings
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from airframe import (
    ALLOW_ALL_TOOLS,
    ApprovalDecision,
    ApprovalRule,
    BudgetReservation,
    BudgetTracker,
    Delegation,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
    StallDetectedError,
    StallDetector,
)
from airframe.governance.errors import redact_argument_values, safe_json_dumps
from airframe.integrations.mcp import govern_mcp_session
from airframe.telemetry import AirframeTracer


class _Payment(BaseModel):
    amount: float


# --- 56 list of models hides amounts after the first ---------------------

def test_list_of_models_all_amounts_seen() -> None:
    payments = [_Payment(amount=1), _Payment(amount=2),
                _Payment(amount=99_999)]
    rule = ApprovalRule("pay", "amount", gt=5000)
    assert rule.matches("pay", {"payments": payments})
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=10_000,
    )
    assert gate.requires_approval("pay", {"payments": payments})
    with pytest.raises(Exception) as excinfo:
        HumanApprovalGate().request_approval(
            "pay",
            lambda _r: ApprovalDecision(
                approver="m", delegation=Delegation(max_amount=100)),
            tool_name="pay", arguments={"payments": payments},
        )
    assert getattr(excinfo.value, "reason_code", None) is not None


# --- 58 excluded-token veto ----------------------------------------------

def test_unit_and_at_risk_amount_names_bind() -> None:
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=10_000,
    )
    for name in ("unit_price", "unit_amount", "price_per_unit",
                 "cost_per_unit", "amount_at_risk", "amount_per_unit"):
        assert gate.requires_approval("charge", {name: 99_999}), name
    # Metadata suffixes still do not bind.
    for name in ("price_id", "price_unit", "amount_type", "total_count"):
        assert not gate.requires_approval(
            "charge", {name: "x"}), name


# --- 60 spaced tool names --------------------------------------------------

def test_spaced_tool_names_match_rules_and_sensitive() -> None:
    gate = HumanApprovalGate(
        rules=[ApprovalRule("Refund Payment", "amount", gt=5000)]
    )
    assert gate.requires_approval("Refund Payment", {"amount": 99_999})
    assert not gate.requires_approval("Refund Payment", {"amount": 10})
    assert HumanApprovalGate().requires_approval(
        "Records Delete", {})

    harness = Harness(
        allowed_tools=["Refund Payment"], trace=False,
        approval_gate=gate, approval_callback=lambda _r: False,
    )
    calls: list[float] = []

    def refund(amount: float) -> str:
        calls.append(amount)
        return "ok"

    governed = harness.wrap(refund, name="Refund Payment")
    assert governed(10) == "ok"
    with pytest.raises(GovernanceDenied):
        governed(99_999)
    assert calls == [10]


# --- 57 cancellation vs worker thread / budget ----------------------------

async def test_cancel_sync_tool_holds_budget_until_worker_done() -> None:
    budget = BudgetTracker(max_cost_usd=1.0)
    harness = Harness(
        allowed_tools=["wire"], trace=False, budget=budget,
        estimated_cost_usd=0.6,
    )
    started = threading.Event()
    wires: list[int] = []
    daemon_flags: list[bool] = []

    @harness.govern
    def wire() -> str:
        daemon_flags.append(threading.current_thread().daemon)
        started.set()
        time.sleep(0.35)
        wires.append(1)
        return "sent"

    task = asyncio.create_task(harness.call("wire", {}))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Hold still reserved while worker runs: a second wire cannot
    # reserve against the same budget (double-spend shape).
    assert budget.reserved_cost_usd == pytest.approx(0.6)
    with pytest.raises(GovernanceDenied):
        await harness.call("wire", {})
    await asyncio.sleep(0.5)
    assert wires == [1]
    assert daemon_flags == [True]
    assert budget.total_cost_usd == pytest.approx(0.6)
    assert budget.reserved_cost_usd == 0.0


async def test_cancel_async_tool_books_estimated_spend() -> None:
    budget = BudgetTracker(max_cost_usd=1.0)
    harness = Harness(
        allowed_tools=["slow"], trace=False, budget=budget,
        estimated_cost_usd=0.5,
    )
    started = threading.Event()

    @harness.govern
    async def slow() -> str:
        started.set()
        await asyncio.sleep(60)
        return "done"

    task = asyncio.create_task(harness.call("slow", {}))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert budget.total_cost_usd == pytest.approx(0.5)
    assert budget.reserved_cost_usd == 0.0


# --- 25 hold expiring mid-run ----------------------------------------------

async def test_hold_pinned_during_execution() -> None:
    budget = BudgetTracker(
        max_cost_usd=1.0, reservation_ttl_seconds=0.05)
    harness = Harness(
        allowed_tools=["pay"], trace=False, budget=budget,
        estimated_cost_usd=0.6,
    )
    started = threading.Event()

    @harness.govern
    def pay() -> str:
        started.set()
        time.sleep(0.25)
        return "ok"

    task = asyncio.create_task(harness.call("pay", {}))
    await asyncio.to_thread(started.wait, 5)
    await asyncio.sleep(0.1)  # past TTL, still executing
    with pytest.raises(GovernanceDenied):
        await harness.call("pay", {})
    assert await task == "ok"
    assert budget.total_cost_usd == pytest.approx(0.6)


# --- 61/64 stall breaker opens, audit decision -----------------------------

def test_stall_breaker_denies_before_execution(tmp_path: Path) -> None:
    tracer = AirframeTracer(trace_dir=tmp_path)
    harness = Harness(
        allowed_tools=["flaky"], trace=tracer,
        stall_detector=StallDetector(stall_threshold=2),
    )
    calls: list[int] = []

    @harness.govern
    def flaky() -> str:
        calls.append(1)
        raise RuntimeError("boom")

    with pytest.raises(GovernanceDenied):
        flaky()
    with pytest.raises(StallDetectedError) as second:
        flaky()
    assert second.value.executed
    with pytest.raises(Exception, match="circuit open"):
        flaky()
    assert calls == [1, 1]  # third call never executed
    decisions = [
        s.attributes.get("decision") for s in tracer.get_spans()
    ]
    assert decisions == ["ERROR", "ERROR", "DENY"]
    harness.runner.stall_detector.reset()  # type: ignore[union-attr]
    with pytest.raises(GovernanceDenied):
        flaky()
    assert calls == [1, 1, 1]


# --- 63 huge int + tool error ----------------------------------------------

def test_huge_int_tool_error_not_raw_value_error() -> None:
    harness = Harness(allowed_tools=["pay"], trace=False)

    @harness.govern
    def pay(amount: int) -> str:
        raise RuntimeError("boom")

    with pytest.raises(GovernanceDenied) as excinfo:
        pay(amount=10**5000)
    assert excinfo.value.executed
    assert redact_argument_values(
        "boom", {"amount": 10**5000}) == "boom"


# --- 65 finalizer vs atexit -------------------------------------------------

def test_tracer_finalizer_not_at_exit(tmp_path: Path) -> None:
    tracer = AirframeTracer(trace_dir=tmp_path)
    tracer.ensure_writable()
    assert tracer._finalizer is not None
    assert tracer._finalizer.atexit is False
    tracer.close()


# --- 66 JSON forwarding fidelity ---------------------------------------------

def test_safe_json_deep_and_bytes() -> None:
    deep: Any = {"leaf": 1}
    for _ in range(20):
        deep = {"x": deep}
    assert json.loads(safe_json_dumps({"deep": deep}))["deep"] == deep
    assert json.loads(safe_json_dumps({"b": b"ab"})) == {"b": "ab"}


# --- 62 redaction cost / lazy ApprovalRequest --------------------------------

def test_redaction_large_error_fast() -> None:
    args = {f"arg{i}": f"value-{i}-secret" for i in range(2000)}
    text = "error " + ("x" * 200_000) + " value-7-secret"
    start = time.perf_counter()
    out = redact_argument_values(text, args)
    assert time.perf_counter() - start < 2.0
    assert "value-7-secret" not in out


def test_no_approval_request_built_without_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import airframe.tools.runner as runner_mod

    def boom(*a: Any, **k: Any) -> None:
        raise AssertionError("ApprovalRequest built unnecessarily")

    monkeypatch.setattr(runner_mod, "ApprovalRequest", boom)
    harness = Harness(allowed_tools=["pay"], trace=False)

    @harness.govern
    def pay(amount: float) -> str:
        return "ok"

    assert pay(1) == "ok"


# --- Low-Med / Low ------------------------------------------------------------

def test_near_miss_case_and_transposition() -> None:
    for rule_tool in ("Pay", "pya"):
        harness = Harness(
            allowed_tools=ALLOW_ALL_TOOLS, trace=False,
            approval_gate=HumanApprovalGate(
                rules=[ApprovalRule(rule_tool, "amount", gt=1)]),
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")

            @harness.govern
            def pay(amount: float) -> str:
                return "ok"

        assert any("typo" in str(w.message) for w in caught), rule_tool


def test_wrap_twice() -> None:
    harness = Harness(allowed_tools=["pay"], trace=False)

    @harness.govern
    def pay() -> str:
        return "ok"

    assert harness.wrap(pay) is pay
    other = Harness(allowed_tools=["pay"], trace=False)
    with pytest.raises(ValueError, match="another Harness"):
        other.wrap(pay)


def test_budget_reservation_exported_and_wrap_typed() -> None:
    assert BudgetReservation(reservation_id="x").tokens == 0
    assert "Any" not in str(Harness.wrap.__annotations__["return"])


async def test_mcp_allow_all_tools() -> None:
    class Session:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name, "arguments": arguments}

    governed = govern_mcp_session(
        Session(), allowed_tools=ALLOW_ALL_TOOLS, trace=False)
    result = await governed.call_tool("anything", {"amount": 1})
    assert result == {"name": "anything", "arguments": {"amount": 1}}


def test_audit_policy_adapter_semantics() -> None:
    class Session:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {}

    harness = Harness(
        allowed_tools=["x"], trace=False, audit_policy="best_effort")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        govern_mcp_session(Session(), harness=harness)
    assert not [w for w in caught if "audit_policy" in str(w.message)]
    with pytest.raises(ValueError, match="audit_policy"):
        govern_mcp_session(
            Session(), harness=harness,
            audit_policy="bogus",  # type: ignore[arg-type]
        )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        govern_mcp_session(
            Session(), harness=harness, audit_policy="fail_closed")
    assert any("audit_policy" in str(w.message) for w in caught)


def test_redaction_bin_and_last8() -> None:
    args = {"card": "4242424242424242"}
    assert "424242" not in redact_argument_values("bin 424242", args)
    assert "42424242" not in redact_argument_values(
        "last8 42424242", args)


def test_deep_benign_payload_no_forced_approval() -> None:
    deep: dict[str, Any] = {"note": "hello"}
    for _ in range(20):
        deep = {"x": deep}
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=10_000,
    )
    assert not gate.requires_approval("pay", deep)
    deep_amount: dict[str, Any] = {"amount": 99_999}
    for _ in range(20):
        deep_amount = {"x": deep_amount}
    assert gate.requires_approval("pay", deep_amount)


def test_readme_trace_location_and_changelog_breaking() -> None:
    root = Path(__file__).resolve().parents[2]
    assert ".airframe/traces" in (root / "README.md").read_text()
    changelog = (root / "CHANGELOG.md").read_text()
    assert "### Changed" in changelog.split("## [0.4.0]")[0]


async def test_cancel_approval_callback_refunds_not_commits() -> None:
    budget = BudgetTracker(max_cost_usd=1.0)
    started = threading.Event()

    def callback(_request: Any) -> bool:
        started.set()
        time.sleep(0.3)
        return True

    harness = Harness(
        allowed_tools=["pay"], trace=False, budget=budget,
        estimated_cost_usd=0.5, approval_callback=callback,
    )

    @harness.govern(requires_approval=True)
    def pay() -> str:
        return "paid"

    task = asyncio.create_task(harness.call("pay", {}))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert budget.reserved_cost_usd == 0.0
    await asyncio.sleep(0.4)
    assert budget.total_cost_usd == 0.0


def test_openai_adapter_forwards_deep_payload() -> None:
    pytest.importorskip("agents")
    from agents import function_tool
    from agents.tool_context import ToolContext

    from airframe.integrations.openai_agents import govern_tools

    seen: list[dict] = []

    @function_tool(strict_mode=False)
    def echo(payload: dict) -> dict:
        """Echo."""
        seen.append(payload)
        return payload

    deep: Any = {"leaf": 1}
    for _ in range(15):
        deep = {"x": deep}
    tool = govern_tools([echo], allowed_tools=["echo"])[0]
    ctx = ToolContext(
        context=None, tool_name="echo", tool_call_id="1",
        tool_arguments="{}")
    result = asyncio.run(tool.on_invoke_tool(
        ctx, json.dumps({"payload": deep})))
    assert seen == [deep]
    assert result == deep
