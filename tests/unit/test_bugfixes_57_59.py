"""Regression tests for #57 (numeric bypass), #58 (typed-param
validation), #59 (argument values leaking into reasons/traces)."""

from __future__ import annotations

import asyncio
import math
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Literal
from uuid import UUID

import pytest
from pydantic import BaseModel

from airframe import (
    ApprovalDecision,
    ApprovalRule,
    Delegation,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)
from airframe.telemetry import AirframeTracer, load_trace

SECRET = "SECRET_PII_cust_9999"


def _assert_trace_has_no_values(tracer: AirframeTracer, *values: str) -> None:
    """No argument value in any span's name, error or attributes.

    Parsed structurally: ids and nanosecond timestamps are excluded by
    construction, so a value like "9000" cannot false-positive inside
    an end_ns timestamp the way a raw-file substring search did.
    """
    spans = load_trace(tracer.trace_file)
    assert spans  # trace exists and is parseable
    for span in spans:
        fields = [span.name, span.error or "", repr(span.attributes)]
        for value in values:
            assert all(value not in field for field in fields), (
                f"{value!r} leaked into span {span.name!r}: {fields}"
            )


def _refund_harness(called: list, callback=None, **gate_kwargs) -> Harness:
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)],
        **gate_kwargs,
    )
    harness = Harness(
        allowed_tools=["refund_payment", "delete_customer_record"],
        approval_gate=gate,
        approval_callback=callback or (lambda request: False),
        trace=False,
    )

    @harness.govern
    def refund_payment(
        amount_inr: float, customer_id: str = "cust", amount: float = 0.0
    ) -> str:
        called.append(amount_inr)
        return "ok"

    harness.refund = refund_payment  # type: ignore[attr-defined]
    return harness


# --- #57: numeric bypass -------------------------------------------------

@pytest.mark.parametrize(
    "amount",
    [float("nan"), float("inf"), float("-inf"), -20000.0, "nan", "inf",
     "-20000", "20000"],
)
def test_57_rule_cannot_be_bypassed_numerically(amount) -> None:
    called: list = []
    harness = _refund_harness(called)
    with pytest.raises(GovernanceDenied):
        harness.refund(amount_inr=amount, customer_id=SECRET)
    assert called == []


@pytest.mark.parametrize("amount", [True, False])
def test_57_bool_is_not_an_amount(amount) -> None:
    # bool coerces to 1.0/0.0 in pydantic float fields; either way it
    # must not satisfy a >5000 rule silently *as a large amount*, and
    # a bool amount argument to the gate is never a verified amount.
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
    )
    assert gate.requires_approval(
        "refund_payment", {"amount_inr": amount}
    ) is False
    decision = ApprovalDecision(
        approved=True, approver="m", delegation=Delegation(max_amount=100)
    )
    gate2 = HumanApprovalGate()
    with pytest.raises(Exception):
        gate2.request_approval(
            "refund_payment", lambda r: decision,
            tool_name="refund_payment", arguments={"amount_inr": amount},
        )


def test_57_decoy_and_negative_delegation_ceiling() -> None:
    called: list = []
    approve = lambda r: ApprovalDecision(  # noqa: E731
        approved=True, approver="m",
        delegation=Delegation(max_amount=10000),
    )
    harness = _refund_harness(called, callback=approve)
    for args in (
        {"amount": 1, "amount_inr": 20000},
        {"amount": 1, "amount_inr": -20000},
        {"amount": -20000, "amount_inr": 6000},
    ):
        with pytest.raises(GovernanceDenied) as exc:
            harness.refund(customer_id=SECRET, **args)
        assert exc.value.kind is DenialReason.DELEGATION_CEILING
    assert called == []


def test_57_small_amount_still_executes() -> None:
    called: list = []
    harness = _refund_harness(called)
    assert harness.refund(amount_inr=100, customer_id=SECRET) == "ok"
    assert called == [100.0]


# --- #58: typed params with defaults -------------------------------------

class _Color(str, Enum):
    RED = "red"


def _typed_harness() -> tuple[Harness, dict]:
    harness = Harness(
        allowed_tools=["f_literal", "f_enum", "f_dt", "f_dec", "f_uuid"],
        approval_callback=lambda r: True,
        trace=False,
    )
    fns = {}

    @harness.govern
    def f_literal(mode: Literal["a", "b"] = "a") -> str:
        return mode

    @harness.govern
    def f_enum(color: _Color = _Color.RED) -> _Color:
        return color

    @harness.govern
    def f_dt(when: datetime = datetime(2026, 1, 1, tzinfo=timezone.utc)) -> datetime:
        return when

    @harness.govern
    def f_dec(price: Decimal = Decimal("1.50")) -> Decimal:
        return price

    @harness.govern
    def f_uuid(uid: UUID = UUID(int=1)) -> UUID:
        return uid

    fns = {"f_literal": f_literal, "f_enum": f_enum, "f_dt": f_dt,
           "f_dec": f_dec, "f_uuid": f_uuid}
    return harness, fns


@pytest.mark.parametrize(
    "name,bad",
    [("f_literal", {"mode": "EVIL"}), ("f_enum", {"color": "EVIL"}),
     ("f_dt", {"when": "not-a-date"}), ("f_dec", {"price": "not-dec"}),
     ("f_uuid", {"uid": "not-uuid"})],
)
def test_58_invalid_typed_values_denied(name, bad) -> None:
    _, fns = _typed_harness()
    with pytest.raises(GovernanceDenied) as exc:
        fns[name](**bad)
    assert exc.value.kind is DenialReason.VALIDATION_ERROR
    assert "input_value" not in exc.value.reason


def test_58_defaults_and_valid_values_pass() -> None:
    _, fns = _typed_harness()
    assert fns["f_literal"]() == "a"               # default omitted
    assert fns["f_literal"](mode="b") == "b"
    assert fns["f_enum"]() is _Color.RED
    assert fns["f_enum"](color="red") is _Color.RED
    assert fns["f_dt"](when="2026-06-01T00:00:00Z").year == 2026
    assert fns["f_dec"](price="2.75") == Decimal("2.75")
    assert fns["f_uuid"](uid=str(UUID(int=7))) == UUID(int=7)


# --- #59: no argument values in reasons / traces --------------------------

def test_59_approval_rejection_reason_and_trace_have_no_values(tmp_path) -> None:
    tracer = AirframeTracer(trace_dir=tmp_path)
    harness = Harness(
        allowed_tools=["refund_payment", "delete_customer_record"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
        ),
        approval_callback=lambda r: False,
        tracer=tracer,
    )

    @harness.govern
    def refund_payment(amount_inr: float, customer_id: str) -> str:
        return "ok"

    @harness.govern
    def delete_customer_record(customer_id: str) -> str:
        return "ok"

    for fn, args in (
        (refund_payment, {"amount_inr": 9000, "customer_id": SECRET}),
        (delete_customer_record, {"customer_id": SECRET}),
    ):
        with pytest.raises(GovernanceDenied) as exc:
            fn(**args)
        assert SECRET not in exc.value.reason
        assert "9000" not in exc.value.reason
        # Caller still gets arguments programmatically.
        assert exc.value.arguments["customer_id"] == SECRET
    _assert_trace_has_no_values(tracer, SECRET, "9000")


def test_59_validation_reason_and_check_have_no_input_value(tmp_path) -> None:
    tracer = AirframeTracer(trace_dir=tmp_path)
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_callback=lambda r: True,
        tracer=tracer,
    )

    @harness.govern
    def refund_payment(amount_inr: float, customer_id: str) -> str:
        return "ok"

    bad = {"amount_inr": f"bad-{SECRET}", "customer_id": SECRET}
    with pytest.raises(GovernanceDenied) as exc:
        refund_payment(**bad)
    assert SECRET not in exc.value.reason
    assert "input_value" not in exc.value.reason
    decision = harness.check("refund_payment", bad)
    assert SECRET not in decision.reason
    _assert_trace_has_no_values(tracer, SECRET)


def test_59_nested_argument_values_not_in_trace(tmp_path) -> None:
    class Payload(BaseModel):
        customer_id: str
        note: str = ""

    tracer = AirframeTracer(trace_dir=tmp_path)
    harness = Harness(
        allowed_tools=["delete_customer_record"],
        approval_callback=lambda r: False,
        tracer=tracer,
    )

    @harness.govern
    def delete_customer_record(payload: Payload, tags: list[str]) -> str:
        return "ok"

    with pytest.raises(GovernanceDenied) as exc:
        delete_customer_record(
            payload={"customer_id": SECRET, "note": SECRET},
            tags=[SECRET, "x"],
        )
    assert SECRET not in exc.value.reason
    _assert_trace_has_no_values(tracer, SECRET)


def test_59_execution_error_redacts_argument_values(tmp_path) -> None:
    tracer = AirframeTracer(trace_dir=tmp_path)
    harness = Harness(
        allowed_tools=["charge"],
        approval_callback=lambda r: True,
        tracer=tracer,
    )

    @harness.govern
    def charge(customer_id: str, amount_inr: float) -> str:
        raise RuntimeError(f"gateway rejected {customer_id} for {amount_inr}")

    with pytest.raises(GovernanceDenied) as exc:
        charge(customer_id=SECRET, amount_inr=12345)
    assert SECRET not in exc.value.reason
    assert "12345" not in exc.value.reason
    _assert_trace_has_no_values(tracer, SECRET)


def test_59_no_callback_reason_has_no_values() -> None:
    harness = Harness(
        allowed_tools=["delete_customer_record"], trace=False
    )

    @harness.govern
    def delete_customer_record(customer_id: str) -> str:
        return "ok"

    with pytest.raises(GovernanceDenied) as exc:
        delete_customer_record(customer_id=SECRET)
    assert SECRET not in exc.value.reason
    assert exc.value.kind is DenialReason.APPROVAL_REQUIRED


def test_59_delegation_ceiling_reason_omits_amount_value() -> None:
    called: list = []
    approve = lambda r: ApprovalDecision(  # noqa: E731
        approved=True, approver="m",
        delegation=Delegation(max_amount=10000),
    )
    harness = _refund_harness(called, callback=approve)
    with pytest.raises(GovernanceDenied) as exc:
        harness.refund(amount_inr=20000, customer_id=SECRET)
    assert "20000" not in exc.value.reason
    assert "10000" in exc.value.reason  # threshold is fine


def test_59_async_path_also_redacted() -> None:
    harness = Harness(
        allowed_tools=["delete_customer_record"],
        approval_callback=lambda r: False,
        trace=False,
    )

    @harness.govern
    async def delete_customer_record(customer_id: str) -> str:
        return "ok"

    with pytest.raises(GovernanceDenied) as exc:
        asyncio.run(delete_customer_record(customer_id=SECRET))
    assert SECRET not in exc.value.reason
    assert math.isfinite(1.0)


def test_59_callback_reason_and_guard_details_redacted() -> None:
    from airframe.guards.executable import ExecutableGuard, GuardViolationError

    called: list = []
    reject = lambda r: ApprovalDecision(  # noqa: E731
        approved=False, approver="m", reason=f"not for {SECRET}"
    )
    harness = _refund_harness(called, callback=reject)
    with pytest.raises(GovernanceDenied) as exc:
        harness.refund(amount_inr=9000, customer_id=SECRET)
    assert SECRET not in exc.value.reason

    class Out(BaseModel):
        amount: float

    guard = ExecutableGuard(schema=Out)
    with pytest.raises(GuardViolationError) as gexc:
        guard.validate('{"amount": "bad-' + SECRET + '"}')
    assert SECRET not in str(gexc.value)
    assert SECRET not in str(gexc.value.details)
