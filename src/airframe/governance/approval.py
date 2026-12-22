"""Human approval gate: identity, delegation, step-up auth."""

from __future__ import annotations

import fnmatch
import math
import numbers
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Iterable

from airframe.governance.errors import (
    ApprovalRejectedError,
    ApprovalRequest,
    DenialReason,
    redact_argument_values,
)


def _coerce_amount(value: Any) -> float | None:
    """Numeric amount as float, or None if not a finite number.

    Accepts int/float/Decimal/Fraction/any numbers.Real and numeric
    strings — a Decimal("99999") amount must not bypass a threshold
    just because it is not an int/float (#61). Bool is not an amount.
    Non-finite values (NaN/inf, incl. Decimal) return None; a finite
    magnitude too large for float returns inf so ceilings/thresholds
    still bind it.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
    elif isinstance(value, numbers.Real):
        if not math.isfinite(value):
            return None
    else:
        return None
    try:
        return float(value)
    except OverflowError:
        return math.inf if value > 0 else -math.inf


def _is_nonfinite_number(value: Any) -> bool:
    """True for NaN/inf in any numeric type (incl. Decimal/str)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return False
    if isinstance(value, Decimal):
        return not value.is_finite()
    return isinstance(value, numbers.Real) and not math.isfinite(value)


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
        if tool_name != self.tool or self.argument not in arguments:
            return False
        value = arguments[self.argument]
        if self.equals is not None:
            return bool(value == self.equals)
        if _is_nonfinite_number(value):
            # NaN compares False against every threshold, so without this
            # a NaN amount would slip past the rule entirely. Force the
            # approval gate, which denies non-finite amounts outright.
            return True
        coerced = _coerce_amount(value)
        if coerced is None:
            # Present but unreadable as a number ("99999x", a dict, a
            # list from an untyped/Any/str parameter): it cannot prove
            # it is under the threshold, so require approval instead
            # of waving it past the rule (#63). Present-but-None is
            # the same: a tool may treat None as "no limit". Only an
            # absent argument (handled above) and bool (never an
            # amount, #61) do not match.
            if isinstance(value, bool):
                return False
            return self.gt is not None or self.lt is not None
        value = coerced
        # Magnitude binds for gt thresholds (#57): a -20000 refund is
        # as consequential as +20000 and must not slip under a
        # gt=5000 approval rule by sign alone.
        if self.gt is not None and abs(value) > self.gt:
            return True
        return self.lt is not None and value < self.lt


def _to_epoch(value: datetime | float | int | None) -> float | None:
    """Normalise a timestamp to epoch seconds. Naive datetimes are UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    return float(value)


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
                attrs["approval.delegation_max_amount"] = float(
                    delegation.max_amount
                )
            expires = _iso(_to_epoch(delegation.expires_at))
            if expires is not None:
                attrs["approval.delegation_expires_at"] = expires
            if delegation.granted_by is not None:
                attrs["approval.delegation_granted_by"] = delegation.granted_by
        return attrs


# Amount argument names auto-detected for delegation ceilings.
_AMOUNT_ARGUMENTS = (
    "amount", "amount_inr", "amount_usd", "amount_eur", "total_amount",
    "total", "value", "price", "cost", "cost_usd",
)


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
            not math.isfinite(max_auth_age_seconds) or max_auth_age_seconds <= 0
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
        self.sensitive_patterns = sensitive_patterns or self.DEFAULT_SENSITIVE_PATTERNS
        self.rules = rules or []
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
        names = (
            (self.auth_method_amount_argument,)
            if self.auth_method_amount_argument
            else _AMOUNT_ARGUMENTS
        )
        return any(
            name in arguments and arguments[name] is not None for name in names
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
        for name in _AMOUNT_ARGUMENTS:
            if name in arguments and self._is_nonfinite_amount(arguments[name]):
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
        names = (amount_argument,) if amount_argument else _AMOUNT_ARGUMENTS
        amounts: list[float] = []
        for name in names:
            if name is None or name not in arguments:
                continue
            amount = _coerce_amount(arguments[name])
            if amount is None:
                return None
            amounts.append(amount)
        if not amounts:
            return None
        # Auto-detection can match several amount-like arguments (a
        # small ``amount`` fee beside a large ``amount_inr`` principal).
        # The ceiling must bind the largest of them by magnitude,
        # never whichever name happens to be checked first, and a
        # negative principal must not hide behind a small positive fee.
        return max(amounts, key=abs)
