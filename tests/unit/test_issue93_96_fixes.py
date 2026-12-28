"""Regression tests for high-severity governance fixes (#93-#96).

Each test proves the fix with execution tracking / denial checks:
- #93: @harness.govern allows defaulted injected dependencies while
  still rejecting explicit caller overrides.
- #94: Fullwidth, zero-width-split, and non-ASCII parameter names are
  caught by amount detection / strict unclassified_numeric="deny".
- #95: Threshold and delegation comparisons preserve exact precision
  past IEEE-754 float's 53-bit significand (int, Decimal, Fraction).
- #96: Leading/trailing whitespace in rule or tool names cannot
  silently disable an ApprovalRule or strict-mode rule check.
"""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction

import pytest

from airframe import (
    ApprovalDecision,
    ApprovalRule,
    Delegation,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)
from airframe.governance.approval import (
    _is_amount_key,
    _is_unrecognised_numeric_name,
)
from airframe.governance.errors import ApprovalRejectedError

# ---------------------------------------------------------------------------
# #93 — defaulted injected dependencies with @harness.govern
# ---------------------------------------------------------------------------


class _FakeClient:
    pass


def test_issue93_govern_allows_omitted_default_injected_dependency() -> None:
    calls: list[tuple[int, object]] = []
    harness = Harness(allowed_tools=["pay"], trace=False)

    @harness.govern
    def pay(amount: int, client: _FakeClient | None = None) -> int:
        calls.append((amount, client))
        return amount

    assert pay(10) == 10
    assert calls == [(10, None)]


def test_issue93_govern_allows_default_injected_dep_with_kwargs() -> None:
    calls: list[dict[str, object]] = []
    harness = Harness(allowed_tools=["pay"], trace=False)

    @harness.govern
    def pay(amount: int, client: _FakeClient | None = None, **extra: object) -> int:
        calls.append({"amount": amount, "client": client, "extra": extra})
        return amount

    assert pay(25, memo="hi") == 25
    assert calls == [{"amount": 25, "client": None, "extra": {"memo": "hi"}}]


def test_issue93_govern_still_blocks_caller_spoofed_protected_param() -> None:
    executed = False
    harness = Harness(allowed_tools=["pay"], trace=False)

    @harness.govern
    def pay(amount: int, client: _FakeClient | None = None) -> int:
        nonlocal executed
        executed = True
        return amount

    with pytest.raises(GovernanceDenied) as exc_info:
        pay(10, client=_FakeClient())
    assert exc_info.value.kind is DenialReason.VALIDATION_ERROR
    assert not executed

    with pytest.raises(GovernanceDenied) as exc_info_pos:
        pay(10, _FakeClient())
    assert exc_info_pos.value.kind is DenialReason.VALIDATION_ERROR
    assert not executed


# ---------------------------------------------------------------------------
# #94 — fullwidth, ZWSP-split, and non-ASCII parameter names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["ａｍｏｕｎｔ", "am\u200bount", "ｆｅｅ"])
def test_issue94_normalised_names_detected_as_amounts(name: str) -> None:
    assert _is_amount_key(name) is True
    assert _is_unrecognised_numeric_name(name) is False


@pytest.mark.parametrize("name", ["रकम", "金额", "مبلغ"])
def test_issue94_non_ascii_names_are_unrecognised_not_ignored(name: str) -> None:
    assert _is_amount_key(name) is False
    assert _is_unrecognised_numeric_name(name) is True


def test_issue94_blank_name_stays_not_unrecognised() -> None:
    assert _is_unrecognised_numeric_name("") is False
    assert _is_unrecognised_numeric_name("   ") is False


@pytest.mark.parametrize("sneaky_key", ["ａｍｏｕｎｔ", "am\u200bount", "रकम", "金额"])
def test_issue94_strict_mode_blocks_unicode_amount_bypass_before_execution(
    sneaky_key: str,
) -> None:
    executed = False
    harness = Harness(
        allowed_tools=["transfer"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("transfer", "fee", gt=100)],
            unclassified_numeric="deny",
        ),
        approval_callback=lambda _req: False,
        trace=False,
    )

    @harness.govern
    def transfer(fee: int, **kwargs: object) -> dict[str, object]:
        nonlocal executed
        executed = True
        return {"fee": fee, **kwargs}

    with pytest.raises(GovernanceDenied) as exc_info:
        transfer(fee=1, **{sneaky_key: 9_999_999})
    assert exc_info.value.kind is DenialReason.APPROVAL_REJECTED
    assert not executed


# ---------------------------------------------------------------------------
# #95 — exact threshold / ceiling comparisons past float precision
# ---------------------------------------------------------------------------


def test_issue95_approval_rule_exact_above_2_pow_53() -> None:
    rule = ApprovalRule("pay", "amount", gt=9007199254740992)  # 2**53
    assert rule.matches("pay", {"amount": 9007199254740993}) is True
    assert rule.matches("pay", {"amount": -9007199254740993}) is True
    assert rule.matches("pay", {"amount": 9007199254740992}) is False


def test_issue95_approval_rule_exact_high_precision_decimal() -> None:
    rule = ApprovalRule("pay", "amount", gt=100000000000000000)
    assert rule.matches("pay", {"amount": Decimal("100000000000000000.01")}) is True
    assert rule.matches("pay", {"amount": Decimal("100000000000000000.00")}) is False

    # Configured threshold itself has high precision beyond float.
    precise_rule = ApprovalRule("pay", "amount", gt=Decimal("100000000000000000.01"))
    assert precise_rule.matches("pay", {"amount": Decimal("100000000000000000.02")}) is True
    assert precise_rule.matches("pay", {"amount": Decimal("100000000000000000.01")}) is False


def test_issue95_approval_rule_exact_fraction_vs_decimal() -> None:
    rule = ApprovalRule("pay", "amount", gt=Decimal("100.0"))
    assert rule.matches("pay", {"amount": Fraction(1000001, 10000)}) is True
    assert rule.matches("pay", {"amount": Fraction(1000000, 10000)}) is False


def test_issue95_delegation_ceiling_exact_denial() -> None:
    gate = HumanApprovalGate(rules=[ApprovalRule("pay", "amount", gt=0)])
    decision = ApprovalDecision(
        approved=True,
        approver="alice",
        delegation=Delegation(max_amount=9007199254740992),
    )
    with pytest.raises(ApprovalRejectedError) as exc_info:
        gate.request_approval(
            "pay",
            lambda _r: decision,
            tool_name="pay",
            arguments={"amount": 9007199254740993},
        )
    assert exc_info.value.reason_code is DenialReason.DELEGATION_CEILING

    # Exact equality still allowed.
    allowed = gate.request_approval(
        "pay",
        lambda _r: decision,
        tool_name="pay",
        arguments={"amount": 9007199254740992},
    )
    assert allowed.approved is True


def test_issue95_step_up_threshold_exact_precision() -> None:
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=Decimal("100000000000000000.01"),
    )
    assert gate.requires_approval("pay", {"amount": Decimal("100000000000000000.02")}) is True
    assert gate.requires_approval("pay", {"amount": Decimal("100000000000000000.01")}) is False


# ---------------------------------------------------------------------------
# #96 — leading/trailing whitespace mismatch in ApprovalRule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rule_tool", "call_tool"),
    [
        ("refund_payment ", "refund_payment "),
        ("refund_payment ", "refund_payment"),
        ("refund_payment", "refund_payment "),
        ("  refund_payment  ", "refund_payment"),
    ],
)
def test_issue96_whitespace_does_not_disable_approval_rule(
    rule_tool: str, call_tool: str
) -> None:
    rule = ApprovalRule(rule_tool, "amount", gt=100)
    gate = HumanApprovalGate(rules=[rule])
    assert rule.matches(call_tool, {"amount": 9999}) is True
    assert gate.requires_approval(call_tool, {"amount": 9999}) is True
    assert gate.requires_approval(call_tool, {"amount": 50}) is False


def test_issue96_spaced_tool_name_internal_space_still_exact() -> None:
    rule = ApprovalRule("Refund Payment", "amount", gt=100)
    assert rule.matches("Refund Payment", {"amount": 500}) is True
    assert rule.matches("RefundPayment", {"amount": 500}) is False


def test_issue96_whitespace_rule_denies_before_execution() -> None:
    executed = False
    harness = Harness(
        allowed_tools=["refund_payment "],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment ", "amount", gt=100)]
        ),
        approval_callback=lambda _req: False,
        trace=False,
    )

    @harness.govern(name="refund_payment ")
    def refund_payment(amount: int) -> int:
        nonlocal executed
        executed = True
        return amount

    with pytest.raises(GovernanceDenied) as exc_info:
        refund_payment(9999)
    assert exc_info.value.kind is DenialReason.APPROVAL_REJECTED
    assert not executed
