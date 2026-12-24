"""Issue #70 round 6: bounded escapes, breaker scope, residuals."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from airframe import (
    ALLOW_ALL_TOOLS,
    ApprovalDecision,
    BudgetTracker,
    Delegation,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
    StallDetectedError,
    StallDetector,
)
from airframe.guards import ExecutableGuard, GuardViolationError, PayloadBounds
from airframe.integrations.mcp import govern_mcp_session
from airframe.tools import ToolRegistry, ToolRunner


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# --- 71 hung sync tool / pin deadline -------------------------------------

def test_pin_has_bounded_deadline_and_sweep_reclaims() -> None:
    clock = _Clock()
    budget = BudgetTracker(
        max_cost_usd=1.0, reservation_ttl_seconds=10.0, _clock=clock)
    hold = budget.reserve(estimated_cost_usd=0.8)
    assert budget.pin(hold)
    clock.advance(50)  # past TTL, inside pin deadline (10x TTL)
    assert budget.sweep_expired() == []
    assert budget.reserved_cost_usd == pytest.approx(0.8)
    clock.advance(1000)  # TTL x100: pin no longer locks forever
    expired = budget.sweep_expired()
    assert [r.reservation_id for r in expired] == [hold.reservation_id]
    assert budget.reserved_cost_usd == 0.0
    # Late settlement still books actuals, never double-credits.
    budget.reconcile(hold, 0, 0, cost_usd=0.8)
    assert budget.total_cost_usd == pytest.approx(0.8)


def test_pin_ttl_configurable_and_expiry_disabled() -> None:
    clock = _Clock()
    budget = BudgetTracker(
        max_cost_usd=1.0, reservation_ttl_seconds=10.0,
        pin_ttl_seconds=30.0, _clock=clock)
    hold = budget.reserve(estimated_cost_usd=0.5)
    budget.pin(hold)
    clock.advance(31)
    assert len(budget.sweep_expired()) == 1

    clock2 = _Clock()
    unbounded = BudgetTracker(
        max_cost_usd=1.0, reservation_ttl_seconds=None, _clock=clock2)
    hold2 = unbounded.reserve(estimated_cost_usd=0.5)
    unbounded.pin(hold2)
    clock2.advance(10**6)
    assert unbounded.sweep_expired() == []
    with pytest.raises(ValueError):
        BudgetTracker(pin_ttl_seconds=0)
    with pytest.raises(ValueError):
        budget.pin(hold, ttl_seconds=-1)


async def test_cancelled_hung_sync_tool_budget_reclaimed() -> None:
    budget = BudgetTracker(
        max_cost_usd=1.0, reservation_ttl_seconds=0.05)
    harness = Harness(
        allowed_tools=["wire"], trace=False, budget=budget,
        estimated_cost_usd=0.8)
    started = threading.Event()
    release = threading.Event()

    @harness.govern
    def wire() -> str:
        started.set()
        release.wait(5)
        return "sent"

    task = asyncio.create_task(harness.call("wire", {}))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Worker still hung: hold kept inside the pin deadline...
    assert budget.reserved_cost_usd == pytest.approx(0.8)
    # ...but bounded: past 10x TTL the sweep reclaims it.
    await asyncio.sleep(0.6)
    assert budget.sweep_expired()
    assert budget.reserved_cost_usd == 0.0
    release.set()
    await asyncio.sleep(0.2)
    # Worker eventually finished: late settle books the spend.
    assert budget.total_cost_usd == pytest.approx(0.8)


# --- 72 stall breaker scope / cooldown -------------------------------------

def _harness_with_flaky_and_good(
    detector: StallDetector,
) -> tuple[Harness, list[int], list[int]]:
    harness = Harness(
        allowed_tools=["flaky", "good"], trace=False,
        stall_detector=detector)
    flaky_calls: list[int] = []
    good_calls: list[int] = []

    @harness.govern
    def flaky() -> str:
        flaky_calls.append(1)
        raise RuntimeError("boom")

    @harness.govern
    def good() -> str:
        good_calls.append(1)
        return "ok"

    return harness, flaky_calls, good_calls


def test_junk_policy_denials_do_not_open_breaker() -> None:
    detector = StallDetector(stall_threshold=3)
    harness, _flaky, _good = _harness_with_flaky_and_good(detector)
    for i in range(5):
        with pytest.raises(GovernanceDenied) as excinfo:
            asyncio.run(harness.call(f"junk_{i}", {}))
        assert excinfo.value.kind is DenialReason.NOT_ALLOWLISTED
    assert not detector.is_open
    # Healthy tool unaffected.
    assert asyncio.run(harness.call("good", {})) == "ok"


def test_validation_denials_do_not_count_either() -> None:
    detector = StallDetector(stall_threshold=2)
    harness = Harness(
        allowed_tools=["pay"], trace=False, stall_detector=detector)

    @harness.govern
    def pay(amount: float) -> str:
        return "ok"

    for _ in range(3):
        with pytest.raises(GovernanceDenied):
            pay(amount="not-a-number")  # type: ignore[arg-type]
    assert not detector.is_open
    assert pay(amount=1) == "ok"


def test_breaker_scoped_per_tool() -> None:
    detector = StallDetector(stall_threshold=2)
    harness, flaky_calls, good_calls = _harness_with_flaky_and_good(detector)
    with pytest.raises(GovernanceDenied):
        asyncio.run(harness.call("flaky", {}))
    with pytest.raises(StallDetectedError):
        asyncio.run(harness.call("flaky", {}))
    assert detector.is_open_for("flaky")
    assert not detector.is_open_for("good")
    # Open breaker denies flaky pre-execution; good still runs.
    with pytest.raises(StallDetectedError):
        asyncio.run(harness.call("flaky", {}))
    assert flaky_calls == [1, 1]
    assert asyncio.run(harness.call("good", {})) == "ok"
    assert good_calls == [1]
    detector.reset("flaky")
    assert not detector.is_open


def test_breaker_cooldown_half_open_trial() -> None:
    clock = _Clock()
    detector = StallDetector(
        stall_threshold=2, cooldown_seconds=60.0, _clock=clock)
    harness, flaky_calls, _good = _harness_with_flaky_and_good(detector)
    with pytest.raises(GovernanceDenied):
        asyncio.run(harness.call("flaky", {}))
    with pytest.raises(StallDetectedError):
        asyncio.run(harness.call("flaky", {}))
    clock.advance(59)
    with pytest.raises(StallDetectedError):
        asyncio.run(harness.call("flaky", {}))
    assert flaky_calls == [1, 1]
    clock.advance(2)  # cooldown elapsed: one trial admitted
    with pytest.raises(StallDetectedError) as trial:
        asyncio.run(harness.call("flaky", {}))
    assert trial.value.executed  # trial ran and failed: reopened
    assert flaky_calls == [1, 1, 1]
    with pytest.raises(StallDetectedError):
        asyncio.run(harness.call("flaky", {}))
    assert flaky_calls == [1, 1, 1]


def test_breaker_trial_success_closes() -> None:
    clock = _Clock()
    detector = StallDetector(
        stall_threshold=1, cooldown_seconds=10.0, _clock=clock)
    harness = Harness(
        allowed_tools=["maybe"], trace=False, stall_detector=detector)
    outcomes = iter([False, True, True])

    @harness.govern
    def maybe() -> str:
        if not next(outcomes):
            raise RuntimeError("boom")
        return "ok"

    with pytest.raises(StallDetectedError):
        maybe()
    with pytest.raises(StallDetectedError):
        maybe()
    clock.advance(11)
    assert maybe() == "ok"  # half-open trial succeeds: closed
    assert not detector.is_open
    assert maybe() == "ok"


def test_stall_detector_config_validation() -> None:
    with pytest.raises(ValueError):
        StallDetector(cooldown_seconds=-1)
    with pytest.raises(ValueError):
        StallDetector(cooldown_seconds=float("nan"))


# --- 73 check() parity -------------------------------------------------------

def test_check_respects_open_breaker() -> None:
    detector = StallDetector(stall_threshold=1)
    harness, _f, _g = _harness_with_flaky_and_good(detector)
    with pytest.raises(StallDetectedError):
        asyncio.run(harness.call("flaky", {}))
    decision = harness.check("flaky", {})
    assert not decision.allowed
    assert decision.reason_code is DenialReason.STALL_DETECTED
    assert harness.check("good", {}).allowed


# --- 74 MCP ALLOW_ALL registration cap ---------------------------------------

async def test_mcp_allow_all_registration_capped() -> None:
    class Session:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    governed = govern_mcp_session(
        Session(), allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        max_registered_tools=3)
    for i in range(3):
        assert await governed.call_tool(f"tool_{i}", {}) == {
            "name": f"tool_{i}"}
    # No list_tools on this session: registrations are an LRU
    # cache (round 7), so invented names evict idle registrations
    # instead of being refused — the registry stays bounded and
    # a real tool is never locked out until restart.
    for i in range(3, 50):
        assert await governed.call_tool(f"invented_{i}", {}) == {
            "name": f"invented_{i}"}
    registry = governed._harness.registry
    assert len([n for n in registry._tools]) == 3
    # Evicted names re-register on their next call.
    assert await governed.call_tool("tool_0", {}) == {"name": "tool_0"}
    assert len([n for n in registry._tools]) == 3


async def test_mcp_invalid_tool_names_denied_not_registered() -> None:
    class Session:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    governed = govern_mcp_session(
        Session(), allowed_tools=ALLOW_ALL_TOOLS, trace=False)
    for bad in ("", "  ", "x" * 600, "a\nb"):
        result = await governed.call_tool(bad, {})
        text = result["content"][0]["text"] \
            if isinstance(result, dict) else result.content[0].text
        assert "DENIED" in text
    assert len(governed._harness.registry._tools) == 0
    with pytest.raises(ValueError):
        govern_mcp_session(
            Session(), allowed_tools=ALLOW_ALL_TOOLS,
            max_registered_tools=0)


# --- 58 residual amount names ------------------------------------------------

_RESIDUAL_NAMES = (
    "amount_in_minor_units", "currency_amount", "rate_amount",
    "payment_method_amount", "subtotal", "withdrawal_sum",
)


def test_residual_amount_names_trigger_step_up() -> None:
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=10_000)
    for name in _RESIDUAL_NAMES:
        assert gate.requires_approval("charge", {name: 99_999}), name
    # Metadata suffixes still do not bind.
    for name in ("amount_currency", "amount_rate", "amount_method",
                 "price_id", "total_count", "amount_type"):
        assert not gate.requires_approval("charge", {name: "x"}), name


def test_residual_amount_names_bind_delegation_ceiling() -> None:
    for name in _RESIDUAL_NAMES:
        with pytest.raises(Exception) as excinfo:
            HumanApprovalGate().request_approval(
                "charge",
                lambda _r: ApprovalDecision(
                    approver="m",
                    delegation=Delegation(max_amount=100)),
                tool_name="charge", arguments={name: 99_999})
        assert getattr(excinfo.value, "reason_code", None) is \
            DenialReason.DELEGATION_CEILING, name


# --- 26 failed tool books estimate; denial refunds ---------------------------

def test_executed_failure_books_denial_refunds() -> None:
    budget = BudgetTracker(max_cost_usd=2.0)
    harness = Harness(
        allowed_tools=["charge", "ok"], trace=False, budget=budget,
        estimated_cost_usd=0.5)

    @harness.govern
    def charge() -> str:
        raise RuntimeError("charged then timed out")

    @harness.govern
    def ok() -> str:
        return "ok"

    with pytest.raises(GovernanceDenied):
        charge()
    assert budget.total_cost_usd == pytest.approx(0.5)
    # Non-allowlisted denial never executed: no charge.
    with pytest.raises(GovernanceDenied):
        asyncio.run(harness.call("nope", {}))
    assert budget.total_cost_usd == pytest.approx(0.5)
    assert ok() == "ok"
    assert budget.total_cost_usd == pytest.approx(1.0)


# --- 43 wrap(original) twice --------------------------------------------------

def test_wrap_original_twice_idempotent() -> None:
    harness = Harness(allowed_tools=["pay"], trace=False)

    def pay(amount: float) -> str:
        return "ok"

    first = harness.wrap(pay)
    assert harness.wrap(pay) is first
    assert first(1) == "ok"
    # Same original under another name is a separate governed tool.
    harness2 = Harness(allowed_tools=["pay", "pay2"], trace=False)
    assert harness2.wrap(pay) is not harness2.wrap(pay, name="pay2")


async def test_wrap_original_twice_async() -> None:
    harness = Harness(allowed_tools=["pay"], trace=False)

    async def pay() -> str:
        return "ok"

    first = harness.wrap(pay)
    assert harness.wrap(pay) is first
    assert await first() == "ok"


# --- 55 audit_policy propagation / mutable allowlist --------------------------

def test_audit_policy_assignment_validated_and_propagated() -> None:
    harness = Harness(allowed_tools=["x"], trace=False)
    harness.audit_policy = "best_effort"
    assert harness.runner.audit_policy == "best_effort"
    harness.runner.audit_policy = "fail_closed"
    assert harness.audit_policy == "fail_closed"
    with pytest.raises(ValueError):
        harness.audit_policy = "bogus"  # type: ignore[assignment]
    with pytest.raises(ValueError):
        harness.runner.audit_policy = "bogus"  # type: ignore[assignment]
    with pytest.raises(ValueError):
        Harness(allowed_tools=["x"], trace=False,
                audit_policy="")  # type: ignore[arg-type]


def test_adapter_bogus_falsy_audit_policy_raises() -> None:
    class Session:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {}

    with pytest.raises(ValueError):
        govern_mcp_session(
            Session(), allowed_tools=["x"], trace=False,
            audit_policy="")  # type: ignore[arg-type]


def test_runner_allowed_tools_not_mutable_from_outside() -> None:
    registry = ToolRegistry()
    registry.register(lambda: "ok", name="ok")
    runner = ToolRunner(registry=registry, allowed_tools=["ok"])
    runner.allowed_tools.append("evil")  # mutates the copy only
    assert runner.allowed_tools == ["ok"]
    result = asyncio.run(runner.execute("evil", {}))
    assert result.reason_code is DenialReason.NOT_ALLOWLISTED
    with pytest.raises(ValueError):
        runner.allowed_tools = "ok"  # type: ignore[assignment]
    runner.allowed_tools = ["ok", "also_ok"]
    assert runner.allowed_tools == ["ok", "also_ok"]
    runner.approval_required_tools.add("ok")
    assert runner.approval_required_tools == set()


# --- 51 lone surrogate ---------------------------------------------------------

class _Out(BaseModel):
    query: str


def test_lone_surrogate_guard_violation_not_raw_error() -> None:
    guard = ExecutableGuard(_Out, PayloadBounds(max_bytes=1000))
    with pytest.raises(GuardViolationError):
        guard.check_bounds('{"query": "\ud800"}')
    with pytest.raises(GuardViolationError):
        guard.validate('{"query": "\ud800"}')


# --- 46/16 packaging claims ----------------------------------------------------

def test_packaging_claims_aligned() -> None:
    root = Path(__file__).resolve().parents[2]
    pyproject = (root / "pyproject.toml").read_text()
    assert '"Typing :: Typed"' in pyproject
    assert 'requires-python = ">=3.11"' in pyproject
    assert "Python :: 3.10" not in pyproject
    assert (root / "src/airframe/py.typed").exists()
    assert "3.10" not in (root / "README.md").read_text()


# --- 67 deep benign payload ------------------------------------------------------

def test_deep_benign_payload_no_forced_approval() -> None:
    deep: dict[str, Any] = {"note": "hello"}
    for _ in range(64):
        deep = {"x": deep}
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=10_000)
    assert not gate.requires_approval("pay", deep)
    deep_amount: dict[str, Any] = {"amount": 99_999}
    for _ in range(64):
        deep_amount = {"x": deep_amount}
    assert gate.requires_approval("pay", deep_amount)


# --- 68 changelog breaking validations -------------------------------------------

def test_changelog_documents_round6_breaking_changes() -> None:
    root = Path(__file__).resolve().parents[2]
    unreleased = (root / "CHANGELOG.md").read_text().split("## [0.4.0]")[0]
    for marker in (
        "per-tool", "cooldown", "pin", "book the estimated",
        "registration cap", ">=3.11",
    ):
        assert marker in unreleased, marker
