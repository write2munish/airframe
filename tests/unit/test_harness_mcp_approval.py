"""Shared harness, MCP wrapper, approval-gate precision."""

import asyncio

import pytest

from airframe import (
    ApprovalRule,
    BudgetTracker,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)
from airframe.integrations.mcp import govern_mcp_session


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
