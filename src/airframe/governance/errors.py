"""Governance errors, denial vocabulary, and approval request type."""

from __future__ import annotations

import json
import re
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal

#: What happens when the audit trace cannot be written (#65).
#: ``fail_closed`` (default): refuse to execute without an audit
#: record. ``best_effort``: log a warning and execute anyway — the
#: call proceeds, the audit record may be missing.
AuditPolicy = Literal["fail_closed", "best_effort"]

if TYPE_CHECKING:
    from airframe.governance.approval import ApprovalDecision


def _argument_value_strings(value: Any, out: set[str]) -> None:
    """Collect string forms of argument values, recursively (#59)."""
    if isinstance(value, dict):
        for item in value.values():
            _argument_value_strings(item, out)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            _argument_value_strings(item, out)
    elif hasattr(value, "model_dump"):
        _argument_value_strings(value.model_dump(), out)
    elif isinstance(value, bool) or value is None:
        return
    else:
        text = str(value)
        # Short/common tokens ("a", "1", "red") would mangle reasons;
        # values that can identify or leak are longer than that.
        if len(text) >= 4:
            out.add(text)


def redact_argument_values(
    text: str, arguments: dict[str, Any] | None
) -> str:
    """Strip raw argument values out of a reason/error string (#59).

    Reasons land in persisted traces and adapter denial strings, so
    they may carry tool names, reason codes and thresholds — never
    customer ids, amounts or other argument values. Callers still
    get ``GovernanceDenied.arguments`` programmatically.
    """
    if not text or not arguments:
        return text
    values: set[str] = set()
    _argument_value_strings(arguments, values)
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, "[redacted]")
    # Pydantic renders floats as 9000.0 where the caller passed 9000.
    return re.sub(r"\[redacted\]\.0\b", "[redacted]", text)


def format_validation_error(err: Exception) -> str:
    """Pydantic validation summary without ``input_value=`` (#59).

    ``str(ValidationError)`` embeds the offending input, which can be
    a secret or PII and would otherwise reach reasons and traces.
    Field names, messages and error types are safe to keep.
    """
    errors = getattr(err, "errors", None)
    if callable(errors):
        try:
            parts = []
            for item in errors():
                loc = ".".join(str(p) for p in item.get("loc", ())) or "?"
                parts.append(f"{loc}: {item.get('msg', 'invalid')} "
                             f"[{item.get('type', 'validation')}]")
            if parts:
                return "ValidationError: " + "; ".join(parts)
        except Exception:
            pass
    return f"ValidationError: {type(err).__name__}"


def validate_str_collection(
    value: Any, field: str, *, allow_empty: bool = True
) -> tuple[str, ...]:
    """Normalise a policy name collection, rejecting bare strings (#70).

    ``Delegation(tools="refund_*")`` iterating characters made ``*``
    match every tool — a config typo that failed open. Any sequence
    field of names goes through here: a bare ``str``/``bytes`` raises,
    entries must be non-empty strings, lists/sets become tuples.
    """
    if isinstance(value, (str, bytes)):
        raise ValueError(
            f"{field} must be a collection of names, not a single string; "
            f"did you mean [{value!r}]?"
        )
    try:
        items = tuple(value)
    except TypeError:
        raise ValueError(
            f"{field} must be a collection of names, "
            f"got {type(value).__name__}"
        ) from None
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(
                f"{field} entries must be non-empty strings, got {item!r}"
            )
    if not items and not allow_empty:
        raise ValueError(f"{field} must name at least one entry")
    return items


class GovernanceError(RuntimeError):
    """Base exception for agent governance and circuit breaker violations."""
    pass


class DenialReason(str, Enum):
    """Machine-readable reason a governed call was denied.

    Every denial path — allowlist, approval, budget, adapters —
    carries one of these so callers never string-match messages.
    """

    DENIED = "denied"  # generic: no specific code supplied
    NOT_ALLOWLISTED = "not_allowlisted"
    APPROVAL_REJECTED = "approval_rejected"
    APPROVAL_REQUIRED = "approval_required"
    BUDGET_EXCEEDED = "budget_exceeded"
    STALE_AUTH = "stale_auth"
    EXPIRED_DELEGATION = "expired_delegation"
    DELEGATION_SCOPE = "delegation_scope"
    DELEGATION_CEILING = "delegation_ceiling"
    AUTH_METHOD_NOT_ALLOWED = "auth_method_not_allowed"
    IDENTITY_REQUIRED = "identity_required"
    INVALID_AMOUNT = "invalid_amount"
    INVALID_APPROVAL = "invalid_approval"
    TOOL_NOT_FOUND = "tool_not_found"
    VALIDATION_ERROR = "validation_error"
    EXECUTION_ERROR = "execution_error"
    AUDIT_WRITE_FAILED = "audit_write_failed"


class _AllowAllTools:
    """Sentinel type for explicitly allowing every registered tool."""

    _instance: "_AllowAllTools | None" = None

    def __new__(cls) -> "_AllowAllTools":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "ALLOW_ALL_TOOLS"


#: Explicit opt-in: every registered tool is allowlisted. The default
#: (``allowed_tools=None``) never silently means this.
ALLOW_ALL_TOOLS = _AllowAllTools()


class ApprovalRequest(str):
    """Structured approval request handed to ``approval_callback``.

    A ``str`` subclass rendering as ``"tool {json arguments}"`` so
    existing callbacks that treat the argument as text keep working,
    while new callbacks read ``.tool`` / ``.arguments`` directly —
    no JSON parsing out of a display string.
    """

    tool: str
    arguments: dict[str, Any]

    def __new__(
        cls, tool: str, arguments: dict[str, Any] | None = None
    ) -> "ApprovalRequest":
        args = dict(arguments or {})
        obj = super().__new__(cls, f"{tool} {json.dumps(args, default=str)}")
        obj.tool = tool
        obj.arguments = args
        return obj

    @property
    def tool_name(self) -> str:
        return self.tool


class AuditWriteError(GovernanceError):
    """The audit trace write failed.

    ``result`` is the ToolExecutionResult when execution completed
    (success or failure) before the write failed, else None. The
    budget commit for a successful execution stands — a failed audit
    write must not refund spend that actually happened (#61) — and
    this error surfaces instead of the result so the failure is
    never silent.
    """

    def __init__(self, message: str, result: Any = None) -> None:
        super().__init__(message)
        self.result = result


class BudgetExceededError(GovernanceError):
    """Raised when token or dollar budget ceilings are breached."""
    pass


class StallDetectedError(GovernanceError):
    """Raised when an agent is caught in an infinite loop or repetitive failure pattern."""
    pass


class ApprovalRejectedError(GovernanceError):
    """Raised when a human rejects a flagged high-risk operation.

    ``decision`` carries the identity-bound ApprovalDecision when one
    was returned, so the audit trace can record who was denied and why
    even though the call never executed.
    """

    def __init__(
        self,
        message: str,
        decision: ApprovalDecision | None = None,
        reason_code: DenialReason = DenialReason.APPROVAL_REJECTED,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.decision = decision
        self.reason_code = reason_code
        self.tool = tool
        self.arguments = dict(arguments or {})


