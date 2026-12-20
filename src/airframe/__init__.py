"""Airframe: the governance harness for AI agents.

One import for the governance surface::

    from airframe import ToolRegistry, ToolRunner, BudgetTracker, HumanApprovalGate
"""

from airframe.governance import (
    ApprovalRejectedError,
    ApprovalRule,
    BudgetExceededError,
    BudgetTracker,
    GovernanceError,
    HumanApprovalGate,
)
from airframe.harness import GovernanceDenied, Harness
from airframe.sensors import PresidioPIISensor, Sensor, SensorPipeline, SensorResult
from airframe.tools import ToolRegistry, ToolRunner

__version__ = "0.2.0"

__all__ = [
    "ApprovalRejectedError",
    "ApprovalRule",
    "BudgetExceededError",
    "BudgetTracker",
    "GovernanceDenied",
    "GovernanceError",
    "Harness",
    "HumanApprovalGate",
    "PresidioPIISensor",
    "Sensor",
    "SensorPipeline",
    "SensorResult",
    "ToolRegistry",
    "ToolRunner",
    "__version__",
]
