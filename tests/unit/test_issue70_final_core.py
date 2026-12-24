"""Issue #70 final round: cancellation, event-loop blocking, budget
settlement, redaction derivatives, adapter kwarg warnings."""

from __future__ import annotations

import asyncio
import copy
import logging
import pickle
import threading
import time
import warnings
from typing import Any

import pytest

from airframe import (
    ApprovalRejectedError,
    BudgetExceededError,
    BudgetTracker,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)
from airframe.governance.errors import ApprovalRequest, redact_argument_values
from airframe.telemetry import AirframeTracer


class _BadTracer(AirframeTracer):
    def record_span(self, record: Any) -> None:  # type: ignore[override]
        raise OSError("disk full")


def test_approval_request_copy_pickle_not_corrupted() -> None:
    req = ApprovalRequest("pay", {"amount": 12345, "nested": {"x": 1}})
    for clone in (
        copy.copy(req),
        copy.deepcopy(req),
        pickle.loads(pickle.dumps(req)),
    ):
        assert str(clone) == str(req)
        assert clone.tool == "pay"
        assert clone.arguments == {"amount": 12345, "nested": {"x": 1}}
    clone = copy.deepcopy(req)
    clone.arguments["nested"]["x"] = 99
    assert req.arguments["nested"]["x"] == 1


def test_redaction_derivatives() -> None:
    args = {
        "card": "4111111111111111",
        "name": "Alexander",
        "pin": "987",
        "amt": 12345,
    }
    cases = [
        "card ****1111",
        "ALEXANDER paid",
        "pin 987 entered",
        "amt 12,345",
        "amt $12,345.00",
        "name Alex",
    ]
    for text in cases:
        out = redact_argument_values(text, args)
        assert "[redacted]" in out, text
    # Whole-token only for short values: 9876 is a different number.
    assert redact_argument_values("code 9876", args) == "code 9876"


async def test_cancellation_not_masked_by_audit_failure(tmp_path: Any) -> None:
    harness = Harness(
        allowed_tools=["slow"], trace=_BadTracer(trace_dir=tmp_path)
    )
    started = threading.Event()

    @harness.govern
    async def slow() -> str:
        started.set()
        await asyncio.sleep(60)
        return "done"

    task = asyncio.create_task(slow())
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()


async def test_sync_tool_does_not_block_event_loop() -> None:
    harness = Harness(allowed_tools=["slow_sync"], trace=False)

    @harness.govern
    def slow_sync() -> str:
        time.sleep(0.4)
        return "ok"

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        for _ in range(8):
            await asyncio.sleep(0.05)
            ticks += 1

    result, _ = await asyncio.gather(
        harness.call("slow_sync", {}), ticker()
    )
    assert result == "ok"
    assert ticks >= 6  # loop kept ticking during the sync tool


async def test_sync_approval_callback_does_not_block_loop() -> None:
    def slow_callback(request: ApprovalRequest) -> bool:
        time.sleep(0.4)
        return True

    harness = Harness(
        allowed_tools=["pay"], trace=False,
        approval_callback=slow_callback,
    )

    @harness.govern(requires_approval=True)
    def pay() -> str:
        return "paid"

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        for _ in range(8):
            await asyncio.sleep(0.05)
            ticks += 1

    result, _ = await asyncio.gather(harness.call("pay", {}), ticker())
    assert result == "paid"
    assert ticks >= 6


async def test_async_approval_callback_supported() -> None:
    async def callback(request: ApprovalRequest) -> bool:
        await asyncio.sleep(0.01)
        return True

    harness = Harness(
        allowed_tools=["pay"], trace=False, approval_callback=callback
    )

    @harness.govern(requires_approval=True)
    def pay() -> str:
        return "paid"

    assert await harness.call("pay", {}) == "paid"


async def test_raising_approval_callback_denies_not_crashes() -> None:
    def callback(request: ApprovalRequest) -> bool:
        raise RuntimeError("approval UI down")

    harness = Harness(
        allowed_tools=["pay"], trace=False, approval_callback=callback
    )

    @harness.govern(requires_approval=True)
    def pay() -> str:
        return "paid"

    with pytest.raises(GovernanceDenied):
        await harness.call("pay", {})


def test_best_effort_single_warning(tmp_path: Any, caplog: Any) -> None:
    # Trace dir is a file: ensure_writable fails in harness AND runner.
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    harness = Harness(
        allowed_tools=["pay"],
        trace=AirframeTracer(trace_dir=blocker / "traces"),
        audit_policy="best_effort",
    )

    @harness.govern
    def pay() -> str:
        return "paid"

    with caplog.at_level(logging.WARNING, logger="airframe"):
        assert pay() == "paid"
    warnings_logged = [
        r for r in caplog.records if "best_effort" in r.getMessage()
    ]
    assert len(warnings_logged) == 1


def test_failed_tool_books_estimated_spend() -> None:
    budget = BudgetTracker(max_cost_usd=1.0)
    harness = Harness(
        allowed_tools=["charge"], trace=False, budget=budget,
        estimated_cost_usd=0.5,
    )

    @harness.govern
    def charge() -> str:
        raise RuntimeError("charged then timed out")

    with pytest.raises(GovernanceDenied):
        charge()
    # Executed failure = unknown outcome (charge-then-timeout):
    # estimated spend books, it does not refund (#70 round 6).
    assert budget.total_cost_usd == pytest.approx(0.5)
    assert budget.reserved_cost_usd == 0.0


def test_final_commit_overspend_keeps_result() -> None:
    # Reservation fits, but a concurrent record pushes committed
    # spend so reconcile crosses the ceiling after execution:
    # the result must stand, not be discarded.
    budget = BudgetTracker(max_cost_usd=1.0)
    harness = Harness(
        allowed_tools=["pay"], trace=False, budget=budget,
        estimated_cost_usd=0.6,
    )

    @harness.govern
    def pay() -> str:
        try:
            budget.record_usage(0, 0, cost_usd=0.6)
        except BudgetExceededError:
            pass  # usage stays committed (commit-then-raise)
        return "paid"

    assert pay() == "paid"
    assert budget.total_cost_usd == pytest.approx(1.2)


def test_adapter_kwargs_ignored_beside_harness_warn() -> None:
    from airframe.integrations.langgraph import govern_tools

    pytest.importorskip("langchain_core")
    from langchain_core.tools import StructuredTool

    def get_balance(account_id: str) -> str:
        return "1"

    tool = StructuredTool.from_function(
        func=get_balance, name="get_balance", description="balance"
    )
    harness = Harness(allowed_tools=["get_balance"], trace=False)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        govern_tools(
            [tool], harness=harness, audit_policy="best_effort"
        )
    assert any("ignored" in str(w.message) for w in caught)


def test_gate_callback_exception_is_invalid_approval() -> None:
    gate = HumanApprovalGate()

    def callback(request: ApprovalRequest) -> bool:
        raise ValueError("boom")

    with pytest.raises(ApprovalRejectedError):
        gate.request_approval(
            ApprovalRequest("pay", {}), callback, tool_name="pay"
        )
