"""MCP governance, approval routing, and error-as-value adapter behavior."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from airframe import (
    ApprovalRule,
    BudgetTracker,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
    StallDetector,
)
from airframe.integrations.mcp import govern_mcp_session
from airframe.telemetry import AirframeTracer, load_trace

# --------------------------------------------------------------------------
# Section: harness_mcp_approval
# --------------------------------------------------------------------------

def test_approval_gate_precision():
    gate = HumanApprovalGate()
    assert not gate.requires_approval("get_balance", {"date_format": "ISO"})
    assert not gate.requires_approval("format_report", {})
    assert gate.requires_approval("deleteCustomerRecord", {})
    assert gate.requires_approval("drop-table", {})
    assert gate.requires_approval("wire_transfer", {})
    assert gate.requires_approval("format_disk", {})


def test_argument_aware_rule():
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
    )
    assert not gate.requires_approval("refund_payment", {"amount_inr": 100})
    assert gate.requires_approval("refund_payment", {"amount_inr": 99999})


def test_harness_decorator_denies_before_execution():
    calls = []
    harness = Harness(
        allowed_tools=["get_balance", "refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
        ),
        approval_callback=lambda _a: False,
        budget=BudgetTracker(max_cost_usd=1.0),
        estimated_cost_usd=0.1,
    )

    @harness.govern
    def get_balance(account_id: str) -> dict:
        """Balance."""
        calls.append("get_balance")
        return {"balance_inr": 12500}

    @harness.govern
    def refund_payment(account_id: str, amount_inr: float) -> dict:
        """Refund."""
        calls.append("refund_payment")
        return {"refunded": amount_inr}

    assert get_balance("a")["balance_inr"] == 12500
    assert refund_payment("a", 100)["refunded"] == 100
    with pytest.raises(GovernanceDenied):
        refund_payment("a", 99999)
    assert calls == ["get_balance", "refund_payment"]


def test_mcp_denied_calls_never_reach_server():
    class MockSession:
        def __init__(self):
            self.executed = []

        async def call_tool(self, name, arguments):
            self.executed.append(name)
            return {"ok": True}

    server = MockSession()
    session = govern_mcp_session(
        server,
        allowed_tools=["get_balance"],
        approval_callback=lambda _a: False,
    )
    ok = asyncio.run(session.call_tool("get_balance", {"account_id": "a"}))
    denied = asyncio.run(session.call_tool("delete_customer_record", {"id": "c"}))
    assert ok == {"ok": True}
    # CallToolResult when mcp SDK installed, dict otherwise.
    assert (denied["isError"] if isinstance(denied, dict) else getattr(denied, "is_error", getattr(denied, "isError", False)))
    assert server.executed == ["get_balance"]


def test_string_encoded_number_cannot_bypass_approval_rule():
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
        ),
        approval_callback=lambda _a: False,
    )

    @harness.govern
    def refund_payment(account_id: str, amount_inr: float) -> dict:
        """Refund."""
        return {"refunded": amount_inr}

    with pytest.raises(GovernanceDenied):
        refund_payment("a", "99999")  # type: ignore[arg-type]


def test_mcp_unknown_names_do_not_grow_registry():
    class MockSession:
        async def call_tool(self, name, arguments):
            return {"ok": True}

    session = govern_mcp_session(
        MockSession(), allowed_tools=["get_balance"],
        approval_callback=lambda _a: False,
    )
    for i in range(50):
        result = asyncio.run(session.call_tool(f"unknown_{i}", {}))
        assert (result["isError"] if isinstance(result, dict) else getattr(result, "is_error", getattr(result, "isError", False)))
    assert len(session._harness.registry._tools) == 0


# --------------------------------------------------------------------------
# Section: issue83_error_as_value
# --------------------------------------------------------------------------

def _spans(tracer: AirframeTracer) -> list[Any]:
    tracer.flush()
    return load_trace(tracer.trace_file)


class _Session:
    """MCP session returning queued results, counting executions."""

    def __init__(self, results: list[Any]) -> None:
        self._results = list(results)
        self.calls = 0

    async def call_tool(self, name: str, arguments: dict) -> Any:
        self.calls += 1
        return self._results.pop(0)


async def test_mcp_iserror_dict_is_executed_failure_result_unchanged(
    tmp_path: Path,
) -> None:
    error_result = {
        "isError": True,
        "content": [{"type": "text", "text": "declined card-4242"}],
    }
    session = _Session([error_result])
    tracer = AirframeTracer(trace_dir=tmp_path / "traces")
    budget = BudgetTracker(max_cost_usd=1.0)
    harness = Harness(
        allowed_tools=["charge"], trace=tracer,
        budget=budget, estimated_cost_usd=0.25,
    )
    governed = govern_mcp_session(session, harness=harness)

    result = await governed.call_tool("charge", {"amount": 5})

    # Caller sees the server's result unchanged — same object.
    assert result is error_result
    # Estimate booked, not refunded: an error value carries no
    # NoSideEffect attestation, outcome is unknown.
    assert budget.total_cost_usd == pytest.approx(0.25)
    (span,) = _spans(tracer)
    assert span.status == "ERROR"
    assert span.attributes["decision"] == "ERROR"
    assert span.attributes["reason_code"] == "execution_error"
    # Result content never lands in the audit span.
    assert "4242" not in json.dumps(span.attributes)


@pytest.mark.parametrize("error_result", [
    SimpleNamespace(isError=True, content=[]),
    SimpleNamespace(is_error=True, content=[]),
    {"is_error": True, "content": []},
])
async def test_mcp_iserror_object_shapes(error_result: Any) -> None:
    session = _Session([error_result])
    governed = govern_mcp_session(session, harness=Harness(
        allowed_tools=["charge"], trace=False,
        stall_detector=StallDetector(stall_threshold=1),
    ))
    # Returns unchanged even though the failure trips the breaker.
    assert await governed.call_tool("charge", {}) is error_result
    # Breaker counted it: next call denies before execution.
    denied = await governed.call_tool("charge", {})
    text = (
        denied["content"][0]["text"] if isinstance(denied, dict)
        else denied.content[0].text
    )
    assert "[stall_detected]" in text
    assert session.calls == 1


async def test_mcp_iserror_counts_toward_breaker_and_trips(
    tmp_path: Path,
) -> None:
    err = {"isError": True, "content": [{"type": "text", "text": "x"}]}
    session = _Session([err, err, err])
    governed = govern_mcp_session(session, harness=Harness(
        allowed_tools=["charge"], trace=False,
        stall_detector=StallDetector(stall_threshold=2),
    ))
    assert await governed.call_tool("charge", {"amount": 5}) is err
    # Second failure trips the breaker; result still unchanged.
    assert await governed.call_tool("charge", {"amount": 5}) is err
    denied = await governed.call_tool("charge", {"amount": 5})
    text = (
        denied["content"][0]["text"] if isinstance(denied, dict)
        else denied.content[0].text
    )
    assert text.startswith("DENIED")
    assert "[stall_detected]" in text
    assert session.calls == 2  # third never reached the server


@pytest.mark.parametrize("ok_result", [
    {"isError": False, "content": [{"type": "text", "text": "done"}]},
    {"content": [{"type": "text", "text": "done"}]},
    {"isError": "false", "content": []},
    {"is_error": False, "content": []},
    {"ok": True},
])
async def test_mcp_benign_results_still_succeed(
    tmp_path: Path, ok_result: Any,
) -> None:
    session = _Session([ok_result])
    tracer = AirframeTracer(trace_dir=tmp_path / "traces")
    governed = govern_mcp_session(
        session, allowed_tools=["charge"], trace=tracer,
    )
    assert await governed.call_tool("charge", {}) is ok_result
    (span,) = _spans(tracer)
    assert span.status == "OK"
    assert span.attributes["decision"] == "ALLOW"


async def test_mcp_success_resets_breaker_streak() -> None:
    err = {"isError": True, "content": []}
    ok = {"isError": False, "content": []}
    session = _Session([err, ok, err, ok])
    governed = govern_mcp_session(session, harness=Harness(
        allowed_tools=["charge"], trace=False,
        stall_detector=StallDetector(stall_threshold=2),
    ))
    for expected in (err, ok, err, ok):
        assert await governed.call_tool("charge", {}) is expected
    assert session.calls == 4  # breaker never tripped


async def test_mcp_raising_session_still_executed_denial_text() -> None:
    class Raising:
        async def call_tool(self, name: str, arguments: dict) -> Any:
            raise TimeoutError("charged then timeout")

    governed = govern_mcp_session(
        Raising(), allowed_tools=["charge"], trace=False,
    )
    result = await governed.call_tool("charge", {"amount": 5})
    if isinstance(result, dict):
        is_error, text = result["isError"], result["content"][0]["text"]
    else:
        is_error, text = getattr(result, "is_error", getattr(result, "isError", None)), result.content[0].text
    assert is_error is True
    assert text.startswith("EXECUTED")
    assert "[execution_error]" in text


async def test_mcp_pre_execution_denial_unchanged() -> None:
    session = _Session([{"ok": True}])
    governed = govern_mcp_session(
        session, allowed_tools=["get_balance"], trace=False,
    )
    result = await governed.call_tool("charge", {})
    text = (
        result["content"][0]["text"] if isinstance(result, dict)
        else result.content[0].text
    )
    assert text.startswith("DENIED")
    assert session.calls == 0


# --- OpenAI Agents: SDK default error string ---------------------------

def test_openai_default_error_string_is_executed_failure(
    tmp_path: Path,
) -> None:
    pytest.importorskip("agents")
    from agents import function_tool
    from agents.tool_context import ToolContext

    from airframe.integrations.openai_agents import govern_tools

    @function_tool
    def boom(x: int) -> str:
        """Boom."""
        raise ValueError("kaboom")

    # Marker-capable SDKs (>=0.23) distinguish a legitimate return
    # of the exact default text; older SDKs set no marker and use
    # a longer default string, so there the benign case is a
    # near-miss string instead.
    from agents import tool as sdk_tool

    marker_capable = hasattr(
        sdk_tool, "_DEFAULT_FAILURE_HANDLED_ATTR"
    ) or hasattr(sdk_tool, "_consume_function_tool_default_failure")
    echo_text = (
        "An error occurred while running the tool."
        if marker_capable
        else "An error occurred while running the tool. (simulated)"
    )

    @function_tool
    def echo(x: int) -> str:
        """Echo the SDK's default error text legitimately."""
        return echo_text

    tracer = AirframeTracer(trace_dir=tmp_path / "traces")
    harness = Harness(
        allowed_tools=["boom", "echo"], trace=tracer,
        stall_detector=StallDetector(stall_threshold=2),
    )
    tools = {t.name: t for t in govern_tools([boom, echo], harness=harness)}

    def invoke(tool: Any) -> Any:
        ctx = ToolContext(
            context=None, tool_name=tool.name,
            tool_call_id="1", tool_arguments="{}",
        )
        return asyncio.run(tool.on_invoke_tool(ctx, '{"x": 1}'))

    # Agent-visible result unchanged in both directions. The
    # SDK's default error text varies by version (older SDKs
    # append "Please try again. Error: ..."), so assert the
    # shared prefix, not the exact string.
    boom_result = invoke(tools["boom"])
    assert isinstance(boom_result, str)
    assert boom_result.startswith(
        "An error occurred while running the tool.")
    assert invoke(tools["echo"]) == echo_text
    # ...but governance records failure vs success correctly.
    spans = {s.attributes["tool"]: s for s in _spans(tracer)}
    assert spans["boom"].status == "ERROR"
    assert spans["boom"].attributes["decision"] == "ERROR"
    assert spans["boom"].attributes["reason_code"] == "execution_error"
    assert spans["echo"].status == "OK"
    assert spans["echo"].attributes["decision"] == "ALLOW"


def test_openai_old_sdk_default_texts_detected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-marker SDKs: known default strings are failures,
    near-miss benign text is not."""
    from airframe.integrations import openai_agents

    monkeypatch.setattr(
        openai_agents, "_sdk_sets_failure_marker", lambda: False
    )
    ctx = SimpleNamespace()
    for text in (
        "An error occurred while running the tool.",
        "An error occurred while running the tool. Please try again.",
        "An error occurred while running the tool. "
        "Please try again. Error: kaboom",
    ):
        assert openai_agents._is_sdk_default_failure(ctx, text)
    for text in (
        "An error occurred while running the tool. (simulated)",
        "all good",
        "",
    ):
        assert not openai_agents._is_sdk_default_failure(ctx, text)
    assert not openai_agents._is_sdk_default_failure(ctx, {"ok": True})


# --- LangGraph / CrewAI: raw callable raises, no error-as-value --------

def test_langgraph_raising_tool_is_executed_failure(
    tmp_path: Path,
) -> None:
    pytest.importorskip("langchain_core")
    from langchain_core.tools import tool

    from airframe.integrations.langgraph import govern_tools

    @tool
    def charge(amount: float) -> dict:
        """Charge."""
        raise TimeoutError("charged then timeout")

    tracer = AirframeTracer(trace_dir=tmp_path / "traces")
    harness = Harness(allowed_tools=["charge"], trace=tracer)
    (governed,) = govern_tools([charge], harness=harness)
    result = governed.invoke({"amount": 5})
    assert str(result).startswith("EXECUTED")
    (span,) = _spans(tracer)
    assert span.status == "ERROR"
    assert span.attributes["decision"] == "ERROR"


def test_crewai_raising_tool_is_executed_failure(
    tmp_path: Path,
) -> None:
    pytest.importorskip("crewai")
    from crewai.tools import BaseTool
    from pydantic import BaseModel

    from airframe.integrations.crewai import govern_tools

    class ChargeInput(BaseModel):
        amount: float

    class Charge(BaseTool):
        name: str = "charge"
        description: str = "Charge"
        args_schema: type[BaseModel] = ChargeInput

        def _run(self, amount: float) -> dict:
            raise TimeoutError("charged then timeout")

    tracer = AirframeTracer(trace_dir=tmp_path / "traces")
    harness = Harness(allowed_tools=["charge"], trace=tracer)
    (governed,) = govern_tools([Charge()], harness=harness)
    result = governed.run(amount=5)
    assert str(result).startswith("EXECUTED")
    (span,) = _spans(tracer)
    assert span.status == "ERROR"
    assert span.attributes["decision"] == "ERROR"


# ---------------------------------------------------------------------------
# Issue #44: Real MCP stdio server example (payments & refunds end-to-end)
# ---------------------------------------------------------------------------


def test_issue44_real_mcp_stdio_payments_example(tmp_path: Path) -> None:
    """Exercise examples/mcp_real_server.py against a real MCP subprocess."""
    import asyncio
    import importlib.util
    import json
    import os
    import stat

    pytest.importorskip("mcp")

    example_path = Path(__file__).resolve().parents[2] / "examples" / "mcp_real_server.py"
    spec = importlib.util.spec_from_file_location("mcp_real_server", example_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    trace_dir = tmp_path / "traces"
    outcome = asyncio.run(mod.run_demo(trace_dir=trace_dir))
    results = outcome["results"]

    assert results["allow_balance"]["is_error"] is False
    assert results["allow_small_refund"]["is_error"] is False
    assert results["allow_balance_2"]["is_error"] is False

    assert results["deny_large_refund"]["is_error"] is True
    assert "approval_rejected" in results["deny_large_refund"]["text"]
    assert results["deny_unallowlisted"]["is_error"] is True
    assert "not_allowlisted" in results["deny_unallowlisted"]["text"]
    assert results["deny_over_budget"]["is_error"] is True
    assert "budget" in results["deny_over_budget"]["text"].lower()

    executed = outcome["server_executed"]
    assert [c["tool"] for c in executed] == [
        "get_balance",
        "refund_payment",
        "get_balance",
    ]
    assert executed[1]["arguments"]["amount_inr"] == 450.0

    # Verify audit JSONL trace was written cleanly with no secret/arg value leaks.
    trace_files = list(trace_dir.glob("*.jsonl"))
    assert len(trace_files) == 1
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(trace_files[0]).st_mode) == 0o600
    raw = trace_files[0].read_text(encoding="utf-8")
    spans = [json.loads(line) for line in raw.splitlines() if line.strip()]
    assert len(spans) == 6
    decisions = [s["attributes"]["decision"] for s in spans]
    assert decisions == ["ALLOW", "ALLOW", "DENY", "DENY", "ALLOW", "DENY"]
    for leaked in ("acct_42", "acct_99", "cust_7", "damaged item", "unverified claim"):
        assert leaked not in raw
