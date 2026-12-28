"""Human approval gate: identity, delegation, step-up auth."""

from __future__ import annotations

import fnmatch
import inspect
import math
import numbers
import re
import time
import unicodedata
import warnings
from asyncio import CancelledError
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, Callable, Iterable, Literal, cast

from airframe.governance.call_bound import (
    CallBoundApprovalStore,
    CallBoundApprovalToken,
    PayloadResolver,
    canonical_call_payload,
    compute_call_hash,
)
from airframe.governance.errors import (
    ApprovalRejectedError,
    ApprovalRequest,
    DenialReason,
    redact_argument_values,
    validate_str_collection,
)

#: What happens to a numeric argument whose name amount detection
#: cannot classify (#84 item 1). ``warn`` (default): warn once when
#: an amount policy is in play, otherwise ignore it — the #81
#: behaviour. ``deny`` (strict, opt-in): treat it as an amount, so
#: delegation ceilings deny and step-up thresholds trigger on it
#: exactly as if it had been declared; declaring the field (or
#: ``amount_arguments={tool: []}`` for a tool that moves no money)
#: classifies it and takes it out of strict mode.
UnclassifiedNumericPolicy = Literal["warn", "deny"]


def validate_unclassified_numeric(
    value: Any,
) -> UnclassifiedNumericPolicy:
    """Reject a bogus ``unclassified_numeric`` everywhere, including
    beside ``harness=`` where the adapter value would otherwise be
    warned-and-ignored without ever being checked (#70 shape)."""
    if value not in ("warn", "deny"):
        raise ValueError(
            "unclassified_numeric must be 'warn' or 'deny'"
        )
    return cast(UnclassifiedNumericPolicy, value)


_ExactNumber = Decimal | Fraction | float


def _coerce_exact_amount(value: Any) -> _ExactNumber | None:
    """Exact numeric representation for threshold/ceiling comparisons (#95).

    Preserves full precision for ``int``, ``Decimal``, ``Fraction``, and
    numeric strings so values above ``2**53`` (or high-precision decimals
    like ``100000000000000000.01``) never round down to a threshold.
    Non-finite values return ``None``; finite magnitudes exceeding
    Decimal's exponent range return signed ``math.inf`` so ceilings
    still bind without raising ``OverflowError``.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, Fraction):
        return value
    if isinstance(value, numbers.Integral):
        return Decimal(int(value))
    if isinstance(value, float):
        return Decimal(str(value)) if math.isfinite(value) else None
    if isinstance(value, str):
        stripped = value.strip()
        try:
            parsed = Decimal(stripped)
        except InvalidOperation:
            return None
        return parsed if parsed.is_finite() else None
    if isinstance(value, numbers.Real):
        try:
            if not math.isfinite(value):
                return None
            return Decimal(str(value))
        except OverflowError:
            return math.inf if value > 0 else -math.inf  # type: ignore[operator]
        except (InvalidOperation, ValueError):
            return None
    return None


def _exact_abs(value: _ExactNumber) -> _ExactNumber:
    """Exact magnitude: ``Decimal.copy_abs()`` avoids context precision rounding."""
    if isinstance(value, Decimal):
        return value.copy_abs()
    if isinstance(value, Fraction):
        return abs(value)
    return abs(value)


def _exact_cmp(left: _ExactNumber, right: _ExactNumber) -> int:
    """Exact ordering between two values from ``_coerce_exact_amount``."""
    if isinstance(left, float) or isinstance(right, float):
        if left < right:
            return -1
        if left > right:
            return 1
        return 0
    if isinstance(left, Decimal) and isinstance(right, Decimal):
        if left < right:
            return -1
        if left > right:
            return 1
        return 0
    if isinstance(left, Fraction) and isinstance(right, Fraction):
        if left < right:
            return -1
        if left > right:
            return 1
        return 0
    # One Decimal, one Fraction: compare via exact integer ratios when
    # the Decimal exponent is reasonable; huge exponents outrank normal
    # Fractions by sign/direction alone.
    frac: Fraction = left if isinstance(left, Fraction) else right  # type: ignore[assignment]
    dec: Decimal = right if isinstance(left, Fraction) else left  # type: ignore[assignment]
    if dec.is_zero():
        cmp_val = 1 if frac > 0 else (-1 if frac < 0 else 0)
    elif frac == 0:
        cmp_val = -1 if dec > 0 else 1
    elif (frac < 0) != dec.is_signed():
        cmp_val = -1 if frac < 0 else 1
    else:
        adj = dec.adjusted()
        if isinstance(adj, int) and abs(adj) > 100_000:
            # Extremely large or small Decimal vs Fraction: avoid
            # allocating an enormous integer ratio.
            if adj > 100_000:
                cmp_val = -1 if frac > 0 else 1
            else:
                cmp_val = 1 if frac > 0 else -1
        else:
            num, den = dec.as_integer_ratio()
            dec_frac = Fraction(num, den)
            cmp_val = 1 if frac > dec_frac else (-1 if frac < dec_frac else 0)
    return cmp_val if isinstance(left, Fraction) else -cmp_val


def _coerce_amount(value: Any) -> float | None:
    """Numeric amount as float, or None if not a finite number.

    Accepts int/float/Decimal/Fraction/any numbers.Real and numeric
    strings — a Decimal("99999") amount must not bypass a threshold
    just because it is not an int/float (#61). Bool is not an amount.
    Non-finite values (NaN/inf, incl. Decimal/str forms) return None;
    a finite magnitude too large for float (``10**400``, ``"1e400"``)
    returns signed inf so ceilings/thresholds still bind it instead
    of crashing on OverflowError (#70).
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = Decimal(value.strip())
        except InvalidOperation:
            return None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
    elif isinstance(value, numbers.Real):
        try:
            if not math.isfinite(value):
                return None
        except OverflowError:
            pass  # finite, just too large for float: binds as inf below
    else:
        return None
    try:
        return float(value)
    except OverflowError:
        return math.inf if value > 0 else -math.inf


def _is_nonfinite_number(value: Any) -> bool:
    """True for NaN/inf in any numeric type (incl. Decimal/str).

    A huge finite int/Fraction is not non-finite; math.isfinite
    raises OverflowError on it, which must not crash the gate (#70).
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        try:
            value = Decimal(value.strip())
        except InvalidOperation:
            return False
    if isinstance(value, Decimal):
        return not value.is_finite()
    if not isinstance(value, numbers.Real):
        return False
    try:
        return not math.isfinite(value)
    except OverflowError:
        return False


def _is_numeric_looking(value: Any) -> bool:
    """True when a value reads as a number (incl. non-finite forms).

    Numeric strings count (``"500"``, ``"NaN"``): string-encoded
    amounts must not slip past a ceiling by encoding. Bool, None,
    containers and ordinary text (``"card"``, ``"tomorrow"``) do
    not — that distinction is what lets a text field whose name
    merely contains a weaker money word (``refund_to="card"``)
    stop reading as an unverifiable amount (#84 item 3). A
    digit-bearing string that does not parse (``"1,000,000"``) is
    not numeric-looking either, and neither is a spelled-out
    amount (``"ten lakh"``); ``_may_be_formatted_amount`` covers
    both cases (#86, #88 item 86b).
    """
    return _coerce_amount(value) is not None or _is_nonfinite_number(
        value
    )


def _fold_number_word_text(text: str) -> str:
    """NFKC + lowercase + strip marks/format chars, for matching.

    Fullwidth letters fold to ASCII; Devanagari vowel signs /
    virama (combining marks) are dropped so ``लाख`` and ``करोड़``
    tokenise as single words instead of splitting at the mark.
    Invisible format characters (category Cf: zero-width space,
    soft hyphen, ZWNJ/ZWJ, word joiner, bidi controls) are
    dropped from this detection copy only (#90 item 86c), so a
    word split by one (``mil<ZWSP>lion``) rejoins instead of
    tokenising as two harmless halves; the caller's value is
    never modified. The Hindi word sets below are folded the
    same way, so both sides meet in the folded form.
    """
    folded = unicodedata.normalize("NFKC", text).lower()
    return "".join(
        ch for ch in folded
        if not unicodedata.category(ch).startswith("M")
        and unicodedata.category(ch) != "Cf"
    )


def _folded_words(words: Iterable[str]) -> frozenset[str]:
    return frozenset(_fold_number_word_text(w) for w in words)


# Spelled-out amounts (#88 item 86b): ``balance_due="ten lakh"``
# and ``"one million dollars"`` are digit-free, so the #86 digit
# line let them execute under ceilings/step-up that released
# 0.5.0 denied. The trigger is a scale word, not a cardinal:
# a bare cardinal is ordinary text in a who/where/when field
# (``payment_due="one day"``, ``refund_to="two accounts"``) and
# still passes, while a scale word in such a field is money
# shorthand (``"million"``, ``"ten lakh"``, ``"a hundred"``,
# ``"two dozen"``) and stays unverifiable. Ambiguous shorthands
# (``k``, ``grand``, ``lac``) and currency units count only
# after a cardinal/article/quantifier (``"ten k"``,
# ``"ten dollars"``), never alone (``"grand hotel"``,
# ``"dollar account"``). Token equality, not substrings, so
# names like ``"Lakhan"`` / ``"Millie"`` pass; concatenated
# forms (``"tenlakh"``) are matched whole.
_CARDINAL_WORDS = _folded_words({
    "zero", "one", "two", "three", "four", "five", "six",
    "seven", "eight", "nine", "ten", "eleven", "twelve",
    "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
    "eighteen", "nineteen", "twenty", "thirty", "forty",
    "fifty", "sixty", "seventy", "eighty", "ninety",
    # Hindi cardinals (folded): ek, do, teen, ... nabbe.
    "एक", "दो", "तीन", "चार", "पाँच", "छह", "सात", "आठ",
    "नौ", "दस", "ग्यारह", "बारह", "तेरह", "चौदह", "पंद्रह",
    "सोलह", "सत्रह", "अठारह", "उन्नीस", "बीस", "तीस",
    "चालीस", "पचास", "साठ", "सत्तर", "अस्सी", "नब्बे",
})
# Words that can stand where a cardinal stands before a scale /
# unit: articles (``a hundred``), quantifiers (``few lakh``,
# ``half dozen``) and ordinals (``first million``).
_CARDINAL_LIKE_WORDS = _CARDINAL_WORDS | _folded_words({
    "a", "an", "half", "quarter", "few", "several", "couple",
    "first", "second", "third", "fourth", "fifth", "sixth",
    "seventh", "eighth", "ninth", "tenth", "eleventh",
    "twelfth", "thirteenth", "fourteenth", "fifteenth",
    "sixteenth", "seventeenth", "eighteenth", "nineteenth",
    "twentieth", "thirtieth", "fortieth", "fiftieth",
    "sixtieth", "seventieth", "eightieth", "ninetieth",
})
# Scale words that read as an amount on their own in a weaker
# money-word field, singular or plural.
_SCALE_WORDS = _folded_words({
    "hundred", "hundreds", "dozen", "dozens", "thousand",
    "thousands", "lakh", "lakhs", "crore", "crores",
    "million", "millions", "billion", "billions", "trillion",
    "trillions", "quadrillion", "quadrillions", "hazaar",
    "hazar",
    # Hindi scales (folded): sau, hazaar, lakh, crore.
    "सौ", "हज़ार", "हजार", "लाख", "करोड़",
})
# Units that read as an amount only after a cardinal-like word.
# Includes the scale abbreviations and ``quid`` (#90 item 86c):
# ``ten bn`` / ``ten mn`` / ``ten mil`` / ``ten thou`` /
# ``twenty quid`` fail closed, while the bare words (``mil
# account``, ``quid pro quo``) still pass.
_UNIT_WORDS_AFTER_CARDINAL = _folded_words({
    "k", "grand", "lac", "lacs", "mn", "bn", "mil", "thou",
    "quid",
    "dollar", "dollars", "rupee", "rupees", "euro", "euros",
    "pound", "pounds", "yen", "cent", "cents", "paisa",
    "paise", "buck", "bucks", "percent", "percentage",
    "रुपया", "रुपये", "रुपए",
})
# Currency codes read as an amount only beside an actual
# cardinal (#90 item 86c): ``fifty USD`` / ``USD fifty`` fail
# closed, while ``USD account`` / ``a USD account`` pass.
# Codes that are ordinary English words (TRY, COP, PEN, ALL)
# are left out. Symbols work the same way: ``$fifty`` /
# ``fifty $`` fail closed, ``$alice`` passes.
_CURRENCY_CODES = frozenset({
    "usd", "eur", "gbp", "inr", "jpy", "cny", "aud", "cad",
    "chf", "nzd", "hkd", "sgd", "aed", "sar", "qar", "kwd",
    "zar", "brl", "mxn", "krw", "thb", "idr", "myr", "php",
    "vnd", "pkr", "bdt", "lkr", "npr", "mmk", "rs",
})
_CURRENCY_SYMBOLS = "$£€₹¥¢"
# Concatenated spellings with no separator: ``tenlakh``,
# ``fivehundred``, ``tendollars``, ``milliondollars``, and
# cardinal+currency-code either way round (``fiftyusd``,
# ``usdfifty``).
_CONCATENATED_NUMBER_WORDS = frozenset(
    head + tail
    for head in _CARDINAL_WORDS | _SCALE_WORDS
    for tail in _SCALE_WORDS | _UNIT_WORDS_AFTER_CARDINAL
) | frozenset(
    form
    for cardinal in _CARDINAL_WORDS
    if cardinal.isascii()
    for code in _CURRENCY_CODES
    for form in (cardinal + code, code + cardinal)
)


def _may_be_number_word_amount(text: str) -> bool:
    """True when text spells out an amount (#88 item 86b, #90 86c).

    ``"ten lakh"`` / ``"one million dollars"`` / ``"a hundred"``
    / ``"two dozen"`` / ``"ten k"`` / ``"ten dollars"`` /
    ``"ten bn"`` / ``"twenty quid"`` / ``"fifty USD"`` /
    ``"$fifty"``: True. ``"card"`` / ``"alice"`` /
    ``"tomorrow"`` / a bare cardinal (``"one"``, ``"one day"``,
    ``"two accounts"``) / a bare currency code (``"USD
    account"``): False. Invisible format characters are
    stripped before matching, so ``"mil<ZWSP>lion"`` is True.
    """
    folded = _fold_number_word_text(text)
    matches = list(re.finditer(r"[^\W\d_]+", folded))
    tokens = [match.group() for match in matches]
    for i, token in enumerate(tokens):
        if token in _SCALE_WORDS:
            return True
        if token in _CONCATENATED_NUMBER_WORDS:
            return True
        if token in _CURRENCY_CODES and any(
            neighbour in _CARDINAL_WORDS
            for neighbour in (
                tokens[i - 1] if i else "",
                tokens[i + 1] if i + 1 < len(tokens) else "",
            )
        ):
            return True
        if token in _CARDINAL_WORDS:
            # Currency symbol hugging the cardinal, either side
            # (``$fifty``, ``fifty $``); a symbol elsewhere in
            # the text does not count. Scan by index to avoid
            # O(n^2) string slicing on large payloads (item 87).
            left = matches[i].start() - 1
            while left >= 0 and folded[left].isspace():
                left -= 1
            right = matches[i].end()
            length = len(folded)
            while right < length and folded[right].isspace():
                right += 1
            if (
                (left >= 0 and folded[left] in _CURRENCY_SYMBOLS)
                or (right < length and folded[right] in _CURRENCY_SYMBOLS)
            ):
                return True
        if token not in _CARDINAL_LIKE_WORDS:
            continue
        following = tokens[i + 1:i + 3]
        if following and following[0] in _UNIT_WORDS_AFTER_CARDINAL:
            return True
        # ``couple of dozen``: quantifier + of + scale/unit.
        if (
            len(following) == 2
            and following[0] == "of"
            and following[1] in (
                _SCALE_WORDS | _UNIT_WORDS_AFTER_CARDINAL
            )
        ):
            return True
    return False


def _may_be_formatted_amount(value: Any) -> bool:
    """True when a weaker-money-word field may carry an amount (#86).

    #84 item 3 counted such a field (``balance_due`` /
    ``refund_to``) only when the value parsed as a number, so
    ``refund_to="card"`` stopped denying ceilings. That dropped
    formatted money strings whole: ``balance_due="1,000,000"``,
    ``"$10,000,000"`` and ``"10 lakh"`` executed under a ceiling
    of 100 — a regression on main, since released 0.5.0 denied
    them as unverifiable. The line is digits, not parseability:
    text with no numeric character at all (``"card"``,
    ``"alice"``, ``"tomorrow"``) is who/where/when, not money;
    anything bearing a numeric character that does not parse
    (``"1,000,000"``, ``"ACC-123"``) stays unverifiable and
    fails closed. ``str.isnumeric`` rather than ``isdigit`` so
    unicode forms count too (Devanagari/Arabic-Indic/fullwidth
    digits — the plain forms parse via ``Decimal`` anyway —
    superscripts, Roman numerals, CJK numerals). Spelled-out
    amounts are the same hole without digits (#88 item 86b):
    ``"ten lakh"`` / ``"one million dollars"`` fail closed via
    ``_may_be_number_word_amount``, while a bare cardinal
    (``"one day"``) still passes; scale abbreviations
    (``"ten bn"``), currency beside a cardinal (``"fifty
    USD"``, ``"$fifty"``, ``"twenty quid"``) and words split
    by invisible format characters (``"mil<ZWSP>lion"``) fail
    closed too (#90 item 86c). Spelled-out detection is
    best-effort; a tool taking money as text should declare
    ``amount_arguments`` so the field binds regardless of
    wording. Containers are searched
    (cycle-guarded) so ``balance_due=["1,000,000"]`` — or
    ``["ten lakh"]`` — cannot hide the string one level down.
    """
    stack: list[Any] = [value]
    seen: set[int] = set()
    seen_refs: list[Any] = []  # keep containers alive; see scan
    while stack:
        item = stack.pop()
        if _is_numeric_looking(item):
            return True
        if isinstance(item, str):
            if any(ch.isnumeric() for ch in item):
                return True
            if _may_be_number_word_amount(item):
                return True
        elif isinstance(item, (bytes, bytearray, memoryview)):
            text = bytes(item).decode("utf-8", errors="ignore")
            if any(ch.isnumeric() for ch in text):
                return True
            if _may_be_number_word_amount(text):
                return True
            if "\x00" in text and _may_be_number_word_amount(
                text.replace("\x00", "")
            ):
                return True
        elif isinstance(item, (Mapping, list, tuple, set, frozenset, deque)):
            if id(item) in seen:
                continue
            seen.add(id(item))
            seen_refs.append(item)
            if isinstance(item, Mapping):
                stack.extend(item.keys())
                stack.extend(item.values())
            else:
                stack.extend(item)
    return False


def _normalise_auth_methods(
    methods: Iterable[str] | None,
) -> tuple[str, ...] | None:
    """Validate/normalise an auth-method allowlist. None = no restriction.

    Method names compare case-insensitively (``Passkey`` == ``passkey``)
    and are stored sorted for deterministic reasons and traces. An empty
    allowlist would deny every approval, so it is a config error.
    """
    if methods is None:
        return None
    if isinstance(methods, str):
        raise ValueError(
            "allowed_auth_methods must be a collection of method names, "
            "not a single string"
        )
    normalised = set()
    for method in methods:
        if not isinstance(method, str) or not method.strip():
            raise ValueError(
                f"allowed_auth_methods entries must be non-empty strings, "
                f"got {method!r}"
            )
        normalised.add(method.strip().lower())
    if not normalised:
        raise ValueError(
            "allowed_auth_methods must name at least one method; "
            "use None for no restriction"
        )
    return tuple(sorted(normalised))


def _strict_number(
    value: Any,
    field: str,
    *,
    minimum: float | None = None,
    exclusive_minimum: bool = False,
) -> float:
    """Validate a *configured* number at construction, normalised to float.

    Strict policy numbers (rule thresholds, delegation ceilings, gate
    ages/thresholds): int/float/Decimal/Fraction (any numbers.Real)
    are accepted; bool and strings — even numeric strings — are
    rejected, as are non-finite values and finite magnitudes too
    large for float. A ``gt="5000"`` config typo must fail here with
    ``ValueError``, not as a raw ``TypeError`` (``abs(amount) > "5000"``)
    at call time (#70). Runtime *amounts* stay lenient via
    ``_coerce_amount``; configuration does not.
    """
    if isinstance(value, bool) or not isinstance(
        value, (numbers.Real, Decimal)
    ):
        raise ValueError(
            f"{field} must be a number, got {type(value).__name__}"
        )
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{field} must be finite")
    else:
        try:
            finite = math.isfinite(value)
        except OverflowError:
            finite = False  # finite, but unrepresentable as float
        if not finite:
            raise ValueError(f"{field} must be finite")
    if minimum is not None:
        if exclusive_minimum and not value > minimum:  # type: ignore[operator]
            raise ValueError(f"{field} must be > {minimum:g}")
        if not exclusive_minimum and value < minimum:
            raise ValueError(f"{field} must be >= {minimum:g}")
    try:
        return float(value)
    except OverflowError:
        raise ValueError(f"{field} is too large") from None


def _parse_iso_timestamp(value: str, field: str) -> float:
    """ISO-8601 string -> epoch seconds. Naive values are UTC."""
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(
            f"{field} must be a datetime, epoch number, or ISO-8601 "
            f"string; got an unparseable string"
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _validate_timestamp(
    value: Any, field: str, *, require_finite: bool
) -> float | None:
    """Validate/normalise a timestamp to epoch seconds (float).

    Accepts ``datetime`` (naive = UTC), an epoch number
    (int/float/Decimal/Fraction, never bool), or an ISO-8601 string.
    Anything else raises ``ValueError`` at construction instead of
    crashing ``_to_epoch`` at gate time (#70). With
    ``require_finite`` a non-finite/huge epoch also raises; without
    it, a non-finite epoch is stored as-is so the gate can deny it
    with its specific reason code (existing contract for
    ``authenticated_at``).
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        aware = (
            value
            if value.tzinfo is not None
            else value.replace(tzinfo=timezone.utc)
        )
        return aware.timestamp()
    if isinstance(value, str):
        return _parse_iso_timestamp(value, field)
    if isinstance(value, bool) or not isinstance(
        value, (numbers.Real, Decimal)
    ):
        raise ValueError(
            f"{field} must be a datetime, epoch number, or ISO-8601 "
            f"string, got {type(value).__name__}"
        )
    if isinstance(value, Decimal) and not value.is_finite():
        epoch = math.nan if value.is_nan() else (
            math.inf if value > 0 else -math.inf
        )
    else:
        try:
            epoch = float(value)
        except OverflowError:
            epoch = math.inf if value > 0 else -math.inf  # type: ignore[operator]
    if require_finite and not math.isfinite(epoch):
        raise ValueError(
            f"{field} must be a finite timestamp; "
            "use None for no expiry"
        )
    return epoch


def _optional_str(value: Any, field: str) -> str | None:
    """``str | None`` field validation at construction (#70)."""
    if value is not None and not isinstance(value, str):
        raise ValueError(
            f"{field} must be a string or None, "
            f"got {type(value).__name__}"
        )
    return value



# Amount argument names auto-detected for delegation ceilings / step-up.
# Ordering is the whole game (#70 round 8, item 79): metadata
# suffixes veto first (``price_id``), then strong/secondary money
# tokens bind wherever they appear (``amount_per_item``,
# ``total_due``), then weak tokens (``total``/``sum``/``value``/
# ``minor``) bind only in money-shaped positions so benign fields
# (``total_pages``, ``max_value``, ``minor_version``) do not trip
# ceilings. A count-style ending (item/page/record/line) must
# never veto a strong token: round 7 checked endings first and
# 20 of 24 realistic money names (``price_per_item``,
# ``cost_per_page`` ...) silently stopped binding. The
# two-direction table in tests/unit/test_amount_name_table.py
# pins both directions; every heuristic edit must satisfy it.
_AMOUNT_TOKENS = frozenset({
    "amount", "amounts", "subtotal", "subtotals", "price", "prices",
    "cost", "costs", "fee", "fees", "amt",
    "payout", "payouts", "principal", "charge", "charges",
    "cents", "paise", "pence", "withdrawal", "withdrawals",
})
# Money nouns that bind on their own but are not as unambiguous
# as the strong tokens: ``total_due`` / ``outstanding_balance`` /
# ``payment_due`` / ``total_tax`` are amounts; the metadata
# suffix veto below still covers ``due_date``, ``tax_rate``,
# ``balance_type``, ``expense_category``, ``tax_return``.
_SECONDARY_MONEY_TOKENS = frozenset({
    "balance", "balances", "due", "paid", "payable", "receivable",
    "receivables", "owed", "tax", "taxes", "discount", "discounts",
    "revenue", "income", "expense", "expenses", "spend", "spent",
    "refund", "refunds", "refunded", "deposit", "deposits",
    "charged",
})
# A name ENDING in one of these is metadata about money (or a
# document describing it), not money itself: ``price_id`` /
# ``total_count`` / ``amount_type`` / ``amount_currency`` /
# ``minor_version`` / ``expense_category`` / ``tax_return`` must
# not bind a ceiling (and an id string must not read as an
# unverifiable amount). Suffix-only (#70 round 6): a veto token
# anywhere let ``currency_amount``, ``rate_amount`` and
# ``payment_method_amount`` bypass ceilings and step-up entirely.
_NON_AMOUNT_TOKENS = frozenset({
    "id", "ids", "identifier", "type", "kind", "count", "qty",
    "quantity", "rate", "ratio", "percent", "percentage", "code",
    "name", "currency", "status", "flag", "enabled", "format",
    "method", "mode", "date", "time", "version", "versions",
    "category", "categories", "score", "scores", "align",
    "alignment", "square", "squares", "report", "statement",
    "return", "sheet", "form", "document", "receipt", "invoice",
    "reason", "reasons", "note", "notes", "description",
    "comment", "message", "text", "label", "title",
})
# Metadata only as a suffix: ``price_unit`` / ``amount_at``
# describe money, but ``unit_price``, ``price_per_unit`` and
# ``amount_at_risk`` ARE money — a veto token anywhere in the name
# let those bypass step-up/ceilings (#70 blockers).
_NON_AMOUNT_SUFFIX_TOKENS = frozenset({"unit", "units", "at"})
_CURRENCY_TOKENS = frozenset({
    "inr", "usd", "eur", "gbp", "jpy", "aud", "cad", "sgd", "aed",
})
# What may follow a weak token and still read as money:
# ``total_due`` / ``total_tax`` / ``sum_total`` / ``value_paid`` /
# ``total_per_item``. ``total_pages`` / ``total_distance`` /
# ``sum_of_squares`` have no money follower and do not bind.
_MONEY_FOLLOWERS = (
    _AMOUNT_TOKENS | _SECONDARY_MONEY_TOKENS | _CURRENCY_TOKENS
    | {"total", "sum", "value", "minor", "per", "shipping"}
)
# ``pages_total`` / ``records_total`` count things; ``line_total``
# / ``item_total`` / ``order_total`` are invoice money, so line /
# item are deliberately absent here.
_COUNT_TOTAL_PREFIXES = frozenset({
    "page", "pages", "record", "records", "row", "rows",
    "entry", "entries", "result", "results", "element", "elements",
    "node", "nodes", "char", "chars", "character", "characters",
    "word", "words", "version", "versions",
})
# ``max_value`` / ``default_value`` are configuration bounds, but
# only when nothing money-shaped precedes ``value``:
# ``max_transfer_value`` / ``default_payment_value`` ARE money
# (#70 item 79). Any other ``*_value`` (``transfer_value``,
# ``market_value``, ``asset_value``) binds.
_VALUE_CONFIG_PREFIXES = frozenset({
    "max", "min", "default", "initial", "threshold", "limit",
    "current", "previous", "old", "new", "expected", "actual",
    "target",
})


def _strip_format_and_nfkc(name: str) -> str:
    """NFKC-fold and strip invisible Unicode format characters (category Cf)."""
    return "".join(
        ch for ch in unicodedata.normalize("NFKC", name)
        if unicodedata.category(ch) != "Cf"
    )


def _name_tokens(name: str) -> list[str]:
    """snake_case / camelCase / hyphenated name -> lowercase tokens."""
    # Fold fullwidth Latin (e.g. ``ａｍｏｕｎｔ``) and drop invisible
    # format characters (category Cf, e.g. zero-width space) so they
    # cannot split a token (``am<ZWSP>ount``) or hide a name (#94).
    normalised = _strip_format_and_nfkc(name)
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", normalised)
    spaced = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", spaced)
    return [t for t in re.split(r"[^a-z]+", spaced.lower()) if t]


def _weak_token_binds(tokens: list[str]) -> bool:
    """``total`` / ``sum`` / ``value`` / ``minor`` in a money shape.

    Unified OR, not an if/elif chain: ``value_total_due`` and
    ``minor_total`` must bind even though an earlier weak token
    alone would not (#70 item 79).
    """
    for idx, token in enumerate(tokens):
        following = tokens[idx + 1] if idx + 1 < len(tokens) else None
        if token == "total":
            if following is None:
                # grand_total / line_total / invoice_total; not
                # pages_total / records_total (counts).
                if idx == 0 or tokens[idx - 1] not in _COUNT_TOTAL_PREFIXES:
                    return True
            elif following in _MONEY_FOLLOWERS:
                return True
            elif following == "at" and idx + 2 < len(tokens) and (
                tokens[idx + 2] in {
                    "checkout", "payment", "purchase", "sale",
                    "register", "till",
                }
            ):
                # total_at_checkout is the amount due at the till;
                # total_at_noon / total_at_home are not money
                # (#84 item 5).
                return True
        elif token == "sum":
            if following is None:
                # payment_sum / lump_sum; bare ``sum`` and
                # ``check_sum`` are arithmetic/checksum, not money.
                if idx >= 1 and tokens[idx - 1] != "check":
                    return True
            elif following in _MONEY_FOLLOWERS:
                return True
        elif token == "value":
            if following is None:
                if idx == 0:
                    return True  # bare ``value`` can be money
                prefix = tokens[:idx]
                if not all(t in _VALUE_CONFIG_PREFIXES for t in prefix):
                    return True
            elif following in _MONEY_FOLLOWERS:
                return True
        elif token == "minor":
            # minor_units / amount_in_minor_units ARE money;
            # minor_version is vetoed above as metadata.
            if following in ("unit", "units"):
                return True
    return False


def _is_amount_key(name: str) -> bool:
    """Amount-like argument name (#70): strong/secondary money
    tokens anywhere (``amount_per_item``, ``price_per_item``,
    ``total_due``, ``outstanding_balance``), weak tokens in
    money-shaped positions (``grand_total``, ``max_transfer_value``,
    ``transfer_value``), or a currency suffix (``refund_inr``,
    ``payment_usd``). Metadata about money (``price_id``,
    ``total_count``, ``total_pages``, ``max_value``) is not an
    amount."""
    tokens = _name_tokens(name)
    if not tokens:
        return False
    if len(tokens) >= 2 and tokens[-1] in _NON_AMOUNT_TOKENS:
        return False
    if tokens == ["align"] or tokens == ["sum"]:
        return False
    if (
        tokens[-1] in _NON_AMOUNT_SUFFIX_TOKENS
        and "per" not in tokens
        and "minor" not in tokens
    ):
        # price_unit / amount_at describe money; unit_price,
        # price_per_unit, amount_at_risk and
        # amount_in_minor_units ARE money.
        return False
    if any(t in _AMOUNT_TOKENS for t in tokens):
        return True
    if any(t in _SECONDARY_MONEY_TOKENS for t in tokens):
        return True
    if _weak_token_binds(tokens):
        return True
    return len(tokens) >= 2 and tokens[-1] in _CURRENCY_TOKENS


def _is_secondary_only_amount_key(name: str) -> bool:
    """Amount-like only via a weaker money noun (#84 item 3).

    ``refund_to`` / ``paid_by`` / ``deposit_account`` /
    ``payment_due`` bind through a secondary token alone, with no
    strong token, money-shaped weak token or currency suffix.
    Such a name is as often a text field (who/where) as money, so
    auto-detection counts it only when the value may be an amount
    (numeric, digit-bearing text such as ``"1,000,000"``, or a
    spelled-out amount such as ``"ten lakh"`` —
    ``_may_be_formatted_amount``, #86/#88); a strong name
    (``refund_amount="lots"``) still fails closed as unverifiable.
    """
    if not _is_amount_key(name):
        return False
    tokens = _name_tokens(name)
    return (
        any(t in _SECONDARY_MONEY_TOKENS for t in tokens)
        and not any(t in _AMOUNT_TOKENS for t in tokens)
        and not _weak_token_binds(tokens)
        and not (len(tokens) >= 2 and tokens[-1] in _CURRENCY_TOKENS)
    )


def _is_known_benign_numeric_name(tokens: list[str]) -> bool:
    """Whole-name check for non-amount numeric names (#103).

    Unlike token-contains matching (which let ``max_premium`` or
    ``total_premium`` inherit an exemption from ``max`` / ``total``),
    every token in the canonical name must fit an explicit benign shape.
    """
    if len(tokens) == 1:
        return tokens[0] in (
            _NON_AMOUNT_TOKENS
            | _NON_AMOUNT_SUFFIX_TOKENS
            | _COUNT_TOTAL_PREFIXES
            | _VALUE_CONFIG_PREFIXES
            | {"sum", "align", "item", "items", "square", "squares"}
        )
    if tokens[-1] in _NON_AMOUNT_TOKENS:
        return True
    if (
        tokens[-1] in _NON_AMOUNT_SUFFIX_TOKENS
        and "per" not in tokens
        and "minor" not in tokens
    ):
        return True
    count_nouns = _COUNT_TOTAL_PREFIXES | {"item", "items", "square", "squares"}
    if tokens[0] == "total" and all(t in count_nouns for t in tokens[1:]):
        return True
    if tokens[-1] == "total" and all(t in count_nouns for t in tokens[:-1]):
        return True
    if tokens in (["sum", "of", "squares"], ["check", "sum"]):
        return True
    if tokens[-1] == "value" and all(
        t in _VALUE_CONFIG_PREFIXES for t in tokens[:-1]
    ):
        return True
    return False


def _is_unrecognised_numeric_name(name: str) -> bool:
    """True when name detection has no opinion about a name at all.

    The undeclared-amount warning (#81) and strict mode (#84, #103)
    target unknown numeric names like ``xyz``, ``premium``, or
    ``max_premium``. Only exact whole-name matches to known benign
    shapes (e.g. ``price_id``, ``total_pages``, ``max_value``,
    ``quantity``, ``account_id``) are exempt.
    """
    if _is_amount_key(name):
        return False
    tokens = _name_tokens(name)
    if not tokens:
        # Non-empty non-ASCII / symbol-only name (e.g. "रकम", "金额"):
        # detection cannot classify it, so treat as unrecognised (#94).
        return bool(name.strip())
    return not _is_known_benign_numeric_name(tokens)


@dataclass
class _ArgumentScan:
    """One traversal of a call's arguments, shared by every rule /
    ceiling / step-up check in that evaluation (#70 round 3: the
    traversal used to repeat per rule, synchronously in async code).

    ``truncated`` means part of the payload could not be inspected
    (nesting beyond the depth cap, node cap, a model that would not
    dump): an amount could be hiding there, so amount checks fail
    closed instead of silently treating it as absent.
    """

    by_name: dict[str, list[Any]]
    truncated: bool = False


# Depth 100: benign payloads nested past the old 32 cap read as
# truncated and forced approval / denied ceilings (#70 round 6
# item 67). The scan is iterative, so depth is cheap; past the
# cap it still fails closed (truncated), never open.
_MAX_SCAN_DEPTH = 100
_MAX_SCAN_NODES = 1_000_000


def _scan_arguments(arguments: dict[str, Any]) -> _ArgumentScan:
    """Collect named values for every mapping/model field, recursively.

    Nested dicts, pydantic models, dataclasses and NamedTuples
    (``payment=Payment(amount=...)``) must not hide an amount from
    rules/ceilings (#70). Depth-, cycle- and node-guarded; hitting
    a guard sets ``truncated`` rather than failing open.
    """
    by_name: dict[str, list[Any]] = {}
    truncated = False
    seen: set[int] = set()
    # Keep every visited container alive for the scan: temporary
    # model_dump() dicts are freed as soon as they are processed,
    # and CPython then reuses their id() for the next model's dump
    # — a bare id() set read that as "already visited" and hid
    # every amount after the first in a list of models (#70).
    seen_refs: list[Any] = []
    nodes = 0
    stack: list[tuple[Any, int]] = [(arguments, 0)]
    while stack:
        value, depth = stack.pop()
        nodes += 1
        if nodes > _MAX_SCAN_NODES:
            truncated = True
            break
        if type(value) is dict:
            if not value:
                continue
            if depth > _MAX_SCAN_DEPTH:
                truncated = True
                continue
            if id(value) in seen:
                continue
            seen.add(id(value))
            seen_refs.append(value)
            for key, item in value.items():
                if isinstance(key, str):
                    by_name.setdefault(key, []).append(item)
                elif isinstance(key, (bytes, bytearray)):
                    decoded_key = bytes(key).decode("utf-8", errors="ignore")
                    if decoded_key:
                        by_name.setdefault(decoded_key, []).append(item)
                if isinstance(item, (Mapping, list, tuple, set, frozenset, deque)) \
                        or hasattr(item, "model_dump") \
                        or (is_dataclass(item)
                            and not isinstance(item, type)):
                    stack.append((item, depth + 1))
            continue
        named: Iterable[tuple[str, Any]] | None = None
        children: list[Any] = []
        if isinstance(value, Mapping):
            named = []
            for k, v in value.items():
                if isinstance(k, str):
                    named.append((k, v))
                elif isinstance(k, (bytes, bytearray)):
                    decoded_k = bytes(k).decode("utf-8", errors="ignore")
                    if decoded_k:
                        named.append((decoded_k, v))
            children = list(value.values())
        elif hasattr(value, "_fields") and isinstance(value, tuple):
            # NamedTuple: fields are named values, not a bare tuple.
            named = [
                (f, getattr(value, f))
                for f in getattr(value, "_fields")
            ]
            children = [v for _k, v in named]
        elif isinstance(value, (list, tuple, set, frozenset, deque)):
            children = list(value)
        elif is_dataclass(value) and not isinstance(value, type):
            try:
                named = [(f.name, getattr(value, f.name)) for f in fields(value)]
            except Exception:
                truncated = True
                continue
            children = [v for _k, v in named]
        elif hasattr(value, "model_dump"):
            try:
                dumped = value.model_dump()
            except Exception:
                truncated = True
                continue
            children = [dumped]
        else:
            continue
        if not children and not named:
            continue
        if depth > _MAX_SCAN_DEPTH:
            truncated = True
            continue
        if id(value) in seen:
            continue
        seen.add(id(value))
        seen_refs.append(value)
        if named:
            for key, item in named:
                by_name.setdefault(key, []).append(item)
        for child in reversed(children):
            # Scalars cannot hide named values; only containers and
            # model-like objects go on the stack.
            if isinstance(child, (Mapping, list, tuple, set, frozenset, deque)) \
                    or hasattr(child, "model_dump") \
                    or (is_dataclass(child) and not isinstance(child, type)):
                stack.append((child, depth + 1))
    return _ArgumentScan(by_name=by_name, truncated=truncated)


def _find_argument_values(
    arguments: dict[str, Any],
    argument: str,
    scan: _ArgumentScan | None = None,
) -> list[Any]:
    """All values for ``argument``: dotted path (``payment.amount``)
    resolves exactly; a plain name matches at any nesting depth."""
    if "." in argument:
        current: Any = arguments
        for part in argument.split("."):
            if isinstance(current, Mapping) and part in current:
                current = current[part]
            elif isinstance(current, (list, tuple)) and part.isdigit() \
                    and int(part) < len(current):
                current = current[int(part)]
            elif hasattr(current, part):
                current = getattr(current, part)
            else:
                return []
        return [current]
    if scan is None:
        scan = _scan_arguments(arguments)
    return list(scan.by_name.get(argument, ()))


def _normalise_amount_argument_names(
    value: Any, field: str
) -> tuple[str, ...]:
    """One tool's declared amount argument(s) -> tuple of names.

    A single name (``"xyz"``) or an iterable of names
    (``["xyz", "payment.abc"]``). An empty iterable is an explicit
    "this tool has no amount argument" declaration. Anything else —
    bytes, non-string entries, blank names — raises ``ValueError``
    at configuration time instead of silently never binding (#81).
    """
    if isinstance(value, str):
        names: Iterable[Any] = (value,)
    elif isinstance(value, (bytes, bytearray)) or value is None:
        raise ValueError(
            f"{field} must be an argument name or iterable of names, "
            f"got {type(value).__name__}"
        )
    else:
        try:
            names = tuple(value)
        except TypeError:
            raise ValueError(
                f"{field} must be an argument name or iterable of "
                f"names, got {type(value).__name__}"
            ) from None
    normalised: list[str] = []
    for name in names:
        if not isinstance(name, str) or not name.strip():
            raise ValueError(
                f"{field} entries must be non-empty strings, "
                f"got {name!r}"
            )
        if name not in normalised:
            normalised.append(name)
    return tuple(normalised)


def _normalise_amount_arguments(
    value: Any, field: str = "amount_arguments"
) -> dict[str, tuple[str, ...]]:
    """``{tool: name | [names]}`` declaration mapping, validated.

    A bare string / list is not a mapping: ``amount_arguments="xyz"``
    would otherwise iterate characters or guess a tool, so it
    raises ``ValueError`` (#81, same fail-closed shape as the
    bare-string policy collections in #70).
    """
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(
            f"{field} must be a mapping of tool name to amount "
            f"argument name(s), e.g. {{'refund_payment': 'xyz'}}, "
            f"got {type(value).__name__}"
        )
    normalised: dict[str, tuple[str, ...]] = {}
    for tool, names in value.items():
        if not isinstance(tool, str) or not tool.strip():
            raise ValueError(
                f"{field} keys must be non-empty tool names, "
                f"got {tool!r}"
            )
        normalised[tool] = _normalise_amount_argument_names(
            names, f"{field}[{tool!r}]"
        )
    return normalised


def _amount_values(
    arguments: dict[str, Any],
    amount_argument: str | None,
    scan: _ArgumentScan | None = None,
    declared: Iterable[str] = (),
    *,
    unclassified_numeric: UnclassifiedNumericPolicy = "warn",
    classified_names: Iterable[str] = (),
    declared_none: bool = False,
) -> list[tuple[str, Any]]:
    """(name, value) amount candidates for a call.

    Declared amount arguments (#81) bind whatever they are named —
    a money field called ``xyz`` is invisible to name detection.
    Candidate set: an explicitly named argument
    (``Delegation.amount_argument`` / ``auth_method_amount_argument``)
    plus the tool's declared names; with neither explicit name,
    declared names union with every amount-like field at any depth
    (name detection stays as the fallback). An explicit name still
    suppresses auto-detection, as before: the operator pinned the
    field, so a recognised sibling (a fee beside the principal)
    does not bind. Auto-detected bools are not amounts
    (``fee_waived=True`` must not read as an unverifiable fee); an
    explicitly named or declared bool still fails closed.

    A field amount-like only via a weaker money noun
    (``refund_to`` / ``paid_by`` / ``deposit_account``) counts
    only when its value may be an amount (#84 item 3, #86/#88):
    those names are as often text (who/where) as money, and
    ``refund_to="card"`` beside a real amount must not read as an
    unverifiable amount and deny every ceiling — but
    ``balance_due="1,000,000"`` / ``"ten lakh"`` is formatted /
    spelled-out money and must not drop out of the candidate
    set either; it stays unverifiable and fails closed.
    Explicitly named or declared fields are unaffected — the
    operator pinned them.

    Strict mode (``unclassified_numeric="deny"``, #84 item 1):
    a numeric argument name detection cannot classify at all
    (``premium`` beside a recognised ``fee``) is treated as an
    amount candidate too, even beside an explicitly pinned
    field, so ceilings/step-up bind the largest of them instead
    of the recognised sibling alone. Names already classified —
    declared, rule-named (``classified_names``), judged benign
    (``total_pages`` / ``quantity``) — are exempt, and
    ``declared_none`` (``amount_arguments={tool: []}``, the
    operator's assertion the tool moves no money) turns strict
    mode off for that tool. Default ``"warn"`` is unchanged.
    """
    declared_names = tuple(declared)
    named = ([amount_argument] if amount_argument else []) + [
        name for name in declared_names if name != amount_argument
    ]
    values: list[tuple[str, Any]] = [
        (name, v)
        for name in named
        for v in _find_argument_values(arguments, name, scan)
    ]
    if scan is None:
        scan = _scan_arguments(arguments)
    declared_plain = {n for n in declared_names if "." not in n}
    if unclassified_numeric == "deny" and not declared_none:
        exempt = declared_plain | {
            n for n in classified_names if "." not in n
        }
        if amount_argument and "." not in amount_argument:
            exempt.add(amount_argument)
        for k, found in scan.by_name.items():
            canonical_k = _strip_format_and_nfkc(k).strip()
            obfuscated = canonical_k != k
            if not obfuscated and k in exempt:
                continue
            if not obfuscated and not _is_unrecognised_numeric_name(k):
                continue
            for v in found:
                if _is_numeric_looking(v) or _may_be_formatted_amount(v):
                    values.append((k, v))
    if amount_argument:
        return values
    values.extend(
        (k, v)
        for k, found in scan.by_name.items()
        if k not in declared_plain and _is_amount_key(k)
        for v in found
        if not isinstance(v, bool)
        and (
            _may_be_formatted_amount(v)
            or not _is_secondary_only_amount_key(k)
        )
    )
    return values


@dataclass(frozen=True)
class ApprovalRule:
    """Argument-aware approval: require a human when a tool argument
    crosses a threshold, e.g. ApprovalRule("refund_payment", "amount_inr", gt=5000).

    ``allowed_auth_methods`` adds step-up authentication to the rule:
    when the rule matches, the approver must have authenticated with
    one of those methods (e.g. ``{"passkey", "hardware_key"}``), so a
    fresh SMS OTP is not enough for a high-value refund.

    ``gt``/``lt`` are strict configured numbers (int/float/Decimal/
    Fraction, normalised to float; bool/str/non-finite raise
    ``ValueError`` at construction, #70).

    A rule with no predicate (``gt``/``lt``/``equals`` all ``None``)
    matches *every* call to its tool — the shape for "this tool
    always needs approval, with this auth method" via
    ``allowed_auth_methods``. It never silently matches nothing:
    fail closed.
    """

    tool: str
    argument: str
    gt: float | None = None
    lt: float | None = None
    equals: Any = None
    allowed_auth_methods: Iterable[str] | None = None
    _exact_gt: _ExactNumber | None = field(
        default=None, init=False, repr=False, compare=True
    )
    _exact_lt: _ExactNumber | None = field(
        default=None, init=False, repr=False, compare=True
    )

    def __post_init__(self) -> None:
        for field_name in ("tool", "argument"):
            field_value = getattr(self, field_name)
            if not isinstance(field_value, str) or not field_value.strip():
                raise ValueError(
                    f"ApprovalRule {field_name} must be a non-empty string"
                )
        for name in ("gt", "lt"):
            value = getattr(self, name)
            if value is not None:
                normalised = _strict_number(value, f"ApprovalRule.{name}")
                exact = _coerce_exact_amount(value)
                object.__setattr__(self, name, normalised)
                object.__setattr__(self, f"_exact_{name}", exact)
        object.__setattr__(
            self,
            "allowed_auth_methods",
            _normalise_auth_methods(self.allowed_auth_methods),
        )

    def matches(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        _scan: _ArgumentScan | None = None,
    ) -> bool:
        if (
            tool_name != self.tool
            and _strip_format_and_nfkc(tool_name).strip()
            != _strip_format_and_nfkc(self.tool).strip()
        ):
            return False
        if self.gt is None and self.lt is None and self.equals is None:
            # Predicate-less rule: always require approval for this
            # tool (e.g. an allowed_auth_methods-only rule). Matching
            # nothing would silently disable the policy; fail closed.
            return True
        # Plain names match at any nesting depth and dotted paths
        # (``payment.amount``) resolve exactly, so a nested model
        # cannot hide the amount from the rule (#70). Any matching
        # value crossing the threshold triggers approval.
        if _scan is None and "." not in self.argument:
            _scan = _scan_arguments(arguments)
        values = _find_argument_values(arguments, self.argument, _scan)
        if not values:
            # Absent — unless part of the payload could not be
            # inspected (too deep / too large), where the argument
            # could be hiding: require approval, fail closed.
            return bool(_scan is not None and _scan.truncated)
        if self.equals is not None:
            return any(bool(value == self.equals) for value in values) or bool(
                _scan is not None and _scan.truncated
            )
        gt_threshold = (
            self._exact_gt
            if self._exact_gt is not None
            else _coerce_exact_amount(self.gt)
        )
        lt_threshold = (
            self._exact_lt
            if self._exact_lt is not None
            else _coerce_exact_amount(self.lt)
        )
        for value in values:
            if _is_nonfinite_number(value):
                # NaN compares False against every threshold, so without
                # this a NaN amount would slip past the rule entirely.
                # Force the approval gate, which denies non-finite
                # amounts outright.
                return True
            coerced = _coerce_exact_amount(value)
            if coerced is None:
                # Present but unreadable as a number ("99999x", a dict,
                # a list from an untyped/Any/str parameter): it cannot
                # prove it is under the threshold, so require approval
                # instead of waving it past the rule (#63).
                # Present-but-None is the same: a tool may treat None
                # as "no limit". Only an absent argument (handled
                # above) and bool (never an amount, #61) do not match.
                if isinstance(value, bool):
                    continue
                if self.gt is not None or self.lt is not None:
                    return True
                continue
            # Magnitude binds for gt thresholds (#57): a -20000 refund
            # is as consequential as +20000 and must not slip under a
            # gt=5000 approval rule by sign alone. Exact comparison
            # prevents float rounding past 2**53 from bypassing gt (#95).
            if gt_threshold is not None and _exact_cmp(
                _exact_abs(coerced), gt_threshold
            ) > 0:
                return True
            if lt_threshold is not None and _exact_cmp(
                coerced, lt_threshold
            ) < 0:
                return True
        # Visible values are under the threshold, but an
        # uninspectable part of the payload could hold a larger one.
        return bool(_scan is not None and _scan.truncated)

def _to_epoch(value: Any) -> float | None:
    """Normalise a timestamp to epoch seconds. Naive datetimes are UTC.

    Construction validates timestamps, so this only sees odd values
    from a forged/bypassed object; it must still never raw-crash the
    gate (#70). An unparseable value (incl. a non-ISO string) returns
    NaN, which every freshness/expiry finite-check denies — never
    ``None``, which would read as "no expiry / not provided".
    """
    if value is None:
        return None
    try:
        return _validate_timestamp(
            value, "timestamp", require_finite=False
        )
    except (ValueError, OverflowError, OSError):
        return math.nan


def _iso(epoch: float | None) -> str | None:
    if epoch is None or not math.isfinite(epoch):
        return None
    try:
        return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


@dataclass(frozen=True)
class Delegation:
    """The mandate an approver acts under: which tools, up to what
    amount, until when. ``tools=None`` means any tool; entries may use
    ``*`` wildcards. ``max_amount=None`` means no amount ceiling; when
    set, the amount is read from ``amount_argument`` (auto-detected
    from common names like ``amount_inr`` when not given, binding the
    largest amount-like argument present) and a call whose amount
    cannot be verified — including a non-finite amount — is denied,
    fail closed.
    ``expires_at=None`` is a standing delegation.

    All fields are validated at construction (#70): ``max_amount``
    is a strict finite number >= 0 (Decimal/Fraction accepted and
    normalised to float; bool/str rejected), ``expires_at`` is a
    datetime / finite epoch / ISO-8601 string normalised to epoch
    seconds, and ``granted_by``/``amount_argument`` are strings.
    """

    tools: tuple[str, ...] | None = None
    max_amount: float | None = None
    amount_argument: str | None = None
    # Input may be datetime | epoch | ISO string; stored as epoch float.
    expires_at: datetime | float | str | None = None
    granted_by: str | None = None
    _exact_max_amount: _ExactNumber | None = field(
        default=None, init=False, repr=False, compare=True
    )

    def __post_init__(self) -> None:
        if self.tools is not None:
            # Bare string iterates characters and "*" then matches
            # every tool: a config typo that failed open (#70).
            object.__setattr__(
                self, "tools",
                validate_str_collection(self.tools, "Delegation.tools"),
            )
        if self.max_amount is not None:
            normalised = _strict_number(
                self.max_amount, "Delegation.max_amount", minimum=0.0
            )
            exact = _coerce_exact_amount(self.max_amount)
            object.__setattr__(self, "max_amount", normalised)
            object.__setattr__(self, "_exact_max_amount", exact)
        if self.amount_argument is not None and (
            not isinstance(self.amount_argument, str)
            or not self.amount_argument.strip()
        ):
            raise ValueError(
                "Delegation.amount_argument must be a non-empty string or None"
            )
        object.__setattr__(
            self,
            "expires_at",
            _validate_timestamp(
                self.expires_at, "Delegation.expires_at",
                require_finite=True,
            ),
        )
        _optional_str(self.granted_by, "Delegation.granted_by")

    def covers_tool(self, tool_name: str) -> bool:
        if self.tools is None:
            return True
        return any(fnmatch.fnmatchcase(tool_name, pattern) for pattern in self.tools)


@dataclass(frozen=True)
class ApprovalDecision:
    """Identity-bound approval: who approved, how they authenticated,
    how fresh that authentication is, and under what delegation.

    Return this from ``approval_callback`` instead of a plain bool to
    get gate validation (expired delegation, out-of-scope tool, amount
    above ceiling, stale auth) and an audit trace that names the
    approver. Plain bool returns keep working unchanged. Never put
    secrets (tokens, OTPs) in these fields — they land in the trace.

    Fields are validated at construction (#70): ``approved`` must be
    a real bool (a truthy ``"false"`` must never read as a yes),
    identity fields are ``str | None``, ``authenticated_at`` is a
    datetime / epoch / ISO-8601 string normalised to epoch seconds,
    and ``delegation`` is a ``Delegation``.
    """

    approved: bool = True
    approver: str | None = None
    auth_method: str | None = None
    # Input may be datetime | epoch | ISO string; stored as epoch float.
    authenticated_at: datetime | float | str | None = None
    delegation: Delegation | None = None
    reason: str | None = None
    # Set by the gate (not the callback) when an auth-method allowlist
    # applies to this call, so the trace records required vs presented.
    required_auth_methods: tuple[str, ...] | None = None
    # Call-bound approval (#52): explicit one-call over-ceiling exception
    # (never raises BudgetTracker.max_cost_usd) and optional single-use token.
    allow_over_ceiling: bool = False
    approval_token: CallBoundApprovalToken | None = None
    consumed: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.approved, bool):
            raise ValueError(
                "ApprovalDecision.approved must be a bool, "
                f"got {type(self.approved).__name__}"
            )
        if not isinstance(self.allow_over_ceiling, bool):
            raise ValueError(
                "ApprovalDecision.allow_over_ceiling must be a bool, "
                f"got {type(self.allow_over_ceiling).__name__}"
            )
        if self.approval_token is not None and not isinstance(
            self.approval_token, CallBoundApprovalToken
        ):
            raise ValueError(
                "ApprovalDecision.approval_token must be a "
                f"CallBoundApprovalToken or None, got {type(self.approval_token).__name__}"
            )
        if not isinstance(self.consumed, bool):
            raise ValueError(
                "ApprovalDecision.consumed must be a bool, "
                f"got {type(self.consumed).__name__}"
            )
        _optional_str(self.approver, "ApprovalDecision.approver")
        _optional_str(self.auth_method, "ApprovalDecision.auth_method")
        _optional_str(self.reason, "ApprovalDecision.reason")
        object.__setattr__(
            self,
            "authenticated_at",
            _validate_timestamp(
                self.authenticated_at,
                "ApprovalDecision.authenticated_at",
                # Type is strict; a non-finite epoch is left for the
                # gate to deny as STALE_AUTH (existing contract).
                require_finite=False,
            ),
        )
        if self.delegation is not None and not isinstance(
            self.delegation, Delegation
        ):
            raise ValueError(
                "ApprovalDecision.delegation must be a Delegation or "
                f"None, got {type(self.delegation).__name__}"
            )
        object.__setattr__(
            self,
            "required_auth_methods",
            _normalise_auth_methods(self.required_auth_methods),
        )

    def trace_attributes(self) -> dict[str, Any]:
        """Audit-span attributes. Identity and mandate, never secrets."""
        attrs: dict[str, Any] = {}
        if self.approver is not None:
            attrs["approval.approver"] = self.approver
        if self.auth_method is not None:
            attrs["approval.auth_method"] = self.auth_method
        if self.required_auth_methods is not None:
            attrs["approval.required_auth_methods"] = ",".join(
                self.required_auth_methods
            )
        authenticated = _iso(_to_epoch(self.authenticated_at))
        if authenticated is not None:
            attrs["approval.authenticated_at"] = authenticated
        if self.delegation is not None:
            delegation = self.delegation
            if delegation.tools is not None:
                attrs["approval.delegation_tools"] = ",".join(delegation.tools)
            if delegation.max_amount is not None:
                attrs["approval.delegation_max_amount"] = (
                    _coerce_amount(delegation.max_amount) or 0.0
                )
            expires = _iso(_to_epoch(delegation.expires_at))
            if expires is not None:
                attrs["approval.delegation_expires_at"] = expires
            if delegation.granted_by is not None:
                attrs["approval.delegation_granted_by"] = delegation.granted_by
        if self.approval_token is not None:
            attrs.update(self.approval_token.trace_attributes(consumed=self.consumed))
        elif self.allow_over_ceiling:
            attrs["approval.over_ceiling_exception"] = True
        return attrs


class HumanApprovalGate:
    """Flags destructive actions and requests human confirmation.

    Matching is on the action/tool name only, normalised across
    snake_case, camelCase and hyphenated forms. Argument values are
    never pattern-matched (``{"date_format": "ISO"}`` is not destructive);
    use ApprovalRule for argument-aware thresholds.

    Identity-bound approval (#48): when the callback returns an
    ApprovalDecision, the gate validates it before execution — expired
    delegation, out-of-scope tool and amount above the delegation
    ceiling deny. ``max_auth_age_seconds`` additionally denies stale
    authentication (the SIM-swap shape: a perfectly enforced gate
    approving for the wrong person on an old session), and
    ``require_identity=True`` denies approvals that name no approver.
    Both are opt-in; plain bool callbacks are unaffected unless set.

    Auth-method allowlist (#54): ``allowed_auth_methods`` ranks method
    strength, which freshness alone does not — a fresh SMS OTP is not
    a passkey. With ``auth_method_amount_threshold`` the allowlist is
    step-up auth, applying only above that amount (payments style);
    without it, it applies to every approval. A matching
    ``ApprovalRule(allowed_auth_methods=...)`` narrows further; gate
    and rule allowlists intersect. When an allowlist applies, an
    approval presenting no method — including a plain bool callback —
    denies fail-closed.

    Declared amount arguments (#81): name detection is a heuristic,
    so a money parameter with an unrecognised name (``xyz``) is
    invisible to delegation ceilings and step-up thresholds.
    ``amount_arguments={"refund_payment": "xyz"}`` declares the
    field per tool (a name, or several names; ``[]`` declares the
    tool has none); declared fields always bind, name detection
    remains the fallback for everything else. ``Harness`` exposes
    the same mapping plus ``@harness.govern(amount_argument="xyz")``.

    Strict mode (#84 item 1): ``unclassified_numeric="deny"``
    treats a numeric argument name detection cannot classify at
    all as an amount, so a ``premium`` beside a recognised
    ``fee`` binds delegation ceilings / step-up thresholds
    instead of executing under them with only a warning. Default
    ``"warn"`` keeps the #81 warn-once behaviour.
    """

    DEFAULT_SENSITIVE_PATTERNS = [
        r"\brm\s+-[rf]{1,2}\b",
        r"\bdelete\b",
        r"\bdrop\s+(table|database|schema)\b",
        r"\bpush\s+--force\b",
        r"\bformat\s+(disk|drive|volume)\b",
        r"\bshutdown\b",
        r"\b(wire\s+transfer|payout|chargeback)\b",
        r"\b(destroy|purge|wipe|terminate)\b",
    ]

    def __init__(
        self,
        sensitive_patterns: list[str] | None = None,
        rules: list[ApprovalRule] | None = None,
        max_auth_age_seconds: float | None = None,
        require_identity: bool = False,
        allowed_auth_methods: Iterable[str] | None = None,
        auth_method_amount_threshold: float | None = None,
        auth_method_amount_argument: str | None = None,
        amount_arguments: Mapping[str, str | Iterable[str]] | None = None,
        unclassified_numeric: UnclassifiedNumericPolicy = "warn",
        approval_store: CallBoundApprovalStore | None = None,
        payload_resolver: PayloadResolver | None = None,
        policy_version: str | None = None,
        approval_token_ttl_seconds: float | None = None,
        _clock: Callable[[], float] = time.time,
    ) -> None:
        # Strict configured numbers (#70): bool/str/non-finite raise
        # ValueError here instead of a raw TypeError from a later
        # comparison; Decimal/Fraction normalise to float.
        normalised_max_age = (
            None
            if max_auth_age_seconds is None
            else _strict_number(
                max_auth_age_seconds,
                "max_auth_age_seconds",
                minimum=0.0,
                exclusive_minimum=True,
            )
        )
        normalised_threshold: float | None = None
        exact_threshold: _ExactNumber | None = None
        if auth_method_amount_threshold is not None:
            if allowed_auth_methods is None:
                raise ValueError(
                    "auth_method_amount_threshold requires allowed_auth_methods"
                )
            normalised_threshold = _strict_number(
                auth_method_amount_threshold,
                "auth_method_amount_threshold",
                minimum=0.0,
            )
            exact_threshold = _coerce_exact_amount(auth_method_amount_threshold)
        if not isinstance(require_identity, bool):
            raise ValueError(
                "require_identity must be a bool, "
                f"got {type(require_identity).__name__}"
            )
        if auth_method_amount_argument is not None and (
            not isinstance(auth_method_amount_argument, str)
            or not auth_method_amount_argument.strip()
        ):
            raise ValueError(
                "auth_method_amount_argument must be a non-empty "
                "string or None"
            )
        if approval_store is not None and not isinstance(
            approval_store, CallBoundApprovalStore
        ):
            raise ValueError(
                "approval_store must be a CallBoundApprovalStore or None"
            )
        if payload_resolver is not None and not callable(payload_resolver):
            raise ValueError("payload_resolver must be callable or None")
        if policy_version is not None and (
            not isinstance(policy_version, str) or not policy_version.strip()
        ):
            raise ValueError("policy_version must be a non-empty string or None")
        normalised_token_ttl: float | None = (
            None
            if approval_token_ttl_seconds is None
            else _strict_number(
                approval_token_ttl_seconds,
                "approval_token_ttl_seconds",
                minimum=0.0,
                exclusive_minimum=True,
            )
        )
        if not callable(_clock):
            raise ValueError("_clock must be callable")
        if sensitive_patterns is None:
            self.sensitive_patterns = list(self.DEFAULT_SENSITIVE_PATTERNS)
        else:
            # Bare string would iterate characters as regexes (#70).
            # An explicit [] disables the defaults — it must not
            # silently re-enable them.
            self.sensitive_patterns = list(validate_str_collection(
                sensitive_patterns, "sensitive_patterns"
            ))
            for pattern in self.sensitive_patterns:
                try:
                    re.compile(pattern)
                except re.error as err:
                    raise ValueError(
                        f"sensitive_patterns entry {pattern!r} is not a "
                        f"valid regex: {err}"
                    ) from err
        if rules is None:
            self.rules = []
        elif isinstance(rules, ApprovalRule) or isinstance(rules, (str, bytes)):
            raise ValueError(
                "rules must be a collection of ApprovalRule, "
                "not a single rule/string"
            )
        else:
            self.rules = list(rules)
            for rule in self.rules:
                if not isinstance(rule, ApprovalRule):
                    raise ValueError(
                        f"rules entries must be ApprovalRule, got {rule!r}"
                    )
        self.max_auth_age_seconds = normalised_max_age
        self.require_identity = require_identity
        self.allowed_auth_methods = _normalise_auth_methods(allowed_auth_methods)
        self._auth_method_amount_threshold = normalised_threshold
        self._exact_auth_method_amount_threshold = exact_threshold
        self.auth_method_amount_argument = auth_method_amount_argument
        # Declared amount arguments per tool (#81), validated like
        # every other policy collection: a bare string mapping or
        # blank name raises instead of silently never binding.
        self.amount_arguments = _normalise_amount_arguments(amount_arguments)
        self._unclassified_numeric = validate_unclassified_numeric(
            unclassified_numeric
        )
        self.approval_store: CallBoundApprovalStore = (
            approval_store
            if approval_store is not None
            else CallBoundApprovalStore(_clock=_clock)
        )
        self.payload_resolver = payload_resolver
        self.policy_version = policy_version
        self.approval_token_ttl_seconds = normalised_token_ttl
        self._undeclared_amount_warned: set[tuple[str, str]] = set()
        self._clock = _clock

    @property
    def auth_method_amount_threshold(self) -> float | None:
        """Step-up auth amount threshold (single source of truth, item 90)."""
        return self._auth_method_amount_threshold

    @auth_method_amount_threshold.setter
    def auth_method_amount_threshold(self, value: float | None) -> None:
        if value is None:
            self._auth_method_amount_threshold = None
            self._exact_auth_method_amount_threshold = None
            return
        if self.allowed_auth_methods is None:
            raise ValueError(
                "auth_method_amount_threshold requires allowed_auth_methods"
            )
        self._auth_method_amount_threshold = _strict_number(
            value, "auth_method_amount_threshold", minimum=0.0
        )
        self._exact_auth_method_amount_threshold = _coerce_exact_amount(value)

    def build_request(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        untrusted_rationale: str | None = None,
        over_ceiling_exception: bool = False,
        requested_cost_usd: float | None = None,
        committed_cost_usd: float | None = None,
        ceiling_cost_usd: float | None = None,
    ) -> ApprovalRequest:
        """Build a WYSIWYS ``ApprovalRequest`` from the single canonical payload (#52)."""
        canon = canonical_call_payload(
            tool_name,
            arguments,
            resolver=self.payload_resolver,
            policy_version=self.policy_version,
        )
        call_hash = compute_call_hash(
            tool_name, arguments, _canonical_payload=canon
        )
        return ApprovalRequest(
            tool_name,
            arguments,
            canonical_payload=canon,
            call_hash=call_hash,
            policy_version=self.policy_version,
            untrusted_rationale=untrusted_rationale,
            over_ceiling_exception=over_ceiling_exception,
            requested_cost_usd=requested_cost_usd,
            committed_cost_usd=committed_cost_usd,
            ceiling_cost_usd=ceiling_cost_usd,
        )

    @property
    def unclassified_numeric(self) -> UnclassifiedNumericPolicy:
        """Strict-mode policy for unclassified numeric arguments."""
        return self._unclassified_numeric

    @unclassified_numeric.setter
    def unclassified_numeric(
        self, value: UnclassifiedNumericPolicy
    ) -> None:
        # Validated on assignment too: a bogus value must not
        # silently read as "warn" and reopen the bypass (#84).
        self._unclassified_numeric = validate_unclassified_numeric(value)

    def _amount_values_for(
        self,
        tool_name: str | None,
        arguments: dict[str, Any],
        amount_argument: str | None,
        scan: _ArgumentScan | None = None,
    ) -> list[tuple[str, Any]]:
        """Amount candidates with this gate's strict-mode policy."""
        return _amount_values(
            arguments,
            amount_argument,
            scan,
            self.declared_amount_arguments(tool_name),
            unclassified_numeric=self._unclassified_numeric,
            classified_names={
                rule.argument for rule in self.rules
                if rule.tool == tool_name
            },
            declared_none=(
                tool_name is not None
                and tool_name in self.amount_arguments
                and not self.amount_arguments[tool_name]
            ),
        )

    def declared_amount_arguments(
        self, tool_name: str | None
    ) -> tuple[str, ...]:
        """Declared amount argument names for a tool (#81)."""
        if tool_name is None:
            return ()
        return self.amount_arguments.get(tool_name, ())

    def declare_amount_arguments(
        self, tool_name: str, argument: str | Iterable[str]
    ) -> tuple[str, ...]:
        """Declare (merge) a tool's amount argument(s) at runtime.

        Used by ``Harness(amount_arguments=...)`` merging into a
        supplied gate and by ``@harness.govern(amount_argument=...)``
        at registration. Returns the tool's full declaration.
        """
        if not isinstance(tool_name, str) or not tool_name.strip():
            raise ValueError("tool_name must be a non-empty string")
        names = _normalise_amount_argument_names(
            argument, f"amount_argument for tool {tool_name!r}"
        )
        merged = list(self.amount_arguments.get(tool_name, ()))
        for name in names:
            if name not in merged:
                merged.append(name)
        self.amount_arguments[tool_name] = tuple(merged)
        return self.amount_arguments[tool_name]

    def _warn_undeclared_numeric_arguments(
        self, tool_name: str | None, arguments: dict[str, Any]
    ) -> None:
        """Warn once about numeric arguments no amount check can see.

        Only called when an amount-sensitive policy is actually in
        play (a delegation ceiling at validation time; step-up is
        warned at registration by the Harness), and only for tools
        with no declaration at all — declaring the money field, or
        ``[]`` for none, is the operator's assertion and silences
        it. Warning unconditionally would flag every ``quantity`` /
        ``account_id`` in every tool that never moves money.
        """
        if (
            tool_name is None
            or tool_name in self.amount_arguments
            or self._unclassified_numeric == "deny"
        ):
            # Strict mode sees the field (treats it as an amount),
            # so "cannot see it" would be a false warning (#84).
            return
        rule_arguments = {
            rule.argument for rule in self.rules
            if rule.tool == tool_name
        }
        for name, value in arguments.items():
            if (
                not isinstance(name, str)
                or not _is_numeric_looking(value)
                or not _is_unrecognised_numeric_name(name)
                or name in rule_arguments
                or name == self.auth_method_amount_argument
                or (tool_name, name) in self._undeclared_amount_warned
            ):
                continue
            self._undeclared_amount_warned.add((tool_name, name))
            warnings.warn(
                f"tool {tool_name!r} argument {name!r} is numeric "
                f"but neither declared as an amount argument nor "
                f"recognised by name detection; delegation ceilings "
                f"and step-up thresholds cannot see it — declare it "
                f"with amount_arguments={{{tool_name!r}: {name!r}}} "
                f"if it is money, or amount_arguments="
                f"{{{tool_name!r}: []}} if the tool moves no money",
                UserWarning, stacklevel=3,
            )

    @staticmethod
    def _normalise(name: str) -> str:
        spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
        return spaced.replace("_", " ").replace("-", " ")

    def requires_approval(
        self,
        command_or_action: str,
        arguments: dict[str, Any] | None = None,
    ) -> bool:
        """True if the action name is sensitive, an ApprovalRule matches,
        or the step-up auth threshold is crossed.

        ``command_or_action`` is the tool/action name, verbatim:
        CrewAI/LangChain tool names contain spaces ("Refund
        Payment"), and matching only the first token meant rules
        for such tools never fired and "Records Delete" was not
        flagged sensitive (#70 blockers).
        """
        name = command_or_action.strip()
        normalised = self._normalise(name)
        # Shell-style tools: the command argument IS the action.
        if arguments and isinstance(arguments.get("command"), str):
            normalised += " " + arguments["command"]
        for pattern in self.sensitive_patterns:
            if re.search(pattern, normalised, flags=re.IGNORECASE):
                return True
        if arguments is not None:
            # One traversal shared by every rule + step-up (#70 r3).
            scan = _scan_arguments(arguments)
            if any(
                rule.matches(command_or_action, arguments, scan)
                for rule in self.rules
            ):
                return True
            if self._strict_unclassified_rule_triggered(
                name, arguments, scan
            ):
                return True
            return self._step_up_triggered(arguments, scan, name)
        return False

    def _strict_unclassified_rule_triggered(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        scan: _ArgumentScan,
    ) -> bool:
        """Strict mode beside an amount ApprovalRule (#84 item 1).

        A rule pins one field (``fee gt=100``); an unclassified
        numeric sibling (``premium=10_000_000``) is treated as an
        amount against the same threshold, so it cannot execute
        under the rule the recognised field alone would pass.
        Below-threshold unclassified numerics do not trigger —
        strict mode binds them as amounts, it does not ban them.
        """
        if self._unclassified_numeric != "deny":
            return False
        canon_tool = _strip_format_and_nfkc(tool_name).strip()
        thresholds = [
            rule for rule in self.rules
            if (
                rule.tool == tool_name
                or _strip_format_and_nfkc(rule.tool).strip() == canon_tool
            )
            and (rule.gt is not None or rule.lt is not None)
        ]
        if not thresholds:
            return False
        if (
            tool_name in self.amount_arguments
            and not self.amount_arguments[tool_name]
        ):
            return False  # declared: tool moves no money
        exempt = {
            n for n in self.declared_amount_arguments(tool_name)
            if "." not in n
        } | {
            rule.argument for rule in self.rules
            if (
                rule.tool == tool_name
                or _strip_format_and_nfkc(rule.tool).strip() == canon_tool
            )
            and "." not in rule.argument
        }
        if self.auth_method_amount_argument:
            exempt.add(self.auth_method_amount_argument)
        for name, found in scan.by_name.items():
            canonical_name = _strip_format_and_nfkc(name).strip()
            obfuscated = canonical_name != name
            if not obfuscated and name in exempt:
                continue
            if (
                not obfuscated
                and not _is_unrecognised_numeric_name(name)
                and not _is_amount_key(name)
            ):
                continue
            for value in found:
                if not _is_numeric_looking(value):
                    if _may_be_formatted_amount(value):
                        return True
                    continue
                if _is_nonfinite_number(value):
                    return True
                coerced = _coerce_exact_amount(value)
                if coerced is None:
                    continue
                for rule in thresholds:
                    gt_threshold = (
                        rule._exact_gt
                        if rule._exact_gt is not None
                        else _coerce_exact_amount(rule.gt)
                    )
                    lt_threshold = (
                        rule._exact_lt
                        if rule._exact_lt is not None
                        else _coerce_exact_amount(rule.lt)
                    )
                    if gt_threshold is not None and _exact_cmp(
                        _exact_abs(coerced), gt_threshold
                    ) > 0:
                        return True
                    if lt_threshold is not None and _exact_cmp(
                        coerced, lt_threshold
                    ) < 0:
                        return True
        return False

    def _step_up_triggered(
        self, arguments: dict[str, Any],
        scan: _ArgumentScan | None = None,
        tool_name: str | None = None,
    ) -> bool:
        """True when the auth-method amount threshold demands approval.

        The threshold is a trigger, not just a validator: a gate
        configured with only ``allowed_auth_methods`` +
        ``auth_method_amount_threshold`` (no ApprovalRule, tool name
        not sensitive) must still stop a high-value call, or "above
        10,000 only strong methods approve" approves nothing at all.
        Magnitude binds, so a negative amount cannot slip under.
        An amount-like argument that is present but unverifiable
        (non-finite, unparseable) cannot prove it is below the
        threshold, so it triggers too; no amount argument at all
        does not — a balance check is not a high-value call.
        """
        if (
            self.allowed_auth_methods is None
            or self.auth_method_amount_threshold is None
        ):
            return False
        if scan is None:
            scan = _scan_arguments(arguments)
        amount = self._call_amount(
            self.auth_method_amount_argument, arguments, scan, tool_name
        )
        if amount is not None:
            threshold = (
                self._exact_auth_method_amount_threshold
                if self._exact_auth_method_amount_threshold is not None
                else _coerce_exact_amount(self.auth_method_amount_threshold)
            )
            assert threshold is not None
            return _exact_cmp(_exact_abs(amount), threshold) > 0
        # Unverifiable amount, or an uninspectable payload that could
        # hide one: trigger, fail closed.
        return scan.truncated or any(
            value is not None
            for _name, value in self._amount_values_for(
                tool_name, arguments,
                self.auth_method_amount_argument, scan,
            )
        )

    def request_approval(
        self,
        action_description: str,
        approval_callback: Callable[[ApprovalRequest], bool | ApprovalDecision],
        tool_name: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> ApprovalDecision:
        """Request confirmation via approval_callback and validate it.

        The callback may return a plain bool (unchanged behaviour) or
        an ApprovalDecision carrying approver identity, auth freshness
        and delegation. Every denial raises ApprovalRejectedError
        before execution, with the reason and the decision attached
        for the audit trace.
        """
        request = (
            action_description
            if isinstance(action_description, ApprovalRequest)
            else self.build_request(
                tool_name or action_description.strip(), arguments or {}
            )
        )
        try:
            raw = approval_callback(request)
        except (CancelledError, KeyboardInterrupt, SystemExit):
            raise
        except Exception as err:
            # A crashing approver is not an approval: deny
            # fail-closed with a typed reason instead of leaking a
            # raw exception adapters may not map to a denial (#70).
            # Only the exception type is named — its message may
            # carry argument values/secrets into persisted traces.
            raise ApprovalRejectedError(
                "Operation rejected: approval_callback raised "
                f"{type(err).__name__}; denying fail-closed",
                reason_code=DenialReason.INVALID_APPROVAL,
                tool=tool_name,
                arguments=arguments,
            ) from err
        if inspect.isawaitable(raw):
            # Async callback wired into the sync gate: close the
            # coroutine (no "never awaited" warning) and deny with
            # the actual fix named, not a generic type error.
            close = getattr(raw, "close", None)
            if callable(close):
                close()
            raise ApprovalRejectedError(
                "Operation rejected: approval_callback returned an "
                "awaitable; request_approval is synchronous — pass a "
                "sync callback returning bool/ApprovalDecision; "
                "denying fail-closed",
                reason_code=DenialReason.INVALID_APPROVAL,
                tool=tool_name,
                arguments=arguments,
            )
        if isinstance(raw, bool):
            decision = ApprovalDecision(approved=raw)
        elif isinstance(raw, ApprovalDecision):
            decision = raw
        else:
            raise ApprovalRejectedError(
                "approval_callback must return bool or ApprovalDecision, "
                f"got {type(raw).__name__}; denying fail-closed",
                reason_code=DenialReason.INVALID_APPROVAL,
                tool=tool_name,
                arguments=arguments,
            )
        # Stamp what this call required so ALLOW and DENY traces both
        # record required vs presented method. The gate owns this
        # field; a callback-supplied value is overwritten/cleared.
        scan = _scan_arguments(arguments or {})
        required = self._required_auth_methods(tool_name, arguments or {}, scan)
        if required is not None or decision.required_auth_methods is not None:
            decision = replace(decision, required_auth_methods=required)
        if decision.approved is not True:
            # Only a literal True approves: a truthy non-bool such as
            # "false" must never read as a yes.
            # Never embed the request rendering: it contains raw
            # argument values and reasons land in persisted traces
            # (#59). Tool name + redacted callback reason only.
            detail = (
                f": {redact_argument_values(decision.reason, arguments)}"
                if decision.reason else ""
            )
            context = (
                " (over-ceiling budget exception)"
                if request.over_ceiling_exception
                else ""
            )
            raise ApprovalRejectedError(
                f"Operation rejected by human operator{context}: "
                f"'{tool_name or request.tool}'{detail}",
                decision=decision,
                reason_code=DenialReason.APPROVAL_REJECTED,
                tool=tool_name,
                arguments=arguments,
            )
        self._validate_decision(decision, tool_name, arguments or {}, scan)
        effective_tool = tool_name or request.tool
        effective_args = arguments if arguments is not None else request.arguments
        if decision.approval_token is not None:
            if self.approval_store is None:
                raise ApprovalRejectedError(
                    "Approval token supplied but gate has no approval_store "
                    "configured to verify single-use consumption; denying fail-closed",
                    decision=decision,
                    reason_code=DenialReason.INVALID_APPROVAL,
                    tool=tool_name,
                    arguments=arguments,
                )
            consumed_token = self.approval_store.consume(
                decision.approval_token,
                tool_name=effective_tool,
                arguments=effective_args,
                resolver=self.payload_resolver,
                current_policy_version=self.policy_version,
            )
            decision = replace(decision, approval_token=consumed_token, consumed=True)
        elif self.approval_store is not None:
            # Bind the token to the exact hash the human reviewed
            # (request.call_hash), never re-resolving the destination
            # before issuing — otherwise a payee swap during review
            # would match both issue() and consume() (item 88).
            pre_review_hash = (
                request.call_hash
                if request.call_hash is not None
                else compute_call_hash(
                    request.tool,
                    request.arguments,
                    resolver=self.payload_resolver,
                    policy_version=request.policy_version,
                )
            )
            pre_review_policy = (
                request.policy_version
                if request.call_hash is not None
                else self.policy_version
            )
            issued = self.approval_store.issue(
                effective_tool,
                effective_args,
                approver=decision.approver,
                auth_method=decision.auth_method,
                ttl_seconds=self.approval_token_ttl_seconds,
                resolver=self.payload_resolver,
                policy_version=pre_review_policy,
                over_ceiling_exception=decision.allow_over_ceiling,
                call_hash=pre_review_hash,
            )
            consumed_token = self.approval_store.consume(
                issued,
                tool_name=effective_tool,
                arguments=effective_args,
                resolver=self.payload_resolver,
                current_policy_version=self.policy_version,
            )
            decision = replace(decision, approval_token=consumed_token, consumed=True)
        return decision

    async def _request_approval_async(
        self,
        action_description: str,
        approval_callback: Callable[..., Any],
        tool_name: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> ApprovalDecision:
        """Async-callback variant used by ToolRunner (internal).

        Awaits the callback, then runs the identical validation as
        the sync path. Cancellation propagates; other callback
        failures deny fail-closed.
        """
        request = (
            action_description
            if isinstance(action_description, ApprovalRequest)
            else self.build_request(
                tool_name or action_description.strip(), arguments or {}
            )
        )
        try:
            raw = await approval_callback(request)
        except (CancelledError, KeyboardInterrupt, SystemExit):
            raise
        except Exception as err:
            raise ApprovalRejectedError(
                "Operation rejected: approval_callback raised "
                f"{type(err).__name__}; denying fail-closed",
                reason_code=DenialReason.INVALID_APPROVAL,
                tool=tool_name,
                arguments=arguments,
            ) from err
        return self.request_approval(
            request, lambda _r: raw,
            tool_name=tool_name, arguments=arguments,
        )

    def _required_auth_methods(
        self,
        tool_name: str | None,
        arguments: dict[str, Any],
        scan: _ArgumentScan | None = None,
    ) -> tuple[str, ...] | None:
        """Auth methods this call demands, or None if unrestricted.

        Gate allowlist (step-up above the amount threshold when set;
        an amount that cannot be verified cannot prove it is below
        the threshold, so the allowlist applies — fail closed) and
        matching-rule allowlists intersect: every applicable policy
        must be satisfied.
        """
        required: set[str] | None = None

        def narrow(methods: tuple[str, ...]) -> None:
            nonlocal required
            required = set(methods) if required is None else required & set(methods)

        if self.allowed_auth_methods is not None:
            if self.auth_method_amount_threshold is None:
                narrow(self.allowed_auth_methods)
            else:
                amount = self._call_amount(
                    self.auth_method_amount_argument, arguments, scan,
                    tool_name,
                )
                threshold = (
                    self._exact_auth_method_amount_threshold
                    if self._exact_auth_method_amount_threshold is not None
                    else _coerce_exact_amount(
                        self.auth_method_amount_threshold
                    )
                )
                assert threshold is not None
                if (
                    amount is None
                    or _exact_cmp(_exact_abs(amount), threshold) > 0
                ):
                    narrow(self.allowed_auth_methods)
        if tool_name is not None:
            for rule in self.rules:
                if rule.allowed_auth_methods is not None and rule.matches(
                    tool_name, arguments, scan
                ):
                    narrow(rule.allowed_auth_methods)  # type: ignore[arg-type]
        if required is None:
            return None
        return tuple(sorted(required))

    def _validate_decision(
        self,
        decision: ApprovalDecision,
        tool_name: str | None,
        arguments: dict[str, Any],
        scan: _ArgumentScan | None = None,
    ) -> None:
        """Identity, freshness and delegation checks. Deny = raise."""
        now = self._clock()

        def deny(
            reason: str,
            reason_code: DenialReason = DenialReason.APPROVAL_REJECTED,
        ) -> None:
            raise ApprovalRejectedError(
                f"Approval denied before execution: {reason}",
                decision=decision,
                reason_code=reason_code,
                tool=tool_name,
                arguments=arguments,
            )

        approver = decision.approver if isinstance(decision.approver, str) else ""
        if self.require_identity and not approver.strip():
            deny("gate requires an identified approver, decision names none", DenialReason.IDENTITY_REQUIRED)

        # A non-finite amount compares False against every ceiling and
        # threshold, so it can never be verified — deny it outright,
        # delegation or not.
        for name, value in self._amount_values_for(
            tool_name, arguments, None, scan
        ):
            if self._is_nonfinite_amount(value):
                deny(
                    f"amount argument '{name}' is not a finite number; "
                    "denying fail-closed"
                , DenialReason.INVALID_AMOUNT)

        if self.max_auth_age_seconds is not None:
            authenticated_at = _to_epoch(decision.authenticated_at)
            if authenticated_at is not None and not math.isfinite(authenticated_at):
                deny("authenticated_at is not a finite timestamp; refusing to trust it", DenialReason.STALE_AUTH)
            if authenticated_at is None:
                deny(
                    "gate requires auth freshness "
                    f"(max {self.max_auth_age_seconds:.0f}s) but the decision "
                    "carries no authenticated_at"
                , DenialReason.STALE_AUTH)
            age = now - authenticated_at  # type: ignore[operator]
            if age < -60:
                deny("authenticated_at is in the future; refusing to trust it", DenialReason.STALE_AUTH)
            if age > self.max_auth_age_seconds:
                deny(
                    f"stale authentication: approver authenticated {age:.0f}s ago, "
                    f"gate allows {self.max_auth_age_seconds:.0f}s "
                    f"(auth_method={decision.auth_method or 'unknown'}) — "
                    "re-authenticate and approve again"
                , DenialReason.STALE_AUTH)

        required_methods = decision.required_auth_methods
        if required_methods is not None and (
            isinstance(required_methods, (str, bytes))
            or not all(isinstance(m, str) for m in required_methods)
        ):
            # Forged past construction validation: a bare string
            # would substring-match presented methods. Deny.
            deny(
                "required_auth_methods is not a collection of method "
                "names; denying fail-closed",
                DenialReason.INVALID_APPROVAL,
            )
        if required_methods is not None:
            presented = (
                decision.auth_method.strip().lower()
                if isinstance(decision.auth_method, str)
                else ""
            )
            required_text = ", ".join(required_methods) or "(none — conflicting allowlists)"
            if not presented:
                deny(
                    "gate requires auth method in "
                    f"{{{required_text}}} but the approval carries no "
                    "auth_method; denying fail-closed"
                , DenialReason.AUTH_METHOD_NOT_ALLOWED)
            if presented not in required_methods:
                deny(
                    f"auth method '{decision.auth_method}' is not allowed "
                    f"for this call; required: {{{required_text}}} — "
                    "re-authenticate with a stronger method and approve again"
                , DenialReason.AUTH_METHOD_NOT_ALLOWED)

        delegation = decision.delegation
        if delegation is None:
            return
        if not isinstance(delegation, Delegation):
            deny(
                "delegation is not a Delegation; denying fail-closed",
                DenialReason.INVALID_APPROVAL,
            )
        expires_at = _to_epoch(delegation.expires_at)
        if expires_at is not None and not math.isfinite(expires_at):
            deny(
                "delegation expires_at is not a finite timestamp; "
                "use None for a standing delegation"
            , DenialReason.EXPIRED_DELEGATION)
        if expires_at is not None and expires_at <= now:
            deny(
                f"delegation expired at {_iso(expires_at)}; "
                f"approver {decision.approver or 'unknown'} no longer holds this mandate"
            , DenialReason.EXPIRED_DELEGATION)
        if tool_name is not None and not delegation.covers_tool(tool_name):
            deny(
                f"tool '{tool_name}' is outside the delegation scope "
                f"{list(delegation.tools or ())}"
            , DenialReason.DELEGATION_SCOPE)
        if delegation.max_amount is not None:
            _ceiling = _coerce_amount(delegation.max_amount)
            _exact_ceiling = (
                delegation._exact_max_amount
                if delegation._exact_max_amount is not None
                else _coerce_exact_amount(delegation.max_amount)
            )
            if _ceiling is None or not math.isfinite(_ceiling) or _exact_ceiling is None:
                deny("delegation max_amount is not a finite number", DenialReason.DELEGATION_CEILING)
            self._warn_undeclared_numeric_arguments(tool_name, arguments)
            amount = self._call_amount(
                delegation.amount_argument, arguments, scan, tool_name
            )
            if amount is None:
                deny(
                    "delegation caps amount at "
                    f"{delegation.max_amount} but no amount argument could be "
                    "verified for this call; denying fail-closed"
                , DenialReason.DELEGATION_CEILING)
            elif (
                _exact_ceiling is not None
                and _exact_cmp(_exact_abs(amount), _exact_ceiling) > 0
            ):
                # Threshold yes, argument value no (#59). Compare
                # exact magnitude against the exact ceiling (#95).
                deny(
                    "amount exceeds delegation ceiling "
                    f"{_ceiling:g}"
                , DenialReason.DELEGATION_CEILING)

    @staticmethod
    def _is_nonfinite_amount(value: Any) -> bool:
        return _is_nonfinite_number(value)

    def _call_amount(
        self,
        amount_argument: str | None,
        arguments: dict[str, Any],
        scan: _ArgumentScan | None = None,
        tool_name: str | None = None,
    ) -> _ExactNumber | None:
        declared = self.declared_amount_arguments(tool_name)
        if scan is None:
            scan = _scan_arguments(arguments)
        named = ([amount_argument] if amount_argument else []) + list(declared)
        if scan.truncated and not (
            amount_argument and named
            and all("." in name for name in named)
            and self._unclassified_numeric != "deny"
        ):
            # An uninspectable part of the payload could hold a
            # larger amount: unverifiable, fail closed. (Exact
            # dotted paths, with auto-detection suppressed by an
            # explicit name, are verified by construction.)
            return None
        amounts: list[_ExactNumber] = []
        for _name, raw in self._amount_values_for(
            tool_name, arguments, amount_argument, scan
        ):
            amount = _coerce_exact_amount(raw)
            if amount is None:
                return None
            # Minor units compare RAW, auto-detected or named:
            # normalising amount_cents x0.01 silently made a
            # cents-denominated threshold/ceiling 100x laxer and
            # read JPY (no minor unit) amounts 100x small (#70
            # blockers). Set thresholds in the units the tool
            # actually sends; over-triggering on amount=5 beside
            # amount_cents=900 fails closed, under-triggering
            # fails open.
            amounts.append(amount)
        if not amounts:
            return None
        # Auto-detection can match several amount-like arguments (a
        # small ``amount`` fee beside a large ``amount_inr`` principal,
        # or one nested in a payment model, #70). The ceiling must
        # bind the largest of them by magnitude, never whichever name
        # happens to be checked first, and a negative principal must
        # not hide behind a small positive fee.
        best = amounts[0]
        best_abs = _exact_abs(best)
        for candidate in amounts[1:]:
            cand_abs = _exact_abs(candidate)
            if _exact_cmp(cand_abs, best_abs) > 0:
                best, best_abs = candidate, cand_abs
        return best
