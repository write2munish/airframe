"""Wave 1: #65 residual hardening + #51 denial report."""

from __future__ import annotations

import json
import logging
import warnings
from pathlib import Path

import pytest
from typer.testing import CliRunner

from airframe import (
    AuditPolicy,
    AuditWriteError,
    DenialReason,
    GovernanceDenied,
    Harness,
)
from airframe.cli import app
from airframe.harness import denial_text
from airframe.integrations.mcp import govern_mcp_session
from airframe.report import build_denial_report
from airframe.telemetry import AirframeTracer

runner = CliRunner()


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
