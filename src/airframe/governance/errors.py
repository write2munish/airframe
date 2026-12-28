"""Governance errors, denial vocabulary, and approval request type."""

from __future__ import annotations

import copy
import json
import re
from dataclasses import fields, is_dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, cast

#: What happens when the audit trace cannot be written (#65).
#: ``fail_closed`` (default): refuse to execute without an audit
#: record. ``best_effort``: log a warning and execute anyway — the
#: call proceeds, the audit record may be missing.
AuditPolicy = Literal["fail_closed", "best_effort"]


def validate_audit_policy(value: Any) -> AuditPolicy:
    """Reject a bogus audit_policy everywhere, including beside
    ``harness=`` where the adapter value would otherwise be
    warned-and-ignored without ever being checked (#70)."""
    if value not in ("fail_closed", "best_effort"):
        raise ValueError(
            "audit_policy must be 'fail_closed' or 'best_effort'"
        )
    return cast(AuditPolicy, value)

if TYPE_CHECKING:
    from airframe.governance.approval import ApprovalDecision


def safe_str(value: Any) -> str:
    """``str(value)`` that cannot crash on a huge int (#70 r3).

    ``str(10**5000)`` raises ValueError (int max digits); agent-
    controlled amounts must never crash rendering paths.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        if value.bit_length() > 4096:
            return f"<int with {value.bit_length()} bits>"
        return str(value)
    try:
        return str(value)
    except Exception:
        return f"<{type(value).__name__}>"


def _json_safe(value: Any, _depth: int = 0, _seen: set[int] | None = None) -> Any:
    """JSON-safe rendering without repr corruption (#70).

    Depth cap is generous (agent JSON nested past 8 used to
    forward as a repr string through the OpenAI adapter); bytes
    decode as UTF-8 text instead of ``"b'ab'"``; Decimal/date/
    UUID/Enum/model values keep their JSON meaning. Cycles and
    absurd depth degrade to a bounded placeholder, never crash.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        return value if value.bit_length() <= 4096 else safe_str(value)
    if isinstance(value, (str, float, bool)) or value is None:
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, Decimal):
        if not value.is_finite():
            return safe_str(value)
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Enum):
        return _json_safe(value.value, _depth + 1, _seen)
    if _depth > 100:
        return "<nested too deep>"
    if isinstance(value, dict):
        seen = _seen if _seen is not None else set()
        if id(value) in seen:
            return "<cycle>"
        seen.add(id(value))
        try:
            return {
                safe_str(k): _json_safe(v, _depth + 1, seen)
                for k, v in value.items()
            }
        finally:
            seen.discard(id(value))
    if isinstance(value, (list, tuple, set, frozenset)):
        seen = _seen if _seen is not None else set()
        if id(value) in seen:
            return "<cycle>"
        seen.add(id(value))
        try:
            return [_json_safe(v, _depth + 1, seen) for v in value]
        finally:
            seen.discard(id(value))
    if hasattr(value, "model_dump"):
        try:
            return _json_safe(value.model_dump(), _depth + 1, _seen)
        except Exception:
            return safe_str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: _json_safe(getattr(value, f.name), _depth + 1, _seen)
            for f in fields(value)
        }
    return safe_str(value)


def safe_json_dumps(value: Any) -> str:
    """JSON rendering that survives huge ints / odd objects."""
    return json.dumps(_json_safe(value), default=safe_str, sort_keys=True)


def _argument_values(value: Any, out: list[Any], seen: set[int]) -> None:
    """Collect argument values, cycle-guarded (#59).

    Iterative (deep payloads must not RecursionError) and visited
    containers are kept alive in ``refs``: a temporary model_dump()
    dict freed mid-walk has its id() reused by the next model,
    which a bare id() set would read as already-collected (#70).
    """
    refs: list[Any] = []
    stack: list[Any] = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if id(item) in seen:
                continue
            seen.add(id(item))
            refs.append(item)
            stack.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset)):
            if id(item) in seen:
                continue
            seen.add(id(item))
            refs.append(item)
            stack.extend(item)
        elif hasattr(item, "model_dump"):
            if id(item) in seen:
                continue
            seen.add(id(item))
            refs.append(item)
            try:
                stack.append(item.model_dump())
            except Exception:
                out.append(item)
        elif isinstance(item, bool) or item is None:
            continue
        else:
            out.append(item)


def _redaction_variants(value: Any) -> list[tuple[str, bool]]:
    """(variant, whole_token_only) forms a value may leak in (#70).

    Exact substring is not enough: reasons render values derived —
    upper/lower-cased, comma-grouped (``12,345``), decimalised
    (``12345.00``), masked to last-4 (``****1111``), or truncated
    to a name prefix (``Alex`` for ``Alexander``). Short values
    (a 3-digit PIN) redact as whole tokens only, so they do not
    mangle unrelated substrings; single characters / tiny numbers
    are too ubiquitous to redact meaningfully and are skipped.
    """
    text = safe_str(value).strip()
    if len(text) < 2:
        return []
    variants: list[tuple[str, bool]] = [(text, len(text) < 4)]
    # Numeric renderings.
    numeric: Decimal | None = None
    if isinstance(value, bool):
        numeric = None
    elif isinstance(value, (int, float, Decimal)):
        # str(10**5000) raises ValueError (digit limit): a huge
        # amount beside a tool error must not crash redaction
        # after execution (#70). Its safe_str placeholder is the
        # only variant; the raw digits cannot appear in a reason
        # rendered through safe_str either.
        if isinstance(value, int) and value.bit_length() > 4096:
            numeric = None
        else:
            try:
                numeric = Decimal(str(value))
            except (InvalidOperation, ValueError):
                numeric = None
    elif isinstance(value, str):
        try:
            numeric = Decimal(text.replace(",", ""))
        except InvalidOperation:
            numeric = None
    if numeric is not None and numeric.is_finite():
        if abs(numeric) < 10 and numeric == int(numeric):
            return []  # 0-9: everywhere in reasons, not identifying
        plain = format(numeric.normalize(), "f") if numeric else "0"
        if len(plain) > 64:
            # Decimal("1e5000"): derived forms are enormous and
            # int() on them hits the digit limit. Exact text only.
            plain = text
        variants.append((plain, len(plain) < 4))
        int_part, _, frac = plain.partition(".")
        grouped = (
            f"{int(int_part):,}"
            if int_part.lstrip("-").isdigit() and len(int_part) <= 64
            else int_part
        )
        if grouped != int_part:
            variants.append((grouped + (f".{frac}" if frac else ""), False))
            variants.append((grouped, False))
        if not frac:
            variants.append((f"{plain}.0", False))
            variants.append((f"{plain}.00", False))
            if grouped != int_part:
                variants.append((f"{grouped}.00", False))
    # Partial leaks of long identifiers / names: last-4, first-4,
    # and name prefixes, as whole tokens.
    compact = re.sub(r"[^A-Za-z0-9]", "", text)
    if len(compact) >= 8:
        variants.append((compact[-4:], True))
        variants.append((compact[:4], True))
        if len(compact) >= 10:
            variants.append((compact[-6:], True))
            # BIN (first 6) and last-8 are identifying partials
            # too; masked-card renderings leak exactly these.
            variants.append((compact[:6], True))
        if len(compact) >= 12:
            variants.append((compact[-8:], True))
    if text.isalpha() and len(text) >= 7:
        variants.append((text[:4], True))
    # De-duplicate, longest first.
    seen: set[str] = set()
    unique: list[tuple[str, bool]] = []
    for variant, token_only in sorted(variants, key=lambda v: -len(v[0])):
        key = variant.lower()
        if variant and key not in seen:
            seen.add(key)
            unique.append((variant, token_only))
    return unique


def redact_argument_values(
    text: str, arguments: dict[str, Any] | None
) -> str:
    """Strip raw argument values out of a reason/error string (#59).

    Reasons land in persisted traces and adapter denial strings, so
    they may carry tool names, reason codes and thresholds — never
    customer ids, amounts or other argument values, including
    derived renderings (case variants, grouped/decimal numbers,
    masked last-4, name prefixes, short PINs as whole tokens).
    Callers still get ``GovernanceDenied.arguments``
    programmatically. Best-effort: a value transformed beyond
    recognition (hashed, paraphrased) cannot be caught here.
    """
    if not text or not arguments:
        return text
    values: list[Any] = []
    _argument_values(arguments, values, set())
    variants: list[tuple[str, bool]] = []
    seen_variants: set[tuple[str, bool]] = set()
    for value in values:
        for pair in _redaction_variants(value):
            key = (pair[0].lower(), pair[1])
            if key not in seen_variants:
                seen_variants.add(key)
                variants.append(pair)
    # Prefilter with C-speed substring search: running a regex
    # per variant over a 200 KB error with 2,000 arguments took
    # 13s on the event loop (#70). Almost no variant is present.
    text_lower = text.lower()
    variants = [v for v in variants if v[0].lower() in text_lower]
    for variant, token_only in sorted(variants, key=lambda v: -len(v[0])):
        if token_only:
            text = re.sub(
                r"(?<![A-Za-z0-9])" + re.escape(variant) + r"(?![A-Za-z0-9])",
                "[redacted]", text, flags=re.IGNORECASE,
            )
        else:
            text = re.sub(
                re.escape(variant), "[redacted]", text,
                flags=re.IGNORECASE,
            )
    # Pydantic renders floats as 9000.0 where the caller passed 9000.
    return re.sub(r"\[redacted\]\.0\b", "[redacted]", text)


def format_validation_error(err: Exception) -> str:
    """Pydantic validation summary without ``input_value=`` (#59).

    ``str(ValidationError)`` embeds the offending input, which can be
    a secret or PII and would otherwise reach reasons and traces.
    Field names, messages and error types are safe to keep.
    """
    errors = getattr(err, "errors", None)
    if callable(errors):
        try:
            parts = []
            for item in errors():
                loc = ".".join(str(p) for p in item.get("loc", ())) or "?"
                parts.append(f"{loc}: {item.get('msg', 'invalid')} "
                             f"[{item.get('type', 'validation')}]")
            if parts:
                return "ValidationError: " + "; ".join(parts)
        except Exception:
            pass
    return f"ValidationError: {type(err).__name__}"


def validate_str_collection(
    value: Any, field: str, *, allow_empty: bool = True
) -> tuple[str, ...]:
    """Normalise a policy name collection, rejecting bare strings (#70).

    ``Delegation(tools="refund_*")`` iterating characters made ``*``
    match every tool — a config typo that failed open. Any sequence
    field of names goes through here: a bare ``str``/``bytes`` raises,
    entries must be non-empty strings, lists/sets become tuples.
    """
    if isinstance(value, (str, bytes)):
        raise ValueError(
            f"{field} must be a collection of names, not a single string; "
            f"did you mean [{value!r}]?"
        )
    try:
        items = tuple(value)
    except TypeError:
        raise ValueError(
            f"{field} must be a collection of names, "
            f"got {type(value).__name__}"
        ) from None
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(
                f"{field} entries must be non-empty strings, got {item!r}"
            )
    if not items and not allow_empty:
        raise ValueError(f"{field} must name at least one entry")
    return items


def _copy_arguments(
    arguments: dict[str, Any] | None,
) -> dict[str, Any]:
    """Deep-copy call arguments so later mutation cannot rewrite a
    denial/request already handed out; fall back to shallow."""
    if not arguments:
        return {}
    try:
        return copy.deepcopy(dict(arguments))
    except Exception:
        return dict(arguments)


class GovernanceError(RuntimeError):
    """Base exception for agent governance and circuit breaker violations."""
    pass


class DenialReason(str, Enum):
    """Machine-readable reason a governed call was denied.

    Every denial path — allowlist, approval, budget, adapters —
    carries one of these so callers never string-match messages.
    """

    DENIED = "denied"  # generic: no specific code supplied
    NOT_ALLOWLISTED = "not_allowlisted"
    APPROVAL_REJECTED = "approval_rejected"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_EXPIRED = "approval_expired"
    APPROVAL_REUSED = "approval_reused"
    APPROVAL_HASH_MISMATCH = "approval_hash_mismatch"
    POLICY_VERSION_MISMATCH = "policy_version_mismatch"
    BUDGET_EXCEEDED = "budget_exceeded"
    STALE_AUTH = "stale_auth"
    EXPIRED_DELEGATION = "expired_delegation"
    DELEGATION_SCOPE = "delegation_scope"
    DELEGATION_CEILING = "delegation_ceiling"
    AUTH_METHOD_NOT_ALLOWED = "auth_method_not_allowed"
    IDENTITY_REQUIRED = "identity_required"
    INVALID_AMOUNT = "invalid_amount"
    INVALID_APPROVAL = "invalid_approval"
    TOOL_NOT_FOUND = "tool_not_found"
    VALIDATION_ERROR = "validation_error"
    EXECUTION_ERROR = "execution_error"
    STALL_DETECTED = "stall_detected"
    AUDIT_WRITE_FAILED = "audit_write_failed"


class _AllowAllTools:
    """Sentinel type for explicitly allowing every registered tool."""

    _instance: "_AllowAllTools | None" = None

    def __new__(cls) -> "_AllowAllTools":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "ALLOW_ALL_TOOLS"


#: Explicit opt-in: every registered tool is allowlisted. The default
#: (``allowed_tools=None``) never silently means this.
ALLOW_ALL_TOOLS = _AllowAllTools()


class ApprovalRequest(str):
    """Structured approval request handed to ``approval_callback``.

    A ``str`` subclass rendering as ``"tool {json arguments}"`` so
    existing callbacks that treat the argument as text keep working,
    while new callbacks read ``.tool`` / ``.arguments`` /
    ``.canonical_payload`` / ``.call_hash`` directly.

    WYSIWYS (#52): when the gate supplies ``canonical_payload`` and
    ``call_hash``, host UIs should render strictly from
    ``canonical_payload`` (single canonicalization path with the token
    hash). Any model-provided explanation lives on the separate
    ``untrusted_rationale`` attribute and is never hashed into the token.
    """

    tool: str
    arguments: dict[str, Any]
    canonical_payload: dict[str, Any] | None
    call_hash: str | None
    policy_version: str | None
    untrusted_rationale: str | None
    over_ceiling_exception: bool
    requested_cost_usd: float | None
    committed_cost_usd: float | None
    ceiling_cost_usd: float | None

    @staticmethod
    def _fmt_usd(value: float) -> str:
        rounded = round(value, 2)
        if abs(value - rounded) < 1e-9:
            return f"${value:.2f}"
        return f"${value:.4f}"

    def __new__(
        cls,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        canonical_payload: dict[str, Any] | None = None,
        call_hash: str | None = None,
        policy_version: str | None = None,
        untrusted_rationale: str | None = None,
        over_ceiling_exception: bool = False,
        requested_cost_usd: float | None = None,
        committed_cost_usd: float | None = None,
        ceiling_cost_usd: float | None = None,
    ) -> "ApprovalRequest":
        args = _copy_arguments(arguments)
        canon = _copy_arguments(canonical_payload) if canonical_payload is not None else None
        display_args = canon.get("arguments", args) if canon is not None else args
        if over_ceiling_exception:
            parts: list[str] = []
            if requested_cost_usd is not None:
                parts.append(f"requested={cls._fmt_usd(requested_cost_usd)}")
            if committed_cost_usd is not None:
                parts.append(f"committed={cls._fmt_usd(committed_cost_usd)}")
            if ceiling_cost_usd is not None:
                parts.append(f"ceiling={cls._fmt_usd(ceiling_cost_usd)}")
            detail = f": {', '.join(parts)}" if parts else ""
            prefix = f"[OVER-CEILING EXCEPTION{detail}] "
        else:
            prefix = ""
        rendered = f"{prefix}{tool} {safe_json_dumps(display_args)}"
        obj = super().__new__(cls, rendered)
        obj.tool = tool
        obj.arguments = args
        obj.canonical_payload = canon
        obj.call_hash = call_hash
        obj.policy_version = policy_version
        obj.untrusted_rationale = untrusted_rationale
        obj.over_ceiling_exception = bool(over_ceiling_exception)
        obj.requested_cost_usd = requested_cost_usd
        obj.committed_cost_usd = committed_cost_usd
        obj.ceiling_cost_usd = ceiling_cost_usd
        return obj

    @property
    def tool_name(self) -> str:
        return self.tool

    # copy/deepcopy/pickle: the str-subclass default reduce calls
    # __new__(cls, <rendered text>) and corrupts the string value
    # (appends " {}"); reconstruct from (tool, arguments) instead.
    def __reduce__(self) -> tuple[Any, ...]:
        return (ApprovalRequest, (self.tool, copy.deepcopy(self.arguments)))

    def __copy__(self) -> "ApprovalRequest":
        return ApprovalRequest(
            self.tool,
            copy.deepcopy(self.arguments),
            canonical_payload=copy.deepcopy(self.canonical_payload),
            call_hash=self.call_hash,
            policy_version=self.policy_version,
            untrusted_rationale=self.untrusted_rationale,
            over_ceiling_exception=self.over_ceiling_exception,
            requested_cost_usd=self.requested_cost_usd,
            committed_cost_usd=self.committed_cost_usd,
            ceiling_cost_usd=self.ceiling_cost_usd,
        )

    def __deepcopy__(self, memo: dict[int, Any]) -> "ApprovalRequest":
        return ApprovalRequest(
            self.tool,
            copy.deepcopy(self.arguments, memo),
            canonical_payload=copy.deepcopy(self.canonical_payload, memo),
            call_hash=self.call_hash,
            policy_version=self.policy_version,
            untrusted_rationale=self.untrusted_rationale,
            over_ceiling_exception=self.over_ceiling_exception,
            requested_cost_usd=self.requested_cost_usd,
            committed_cost_usd=self.committed_cost_usd,
            ceiling_cost_usd=self.ceiling_cost_usd,
        )


class AuditWriteError(GovernanceError):
    """The audit trace write failed.

    ``result`` is the ToolExecutionResult when execution completed
    (success or failure) before the write failed, else None. The
    budget commit for a successful execution stands — a failed audit
    write must not refund spend that actually happened (#61) — and
    this error surfaces instead of the result so the failure is
    never silent.
    """

    def __init__(self, message: str, result: Any = None) -> None:
        super().__init__(message)
        self.result = result


class BudgetExceededError(GovernanceError):
    """Raised when token or dollar budget ceilings are breached."""
    pass


class NoSideEffectError(ValueError):
    """Tool-declared failure before any side effect (#70 round 7).

    A tool that validates its input and rejects it *before*
    charging/writing anything raises this instead of a plain
    ``ValueError``: the budget reservation is refunded instead of
    booking the estimated spend. The distinction cannot be
    inferred safely from the exception type alone — a plain
    ``ValueError`` may equally be raised parsing a response
    *after* a charge (charge-then-timeout), so undeclared
    executed failures still book the estimate (unknown outcome).
    Only raise this when no side effect has happened and none
    will: it is the tool's own attestation, like an idempotency
    guarantee.
    """
    pass


class _ExecutedResultFailure(GovernanceError):
    """Internal: the tool ran and reported failure as a *value*.

    Some frameworks never raise for a tool failure — MCP returns
    ``isError=true`` in the result, the OpenAI Agents SDK returns
    its default error string. An adapter forwarder that returns
    that value normally makes the pipeline record a success: ALLOW
    span, budget reconciled as success, stall streak reset
    (reviewer item 83). The forwarder raises this instead, carrying
    the original result in ``output`` so the adapter can return it
    to the caller unchanged after the pipeline has recorded an
    executed failure (ERROR span, estimate booked — no
    NoSideEffect attestation is possible from an error value —
    breaker counts it). The message must never embed result
    content: it lands in the audit span's reason.
    """

    def __init__(self, message: str, *, output: Any = None) -> None:
        super().__init__(message)
        self.output = output


class StallDetectedError(GovernanceError):
    """Raised when an agent is caught in an infinite loop or repetitive failure pattern.

    ``executed`` records whether the tool that tripped the detector
    had already run (charge-then-timeout) so adapters can render
    EXECUTED instead of a plain refusal inviting a blind retry.
    ``output`` carries the tool's own error-as-value result (MCP
    ``isError``) when the tripping failure reported one, so the
    adapter returns it unchanged instead of a rendered denial.
    """

    def __init__(
        self,
        message: str,
        *,
        executed: bool = False,
        tool_name: str | None = None,
        no_side_effect: bool = False,
        output: Any = None,
    ) -> None:
        super().__init__(message)
        self.executed = executed
        self.tool_name = tool_name
        # The executed failure declared NoSideEffectError: budget
        # refunds and adapters must not warn of a standing effect.
        self.no_side_effect = no_side_effect
        self.output = output


class ApprovalRejectedError(GovernanceError):
    """Raised when a human rejects a flagged high-risk operation.

    ``decision`` carries the identity-bound ApprovalDecision when one
    was returned, so the audit trace can record who was denied and why
    even though the call never executed.
    """

    def __init__(
        self,
        message: str,
        decision: ApprovalDecision | None = None,
        reason_code: DenialReason = DenialReason.APPROVAL_REJECTED,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.decision = decision
        self.reason_code = reason_code
        self.tool = tool
        self.arguments = _copy_arguments(arguments)




class GovernanceDenied(GovernanceError):
    """A governed call was denied (``executed=True``: it ran and failed).

    Structured: ``kind``/``reason_code`` (a :class:`DenialReason`),
    ``reason``, ``trace_id``, ``tool`` and ``arguments`` — never
    string-match the message. ``output`` is the tool's own
    error-as-value result (MCP ``isError=true``) when an executed
    failure reported one; adapters return it unchanged.
    """

    def __init__(
        self,
        message: str,
        reason_code: DenialReason | None = None,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
        *,
        kind: DenialReason | None = None,
        trace_id: str | None = None,
        executed: bool = False,
        no_side_effect: bool = False,
        output: Any = None,
    ) -> None:
        super().__init__(message)
        # One denial type: kind (alias reason_code), reason, trace_id.
        # Generic DENIED when unspecified — defaulting to
        # APPROVAL_REJECTED mislabels every other denial (#61).
        self.kind = kind or reason_code or DenialReason.DENIED
        self.reason_code = self.kind
        self.reason = message
        self.trace_id = trace_id
        self.tool = tool
        self.arguments = _copy_arguments(arguments)
        # True when the tool ran and failed: not a pre-execution
        # denial, whatever the kind says.
        self.executed = executed
        # Tool attested NoSideEffectError: ran, rejected its input,
        # nothing happened — budget refunded, retry is safe.
        self.no_side_effect = no_side_effect
        self.output = output
