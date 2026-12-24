"""Tier 1: Fast, deterministic, zero-cost sensors (syntax, regex, exit codes, keywords)."""

from __future__ import annotations

import ast
import math
import re
from typing import Any

from airframe.governance.errors import safe_str, validate_str_collection
from airframe.sensors.base import Sensor, SensorResult


def _candidate_text(candidate: Any) -> str | None:
    """Text form of a candidate, or None if it is not text-like.

    Bytes decode (replacing undecodable bytes); plain scalars use
    ``safe_str`` (huge ints cannot crash); containers/None/objects
    return None so callers fail closed instead of matching against
    a ``repr`` the agent never produced.
    """
    if isinstance(candidate, str):
        return candidate
    if isinstance(candidate, (bytes, bytearray)):
        return bytes(candidate).decode("utf-8", errors="replace")
    if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
        return safe_str(candidate)
    return None


def _not_text(sensor: Sensor, candidate: Any) -> SensorResult:
    return SensorResult(
        sensor_name=sensor.name,
        tier=sensor.tier,
        passed=False,
        message=(
            "Candidate must be text, got "
            f"{type(candidate).__name__}."
        ),
        diagnostics={"candidate_type": type(candidate).__name__},
    )


class PythonASTSensor(Sensor):
    """Verifies that generated code compiles into a valid Python Abstract Syntax Tree."""

    def __init__(self, name: str = "python_ast_validator") -> None:
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    @property
    def tier(self) -> int:
        return 1

    async def evaluate(self, candidate: Any, context: dict[str, Any] | None = None) -> SensorResult:
        if not isinstance(candidate, (str, bytes, bytearray)):
            return _not_text(self, candidate)
        # ast.parse accepts bytes natively (honouring encoding
        # declarations); str passes through unchanged.
        code = bytes(candidate) if isinstance(
            candidate, (bytes, bytearray)) else candidate
        try:
            ast.parse(code)
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=True,
                message="Code successfully parsed into valid Python AST.",
            )
        except (SyntaxError, MemoryError, RecursionError, ValueError) as err:
            if not isinstance(err, SyntaxError):
                return SensorResult(
                    sensor_name=self.name,
                    tier=self.tier,
                    passed=False,
                    message=f"Code could not be parsed: {type(err).__name__}",
                    diagnostics={"error": type(err).__name__},
                )
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=False,
                message=f"SyntaxError on line {err.lineno}: {err.msg}",
                diagnostics={"line": err.lineno, "offset": err.offset, "text": err.text},
            )


class RegexSensor(Sensor):
    """Enforces that candidate text matches required patterns or does not match forbidden patterns."""

    def __init__(
        self,
        name: str,
        pattern: str,
        must_match: bool = True,
        flags: int = 0,
    ) -> None:
        if not isinstance(pattern, str) or not pattern:
            raise ValueError(
                "pattern must be a non-empty string (an empty "
                f"pattern matches everything), got {pattern!r}"
            )
        if isinstance(flags, bool) or not isinstance(flags, int):
            raise ValueError(f"flags must be an int, got {flags!r}")
        try:
            # Compile at construction: an invalid pattern is a
            # configuration error now, not a crash at evaluate time.
            self._compiled = re.compile(pattern, flags)
        except re.error as exc:
            raise ValueError(
                f"invalid regex pattern {pattern!r}: {exc}"
            ) from exc
        self._name = name
        self.pattern = pattern
        self.must_match = must_match
        self.flags = flags

    @property
    def name(self) -> str:
        return self._name

    @property
    def tier(self) -> int:
        return 1

    async def evaluate(self, candidate: Any, context: dict[str, Any] | None = None) -> SensorResult:
        text = _candidate_text(candidate)
        if text is None:
            return _not_text(self, candidate)
        matched = bool(self._compiled.search(text))

        if self.must_match and matched:
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=True,
                message=f"Pattern '{self.pattern}' matched.",
            )
        elif self.must_match and not matched:
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=False,
                message=f"Required pattern '{self.pattern}' was not found in candidate output.",
                diagnostics={"pattern": self.pattern},
            )
        elif not self.must_match and matched:
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=False,
                message=f"Forbidden pattern '{self.pattern}' was found in candidate output.",
                diagnostics={"pattern": self.pattern},
            )
        else:
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=True,
                message=f"Forbidden pattern '{self.pattern}' was correctly absent.",
            )


class KeywordSensor(Sensor):
    """Ensures mandatory keywords are present in output text."""

    def __init__(self, name: str, required_keywords: list[str], case_sensitive: bool = False) -> None:
        self._name = name
        # Bare string would iterate characters as keywords; an
        # empty list would pass every candidate.
        self.required_keywords = list(validate_str_collection(
            required_keywords, "required_keywords", allow_empty=False
        ))
        self.case_sensitive = case_sensitive

    @property
    def name(self) -> str:
        return self._name

    @property
    def tier(self) -> int:
        return 1

    async def evaluate(self, candidate: Any, context: dict[str, Any] | None = None) -> SensorResult:
        raw = _candidate_text(candidate)
        if raw is None:
            return _not_text(self, candidate)
        text = raw if self.case_sensitive else raw.lower()
        missing = [
            kw for kw in self.required_keywords
            if (kw if self.case_sensitive else kw.lower()) not in text
        ]

        if not missing:
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=True,
                message="All required keywords are present.",
            )
        return SensorResult(
            sensor_name=self.name,
            tier=self.tier,
            passed=False,
            message=f"Missing required keywords: {missing}",
            diagnostics={"missing_keywords": missing},
        )


class ExitCodeSensor(Sensor):
    """Asserts that a command or process execution returned exit code 0."""

    def __init__(self, name: str = "exit_code_zero") -> None:
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    @property
    def tier(self) -> int:
        return 1

    async def evaluate(self, candidate: Any, context: dict[str, Any] | None = None) -> SensorResult:
        # Candidate can be an int or a dict with 'exit_code'.
        # bool is not an exit code: False == 0 must not pass.
        raw_code = candidate.get("exit_code", -1) if isinstance(
            candidate, dict) else candidate
        if isinstance(raw_code, bool):
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=False,
                message="Boolean is not an exit code.",
                diagnostics={"exit_code": raw_code},
            )
        def _unparseable() -> SensorResult:
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=False,
                # safe_str + truncation: huge ints/strings must
                # not crash or flood the message.
                message=(
                    "Candidate value "
                    f"'{safe_str(raw_code)[:80]}' cannot be parsed "
                    "as an exit code."
                ),
                diagnostics={"candidate_type": type(raw_code).__name__},
            )

        exit_code: int
        if isinstance(raw_code, int):
            exit_code = raw_code
        elif isinstance(raw_code, float):
            if not math.isfinite(raw_code) or not raw_code.is_integer():
                return _unparseable()
            exit_code = int(raw_code)
        elif isinstance(raw_code, (str, bytes, bytearray)):
            text = _candidate_text(raw_code)
            assert text is not None
            text = text.strip()
            # Reject "0.0"/"1e3"/huge digit strings without ever
            # converting an unbounded int.
            if not re.fullmatch(r"[+-]?\d+", text):
                return _unparseable()
            digits = text.lstrip("+-").lstrip("0") or "0"
            if len(digits) > 18:
                return SensorResult(
                    sensor_name=self.name,
                    tier=self.tier,
                    passed=False,
                    message=(
                        "Process exited with non-zero failure code "
                        f"({len(digits)} digits)."
                    ),
                    diagnostics={"exit_code_digits": len(digits)},
                )
            exit_code = int(text)
        else:
            return _unparseable()

        if exit_code == 0:
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=True,
                message="Process exited successfully with code 0.",
            )
        # Huge ints: rendering/serialising them can crash on the
        # int-max-digits limit; report magnitude instead.
        if exit_code.bit_length() > 63:
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=False,
                message=(
                    "Process exited with non-zero failure code "
                    f"({exit_code.bit_length()} bits)."
                ),
                diagnostics={"exit_code_bits": exit_code.bit_length()},
            )
        return SensorResult(
            sensor_name=self.name,
            tier=self.tier,
            passed=False,
            message=f"Process exited with non-zero failure code: {exit_code}.",
            diagnostics={"exit_code": exit_code},
        )
