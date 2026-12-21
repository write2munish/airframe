"""CrewAI adapter: denials happen before execution."""

import pytest

pytest.importorskip("crewai")

from crewai.tools import BaseTool  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from airframe import ApprovalRule, BudgetTracker, HumanApprovalGate  # noqa: E402
from airframe.integrations.crewai import govern_tools  # noqa: E402

CALLS: list[str] = []


class BalanceInput(BaseModel):
    account_id: str = Field(...)


class GetBalance(BaseTool):
    name: str = "get_balance"
    description: str = "Get balance"
    args_schema: type[BaseModel] = BalanceInput

    def _run(self, account_id: str) -> dict:
        CALLS.append("get_balance")
        return {"balance_inr": 12500}


class RefundInput(BaseModel):
    account_id: str = Field(...)
    amount_inr: float = Field(...)


class RefundPayment(BaseTool):
    name: str = "refund_payment"
    description: str = "Refund"
    args_schema: type[BaseModel] = RefundInput

    def _run(self, account_id: str, amount_inr: float) -> dict:
        CALLS.append("refund_payment")
        return {"refunded": amount_inr}


def _tools(**kwargs):
    return {t.name: t for t in govern_tools(
        [GetBalance(), RefundPayment()], **kwargs)}


def test_allowlisted_executes_and_approval_denial_never_executes():
    CALLS.clear()
    tools = _tools(
        allowed_tools=["get_balance", "refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]),
        approval_callback=lambda _a: False,
    )
    assert tools["get_balance"].run(account_id="a") == {"balance_inr": 12500}
    denied = tools["refund_payment"].run(account_id="a", amount_inr=99999)
    assert str(denied).startswith("DENIED by Airframe governance")
    assert CALLS == ["get_balance"]


def test_allowlist_and_budget_denials():
    CALLS.clear()
    tools = _tools(allowed_tools=["get_balance"],
                   approval_callback=lambda _a: False)
    denied = tools["refund_payment"].run(account_id="a", amount_inr=10)
    assert str(denied).startswith("DENIED by Airframe governance")
    assert CALLS == []

    tools = _tools(allowed_tools=["get_balance"],
                   approval_callback=lambda _a: False,
                   budget=BudgetTracker(max_cost_usd=0.10),
                   estimated_cost_usd=0.50)
    denied = tools["get_balance"].run(account_id="a")
    assert "budget" in str(denied).lower()
    assert CALLS == []
