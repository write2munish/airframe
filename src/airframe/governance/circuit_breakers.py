"""Compatibility shim: governance now lives in errors/budget/approval.

Existing imports from ``airframe.governance.circuit_breakers`` keep
working; new code should import from ``airframe`` or the split modules.
"""

from airframe.governance.approval import (
    ApprovalDecision,
    ApprovalRule,
    Delegation,
    HumanApprovalGate,
)
from airframe.governance.budget import (
    Budget,
    BudgetReservation,
    BudgetTracker,
    StallDetector,
)
from airframe.governance.errors import (
    ALLOW_ALL_TOOLS,
    ApprovalRejectedError,
    ApprovalRequest,
    BudgetExceededError,
    DenialReason,
    GovernanceError,
    StallDetectedError,
    _AllowAllTools,
)

__all__ = [
    "ALLOW_ALL_TOOLS",
    "ApprovalDecision",
    "ApprovalRejectedError",
    "ApprovalRequest",
    "ApprovalRule",
    "Budget",
    "BudgetExceededError",
    "BudgetReservation",
    "BudgetTracker",
    "Delegation",
    "DenialReason",
    "GovernanceError",
    "HumanApprovalGate",
    "StallDetectedError",
    "StallDetector",
    "_AllowAllTools",
]
