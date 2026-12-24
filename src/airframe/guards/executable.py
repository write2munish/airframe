"""Executable guards for programmatic boundary and contract enforcement."""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field, ValidationError, field_validator

from airframe.governance.errors import format_validation_error
from airframe.guards.json_payload import extract_json_payload

T = TypeVar("T", bound=BaseModel)


class GuardViolationError(ValueError):
    """Raised when an executable guard boundary is breached."""

    def __init__(self, guard_name: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"[{guard_name}] {message}")
        self.guard_name = guard_name
        self.message = message
        # Copy: caller mutation must not rewrite the raised error.
        self.details = dict(details) if details else {}


class PayloadBounds(BaseModel):
    """Hard physical limits on model output payload."""

    max_bytes: int | None = Field(default=None, ge=0, description="Max byte size of output.")
    max_lines: int | None = Field(default=None, ge=0, description="Max line count of output.")
    forbidden_substrings: list[str] = Field(
        default_factory=list, description="Substrings strictly banned from the output."
    )
    forbidden_patterns: list[str] = Field(
        default_factory=list, description="Regex patterns strictly banned from the output."
    )

    @field_validator("forbidden_substrings", "forbidden_patterns", mode="before")
    @classmethod
    def _reject_bare_string(cls, value: Any) -> Any:
        # A bare string would iterate characters as separate bans.
        if isinstance(value, (str, bytes)):
            raise ValueError(
                "forbidden substrings/patterns must be a list of "
                f"strings, not a single string; did you mean [{value!r}]?"
            )
        return value

    @field_validator("forbidden_substrings")
    @classmethod
    def _validate_substrings(cls, value: list[str]) -> list[str]:
        for item in value:
            if not item:
                raise ValueError(
                    "forbidden_substrings entries must be non-empty "
                    "(an empty substring matches every payload)"
                )
        return list(value)

    @field_validator("forbidden_patterns")
    @classmethod
    def _validate_patterns(cls, value: list[str]) -> list[str]:
        for item in value:
            if not item:
                raise ValueError(
                    "forbidden_patterns entries must be non-empty "
                    "(an empty pattern matches every payload)"
                )
            try:
                re.compile(item)
            except re.error as exc:
                raise ValueError(
                    f"invalid forbidden pattern {item!r}: {exc}"
                ) from exc
        return list(value)


def _decoded_variants(raw_text: str) -> list[str]:
    """Raw text plus decoded forms forbidden checks must also see.

    ``\u0044ROP TABLE`` in a JSON string is ``DROP TABLE`` after
    parsing; checking only raw text lets the escape bypass banned
    substrings/patterns. NFKC folds fullwidth lookalikes too.
    """
    variants = [raw_text]

    def add(text: str) -> None:
        if text and text not in variants:
            variants.append(text)

    add(unicodedata.normalize("NFKC", raw_text))
    unescaped = re.sub(
        r"\\u([0-9a-fA-F]{4})",
        lambda m: chr(int(m.group(1), 16)),
        raw_text,
    )
    unescaped = re.sub(
        r"\\x([0-9a-fA-F]{2})",
        lambda m: chr(int(m.group(1), 16)),
        unescaped,
    )
    add(unescaped)
    add(unicodedata.normalize("NFKC", unescaped))
    try:
        parsed = json.loads(extract_json_payload(raw_text))
    except Exception:
        parsed = None
    if parsed is not None:
        strings: list[str] = []
        stack = [parsed]
        while stack:
            item = stack.pop()
            if isinstance(item, str):
                strings.append(item)
            elif isinstance(item, dict):
                stack.extend(item.keys())
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
        if strings:
            add("\n".join(strings))
            add(unicodedata.normalize("NFKC", "\n".join(strings)))
    return variants


class ExecutableGuard(Generic[T]):
    """Enforces programmatic boundaries and Pydantic schema validation on raw model output."""

    def __init__(self, schema: type[T], bounds: PayloadBounds | None = None) -> None:
        self.schema = schema
        # Deep copy: mutating the caller's bounds (or its lists)
        # afterwards must not silently widen/narrow this guard.
        self.bounds = (
            bounds.model_copy(deep=True) if bounds is not None
            else PayloadBounds()
        )

    @staticmethod
    def _as_text(raw_text: Any) -> str:
        if isinstance(raw_text, str):
            return raw_text
        if isinstance(raw_text, (bytes, bytearray)):
            return bytes(raw_text).decode("utf-8", errors="replace")
        raise GuardViolationError(
            guard_name="PayloadBounds.Type",
            message=(
                "Payload must be text, got "
                f"{type(raw_text).__name__}."
            ),
            details={"actual_type": type(raw_text).__name__},
        )

    def check_bounds(self, raw_text: str) -> None:
        """Validate raw text against physical payload bounds."""
        raw_text = self._as_text(raw_text)
        # 1. Byte size check. A lone surrogate (agent-supplied
        # "\ud800") is not encodable UTF-8: fail closed as a guard
        # violation, never a raw UnicodeEncodeError (#70 round 6).
        try:
            byte_len = len(raw_text.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise GuardViolationError(
                guard_name="PayloadBounds.Encoding",
                message="Payload is not valid UTF-8 text (lone surrogate).",
                details={"encoding_error": str(exc)},
            ) from exc
        if self.bounds.max_bytes is not None and byte_len > self.bounds.max_bytes:
            raise GuardViolationError(
                guard_name="PayloadBounds.MaxBytes",
                message=f"Payload size {byte_len}B exceeds ceiling of {self.bounds.max_bytes}B.",
                details={"actual_bytes": byte_len, "max_bytes": self.bounds.max_bytes},
            )

        # 2. Line count check
        line_count = len(raw_text.splitlines())
        if self.bounds.max_lines is not None and line_count > self.bounds.max_lines:
            raise GuardViolationError(
                guard_name="PayloadBounds.MaxLines",
                message=f"Payload lines ({line_count}) exceeds ceiling of {self.bounds.max_lines}.",
                details={"actual_lines": line_count, "max_lines": self.bounds.max_lines},
            )

        # 3. Forbidden substrings (raw + decoded variants: a
        # unicode-escaped banned phrase is still banned)
        variants = _decoded_variants(raw_text)
        for sub in self.bounds.forbidden_substrings:
            if any(sub in variant for variant in variants):
                raise GuardViolationError(
                    guard_name="PayloadBounds.ForbiddenSubstring",
                    message=f"Banned substring detected in output: '{sub}'",
                    details={"forbidden_substring": sub},
                )

        # 4. Forbidden regex patterns (bounds mutated after
        # construction could hold an invalid pattern: fail closed
        # as a violation, never crash or skip the check)
        for pattern in self.bounds.forbidden_patterns:
            try:
                matched = any(
                    re.search(pattern, variant) for variant in variants
                )
            except re.error as exc:
                raise GuardViolationError(
                    guard_name="PayloadBounds.ForbiddenPattern",
                    message=f"Invalid forbidden regex pattern {pattern!r}: {exc}",
                    details={"forbidden_pattern": pattern},
                ) from exc
            if matched:
                raise GuardViolationError(
                    guard_name="PayloadBounds.ForbiddenPattern",
                    message=f"Banned regex pattern matched in output: '{pattern}'",
                    details={"forbidden_pattern": pattern},
                )

    def validate(self, raw_text: str) -> T:
        """Enforce physical bounds and parse into the validated Pydantic contract."""
        raw_text = self._as_text(raw_text)
        # Step 1: Check physical limits
        self.check_bounds(raw_text)

        # Step 2: Extract clean JSON string
        clean_json = extract_json_payload(raw_text)

        # Step 3: Validate against target schema
        try:
            return self.schema.model_validate_json(clean_json)
        except ValidationError as err:
            raise GuardViolationError(
                guard_name="SchemaContractGuard",
                # No input_value / raw payload in message or details:
                # both can carry secrets into logs and traces (#59).
                message=(
                    f"Output fails schema '{self.schema.__name__}': "
                    f"{format_validation_error(err)}"
                ),
                details={
                    "errors": [
                        {k: v for k, v in e.items() if k not in ("input", "url", "ctx")}
                        for e in err.errors()
                    ]
                },
            ) from err

    def to_sensor(self) -> Any:
        """Convert this guard into a Tier 1 SchemaSensor for pipeline evaluation."""
        from airframe.sensors.schema import SchemaSensor
        return SchemaSensor(schema=self.schema, bounds=self.bounds)
