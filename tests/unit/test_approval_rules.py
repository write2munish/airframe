"""Approval rules, declared amount arguments, name detection, and strict mode."""

from __future__ import annotations

import asyncio
import warnings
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
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
    NoSideEffectError,
    StallDetector,
)
from airframe.governance.approval import (
    _is_amount_key,
    _is_unrecognised_numeric_name,
)
from airframe.governance.errors import ApprovalRejectedError
from airframe.integrations.mcp import govern_mcp_session

# --------------------------------------------------------------------------
# Section: amount_name_table
# --------------------------------------------------------------------------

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


# --------------------------------------------------------------------------
# Section: issue81_declared_amounts
# --------------------------------------------------------------------------

def _step_up_gate(**kwargs: Any) -> HumanApprovalGate:
    return HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=100,
        **kwargs,
    )


def _approve_with_ceiling(
    gate: HumanApprovalGate,
    arguments: dict[str, Any],
    *,
    ceiling: float = 100,
    amount_argument: str | None = None,
    tool: str = "refund_payment",
) -> ApprovalDecision:
    return gate.request_approval(
        tool,
        lambda _r: ApprovalDecision(
            approver="ops",
            delegation=Delegation(
                max_amount=ceiling, amount_argument=amount_argument
            ),
        ),
        tool_name=tool,
        arguments=arguments,
    )


# --- step-up: declared binds, benign passes, recognised binds ---


def test_declared_weird_name_triggers_step_up() -> None:
    gate = _step_up_gate(amount_arguments={"refund_payment": "xyz"})
    assert gate.requires_approval("refund_payment", {"xyz": 5_000})
    assert not gate.requires_approval("refund_payment", {"xyz": 50})


def test_benign_undeclared_name_does_not_trigger_step_up() -> None:
    gate = _step_up_gate(amount_arguments={"refund_payment": "xyz"})
    assert not gate.requires_approval(
        "refund_payment", {"xyz": 50, "total_pages": 5_000}
    )


def test_recognised_undeclared_name_still_triggers_step_up() -> None:
    gate = _step_up_gate(amount_arguments={"refund_payment": "xyz"})
    assert gate.requires_approval(
        "refund_payment", {"xyz": 50, "amount_inr": 5_000}
    )


def test_declaration_is_per_tool() -> None:
    gate = _step_up_gate(amount_arguments={"refund_payment": "xyz"})
    assert not gate.requires_approval("other_tool", {"xyz": 5_000})


def test_declared_nested_and_dotted_names_bind() -> None:
    gate = _step_up_gate(
        amount_arguments={"refund_payment": ["payment.xyz", "abc"]}
    )
    assert gate.requires_approval(
        "refund_payment", {"payment": {"xyz": 5_000}}
    )
    assert gate.requires_approval(
        "refund_payment", {"nested": {"abc": 5_000}}
    )


def test_declared_unverifiable_value_triggers_step_up() -> None:
    gate = _step_up_gate(amount_arguments={"refund_payment": "xyz"})
    assert gate.requires_approval("refund_payment", {"xyz": "lots"})
    assert gate.requires_approval("refund_payment", {"xyz": True})


# --- delegation ceiling ---


def test_declared_weird_name_binds_ceiling() -> None:
    gate = HumanApprovalGate(amount_arguments={"refund_payment": "xyz"})
    with pytest.raises(Exception, match="ceiling"):
        _approve_with_ceiling(gate, {"xyz": 5_000})
    _approve_with_ceiling(gate, {"xyz": 50})


def test_benign_undeclared_passes_ceiling_recognised_binds() -> None:
    gate = HumanApprovalGate(amount_arguments={"refund_payment": "xyz"})
    _approve_with_ceiling(gate, {"xyz": 50, "total_pages": 5_000})
    with pytest.raises(Exception, match="ceiling"):
        _approve_with_ceiling(gate, {"xyz": 50, "amount_inr": 5_000})


def test_declared_binds_beside_explicit_delegation_argument() -> None:
    # Delegation pins "principal"; the declared xyz must not become
    # invisible just because an explicit name is also present.
    gate = HumanApprovalGate(amount_arguments={"refund_payment": "xyz"})
    with pytest.raises(Exception, match="ceiling"):
        _approve_with_ceiling(
            gate, {"principal": 50, "xyz": 5_000},
            amount_argument="principal",
        )


def test_declared_nonfinite_denied_without_delegation() -> None:
    gate = HumanApprovalGate(amount_arguments={"refund_payment": "xyz"})
    with pytest.raises(Exception, match="finite"):
        gate.request_approval(
            "refund_payment",
            lambda _r: True,
            tool_name="refund_payment",
            arguments={"xyz": float("nan")},
        )


# --- Harness API surfaces ---


def test_harness_mapping_and_govern_decorator() -> None:
    harness = Harness(
        allowed_tools=["refund_payment", "send_thing"],
        approval_gate=_step_up_gate(),
        approval_callback=lambda _r: False,
        trace=False,
        amount_arguments={"refund_payment": "xyz"},
    )

    @harness.govern
    def refund_payment(xyz: float) -> str:
        return "ran"

    @harness.govern(amount_argument="abc")
    def send_thing(abc: float) -> str:
        return "ran"

    assert harness.amount_arguments == {
        "refund_payment": ("xyz",),
        "send_thing": ("abc",),
    }
    # Above the step-up threshold approval is demanded (and refused
    # by the callback) even though neither name is amount-like.
    with pytest.raises(GovernanceDenied):
        refund_payment(xyz=5_000)
    with pytest.raises(GovernanceDenied):
        send_thing(abc=5_000)
    assert refund_payment(xyz=50) == "ran"
    assert send_thing(abc=50) == "ran"


def test_harness_declaration_merges_into_supplied_gate() -> None:
    gate = HumanApprovalGate(amount_arguments={"refund_payment": "xyz"})
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=gate,
        trace=False,
        amount_arguments={"refund_payment": ["abc"]},
    )
    assert harness.amount_arguments == {
        "refund_payment": ("xyz", "abc")
    }


def test_wrap_amount_argument_multiple_names() -> None:
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=_step_up_gate(),
        approval_callback=lambda _r: False,
        trace=False,
    )

    def refund_payment(xyz: float, abc: float = 0) -> str:
        return "ran"

    governed = harness.wrap(refund_payment, amount_argument=["xyz", "abc"])
    with pytest.raises(GovernanceDenied):
        governed(xyz=1, abc=5_000)


def test_check_agrees_with_call_on_declared_amount() -> None:
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=_step_up_gate(),
        approval_callback=lambda _r: True,
        trace=False,
        amount_arguments={"refund_payment": "xyz"},
    )

    @harness.govern
    def refund_payment(xyz: float) -> str:
        return "ran"

    assert harness.check("refund_payment", {"xyz": 5_000}).requires_approval
    assert harness.check("refund_payment", {"xyz": 50}).allowed


# --- validation: fail closed at configuration time ---


@pytest.mark.parametrize(
    "bad",
    [
        "xyz",
        ["refund_payment"],
        {"refund_payment": ""},
        {"refund_payment": ["xyz", 3]},
        {"refund_payment": b"xyz"},
        {"": "xyz"},
        {3: "xyz"},
        {"refund_payment": None},
    ],
)
def test_invalid_amount_arguments_raise(bad: Any) -> None:
    with pytest.raises(ValueError):
        HumanApprovalGate(amount_arguments=bad)
    with pytest.raises(ValueError):
        Harness(
            allowed_tools=["refund_payment"],
            trace=False,
            amount_arguments=bad,
        )


def test_invalid_wrap_amount_argument_raises_before_registration() -> None:
    harness = Harness(allowed_tools=["refund_payment"], trace=False)

    def refund_payment(xyz: float) -> str:
        return "ran"

    with pytest.raises(ValueError):
        harness.wrap(refund_payment, amount_argument="")
    assert "refund_payment" not in harness.registry


def test_empty_declaration_means_no_amount() -> None:
    gate = _step_up_gate(amount_arguments={"refund_payment": []})
    assert gate.amount_arguments == {"refund_payment": ()}
    assert not gate.requires_approval(
        "refund_payment", {"total_pages": 5_000}
    )
    # Recognised names still bind: [] silences the warning, it does
    # not disable name detection.
    assert gate.requires_approval(
        "refund_payment", {"amount_inr": 5_000}
    )


# --- warnings: only when an amount policy is in play ---


def test_registration_warns_undeclared_numeric_under_step_up() -> None:
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=_step_up_gate(),
        trace=False,
    )
    with pytest.warns(UserWarning, match="xyz"):

        @harness.govern
        def refund_payment(xyz: float, amount_inr: float = 0) -> str:
            return "ran"


def test_no_registration_warning_without_amount_policy() -> None:
    harness = Harness(allowed_tools=["refund_payment"], trace=False)
    with warnings.catch_warnings():
        warnings.simplefilter("error")

        @harness.govern
        def refund_payment(xyz: float) -> str:
            return "ran"


def test_declaration_silences_registration_warning() -> None:
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=_step_up_gate(),
        trace=False,
        amount_arguments={"refund_payment": "xyz"},
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")

        @harness.govern
        def refund_payment(xyz: float, quantity: int = 1) -> str:
            return "ran"


def test_rule_named_numeric_param_does_not_warn() -> None:
    gate = _step_up_gate(
        rules=[ApprovalRule("refund_payment", "xyz", gt=100)]
    )
    harness = Harness(
        allowed_tools=["refund_payment"], approval_gate=gate, trace=False
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")

        @harness.govern
        def refund_payment(xyz: float) -> str:
            return "ran"


def test_ceiling_warns_once_about_undeclared_numeric() -> None:
    gate = HumanApprovalGate()
    with pytest.warns(UserWarning, match="xyz"):
        _approve_with_ceiling(gate, {"amount_inr": 50, "xyz": 5_000})
    # Once per tool+argument, not per call.
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _approve_with_ceiling(gate, {"amount_inr": 50, "xyz": 5_000})


def test_declared_argument_typo_warns_at_registration() -> None:
    harness = Harness(
        allowed_tools=["refund_payment"],
        trace=False,
        amount_arguments={"refund_payment": "xzy"},
    )
    with pytest.warns(UserWarning, match="xzy"):

        @harness.govern
        def refund_payment(xyz: float) -> str:
            return "ran"


def test_declared_tool_not_allowlisted_warns() -> None:
    with pytest.warns(UserWarning, match="refund_paymnt"):
        Harness(
            allowed_tools=["refund_payment"],
            trace=False,
            amount_arguments={"refund_paymnt": "xyz"},
        )


def test_benign_numeric_names_do_not_warn_under_ceiling() -> None:
    # Names the heuristic already judged benign are not "invisible
    # money" — warning on them is noise operators learn to ignore.
    gate = HumanApprovalGate()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _approve_with_ceiling(
            gate,
            {
                "amount_inr": 50, "price_id": 9, "total_pages": 9,
                "quantity": 9, "account_id": 9, "max_value": 9,
            },
        )


# --------------------------------------------------------------------------
# Section: issue84_items
# --------------------------------------------------------------------------

def _approve_buy_with_ceiling(
    gate: HumanApprovalGate,
    arguments: dict[str, Any],
    *,
    ceiling: float = 100,
    amount_argument: str | None = None,
    tool: str = "buy_policy",
) -> ApprovalDecision:
    return gate.request_approval(
        tool,
        lambda _r: ApprovalDecision(
            approver="ops",
            delegation=Delegation(
                max_amount=ceiling, amount_argument=amount_argument
            ),
        ),
        tool_name=tool,
        arguments=arguments,
    )


# --- item 1: strict mode, step-up ---


def test_strict_unclassified_binds_step_up() -> None:
    gate = _step_up_gate(unclassified_numeric="deny")
    # Item 1 evidence shape: recognised sibling is small.
    assert gate.requires_approval(
        "buy_policy", {"premium": 10_000_000, "fee": 5})
    # Below threshold: treated as an amount, not banned.
    assert not gate.requires_approval(
        "buy_policy", {"premium": 50, "fee": 5})
    # Numeric-string encoding binds too.
    assert gate.requires_approval(
        "buy_policy", {"premium": "10000000", "fee": 5})
    # Nested unclassified numeric binds.
    assert gate.requires_approval(
        "buy_policy", {"policy": {"premium": 5_000}, "fee": 5})


def test_warn_default_unchanged() -> None:
    gate = _step_up_gate()
    assert gate.unclassified_numeric == "warn"
    assert not gate.requires_approval(
        "buy_policy", {"premium": 10_000_000, "fee": 5})


def test_strict_benign_and_declared_fields_pass() -> None:
    gate = _step_up_gate(
        unclassified_numeric="deny",
        amount_arguments={"buy_policy": "premium"},
    )
    # Declared premium below threshold; judged-benign numerics
    # beside it do not bind.
    assert not gate.requires_approval(
        "buy_policy",
        {"premium": 50, "fee": 5, "total_pages": 5_000,
         "quantity": 5_000, "account_id": 5_000},
    )
    # Declared premium above threshold still binds.
    assert gate.requires_approval(
        "buy_policy", {"premium": 5_000, "fee": 5})


def test_strict_declared_none_turns_off_for_tool() -> None:
    gate = _step_up_gate(
        unclassified_numeric="deny",
        amount_arguments={"buy_policy": []},
    )
    assert not gate.requires_approval(
        "buy_policy", {"premium": 10_000_000, "fee": 5})
    # Another tool without the assertion is still strict.
    assert gate.requires_approval(
        "other_tool", {"premium": 10_000_000, "fee": 5})


def test_strict_rule_named_field_exempt() -> None:
    gate = _step_up_gate(
        unclassified_numeric="deny",
        rules=[ApprovalRule("buy_policy", "premium", gt=100)],
    )
    # The rule itself triggers above its threshold...
    assert gate.requires_approval("buy_policy", {"premium": 5_000})
    # ...and the field is classified, not double-counted.
    assert not gate.requires_approval("buy_policy", {"premium": 50})


# --- item 1: strict mode, delegation ceiling ---


def test_strict_unclassified_binds_ceiling() -> None:
    gate = HumanApprovalGate(unclassified_numeric="deny")
    with pytest.raises(Exception) as excinfo:
        _approve_buy_with_ceiling(
            gate, {"premium": 10_000_000, "fee": 5})
    assert getattr(excinfo.value, "reason_code", None) is \
        DenialReason.DELEGATION_CEILING
    _approve_buy_with_ceiling(gate, {"premium": 50, "fee": 5})


def test_strict_binds_beside_pinned_delegation_argument() -> None:
    gate = HumanApprovalGate(unclassified_numeric="deny")
    with pytest.raises(Exception, match="ceiling"):
        _approve_buy_with_ceiling(
            gate, {"premium": 10_000_000, "fee": 5},
            amount_argument="fee",
        )


def test_warn_ceiling_still_warns_once() -> None:
    gate = HumanApprovalGate()
    with pytest.warns(UserWarning, match="premium"):
        _approve_buy_with_ceiling(
            gate, {"premium": 10_000_000, "fee": 5})


def test_strict_ceiling_no_false_warning() -> None:
    gate = HumanApprovalGate(unclassified_numeric="deny")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _approve_buy_with_ceiling(gate, {"premium": 50, "fee": 5})


def test_strict_nonfinite_unclassified_denied() -> None:
    gate = HumanApprovalGate(unclassified_numeric="deny")
    with pytest.raises(Exception, match="finite"):
        gate.request_approval(
            "buy_policy",
            lambda _r: True,
            tool_name="buy_policy",
            arguments={"premium": float("nan"), "fee": 5},
        )


def test_strict_beside_amount_rule() -> None:
    gate = HumanApprovalGate(
        unclassified_numeric="deny",
        rules=[ApprovalRule("buy_policy", "fee", gt=100)],
    )
    assert gate.requires_approval(
        "buy_policy", {"premium": 10_000_000, "fee": 5})
    assert not gate.requires_approval(
        "buy_policy", {"premium": 50, "fee": 5})
    # Warn mode: rule sees only fee.
    warn_gate = HumanApprovalGate(
        rules=[ApprovalRule("buy_policy", "fee", gt=100)])
    assert not warn_gate.requires_approval(
        "buy_policy", {"premium": 10_000_000, "fee": 5})


# --- item 1: Harness / validation surfaces ---


def test_harness_strict_mode_end_to_end() -> None:
    harness = Harness(
        allowed_tools=["buy_policy"],
        approval_gate=_step_up_gate(),
        approval_callback=lambda _r: False,
        trace=False,
        unclassified_numeric="deny",
    )
    assert harness.unclassified_numeric == "deny"

    @harness.govern
    def buy_policy(premium: float, fee: float = 5) -> str:
        return "ran"

    with pytest.raises(GovernanceDenied):
        buy_policy(premium=10_000_000)
    assert buy_policy(premium=50) == "ran"
    assert harness.check(
        "buy_policy", {"premium": 10_000_000, "fee": 5}
    ).requires_approval


def test_harness_strict_without_gate() -> None:
    harness = Harness(
        allowed_tools=["buy_policy"], trace=False,
        unclassified_numeric="deny")
    assert harness.unclassified_numeric == "deny"
    harness.unclassified_numeric = "warn"
    assert harness.unclassified_numeric == "warn"


@pytest.mark.parametrize("bad", ["strict", "", True, 1])
def test_invalid_unclassified_numeric_raises(bad: Any) -> None:
    with pytest.raises(ValueError):
        HumanApprovalGate(unclassified_numeric=bad)
    with pytest.raises(ValueError):
        Harness(
            allowed_tools=["buy_policy"], trace=False,
            unclassified_numeric=bad)
    gate = HumanApprovalGate()
    with pytest.raises(ValueError):
        gate.unclassified_numeric = bad
    with pytest.raises(ValueError):
        HumanApprovalGate(unclassified_numeric=None)  # type: ignore[arg-type]


# --- item 3: weaker money words count only when numeric ---


@pytest.mark.parametrize(
    "name,value",
    [
        ("refund_to", "card"),
        ("paid_by", "visa"),
        ("deposit_account", "savings"),
        ("payment_due", "tomorrow"),
        ("refund_to", None),
        ("deposit_account", {"bank": "x"}),
    ],
)
def test_text_weaker_money_fields_pass_ceiling(
    name: str, value: Any
) -> None:
    gate = HumanApprovalGate()
    decision = _approve_buy_with_ceiling(
        gate, {"amount": 5, name: value}, tool="charge")
    assert decision.approved


@pytest.mark.parametrize(
    "name,value",
    [
        ("refund_to", 5_000),
        ("paid_by", "5000"),
        ("deposit_account", 5_000),
        ("payment_due", 5_000),
    ],
)
def test_numeric_weaker_money_fields_still_bind(
    name: str, value: Any
) -> None:
    gate = HumanApprovalGate()
    with pytest.raises(Exception, match="ceiling"):
        _approve_buy_with_ceiling(
            gate, {"amount": 5, name: value}, tool="charge")
    assert _step_up_gate().requires_approval(
        "charge", {"amount": 5, name: value})


def test_text_weaker_money_field_no_step_up() -> None:
    assert not _step_up_gate().requires_approval(
        "charge", {"amount": 5, "refund_to": "card"})


def test_strong_money_word_text_still_fails_closed() -> None:
    # refund_amount is unambiguously money: unverifiable text
    # must not wave past the ceiling (other direction).
    gate = HumanApprovalGate()
    with pytest.raises(Exception, match="verified"):
        _approve_buy_with_ceiling(
            gate, {"amount": 5, "refund_amount": "lots"},
            tool="charge")


def test_declared_weaker_word_text_still_fails_closed() -> None:
    # Operator pinned the field: text is unverifiable money.
    gate = HumanApprovalGate(
        amount_arguments={"charge": "refund_to"})
    with pytest.raises(Exception, match="verified"):
        _approve_buy_with_ceiling(
            gate, {"amount": 5, "refund_to": "card"}, tool="charge")


# --- item 86: formatted money strings in weaker fields ---
#
# Item 3 counted weaker fields only when the value parsed as a
# number, so formatted money ("1,000,000") dropped out of the
# candidate set and executed under ceilings/step-up — released
# 0.5.0 denied the same calls. Line is digits: no numeric
# character = who/where text, passes; digit-bearing but
# unparseable = unverifiable, fails closed. Both directions,
# ceiling and step-up, beside a small recognised amount.


@pytest.mark.parametrize(
    "name,value",
    [
        ("balance_due", "1,000,000"),
        ("balance_due", "$10,000,000"),
        ("balance_due", "₹10,00,000"),
        ("payment_due", "10 lakh"),
        ("deposit_account", "ACC-123"),
        ("refund_to", "card-1234"),
        ("paid_by", "visa1234"),
        ("balance_due", "1,0"),  # small but unparseable: no guessing
        ("balance_due", "१० लाख"),  # Devanagari digits + unit word
        ("balance_due", "10²"),  # superscript numeric
        ("balance_due", "Ⅻ"),  # Roman numeral: isnumeric, not isdigit
        ("balance_due", "十万"),  # CJK numerals
        ("balance_due", ["1,000,000"]),  # hidden one level down
        ("balance_due", {"x": "1,000,000"}),
        ("balance_due", b"1,000,000"),
    ],
)
def test_formatted_money_weaker_fields_fail_closed(
    name: str, value: Any
) -> None:
    gate = HumanApprovalGate()
    with pytest.raises(Exception, match="verified"):
        _approve_buy_with_ceiling(
            gate, {"amount": 5, name: value}, tool="settle")
    assert _step_up_gate().requires_approval(
        "settle", {"amount": 5, name: value})


def test_formatted_money_nested_weaker_field_fails_closed() -> None:
    gate = HumanApprovalGate()
    arguments = {"amount": 5, "payment": {"balance_due": "1,000,000"}}
    with pytest.raises(Exception, match="verified"):
        _approve_buy_with_ceiling(gate, arguments, tool="settle")
    assert _step_up_gate().requires_approval("settle", arguments)


@pytest.mark.parametrize(
    "name,value",
    [
        ("refund_to", "card"),
        ("paid_by", "alice"),
        ("deposit_account", "savings"),
        ("payment_due", "tomorrow"),
        ("balance_due", "card"),
        ("balance_due", None),
        ("deposit_account", {"bank": "x"}),
        ("refund_to", ["card"]),
    ],
)
def test_digit_free_weaker_fields_still_pass(
    name: str, value: Any
) -> None:
    gate = HumanApprovalGate()
    decision = _approve_buy_with_ceiling(
        gate, {"amount": 5, name: value}, tool="settle")
    assert decision.approved
    assert not _step_up_gate().requires_approval(
        "settle", {"amount": 5, name: value})


# --- item 86b (#88): spelled-out amounts in weaker fields ---
#
# "ten lakh" / "one million dollars" carry no digit, so the
# #86 digit line let them execute under ceilings/step-up.
# Trigger is a scale word (hundred/dozen/thousand/lakh/crore/
# million/...), alone or after a cardinal; ambiguous units
# (k/grand/lac, currency) count only after a cardinal. A bare
# cardinal is ordinary who/where/when text and still passes.
# Both directions, ceiling and step-up, beside a small amount.


@pytest.mark.parametrize(
    "name,value",
    [
        ("balance_due", "ten lakh"),
        ("balance_due", "one million dollars"),
        ("payment_due", "five thousand"),
        ("balance_due", "two crore"),
        ("balance_due", "three billion"),
        ("balance_due", "a hundred"),
        ("balance_due", "one hundred"),
        ("balance_due", "two dozen"),
        ("balance_due", "a dozen"),
        ("balance_due", "million"),  # scale word alone
        ("balance_due", "lakh"),
        ("balance_due", "hundreds"),
        ("balance_due", "TEN LAKH"),  # case
        ("balance_due", "ten-lakh"),  # hyphenated
        ("balance_due", "one-million-dollar"),
        ("balance_due", "ten k"),  # ambiguous unit + cardinal
        ("balance_due", "ten-k"),
        ("balance_due", "ten grand"),
        ("balance_due", "ten lac"),
        ("balance_due", "ten dollars"),  # cardinal + currency
        ("balance_due", "one dollar"),
        ("balance_due", "few lakh"),  # quantifier + scale
        ("balance_due", "several crore"),
        ("balance_due", "couple of dozen"),
        ("balance_due", "first million"),  # ordinal + scale
        ("balance_due", "tenlakh"),  # concatenated
        ("balance_due", "fivehundred"),
        ("balance_due", "tendollars"),
        ("balance_due", "milliondollars"),
        ("balance_due", "दस लाख"),  # Hindi: das lakh
        ("balance_due", "एक करोड़"),  # Hindi: ek crore
        ("paid_by", "ten lakh"),  # other weaker name
        ("balance_due", ["ten lakh"]),  # hidden one level down
        ("balance_due", {"x": "ten lakh"}),
        ("balance_due", b"ten lakh"),
    ],
)
def test_number_word_weaker_fields_fail_closed(
    name: str, value: Any
) -> None:
    gate = HumanApprovalGate()
    with pytest.raises(Exception, match="verified"):
        _approve_buy_with_ceiling(
            gate, {"amount": 5, name: value}, tool="settle")
    assert _step_up_gate().requires_approval(
        "settle", {"amount": 5, name: value})


def test_number_word_nested_weaker_field_fails_closed() -> None:
    gate = HumanApprovalGate()
    arguments = {"amount": 5, "payment": {"balance_due": "ten lakh"}}
    with pytest.raises(Exception, match="verified"):
        _approve_buy_with_ceiling(gate, arguments, tool="settle")
    assert _step_up_gate().requires_approval("settle", arguments)


@pytest.mark.parametrize(
    "name,value",
    [
        ("refund_to", "card"),
        ("paid_by", "alice"),
        ("payment_due", "tomorrow"),
        ("balance_due", "one"),  # bare cardinal
        ("balance_due", "two"),
        ("balance_due", "ten"),
        ("payment_due", "one day"),
        ("refund_to", "two accounts"),
        ("payment_due", "one-time"),
        ("refund_to", "a card"),  # article, no scale/unit
        ("deposit_account", "an account"),
        ("refund_to", "dollar account"),  # currency alone
        ("deposit_account", "rupee account"),
        ("paid_by", "grand hotel"),  # grand alone
        ("paid_by", "Lakhan"),  # scale as substring, not token
        ("paid_by", "Millie"),
        ("deposit_account", {"bank": "one"}),
        ("balance_due", b"card"),
    ],
)
def test_bare_cardinal_weaker_fields_still_pass(
    name: str, value: Any
) -> None:
    gate = HumanApprovalGate()
    decision = _approve_buy_with_ceiling(
        gate, {"amount": 5, name: value}, tool="settle")
    assert decision.approved
    assert not _step_up_gate().requires_approval(
        "settle", {"amount": 5, name: value})


# --- item 86c (#90): abbreviations, currency, invisible chars ---
#
# "ten bn" / "$fifty" / "fifty USD" / "twenty quid" ran under a
# ceiling of 100, as did a scale word split by a zero-width
# space or soft hyphen ("mil<ZWSP>lion"). Abbreviations and
# quid count after a cardinal, currency codes/symbols beside
# one, and invisible format characters are stripped from the
# detection copy so split words rejoin. Bare abbreviations,
# bare currency codes and split ordinary words still pass.
# Both directions, ceiling and step-up, beside a small amount.


@pytest.mark.parametrize(
    "name,value",
    [
        ("balance_due", "ten bn"),  # scale abbreviations
        ("balance_due", "ten mn"),
        ("balance_due", "ten mil"),
        ("balance_due", "ten thou"),
        ("balance_due", "TEN BN"),  # case
        ("balance_due", "ten-bn"),  # hyphenated
        ("balance_due", "tenbn"),  # concatenated
        ("balance_due", "few mn"),  # quantifier + abbreviation
        ("balance_due", "$fifty"),  # symbol + cardinal
        ("balance_due", "$ fifty"),
        ("balance_due", "fifty $"),
        ("balance_due", "£twenty"),
        ("balance_due", "€fifty"),
        ("balance_due", "₹fifty"),
        ("balance_due", "fifty USD"),  # cardinal + code
        ("balance_due", "USD fifty"),  # code + cardinal
        ("balance_due", "fifty INR"),
        ("balance_due", "INR fifty"),
        ("balance_due", "fiftyusd"),  # concatenated code
        ("balance_due", "usdfifty"),
        ("balance_due", "twenty quid"),  # cardinal + quid
        ("balance_due", "a quid"),
        ("balance_due", "mil\u200blion"),  # zero-width space
        ("balance_due", "mil\u00adlion"),  # soft hyphen
        ("balance_due", "mil\u200clion"),  # ZWNJ
        ("balance_due", "mil\u2060lion"),  # word joiner
        ("balance_due", "fif\u200bty USD"),  # split cardinal
        ("balance_due", "$fif\u200bty"),
        ("balance_due", "ten\u200bbn"),  # split pair rejoins
        ("balance_due", "twenty\u00adquid"),
        ("paid_by", "ten bn"),  # other weaker name
        ("balance_due", ["fifty USD"]),  # hidden one level down
        ("balance_due", {"x": "$fifty"}),
        ("balance_due", b"twenty quid"),
    ],
)
def test_abbrev_currency_invisible_weaker_fields_fail_closed(
    name: str, value: Any
) -> None:
    gate = HumanApprovalGate()
    with pytest.raises(Exception, match="verified"):
        _approve_buy_with_ceiling(
            gate, {"amount": 5, name: value}, tool="settle")
    assert _step_up_gate().requires_approval(
        "settle", {"amount": 5, name: value})


@pytest.mark.parametrize(
    "name,value",
    [
        ("deposit_account", "mil account"),  # abbreviation alone
        ("deposit_account", "bn account"),
        ("paid_by", "Thou"),  # thou alone
        ("deposit_account", "USD account"),  # code alone
        ("deposit_account", "a USD account"),  # article + code
        ("deposit_account", "INR account"),
        ("paid_by", "quid pro quo"),  # quid, no cardinal
        ("refund_to", "$card"),  # symbol, no cardinal
        ("paid_by", "$alice"),
        ("balance_due", "fifty accounts"),  # cardinal, no unit
        ("paid_by", "ali\u200bce"),  # split ordinary word
        ("refund_to", "car\u00add"),
        ("payment_due", "one\u200bday"),  # split bare cardinal
        ("paid_by", "grand\u200bhotel"),
        ("balance_due", b"USD account"),
    ],
)
def test_bare_abbrev_currency_weaker_fields_still_pass(
    name: str, value: Any
) -> None:
    gate = HumanApprovalGate()
    decision = _approve_buy_with_ceiling(
        gate, {"amount": 5, name: value}, tool="settle")
    assert decision.approved
    assert not _step_up_gate().requires_approval(
        "settle", {"amount": 5, name: value})


# --- item 2: MCP negative cache / miss rate limit ---


def _text(result: Any) -> str:
    if isinstance(result, dict):
        return str(result["content"][0]["text"])
    return str(result.content[0].text)


class _PagedSession:
    """100-page list_tools; counts page requests."""

    def __init__(self, tools: list[str]) -> None:
        self.tools = tools
        self.page_requests = 0
        self.executed: list[str] = []

    async def list_tools(
        self, cursor: str | None = None
    ) -> dict[str, Any]:
        self.page_requests += 1
        page = 0 if cursor is None else int(cursor)
        result: dict[str, Any] = {
            "tools": [{"name": t} for t in self.tools]
            if page == 0 else [],
        }
        if page < 99:
            result["nextCursor"] = str(page + 1)
        return result

    async def call_tool(self, name: str, arguments: dict) -> dict:
        self.executed.append(name)
        return {"name": name}


async def test_paced_invented_names_do_not_refetch() -> None:
    # Item 2 evidence: 20 invented names 2s apart against a
    # 100-page server gave 20 listings (2,000 page requests).
    clock = [1000.0]
    session = _PagedSession(["get_balance"])
    governed = govern_mcp_session(
        session, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        _clock=lambda: clock[0])
    for i in range(20):
        result = await governed.call_tool(f"invented_{i}", {})
        assert "DENIED" in _text(result)
        clock[0] += 2.0
    # One listing, plus at most one rate-limited miss refresh
    # per 10s window — never one per name.
    assert session.page_requests <= 500
    assert session.executed == []
    # Real tool still works.
    assert await governed.call_tool("get_balance", {}) == {
        "name": "get_balance"}


async def test_same_invented_name_negative_cached_for_ttl() -> None:
    clock = [1000.0]
    session = _PagedSession(["get_balance"])
    governed = govern_mcp_session(
        session, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        _clock=lambda: clock[0])
    assert "DENIED" in _text(await governed.call_tool("invented", {}))
    assert session.page_requests == 100
    clock[0] += 20.0  # past rate limit, inside negative TTL
    assert "DENIED" in _text(await governed.call_tool("invented", {}))
    assert session.page_requests == 100
    clock[0] += 11.0  # negative entry expired: one refetch
    assert "DENIED" in _text(await governed.call_tool("invented", {}))
    assert session.page_requests == 200


async def test_invalidate_clears_negative_cache() -> None:
    clock = [1000.0]
    session = _PagedSession(["get_balance"])
    governed = govern_mcp_session(
        session, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        _clock=lambda: clock[0])
    assert "DENIED" in _text(await governed.call_tool("new_tool", {}))
    session.tools.append("new_tool")
    # Still negative-cached until invalidation (list_changed).
    assert "DENIED" in _text(await governed.call_tool("new_tool", {}))
    governed.invalidate_list_tools_cache()
    assert await governed.call_tool("new_tool", {}) == {
        "name": "new_tool"}


# --------------------------------------------------------------------------
# Section: issue93_96_fixes
# --------------------------------------------------------------------------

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


# --------------------------------------------------------------------------
# Section: issue70_round7
# --------------------------------------------------------------------------

# --- 75 MCP ALLOW_ALL cap exhaustion -------------------------------------

async def test_mcp_invented_names_do_not_lock_out_real_tool() -> None:
    class Session:
        def __init__(self) -> None:
            self.executed: list[str] = []

        async def list_tools(self) -> dict[str, Any]:
            return {"tools": [{"name": "get_balance"}]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            self.executed.append(name)
            return {"name": name}

    session = Session()
    governed = govern_mcp_session(
        session, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        max_registered_tools=3)
    for i in range(300):
        result = await governed.call_tool(f"invented_{i}", {})
        assert "DENIED" in _text(result)
        assert "does not offer" in _text(result)
    # Rejected names consumed no slots and never reached the server.
    assert session.executed == []
    assert len(governed._harness.registry._tools) == 0
    assert await governed.call_tool("get_balance", {}) == {
        "name": "get_balance"}
    assert session.executed == ["get_balance"]


async def test_mcp_list_tools_pagination_and_shapes() -> None:
    class Paged:
        async def list_tools(
            self, cursor: str | None = None
        ) -> dict[str, Any]:
            if cursor is None:
                return {
                    "tools": [{"name": "first"}],
                    "nextCursor": "page2",
                }
            return {"tools": [{"name": "second"}]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    governed = govern_mcp_session(
        Paged(), allowed_tools=ALLOW_ALL_TOOLS, trace=False)
    assert await governed.call_tool("second", {}) == {"name": "second"}
    assert "DENIED" in _text(await governed.call_tool("third", {}))

    class SyncList:
        def list_tools(self) -> list[str]:
            return ["only"]

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    governed = govern_mcp_session(
        SyncList(), allowed_tools=ALLOW_ALL_TOOLS, trace=False)
    assert await governed.call_tool("only", {}) == {"name": "only"}
    assert "DENIED" in _text(await governed.call_tool("other", {}))


async def test_mcp_list_tools_failure_falls_back_to_lru() -> None:
    class Broken:
        async def list_tools(self) -> Any:
            raise RuntimeError("server down")

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    governed = govern_mcp_session(
        Broken(), allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        max_registered_tools=2)
    for i in range(10):
        assert await governed.call_tool(f"tool_{i}", {}) == {
            "name": f"tool_{i}"}
    assert len(governed._harness.registry._tools) == 2
    assert await governed.call_tool("get_balance", {}) == {
        "name": "get_balance"}


async def test_mcp_lru_evicts_idle_not_inflight() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class Session:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            if name == "slow":
                started.set()
                await release.wait()
            return {"name": name}

    governed = govern_mcp_session(
        Session(), allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        max_registered_tools=2)
    slow = asyncio.create_task(governed.call_tool("slow", {}))
    await started.wait()
    # Fill/evict around the in-flight registration.
    assert await governed.call_tool("a", {}) == {"name": "a"}
    assert await governed.call_tool("b", {}) == {"name": "b"}
    registry = governed._harness.registry
    assert "slow" in registry  # pinned while in flight
    release.set()
    assert await slow == {"name": "slow"}
    assert len(registry._tools) <= 2
    assert await governed.call_tool("slow", {}) == {"name": "slow"}


# --- 76 benign fields are not amounts --------------------------------------

_BENIGN = (
    "total_pages", "total_items", "minor_version", "max_value",
    "default_value", "sum_of_squares", "sum", "align",
)


def test_benign_fields_do_not_trip_step_up() -> None:
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=100)
    payload: dict[str, Any] = {"amount": 5}
    payload.update({name: 500 for name in _BENIGN})
    assert not gate.requires_approval("charge", payload)
    # The real amount still binds beside the benign fields.
    assert gate.requires_approval(
        "charge", {**payload, "amount": 99_999})


def test_benign_fields_do_not_trip_delegation_ceiling() -> None:
    payload: dict[str, Any] = {"amount": 5}
    payload.update({name: 500 for name in _BENIGN})
    decision = HumanApprovalGate().request_approval(
        "charge",
        lambda _r: ApprovalDecision(
            approver="m", delegation=Delegation(max_amount=100)),
        tool_name="charge", arguments=payload)
    assert decision.approved
    with pytest.raises(Exception) as excinfo:
        HumanApprovalGate().request_approval(
            "charge",
            lambda _r: ApprovalDecision(
                approver="m", delegation=Delegation(max_amount=100)),
            tool_name="charge",
            arguments={**payload, "amount": 99_999})
    assert getattr(excinfo.value, "reason_code", None) is \
        DenialReason.DELEGATION_CEILING


def test_money_shaped_weak_tokens_still_bind() -> None:
    gate = HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=100)
    for name in (
        "grand_total", "total_amount", "total_value", "payment_sum",
        "transfer_value", "minor_units", "amount_in_minor_units",
        "subtotal", "withdrawal_sum",
    ):
        assert gate.requires_approval("charge", {name: 500}), name


# --- 77 no-side-effect failures refund --------------------------------------

def test_no_side_effect_failure_refunds_budget() -> None:
    budget = BudgetTracker(max_cost_usd=1.0)
    harness = Harness(
        allowed_tools=["charge", "ok"], trace=False, budget=budget,
        estimated_cost_usd=0.25)

    @harness.govern
    def charge(amount: float) -> str:
        if amount < 0:
            raise NoSideEffectError("amount must be >= 0")
        raise RuntimeError("charged then timed out")

    @harness.govern
    def ok() -> str:
        return "ok"

    for _ in range(4):
        with pytest.raises(GovernanceDenied) as excinfo:
            charge(amount=-1)
        assert excinfo.value.executed
        assert excinfo.value.no_side_effect
    # Four bad-input failures drained nothing; healthy tool runs.
    assert budget.total_cost_usd == 0.0
    assert ok() == "ok"
    assert budget.total_cost_usd == pytest.approx(0.25)
    # Undeclared executed failure still books (unknown outcome).
    with pytest.raises(GovernanceDenied) as excinfo:
        charge(amount=10)
    assert not excinfo.value.no_side_effect
    assert budget.total_cost_usd == pytest.approx(0.5)


def test_no_side_effect_denial_text_and_stall() -> None:
    from airframe.harness import denial_text

    budget = BudgetTracker(max_cost_usd=1.0)
    detector = StallDetector(stall_threshold=2)
    harness = Harness(
        allowed_tools=["charge"], trace=False, budget=budget,
        estimated_cost_usd=0.25, stall_detector=detector)

    @harness.govern
    def charge() -> str:
        raise NoSideEffectError("bad input")

    with pytest.raises(GovernanceDenied) as first:
        charge()
    text = denial_text(first.value)
    assert "before any side effect" in text
    assert "may stand" not in text
    # Still counts toward the breaker (loop brake), budget refunded.
    with pytest.raises(Exception) as second:
        charge()
    assert "no side effect" in denial_text(second.value)  # type: ignore[arg-type]
    assert detector.is_open_for("charge")
    assert budget.total_cost_usd == 0.0


# --- 55 nit: agreeing tracer/trace ------------------------------------------

def test_agreeing_tracer_and_trace_do_not_raise() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        assert Harness(
            allowed_tools=[], tracer=False, trace=False).tracer is None
        with pytest.raises(ValueError):
            Harness(allowed_tools=[], tracer=False, trace=True)

    class Session:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {}

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        governed = govern_mcp_session(
            Session(), allowed_tools=["x"], tracer=False, trace=False)
        assert governed._harness.tracer is None
        with pytest.raises(ValueError):
            govern_mcp_session(
                Session(), allowed_tools=["x"],
                tracer=False, trace=True)


# --- 25 residual: pin-deadline overspend is bounded -------------------------

def test_pin_deadline_overspend_bounded_by_late_estimates() -> None:
    clock = [1000.0]
    budget = BudgetTracker(
        max_cost_usd=1.0, reservation_ttl_seconds=10.0,
        pin_ttl_seconds=20.0, _clock=lambda: clock[0])
    late = budget.reserve(estimated_cost_usd=0.8)
    budget.pin(late)
    clock[0] += 21  # past pin deadline: hold reclaimed
    assert budget.sweep_expired()
    other = budget.reserve(estimated_cost_usd=0.8)
    budget.reconcile(other, 0, 0, cost_usd=0.8)
    # Late worker settles: books actuals past the ceiling, bounded
    # by its own estimate (0.8) — total <= cap + late estimate.
    # Late reconcile cannot fit and commits nothing (atomic);
    # booking the actual that happened is record_usage, which
    # commits then raises past the ceiling.
    with pytest.raises(Exception):
        budget.reconcile(late, 0, 0, cost_usd=0.8)
    assert budget.total_cost_usd == pytest.approx(0.8)
    with pytest.raises(Exception):
        budget.record_usage(0, 0, cost_usd=0.8)
    assert budget.total_cost_usd <= 1.0 + 0.8 + 1e-9


def test_rule_still_binds_named_benign_argument() -> None:
    # Explicitly named rule arguments are operator policy, not
    # auto-detection: a rule on total_pages still fires.
    rule = ApprovalRule("list", "total_pages", gt=10)
    assert rule.matches("list", {"total_pages": 500})
    assert not rule.matches("list", {"total_pages": 5})


# --------------------------------------------------------------------------
# Section: issue70_round8
# --------------------------------------------------------------------------

class _SingleToolPagedSession:
    """100-page list_tools; counts page requests."""

    def __init__(self, tools: list[str]) -> None:
        self.tools = tools
        self.page_requests = 0
        self.executed: list[str] = []

    async def list_tools(
        self, cursor: str | None = None
    ) -> dict[str, Any]:
        self.page_requests += 1
        page = 0 if cursor is None else int(cursor)
        result: dict[str, Any] = {
            "tools": [{"name": self.tools[0]}] if page == 0 else [],
        }
        if page < 99:
            result["nextCursor"] = str(page + 1)
        return result

    async def call_tool(self, name: str, arguments: dict) -> dict:
        self.executed.append(name)
        return {"name": name}


async def test_invented_names_do_not_refetch_listing() -> None:
    clock = [1000.0]
    session = _SingleToolPagedSession(["get_balance"])
    governed = govern_mcp_session(
        session, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        _clock=lambda: clock[0])
    for i in range(20):
        result = await governed.call_tool(f"invented_{i}", {})
        assert "DENIED" in _text(result)
    # One 100-page listing total, not one per invented name.
    assert session.page_requests == 100
    assert session.executed == []
    # Real tool still works off the cached listing.
    assert await governed.call_tool("get_balance", {}) == {
        "name": "get_balance"}
    assert session.page_requests == 100


async def test_new_tool_negative_cached_until_ttl_or_invalidate() -> None:
    clock = [1000.0]

    class Simple:
        def __init__(self) -> None:
            self.tools = ["get_balance"]
            self.fetches = 0

        async def list_tools(self) -> dict[str, Any]:
            self.fetches += 1
            return {"tools": [{"name": t} for t in self.tools]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    simple = Simple()
    governed = govern_mcp_session(
        simple, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        _clock=lambda: clock[0])
    assert "DENIED" in _text(await governed.call_tool("invented", {}))
    assert simple.fetches == 1
    simple.tools.append("new_tool")
    # #84 item 2: the miss negative-caches the name for the TTL
    # (miss refreshes are rate-limited), so a just-added tool
    # that was previously missed denies until the entry expires
    # or invalidate_list_tools_cache() is called on
    # tools/list_changed.
    assert "DENIED" in _text(await governed.call_tool("new_tool", {}))
    assert simple.fetches == 1
    clock[0] += 1.1
    assert "DENIED" in _text(await governed.call_tool("new_tool", {}))
    assert simple.fetches == 1
    clock[0] += 30.0
    assert await governed.call_tool("new_tool", {}) == {
        "name": "new_tool"}
    assert simple.fetches == 2


async def test_invalidate_cache_refetches_immediately() -> None:
    clock = [1000.0]

    class Simple:
        def __init__(self) -> None:
            self.tools = ["get_balance"]
            self.fetches = 0

        async def list_tools(self) -> dict[str, Any]:
            self.fetches += 1
            return {"tools": [{"name": t} for t in self.tools]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    simple = Simple()
    governed = govern_mcp_session(
        simple, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        _clock=lambda: clock[0])
    assert "DENIED" in _text(await governed.call_tool("new_tool", {}))
    simple.tools.append("new_tool")
    governed.invalidate_list_tools_cache()
    assert await governed.call_tool("new_tool", {}) == {
        "name": "new_tool"}
    assert simple.fetches == 2


async def test_cache_ttl_expiry_refetches() -> None:
    clock = [1000.0]

    class Simple:
        def __init__(self) -> None:
            self.fetches = 0

        async def list_tools(self) -> dict[str, Any]:
            self.fetches += 1
            return {"tools": [{"name": "get_balance"}]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    simple = Simple()
    governed = govern_mcp_session(
        simple, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        list_tools_cache_ttl_seconds=10.0, _clock=lambda: clock[0])
    assert "DENIED" in _text(await governed.call_tool("invented", {}))
    clock[0] += 5  # inside TTL + miss-refresh rate limit: cached
    assert "DENIED" in _text(await governed.call_tool("invented2", {}))
    assert simple.fetches == 1
    clock[0] += 11  # past TTL: refetch
    assert "DENIED" in _text(await governed.call_tool("invented3", {}))
    assert simple.fetches == 2


async def test_list_tools_failure_cached_briefly_then_retried() -> None:
    clock = [1000.0]

    class Flaky:
        def __init__(self) -> None:
            self.fetches = 0
            self.down = True

        async def list_tools(self) -> dict[str, Any]:
            self.fetches += 1
            if self.down:
                raise RuntimeError("server down")
            return {"tools": [{"name": "get_balance"}]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    flaky = Flaky()
    governed = govern_mcp_session(
        flaky, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        _clock=lambda: clock[0])
    # Failure falls back to LRU: real tools are not denied, and
    # the failure is not refetched per name.
    for i in range(5):
        assert await governed.call_tool(f"tool_{i}", {}) == {
            "name": f"tool_{i}"}
    assert flaky.fetches == 1
    flaky.down = False
    clock[0] += 1.1  # failure cache expires: retry succeeds
    assert "DENIED" in _text(await governed.call_tool("invented", {}))
    assert flaky.fetches == 2


async def test_concurrent_invented_names_share_one_fetch() -> None:
    class Slow:
        def __init__(self) -> None:
            self.fetches = 0

        async def list_tools(self) -> dict[str, Any]:
            self.fetches += 1
            await asyncio.sleep(0.05)
            return {"tools": [{"name": "get_balance"}]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    slow = Slow()
    governed = govern_mcp_session(
        slow, allowed_tools=ALLOW_ALL_TOOLS, trace=False)
    results = await asyncio.gather(*(
        governed.call_tool(f"invented_{i}", {}) for i in range(10)))
    assert all("DENIED" in _text(r) for r in results)
    assert slow.fetches == 1


async def test_zero_ttl_disables_cache() -> None:
    class Simple:
        def __init__(self) -> None:
            self.fetches = 0

        async def list_tools(self) -> dict[str, Any]:
            self.fetches += 1
            return {"tools": [{"name": "get_balance"}]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    simple = Simple()
    governed = govern_mcp_session(
        simple, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        list_tools_cache_ttl_seconds=0)
    for i in range(3):
        assert "DENIED" in _text(
            await governed.call_tool(f"invented_{i}", {}))
    assert simple.fetches == 3


def test_invalid_cache_ttl_raises() -> None:
    class Simple:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {}

    for bad in (-1.0, float("nan"), float("inf"), True, "30"):
        with pytest.raises(ValueError):
            govern_mcp_session(
                Simple(), allowed_tools=ALLOW_ALL_TOOLS, trace=False,
                list_tools_cache_ttl_seconds=bad)  # type: ignore[arg-type]


async def test_invalidate_during_fetch_does_not_repopulate() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class Slow:
        def __init__(self) -> None:
            self.tools = ["get_balance"]
            self.fetches = 0

        async def list_tools(self) -> dict[str, Any]:
            self.fetches += 1
            if self.fetches == 1:
                started.set()
                await release.wait()
            return {"tools": [{"name": t} for t in self.tools]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    slow = Slow()
    governed = govern_mcp_session(
        slow, allowed_tools=ALLOW_ALL_TOOLS, trace=False)
    pending = asyncio.create_task(governed.call_tool("invented", {}))
    await started.wait()
    slow.tools.append("new_tool")
    governed.invalidate_list_tools_cache()
    release.set()
    assert "DENIED" in _text(await pending)
    # The pre-change listing was not cached: next call refetches
    # immediately (no cooldown wait) and sees the new tool.
    assert await governed.call_tool("new_tool", {}) == {
        "name": "new_tool"}
    assert slow.fetches == 2


# ---------------------------------------------------------------------------
# Issue #103: Strict-mode whole-name exemption and formatted amount values
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra_args", "expect_denied"),
    [
        # Benign exact whole-name matches execute (allowed).
        ({"premium": 50, "total_pages": 5_000}, False),
        ({"premium": 50, "quantity": 5_000}, False),
        ({"premium": 50, "account_id": 5_000}, False),
        ({"premium": 50, "max_value": 5_000}, False),
        ({"premium": 50, "price_id": 5_000}, False),
        ({"premium": 50, "minor_version": 5_000}, False),
        # Multi-token names must NOT inherit an exemption from max/min/total/default/old.
        ({"max_premium": 5_000}, True),
        ({"min_premium": 5_000}, True),
        ({"total_premium": 5_000}, True),
        ({"default_stipend": 5_000}, True),
        ({"old_bounty": 5_000}, True),
        # Formatted/padded/cased/separator/Unicode variants of exempt 'premium' fail closed.
        ({"premium ": 5_000}, True),
        ({" premium": 5_000}, True),
        ({"PREMIUM": 5_000}, True),
        ({"pre_mium": 5_000}, True),
        ({"pre-mium": 5_000}, True),
        ({"ｐｒｅｍｉｕｍ": 5_000}, True),
        ({"pre\u200bmium": 5_000}, True),
        # Formatted / spelled-out amounts on unclassified fields fail closed in strict mode.
        ({"max_premium": "1,000,000"}, True),
        ({"max_premium": "$10,000"}, True),
        ({"max_premium": "fifty thousand"}, True),
        ({"extra_fee": "1,000,000"}, True),
    ],
)
def test_issue103_strict_mode_whole_name_exemption_and_formatted_values(
    extra_args: dict[str, Any],
    expect_denied: bool,
) -> None:
    executed: list[dict[str, Any]] = []
    gate = HumanApprovalGate(
        rules=[ApprovalRule("buy_policy", "fee", gt=100)],
        amount_arguments={"buy_policy": "premium"},
        unclassified_numeric="deny",
    )
    harness = Harness(
        allowed_tools=["buy_policy"],
        approval_gate=gate,
        approval_callback=lambda _req: False,
        trace=False,
    )

    @harness.govern
    def buy_policy(fee: float, **kwargs: Any) -> dict[str, Any]:
        executed.append({"fee": fee, **kwargs})
        return {"ok": True}

    if expect_denied:
        with pytest.raises(GovernanceDenied):
            buy_policy(fee=5, **extra_args)
        assert executed == []
    else:
        assert buy_policy(fee=5, **extra_args) == {"ok": True}
        assert len(executed) == 1


@pytest.mark.parametrize(
    ("premium_value", "expect_denied"),
    [
        ("1,000,000", True),
        ("$10,000", True),
        ("ten lakh", True),
        (b"1000000", True),
        (b"1,000,000", True),
        ("1000000".encode("utf-16"), True),
        ("ten lakh".encode("utf-16"), True),
        (bytearray(b"1000000"), True),
        ([1_000_000], True),
        (["1,000,000"], True),
        ((1_000_000,), True),
        ({"nested": 1_000_000}, True),
        ("standard", False),
    ],
)
@pytest.mark.parametrize("pinned_amount", [None, "fee"])
def test_issue103_strict_encoded_premium_fails_closed_all_paths(
    premium_value: Any,
    expect_denied: bool,
    pinned_amount: str | None,
) -> None:
    args = {"fee": 10, "premium": premium_value}

    # 1. ApprovalRule path
    rule_gate = HumanApprovalGate(
        rules=[ApprovalRule("charge", "fee", gt=100)],
        unclassified_numeric="deny",
    )
    assert rule_gate.requires_approval("charge", args) is expect_denied

    # 2. Step-up threshold path
    step_gate = HumanApprovalGate(
        allowed_auth_methods=["passkey"],
        auth_method_amount_threshold=100,
        unclassified_numeric="deny",
    )
    assert step_gate.requires_approval("charge", args) is expect_denied

    # 3. Delegation ceiling path (both unpinned and pinned amount_argument)
    del_gate = HumanApprovalGate(unclassified_numeric="deny")
    decision = ApprovalDecision(
        approved=True,
        approver="alice",
        delegation=Delegation(max_amount=100, amount_argument=pinned_amount),
    )
    if expect_denied:
        with pytest.raises(ApprovalRejectedError) as exc_info:
            del_gate.request_approval(
                "charge",
                lambda _r, d=decision: d,
                tool_name="charge",
                arguments=args,
            )
        assert exc_info.value.reason_code is DenialReason.DELEGATION_CEILING
    else:
        approved = del_gate.request_approval(
            "charge",
            lambda _r, d=decision: d,
            tool_name="charge",
            arguments=args,
        )
        assert approved.approved is True


def test_issue103_strict_deque_and_memoryview_fail_closed() -> None:
    from collections import deque

    rule_gate = HumanApprovalGate(
        rules=[ApprovalRule("charge", "fee", gt=100)],
        unclassified_numeric="deny",
    )
    step_gate = HumanApprovalGate(
        allowed_auth_methods=["passkey"],
        auth_method_amount_threshold=100,
        unclassified_numeric="deny",
    )
    del_gate = HumanApprovalGate(unclassified_numeric="deny")
    decision = ApprovalDecision(
        approved=True,
        approver="alice",
        delegation=Delegation(max_amount=100),
    )

    for value in (deque([1_000_000]), deque(["1,000,000"]), memoryview(b"1000000")):
        args = {"fee": 10, "premium": value}
        assert rule_gate.requires_approval("charge", args) is True
        assert step_gate.requires_approval("charge", args) is True
        with pytest.raises(ApprovalRejectedError) as exc_info:
            del_gate.request_approval(
                "charge",
                lambda _r, d=decision: d,
                tool_name="charge",
                arguments=args,
            )
        assert exc_info.value.reason_code in (
            DenialReason.DELEGATION_CEILING,
            DenialReason.INVALID_APPROVAL,
        )


def test_issue103_strict_obfuscated_amount_sibling_fails_closed_when_pinned() -> None:
    del_gate = HumanApprovalGate(unclassified_numeric="deny")
    decision = ApprovalDecision(
        approved=True,
        approver="alice",
        delegation=Delegation(max_amount=100, amount_argument="fee"),
    )
    with pytest.raises(ApprovalRejectedError) as exc_info:
        del_gate.request_approval(
            "charge",
            lambda _r: decision,
            tool_name="charge",
            arguments={"fee": 10, "ｆｅｅ": 1_000_000},
        )
    assert exc_info.value.reason_code is DenialReason.DELEGATION_CEILING


# ---------------------------------------------------------------------------
# Issue #107 items 1 & 7: Padded/invisible tool names and scan blind spots
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool_name",
    [" refund_payment ", "refund\u200b_payment", "ｒｅｆｕｎｄ_payment"],
)
def test_issue107_padded_and_invisible_tool_names_still_match_rules(
    tool_name: str,
) -> None:
    gate = HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)],
        unclassified_numeric="deny",
    )
    assert gate.requires_approval(tool_name, {"amount_inr": 9999}) is True


def test_issue107_scanner_inspects_bytes_keys_and_deque() -> None:
    from collections import deque

    gate = HumanApprovalGate(
        rules=[ApprovalRule("charge", "amount", gt=100)],
    )
    assert gate.requires_approval("charge", {b"amount": 99999}) is True
    assert (
        gate.requires_approval("charge", {"items": deque([{"amount": 99999}])})
        is True
    )
