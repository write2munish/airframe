"""Human approval gate: identity, delegation, step-up auth."""

from __future__ import annotations

import fnmatch
import math
import numbers
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterable

from airframe.governance.errors import (
    ApprovalRejectedError,
    ApprovalRequest,
    DenialReason,
    redact_argument_values,
    validate_str_collection,
)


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



# Amount argument names auto-detected for delegation ceilings / step-up.
_AMOUNT_ARGUMENTS = (
    "amount", "amount_inr", "amount_usd", "amount_eur", "amount_cents",
    "amount_paise", "total_amount", "total", "value", "price", "cost",
    "cost_usd",
)


def _is_amount_key(name: str) -> bool:
    """Amount-like argument name (#70): known names, or any name with
    an amount/total/price/cost token (``refund_amount``,
    ``amount_cents``, ``grand_total``). Minor-unit names such as
    ``amount_cents`` compare raw — set thresholds in minor units."""
    lowered = name.lower()
    if lowered in _AMOUNT_ARGUMENTS:
        return True
    tokens = re.split(r"[^a-z]+", lowered)
    return any(t in ("amount", "total", "price", "cost") for t in tokens)


def _iter_named_values(
    value: Any, _depth: int = 0, _seen: set[int] | None = None
) -> Iterable[tuple[str, Any]]:
    """Yield (key, value) for every mapping/model field, recursively.

    Nested models and dicts (``payment={"amount": ...}``) must not
    hide an amount from rules/ceilings (#70). Depth- and cycle-guarded.
    """
    if _depth > 8:
        return
    if _seen is None:
        _seen = set()
    if id(value) in _seen:
        return
    if isinstance(value, dict):
        _seen.add(id(value))
        for key, item in value.items():
            if isinstance(key, str):
                yield key, item
            yield from _iter_named_values(item, _depth + 1, _seen)
    elif isinstance(value, (list, tuple, set, frozenset)):
        _seen.add(id(value))
        for item in value:
            yield from _iter_named_values(item, _depth + 1, _seen)
    elif hasattr(value, "model_dump"):
        _seen.add(id(value))
        try:
            dumped = value.model_dump()
        except Exception:
            return
        yield from _iter_named_values(dumped, _depth + 1, _seen)


def _find_argument_values(
    arguments: dict[str, Any], argument: str
) -> list[Any]:
    """All values for ``argument``: dotted path (``payment.amount``)
    resolves exactly; a plain name matches at any nesting depth."""
    if "." in argument:
        current: Any = arguments
        for part in argument.split("."):
            if isinstance(current, dict) and part in current:
                current = current[part]
            elif isinstance(current, (list, tuple)) and part.isdigit() \
                    and int(part) < len(current):
                current = current[int(part)]
            elif hasattr(current, part):
                current = getattr(current, part)
            else:
                return []
        return [current]
    return [v for k, v in _iter_named_values(arguments) if k == argument]


def _amount_values(
    arguments: dict[str, Any], amount_argument: str | None
) -> list[tuple[str, Any]]:
    """(name, value) amount candidates: the named argument (nested
    included), or every amount-like field at any depth."""
    if amount_argument:
        return [
            (amount_argument, v)
            for v in _find_argument_values(arguments, amount_argument)
        ]
    return [
        (k, v) for k, v in _iter_named_values(arguments) if _is_amount_key(k)
    ]


@dataclass(frozen=True)
class ApprovalRule:
    """Argument-aware approval: require a human when a tool argument
    crosses a threshold, e.g. ApprovalRule("refund_payment", "amount_inr", gt=5000).

    ``allowed_auth_methods`` adds step-up authentication to the rule:
    when the rule matches, the approver must have authenticated with
    one of those methods (e.g. ``{"passkey", "hardware_key"}``), so a
    fresh SMS OTP is not enough for a high-value refund.
    """

    tool: str
    argument: str
    gt: float | None = None
    lt: float | None = None
    equals: Any = None
    allowed_auth_methods: Iterable[str] | None = None

    def __post_init__(self) -> None:
        for field_name in ("tool", "argument"):
            field_value = getattr(self, field_name)
            if not isinstance(field_value, str) or not field_value.strip():
                raise ValueError(
                    f"ApprovalRule {field_name} must be a non-empty string"
                )
        for name, value in (("gt", self.gt), ("lt", self.lt)):
            if value is not None and (
                isinstance(value, bool) or _coerce_amount(value) is None
            ):
                raise ValueError(f"ApprovalRule {name} must be finite")
        object.__setattr__(
            self,
            "allowed_auth_methods",
            _normalise_auth_methods(self.allowed_auth_methods),
        )

    def matches(self, tool_name: str, arguments: dict[str, Any]) -> bool:
        if tool_name != self.tool:
            return False
        # Plain names match at any nesting depth and dotted paths
        # (``payment.amount``) resolve exactly, so a nested model
        # cannot hide the amount from the rule (#70). Any matching
        # value crossing the threshold triggers approval.
        values = _find_argument_values(arguments, self.argument)
        if not values:
            return False
        if self.equals is not None:
            return any(bool(value == self.equals) for value in values)
        for value in values:
            if _is_nonfinite_number(value):
                # NaN compares False against every threshold, so without
                # this a NaN amount would slip past the rule entirely.
                # Force the approval gate, which denies non-finite
                # amounts outright.
                return True
            coerced = _coerce_amount(value)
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
            # gt=5000 approval rule by sign alone.
            if self.gt is not None and abs(coerced) > self.gt:
                return True
            if self.lt is not None and coerced < self.lt:
                return True
        return False

def _to_epoch(value: datetime | float | int | None) -> float | None:
    """Normalise a timestamp to epoch seconds. Naive datetimes are UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    try:
        return float(value)
    except OverflowError:
        # Huge finite epoch: inf, so freshness/expiry checks deny it
        # instead of crashing the gate (#70).
        return math.inf if value > 0 else -math.inf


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
    """

    tools: tuple[str, ...] | None = None
    max_amount: float | None = None
    amount_argument: str | None = None
    expires_at: datetime | float | None = None
    granted_by: str | None = None

    def __post_init__(self) -> None:
        if self.tools is not None:
            # Bare string iterates characters and "*" then matches
            # every tool: a config typo that failed open (#70).
            object.__setattr__(
                self, "tools",
                validate_str_collection(self.tools, "Delegation.tools"),
            )
        if self.amount_argument is not None and (
            not isinstance(self.amount_argument, str)
            or not self.amount_argument.strip()
        ):
            raise ValueError(
                "Delegation.amount_argument must be a non-empty string or None"
            )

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
    """

    approved: bool = True
    approver: str | None = None
    auth_method: str | None = None
    authenticated_at: datetime | float | None = None
    delegation: Delegation | None = None
    reason: str | None = None
    # Set by the gate (not the callback) when an auth-method allowlist
    # applies to this call, so the trace records required vs presented.
    required_auth_methods: tuple[str, ...] | None = None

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
        _clock: Callable[[], float] = time.time,
    ) -> None:
        if max_auth_age_seconds is not None and (
            _coerce_amount(max_auth_age_seconds) is None
            or max_auth_age_seconds <= 0
        ):
            raise ValueError("max_auth_age_seconds must be positive or None")
        if auth_method_amount_threshold is not None:
            if allowed_auth_methods is None:
                raise ValueError(
                    "auth_method_amount_threshold requires allowed_auth_methods"
                )
            if (
                _coerce_amount(auth_method_amount_threshold) is None
                or auth_method_amount_threshold < 0
            ):
                raise ValueError(
                    "auth_method_amount_threshold must be finite and >= 0"
                )
        if sensitive_patterns is None:
            self.sensitive_patterns = list(self.DEFAULT_SENSITIVE_PATTERNS)
        else:
            # Bare string would iterate characters as regexes (#70).
            self.sensitive_patterns = list(validate_str_collection(
                sensitive_patterns, "sensitive_patterns"
            )) or list(self.DEFAULT_SENSITIVE_PATTERNS)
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
        self.max_auth_age_seconds = max_auth_age_seconds
        self.require_identity = require_identity
        self.allowed_auth_methods = _normalise_auth_methods(allowed_auth_methods)
        self.auth_method_amount_threshold = auth_method_amount_threshold
        self.auth_method_amount_argument = auth_method_amount_argument
        self._clock = _clock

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

        ``command_or_action`` is the tool/action name. For backwards
        compatibility a full action string is accepted, but only its
        first token (the name) is matched when arguments are given.
        """
        name = command_or_action.split()[0] if arguments is not None else command_or_action
        normalised = self._normalise(name)
        # Shell-style tools: the command argument IS the action.
        if arguments and isinstance(arguments.get("command"), str):
            normalised += " " + arguments["command"]
        for pattern in self.sensitive_patterns:
            if re.search(pattern, normalised, flags=re.IGNORECASE):
                return True
        if arguments is not None:
            if any(rule.matches(name, arguments) for rule in self.rules):
                return True
            return self._step_up_triggered(arguments)
        return False

    def _step_up_triggered(self, arguments: dict[str, Any]) -> bool:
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
        amount = self._call_amount(self.auth_method_amount_argument, arguments)
        if amount is not None:
            return abs(amount) > self.auth_method_amount_threshold
        return any(
            value is not None
            for _name, value in _amount_values(
                arguments, self.auth_method_amount_argument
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
            else ApprovalRequest(
                tool_name or action_description.split()[0], arguments or {}
            )
        )
        raw = approval_callback(request)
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
        required = self._required_auth_methods(tool_name, arguments or {})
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
            raise ApprovalRejectedError(
                "Operation rejected by human operator: "
                f"'{tool_name or request.tool}'{detail}",
                decision=decision,
                reason_code=DenialReason.APPROVAL_REJECTED,
                tool=tool_name,
                arguments=arguments,
            )
        self._validate_decision(decision, tool_name, arguments or {})
        return decision

    def _required_auth_methods(
        self, tool_name: str | None, arguments: dict[str, Any]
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
                    self.auth_method_amount_argument, arguments
                )
                if (
                    amount is None
                    or abs(amount) > self.auth_method_amount_threshold
                ):
                    narrow(self.allowed_auth_methods)
        if tool_name is not None:
            for rule in self.rules:
                if rule.allowed_auth_methods is not None and rule.matches(
                    tool_name, arguments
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
        for name, value in _amount_values(arguments, None):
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
            if _coerce_amount(delegation.max_amount) is None:
                deny("delegation max_amount is not a finite number", DenialReason.DELEGATION_CEILING)
            amount = self._call_amount(delegation.amount_argument, arguments)
            if amount is None:
                deny(
                    "delegation caps amount at "
                    f"{delegation.max_amount} but no amount argument could be "
                    "verified for this call; denying fail-closed"
                , DenialReason.DELEGATION_CEILING)
            elif abs(amount) > delegation.max_amount:
                # Threshold yes, argument value no (#59).
                deny(
                    "amount exceeds delegation ceiling "
                    f"{delegation.max_amount}"
                , DenialReason.DELEGATION_CEILING)

    @staticmethod
    def _is_nonfinite_amount(value: Any) -> bool:
        return _is_nonfinite_number(value)

    @staticmethod
    def _call_amount(
        amount_argument: str | None, arguments: dict[str, Any]
    ) -> float | None:
        amounts: list[float] = []
        for _name, raw in _amount_values(arguments, amount_argument):
            amount = _coerce_amount(raw)
            if amount is None:
                return None
            amounts.append(amount)
        if not amounts:
            return None
        # Auto-detection can match several amount-like arguments (a
        # small ``amount`` fee beside a large ``amount_inr`` principal,
        # or one nested in a payment model, #70). The ceiling must
        # bind the largest of them by magnitude, never whichever name
        # happens to be checked first, and a negative principal must
        # not hide behind a small positive fee.
        return max(amounts, key=abs)
