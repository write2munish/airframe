"""Tests for call-bound single-use approval tokens and WYSIWYS (#52)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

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


class _Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_changed_payee_or_amount_denies_before_execution() -> None:
    clock = _Clock()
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
    clock = _Clock()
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
    clock = _Clock()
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

    clock = _Clock()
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
    clock = _Clock()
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
    clock = _Clock()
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
    clock = _Clock(0.0)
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
