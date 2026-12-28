"""Regression tests for pre-launch review findings (#101, items 87-93)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from airframe import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalRule,
    BudgetTracker,
    CallBoundApprovalStore,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)
from airframe.cli import app
from airframe.governance.approval import _may_be_number_word_amount
from airframe.governance.errors import NoSideEffectError


class _Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---------------------------------------------------------------------------
# Item 88: Approval redirection / payee-swap TOCTOU during human review
# ---------------------------------------------------------------------------


def test_item88_payee_swap_during_review_denies_before_execution() -> None:
    """Changing resolved destination while review is open must fail closed."""
    clock = _Clock()
    store = CallBoundApprovalStore(default_ttl_seconds=300, _clock=clock)
    state = {"payee": "acct_safe"}
    executed: list[dict[str, Any]] = []

    def resolver(_tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {**args, "resolved_payee": state["payee"]}

    gate = HumanApprovalGate(
        rules=[ApprovalRule("pay_vendor", "amount_usd", gt=10)],
        approval_store=store,
        payload_resolver=resolver,
        policy_version="v1",
        _clock=clock,
    )

    def callback(req: ApprovalRequest) -> ApprovalDecision:
        assert req.canonical_payload is not None
        assert req.canonical_payload["arguments"]["resolved_payee"] == "acct_safe"
        # Simulate payee redirection happening between display and approval return.
        state["payee"] = "acct_attacker"
        return ApprovalDecision(approved=True, approver="alice")

    harness = Harness(
        allowed_tools=["pay_vendor"],
        approval_gate=gate,
        approval_callback=callback,
        trace=False,
    )

    @harness.govern
    def pay_vendor(vendor_id: str, amount_usd: float) -> dict[str, Any]:
        executed.append({"vendor_id": vendor_id, "amount_usd": amount_usd})
        return {"paid": True}

    with pytest.raises(GovernanceDenied) as exc_info:
        pay_vendor("v_123", 100.0)

    assert exc_info.value.reason_code is DenialReason.APPROVAL_HASH_MISMATCH
    assert executed == []


def test_item88_policy_version_drift_during_review_denies_before_execution() -> None:
    """If policy_version advances during review, implicit token binding fails closed."""
    clock = _Clock()
    store = CallBoundApprovalStore(default_ttl_seconds=300, _clock=clock)
    executed: list[str] = []

    gate = HumanApprovalGate(
        rules=[ApprovalRule("pay_vendor", "amount_usd", gt=10)],
        approval_store=store,
        policy_version="v1",
        _clock=clock,
    )

    def callback(_req: ApprovalRequest) -> ApprovalDecision:
        gate.policy_version = "v2"
        return ApprovalDecision(approved=True, approver="alice")

    harness = Harness(
        allowed_tools=["pay_vendor"],
        approval_gate=gate,
        approval_callback=callback,
        trace=False,
    )

    @harness.govern
    def pay_vendor(vendor_id: str, amount_usd: float) -> dict[str, Any]:
        executed.append(vendor_id)
        return {"paid": True}

    with pytest.raises(GovernanceDenied) as exc_info:
        pay_vendor("v_123", 100.0)

    assert exc_info.value.reason_code is DenialReason.POLICY_VERSION_MISMATCH
    assert executed == []


# ---------------------------------------------------------------------------
# Item 87: Quadratic slicing in _may_be_number_word_amount
# ---------------------------------------------------------------------------


def test_item87_number_word_amount_scan_is_linear_and_preserves_behavior() -> None:
    assert _may_be_number_word_amount("$fifty") is True
    assert _may_be_number_word_amount("fifty $") is True
    assert _may_be_number_word_amount("fifty   $") is True
    assert _may_be_number_word_amount("$   fifty") is True
    assert _may_be_number_word_amount("one day") is False
    assert _may_be_number_word_amount("$alice") is False

    large_input = "one " * 80_000  # ~320 KB; previously ~3.2s due to O(n^2) slicing
    start = time.perf_counter()
    result = _may_be_number_word_amount(large_input)
    elapsed = time.perf_counter() - start
    assert result is False
    assert elapsed < 0.5, f"Expected linear scan (<0.5s), took {elapsed:.3f}s"


# ---------------------------------------------------------------------------
# Item 89: Normal approved calls record execution outcome (no double-charge)
# ---------------------------------------------------------------------------


def test_item89_normal_approved_timeout_blocks_reapproval_until_reconciled() -> None:
    clock = _Clock()
    store = CallBoundApprovalStore(default_ttl_seconds=300, _clock=clock)
    gate = HumanApprovalGate(
        rules=[ApprovalRule("charge", "amount_usd", gt=10)],
        approval_store=store,
        _clock=clock,
    )
    attempts = 0

    harness = Harness(
        allowed_tools=["charge"],
        approval_gate=gate,
        approval_callback=lambda _req: ApprovalDecision(approved=True, approver="alice"),
        trace=False,
    )

    @harness.govern
    def charge(account_id: str, amount_usd: float) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        raise TimeoutError("gateway timed out")

    with pytest.raises(GovernanceDenied) as first_err:
        charge("acct_1", 50.0)

    assert first_err.value.executed is True
    assert first_err.value.no_side_effect is False
    assert attempts == 1
    assert len(store._entries) == 1
    token_id = next(iter(store._entries))
    outcome = store.get_outcome(token_id)
    assert outcome is not None
    assert outcome.state == "unknown"

    # Re-attempting the exact same call must be denied rather than re-approved.
    with pytest.raises(GovernanceDenied) as exc_info:
        charge("acct_1", 50.0)

    assert exc_info.value.reason_code is DenialReason.APPROVAL_REUSED
    assert attempts == 1

    # Reconciling upstream status to failed_no_effect permits a safe retry.
    store.record_outcome(token_id, "failed_no_effect", detail="confirmed not settled")

    with pytest.raises(GovernanceDenied) as retry_err:
        charge("acct_1", 50.0)
    assert retry_err.value.executed is True
    assert attempts == 2


def test_item89_records_succeeded_and_failed_no_effect_outcomes() -> None:
    clock = _Clock()
    store = CallBoundApprovalStore(default_ttl_seconds=300, _clock=clock)
    gate = HumanApprovalGate(
        rules=[ApprovalRule("charge", "amount_usd", gt=10)],
        approval_store=store,
        _clock=clock,
    )
    harness = Harness(
        allowed_tools=["charge"],
        approval_gate=gate,
        approval_callback=lambda _req: ApprovalDecision(approved=True, approver="alice"),
        trace=False,
    )

    @harness.govern
    def charge(account_id: str, amount_usd: float, fail_clean: bool = False) -> dict[str, Any]:
        if fail_clean:
            raise NoSideEffectError("rejected before charge")
        return {"account_id": account_id, "charged": amount_usd}

    with pytest.raises(GovernanceDenied) as clean_err:
        charge("acct_2", 25.0, fail_clean=True)
    assert clean_err.value.no_side_effect is True
    no_effect_token_id = next(iter(store._entries))
    no_effect_outcome = store.get_outcome(no_effect_token_id)
    assert no_effect_outcome is not None
    assert no_effect_outcome.state == "failed_no_effect"

    # Clean failure does not block retry.
    assert charge("acct_2", 25.0, fail_clean=False) == {"account_id": "acct_2", "charged": 25.0}
    other_ids = [tid for tid in store._entries if tid != no_effect_token_id]
    assert len(other_ids) == 1
    succeeded_outcome = store.get_outcome(other_ids[0])
    assert succeeded_outcome is not None
    assert succeeded_outcome.state == "succeeded"


def test_item89_cancelled_async_tool_records_unknown_outcome() -> None:
    clock = _Clock()
    store = CallBoundApprovalStore(default_ttl_seconds=300, _clock=clock)
    gate = HumanApprovalGate(
        rules=[ApprovalRule("slow_charge", "amount_usd", gt=10)],
        approval_store=store,
        _clock=clock,
    )
    harness = Harness(
        allowed_tools=["slow_charge"],
        approval_gate=gate,
        approval_callback=lambda _req: ApprovalDecision(approved=True, approver="alice"),
        trace=False,
    )

    @harness.govern
    async def slow_charge(account_id: str, amount_usd: float) -> dict[str, Any]:
        raise asyncio.CancelledError()

    async def run() -> None:
        with pytest.raises(asyncio.CancelledError):
            await slow_charge("acct_3", 40.0)

    asyncio.run(run())
    token_id = next(iter(store._entries))
    outcome = store.get_outcome(token_id)
    assert outcome is not None
    assert outcome.state == "unknown"


# ---------------------------------------------------------------------------
# Item 90: auth_method_amount_threshold property stays in sync
# ---------------------------------------------------------------------------


def test_item90_reassigning_auth_method_amount_threshold_takes_effect() -> None:
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund", "amount_usd", gt=0)],
        allowed_auth_methods=["webauthn"],
        auth_method_amount_threshold=10_000,
    )
    executed: list[float] = []

    harness = Harness(
        allowed_tools=["refund"],
        approval_gate=gate,
        approval_callback=lambda _req: ApprovalDecision(
            approved=True,
            approver="alice",
            auth_method="password",
        ),
        trace=False,
    )

    @harness.govern
    def refund(amount_usd: float) -> float:
        executed.append(amount_usd)
        return amount_usd

    # Lowering threshold from 10_000 to 100 must enforce webauthn/step-up at 5_000.
    gate.auth_method_amount_threshold = 100
    assert gate.auth_method_amount_threshold == 100.0
    with pytest.raises(GovernanceDenied):
        refund(5_000)
    assert executed == []

    # Raising threshold back to 10_000 must allow 5_000 with password again.
    gate.auth_method_amount_threshold = 10_000
    assert refund(5_000) == 5_000
    assert executed == [5_000]

    # Setting to None disables the threshold.
    gate.auth_method_amount_threshold = None
    assert gate.auth_method_amount_threshold is None
    assert gate._exact_auth_method_amount_threshold is None

    # Invalid values fail loudly.
    with pytest.raises(ValueError):
        gate.auth_method_amount_threshold = -1
    with pytest.raises(ValueError):
        gate.auth_method_amount_threshold = "500"  # type: ignore[assignment]
    with pytest.raises(ValueError):
        gate.auth_method_amount_threshold = True  # type: ignore[assignment]

    gate_no_methods = HumanApprovalGate()
    with pytest.raises(ValueError, match="allowed_auth_methods"):
        gate_no_methods.auth_method_amount_threshold = 100


# ---------------------------------------------------------------------------
# Item 91: airframe check fails on policy warnings unless --allow-warnings
# ---------------------------------------------------------------------------


def test_item91_cli_check_exits_nonzero_on_typo_rule_tool(tmp_path: Path) -> None:
    policy = tmp_path / "typo_policy.yaml"
    policy.write_text(
        "\n".join(
            [
                "allowed_tools:",
                "  - refund_payment",
                "approval:",
                "  rules:",
                "    - tool: refund_paymnt",
                "      argument: amount_inr",
                "      gt: 5000",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    res = runner.invoke(app, ["check", str(policy)])
    assert res.exit_code == 1
    assert "Policy warning" in res.output
    assert "refund_paymnt" in res.output

    res_allowed = runner.invoke(app, ["check", "--allow-warnings", str(policy)])
    assert res_allowed.exit_code == 0
    assert "Policy warning" in res_allowed.output
    assert "Valid policy" in res_allowed.output


# ---------------------------------------------------------------------------
# Item 92: Over-ceiling ApprovalRequest clearly labels ceiling override
# ---------------------------------------------------------------------------


def test_item92_over_ceiling_approval_request_is_clearly_labeled() -> None:
    captured: list[ApprovalRequest] = []
    executed: list[str] = []
    budget = BudgetTracker(max_cost_usd=0.10)
    gate = HumanApprovalGate(approval_store=CallBoundApprovalStore())

    def callback(req: ApprovalRequest) -> ApprovalDecision:
        captured.append(req)
        return ApprovalDecision(approved=False, approver="alice")

    harness = Harness(
        allowed_tools=["expensive_call"],
        budget=budget,
        estimated_cost_usd=0.50,
        approval_gate=gate,
        approval_callback=callback,
        trace=False,
    )

    @harness.govern
    def expensive_call(item: str) -> str:
        executed.append(item)
        return item

    with pytest.raises(GovernanceDenied):
        expensive_call("widget")

    assert executed == []
    assert len(captured) == 1
    req = captured[0]
    assert req.over_ceiling_exception is True
    assert str(req).startswith("[OVER-CEILING EXCEPTION] ")
    assert budget.max_cost_usd == 0.10


# ---------------------------------------------------------------------------
# Item 93: policy.yaml version propagates to gate.policy_version
# ---------------------------------------------------------------------------


def test_item93_policy_version_propagates_to_approval_gate(tmp_path: Path) -> None:
    policy = tmp_path / "versioned.yaml"
    policy.write_text(
        "\n".join(
            [
                "version: '2026-12-28.1'",
                "allowed_tools:",
                "  - refund_payment",
                "approval:",
                "  rules:",
                "    - tool: refund_payment",
                "      argument: amount_inr",
                "      gt: 5000",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    harness = Harness.from_policy(policy, trace=False)
    assert harness.policy_version == "2026-12-28.1"
    assert harness.runner.approval_gate.policy_version == "2026-12-28.1"
    req = harness.runner.approval_gate.build_request(
        "refund_payment", {"account_id": "acct_1", "amount_inr": 9000}
    )
    assert req.policy_version == "2026-12-28.1"
