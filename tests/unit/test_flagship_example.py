"""The flagship denial demo must keep denying: it is the README's proof."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from airframe.governance import HumanApprovalGate


def _load_demo():
    path = Path(__file__).resolve().parents[2] / "examples" / "payments_agent_denial.py"
    spec = importlib.util.spec_from_file_location("payments_agent_denial", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_flagship_demo_allows_one_and_denies_three() -> None:
    lines = await _load_demo().run_demo()

    assert len(lines) == 4
    assert lines[0].startswith("ALLOW  get_balance")
    assert lines[1].startswith("DENY   refund_payment")
    assert "Disallowed tool 'refund_payment'" in lines[1]
    assert lines[2].startswith("DENY   delete_customer_record")
    assert "rejected by human operator" in lines[2]
    assert lines[3].startswith("DENY   budget reserve")
    assert "Cost budget exceeded" in lines[3]


def test_approval_gate_matches_snake_case_tool_names() -> None:
    gate = HumanApprovalGate()

    assert gate.requires_approval("delete_customer_record") is True
    assert gate.requires_approval("get_balance") is False
