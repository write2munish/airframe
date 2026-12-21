"""Govern OpenAI Agents SDK tools with Airframe. No API key needed:
tools are invoked directly, exactly as the SDK runner would call them."""

import asyncio
import json

from agents import function_tool
from agents.tool_context import ToolContext

from airframe import ApprovalRule, BudgetTracker, HumanApprovalGate
from airframe.integrations.openai_agents import govern_tools


@function_tool
def get_balance(account_id: str) -> dict:
    """Get account balance."""
    return {"account_id": account_id, "balance_inr": 12500}


@function_tool
def refund_payment(account_id: str, amount_inr: float) -> dict:
    """Refund a payment."""
    return {"refunded_inr": amount_inr}


async def main() -> None:
    tools = {
        t.name: t
        for t in govern_tools(
            [get_balance, refund_payment],
            allowed_tools=["get_balance", "refund_payment"],
            approval_gate=HumanApprovalGate(
                rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
            ),
            approval_callback=lambda action: False,
            budget=BudgetTracker(max_cost_usd=1.00),
            estimated_cost_usd=0.40,
        )
    }
    print("ALLOW ", await tools["get_balance"].on_invoke_tool(
        ToolContext(context=None, tool_name="x", tool_call_id="1", tool_arguments="{}"), json.dumps({"account_id": "acct_42"})))
    print("DENY  ", await tools["refund_payment"].on_invoke_tool(
        ToolContext(context=None, tool_name="x", tool_call_id="1", tool_arguments="{}"), json.dumps({"account_id": "acct_42", "amount_inr": 99999})))
    print("ALLOW ", await tools["get_balance"].on_invoke_tool(
        ToolContext(context=None, tool_name="x", tool_call_id="1", tool_arguments="{}"), json.dumps({"account_id": "acct_42"})))
    print("DENY  ", await tools["get_balance"].on_invoke_tool(
        ToolContext(context=None, tool_name="x", tool_call_id="1", tool_arguments="{}"), json.dumps({"account_id": "acct_42"})))


if __name__ == "__main__":
    asyncio.run(main())
