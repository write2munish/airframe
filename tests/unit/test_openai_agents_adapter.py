"""OpenAI Agents SDK adapter: denials happen before execution."""

import asyncio
import json

import pytest

pytest.importorskip("agents")

from agents import function_tool  # noqa: E402
from agents.tool_context import ToolContext  # noqa: E402

from airframe import ApprovalRule, BudgetTracker, HumanApprovalGate  # noqa: E402
from airframe.integrations.openai_agents import govern_tools  # noqa: E402

CALLS: list[str] = []


@function_tool
def get_balance(account_id: str) -> dict:
    """Get balance."""
    CALLS.append("get_balance")
    return {"balance_inr": 12500}


@function_tool
def refund_payment(account_id: str, amount_inr: float) -> dict:
    """Refund."""
    CALLS.append("refund_payment")
    return {"refunded": amount_inr}


def _invoke(tool, args):
    ctx = ToolContext(context=None, tool_name=tool.name,
                      tool_call_id="1", tool_arguments="{}")
    return asyncio.run(tool.on_invoke_tool(ctx, json.dumps(args)))


def _tools(**kwargs):
    return {t.name: t for t in govern_tools(
        [get_balance, refund_payment], **kwargs)}


def test_allowlisted_executes_and_denials_never_execute():
    CALLS.clear()
    tools = _tools(
        allowed_tools=["get_balance", "refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]),
        approval_callback=lambda _a: False,
    )
    assert _invoke(tools["get_balance"], {"account_id": "a"}) == {
        "balance_inr": 12500}
    denied = _invoke(tools["refund_payment"],
                     {"account_id": "a", "amount_inr": 99999})
    assert str(denied).startswith("DENIED by Airframe governance")
    # String-encoded amount cannot bypass the threshold either.
    denied_str = _invoke(tools["refund_payment"],
                         {"account_id": "a", "amount_inr": "99999"})
    assert str(denied_str).startswith("DENIED by Airframe governance")
    assert CALLS == ["get_balance"]


def test_allowlist_and_budget_denials():
    CALLS.clear()
    tools = _tools(allowed_tools=["get_balance"],
                   approval_callback=lambda _a: False)
    denied = _invoke(tools["refund_payment"],
                     {"account_id": "a", "amount_inr": 10})
    assert str(denied).startswith("DENIED by Airframe governance")
    assert CALLS == []

    tools = _tools(allowed_tools=["get_balance"],
                   approval_callback=lambda _a: False,
                   budget=BudgetTracker(max_cost_usd=0.10),
                   estimated_cost_usd=0.50)
    denied = _invoke(tools["get_balance"], {"account_id": "a"})
    assert "budget" in str(denied).lower()
    assert CALLS == []
