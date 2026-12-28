"""Issue #84 items 1-5 (0.5.1 fix round).

1. Strict mode: unclassified numeric names (``premium`` beside a
   recognised ``fee``) were invisible to ceilings/step-up, with
   only a warning. ``unclassified_numeric="deny"`` treats them
   as amounts; default ``"warn"`` is unchanged.
2. MCP: invented names at agent pacing refetched the full
   ``list_tools`` listing every call. Negative cache + per-session
   miss-refresh rate limit.
3. Text fields with weaker money words (``refund_to="card"``)
   read as unverifiable amounts and denied ceilings.
   Item 86 (follow-up): that fix dropped formatted money
   strings (``balance_due="1,000,000"``) whole; digit-bearing
   unparseable values fail closed again, digit-free text passes.
   Item 86b (#88): spelled-out amounts (``"ten lakh"``) are
   digit-free too; a scale word fails closed, a bare cardinal
   (``"one day"``) still passes. Item 86c (#90): scale
   abbreviations, currency beside a cardinal, and words split
   by invisible format characters fail closed too.
4. ``airframe info`` dropped ``[pii]``/``[langgraph]`` as rich
   markup and listed only LangGraph (pinned in test_cli.py).
5. ``total_at_checkout`` / ``total_charged`` missed step-up
   (pinned in test_amount_name_table.py).

Two directions throughout: strict binds the invisible money and
still passes benign/below-threshold/declared fields; text fields
pass and numeric weaker-word fields still bind.
"""

from __future__ import annotations

import warnings
from typing import Any

import pytest

from airframe import (
    ALLOW_ALL_TOOLS,
    ApprovalDecision,
    ApprovalRule,
    Delegation,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)
from airframe.integrations.mcp import govern_mcp_session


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
        _approve_with_ceiling(
            gate, {"premium": 10_000_000, "fee": 5})
    assert getattr(excinfo.value, "reason_code", None) is \
        DenialReason.DELEGATION_CEILING
    _approve_with_ceiling(gate, {"premium": 50, "fee": 5})


def test_strict_binds_beside_pinned_delegation_argument() -> None:
    gate = HumanApprovalGate(unclassified_numeric="deny")
    with pytest.raises(Exception, match="ceiling"):
        _approve_with_ceiling(
            gate, {"premium": 10_000_000, "fee": 5},
            amount_argument="fee",
        )


def test_warn_ceiling_still_warns_once() -> None:
    gate = HumanApprovalGate()
    with pytest.warns(UserWarning, match="premium"):
        _approve_with_ceiling(
            gate, {"premium": 10_000_000, "fee": 5})


def test_strict_ceiling_no_false_warning() -> None:
    gate = HumanApprovalGate(unclassified_numeric="deny")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _approve_with_ceiling(gate, {"premium": 50, "fee": 5})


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
    decision = _approve_with_ceiling(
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
        _approve_with_ceiling(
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
        _approve_with_ceiling(
            gate, {"amount": 5, "refund_amount": "lots"},
            tool="charge")


def test_declared_weaker_word_text_still_fails_closed() -> None:
    # Operator pinned the field: text is unverifiable money.
    gate = HumanApprovalGate(
        amount_arguments={"charge": "refund_to"})
    with pytest.raises(Exception, match="verified"):
        _approve_with_ceiling(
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
        _approve_with_ceiling(
            gate, {"amount": 5, name: value}, tool="settle")
    assert _step_up_gate().requires_approval(
        "settle", {"amount": 5, name: value})


def test_formatted_money_nested_weaker_field_fails_closed() -> None:
    gate = HumanApprovalGate()
    arguments = {"amount": 5, "payment": {"balance_due": "1,000,000"}}
    with pytest.raises(Exception, match="verified"):
        _approve_with_ceiling(gate, arguments, tool="settle")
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
    decision = _approve_with_ceiling(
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
        _approve_with_ceiling(
            gate, {"amount": 5, name: value}, tool="settle")
    assert _step_up_gate().requires_approval(
        "settle", {"amount": 5, name: value})


def test_number_word_nested_weaker_field_fails_closed() -> None:
    gate = HumanApprovalGate()
    arguments = {"amount": 5, "payment": {"balance_due": "ten lakh"}}
    with pytest.raises(Exception, match="verified"):
        _approve_with_ceiling(gate, arguments, tool="settle")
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
    decision = _approve_with_ceiling(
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
        _approve_with_ceiling(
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
    decision = _approve_with_ceiling(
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
