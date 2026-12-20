"""Sensors + executable guards: verify agent output in code, not prose.

Run: python examples/sensors_and_guards.py   (0 API keys)

Tier 1 deterministic sensors run first and short-circuit. Guards enforce
payload bounds at the boundary. Custom sensors are one small class.
"""

import asyncio

from pydantic import BaseModel

from airframe import Sensor, SensorPipeline, SensorResult
from airframe.guards.executable import ExecutableGuard, GuardViolationError, PayloadBounds
from airframe.sensors.tier1_deterministic import KeywordSensor, PythonASTSensor, RegexSensor


class Output(BaseModel):
    text: str


class NoSecretsSensor(Sensor):
    """Custom Tier 1 sensor: reject output that leaks a key-shaped string."""

    @property
    def name(self) -> str:
        return "no_secrets"

    @property
    def tier(self) -> int:
        return 1

    async def evaluate(self, candidate, context=None) -> SensorResult:
        leaked = "sk-" in str(candidate)
        return SensorResult(
            sensor_name=self.name, tier=self.tier, passed=not leaked,
            message="secret-shaped string in output" if leaked else "clean",
        )


async def main() -> None:
    pipeline = SensorPipeline([
        PythonASTSensor(),
        KeywordSensor("has_solve", required_keywords=["def solve"]),
        RegexSensor("no_eval", pattern=r"\beval\s*\(", must_match=False),
        NoSecretsSensor(),
    ])
    good = "def solve(x: int) -> int:\n    return x * 2\n"
    bad = "def solve(x):\n    return eval(x)  # sk-live-123\n"
    for label, candidate in [("good", good), ("bad ", bad)]:
        results = await pipeline.run(candidate)
        verdict = "PASS" if all(r.passed for r in results) else "FAIL"
        failed = [r.sensor_name for r in results if not r.passed]
        print(f"{label} {verdict}  failed={failed or '-'}")

    guard = ExecutableGuard(schema=Output, bounds=PayloadBounds(max_bytes=1024))
    try:
        guard.check_bounds("x" * 2048)
    except GuardViolationError as err:
        print(f"guard DENY oversized payload: {err}")


if __name__ == "__main__":
    asyncio.run(main())
