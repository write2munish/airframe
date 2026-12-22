"""Governance errors, denial vocabulary, and approval request type."""

from __future__ import annotations

import json
from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from airframe.governance.approval import ApprovalDecision


class GovernanceError(RuntimeError):
    """Base exception for agent governance and circuit breaker violations."""
    pass


class DenialReason(str, Enum):
    """Machine-readable reason a governed call was denied.

    Every denial path — allowlist, approval, budget, adapters —
    carries one of these so callers never string-match messages.
    """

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


