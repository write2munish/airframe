"""Issue #70 round 3b: guards/sensors, stall, budget typo, async/wrap,
trace path, CLI newest, misc smaller findings."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from airframe import GovernanceDenied, GovernanceError, Harness, StallDetector
from airframe.governance.budget import Budget
from airframe.guards import ExecutableGuard, GuardViolationError, PayloadBounds
from airframe.sensors import (
    ExitCodeSensor,
    KeywordSensor,
    ModelJudgeSensor,
    PythonASTSensor,
    SensorPipeline,
)
from airframe.sensors.schema import SchemaSensor
from airframe.sensors.tier3_judge import JudgeRubric, JudgeVerdict, RubricCriterion
from airframe.telemetry import AirframeTracer


class _Out(BaseModel):
    query: str


def test_guard_unicode_escape_bypass() -> None:
    guard = ExecutableGuard(
        schema=_Out,
        bounds=PayloadBounds(forbidden_substrings=["DROP TABLE"]),
    )
    with pytest.raises(GuardViolationError):
        guard.validate('{"query": "\\u0044ROP TABLE users"}')
    guard2 = ExecutableGuard(
        schema=_Out,
        bounds=PayloadBounds(forbidden_patterns=[r"DROP\s+TABLE"]),
    )
    with pytest.raises(GuardViolationError):
        guard2.validate('{"query": "\\u0044ROP TABLE users"}')
    assert guard.validate('{"query": "select 1"}').query == "select 1"


async def test_schema_sensor_instance_bounds_checked() -> None:
    sensor = SchemaSensor(
        schema=_Out,
        bounds=PayloadBounds(forbidden_substrings=["DROP TABLE"]),
    )
    bad = await sensor.evaluate(_Out(query="DROP TABLE users"))
    assert not bad.passed
    good = await sensor.evaluate(_Out(query="select 1"))
    assert good.passed
    # model_construct bypass is revalidated.
    invalid = _Out.model_construct(query=123)
    assert not (await sensor.evaluate(invalid)).passed


def test_stall_alternating_and_varying() -> None:
    # Per-tool scope (#70 round 6): alternating tools do not share
    # a streak; varying arguments on one tool still trip it.
    detector = StallDetector(stall_threshold=3)
    detector.record_attempt("a:1", success=False)
    detector.record_attempt("b:1", success=False)
    detector.record_attempt("a:2", success=False)
    with pytest.raises(Exception, match="stalled"):
        detector.record_attempt("a:3", success=False)
    detector2 = StallDetector(stall_threshold=3)
    detector2.record_attempt("t:1", success=False)
    detector2.record_attempt("t:2", success=False)
    detector2.record_attempt("t:3", success=True)  # resets
    detector2.record_attempt("t:4", success=False)
    detector2.record_attempt("t:5", success=False)


def test_budget_typo_raises() -> None:
    with pytest.raises(ValidationError):
        Budget(max_cost=1.0)  # type: ignore[call-arg]
    assert Budget(max_cost_usd=1.0).max_cost_usd == 1.0
    assert Budget(max_budget_usd=2.0).max_cost_usd == 2.0  # type: ignore[call-arg]


def test_async_callable_and_sync_returning_coroutine() -> None:
    harness = Harness(allowed_tools=["a", "b"], trace=False)
    ran: list[str] = []

    class AsyncTool:
        async def __call__(self, x: int) -> int:
            ran.append("async")
            return x + 1

    assert asyncio.run(harness.wrap(AsyncTool(), name="a")(1)) == 2

    async def coro() -> int:
        ran.append("coro")
        return 42

    @harness.govern
    def b() -> Any:
        return coro()

    assert b() == 42
    assert ran == ["async", "coro"]


def test_wrap_args_kwargs() -> None:
    harness = Harness(allowed_tools=["c", "d", "e"], trace=False)

    @harness.govern
    def c(*args: int, scale: int = 1) -> int:
        return sum(args) * scale

    assert c(1, 2, 3, scale=2) == 12

    @harness.govern
    def d(**kwargs: Any) -> dict[str, Any]:
        return kwargs

    assert d(amount=5, x=1) == {"amount": 5, "x": 1}

    @harness.govern
    def e(a: int, *args: int, **kwargs: Any) -> tuple[Any, Any, Any]:
        return a, args, kwargs

    assert e(1, 2, 3, k=4) == (1, (2, 3), {"k": 4})


def test_trace_id_path_escape_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        AirframeTracer(trace_dir=tmp_path, trace_id="../escape")
    with pytest.raises(ValueError):
        AirframeTracer(trace_dir=tmp_path, trace_id="a/b")
    tracer = AirframeTracer(trace_dir=tmp_path, trace_id="ok-1.2")
    assert tracer.trace_file.parent == tmp_path.resolve()


def test_cli_trace_picks_newest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from airframe.cli import app
    from airframe.telemetry import SpanRecord

    trace_dir = tmp_path / ".airframe" / "traces"
    trace_dir.mkdir(parents=True)
    now = time.time_ns()
    for name, mtime in (("zzzz", now - 10_000_000_000), ("aaaa", now)):
        record = SpanRecord(
            trace_id=name, span_id="s1", name=f"tool:{name}",
            start_ns=now, end_ns=now + 1,
        )
        path = trace_dir / f"{name}.jsonl"
        path.write_text(record.model_dump_json() + "\n")
        os.utime(path, ns=(mtime, mtime))
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["trace"])
    assert result.exit_code == 0, result.output
    assert "aaaa" in result.output
    assert "zzzz" not in result.output


async def test_smaller_sensors() -> None:
    assert not (await ExitCodeSensor().evaluate(False)).passed
    assert not (await ExitCodeSensor().evaluate({"exit_code": False})).passed
    assert (await ExitCodeSensor().evaluate(0)).passed
    with pytest.raises(ValueError, match="required_keywords"):
        KeywordSensor("k", "status")  # type: ignore[arg-type]
    deep = "x = " + "(" * 5000 + "1" + ")" * 5000
    result = await PythonASTSensor().evaluate(deep)
    assert not result.passed  # RecursionError rendered, not raised


async def test_pipeline_blames_failed_sensor() -> None:
    from airframe.sensors.base import Sensor, SensorResult

    class Judge(Sensor):
        @property
        def name(self) -> str:
            return "judge"

        @property
        def tier(self) -> int:
            return 3

        async def evaluate(
            self, candidate: Any, context: Any = None
        ) -> SensorResult:
            return SensorResult(sensor_name="judge", tier=3, passed=True,
                                message="ok")

    pipeline = SensorPipeline([
        KeywordSensor("first_ok", ["hello"]),
        KeywordSensor("second_bad", ["missing"]),
        Judge(),
    ])
    results = await pipeline.run("hello world")
    skipped = [r for r in results if r.diagnostics.get("skipped")]
    assert skipped and "second_bad" in skipped[0].message


async def test_judge_no_usage_and_non_json_context() -> None:
    class Adapter:
        async def invoke_contract(self, prompt: str, schema: type,
                                  **kwargs: Any) -> tuple[Any, Any]:
            verdict = JudgeVerdict(score=0.9, passed=True, reasoning="good")
            return verdict, object()  # no .usage

    rubric = JudgeRubric(
        rubric_id="r", description="d",
        criteria=[RubricCriterion(name="c", description="c")],
    )
    sensor = ModelJudgeSensor("judge", Adapter(), rubric)  # type: ignore[arg-type]
    result = await sensor.evaluate(
        "candidate", context={"tags": {"a", "b"}, "obj": object()})
    assert result.passed
    assert result.diagnostics["judge_tokens"] is None


def test_governance_denied_subclass_and_py_typed() -> None:
    assert issubclass(GovernanceDenied, GovernanceError)
    import airframe

    assert (Path(airframe.__file__).parent / "py.typed").is_file()
