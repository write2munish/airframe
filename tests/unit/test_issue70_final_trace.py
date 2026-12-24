"""Issue #70 final round: trace/report/CLI hardening.

Truncated/malformed/non-UTF8 trace lines, hostile timestamps,
reason fragmentation, rich-markup injection via tool names, bounded
agent-controlled span strings, trace file permissions, wrapped
audit-write errors, and DENY/execution_error span status.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from airframe.cli import app
from airframe.governance.errors import AuditWriteError
from airframe.report import MAX_REASON, MAX_TOOL, build_denial_report
from airframe.telemetry import AirframeTracer, SpanRecord, load_trace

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
