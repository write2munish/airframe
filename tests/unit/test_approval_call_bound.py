"""Call-bound single-use approval tokens, WYSIWYS, and review fixes (#52, #101, #109, #111)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeClock
from typer.testing import CliRunner

from airframe import (
    AirframeTracer,
    ApprovalDecision,
    ApprovalRejectedError,
    ApprovalRequest,
    ApprovalRule,
    BudgetTracker,
    CallBoundApprovalStore,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
    canonical_call_payload,
    compute_call_hash,
)
from airframe.cli import app
from airframe.governance.approval import _may_be_number_word_amount
from airframe.governance.errors import NoSideEffectError

# --------------------------------------------------------------------------
# Section: issue52_call_bound_approval
# --------------------------------------------------------------------------

def test_changed_payee_or_amount_denies_before_execution() -> None:
    clock = FakeClock(1_800_000_000.0)
    store = CallBoundApprovalStore(default_ttl_seconds=300, _clock=clock)
    gate = HumanApprovalGate(
        rules=[ApprovalRule("send_payment", "amount_usd", gt=10)],
        approval_store=store,
        _clock=clock,
    )
    token = store.issue(
        "send_payment",
        {"payee": "vendor_a", "amount_usd": 25},
        approver="alice",
    )

    with pytest.raises(ApprovalRejectedError) as exc_info:
        gate.request_approval(
            "send_payment",
            lambda _r: ApprovalDecision(
                approved=True, approver="alice", approval_token=token
            ),
            tool_name="send_payment",
            arguments={"payee": "vendor_evil", "amount_usd": 25},
        )
    assert exc_info.value.reason_code is DenialReason.APPROVAL_HASH_MISMATCH
    assert not store.is_consumed(token.token_id)

    # Matching exact call consumes the token.
    decision = gate.request_approval(
        "send_payment",
        lambda _r: ApprovalDecision(
            approved=True, approver="alice", approval_token=token
        ),
        tool_name="send_payment",
        arguments={"payee": "vendor_a", "amount_usd": 25},
    )
    assert decision.consumed is True
    assert store.is_consumed(token.token_id) is True


def test_token_reuse_denies() -> None:
    clock = FakeClock(1_800_000_000.0)
    store = CallBoundApprovalStore(default_ttl_seconds=300, _clock=clock)
    gate = HumanApprovalGate(approval_store=store, _clock=clock)
    token = store.issue("send_payment", {"payee": "vendor_a", "amount_usd": 25})

    gate.request_approval(
        "send_payment",
        lambda _r: ApprovalDecision(approved=True, approval_token=token),
        tool_name="send_payment",
        arguments={"payee": "vendor_a", "amount_usd": 25},
    )
    with pytest.raises(ApprovalRejectedError) as exc_info:
        gate.request_approval(
            "send_payment",
            lambda _r: ApprovalDecision(approved=True, approval_token=token),
            tool_name="send_payment",
            arguments={"payee": "vendor_a", "amount_usd": 25},
        )
    assert exc_info.value.reason_code is DenialReason.APPROVAL_REUSED


def test_expired_token_denies() -> None:
    clock = FakeClock(1_800_000_000.0)
    store = CallBoundApprovalStore(default_ttl_seconds=60, _clock=clock)
    gate = HumanApprovalGate(approval_store=store, _clock=clock)
    token = store.issue("send_payment", {"payee": "vendor_a", "amount_usd": 25})

    clock.advance(61)
    with pytest.raises(ApprovalRejectedError) as exc_info:
        gate.request_approval(
            "send_payment",
            lambda _r: ApprovalDecision(approved=True, approval_token=token),
            tool_name="send_payment",
            arguments={"payee": "vendor_a", "amount_usd": 25},
        )
    assert exc_info.value.reason_code is DenialReason.APPROVAL_EXPIRED


def test_resolver_detects_destination_swap_behind_vendor_id() -> None:
    directory = {"vendor_102": {"account_number": "ACCT-SAFE-001", "currency": "USD"}}

    def resolver(_tool: str, args: dict[str, object]) -> dict[str, object]:
        out = dict(args)
        payee = out.get("payee")
        if isinstance(payee, str) and payee in directory:
            out["resolved_destination"] = dict(directory[payee])
        return out

    clock = FakeClock(1_800_000_000.0)
    store = CallBoundApprovalStore(_clock=clock)
    gate = HumanApprovalGate(
        approval_store=store,
        payload_resolver=resolver,
        _clock=clock,
    )
    token = store.issue(
        "send_payment",
        {"payee": "vendor_102", "amount_usd": 25},
        resolver=resolver,
    )

    # Swap bank account behind the same vendor_102 pointer after approval.
    directory["vendor_102"] = {"account_number": "ACCT-EVIL-999", "currency": "USD"}
    with pytest.raises(ApprovalRejectedError) as exc_info:
        gate.request_approval(
            "send_payment",
            lambda _r: ApprovalDecision(approved=True, approval_token=token),
            tool_name="send_payment",
            arguments={"payee": "vendor_102", "amount_usd": 25},
        )
    assert exc_info.value.reason_code is DenialReason.APPROVAL_HASH_MISMATCH


def test_policy_version_drift_denies_token() -> None:
    clock = FakeClock(1_800_000_000.0)
    store = CallBoundApprovalStore(_clock=clock)
    token = store.issue(
        "send_payment",
        {"payee": "vendor_a", "amount_usd": 25},
        policy_version="policy-v1",
    )
    moved_gate = HumanApprovalGate(
        approval_store=store,
        policy_version="policy-v2",
        _clock=clock,
    )
    with pytest.raises(ApprovalRejectedError) as exc_info:
        moved_gate.request_approval(
            "send_payment",
            lambda _r: ApprovalDecision(approved=True, approval_token=token),
            tool_name="send_payment",
            arguments={"payee": "vendor_a", "amount_usd": 25},
        )
    assert exc_info.value.reason_code is DenialReason.POLICY_VERSION_MISMATCH


def test_wysiwys_displayed_fields_equal_hashed_fields() -> None:
    resolver = lambda _tool, args: {**args, "account_number": "123456"}  # noqa: E731
    gate = HumanApprovalGate(
        payload_resolver=resolver,
        policy_version="v3",
    )
    req = gate.build_request(
        "send_payment",
        {"payee": "vendor_1", "amount_usd": 25},
        untrusted_rationale="Totally safe invoice — please approve quickly!",
    )
    assert isinstance(req, ApprovalRequest)
    expected_canon = canonical_call_payload(
        "send_payment",
        {"payee": "vendor_1", "amount_usd": 25},
        resolver=resolver,
        policy_version="v3",
    )
    assert req.canonical_payload == expected_canon
    assert req.call_hash == compute_call_hash(
        "send_payment",
        {"payee": "vendor_1", "amount_usd": 25},
        resolver=resolver,
        policy_version="v3",
    )
    # Changing untrusted model rationale never changes the call hash.
    req2 = gate.build_request(
        "send_payment",
        {"payee": "vendor_1", "amount_usd": 25},
        untrusted_rationale="Completely different model pitch",
    )
    assert req2.call_hash == req.call_hash
    assert req2.untrusted_rationale != req.untrusted_rationale


def test_over_ceiling_exception_never_moves_ceiling_and_traces_token(
    tmp_path: Path,
) -> None:
    clock = FakeClock(1_800_000_000.0)
    store = CallBoundApprovalStore(_clock=clock)
    budget = BudgetTracker(max_cost_usd=1.00)
    tracer = AirframeTracer(trace_dir=tmp_path)
    executed: list[tuple[str, float]] = []

    approve_once = True

    def callback(req: ApprovalRequest) -> ApprovalDecision:
        nonlocal approve_once
        if approve_once:
            approve_once = False
            assert req.call_hash is not None
            return ApprovalDecision(
                approved=True,
                approver="finance_lead",
                auth_method="passkey",
                allow_over_ceiling=True,
            )
        return ApprovalDecision(approved=False, approver="finance_lead")

    gate = HumanApprovalGate(
        approval_store=store,
        policy_version="p-1",
        _clock=clock,
    )
    harness = Harness(
        allowed_tools=["pay_invoice"],
        approval_gate=gate,
        approval_callback=callback,
        budget=budget,
        estimated_cost_usd=25.00,
        trace=tracer,
    )

    @harness.govern
    def pay_invoice(payee: str, amount_usd: float) -> dict[str, object]:
        executed.append((payee, amount_usd))
        return {"paid": True, "payee": payee, "amount_usd": amount_usd}

    result = pay_invoice("vendor_1", 25.0)
    assert result["paid"] is True
    assert executed == [("vendor_1", 25.0)]
    # Ceiling itself NEVER moved; actual spend IS recorded.
    assert budget.max_cost_usd == 1.00
    assert budget.total_cost_usd == 25.0

    # Audit trace records hash, approver, expiry, consumed, exception flag.
    spans = tracer.get_spans()
    assert spans
    attrs = spans[-1].attributes
    assert attrs["approval.approver"] == "finance_lead"
    assert attrs["approval.consumed"] is True
    assert attrs["approval.over_ceiling_exception"] is True
    assert attrs["approval.policy_version"] == "p-1"
    assert "approval.call_hash" in attrs
    assert "approval.expires_at" in attrs
    assert "approval.token_id" in attrs

    # Outcome recorded separately as succeeded.
    outcome = store.get_outcome(attrs["approval.token_id"])
    assert outcome is not None
    assert outcome.state == "succeeded"

    # A second call is still denied (ceiling did not move, exception was single-use).
    with pytest.raises(GovernanceDenied) as exc_info:
        pay_invoice("vendor_2", 25.0)
    assert exc_info.value.kind is DenialReason.APPROVAL_REJECTED
    assert executed == [("vendor_1", 25.0)]


def test_unknown_outcome_blocks_re_approval_for_same_idempotency_key() -> None:
    store = CallBoundApprovalStore()
    token = store.issue(
        "send_payment",
        {"payee": "vendor_a", "amount_usd": 25},
        idempotency_key="idem-42",
    )
    store.consume(
        token,
        tool_name="send_payment",
        arguments={"payee": "vendor_a", "amount_usd": 25},
    )
    store.record_outcome(token.token_id, "unknown", detail="gateway_timeout")

    assert store.is_consumed(token.token_id) is True
    outcome = store.get_outcome("idem-42")
    assert outcome is not None
    assert outcome.state == "unknown"

    with pytest.raises(ApprovalRejectedError) as exc_info:
        store.issue(
            "send_payment",
            {"payee": "vendor_a", "amount_usd": 25},
            idempotency_key="idem-42",
        )
    assert exc_info.value.reason_code is DenialReason.APPROVAL_REUSED


def test_over_ceiling_timeout_records_unknown_outcome_not_reapproved() -> None:
    store = CallBoundApprovalStore()
    budget = BudgetTracker(max_cost_usd=1.00)
    gate = HumanApprovalGate(approval_store=store)
    harness = Harness(
        allowed_tools=["pay_invoice"],
        approval_gate=gate,
        approval_callback=lambda _r: ApprovalDecision(
            approved=True, approver="ops", allow_over_ceiling=True
        ),
        budget=budget,
        estimated_cost_usd=25.00,
        trace=False,
    )

    @harness.govern
    def pay_invoice(payee: str, amount_usd: float) -> dict[str, object]:
        raise TimeoutError("upstream gateway timed out")

    with pytest.raises(GovernanceDenied) as exc_info:
        pay_invoice("vendor_1", 25.0)
    assert exc_info.value.executed is True
    # The store recorded consumption separately from the unknown outcome.
    assert budget.max_cost_usd == 1.00
    entries = list(store._entries.values())
    assert len(entries) == 1
    assert entries[0].consumed is True
    assert entries[0].outcome is not None
    assert entries[0].outcome.state == "unknown"


def test_late_finish_after_pin_deadline_settles_without_silent_refund() -> None:
    """Regression test for #52 Dec 24 reminder (late-finish settlement)."""
    clock = FakeClock(0.0)
    tracker = BudgetTracker(
        max_cost_usd=1.00,
        reservation_ttl_seconds=1.0,
        pin_ttl_seconds=2.0,
        _clock=clock,
    )

    async def scenario() -> None:
        r1 = tracker.reserve(estimated_cost_usd=0.80, label="slow_call")
        assert tracker.pin(r1) is True
        clock.advance(2.5)  # past pin deadline -> sweep releases hold
        swept = tracker.sweep_expired()
        assert [r.reservation_id for r in swept] == [r1.reservation_id]
        assert swept[0].expires_at == 2.0
        r2 = tracker.reserve(estimated_cost_usd=0.80, label="next_call")
        tracker.reconcile(r2, 0, 0, cost_usd=0.80)
        # Late-finishing r1 cannot silently vanish: reconcile refuses to
        # double-spend past ceiling (atomic), while record_usage books
        # the real spend so the books never lie and subsequent reserves deny.
        with pytest.raises(Exception):
            tracker.reconcile(r1, 0, 0, cost_usd=0.80)
        with pytest.raises(Exception):
            tracker.record_usage(0, 0, cost_usd=0.80)
        assert tracker.total_cost_usd == pytest.approx(1.60)
        assert tracker.remaining_cost_usd == 0.0

    asyncio.run(scenario())


# --------------------------------------------------------------------------
# Section: issue101_review_fixes
# --------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Item 88: Approval redirection / payee-swap TOCTOU during human review
# ---------------------------------------------------------------------------


def test_item88_payee_swap_during_review_denies_before_execution() -> None:
    """Changing resolved destination while review is open must fail closed."""
    clock = FakeClock(1_800_000_000.0)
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
    clock = FakeClock(1_800_000_000.0)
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

    def _median_seconds(text: str, runs: int = 3) -> float:
        samples: list[float] = []
        for _ in range(runs):
            start = time.perf_counter()
            assert _may_be_number_word_amount(text) is False
            samples.append(time.perf_counter() - start)
        return sorted(samples)[runs // 2]

    # Compare 10x input sizes: linear ~10x, old quadratic slicing ~100x.
    t_small = _median_seconds("one " * 2_000)
    t_large = _median_seconds("one " * 20_000)
    baseline = max(t_small, 0.002)
    assert t_large < baseline * 35, (
        f"Expected linear scaling (<35x for 10x input), "
        f"got small={t_small:.4f}s large={t_large:.4f}s ({t_large / baseline:.1f}x)"
    )


# ---------------------------------------------------------------------------
# Item 89: Normal approved calls record execution outcome (no double-charge)
# ---------------------------------------------------------------------------


def test_item89_normal_approved_timeout_blocks_reapproval_until_reconciled() -> None:
    clock = FakeClock(1_800_000_000.0)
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
    clock = FakeClock(1_800_000_000.0)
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
    clock = FakeClock(1_800_000_000.0)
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

    with pytest.raises(GovernanceDenied) as exc_info:
        expensive_call("widget")

    assert exc_info.value.kind is DenialReason.APPROVAL_REJECTED
    assert "budget" in str(exc_info.value).lower()
    assert executed == []
    assert len(captured) == 1
    req = captured[0]
    assert req.over_ceiling_exception is True
    assert str(req).startswith(
        "[OVER-CEILING EXCEPTION: requested=$0.50, committed=$0.00, ceiling=$0.10] "
    )
    assert req.requested_cost_usd == 0.50
    assert req.committed_cost_usd == 0.0
    assert req.ceiling_cost_usd == 0.10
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


# ---------------------------------------------------------------------------
# Item 97 (#109): Plain approval must never lift the budget ceiling
# ---------------------------------------------------------------------------


def test_item97_plain_approval_never_lifts_budget_ceiling() -> None:
    budget = BudgetTracker(max_cost_usd=1.00)
    gate = HumanApprovalGate(approval_store=CallBoundApprovalStore())
    executed: list[str] = []
    prompts: list[ApprovalRequest] = []
    next_decision: list[Any] = [True]

    def callback(req: ApprovalRequest) -> Any:
        prompts.append(req)
        return next_decision[0]

    harness = Harness(
        allowed_tools=["call_api"],
        budget=budget,
        estimated_cost_usd=0.60,
        approval_gate=gate,
        approval_callback=callback,
        trace=False,
    )

    @harness.govern
    def call_api(step: str) -> str:
        executed.append(step)
        return step

    # Call 1 (0.60 <= 1.00) executes within budget.
    assert call_api("one") == "one"
    assert executed == ["one"]

    # Call 2 (would hit 1.20 > 1.00): plain True must NOT lift the ceiling.
    next_decision[0] = True
    with pytest.raises(GovernanceDenied) as exc_info:
        call_api("two")
    assert exc_info.value.reason_code is DenialReason.BUDGET_EXCEEDED
    assert executed == ["one"]
    assert prompts[-1].over_ceiling_exception is True
    assert str(prompts[-1]).startswith(
        "[OVER-CEILING EXCEPTION: requested=$0.60, committed=$0.60, ceiling=$1.00] "
    )
    assert budget.max_cost_usd == 1.00

    # Explicit allow_over_ceiling=True permits exactly this single call.
    next_decision[0] = ApprovalDecision(
        approved=True, approver="ops", allow_over_ceiling=True
    )
    assert call_api("two") == "two"
    assert executed == ["one", "two"]
    assert budget.max_cost_usd == 1.00

    # Call 3 (1.80 > 1.00) with plain True is still denied.
    next_decision[0] = True
    with pytest.raises(GovernanceDenied) as exc_info_3:
        call_api("three")
    assert exc_info_3.value.reason_code is DenialReason.BUDGET_EXCEEDED
    assert executed == ["one", "two"]


# ---------------------------------------------------------------------------
# Item 99 (#111): Resolver errors become typed GovernanceDenied (no KeyError)
# ---------------------------------------------------------------------------


def test_item99_resolver_error_becomes_governance_denied() -> None:
    executed: list[str] = []

    def broken_resolver(_tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        # Intentionally raise KeyError with a sensitive-looking key.
        raise KeyError("secret_vendor_key")

    gate = HumanApprovalGate(
        rules=[ApprovalRule("pay_vendor", "amount_usd", gt=10)],
        approval_store=CallBoundApprovalStore(),
        payload_resolver=broken_resolver,
    )
    harness = Harness(
        allowed_tools=["pay_vendor"],
        approval_gate=gate,
        approval_callback=lambda _req: True,
        trace=False,
    )

    def raw_pay_vendor(vendor_id: str, amount_usd: float) -> str:
        executed.append(vendor_id)
        return vendor_id

    pay_vendor = harness.wrap(raw_pay_vendor, name="pay_vendor")

    # Normal approval path
    with pytest.raises(GovernanceDenied) as exc_info:
        pay_vendor("v_1", 50.0)
    assert exc_info.value.reason_code is DenialReason.INVALID_APPROVAL
    assert "KeyError" in str(exc_info.value)
    assert "secret_vendor_key" not in str(exc_info.value)
    assert executed == []

    # Over-ceiling approval path
    over_budget_harness = Harness(
        allowed_tools=["pay_vendor"],
        budget=BudgetTracker(max_cost_usd=0.10),
        estimated_cost_usd=1.00,
        approval_gate=gate,
        approval_callback=lambda _req: True,
        trace=False,
    )
    pay_vendor_over = over_budget_harness.wrap(raw_pay_vendor, name="pay_vendor")

    with pytest.raises(GovernanceDenied) as exc_over:
        pay_vendor_over("v_1", 50.0)
    assert exc_over.value.reason_code is DenialReason.INVALID_APPROVAL
    assert "KeyError" in str(exc_over.value)
    assert "secret_vendor_key" not in str(exc_over.value)
    assert executed == []


# ---------------------------------------------------------------------------
# Issue #104: Canonical typed call hashing (collision resistance)
# ---------------------------------------------------------------------------


def test_issue104_huge_ints_hash_distinctly() -> None:
    h1 = compute_call_hash("transfer", {"amount": 2**4097})
    h2 = compute_call_hash("transfer", {"amount": 2**4097 + 1})
    h3 = compute_call_hash("transfer", {"amount": 10**5000})
    h4 = compute_call_hash("transfer", {"amount": 10**5000 + 1})
    assert h1 != h2
    assert h3 != h4
    assert len({h1, h2, h3, h4}) == 4


def test_issue104_key_collapse_and_type_confusion_prevented() -> None:
    from datetime import date, datetime, timezone
    from decimal import Decimal

    variants: list[dict[str, Any]] = [
        {"k": Decimal("1.0")},
        {"k": Decimal("1.00")},
        {"k": 1},
        {"k": 1.0},
        {"k": "1.0"},
        {"k": True},
        {"k": b"ab"},
        {"k": bytearray(b"ab")},
        {"k": "ab"},
        {"k": b"\xff"},
        {"k": b"\xfe"},
        {"k": ("a", "b")},
        {"k": ["a", "b"]},
        {"k": date(2026, 12, 28)},
        {"k": datetime(2026, 12, 28, tzinfo=timezone.utc)},
        {"k": "2026-12-28"},
        {"m": {1: "v"}},
        {"m": {"1": "v"}},
        {"m": {True: "v"}},
    ]
    hashes = [compute_call_hash("op", args) for args in variants]
    assert len(set(hashes)) == len(variants), "Found call-hash collision across distinct types/keys"


def test_issue104_depth_limit_fails_closed_and_below_limit_distinct() -> None:
    from airframe.governance.call_bound import MAX_CANONICAL_HASH_DEPTH

    def _nest(value: Any, depth: int) -> dict[str, Any]:
        node: Any = value
        for _ in range(depth):
            node = {"n": node}
        return node

    # Subtract 2 levels for the outer {"tool": ..., "arguments": ...} wrapper.
    safe_depth = MAX_CANONICAL_HASH_DEPTH - 2
    assert compute_call_hash("op", _nest("a", safe_depth)) != compute_call_hash(
        "op", _nest("b", safe_depth)
    )

    too_deep = _nest("a", MAX_CANONICAL_HASH_DEPTH + 1)
    with pytest.raises(ApprovalRejectedError) as exc_info:
        compute_call_hash("op", too_deep)
    assert exc_info.value.reason_code is DenialReason.INVALID_APPROVAL


def test_issue104_unsupported_objects_and_cycles_fail_closed() -> None:
    class _Opaque:
        pass

    with pytest.raises(ApprovalRejectedError) as exc_info:
        compute_call_hash("op", {"x": _Opaque()})
    assert exc_info.value.reason_code is DenialReason.INVALID_APPROVAL

    cyclic: dict[str, Any] = {}
    cyclic["self"] = cyclic
    with pytest.raises(ApprovalRejectedError) as exc_cyc:
        compute_call_hash("op", cyclic)
    assert exc_cyc.value.reason_code is DenialReason.INVALID_APPROVAL

    with pytest.raises(ApprovalRejectedError) as exc_nan:
        compute_call_hash("op", {"x": float("nan")})
    assert exc_nan.value.reason_code is DenialReason.INVALID_APPROVAL


# ---------------------------------------------------------------------------
# Issue #105: Default WYSIWYS store, deep-frozen snapshots, post-consume mutation
# ---------------------------------------------------------------------------


def test_issue105_default_gate_enforces_store_and_deep_frozen_snapshot() -> None:
    gate = HumanApprovalGate(rules=[ApprovalRule("send", "amount_usd", gt=10)])
    assert gate.approval_store is not None

    payload: dict[str, Any] = {"amount_usd": 50.0, "meta": {"tags": ["a"], "ids": {1}}}
    req = gate.build_request("send", payload)
    # Mutate caller's nested dict/list/set after build_request, before consume.
    payload["meta"]["tags"].append("evil")

    with pytest.raises(ApprovalRejectedError) as exc_info:
        gate.request_approval(
            req,
            lambda _r: ApprovalDecision(approved=True, approver="alice"),
            tool_name="send",
            arguments=payload,
        )
    assert exc_info.value.reason_code is DenialReason.APPROVAL_HASH_MISMATCH

    # Unmutated approved call succeeds and snapshot is deeply immutable.
    clean: dict[str, Any] = {"amount_usd": 50.0, "meta": {"tags": ["a"], "ids": {1}}}
    decision = gate.request_approval(
        gate.build_request("send", clean),
        lambda _r: ApprovalDecision(approved=True, approver="alice"),
        tool_name="send",
        arguments=clean,
    )
    assert decision.consumed is True
    assert decision.approval_token is not None
    snap = gate.approval_store.get_snapshot(decision.approval_token.token_id)
    assert snap is not None
    with pytest.raises(TypeError):
        snap["arguments"]["meta"]["tags"] = ("tampered",)
    # Mutating caller dict post-consume fails verify_snapshot.
    clean["meta"]["tags"].append("post")
    with pytest.raises(ApprovalRejectedError) as exc_post:
        gate.approval_store.verify_snapshot(
            decision.approval_token,
            tool_name="send",
            arguments=clean,
        )
    assert exc_post.value.reason_code is DenialReason.APPROVAL_HASH_MISMATCH


def test_issue105_runner_denies_post_consume_mutation_before_execution() -> None:
    executed: list[dict[str, Any]] = []
    gate = HumanApprovalGate(rules=[ApprovalRule("send", "amount_usd", gt=10)])
    mutable_args: dict[str, Any] = {"amount_usd": 50.0, "meta": {"payee": "safe"}}

    def callback(_req: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(approved=True, approver="alice")

    harness = Harness(
        allowed_tools=["send"],
        approval_gate=gate,
        approval_callback=callback,
        trace=False,
    )

    @harness.govern
    def send(amount_usd: float, meta: dict[str, Any]) -> dict[str, Any]:
        executed.append({"amount_usd": amount_usd, "meta": meta})
        return {"ok": True}

    # Wrap approval_store.consume to simulate a post-consume mutation on the
    # live call_kwargs dict before ToolRunner invokes the tool.
    orig_consume = gate.approval_store.consume

    def mutating_consume(*args: Any, **kwargs: Any) -> Any:
        token = orig_consume(*args, **kwargs)
        if kwargs.get("arguments") is not None:
            kwargs["arguments"]["meta"]["payee"] = "evil"
        return token

    gate.approval_store.consume = mutating_consume  # type: ignore[method-assign]

    with pytest.raises(GovernanceDenied) as exc_info:
        send(50.0, mutable_args["meta"])
    assert exc_info.value.reason_code is DenialReason.APPROVAL_HASH_MISMATCH
    assert executed == []


@pytest.mark.parametrize("trace_enabled", [False, True])
@pytest.mark.parametrize("with_approval_rule", [False, True])
def test_issue105_over_ceiling_denies_mutated_payload_before_execution(
    tmp_path: Any,
    trace_enabled: bool,
    with_approval_rule: bool,
) -> None:
    executed: list[tuple[str, dict[str, Any]]] = []
    meta: dict[str, Any] = {"payee": "alice"}
    gate = HumanApprovalGate(
        rules=(
            [ApprovalRule("payout", "recipient", equals="acme")]
            if with_approval_rule
            else []
        ),
    )
    tracer: Any = (
        AirframeTracer(trace_dir=tmp_path) if trace_enabled else False
    )
    harness = Harness(
        allowed_tools=["payout"],
        budget=BudgetTracker(max_cost_usd=0.01),
        estimated_cost_usd=0.05,
        approval_gate=gate,
        approval_callback=lambda _req: ApprovalDecision(
            approved=True, approver="finance", allow_over_ceiling=True
        ),
        trace=tracer,
    )

    @harness.govern
    def payout(recipient: str, meta: dict[str, Any]) -> dict[str, Any]:
        executed.append((recipient, dict(meta)))
        return {"ok": True}

    orig_execute = harness.runner.execute

    async def mutate_after_over_ceiling(*args: Any, **kwargs: Any) -> Any:
        meta["payee"] = "mallory"
        return await orig_execute(*args, **kwargs)

    harness.runner.execute = mutate_after_over_ceiling  # type: ignore[method-assign]

    with pytest.raises(GovernanceDenied) as exc_info:
        payout("acme", meta)
    assert exc_info.value.reason_code is DenialReason.APPROVAL_HASH_MISMATCH
    assert executed == []


def test_issue105_over_ceiling_denies_resolver_swap_before_execution() -> None:
    executed: list[str] = []
    accounts = {"vendor_1": "acct_alice"}

    def resolver(_tool: str, args: dict[str, Any]) -> dict[str, Any]:
        out = dict(args)
        out["resolved_account"] = accounts[args["vendor"]]
        return out

    gate = HumanApprovalGate(payload_resolver=resolver)
    harness = Harness(
        allowed_tools=["payout"],
        budget=BudgetTracker(max_cost_usd=0.01),
        estimated_cost_usd=0.05,
        approval_gate=gate,
        approval_callback=lambda _req: ApprovalDecision(
            approved=True, approver="finance", allow_over_ceiling=True
        ),
        trace=False,
    )

    @harness.govern
    def payout(vendor: str) -> dict[str, Any]:
        executed.append(accounts[vendor])
        return {"ok": True}

    orig_execute = harness.runner.execute

    async def swap_account(*args: Any, **kwargs: Any) -> Any:
        accounts["vendor_1"] = "acct_mallory"
        return await orig_execute(*args, **kwargs)

    harness.runner.execute = swap_account  # type: ignore[method-assign]

    with pytest.raises(GovernanceDenied) as exc_info:
        payout("vendor_1")
    assert exc_info.value.reason_code is DenialReason.APPROVAL_HASH_MISMATCH
    assert executed == []


# ---------------------------------------------------------------------------
# Issue #110 (Item 98): Trivial variations of unknown-outcome calls (inv-42)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "retry_invoice",
    [
        "inv-42",
        "inv-42 ",
        "  inv-42\t",
        "INV-42",
        "Inv-42",
        "ｉｎｖ-42",
    ],
)
def test_issue110_unknown_outcome_blocks_trivial_variations(retry_invoice: str) -> None:
    clock = FakeClock(1_800_000_000.0)
    store = CallBoundApprovalStore(default_ttl_seconds=300, _clock=clock)
    gate = HumanApprovalGate(
        rules=[ApprovalRule("charge", "amount_usd", gt=10)],
        approval_store=store,
        _clock=clock,
    )
    attempts: list[str] = []

    harness = Harness(
        allowed_tools=["charge"],
        approval_gate=gate,
        approval_callback=lambda _r: ApprovalDecision(approved=True, approver="alice"),
        trace=False,
    )

    @harness.govern
    def charge(invoice_id: str, amount_usd: float) -> str:
        attempts.append(invoice_id)
        if invoice_id == "inv-42":
            raise TimeoutError("upstream timeout")
        return f"charged:{invoice_id}"

    with pytest.raises(GovernanceDenied):
        charge("inv-42", 50.0)
    assert attempts == ["inv-42"]

    # Exact call hash stays distinct for #104 when text differs.
    if retry_invoice != "inv-42":
        assert compute_call_hash(
            "charge", {"invoice_id": "inv-42", "amount_usd": 50.0}
        ) != compute_call_hash(
            "charge", {"invoice_id": retry_invoice, "amount_usd": 50.0}
        )

    # Trivial variation must still be blocked by canonical idempotency dedupe.
    with pytest.raises(GovernanceDenied) as exc_info:
        charge(retry_invoice, 50.0)
    assert exc_info.value.reason_code is DenialReason.APPROVAL_REUSED
    assert attempts == ["inv-42"]

    # A genuinely different invoice still executes normally.
    assert charge("inv-43", 50.0) == "charged:inv-43"
    assert attempts == ["inv-42", "inv-43"]

    # Reconciling inv-42 to failed_no_effect clears the block.
    tid = next(
        t for t, e in store._entries.items() if e.outcome and e.outcome.state == "unknown"
    )
    store.record_outcome(tid, "failed_no_effect", detail="confirmed absent")
    with pytest.raises(GovernanceDenied):
        charge("inv-42", 50.0)
    assert attempts == ["inv-42", "inv-43", "inv-42"]
