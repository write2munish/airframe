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
from airframe.governance.call_bound import (
    ApprovalOutcome,
    CallBoundApprovalStore,
    CallBoundApprovalToken,
    OutcomeState,
    canonical_call_payload,
    compute_call_hash,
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
    "ApprovalOutcome",
    "ApprovalRejectedError",
    "ApprovalRequest",
    "ApprovalRule",
    "AuditPolicy",
    "AuditWriteError",
    "Budget",
    "BudgetExceededError",
    "BudgetReservation",
    "BudgetTracker",
    "CallBoundApprovalStore",
    "CallBoundApprovalToken",
    "Delegation",
    "DenialReason",
    "GovernanceDenied",
    "GovernanceError",
    "NoSideEffectError",
    "OutcomeState",
    "HumanApprovalGate",
    "UnclassifiedNumericPolicy",
    "StallDetectedError",
    "StallDetector",
    "canonical_call_payload",
    "compute_call_hash",
]
