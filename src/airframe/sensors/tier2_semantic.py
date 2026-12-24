"""Tier 2: Semantic, functional, and tool-invocation validation sensors."""

from __future__ import annotations

import math
import re
from typing import Any

from airframe.governance.errors import safe_str, validate_str_collection
from airframe.sensors.base import Sensor, SensorResult


class ToolCallValidatorSensor(Sensor):
    """Validates that a tool call was chosen from allowed tools with required arguments."""

    def __init__(
        self,
        name: str = "tool_call_validator",
        allowed_tools: list[str] | None = None,
        required_params: dict[str, list[str]] | None = None,
    ) -> None:
        self._name = name
        self.allowed_tools = (
            None if allowed_tools is None else list(
                validate_str_collection(allowed_tools, "allowed_tools")
            )
        )
        if required_params is not None and not isinstance(
            required_params, dict
        ):
            raise ValueError(
                "required_params must be a dict of "
                f"tool -> [param, ...], got {type(required_params).__name__}"
            )
        # Copy dict and each list, rejecting bare-string values
        # ({"pay": "amount"} would check each character as a
        # required argument and pass on substring presence).
        self.required_params: dict[str, list[str]] = {}
        for tool, params in (required_params or {}).items():
            if not isinstance(tool, str) or not tool.strip():
                raise ValueError(
                    f"required_params keys must be non-empty strings, got {tool!r}"
                )
            self.required_params[tool] = list(validate_str_collection(
                params, f"required_params[{tool!r}]"
            ))

    @property
    def name(self) -> str:
        return self._name

    @property
    def tier(self) -> int:
        return 2

    async def evaluate(self, candidate: Any, context: dict[str, Any] | None = None) -> SensorResult:
        # Candidate should be a dict representing a tool call: {"tool_name": str, "arguments": dict}
        if not isinstance(candidate, dict):
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=False,
                message=f"Candidate tool call must be a dict, got {type(candidate).__name__}.",
            )

        tool_name = candidate.get("tool_name") or candidate.get("name")
        # Distinguish absent from present-but-wrong-type: a string
        # "arguments" would substring-match required param names.
        if "arguments" in candidate:
            arguments = candidate["arguments"]
        elif "args" in candidate:
            arguments = candidate["args"]
        else:
            arguments = {}
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=False,
                message=(
                    "Tool call 'arguments' must be a dict, got "
                    f"{type(arguments).__name__}."
                ),
                diagnostics={"arguments_type": type(arguments).__name__},
            )
        arguments = dict(arguments)

        if not isinstance(tool_name, str) or not tool_name:
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=False,
                message="Tool call missing 'tool_name' or 'name' field.",
            )

        if self.allowed_tools is not None and tool_name not in self.allowed_tools:
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=False,
                message=f"Disallowed tool '{tool_name}' invoked. Allowed: {self.allowed_tools}",
                diagnostics={"tool_name": tool_name, "allowed_tools": list(self.allowed_tools)},
            )

        # Check required params
        if tool_name in self.required_params:
            missing_args = [
                arg for arg in self.required_params[tool_name]
                if arg not in arguments
            ]
            if missing_args:
                return SensorResult(
                    sensor_name=self.name,
                    tier=self.tier,
                    passed=False,
                    message=f"Tool '{tool_name}' missing required arguments: {missing_args}",
                    diagnostics={"tool_name": tool_name, "missing_args": missing_args},
                )

        return SensorResult(
            sensor_name=self.name,
            tier=self.tier,
            passed=True,
            message=f"Tool call '{tool_name}' successfully validated.",
            diagnostics={"tool_name": tool_name, "arguments": arguments},
        )


class TokenOverlapSensor(Sensor):
    """Computes token Jaccard similarity against a golden reference string."""

    def __init__(
        self,
        name: str = "token_overlap_sensor",
        min_similarity: float = 0.5,
    ) -> None:
        if isinstance(min_similarity, bool) or not isinstance(
            min_similarity, (int, float)
        ) or not math.isfinite(min_similarity) or not (
            0.0 <= min_similarity <= 1.0
        ):
            raise ValueError(
                "min_similarity must be a number between 0 and 1, "
                f"got {min_similarity!r}"
            )
        self._name = name
        self.min_similarity = float(min_similarity)

    @property
    def name(self) -> str:
        return self._name

    @property
    def tier(self) -> int:
        return 2

    def _tokenize(self, text: str) -> set[str]:
        return set(re.findall(r"\w+", text.lower()))

    async def evaluate(self, candidate: Any, context: dict[str, Any] | None = None) -> SensorResult:
        if context is not None and not isinstance(context, dict):
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=False,
                message=(
                    "Evaluation context must be a dict, got "
                    f"{type(context).__name__}."
                ),
            )
        context = context or {}
        reference = context.get("reference") or context.get("golden")
        if reference is None or (
            isinstance(reference, str) and not reference
        ):
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=False,
                message="Missing 'reference' or 'golden' in evaluation context for token overlap.",
            )

        def _text(value: Any) -> str:
            if isinstance(value, (bytes, bytearray)):
                return bytes(value).decode("utf-8", errors="replace")
            return safe_str(value)

        candidate_tokens = self._tokenize(_text(candidate))
        reference_tokens = self._tokenize(_text(reference))

        if not reference_tokens and not candidate_tokens:
            similarity = 1.0
        elif not reference_tokens or not candidate_tokens:
            similarity = 0.0
        else:
            intersection = candidate_tokens.intersection(reference_tokens)
            union = candidate_tokens.union(reference_tokens)
            similarity = len(intersection) / len(union)

        passed = similarity >= self.min_similarity
        return SensorResult(
            sensor_name=self.name,
            tier=self.tier,
            passed=passed,
            message=(
                f"Similarity score {similarity:.2f} "
                f"({'passed' if passed else 'failed'} threshold {self.min_similarity:.2f})."
            ),
            diagnostics={"similarity": round(similarity, 3), "threshold": self.min_similarity},
        )
