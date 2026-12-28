"""Governance: errors/denials, budget gating, approval gate."""

from airframe.governance.approval import (
    ApprovalDecision,
    ApprovalRule,
    Delegation,
    HumanApprovalGate,
    UnclassifiedNumericPolicy,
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
    AuditPolicy,
    AuditWriteError,
    BudgetExceededError,
    DenialReason,
    GovernanceDenied,
    GovernanceError,
    NoSideEffectError,
    StallDetectedError,
)

__all__ = [
    "ALLOW_ALL_TOOLS",
    "ApprovalDecision",
    "ApprovalRejectedError",
    "ApprovalRequest",
    "ApprovalRule",
    "AuditPolicy",
    "AuditWriteError",
    "Budget",
    "BudgetExceededError",
    "BudgetReservation",
    "BudgetTracker",
    "Delegation",
    "DenialReason",
    "GovernanceDenied",
    "GovernanceError",
    "NoSideEffectError",
    "HumanApprovalGate",
    "UnclassifiedNumericPolicy",
    "StallDetectedError",
    "StallDetector",
]
