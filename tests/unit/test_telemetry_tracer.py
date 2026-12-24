"""Unit tests for hierarchical W3C-compatible JSONL tracing (FR-14)."""

from __future__ import annotations

import asyncio
import builtins
from pathlib import Path

import pytest

from airframe.telemetry import (
    AirframeTracer,
    SpanRecord,
    build_trace_tree,
    get_active_tracer,
    load_trace,
)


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
