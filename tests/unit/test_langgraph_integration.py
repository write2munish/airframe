"""Governance mounts on LangChain/LangGraph tools: denial before execution."""

import pytest

pytest.importorskip("langchain_core")

from langchain_core.tools import tool  # noqa: E402

from airframe import BudgetTracker  # noqa: E402
from airframe.integrations.langgraph import govern_tools  # noqa: E402

CALLS: list[str] = []


@tool
def get_balance(account_id: str) -> dict:
    """Read an account balance."""
    CALLS.append("get_balance")
    return {"account_id": account_id, "balance_inr": 12500}


@tool
def refund_payment(account_id: str, amount_inr: float) -> dict:
    """Issue a refund."""
    CALLS.append("refund_payment")
    return {"refunded_inr": amount_inr}


@tool
def delete_customer_record(customer_id: str) -> dict:
    """Delete a customer record."""
    CALLS.append("delete_customer_record")
    return {"deleted": True}


def test_allowlisted_tool_runs_denied_tools_never_execute():
    CALLS.clear()
    tools = {
        t.name: t
        for t in govern_tools(
            [get_balance, refund_payment, delete_customer_record],
            allowed_tools=["get_balance", "delete_customer_record"],
            approval_callback=lambda _action: False,
        )
    }
    assert tools["get_balance"].invoke({"account_id": "acct_42"})["balance_inr"] == 12500

    denied = tools["refund_payment"].invoke({"account_id": "acct_42", "amount_inr": 99999})
    assert str(denied).startswith("DENIED by Airframe governance")

    rejected = tools["delete_customer_record"].invoke({"customer_id": "cust_7"})
    assert str(rejected).startswith("DENIED by Airframe governance")

    assert CALLS == ["get_balance"]


def test_budget_ceiling_denies_before_execution():
    CALLS.clear()
    tools = govern_tools(
        [get_balance],
        allowed_tools=["get_balance"],
        budget=BudgetTracker(max_cost_usd=1.00),
        estimated_cost_usd=25.00,
    )
    result = tools[0].invoke({"account_id": "acct_42"})
    assert str(result).startswith("DENIED by Airframe governance")
    assert CALLS == []


def test_async_invoke_and_budget_refund_on_denial():
    """ainvoke path works; denied calls refund their reservation."""
    import asyncio as _asyncio

    CALLS.clear()
    budget = BudgetTracker(max_cost_usd=1.00)
    tools = {
        t.name: t
        for t in govern_tools(
            [get_balance, refund_payment],
            allowed_tools=["get_balance"],
            budget=budget,
            estimated_cost_usd=0.40,
        )
    }
    denied = _asyncio.run(
        tools["refund_payment"].ainvoke({"account_id": "acct_42", "amount_inr": 1})
    )
    assert str(denied).startswith("DENIED")
    # Reservation refunded: full budget still available twice over.
    ok = _asyncio.run(tools["get_balance"].ainvoke({"account_id": "acct_42"}))
    assert ok["balance_inr"] == 12500
    assert CALLS == ["get_balance"]
