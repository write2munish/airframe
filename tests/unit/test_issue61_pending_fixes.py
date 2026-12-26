"""Issue #61 pending fixes: Decimal bypass, tracing cost, carried-over
items (LangGraph async-only, audit-write refund, expiry emit guard,
SECURITY.md) and small API cleanups."""

from __future__ import annotations

import asyncio
import logging
import os
import time
import warnings
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest
from pydantic import BaseModel

from airframe import (
    ApprovalDecision,
    ApprovalRule,
    AuditWriteError,
    BudgetTracker,
    Delegation,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)
from airframe.telemetry import AirframeTracer, load_trace
from airframe.tools import ToolRegistry

# --- 1. Decimal / numeric bypass -------------------------------------


@pytest.mark.parametrize(
    "amount",
    [Decimal("99999"), Decimal("-99999"), Fraction(99999), 99999, "99999"],
)
def test_approval_rule_matches_decimal_and_real(amount) -> None:
    rule = ApprovalRule("refund_payment", "amount_inr", gt=5000)
    assert rule.matches("refund_payment", {"amount_inr": amount})
    assert not rule.matches(
        "refund_payment", {"amount_inr": Decimal("100")}
    )


@pytest.mark.parametrize(
    "amount", [Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")]
)
def test_approval_rule_decimal_nonfinite_forces_gate(amount) -> None:
    rule = ApprovalRule("refund_payment", "amount_inr", gt=5000)
    assert rule.matches("refund_payment", {"amount_inr": amount})


def test_decimal_amount_end_to_end_denied_without_approval() -> None:
    calls: list[Decimal] = []
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
        ),
        approval_callback=lambda _req: False,
        trace=False,
    )

    @harness.govern
    def refund_payment(amount_inr: Decimal) -> Decimal:
        calls.append(amount_inr)
        return amount_inr

    with pytest.raises(GovernanceDenied):
        refund_payment(amount_inr=Decimal("99999"))
    assert calls == []
    assert refund_payment(amount_inr=Decimal("100")) == Decimal("100")


def test_decimal_delegation_ceiling_and_step_up() -> None:
    gate = HumanApprovalGate()
    decision = ApprovalDecision(
        approved=True,
        approver="munish",
        delegation=Delegation(max_amount=Decimal("10000")),  # type: ignore[arg-type]
    )
    with pytest.raises(Exception, match="delegation ceiling"):
        gate.request_approval(
            "refund_payment", lambda _req: decision,
            tool_name="refund_payment",
            arguments={"amount_inr": Decimal("99999")},
        )
    # Under the ceiling, a Decimal amount verifies fine.
    gate.request_approval(
        "refund_payment", lambda _req: decision,
        tool_name="refund_payment",
        arguments={"amount_inr": Decimal("500")},
    )

    step_up = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=Decimal("10000"),  # type: ignore[arg-type]
    )
    assert step_up.requires_approval(
        "refund_payment", {"amount_inr": Decimal("99999")}
    )
    assert not step_up.requires_approval(
        "refund_payment", {"amount_inr": Decimal("500")}
    )


@pytest.mark.parametrize("amount", [Decimal("NaN"), Decimal("Infinity")])
def test_decimal_nonfinite_denied_fail_closed(amount) -> None:
    gate = HumanApprovalGate()
    with pytest.raises(Exception, match="not a finite number"):
        gate.request_approval(
            "pay", lambda _req: True, tool_name="pay",
            arguments={"amount": amount},
        )


def test_bool_is_not_an_amount() -> None:
    rule = ApprovalRule("pay", "amount", gt=0)
    assert not rule.matches("pay", {"amount": True})


# --- 2. Default-on tracing cost ---------------------------------------


def test_tracer_lazy_file_and_no_fsync_per_span(tmp_path, monkeypatch) -> None:
    fsyncs: list[int] = []
    monkeypatch.setattr(os, "fsync", lambda fd: fsyncs.append(fd))
    trace_dir = tmp_path / "traces"
    tracer = AirframeTracer(trace_dir=trace_dir)
    assert not trace_dir.exists()  # nothing created until first span
    with tracer.start_span("a"):
        pass
    with tracer.start_span("b"):
        pass
    assert tracer.trace_file.exists()
    assert fsyncs == []  # buffered append, no per-span fsync
    assert [s.name for s in load_trace(tracer.trace_file)] == ["a", "b"]
    tracer.flush()
    assert len(fsyncs) == 1
    tracer.close()
    assert len(fsyncs) == 2


def test_tracer_fsync_opt_in(tmp_path, monkeypatch) -> None:
    fsyncs: list[int] = []
    monkeypatch.setattr(os, "fsync", lambda fd: fsyncs.append(fd))
    tracer = AirframeTracer(trace_dir=tmp_path, fsync=True)
    with tracer.start_span("a"):
        pass
    assert len(fsyncs) == 1
    tracer.close()


def test_tracer_bounded_spans(tmp_path) -> None:
    tracer = AirframeTracer(trace_dir=tmp_path, max_spans=3)
    for i in range(10):
        with tracer.start_span(f"s{i}"):
            pass
    assert [s.name for s in tracer.get_spans()] == ["s7", "s8", "s9"]
    # The file keeps everything.
    assert len(load_trace(tracer.trace_file)) == 10
    tracer.close()


def test_unused_harness_creates_no_trace_file(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    Harness(allowed_tools=["x"])
    assert not (tmp_path / ".airframe").exists()


# --- 3. Carried over ---------------------------------------------------


def test_langgraph_async_only_tool() -> None:
    pytest.importorskip("langchain_core")
    from langchain_core.tools import StructuredTool

    from airframe.integrations.langgraph import govern_tools

    async def afoo(x: int) -> int:
        return x + 1

    tool = StructuredTool.from_function(
        coroutine=afoo, name="afoo", description="async only"
    )
    assert tool.func is None
    governed = govern_tools([tool], allowed_tools=["afoo"], tracer=False)
    assert asyncio.run(governed[0].ainvoke({"x": 2})) == 3
    assert governed[0].invoke({"x": 1}) == 2


class _BadTracer(AirframeTracer):
    def record_span(self, record) -> None:  # type: ignore[override]
        raise OSError("disk full")


def test_failed_audit_write_after_execution_keeps_commit(tmp_path) -> None:
    budget = BudgetTracker(max_cost_usd=1.0)
    harness = Harness(
        allowed_tools=["pay"], budget=budget, estimated_cost_usd=0.5,
        trace=_BadTracer(trace_dir=tmp_path),
    )
    calls: list[int] = []

    @harness.govern
    def pay() -> str:
        calls.append(1)
        return "ok"

    with pytest.raises(AuditWriteError) as excinfo:
        pay()
    assert calls == [1]  # executed
    assert excinfo.value.result is not None
    assert excinfo.value.result.success
    # Commit stands: spend that happened is not refunded.
    assert budget.total_cost_usd == pytest.approx(0.5)
    assert budget.reserved_cost_usd == 0.0
    assert budget.active_reservations_count == 0


def test_failed_audit_write_on_denial_refunds(tmp_path) -> None:
    budget = BudgetTracker(max_cost_usd=1.0)
    harness = Harness(
        allowed_tools=["delete_record"], budget=budget,
        estimated_cost_usd=0.5, approval_callback=lambda _req: False,
        trace=_BadTracer(trace_dir=tmp_path),
    )

    @harness.govern
    def delete_record() -> str:
        return "gone"

    with pytest.raises(AuditWriteError):
        delete_record()
    assert budget.total_cost_usd == 0.0
    assert budget.reserved_cost_usd == 0.0


def test_emit_expired_guarded(tmp_path, caplog) -> None:
    budget = BudgetTracker(
        max_cost_usd=1.0, reservation_ttl_seconds=0.01,
        tracer=_BadTracer(trace_dir=tmp_path),
    )
    budget.reserve(estimated_cost_usd=0.5)
    time.sleep(0.02)
    with caplog.at_level(logging.ERROR):
        expired = budget.sweep_expired()  # must not raise
    assert len(expired) == 1
    assert budget.reserved_cost_usd == 0.0
    assert "reservation expiry" in caplog.text  # logged, not silent


def test_security_md_current() -> None:
    import airframe

    text = (Path(__file__).parents[2] / "SECURITY.md").read_text()
    major_minor = ".".join(airframe.__version__.split(".")[:2])
    assert f"{major_minor}.x" in text
    assert "0.1.x" not in text


# --- 4. Small ----------------------------------------------------------


def test_trace_canonical_tracer_deprecated_alias(tmp_path) -> None:
    tracer = AirframeTracer(trace_dir=tmp_path)
    assert Harness(allowed_tools=["x"], trace=tracer).tracer is tracer
    assert Harness(allowed_tools=["x"], trace=False).tracer is None
    with pytest.warns(DeprecationWarning, match="tracer="):
        assert Harness(allowed_tools=["x"], tracer=tracer).tracer is tracer
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with pytest.raises(ValueError, match="only one of trace="):
            Harness(allowed_tools=["x"], trace=False, tracer=tracer)
    with pytest.raises(ValueError, match="trace must be"):
        Harness(allowed_tools=["x"], trace="yes")  # type: ignore[arg-type]


def test_registry_errors_logged_not_swallowed(caplog) -> None:
    registry = ToolRegistry()

    def fn(x: int) -> int:
        return x

    registry.register(fn)
    with caplog.at_level(logging.WARNING):
        specs = registry.list_specs(["fn", "typo_tool"])
    assert [s.name for s in specs] == ["fn"]
    assert "typo_tool" in caplog.text


def test_governance_denied_default_kind() -> None:
    assert GovernanceDenied("boom").kind is DenialReason.DENIED


class _Item(BaseModel):
    amount: Decimal


def test_check_and_call_coerce_identically() -> None:

    harness = Harness(
        allowed_tools=["refund"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund", "amount", gt=5000)]
        ),
        approval_callback=lambda _req: False,
        trace=False,
    )
    seen: list[tuple[object, object]] = []

    @harness.govern
    def refund(item: _Item, amount: Decimal = Decimal("0")) -> str:
        seen.append((item, amount))
        return "ok"

    decision = harness.check(
        "refund", {"item": {"amount": "5"}, "amount": "100"}
    )
    assert decision.allowed
    assert isinstance(decision.arguments["item"], _Item)
    assert decision.arguments["amount"] == Decimal("100")
    assert refund(item={"amount": "5"}, amount="100") == "ok"  # type: ignore[arg-type]
    assert isinstance(seen[0][0], _Item)

    # Decimal string amount: check and call both see the rule match.
    decision = harness.check(
        "refund", {"item": {"amount": "5"}, "amount": "99999"}
    )
    assert decision.requires_approval
    with pytest.raises(GovernanceDenied):
        refund(item={"amount": "5"}, amount="99999")  # type: ignore[arg-type]
