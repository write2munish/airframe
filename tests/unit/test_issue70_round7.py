"""Issue #70 round 7: MCP cap exhaustion, benign amounts, residuals."""

from __future__ import annotations

import asyncio
import warnings
from typing import Any

import pytest

from airframe import (
    ALLOW_ALL_TOOLS,
    ApprovalDecision,
    ApprovalRule,
    BudgetTracker,
    Delegation,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
    NoSideEffectError,
    StallDetector,
)
from airframe.integrations.mcp import govern_mcp_session


def _text(result: Any) -> str:
    if isinstance(result, dict):
        return str(result["content"][0]["text"])
    return str(result.content[0].text)


# --- 75 MCP ALLOW_ALL cap exhaustion -------------------------------------

async def test_mcp_invented_names_do_not_lock_out_real_tool() -> None:
    class Session:
        def __init__(self) -> None:
            self.executed: list[str] = []

        async def list_tools(self) -> dict[str, Any]:
            return {"tools": [{"name": "get_balance"}]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            self.executed.append(name)
            return {"name": name}

    session = Session()
    governed = govern_mcp_session(
        session, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        max_registered_tools=3)
    for i in range(300):
        result = await governed.call_tool(f"invented_{i}", {})
        assert "DENIED" in _text(result)
        assert "does not offer" in _text(result)
    # Rejected names consumed no slots and never reached the server.
    assert session.executed == []
    assert len(governed._harness.registry._tools) == 0
    assert await governed.call_tool("get_balance", {}) == {
        "name": "get_balance"}
    assert session.executed == ["get_balance"]


async def test_mcp_list_tools_pagination_and_shapes() -> None:
    class Paged:
        async def list_tools(
            self, cursor: str | None = None
        ) -> dict[str, Any]:
            if cursor is None:
                return {
                    "tools": [{"name": "first"}],
                    "nextCursor": "page2",
                }
            return {"tools": [{"name": "second"}]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    governed = govern_mcp_session(
        Paged(), allowed_tools=ALLOW_ALL_TOOLS, trace=False)
    assert await governed.call_tool("second", {}) == {"name": "second"}
    assert "DENIED" in _text(await governed.call_tool("third", {}))

    class SyncList:
        def list_tools(self) -> list[str]:
            return ["only"]

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    governed = govern_mcp_session(
        SyncList(), allowed_tools=ALLOW_ALL_TOOLS, trace=False)
    assert await governed.call_tool("only", {}) == {"name": "only"}
    assert "DENIED" in _text(await governed.call_tool("other", {}))


async def test_mcp_list_tools_failure_falls_back_to_lru() -> None:
    class Broken:
        async def list_tools(self) -> Any:
            raise RuntimeError("server down")

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    governed = govern_mcp_session(
        Broken(), allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        max_registered_tools=2)
    for i in range(10):
        assert await governed.call_tool(f"tool_{i}", {}) == {
            "name": f"tool_{i}"}
    assert len(governed._harness.registry._tools) == 2
    assert await governed.call_tool("get_balance", {}) == {
        "name": "get_balance"}


async def test_mcp_lru_evicts_idle_not_inflight() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class Session:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            if name == "slow":
                started.set()
                await release.wait()
            return {"name": name}

    governed = govern_mcp_session(
        Session(), allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        max_registered_tools=2)
    slow = asyncio.create_task(governed.call_tool("slow", {}))
    await started.wait()
    # Fill/evict around the in-flight registration.
    assert await governed.call_tool("a", {}) == {"name": "a"}
    assert await governed.call_tool("b", {}) == {"name": "b"}
    registry = governed._harness.registry
    assert "slow" in registry  # pinned while in flight
    release.set()
    assert await slow == {"name": "slow"}
    assert len(registry._tools) <= 2
    assert await governed.call_tool("slow", {}) == {"name": "slow"}


# --- 76 benign fields are not amounts --------------------------------------

_BENIGN = (
    "total_pages", "total_items", "minor_version", "max_value",
    "default_value", "sum_of_squares", "sum", "align",
)


def test_benign_fields_do_not_trip_step_up() -> None:
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=100)
    payload: dict[str, Any] = {"amount": 5}
    payload.update({name: 500 for name in _BENIGN})
    assert not gate.requires_approval("charge", payload)
    # The real amount still binds beside the benign fields.
    assert gate.requires_approval(
        "charge", {**payload, "amount": 99_999})


def test_benign_fields_do_not_trip_delegation_ceiling() -> None:
    payload: dict[str, Any] = {"amount": 5}
    payload.update({name: 500 for name in _BENIGN})
    decision = HumanApprovalGate().request_approval(
        "charge",
        lambda _r: ApprovalDecision(
            approver="m", delegation=Delegation(max_amount=100)),
        tool_name="charge", arguments=payload)
    assert decision.approved
    with pytest.raises(Exception) as excinfo:
        HumanApprovalGate().request_approval(
            "charge",
            lambda _r: ApprovalDecision(
                approver="m", delegation=Delegation(max_amount=100)),
            tool_name="charge",
            arguments={**payload, "amount": 99_999})
    assert getattr(excinfo.value, "reason_code", None) is \
        DenialReason.DELEGATION_CEILING


def test_money_shaped_weak_tokens_still_bind() -> None:
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=100)
    for name in (
        "grand_total", "total_amount", "total_value", "payment_sum",
        "transfer_value", "minor_units", "amount_in_minor_units",
        "subtotal", "withdrawal_sum",
    ):
        assert gate.requires_approval("charge", {name: 500}), name


# --- 77 no-side-effect failures refund --------------------------------------

def test_no_side_effect_failure_refunds_budget() -> None:
    budget = BudgetTracker(max_cost_usd=1.0)
    harness = Harness(
        allowed_tools=["charge", "ok"], trace=False, budget=budget,
        estimated_cost_usd=0.25)

    @harness.govern
    def charge(amount: float) -> str:
        if amount < 0:
            raise NoSideEffectError("amount must be >= 0")
        raise RuntimeError("charged then timed out")

    @harness.govern
    def ok() -> str:
        return "ok"

    for _ in range(4):
        with pytest.raises(GovernanceDenied) as excinfo:
            charge(amount=-1)
        assert excinfo.value.executed
        assert excinfo.value.no_side_effect
    # Four bad-input failures drained nothing; healthy tool runs.
    assert budget.total_cost_usd == 0.0
    assert ok() == "ok"
    assert budget.total_cost_usd == pytest.approx(0.25)
    # Undeclared executed failure still books (unknown outcome).
    with pytest.raises(GovernanceDenied) as excinfo:
        charge(amount=10)
    assert not excinfo.value.no_side_effect
    assert budget.total_cost_usd == pytest.approx(0.5)


def test_no_side_effect_denial_text_and_stall() -> None:
    from airframe.harness import denial_text

    budget = BudgetTracker(max_cost_usd=1.0)
    detector = StallDetector(stall_threshold=2)
    harness = Harness(
        allowed_tools=["charge"], trace=False, budget=budget,
        estimated_cost_usd=0.25, stall_detector=detector)

    @harness.govern
    def charge() -> str:
        raise NoSideEffectError("bad input")

    with pytest.raises(GovernanceDenied) as first:
        charge()
    text = denial_text(first.value)
    assert "before any side effect" in text
    assert "may stand" not in text
    # Still counts toward the breaker (loop brake), budget refunded.
    with pytest.raises(Exception) as second:
        charge()
    assert "no side effect" in denial_text(second.value)  # type: ignore[arg-type]
    assert detector.is_open_for("charge")
    assert budget.total_cost_usd == 0.0


# --- 55 nit: agreeing tracer/trace ------------------------------------------

def test_agreeing_tracer_and_trace_do_not_raise() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        assert Harness(
            allowed_tools=[], tracer=False, trace=False).tracer is None
        with pytest.raises(ValueError):
            Harness(allowed_tools=[], tracer=False, trace=True)

    class Session:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {}

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        governed = govern_mcp_session(
            Session(), allowed_tools=["x"], tracer=False, trace=False)
        assert governed._harness.tracer is None
        with pytest.raises(ValueError):
            govern_mcp_session(
                Session(), allowed_tools=["x"],
                tracer=False, trace=True)


# --- 25 residual: pin-deadline overspend is bounded -------------------------

def test_pin_deadline_overspend_bounded_by_late_estimates() -> None:
    clock = [1000.0]
    budget = BudgetTracker(
        max_cost_usd=1.0, reservation_ttl_seconds=10.0,
        pin_ttl_seconds=20.0, _clock=lambda: clock[0])
    late = budget.reserve(estimated_cost_usd=0.8)
    budget.pin(late)
    clock[0] += 21  # past pin deadline: hold reclaimed
    assert budget.sweep_expired()
    other = budget.reserve(estimated_cost_usd=0.8)
    budget.reconcile(other, 0, 0, cost_usd=0.8)
    # Late worker settles: books actuals past the ceiling, bounded
    # by its own estimate (0.8) — total <= cap + late estimate.
    # Late reconcile cannot fit and commits nothing (atomic);
    # booking the actual that happened is record_usage, which
    # commits then raises past the ceiling.
    with pytest.raises(Exception):
        budget.reconcile(late, 0, 0, cost_usd=0.8)
    assert budget.total_cost_usd == pytest.approx(0.8)
    with pytest.raises(Exception):
        budget.record_usage(0, 0, cost_usd=0.8)
    assert budget.total_cost_usd <= 1.0 + 0.8 + 1e-9


def test_rule_still_binds_named_benign_argument() -> None:
    # Explicitly named rule arguments are operator policy, not
    # auto-detection: a rule on total_pages still fires.
    rule = ApprovalRule("list", "total_pages", gt=10)
    assert rule.matches("list", {"total_pages": 500})
    assert not rule.matches("list", {"total_pages": 5})
