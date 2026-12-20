"""MCP governance: allowlist + approval + budget + audit, 0 API keys.

Run: python examples/mcp_governance.py

Uses a mock MCP session with the official SDK's call_tool shape.
Swap in a real ClientSession and the governance is identical:
denied calls never reach the server.
"""

import asyncio

from airframe import ApprovalRule, BudgetTracker, HumanApprovalGate
from airframe.integrations.mcp import govern_mcp_session
from airframe.telemetry import AirframeTracer


class MockMCPSession:
    """Stand-in for mcp.ClientSession connected to a payments server."""

    def __init__(self) -> None:
        self.executed: list[str] = []

    async def call_tool(self, name: str, arguments: dict) -> dict:
        self.executed.append(name)
        if name == "get_balance":
            return {"balance_inr": 12500}
        return {"ok": True, "tool": name, "arguments": arguments}


async def main() -> None:
    server = MockMCPSession()
    session = govern_mcp_session(
        server,
        allowed_tools=["get_balance", "refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
        ),
        approval_callback=lambda _action: False,
        budget=BudgetTracker(max_cost_usd=1.00),
        estimated_cost_usd=0.05,
        tracer=AirframeTracer(),
    )
    print("ALLOW ", await session.call_tool("get_balance", {"account_id": "acct_42"}))
    print("ALLOW ", await session.call_tool(
        "refund_payment", {"account_id": "acct_42", "amount_inr": 100}))
    print("DENY  ", await session.call_tool(
        "refund_payment", {"account_id": "acct_42", "amount_inr": 99999}))
    print("DENY  ", await session.call_tool(
        "delete_customer_record", {"customer_id": "cust_7"}))
    print(f"\nserver executed: {server.executed}  (denied calls never arrived)")
    print("audit trace: airframe trace")


if __name__ == "__main__":
    asyncio.run(main())
