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
        self._guard = ExecutableGuard(schema=schema, bounds=bounds)
        # The guard deep-copied the caller's bounds; expose that
        # copy (single source of truth) rather than the caller's
        # object, so external mutation cannot widen this sensor.
        self.bounds = self._guard.bounds

    @property
    def name(self) -> str:
        return f"SchemaSensor[{self.schema.__name__}]"

    @property
    def tier(self) -> int:
        return 1

    async def evaluate(
        self, candidate: Any, context: dict[str, Any] | None = None
    ) -> SensorResult:
        if isinstance(candidate, self.schema) or isinstance(candidate, dict):
            # A model instance is not a free pass: bounds still
            # apply (forbidden content, size), and revalidation
            # catches model_construct bypasses.
            try:
                data = (
                    candidate.model_dump()
                    if isinstance(candidate, self.schema)
                    else dict(candidate)
                )
                validated = self.schema.model_validate(data)
                self._guard.check_bounds(validated.model_dump_json())
            except GuardViolationError as err:
                return SensorResult(
                    sensor_name=self.name, tier=1, passed=False,
                    message=(
                        f"Schema validation failed [{err.guard_name}]: "
                        f"{err.message}"
                    ),
                    diagnostics=dict(err.details),
                )
            except Exception as err:
                return SensorResult(
                    sensor_name=self.name, tier=1, passed=False,
                    message=f"Schema validation failed: {type(err).__name__}",
                    diagnostics={},
                )
            return SensorResult(
                sensor_name=self.name, tier=1, passed=True,
                message=f"Valid instance of {self.schema.__name__}",
                diagnostics={"data": validated.model_dump()},
            )
        if isinstance(candidate, (bytes, bytearray)):
            candidate = bytes(candidate).decode("utf-8", errors="replace")
        if not isinstance(candidate, str):
            # Fail gracefully: str()-coercing a list/int/None could
            # manufacture a payload the agent never produced (and
            # str(huge_int) crashes outright).
            return SensorResult(
                sensor_name=self.name, tier=1, passed=False,
                message=(
                    "Schema validation failed: candidate must be "
                    "text, a dict, or a "
                    f"{self.schema.__name__} instance, got "
                    f"{type(candidate).__name__}"
                ),
                diagnostics={"candidate_type": type(candidate).__name__},
            )
        try:
            validated = self._guard.validate(candidate)
        except GuardViolationError as err:
            return SensorResult(
                sensor_name=self.name, tier=1, passed=False,
                message=f"Schema validation failed [{err.guard_name}]: {err.message}",
                diagnostics=dict(err.details),
            )
        except Exception as err:
            return SensorResult(
                sensor_name=self.name, tier=1, passed=False,
                message=f"Schema validation failed: {type(err).__name__}",
                diagnostics={},
            )
        return SensorResult(
            sensor_name=self.name, tier=1, passed=True,
            message=f"Output conforms to {self.schema.__name__}",
            diagnostics={"data": validated.model_dump()},
        )
