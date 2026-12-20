"""Airframe: the governance harness for AI agents.

One import for the governance surface::

    from airframe import ToolRegistry, ToolRunner, BudgetTracker, HumanApprovalGate
"""

from airframe.governance import (
    ApprovalRejectedError,
    BudgetExceededError,
    BudgetTracker,
    GovernanceError,
    HumanApprovalGate,
)
from airframe.sensors import PresidioPIISensor, Sensor, SensorPipeline, SensorResult
from airframe.tools import ToolRegistry, ToolRunner

__version__ = "0.2.0"

__all__ = [
    "ApprovalRejectedError",
    "BudgetExceededError",
    "BudgetTracker",
    "GovernanceError",
    "HumanApprovalGate",
    "PresidioPIISensor",
    "Sensor",
    "SensorPipeline",
    "SensorResult",
    "ToolRegistry",
    "ToolRunner",
    "__version__",
]
