"""Denial report: tune policy from audit traces, 0 API keys (#51).

Runs a few governed calls (allow + three denial kinds), then
aggregates the audit trace the way `airframe report` does.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from airframe import (
    ApprovalRule,
    BudgetTracker,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)
from airframe.report import build_denial_report
from airframe.telemetry import AirframeTracer


def get_balance(account_id: str) -> dict[str, object]:
    return {"account_id": account_id, "balance_inr": 12500}


def refund_payment(account_id: str, amount_inr: int) -> dict[str, object]:
    return {"account_id": account_id, "refunded_inr": amount_inr}


def delete_customer_record(customer_id: str) -> dict[str, object]:
    return {"customer_id": customer_id, "deleted": True}


async def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tracer = AirframeTracer(trace_dir=Path(tmp) / "traces")
        harness = Harness(
            allowed_tools=["get_balance", "refund_payment"],
            approval_gate=HumanApprovalGate(
                rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
            ),
            approval_callback=lambda _request: False,  # human says no
            budget=BudgetTracker(max_cost_usd=0.10),
            estimated_cost_usd=0.05,
            trace=tracer,
        )
        governed_balance = harness.wrap(get_balance)
        governed_refund = harness.wrap(refund_payment)
        governed_delete = harness.wrap(delete_customer_record)  # not allowlisted

        print("ALLOW ", governed_balance(account_id="acct_42"))
        for label, call in [
            ("approval rejected",
             lambda: governed_refund(account_id="acct_42", amount_inr=99999)),
            ("not allowlisted",
             lambda: governed_delete(customer_id="cust_7")),
        ]:
            try:
                call()
            except GovernanceDenied as err:
                print(f"DENY   {label} [{err.kind.value}]")
        # Two more allowed calls exhaust the $0.10 budget; next denies.
        governed_balance(account_id="acct_42")
        try:
            governed_balance(account_id="acct_42")
        except GovernanceDenied as err:
            print(f"DENY   budget [{err.kind.value}]")

        harness.close()
        report = build_denial_report([tracer.trace_file])
        print("\nDenial report (same aggregation as `airframe report`):")
        print(json.dumps(
            {k: report[k] for k in (
                "decisions", "denials_by_kind", "denials_by_tool")},
            indent=2,
        ))


if __name__ == "__main__":
    asyncio.run(main())
