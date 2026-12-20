"""Top-level API exports and the bundled flagship demo."""

import asyncio

import airframe
from airframe.demo import run_demo


def test_top_level_governance_api():
    for name in [
        "ToolRegistry", "ToolRunner", "BudgetTracker", "HumanApprovalGate",
        "BudgetExceededError", "ApprovalRejectedError", "PresidioPIISensor",
        "SensorPipeline",
    ]:
        assert hasattr(airframe, name), name


def test_demo_one_allow_three_denials():
    lines = asyncio.run(run_demo())
    assert len(lines) == 4
    assert lines[0].startswith("ALLOW")
    assert all(line.startswith("DENY") for line in lines[1:])
