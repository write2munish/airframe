"""Declared amount arguments (#81): money fields name detection
cannot see.

Name detection is a heuristic — a money parameter called ``xyz``
is invisible to delegation ceilings and step-up thresholds, and
adding ever more names is the 76<->79 whack-a-mole. The operator
declares the field per tool instead
(``Harness(amount_arguments={"refund_payment": "xyz"})`` or
``@harness.govern(amount_argument="xyz")``); declared fields
always bind, name detection remains the fallback. Two directions
pinned here: declared weird names bind, benign undeclared names
pass, recognised undeclared names still bind.
"""

from __future__ import annotations

import warnings
from typing import Any

import pytest

from airframe import (
    ApprovalDecision,
    ApprovalRule,
    Delegation,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)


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
