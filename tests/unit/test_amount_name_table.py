"""Two-direction amount-name regression table (#70 item 79).

Round 7 fixed benign fields (``total_pages``) tripping ceilings
but checked count-style endings before strong money tokens, so
``amount_per_item`` / ``price_per_item`` / ``total_due`` stopped
binding — 20 of 24 realistic money names missed, step-up skipped,
and a delegation ceiling bound a small detected sibling instead
of the real amount. Every heuristic edit must satisfy BOTH
directions: benign names pass, money names bind.
"""

from __future__ import annotations

from typing import Any

import pytest

from airframe import (
    ApprovalDecision,
    Delegation,
    DenialReason,
    HumanApprovalGate,
)

# Money names that MUST bind step-up / ceilings (24+).
MONEY_NAMES = (
    # Item 79 misses: strong token + count-style ending.
    "amount_per_item", "price_per_item", "cost_per_page",
    "amount_per_record", "price_per_line", "cost_per_unit",
    "amountPerItem", "pricePerItem",
    # Item 79 misses: total/value in other positions.
    "total_due", "total_paid", "total_payable", "totalDue",
    "max_transfer_value", "min_transfer_value",
    "default_payment_value", "maxTransferValue",
    "grand_total", "order_total", "invoice_total", "line_total",
    "item_total", "grand_total_due", "order_total_paid",
    "total_amount", "total_value", "total_per_item",
    "total_tax", "total_discount", "total_balance",
    "total_shipping", "shipping_total",
    # Strong / secondary money tokens.
    "unit_price", "unit_amount", "amount_at_risk",
    "refund_amount", "payment_amount", "max_amount",
    "fee_amount", "total_charge", "payout_amount",
    "principal_amount", "shipping_cost", "currency_amount",
    "rate_amount", "payment_method_amount", "amount_due",
    "payment_due", "balance_due", "outstanding_balance",
    "price_cents", "amount_cents", "refund_inr", "payment_usd",
    # Weak tokens in money shapes.
    "payment_sum", "transfer_value", "minor_units",
    "amount_in_minor_units", "subtotal", "withdrawal_sum",
    "lump_sum", "sum_due", "value_due", "value_total_due",
    "minor_total", "market_value", "asset_value",
    # #84 item 5: total at the till / charged / refunded.
    "total_at_checkout", "total_charged", "total_refunded",
)

# Benign names that must NOT bind (24+).
BENIGN_NAMES = (
    "total_pages", "total_items", "minor_version", "max_value",
    "default_value", "sum_of_squares", "sum", "align",
    "total_records", "total_lines", "total_rows", "total_results",
    "total_entries", "total_distance", "total_duration",
    "total_weight", "total_volume", "pages_total", "records_total",
    "price_id", "amount_type", "total_count", "amount_currency",
    "price_unit", "value_type", "min_value", "initial_value",
    "threshold_value", "page_count", "record_count", "line_count",
    "item_count", "amount_count", "price_count", "value_count",
    "fee_type", "charge_status", "payment_status",
    "transfer_status", "refund_status", "refund_reason",
    "tax_rate", "tax_code", "due_date", "paid_flag",
    "payable_status", "balance_type", "expense_category",
    "tax_return", "balance_sheet", "check_sum", "sum_of_products",
    "amount_version", "price_category", "payment_method",
    "total_at_noon", "total_at_home",
)


def _step_up_gate() -> HumanApprovalGate:
    return HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=100)


@pytest.mark.parametrize("name", MONEY_NAMES)
def test_money_names_bind_step_up(name: str) -> None:
    assert _step_up_gate().requires_approval("charge", {name: 500}), name


@pytest.mark.parametrize("name", BENIGN_NAMES)
def test_benign_names_do_not_bind_step_up(name: str) -> None:
    # A small real amount beside a large benign field: no step-up.
    payload: dict[str, Any] = {"amount": 5, name: 500}
    assert not _step_up_gate().requires_approval("charge", payload), name


@pytest.mark.parametrize("name", MONEY_NAMES)
def test_money_names_bind_delegation_ceiling(name: str) -> None:
    with pytest.raises(Exception) as excinfo:
        HumanApprovalGate().request_approval(
            "charge",
            lambda _r: ApprovalDecision(
                approver="m", delegation=Delegation(max_amount=100)),
            tool_name="charge", arguments={name: 500})
    assert getattr(excinfo.value, "reason_code", None) is \
        DenialReason.DELEGATION_CEILING, name


@pytest.mark.parametrize("name", BENIGN_NAMES)
def test_benign_names_do_not_bind_delegation_ceiling(name: str) -> None:
    payload: dict[str, Any] = {"amount": 5, name: 500}
    decision = HumanApprovalGate().request_approval(
        "charge",
        lambda _r: ApprovalDecision(
            approver="m", delegation=Delegation(max_amount=100)),
        tool_name="charge", arguments=payload)
    assert decision.approved, name


def test_ceiling_binds_real_amount_not_small_sibling() -> None:
    # Item 79 evidence: beside a small detected sibling
    # (shipping_cost=5), a ceiling of 100 passed 10,000,000
    # because amount_per_item was not detected.
    payload = {"shipping_cost": 5, "amount_per_item": 10_000_000}
    assert _step_up_gate().requires_approval("charge", payload)
    with pytest.raises(Exception) as excinfo:
        HumanApprovalGate().request_approval(
            "charge",
            lambda _r: ApprovalDecision(
                approver="m", delegation=Delegation(max_amount=100)),
            tool_name="charge", arguments=payload)
    assert getattr(excinfo.value, "reason_code", None) is \
        DenialReason.DELEGATION_CEILING
