"""Schema sensor: Tier 1 adapter over ExecutableGuard.

One implementation of bounds+JSON-extraction+schema validation lives
in ``airframe.guards.ExecutableGuard``; this sensor only renders its
verdict as a SensorResult for pipeline evaluation.
"""

from __future__ import annotations

from typing import Any, Generic, TypeVar

from pydantic import BaseModel

from airframe.guards.executable import ExecutableGuard, GuardViolationError, PayloadBounds
from airframe.sensors.base import Sensor, SensorResult

T = TypeVar("T", bound=BaseModel)


class SchemaSensor(Sensor, Generic[T]):
    """Tier 1 deterministic sensor validating output against a schema."""

    def __init__(
        self, schema: type[T], bounds: PayloadBounds | None = None
    ) -> None:
        self.schema = schema
        self.bounds = bounds
        self._guard = ExecutableGuard(schema=schema, bounds=bounds)

    @property
    def name(self) -> str:
        return f"SchemaSensor[{self.schema.__name__}]"

    @property
    def tier(self) -> int:
        return 1

    async def evaluate(
        self, candidate: Any, context: dict[str, Any] | None = None
    ) -> SensorResult:
        if isinstance(candidate, self.schema):
            return SensorResult(
                sensor_name=self.name, tier=1, passed=True,
                message=f"Valid instance of {self.schema.__name__}",
                diagnostics={"data": candidate.model_dump()},
            )
        try:
            validated = self._guard.validate(str(candidate))
        except GuardViolationError as err:
            return SensorResult(
                sensor_name=self.name, tier=1, passed=False,
                message=f"Schema validation failed [{err.guard_name}]: {err.message}",
                diagnostics=err.details,
            )
        return SensorResult(
            sensor_name=self.name, tier=1, passed=True,
            message=f"Output conforms to {self.schema.__name__}",
            diagnostics={"data": validated.model_dump()},
        )
