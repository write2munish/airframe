"""Govern CrewAI tools with Airframe. No API key needed: tools are
invoked directly, exactly as a CrewAI agent would call them."""

from crewai.tools import BaseTool
from pydantic import BaseModel, Field

from airframe import ApprovalRule, BudgetTracker, HumanApprovalGate
from airframe.integrations.crewai import govern_tools


class BalanceInput(BaseModel):
    account_id: str = Field(...)


class GetBalance(BaseTool):
    name: str = "get_balance"
    description: str = "Get account balance"
    args_schema: type[BaseModel] = BalanceInput

    def _run(self, account_id: str) -> dict:
        return {"account_id": account_id, "balance_inr": 12500}


class RefundInput(BaseModel):
    account_id: str = Field(...)
    amount_inr: float = Field(...)


class RefundPayment(BaseTool):
    name: str = "refund_payment"
    description: str = "Refund a payment"
    args_schema: type[BaseModel] = RefundInput

    def _run(self, account_id: str, amount_inr: float) -> dict:
        return {"refunded_inr": amount_inr}


def main() -> None:
    tools = {
        t.name: t
        for t in govern_tools(
            [GetBalance(), RefundPayment()],
            allowed_tools=["get_balance", "refund_payment"],
            approval_gate=HumanApprovalGate(
                rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
            ),
            approval_callback=lambda action: False,
            budget=BudgetTracker(max_cost_usd=1.00),
            estimated_cost_usd=0.40,
        )
    }
    print("ALLOW ", tools["get_balance"].run(account_id="acct_42"))
    print("DENY  ", tools["refund_payment"].run(
        account_id="acct_42", amount_inr=99999))
    print("ALLOW ", tools["get_balance"].run(account_id="acct_42"))
    print("DENY  ", tools["get_balance"].run(account_id="acct_42"))


if __name__ == "__main__":
    main()
