"""Airframe: the governance harness for AI agents.

The front door is ``Harness``::

    from airframe import Harness, HumanApprovalGate, ApprovalRule, BudgetTracker

Everything documented in docs/API.md is importable from here unless
an adapter submodule path is shown (``airframe.integrations.*``).
"""

from airframe.governance import (
    ALLOW_ALL_TOOLS,
    ApprovalDecision,
    ApprovalRejectedError,
    ApprovalRequest,
    ApprovalRule,
    AuditPolicy,
    AuditWriteError,
    Budget,
    BudgetExceededError,
    BudgetReservation,
    BudgetTracker,
    Delegation,
    DenialReason,
    GovernanceError,
    HumanApprovalGate,
    NoSideEffectError,
    StallDetectedError,
    StallDetector,
    UnclassifiedNumericPolicy,
)
from airframe.guards import ExecutableGuard, GuardViolationError, PayloadBounds
from airframe.harness import GovernanceDecision, GovernanceDenied, Harness
from airframe.policy import PolicyConfig, load_policy
from airframe.sensors import (
    ExitCodeSensor,
    JudgeRubric,
    KeywordSensor,
    ModelJudgeSensor,
    PresidioPIISensor,
    PythonASTSensor,
    RegexSensor,
    SchemaSensor,
    Sensor,
    SensorPipeline,
    SensorResult,
    TokenOverlapSensor,
    ToolCallValidatorSensor,
)
from airframe.telemetry import AirframeTracer
from airframe.tools import ToolExecutionResult, ToolRegistry, ToolRunner

__version__ = "0.5.0"

__all__ = [
    "ALLOW_ALL_TOOLS",
    "AirframeTracer",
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
    "ExecutableGuard",
    "ExitCodeSensor",
    "GovernanceDecision",
    "GovernanceDenied",
    "GovernanceError",
    "GuardViolationError",
    "Harness",
    "HumanApprovalGate",
    "NoSideEffectError",
    "JudgeRubric",
    "KeywordSensor",
    "ModelJudgeSensor",
    "PayloadBounds",
    "PolicyConfig",
    "PresidioPIISensor",
    "PythonASTSensor",
    "RegexSensor",
    "SchemaSensor",
    "Sensor",
    "SensorPipeline",
    "SensorResult",
    "StallDetectedError",
    "StallDetector",
    "TokenOverlapSensor",
    "ToolCallValidatorSensor",
    "ToolExecutionResult",
    "ToolRegistry",
    "ToolRunner",
    "UnclassifiedNumericPolicy",
    "__version__",
    "load_policy",
]
