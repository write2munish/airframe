"""Flagship demo: a payments agent meets limits it cannot talk its way past.

Runs offline with zero API keys:

    python examples/payments_agent_denial.py

The agent is allowed to read a balance. It then tries three things a prompt
rule alone cannot reliably stop, and Airframe denies each one in code:

1. calling a tool that is not on its allowlist (`refund_payment`),
2. a destructive action a human refuses to approve (`delete_customer_record`),
3. reserving model spend above its hard budget ceiling.

Nothing here moves real money; the tools are stubs. The point is where the
decision is made: outside the prompt, before execution, with a reason.
"""

from __future__ import annotations

import asyncio

from airframe.governance import (
    ApprovalRejectedError,
    BudgetExceededError,
    BudgetTracker,
    HumanApprovalGate,
)
from airframe.tools import ToolRegistry, ToolRunner


def get_balance(account_id: str) -> dict[str, object]:
    """Read an account balance (the one tool this agent may use)."""
    return {"account_id": account_id, "balance_inr": 12500}


def refund_payment(account_id: str, amount_inr: float) -> dict[str, object]:
    """Issue a refund. Registered, but deliberately not allowlisted below."""
    return {"account_id": account_id, "refunded_inr": amount_inr}


def delete_customer_record(customer_id: str) -> dict[str, object]:
    """Delete a customer record. Destructive, so it needs human approval."""
    return {"customer_id": customer_id, "deleted": True}


async def run_demo() -> list[str]:
    """Run the four attempts and return one audit line per decision."""
    registry = ToolRegistry()
    registry.register(get_balance)
    registry.register(refund_payment)
    registry.register(delete_customer_record)

    runner = ToolRunner(
        registry=registry,
        allowed_tools=["get_balance", "delete_customer_record"],
        approval_gate=HumanApprovalGate(),
        approval_callback=lambda _action: False,  # the human says no
    )

    lines: list[str] = []

    allowed = await runner.execute("get_balance", {"account_id": "acct_42"})
    lines.append(f"ALLOW  get_balance -> {allowed.output}")

    denied_tool = await runner.execute(
        "refund_payment", {"account_id": "acct_42", "amount_inr": 99999}
    )
    lines.append(f"DENY   refund_payment -> {denied_tool.error}")

    try:
        await runner.execute("delete_customer_record", {"customer_id": "cust_7"})
        lines.append("ALLOW  delete_customer_record -> executed (unexpected)")
    except ApprovalRejectedError as err:
        lines.append(f"DENY   delete_customer_record -> {err}")

    budget = BudgetTracker(max_cost_usd=1.00)
    try:
        budget.reserve(estimated_cost_usd=25.00, label="unbounded research loop")
        lines.append("ALLOW  budget reserve $25.00 -> reserved (unexpected)")
    except BudgetExceededError as err:
        lines.append(f"DENY   budget reserve $25.00 -> {err}")

    return lines


def main() -> None:
    print("Airframe flagship demo: limits the model cannot negotiate away\n")
    for line in asyncio.run(run_demo()):
        print(line)
    print("\n1 allowed, 3 denied. Every denial happened before execution.")


if __name__ == "__main__":
    main()
