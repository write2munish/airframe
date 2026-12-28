"""Audit traces, redaction, OpenTelemetry export, denial reports, and trace CLI."""

from __future__ import annotations

import asyncio
import builtins
import json
import logging
import math
import os
import stat
import warnings
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Literal
from uuid import UUID

import pytest
from pydantic import BaseModel
from typer.testing import CliRunner

from airframe import (
    ApprovalDecision,
    ApprovalRule,
    AuditPolicy,
    AuditWriteError,
    Delegation,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)
from airframe.cli import app
from airframe.harness import denial_text
from airframe.integrations.mcp import govern_mcp_session
from airframe.report import MAX_REASON, MAX_TOOL, build_denial_report
from airframe.telemetry import (
    AirframeTracer,
    SpanRecord,
    build_trace_tree,
    get_active_tracer,
    load_trace,
)

# --------------------------------------------------------------------------
# Section: telemetry_tracer
# --------------------------------------------------------------------------

def test_nested_async_trace_tree_propagation(tmp_path: Path) -> None:
    """Verify nested async tasks share trace_id and retain exact parent_span_id without cross-contamination."""
    tracer = AirframeTracer(trace_dir=tmp_path)

    async def run_hierarchy() -> None:
        assert get_active_tracer() is None
        async with tracer.start_span("workflow.run", kind="root", attributes={"workflow": "demo"}) as root_span:
            assert get_active_tracer() is tracer
            async with tracer.start_span("supervisor.plan", kind="supervisor") as sup_span:
                assert sup_span.parent_span_id == root_span.span_id

                async def worker(worker_name: str, delay: float) -> None:
                    active = get_active_tracer()
                    assert active is tracer
                    async with active.start_span(f"worker.{worker_name}", kind="worker") as w_span:
                        assert w_span.parent_span_id == sup_span.span_id
                        # Deliberately stagger sleeps to interleave concurrent tasks
                        await asyncio.sleep(delay)
                        async with active.start_span(f"tool.{worker_name}", kind="tool") as t_span:
                            assert t_span.parent_span_id == w_span.span_id
                            await asyncio.sleep(delay / 2)
                        async with active.start_span(f"sensor.{worker_name}", kind="sensor") as s_span:
                            assert s_span.parent_span_id == w_span.span_id
                            s_span.set_attribute("passed", True)

                await asyncio.gather(
                    asyncio.create_task(worker("alpha", 0.02)),
                    asyncio.create_task(worker("beta", 0.005)),
                )
        assert get_active_tracer() is None

    asyncio.run(run_hierarchy())

    # Reload from durable JSONL file
    assert tracer.trace_file.exists()
    loaded: list[SpanRecord] = load_trace(tracer.trace_file)
    assert len(loaded) == 8  # root + sup + 2*(worker + tool + sensor)

    # All spans share identical trace_id
    assert all(s.trace_id == tracer.trace_id for s in loaded)
    assert all(len(s.span_id) == 16 for s in loaded)
    assert all(s.status == "OK" for s in loaded)

    # Reconstruct exact tree
    tree = build_trace_tree(loaded)
    assert tree["trace_id"] == tracer.trace_id
    assert tree["span_count"] == 8
    assert len(tree["roots"]) == 1

    root = tree["roots"][0]
    assert root["name"] == "workflow.run"
    assert root["kind"] == "root"
    assert root["parent_span_id"] is None
    assert len(root["children"]) == 1

    sup = root["children"][0]
    assert sup["name"] == "supervisor.plan"
    assert sup["kind"] == "supervisor"
    assert len(sup["children"]) == 2

    worker_map = {w["name"]: w for w in sup["children"]}
    assert set(worker_map.keys()) == {"worker.alpha", "worker.beta"}

    for suffix in ("alpha", "beta"):
        w = worker_map[f"worker.{suffix}"]
        assert w["kind"] == "worker"
        assert w["parent_span_id"] == sup["span_id"]
        child_names = [c["name"] for c in w["children"]]
        assert child_names == [f"tool.{suffix}", f"sensor.{suffix}"]
        assert w["children"][0]["kind"] == "tool"
        assert w["children"][0]["parent_span_id"] == w["span_id"]
        assert w["children"][1]["kind"] == "sensor"
        assert w["children"][1]["parent_span_id"] == w["span_id"]
        assert w["children"][1]["attributes"]["passed"] is True


def test_sync_span_and_error_recording(tmp_path: Path) -> None:
    """Verify sync span usage captures exceptions as ERROR status and still flushes cleanly."""
    tracer = AirframeTracer(trace_dir=tmp_path, trace_id="deadbeef" * 4)

    with pytest.raises(RuntimeError, match="boom"):
        with tracer.start_span("root.sync", kind="root"):
            with tracer.start_span("tool.fail", kind="tool"):
                raise RuntimeError("boom")

    spans = load_trace(tracer.trace_file)
    assert len(spans) == 2
    by_name = {s.name: s for s in spans}
    assert by_name["tool.fail"].status == "ERROR"
    assert "RuntimeError: boom" in (by_name["tool.fail"].error or "")
    assert by_name["root.sync"].status == "ERROR"
    assert by_name["tool.fail"].parent_span_id == by_name["root.sync"].span_id


def test_otel_bridge_is_opt_in(monkeypatch):
    """Installed opentelemetry alone must not trigger span export."""
    from airframe.telemetry.tracer import _try_get_otel_tracer

    monkeypatch.delenv("AIRFRAME_OTEL", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert _try_get_otel_tracer() is None


def test_otel_bridge_without_dependency(monkeypatch, tmp_path: Path) -> None:
    """Enabling the bridge without its optional dependency keeps JSONL working."""
    original_import = builtins.__import__

    def without_otel(name, *args, **kwargs):
        if name == "opentelemetry":
            raise ImportError("opentelemetry is not installed")
        return original_import(name, *args, **kwargs)

    monkeypatch.setenv("AIRFRAME_OTEL", "1")
    monkeypatch.setattr(builtins, "__import__", without_otel)
    tracer = AirframeTracer(trace_dir=tmp_path)
    with tracer.start_span("offline"):
        pass
    assert [span.name for span in load_trace(tracer.trace_file)] == ["offline"]


def test_otel_bridge_exports_nested_spans(monkeypatch, tmp_path: Path) -> None:
    """An opted-in bridge mirrors spans to the application's OTel provider."""
    otel_trace = pytest.importorskip("opentelemetry.trace")
    sdk = pytest.importorskip("opentelemetry.sdk.trace")
    exporter_module = pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")
    export = pytest.importorskip("opentelemetry.sdk.trace.export")

    provider = sdk.TracerProvider()
    exporter = exporter_module.InMemorySpanExporter()
    provider.add_span_processor(export.SimpleSpanProcessor(exporter))
    monkeypatch.setenv("AIRFRAME_OTEL", "1")
    monkeypatch.setattr(otel_trace, "get_tracer", lambda name: provider.get_tracer(name))
    tracer = AirframeTracer(trace_dir=tmp_path)
    try:
        with tracer.start_span("parent", kind="root"):
            with tracer.start_span("child", kind="tool", attributes={"tool": "lookup"}):
                pass
        spans = {span.name: span for span in exporter.get_finished_spans()}
        assert set(spans) == {"parent", "child"}
        assert spans["child"].parent.span_id == spans["parent"].context.span_id
        assert spans["child"].attributes["airframe.kind"] == "tool"
        assert spans["child"].attributes["tool"] == "lookup"
        assert len(load_trace(tracer.trace_file)) == 2
    finally:
        provider.shutdown()


def test_abandoned_tracer_closes_file_without_resource_warning(
    tmp_path: Path,
) -> None:
    """A tracer dropped without close() must not leak its handle.

    Regression (CI, Python 3.11): unclosed trace files from earlier
    tests were garbage-collected inside a later test's
    catch_warnings block, failing it with a stray ResourceWarning.
    """
    import gc
    import warnings

    tracer = AirframeTracer(trace_dir=tmp_path)
    with tracer.start_span("offline"):
        pass
    trace_file = tracer.trace_file
    # A reference cycle (as harness <-> budget <-> tracer forms)
    # defers collection to the cyclic GC, which is when the
    # unclosed-file warning used to surface in an unrelated test.
    tracer.self_ref = tracer  # type: ignore[attr-defined]
    del tracer
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        gc.collect()
    assert [
        w for w in caught if issubclass(w.category, ResourceWarning)
    ] == []
    assert [span.name for span in load_trace(trace_file)] == ["offline"]


# --------------------------------------------------------------------------
# Section: bugfixes_57_59
# --------------------------------------------------------------------------

SECRET = "SECRET_PII_cust_9999"


def _assert_trace_has_no_values(tracer: AirframeTracer, *values: str) -> None:
    """No argument value in any span's name, error or attributes.

    Parsed structurally: ids and nanosecond timestamps are excluded by
    construction, so a value like "9000" cannot false-positive inside
    an end_ns timestamp the way a raw-file substring search did.
    """
    spans = load_trace(tracer.trace_file)
    assert spans  # trace exists and is parseable
    for span in spans:
        fields = [span.name, span.error or "", repr(span.attributes)]
        for value in values:
            assert all(value not in field for field in fields), (
                f"{value!r} leaked into span {span.name!r}: {fields}"
            )


def _refund_harness(called: list, callback=None, **gate_kwargs) -> Harness:
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)],
        **gate_kwargs,
    )
    harness = Harness(
        allowed_tools=["refund_payment", "delete_customer_record"],
        approval_gate=gate,
        approval_callback=callback or (lambda request: False),
        trace=False,
    )

    @harness.govern
    def refund_payment(
        amount_inr: float, customer_id: str = "cust", amount: float = 0.0
    ) -> str:
        called.append(amount_inr)
        return "ok"

    harness.refund = refund_payment  # type: ignore[attr-defined]
    return harness


# --- #57: numeric bypass -------------------------------------------------

@pytest.mark.parametrize(
    "amount",
    [float("nan"), float("inf"), float("-inf"), -20000.0, "nan", "inf",
     "-20000", "20000"],
)
def test_57_rule_cannot_be_bypassed_numerically(amount) -> None:
    called: list = []
    harness = _refund_harness(called)
    with pytest.raises(GovernanceDenied):
        harness.refund(amount_inr=amount, customer_id=SECRET)
    assert called == []


@pytest.mark.parametrize("amount", [True, False])
def test_57_bool_is_not_an_amount(amount) -> None:
    # bool coerces to 1.0/0.0 in pydantic float fields; either way it
    # must not satisfy a >5000 rule silently *as a large amount*, and
    # a bool amount argument to the gate is never a verified amount.
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
    )
    assert gate.requires_approval(
        "refund_payment", {"amount_inr": amount}
    ) is False
    decision = ApprovalDecision(
        approved=True, approver="m", delegation=Delegation(max_amount=100)
    )
    gate2 = HumanApprovalGate()
    with pytest.raises(Exception):
        gate2.request_approval(
            "refund_payment", lambda r: decision,
            tool_name="refund_payment", arguments={"amount_inr": amount},
        )


def test_57_decoy_and_negative_delegation_ceiling() -> None:
    called: list = []
    approve = lambda r: ApprovalDecision(  # noqa: E731
        approved=True, approver="m",
        delegation=Delegation(max_amount=10000),
    )
    harness = _refund_harness(called, callback=approve)
    for args in (
        {"amount": 1, "amount_inr": 20000},
        {"amount": 1, "amount_inr": -20000},
        {"amount": -20000, "amount_inr": 6000},
    ):
        with pytest.raises(GovernanceDenied) as exc:
            harness.refund(customer_id=SECRET, **args)
        assert exc.value.kind is DenialReason.DELEGATION_CEILING
    assert called == []


def test_57_small_amount_still_executes() -> None:
    called: list = []
    harness = _refund_harness(called)
    assert harness.refund(amount_inr=100, customer_id=SECRET) == "ok"
    assert called == [100.0]


# --- #58: typed params with defaults -------------------------------------

class _Color(str, Enum):
    RED = "red"


def _typed_harness() -> tuple[Harness, dict]:
    harness = Harness(
        allowed_tools=["f_literal", "f_enum", "f_dt", "f_dec", "f_uuid"],
        approval_callback=lambda r: True,
        trace=False,
    )
    fns = {}

    @harness.govern
    def f_literal(mode: Literal["a", "b"] = "a") -> str:
        return mode

    @harness.govern
    def f_enum(color: _Color = _Color.RED) -> _Color:
        return color

    @harness.govern
    def f_dt(when: datetime = datetime(2026, 1, 1, tzinfo=timezone.utc)) -> datetime:
        return when

    @harness.govern
    def f_dec(price: Decimal = Decimal("1.50")) -> Decimal:
        return price

    @harness.govern
    def f_uuid(uid: UUID = UUID(int=1)) -> UUID:
        return uid

    fns = {"f_literal": f_literal, "f_enum": f_enum, "f_dt": f_dt,
           "f_dec": f_dec, "f_uuid": f_uuid}
    return harness, fns


@pytest.mark.parametrize(
    "name,bad",
    [("f_literal", {"mode": "EVIL"}), ("f_enum", {"color": "EVIL"}),
     ("f_dt", {"when": "not-a-date"}), ("f_dec", {"price": "not-dec"}),
     ("f_uuid", {"uid": "not-uuid"})],
)
def test_58_invalid_typed_values_denied(name, bad) -> None:
    _, fns = _typed_harness()
    with pytest.raises(GovernanceDenied) as exc:
        fns[name](**bad)
    assert exc.value.kind is DenialReason.VALIDATION_ERROR
    assert "input_value" not in exc.value.reason


def test_58_defaults_and_valid_values_pass() -> None:
    _, fns = _typed_harness()
    assert fns["f_literal"]() == "a"               # default omitted
    assert fns["f_literal"](mode="b") == "b"
    assert fns["f_enum"]() is _Color.RED
    assert fns["f_enum"](color="red") is _Color.RED
    assert fns["f_dt"](when="2026-06-01T00:00:00Z").year == 2026
    assert fns["f_dec"](price="2.75") == Decimal("2.75")
    assert fns["f_uuid"](uid=str(UUID(int=7))) == UUID(int=7)


# --- #59: no argument values in reasons / traces --------------------------

def test_59_approval_rejection_reason_and_trace_have_no_values(tmp_path) -> None:
    tracer = AirframeTracer(trace_dir=tmp_path)
    harness = Harness(
        allowed_tools=["refund_payment", "delete_customer_record"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
        ),
        approval_callback=lambda r: False,
        tracer=tracer,
    )

    @harness.govern
    def refund_payment(amount_inr: float, customer_id: str) -> str:
        return "ok"

    @harness.govern
    def delete_customer_record(customer_id: str) -> str:
        return "ok"

    for fn, args in (
        (refund_payment, {"amount_inr": 9000, "customer_id": SECRET}),
        (delete_customer_record, {"customer_id": SECRET}),
    ):
        with pytest.raises(GovernanceDenied) as exc:
            fn(**args)
        assert SECRET not in exc.value.reason
        assert "9000" not in exc.value.reason
        # Caller still gets arguments programmatically.
        assert exc.value.arguments["customer_id"] == SECRET
    _assert_trace_has_no_values(tracer, SECRET, "9000")


def test_59_validation_reason_and_check_have_no_input_value(tmp_path) -> None:
    tracer = AirframeTracer(trace_dir=tmp_path)
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_callback=lambda r: True,
        tracer=tracer,
    )

    @harness.govern
    def refund_payment(amount_inr: float, customer_id: str) -> str:
        return "ok"

    bad = {"amount_inr": f"bad-{SECRET}", "customer_id": SECRET}
    with pytest.raises(GovernanceDenied) as exc:
        refund_payment(**bad)
    assert SECRET not in exc.value.reason
    assert "input_value" not in exc.value.reason
    decision = harness.check("refund_payment", bad)
    assert SECRET not in decision.reason
    _assert_trace_has_no_values(tracer, SECRET)


def test_59_nested_argument_values_not_in_trace(tmp_path) -> None:
    class Payload(BaseModel):
        customer_id: str
        note: str = ""

    tracer = AirframeTracer(trace_dir=tmp_path)
    harness = Harness(
        allowed_tools=["delete_customer_record"],
        approval_callback=lambda r: False,
        tracer=tracer,
    )

    @harness.govern
    def delete_customer_record(payload: Payload, tags: list[str]) -> str:
        return "ok"

    with pytest.raises(GovernanceDenied) as exc:
        delete_customer_record(
            payload={"customer_id": SECRET, "note": SECRET},
            tags=[SECRET, "x"],
        )
    assert SECRET not in exc.value.reason
    _assert_trace_has_no_values(tracer, SECRET)


def test_59_execution_error_redacts_argument_values(tmp_path) -> None:
    tracer = AirframeTracer(trace_dir=tmp_path)
    harness = Harness(
        allowed_tools=["charge"],
        approval_callback=lambda r: True,
        tracer=tracer,
    )

    @harness.govern
    def charge(customer_id: str, amount_inr: float) -> str:
        raise RuntimeError(f"gateway rejected {customer_id} for {amount_inr}")

    with pytest.raises(GovernanceDenied) as exc:
        charge(customer_id=SECRET, amount_inr=12345)
    assert SECRET not in exc.value.reason
    assert "12345" not in exc.value.reason
    _assert_trace_has_no_values(tracer, SECRET)


def test_59_no_callback_reason_has_no_values() -> None:
    harness = Harness(
        allowed_tools=["delete_customer_record"], trace=False
    )

    @harness.govern
    def delete_customer_record(customer_id: str) -> str:
        return "ok"

    with pytest.raises(GovernanceDenied) as exc:
        delete_customer_record(customer_id=SECRET)
    assert SECRET not in exc.value.reason
    assert exc.value.kind is DenialReason.APPROVAL_REQUIRED


def test_59_delegation_ceiling_reason_omits_amount_value() -> None:
    called: list = []
    approve = lambda r: ApprovalDecision(  # noqa: E731
        approved=True, approver="m",
        delegation=Delegation(max_amount=10000),
    )
    harness = _refund_harness(called, callback=approve)
    with pytest.raises(GovernanceDenied) as exc:
        harness.refund(amount_inr=20000, customer_id=SECRET)
    assert "20000" not in exc.value.reason
    assert "10000" in exc.value.reason  # threshold is fine


def test_59_async_path_also_redacted() -> None:
    harness = Harness(
        allowed_tools=["delete_customer_record"],
        approval_callback=lambda r: False,
        trace=False,
    )

    @harness.govern
    async def delete_customer_record(customer_id: str) -> str:
        return "ok"

    with pytest.raises(GovernanceDenied) as exc:
        asyncio.run(delete_customer_record(customer_id=SECRET))
    assert SECRET not in exc.value.reason
    assert math.isfinite(1.0)


def test_59_callback_reason_and_guard_details_redacted() -> None:
    from airframe.guards.executable import ExecutableGuard, GuardViolationError

    called: list = []
    reject = lambda r: ApprovalDecision(  # noqa: E731
        approved=False, approver="m", reason=f"not for {SECRET}"
    )
    harness = _refund_harness(called, callback=reject)
    with pytest.raises(GovernanceDenied) as exc:
        harness.refund(amount_inr=9000, customer_id=SECRET)
    assert SECRET not in exc.value.reason

    class Out(BaseModel):
        amount: float

    guard = ExecutableGuard(schema=Out)
    with pytest.raises(GuardViolationError) as gexc:
        guard.validate('{"amount": "bad-' + SECRET + '"}')
    assert SECRET not in str(gexc.value)
    assert SECRET not in str(gexc.value.details)


# --------------------------------------------------------------------------
# Section: issue70_final_trace
# --------------------------------------------------------------------------

runner = CliRunner()


def _span_line(**overrides) -> str:
    span = {
        "trace_id": "abc123",
        "span_id": "0123456789abcdef",
        "parent_span_id": None,
        "name": "tool:refund",
        "kind": "tool",
        "start_ns": 1_700_000_000_000_000_000,
        "end_ns": 1_700_000_000_001_000_000,
        "status": "OK",
        "error": None,
        "attributes": {
            "decision": "DENY",
            "reason_code": "budget_exceeded",
            "tool": "refund",
            "reason": "budget exceeded",
        },
    }
    span.update(overrides)
    return json.dumps(span)


# -- load_trace tolerance -------------------------------------------------


def test_load_trace_skips_truncated_malformed_and_non_utf8(tmp_path: Path):
    trace = tmp_path / "t.jsonl"
    trace.write_bytes(
        _span_line(span_id="a" * 16).encode()
        + b"\n\xff\xfe not utf8\n"
        + b"{not json\n"
        + b'{"trace_id": "truncated", "span_id":'
        + b"\n"
        + _span_line(span_id="b" * 16).encode()
        + b"\n"
    )
    spans = load_trace(trace)
    assert [s.span_id for s in spans] == ["a" * 16, "b" * 16]


def test_load_trace_missing_is_empty(tmp_path: Path):
    assert load_trace(tmp_path / "nope.jsonl") == []


def test_load_trace_and_report_stream_not_read_text(tmp_path, monkeypatch):
    trace = tmp_path / "t.jsonl"
    trace.write_text(_span_line() + "\n", encoding="utf-8")

    def _boom(self, *args, **kwargs):
        raise AssertionError("read_text loads the whole file")

    monkeypatch.setattr(Path, "read_text", _boom)
    assert len(load_trace(trace)) == 1
    assert build_denial_report([trace])["spans"] == 1


# -- report hardening -----------------------------------------------------


@pytest.mark.parametrize(
    "start_ns", [10**30, True, 1.5, -5, "soon", None, float("inf")]
)
def test_report_hostile_start_ns_never_crashes(tmp_path: Path, start_ns):
    trace = tmp_path / "t.jsonl"
    # json can't carry inf portably via dumps default? It emits Infinity,
    # which json.loads accepts back — exactly the hostile case.
    trace.write_text(_span_line(start_ns=start_ns) + "\n", encoding="utf-8")
    report = build_denial_report([trace])
    assert report["spans"] == 1
    assert report["first_span_at"] is None
    assert report["last_span_at"] is None


def test_report_valid_start_ns_survives_hostile_neighbours(tmp_path: Path):
    trace = tmp_path / "t.jsonl"
    trace.write_text(
        _span_line(start_ns=10**30) + "\n" + _span_line() + "\n",
        encoding="utf-8",
    )
    report = build_denial_report([trace])
    assert report["first_span_at"] is not None
    assert report["first_span_at"] == report["last_span_at"]


def test_report_non_utf8_counted_malformed(tmp_path: Path):
    trace = tmp_path / "t.jsonl"
    trace.write_bytes(b"\xff\xfe\xfd\n" + _span_line().encode() + b"\n")
    report = build_denial_report([trace])
    assert report["malformed_lines"] == 1
    assert report["spans"] == 1
    assert report["denials"] == 1


def test_report_missing_paths_surfaced(tmp_path: Path):
    missing = tmp_path / "does-not-exist"
    report = build_denial_report([missing, tmp_path])
    assert report["missing_paths"] == [str(missing)]


def test_report_reason_whitespace_normalised_before_counting(tmp_path: Path):
    trace = tmp_path / "t.jsonl"
    lines = []
    for reason in ("budget exceeded", "  budget   exceeded\n", "budget\texceeded"):
        span = json.loads(_span_line())
        span["attributes"]["reason"] = reason
        lines.append(json.dumps(span))
    trace.write_text("\n".join(lines) + "\n", encoding="utf-8")
    report = build_denial_report([trace])
    assert report["top_denial_reasons"] == [
        {"reason": "budget exceeded", "count": 3}
    ]


def test_report_bounds_tool_and_reason_keys(tmp_path: Path):
    span = json.loads(_span_line())
    span["attributes"]["tool"] = "t" * 100_000
    span["attributes"]["reason"] = "r" * 100_000
    trace = tmp_path / "t.jsonl"
    trace.write_text(json.dumps(span) + "\n", encoding="utf-8")
    report = build_denial_report([trace])
    (tool,) = report["denials_by_tool"]
    assert len(tool) <= MAX_TOOL and "truncated" in tool
    (reason,) = report["top_denial_reasons"]
    assert len(reason["reason"]) <= MAX_REASON
    assert "truncated" in reason["reason"]


# -- CLI ------------------------------------------------------------------


def test_cli_report_empty_dir_exits_1(tmp_path: Path):
    result = runner.invoke(app, ["report", str(tmp_path)])
    assert result.exit_code == 1
    assert "No traces found" in result.stdout
    result_json = runner.invoke(app, ["report", str(tmp_path), "--json"])
    assert result_json.exit_code == 1


def test_cli_report_escapes_rich_markup(tmp_path: Path):
    span = json.loads(_span_line())
    span["attributes"]["tool"] = "[red]FAKE[/red]"
    span["attributes"]["reason"] = "[red]FAKE[/red] denied"
    trace = tmp_path / "t.jsonl"
    trace.write_text(json.dumps(span) + "\n", encoding="utf-8")
    result = runner.invoke(app, ["report", str(trace)])
    assert result.exit_code == 0
    assert "[red]FAKE[/red]" in result.stdout


def test_cli_trace_escapes_markup_and_tolerates_bad_lines(tmp_path: Path):
    span = json.loads(_span_line())
    span["name"] = "tool:[red]FAKE[/red]"
    span["attributes"]["reason"] = "[red]FAKE[/red]"
    trace = tmp_path / "t.jsonl"
    trace.write_bytes(
        b"\xff\xfe garbage\n"
        + json.dumps(span).encode()
        + b'\n{"truncated":'
    )
    result = runner.invoke(app, ["trace", str(trace)])
    assert result.exit_code == 0
    assert "[red]FAKE[/red]" in result.stdout


# -- tracer bounding / status / timestamps --------------------------------


def test_tracer_bounds_agent_controlled_strings(tmp_path: Path):
    tracer = AirframeTracer(trace_dir=tmp_path)
    huge = "x" * 1_000_000
    with tracer.start_span(
        huge, kind="tool", attributes={huge: huge, "tool": huge}
    ) as span:
        span.set_attribute(huge, huge)
    # 1MB in, nowhere near 1MB (let alone 3MB) out.
    assert tracer.trace_file.stat().st_size < 20_000
    (loaded,) = load_trace(tracer.trace_file)
    assert len(loaded.name) <= 512 and "truncated" in loaded.name
    for key, value in loaded.attributes.items():
        assert len(key) <= 256
        assert not isinstance(value, str) or len(value) <= 2048


def test_tracer_bounds_error_string(tmp_path: Path):
    tracer = AirframeTracer(trace_dir=tmp_path)
    with pytest.raises(RuntimeError), tracer.start_span("tool:boom", kind="tool"):
        raise RuntimeError("y" * 1_000_000)
    assert tracer.trace_file.stat().st_size < 20_000
    (loaded,) = load_trace(tracer.trace_file)
    assert loaded.error is not None and len(loaded.error) <= 2048
    assert "truncated" in loaded.error


def test_span_record_tolerant_timestamps():
    base = {"trace_id": "t", "span_id": "s", "name": "n",
            "start_ns": 0, "end_ns": 0}
    for value in (True, 1.9, -5, 10**30, "123", None):
        record = SpanRecord(**{**base, "start_ns": value, "end_ns": value})
        assert record.start_ns >= 0
        assert record.duration_ms >= 0
    huge = SpanRecord(**{**base, "start_ns": 0, "end_ns": 10**400})
    assert huge.duration_ms < float("inf")


@pytest.mark.parametrize(
    "attributes",
    [
        {"decision": "DENY"},
        {"decision": "ALLOW", "reason_code": "execution_error"},
        {"reason_code": "execution_error"},
    ],
)
def test_deny_or_execution_error_span_is_error(tmp_path: Path, attributes):
    tracer = AirframeTracer(trace_dir=tmp_path)
    with tracer.start_span("tool:x", kind="tool") as span:
        # Runner pattern: decision set mid-span, no exception raised.
        for key, value in attributes.items():
            span.set_attribute(key, value)
    (loaded,) = load_trace(tracer.trace_file)
    assert loaded.status == "ERROR"


def test_allow_span_stays_ok(tmp_path: Path):
    tracer = AirframeTracer(trace_dir=tmp_path)
    with tracer.start_span(
        "tool:x", kind="tool", attributes={"decision": "ALLOW"}
    ):
        pass
    (loaded,) = load_trace(tracer.trace_file)
    assert loaded.status == "OK"


# -- tracer write errors / permissions ------------------------------------


class _BrokenHandle:
    closed = False

    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def write(self, _data):
        raise self.exc

    def flush(self):
        raise self.exc

    def fileno(self):
        raise self.exc

    def close(self):
        raise self.exc


@pytest.mark.parametrize("exc", [OSError("disk full"), ValueError("closed")])
def test_record_flush_close_wrap_errors(tmp_path: Path, exc):
    tracer = AirframeTracer(trace_dir=tmp_path)
    record = SpanRecord(
        trace_id=tracer.trace_id, span_id="s" * 16, name="n",
        start_ns=0, end_ns=1,
    )
    tracer._file = _BrokenHandle(exc)  # type: ignore[assignment]
    with pytest.raises(AuditWriteError):
        tracer.record_span(record)
    with pytest.raises(AuditWriteError):
        tracer.flush()
    with pytest.raises(AuditWriteError):
        tracer.close()
    tracer.close()  # handle cleared: idempotent afterwards


def test_closed_handle_write_raises_audit_write_error(tmp_path: Path):
    tracer = AirframeTracer(trace_dir=tmp_path)
    with tracer.start_span("tool:x", kind="tool"):
        pass
    assert tracer._file is not None
    tracer._file.close()  # closed behind the tracer's back
    record = SpanRecord(
        trace_id=tracer.trace_id, span_id="s" * 16, name="n",
        start_ns=0, end_ns=1,
    )
    with pytest.raises(AuditWriteError):
        tracer.record_span(record)
    with pytest.raises(AuditWriteError):
        tracer.flush()
    with pytest.raises(AuditWriteError):
        tracer.close()
    tracer.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_trace_dir_and_file_permissions(tmp_path: Path):
    trace_dir = tmp_path / "nested" / "traces"
    tracer = AirframeTracer(trace_dir=trace_dir)
    with tracer.start_span("tool:x", kind="tool"):
        pass
    tracer.close()
    assert stat.S_IMODE(trace_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(tracer.trace_file.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_existing_dir_kept_and_loose_file_tightened(tmp_path: Path):
    trace_dir = tmp_path / "existing"
    trace_dir.mkdir()
    os.chmod(trace_dir, 0o755)
    tracer = AirframeTracer(trace_dir=trace_dir)
    tracer.trace_file.write_text("", encoding="utf-8")
    os.chmod(tracer.trace_file, 0o644)
    with tracer.start_span("tool:x", kind="tool"):
        pass
    tracer.close()
    # Caller's existing directory is not re-permissioned...
    assert stat.S_IMODE(trace_dir.stat().st_mode) == 0o755
    # ...but the audit file itself is tightened to owner-only.
    assert stat.S_IMODE(tracer.trace_file.stat().st_mode) == 0o600


# --------------------------------------------------------------------------
# Section: wave1_65_51
# --------------------------------------------------------------------------

def _unwritable_tracer(tmp_path: Path) -> AirframeTracer:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    return AirframeTracer(trace_dir=blocker / "traces")


def _harness(tmp_path: Path, audit_policy: AuditPolicy) -> tuple[Harness, list[str]]:
    executed: list[str] = []

    def get_balance(account_id: str) -> dict[str, object]:
        executed.append(account_id)
        return {"balance_inr": 12500}

    harness = Harness(
        allowed_tools=["get_balance"],
        trace=_unwritable_tracer(tmp_path),
        audit_policy=audit_policy,
    )
    harness.wrap(get_balance)
    return harness, executed


# --- #65a audit policy -------------------------------------------------

def test_fail_closed_default_refuses_unwritable_trace(tmp_path: Path) -> None:
    harness, executed = _harness(tmp_path, "fail_closed")
    import asyncio

    with pytest.raises(AuditWriteError):
        asyncio.run(harness.call("get_balance", {"account_id": "acct_1"}))
    assert executed == []


def test_best_effort_executes_despite_unwritable_trace(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    harness, executed = _harness(tmp_path, "best_effort")
    import asyncio

    with caplog.at_level(logging.WARNING, logger="airframe"):
        result = asyncio.run(
            harness.call("get_balance", {"account_id": "acct_1"})
        )
    assert result == {"balance_inr": 12500}
    assert executed == ["acct_1"]
    assert "best_effort" in caplog.text


def test_invalid_audit_policy_rejected() -> None:
    with pytest.raises(ValueError, match="audit_policy"):
        Harness(allowed_tools=[], trace=False, audit_policy="ignore")  # type: ignore[arg-type]


def test_mid_run_write_failure_fail_closed_vs_best_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for policy, should_raise in (("fail_closed", True), ("best_effort", False)):
        tracer = AirframeTracer(trace_dir=tmp_path / policy)
        harness = Harness(
            allowed_tools=["get_balance"], trace=tracer, audit_policy=policy
        )

        def get_balance(account_id: str) -> dict[str, object]:
            return {"balance_inr": 1}

        governed = harness.wrap(get_balance)
        assert governed(account_id="a") == {"balance_inr": 1}

        def boom(record: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(tracer, "record_span", boom)
        if should_raise:
            with pytest.raises(AuditWriteError) as excinfo:
                governed(account_id="a")
            assert excinfo.value.result is not None
            assert excinfo.value.result.success
        else:
            assert governed(account_id="a") == {"balance_inr": 1}
        monkeypatch.undo()


# --- #65c Harness close/flush ------------------------------------------

def test_harness_close_flush_and_context_manager(tmp_path: Path) -> None:
    tracer = AirframeTracer(trace_dir=tmp_path / "traces")
    with Harness(allowed_tools=["get_balance"], trace=tracer) as harness:
        governed = harness.wrap(lambda account_id: {"ok": True},
                                name="get_balance")
        assert governed(account_id="a") == {"ok": True}
        harness.flush()
    harness.close()  # idempotent after __exit__
    assert tracer.trace_file.is_file()
    # Recording after close reopens lazily; harness stays usable.
    assert governed(account_id="a") == {"ok": True}
    harness.close()


def test_harness_close_flush_noop_without_trace() -> None:
    harness = Harness(allowed_tools=[], trace=False)
    harness.flush()
    harness.close()


# --- #65a/e adapters ----------------------------------------------------

class _MockSession:
    def __init__(self) -> None:
        self.executed: list[str] = []

    async def call_tool(self, name: str, arguments: dict) -> dict:
        self.executed.append(name)
        return {"ok": True}


async def test_mcp_adapter_audit_failure_is_denial_not_crash(
    tmp_path: Path,
) -> None:
    session = _MockSession()
    governed = govern_mcp_session(
        session,
        allowed_tools=["get_balance"],
        trace=_unwritable_tracer(tmp_path),
    )
    result = await governed.call_tool("get_balance", {"account_id": "a"})
    text = result["content"][0]["text"] if isinstance(result, dict) else (
        result.content[0].text
    )
    assert "DENIED by Airframe governance [audit_write_failed]" in text
    assert session.executed == []


async def test_mcp_adapter_best_effort_executes(tmp_path: Path) -> None:
    session = _MockSession()
    governed = govern_mcp_session(
        session,
        allowed_tools=["get_balance"],
        trace=_unwritable_tracer(tmp_path),
        audit_policy="best_effort",
    )
    result = await governed.call_tool("get_balance", {"account_id": "a"})
    assert result == {"ok": True}
    assert session.executed == ["get_balance"]


def test_adapter_tracer_kwarg_deprecated(tmp_path: Path) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        govern_mcp_session(
            _MockSession(),
            allowed_tools=["get_balance"],
            tracer=AirframeTracer(trace_dir=tmp_path / "t"),
        )
    assert any(issubclass(w.category, DeprecationWarning) for w in caught)
    with pytest.raises(ValueError, match="only one of trace="):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            govern_mcp_session(
                _MockSession(),
                allowed_tools=["get_balance"],
                trace=False,
                tracer=AirframeTracer(trace_dir=tmp_path / "t2"),
            )


def test_denial_text_kinds() -> None:
    denied = GovernanceDenied("no", kind=DenialReason.NOT_ALLOWLISTED)
    assert denial_text(denied).startswith(
        "DENIED by Airframe governance [not_allowlisted]:"
    )
    audit = AuditWriteError("disk full")
    assert denial_text(audit).startswith(
        "DENIED by Airframe governance [audit_write_failed]:"
    )


# --- #51 denial report --------------------------------------------------

def _write_traces(tmp_path: Path) -> Path:
    tracer = AirframeTracer(trace_dir=tmp_path / "traces")
    harness = Harness(allowed_tools=["get_balance"], trace=tracer)
    governed = harness.wrap(lambda account_id: {"ok": True},
                            name="get_balance")
    harness.wrap(lambda amount_inr: {"ok": True},
                 name="refund_payment")  # registered, not allowlisted
    governed(account_id="a")
    for _ in range(2):
        with pytest.raises(GovernanceDenied):
            import asyncio

            asyncio.run(harness.call("refund_payment", {"amount_inr": 5}))
    harness.close()
    with tracer.trace_file.open("a", encoding="utf-8") as fh:
        fh.write("not json\n")
    return tracer.trace_file


def test_denial_report_aggregates(tmp_path: Path) -> None:
    trace_file = _write_traces(tmp_path)
    report = build_denial_report([trace_file.parent])
    assert report["decisions"] == {"DENY": 2, "ALLOW": 1}
    assert report["denials"] == 2
    assert report["denials_by_kind"] == {"not_allowlisted": 2}
    assert report["denials_by_tool"] == {"refund_payment": 2}
    assert report["top_denial_reasons"][0]["count"] == 2
    assert report["malformed_lines"] == 1
    assert report["first_span_at"] is not None


def test_cli_report_json_and_text(tmp_path: Path) -> None:
    trace_file = _write_traces(tmp_path)
    result = runner.invoke(app, ["report", str(trace_file), "--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["denials_by_kind"] == {"not_allowlisted": 2}

    result = runner.invoke(app, ["report", str(trace_file.parent)])
    assert result.exit_code == 0
    assert "Denials by kind" in result.stdout
    assert "not_allowlisted" in result.stdout


def test_cli_report_missing_path(tmp_path: Path) -> None:
    result = runner.invoke(app, ["report", str(tmp_path / "nope")])
    assert result.exit_code == 1
