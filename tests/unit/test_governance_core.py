"""Governance core: atomic budget, approval gate, allowlist — no runtime."""

import asyncio
import threading

import pytest

from airframe import (
    ApprovalRejectedError,
    BudgetExceededError,
    BudgetTracker,
    HumanApprovalGate,
    ToolRegistry,
    ToolRunner,
)


def test_budget_reserve_reconcile_refund():
    budget = BudgetTracker(max_cost_usd=1.00)
    reservation = budget.reserve(estimated_cost_usd=0.40, label="call-1")
    with pytest.raises(BudgetExceededError):
        budget.reserve(estimated_cost_usd=0.70, label="call-2")
    budget.reconcile(reservation, input_tokens=0, output_tokens=0, cost_usd=0.30)
    budget.reserve(estimated_cost_usd=0.70, label="call-3")


def test_budget_no_overshoot_under_concurrency():
    budget = BudgetTracker(max_cost_usd=1.00)
    successes: list[int] = []

    def attempt() -> None:
        try:
            budget.reserve(estimated_cost_usd=0.20)
            successes.append(1)
        except BudgetExceededError:
            pass

    threads = [threading.Thread(target=attempt) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(successes) == 5


def test_allowlist_and_approval_denials_never_execute():
    calls: list[str] = []

    def get_balance(account_id: str) -> dict:
        """Read balance."""
        calls.append("get_balance")
        return {"balance_inr": 12500}

    def delete_customer_record(customer_id: str) -> dict:
        """Delete record."""
        calls.append("delete_customer_record")
        return {"deleted": True}

    registry = ToolRegistry()
    registry.register(get_balance)
    registry.register(delete_customer_record)
    runner = ToolRunner(
        registry=registry,
        allowed_tools=["get_balance", "delete_customer_record"],
        approval_gate=HumanApprovalGate(),
        approval_callback=lambda _action: False,
    )
    assert asyncio.run(runner.execute("get_balance", {"account_id": "a"})).success
    with pytest.raises(ApprovalRejectedError):
        asyncio.run(runner.execute("delete_customer_record", {"customer_id": "c"}))
    assert calls == ["get_balance"]
