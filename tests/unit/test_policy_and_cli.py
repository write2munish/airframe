"""policy.yaml/json loading, CLI commands, demo/API surface, and flagship example."""

from __future__ import annotations

import asyncio
import builtins
import importlib.util
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

import airframe
from airframe import (
    ALLOW_ALL_TOOLS,
    ApprovalRule,
    BudgetExceededError,
    BudgetTracker,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
    load_policy,
)
from airframe.cli import app
from airframe.demo import run_demo
from airframe.policy import build_harness_from_policy

# --------------------------------------------------------------------------
# Section: policy_yaml
# --------------------------------------------------------------------------

EXAMPLES_DIR = Path(__file__).resolve().parents[2] / "examples"


def test_example_policy_yaml_reproduces_demo_denials() -> None:
    policy_path = EXAMPLES_DIR / "policy.yaml"
    harness = Harness.from_policy(
        policy_path,
        approval_callback=lambda _req: False,
        trace=False,
    )
    assert harness.policy_version == "2026-12-28"

    executed: list[str] = []

    @harness.govern
    def get_balance(account_id: str) -> dict[str, object]:
        executed.append("get_balance")
        return {"account_id": account_id, "balance_inr": 12500}

    @harness.govern
    def refund_payment(account_id: str, amount_inr: float) -> dict[str, object]:
        executed.append("refund_payment")
        return {"account_id": account_id, "refunded_inr": amount_inr}

    @harness.govern
    def delete_customer_record(customer_id: str) -> dict[str, object]:
        executed.append("delete_customer_record")
        return {"customer_id": customer_id, "deleted": True}

    # 1 allow
    assert get_balance("acct_42") == {"account_id": "acct_42", "balance_inr": 12500}

    # 3 denials (allowlist, approval, budget)
    with pytest.raises(GovernanceDenied) as exc_allowlist:
        refund_payment("acct_42", 99999)
    assert exc_allowlist.value.kind is DenialReason.NOT_ALLOWLISTED

    with pytest.raises(GovernanceDenied) as exc_approval:
        delete_customer_record("cust_7")
    assert exc_approval.value.kind is DenialReason.APPROVAL_REJECTED

    assert harness.budget is not None
    with pytest.raises(BudgetExceededError):
        harness.budget.reserve(estimated_cost_usd=25.00, label="runaway loop")

    assert executed == ["get_balance"]


def test_yaml_and_code_built_harnesses_behave_identically(tmp_path: Path) -> None:
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(
        """
version: "v1"
allowed_tools:
  - get_balance
  - refund_payment
estimated_cost_usd: 0.25
audit_policy: fail_closed
budget:
  max_cost_usd: 0.50
approval:
  rules:
    - tool: refund_payment
      argument: amount_inr
      gt: 5000
stall_detector:
  stall_threshold: 2
  cooldown_seconds: 10
""",
        encoding="utf-8",
    )
    yaml_harness = Harness.from_policy(
        policy_file, approval_callback=lambda _r: False, trace=False
    )
    code_harness = Harness(
        allowed_tools=["get_balance", "refund_payment"],
        estimated_cost_usd=0.25,
        audit_policy="fail_closed",
        budget=BudgetTracker(max_cost_usd=0.50),
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
        ),
        approval_callback=lambda _r: False,
        trace=False,
    )

    for h in (yaml_harness, code_harness):
        @h.govern
        def get_balance(account_id: str) -> dict[str, object]:
            return {"account_id": account_id, "balance": 100}

        @h.govern
        def refund_payment(account_id: str, amount_inr: float) -> dict[str, object]:
            return {"account_id": account_id, "refunded": amount_inr}

    cases = [
        ("get_balance", {"account_id": "a1"}),
        ("refund_payment", {"account_id": "a1", "amount_inr": 100}),
        ("refund_payment", {"account_id": "a1", "amount_inr": 5001}),
        ("delete_user", {"user_id": "u1"}),
    ]
    for tool_name, args in cases:
        d_yaml = yaml_harness.check(tool_name, args)
        d_code = code_harness.check(tool_name, args)
        assert d_yaml.allowed == d_code.allowed
        assert d_yaml.requires_approval == d_code.requires_approval
        assert d_yaml.reason_code == d_code.reason_code


def test_json_policy_works_without_pyyaml(tmp_path: Path) -> None:
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(
        json.dumps(
            {
                "allowed_tools": ["get_balance"],
                "budget": {"max_cost_usd": 1.0},
            }
        ),
        encoding="utf-8",
    )
    h = Harness.from_policy(policy_file, trace=False)
    assert h.runner.allowed_tools == ["get_balance"]
    assert h.budget is not None
    assert h.budget.max_cost_usd == 1.0


def test_allow_all_tools_sentinel_requires_exact_string(tmp_path: Path) -> None:
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(
        json.dumps({"allowed_tools": "ALLOW_ALL_TOOLS"}), encoding="utf-8"
    )
    h = Harness.from_policy(policy_file, trace=False)
    assert h.runner.allowed_tools is ALLOW_ALL_TOOLS


@pytest.mark.parametrize(
    "yaml_text",
    [
        # unknown top-level key
        "allowed_tools: [a]\nunknown_key: true\n",
        # unknown nested key
        "allowed_tools: [a]\nbudget:\n  max_cost: 1.0\n",
        # string-encoded threshold
        "allowed_tools: [a]\napproval:\n  rules:\n    - tool: a\n      argument: amount\n      gt: '5000'\n",
        # bool threshold
        "allowed_tools: [a]\napproval:\n  rules:\n    - tool: a\n      argument: amount\n      gt: true\n",
        # negative budget
        "allowed_tools: [a]\nbudget:\n  max_cost_usd: -1.0\n",
        # string budget
        "allowed_tools: [a]\nbudget:\n  max_cost_usd: '1.0'\n",
        # bool budget
        "allowed_tools: [a]\nbudget:\n  max_tokens: true\n",
        # bare string allowed_tools
        "allowed_tools: get_balance\n",
        # missing allowed_tools
        "estimated_cost_usd: 0.1\n",
        # duplicate YAML key
        "allowed_tools: [a]\nallowed_tools: [b]\n",
        # invalid audit_policy
        "allowed_tools: [a]\naudit_policy: ignore\n",
        # invalid stall threshold
        "allowed_tools: [a]\nstall_detector:\n  stall_threshold: 0\n",
        # negative estimate
        "allowed_tools: [a]\nestimated_cost_usd: -0.5\n",
        # string estimate
        "allowed_tools: [a]\nestimated_cost_usd: '0.5'\n",
        # non-mapping root
        "- a\n- b\n",
    ],
)
def test_invalid_policy_yaml_fails_loud(tmp_path: Path, yaml_text: str) -> None:
    policy_file = tmp_path / "bad.yaml"
    policy_file.write_text(yaml_text, encoding="utf-8")
    with pytest.raises(ValueError):
        load_policy(policy_file)


def test_invalid_regex_and_step_up_without_methods_fail_at_compile(
    tmp_path: Path,
) -> None:
    bad_regex = tmp_path / "bad_regex.yaml"
    bad_regex.write_text(
        "allowed_tools: [a]\napproval:\n  sensitive_patterns: ['[unclosed']\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        build_harness_from_policy(load_policy(bad_regex), trace=False)

    bad_step_up = tmp_path / "bad_step_up.yaml"
    bad_step_up.write_text(
        "allowed_tools: [a]\napproval:\n  auth_method_amount_threshold: 100\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        build_harness_from_policy(load_policy(bad_step_up), trace=False)


def test_missing_pyyaml_raises_actionable_import_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text("allowed_tools: [a]\n", encoding="utf-8")

    real_import = builtins.__import__

    def fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "yaml":
            raise ImportError("no yaml")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(ImportError, match="airframe-harness\\[yaml\\]"):
        load_policy(policy_file)


def test_cli_check_command(tmp_path: Path) -> None:
    runner = CliRunner()
    ok = runner.invoke(app, ["check", str(EXAMPLES_DIR / "policy.yaml")])
    assert ok.exit_code == 0
    assert "Valid policy" in ok.output

    bad = tmp_path / "bad.yaml"
    bad.write_text("allowed_tools: [a]\nunknown: 1\n", encoding="utf-8")
    fail = runner.invoke(app, ["check", str(bad)])
    assert fail.exit_code == 1
    assert "Invalid policy" in fail.output


# --------------------------------------------------------------------------
# Section: cli
# --------------------------------------------------------------------------

runner = CliRunner()


def test_cli_version():
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "Airframe version" in result.stdout


def test_cli_info():
    result = runner.invoke(app, ["info"])
    assert result.exit_code == 0
    assert "governance harness for AI agents" in result.stdout
    # #84 item 4: rich markup must not swallow the extra names,
    # and all four adapters are listed.
    for extra in ("[pii]", "[langgraph]", "[mcp]",
                  "[openai-agents]", "[crewai]"):
        assert extra in result.stdout, extra
    for adapter in ("LangGraph", "MCP", "OpenAI Agents", "CrewAI"):
        assert adapter in result.stdout, adapter


def test_cli_demo_one_allow_three_denials():
    result = runner.invoke(app, ["demo"])
    assert result.exit_code == 0
    assert result.stdout.count("ALLOW") >= 1
    assert result.stdout.count("DENY") >= 3


# --------------------------------------------------------------------------
# Section: demo_and_api
# --------------------------------------------------------------------------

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


# --------------------------------------------------------------------------
# Section: flagship_example
# --------------------------------------------------------------------------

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
