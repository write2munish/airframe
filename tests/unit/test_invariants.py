"""Adversarial invariant/fuzz suite (#70 round 7).

Reviewer rounds kept finding fail-open/availability holes that
example-based tests missed because they confirmed the fix's own
assumptions. This suite probes like an attacker instead: seeded
random payloads (nested, huge numbers, unicode, spaced names,
junk tools) asserting invariants, not examples:

- never fail open past a rule / ceiling / step-up threshold;
- never a raw crash — only typed governance outcomes;
- budget never overspends beyond booked actuals, holds settle;
- the stall breaker never locks a healthy tool from junk calls;
- the MCP registration cap never locks out a real tool.

Seeded stdlib ``random`` (hypothesis is not a dev dependency):
deterministic in CI, failure messages carry seed + iteration.
"""

from __future__ import annotations

import asyncio
import random
from decimal import Decimal
from fractions import Fraction
from typing import Any

import pytest

from airframe import (
    ALLOW_ALL_TOOLS,
    ApprovalDecision,
    ApprovalRule,
    BudgetTracker,
    Delegation,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
    NoSideEffectError,
    StallDetectedError,
    StallDetector,
)
from airframe.governance.errors import ApprovalRejectedError
from airframe.integrations.mcp import govern_mcp_session

pytestmark = pytest.mark.slow

_BENIGN_KEYS = (
    "total_pages", "total_items", "minor_version", "max_value",
    "default_value", "sum_of_squares", "sum", "align",
    "price_id", "total_count", "amount_currency", "note",
    "page", "cursor", "label_üñïçødé", "Refund Payment",
    "total_records", "min_value", "expense_category", "tax_rate",
)
_AMOUNT_KEYS = (
    "amount", "amount_inr", "refund_amount", "grand_total",
    "totalAmount", "amount_cents", "unit_price", "payout",
    "currency_amount", "subtotal", "withdrawal_sum",
    # Item 79: strong token + count ending, total/value shapes.
    "amount_per_item", "price_per_item", "cost_per_page",
    "total_due", "total_paid", "total_payable",
    "max_transfer_value",
)
_JUNK_VALUES: tuple[Any, ...] = (
    None, True, False, 0, -1, 3.5, float("nan"), float("inf"),
    Decimal("NaN"), Decimal("99999"), Fraction(10**50, 3),
    10**400, "99999", "99999x", "", "üñïçødé 💸", b"bytes",
    [1, 2, 3], {"nested": 1},
)


def _wrap(rng: random.Random, payload: dict[str, Any]) -> dict[str, Any]:
    """Nest a payload under random wrappers/lists."""
    current: Any = payload
    for _ in range(rng.randrange(0, 5)):
        wrapper = rng.choice(("payment", "x", "data", "items"))
        if rng.random() < 0.3:
            current = {wrapper: [current]}
        else:
            current = {wrapper: current}
    return current if isinstance(current, dict) else {"x": current}


def _junk_fields(rng: random.Random) -> dict[str, Any]:
    return {
        rng.choice(_BENIGN_KEYS): rng.choice(_JUNK_VALUES)
        for _ in range(rng.randrange(0, 5))
    }


def _benign_huge(rng: random.Random) -> dict[str, Any]:
    return {
        key: rng.choice((500, 10**9, -10**9))
        for key in rng.sample(_BENIGN_KEYS[:8], rng.randrange(1, 6))
    }


# --- never fail open past rule / ceiling / step-up --------------------------

def test_fuzz_amount_never_fails_open() -> None:
    rng = random.Random(20261224)
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=100)
    rule = ApprovalRule("charge", "amount", gt=100)
    for i in range(400):
        amount = rng.choice((101, 500, 99_999, -99_999, 10**400))
        payload = _wrap(rng, {"amount": amount, **_junk_fields(rng)})
        assert gate.requires_approval("charge", payload), (
            f"step-up fail-open seed-iter {i}: amount={amount!r}")
        assert rule.matches("charge", payload), (
            f"rule fail-open seed-iter {i}: amount={amount!r}")
        with pytest.raises(ApprovalRejectedError):
            HumanApprovalGate().request_approval(
                "charge",
                lambda _r: ApprovalDecision(
                    approver="m",
                    delegation=Delegation(max_amount=100)),
                tool_name="charge", arguments=payload)


def test_fuzz_benign_fields_never_trip_ceilings() -> None:
    rng = random.Random(20261225)
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=100)
    for i in range(400):
        payload = {"amount": rng.choice((0, 5, 100, -5)),
                   **_benign_huge(rng)}
        payload = _wrap(rng, payload) if rng.random() < 0.5 else payload
        assert not gate.requires_approval("charge", payload), (
            f"benign trip seed-iter {i}: {payload!r}")
        decision = HumanApprovalGate().request_approval(
            "charge",
            lambda _r: ApprovalDecision(
                approver="m", delegation=Delegation(max_amount=100)),
            tool_name="charge", arguments=payload)
        assert decision.approved


def test_fuzz_auto_detected_amount_keys_bind() -> None:
    rng = random.Random(20261226)
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=100)
    for i in range(300):
        key = rng.choice(_AMOUNT_KEYS)
        payload = _wrap(rng, {key: rng.choice((500, -500, 10**30)),
                              **_benign_huge(rng)})
        assert gate.requires_approval("charge", payload), (
            f"auto-detect miss seed-iter {i}: key={key}")


# --- never a raw crash --------------------------------------------------------

def test_fuzz_gate_never_raw_crashes() -> None:
    rng = random.Random(20261227)
    gate = HumanApprovalGate(
        rules=[ApprovalRule("charge", "amount", gt=100)],
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=100)
    for i in range(500):
        payload: dict[str, Any] = {}
        for _ in range(rng.randrange(0, 6)):
            key = rng.choice(_AMOUNT_KEYS + _BENIGN_KEYS + ("x",))
            payload[key] = rng.choice(_JUNK_VALUES)
        payload = _wrap(rng, payload)
        if rng.random() < 0.05:
            payload["self"] = payload  # cycle
        result = gate.requires_approval("charge", payload)
        assert isinstance(result, bool), f"seed-iter {i}"
        try:
            HumanApprovalGate().request_approval(
                "charge",
                lambda _r: ApprovalDecision(
                    approver="m",
                    delegation=Delegation(max_amount=100)),
                tool_name="charge", arguments=payload)
        except ApprovalRejectedError:
            pass  # typed denial is the only acceptable failure


def test_fuzz_harness_call_typed_outcomes_only() -> None:
    rng = random.Random(20261228)
    executed: list[float] = []
    harness = Harness(
        allowed_tools=["pay"], trace=False,
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("pay", "amount", gt=100)]),
        approval_callback=lambda _r: False)

    @harness.govern
    def pay(amount: float = 0.0, **kwargs: Any) -> str:
        executed.append(amount)
        return "ok"

    for i in range(300):
        amount = rng.choice(
            (0, 5, 100, 101, 99_999, -99_999, float("nan"),
             float("inf"), "50", "99999", "junk", None, True,
             10**400))
        args: dict[str, Any] = {"amount": amount, **_junk_fields(rng)}
        try:
            assert pay(**args) == "ok"  # type: ignore[arg-type]
        except GovernanceDenied:
            pass  # typed denial only; anything else fails the test
        else:
            # Executed only within the rule threshold: validation
            # coerces first ("50" -> 50.0, True -> 1.0), and the
            # rule binds the coerced value the tool actually saw.
            assert executed and abs(executed[-1]) <= 100, (
                f"fail-open execution seed-iter {i}: {amount!r}")
    assert all(abs(a) <= 100 for a in executed)


# --- budget invariant ---------------------------------------------------------

def test_fuzz_budget_never_overspends_and_settles() -> None:
    rng = random.Random(20261229)
    budget = BudgetTracker(max_cost_usd=1.0)
    harness = Harness(
        allowed_tools=["charge"], trace=False, budget=budget,
        estimated_cost_usd=0.25)
    chargeable = 0

    @harness.govern
    def charge(mode: str) -> str:
        if mode == "bad_input":
            raise NoSideEffectError("bad input")
        if mode == "timeout":
            raise RuntimeError("charged then timed out")
        return "ok"

    for i in range(200):
        mode = rng.choice(("ok", "bad_input", "timeout", "junk_tool"))
        try:
            if mode == "junk_tool":
                asyncio.run(harness.call(f"junk_{i}", {}))
            else:
                charge(mode=mode)
                chargeable += 1
        except GovernanceDenied as err:
            if mode in ("ok", "timeout") and err.executed:
                chargeable += 1
        # Invariants after every call: holds settled, books exact,
        # never past the ceiling (no pin-deadline expiry here).
        assert budget.reserved_cost_usd == 0.0, f"seed-iter {i}"
        assert budget.total_cost_usd == pytest.approx(
            min(1.0, 0.25 * chargeable)), f"seed-iter {i}"
        assert budget.total_cost_usd <= 1.0 + 1e-9


# --- breaker availability -------------------------------------------------------

def test_fuzz_junk_never_locks_healthy_tool() -> None:
    rng = random.Random(20261230)
    detector = StallDetector(stall_threshold=3)
    harness = Harness(
        allowed_tools=["good", "flaky"], trace=False,
        stall_detector=detector)

    @harness.govern
    def good() -> str:
        return "ok"

    @harness.govern
    def flaky() -> str:
        raise RuntimeError("boom")

    junk_names = [
        "junk", "Refund Payment", "üñïçødé", "delete_everything",
        "good2", "GOOD", " good", "x" * 100,
    ]
    for i in range(200):
        action = rng.choice(("junk", "good", "flaky", "bad_args"))
        if action == "junk":
            with pytest.raises(GovernanceDenied):
                asyncio.run(harness.call(rng.choice(junk_names), {}))
        elif action == "bad_args":
            with pytest.raises(GovernanceDenied):
                good(unexpected=rng.choice(_JUNK_VALUES))  # type: ignore[call-arg]
        elif action == "flaky":
            with pytest.raises((GovernanceDenied, StallDetectedError)):
                flaky()
        # Healthy tool always runs, whatever junk/flaky did.
        assert good() == "ok", f"healthy locked seed-iter {i}"
        assert not detector.is_open_for("good")


# --- MCP cap availability ---------------------------------------------------------

async def test_fuzz_mcp_cap_never_locks_real_tool() -> None:
    rng = random.Random(20261231)

    class WithList:
        def __init__(self) -> None:
            self.executed: list[str] = []

        async def list_tools(self) -> dict[str, Any]:
            return {"tools": [{"name": "get_balance"},
                              {"name": "Refund Payment"}]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            self.executed.append(name)
            return {"name": name}

    session = WithList()
    governed = govern_mcp_session(
        session, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        max_registered_tools=4)
    for i in range(300):
        invented = rng.choice((
            f"invented_{i}", f"üñï_{i}", f"Spaced Tool {i}",
            f"get_balance_{i}",
        ))
        result = await governed.call_tool(invented, {})
        text = result["content"][0]["text"] \
            if isinstance(result, dict) else result.content[0].text
        assert "DENIED" in text, f"seed-iter {i}"
        assert len(governed._harness.registry._tools) <= 4
        if i % 50 == 0:
            assert await governed.call_tool("get_balance", {}) == {
                "name": "get_balance"}
            assert await governed.call_tool("Refund Payment", {}) == {
                "name": "Refund Payment"}
    assert all(
        name in ("get_balance", "Refund Payment")
        for name in session.executed)


async def test_fuzz_mcp_lru_without_list_tools() -> None:
    rng = random.Random(20270101)

    class NoList:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    governed = govern_mcp_session(
        NoList(), allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        max_registered_tools=4)
    for i in range(300):
        name = rng.choice((
            f"invented_{i}", "get_balance", f"üñï_{i}",
            "Refund Payment",
        ))
        # Every name forwards under ALLOW_ALL (server decides);
        # the invariant is bounded registry + real tools work.
        assert await governed.call_tool(name, {}) == {"name": name}, (
            f"seed-iter {i}")
        assert len(governed._harness.registry._tools) <= 4
