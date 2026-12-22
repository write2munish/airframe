"""Audit tracing: durable JSONL spans, optional OpenTelemetry bridge."""

from airframe.telemetry.tracer import (
    AirframeTracer,
    SpanKind,
    SpanRecord,
    SpanStatus,
    build_trace_tree,
    get_active_tracer,
    load_trace,
)

__all__ = [
    "AirframeTracer",
    "SpanKind",
    "SpanRecord",
    "SpanStatus",
    "build_trace_tree",
    "get_active_tracer",
    "load_trace",
]
