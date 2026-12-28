"""Shared governance pipeline: one audited path for every adapter.

reserve -> allowlist -> approval -> execute -> reconcile/refund -> trace

This is the front door::

    harness = Harness(
        allowed_tools=["get_balance", "refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]),
        approval_callback=lambda request: False,   # request.tool/.arguments
        budget=BudgetTracker(max_cost_usd=1.00),
        estimated_cost_usd=0.05,
    )

    @harness.govern
    def get_balance(account_id: str) -> dict: ...

Fail-closed defaults: ``allowed_tools`` is required — an explicit
list (``[]`` denies everything) or the ``ALLOW_ALL_TOOLS`` sentinel.
Audit tracing is on by default (``trace=True``, local JSONL under
``.airframe/traces``); pass ``trace=False`` to disable explicitly.
"""

from __future__ import annotations

import asyncio
import contextvars
import difflib
import functools
import inspect
import logging
import math
import threading
import warnings
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Any, Callable, Literal, ParamSpec, TypeVar, cast, get_args, get_origin, overload

from pydantic import BaseModel

from airframe.governance import (
    ApprovalDecision,
    ApprovalRejectedError,
    ApprovalRequest,
    AuditWriteError,
    BudgetExceededError,
    BudgetTracker,
    DenialReason,
    HumanApprovalGate,
    StallDetectedError,
    StallDetector,
    UnclassifiedNumericPolicy,
)
from airframe.governance.approval import (
    _is_unrecognised_numeric_name,
    _normalise_amount_argument_names,
    _normalise_amount_arguments,
    validate_unclassified_numeric,
)
from airframe.governance.errors import (
    AuditPolicy,
    _AllowAllTools,
    format_validation_error,
    redact_argument_values,
    safe_str,
    validate_audit_policy,
    validate_str_collection,
)
from airframe.governance.errors import GovernanceDenied as GovernanceDenied
from airframe.telemetry import AirframeTracer
from airframe.tools import ToolRegistry, ToolRunner
from airframe.tools.registry import is_async_callable

logger = logging.getLogger("airframe")

_P = ParamSpec("_P")
_R = TypeVar("_R")


def denial_text(err: BaseException) -> str:
    """Render a governance failure as an adapter denial string.

    Adapters return this to the agent instead of crashing the
    framework loop — including ``AuditWriteError`` (#65) and
    ``StallDetectedError``. When the tool already executed — it
    succeeded but the audit write failed, or it ran and raised
    (charge-then-timeout) — the text must not read as a plain
    refusal (#70): it says EXECUTED, warns the side effect may
    stand, and tells the agent not to blindly retry (a retry could
    double-execute, e.g. a second refund). Only a call that never
    ran reads DENIED.
    """
    if isinstance(err, GovernanceDenied):
        if err.executed and err.no_side_effect:
            return (
                f"EXECUTED by Airframe governance [{err.kind.value}]: "
                f"the tool '{err.tool}' ran and rejected the call "
                f"before any side effect: {err}. Nothing happened; "
                f"correct the input before retrying."
            )
        if err.executed:
            return (
                f"EXECUTED by Airframe governance [{err.kind.value}]: "
                f"the tool '{err.tool}' already ran and failed: {err}. "
                f"Its side effect may stand — do NOT assume it did "
                f"not happen, and do NOT retry blindly; verify the "
                f"outcome first."
            )
        return (
            f"DENIED by Airframe governance [{err.kind.value}]: "
            f"{safe_str(err)[:1000]}"
        )
    if isinstance(err, StallDetectedError):
        if err.executed and err.no_side_effect:
            return (
                f"EXECUTED by Airframe governance "
                f"[{DenialReason.STALL_DETECTED.value}]: {err} "
                f"The tool reported no side effect; nothing "
                f"happened, but the breaker is open — do not retry "
                f"until it cools down."
            )
        if err.executed:
            return (
                f"EXECUTED by Airframe governance "
                f"[{DenialReason.STALL_DETECTED.value}]: {err} "
                f"The tool already ran; its side effect may stand — "
                f"do NOT retry blindly; verify the outcome first."
            )
        return (
            f"DENIED by Airframe governance "
            f"[{DenialReason.STALL_DETECTED.value}]: {err} "
            f"(the tool did not execute)"
        )
    result = getattr(err, "result", None)
    executed = result is not None and (
        getattr(result, "executed", False)
        or result.success
        or result.reason_code is DenialReason.EXECUTION_ERROR
    )
    if executed and result is not None:
        if result.success:
            outcome = f"result: {safe_str(result.output)!r}"[:600]
        else:
            outcome = f"tool error: {result.error}"[:600]
        return (
            f"EXECUTED by Airframe governance "
            f"[{DenialReason.AUDIT_WRITE_FAILED.value}]: the tool "
            f"'{result.tool_name}' already ran and its side effect "
            f"stands; only the audit record failed to write ({err}). "
            f"Do NOT retry this call — retrying could double-execute "
            f"it. {outcome}"
        )
    return (
        f"DENIED by Airframe governance "
        f"[{DenialReason.AUDIT_WRITE_FAILED.value}]: {err} "
        f"(the tool did not execute)"
    )


def denial_is_error(err: BaseException) -> bool:
    """MCP ``isError`` for a governance failure.

    A tool that executed successfully but whose audit record failed
    is not a tool error: ``isError=True`` invites clients/agents to
    retry and double-execute. It returns ``isError=False`` with the
    EXECUTED text (result included). Denials and executed-but-failed
    calls are errors.
    """
    result = getattr(err, "result", None)
    return not (result is not None and result.success)


def resolve_adapter_trace(
    trace: bool | AirframeTracer | None,
    tracer: AirframeTracer | Literal[False] | None,
) -> bool | AirframeTracer:
    """Canonical ``trace=`` for adapters; ``tracer=`` deprecated (#65)."""
    if tracer is not None:
        warnings.warn(
            "tracer=... is deprecated; use trace=... "
            "(True, False, or an AirframeTracer)",
            DeprecationWarning, stacklevel=3,
        )
        if trace is not None and not (
            trace is tracer
            or (trace is False and tracer is False)
            or (trace is True and tracer is not False)
        ):
            # Agreeing duplicates (trace=False + tracer=False, the
            # same tracer instance, trace=True + a tracer) are not
            # a conflict (#70 round 7 nit).
            raise ValueError(
                "pass only one of trace= and tracer= (deprecated alias)"
            )
        return tracer
    return True if trace is None else trace


def warn_ignored_adapter_kwargs(
    harness: "Harness", **kwargs: Any
) -> None:
    """Warn when adapter kwargs are silently ignored beside harness=.

    ``govern_tools(tools, harness=h, audit_policy="best_effort")``
    used to drop the policy on the floor; the harness owns policy,
    so say so instead of pretending it applied (#70).
    """
    if kwargs.get("audit_policy") is not None:
        validate_audit_policy(kwargs["audit_policy"])
    if kwargs.get("unclassified_numeric") is not None:
        validate_unclassified_numeric(kwargs["unclassified_numeric"])
    ignored = []
    for name, value in kwargs.items():
        if value is None:
            continue
        if name == "estimated_cost_usd" and not value:
            continue
        if name == "audit_policy" and value == harness.audit_policy:
            continue
        ignored.append(name)
    if ignored:
        warnings.warn(
            f"adapter argument(s) {', '.join(sorted(ignored))} ignored "
            "because harness= was supplied; configure them on the "
            "Harness instead",
            UserWarning, stacklevel=3,
        )


@dataclass(frozen=True)
class GovernanceDecision:
    """Dry-run verdict from ``Harness.check`` — nothing executed."""

    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)
    allowed: bool = False
    requires_approval: bool = False
    reason_code: DenialReason | None = None
    reason: str = ""


def run_sync(coro_factory: Callable[[], Any]) -> Any:
    """Run a coroutine from sync code, even inside a running loop.

    Notebooks and FastAPI handlers already have a loop, where
    ``asyncio.run`` crashes; there the coroutine runs on a helper
    thread (context preserved) and its result/exception propagates.
    A synchronous API cannot return a result without blocking its
    caller: calling this (or a sync governed wrapper) from an event
    loop thread blocks that loop for the call's duration — prefer
    the async governed variant / ``await harness.call(...)`` in
    async code. The helper thread is a daemon, so KeyboardInterrupt
    in the caller is not held hostage at process exit.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_factory())
    result: dict[str, Any] = {}
    ctx = contextvars.copy_context()

    def _thread() -> None:
        try:
            result["value"] = asyncio.run(coro_factory())
        except BaseException as err:  # propagate to the calling thread
            result["error"] = err

    thread = threading.Thread(target=lambda: ctx.run(_thread), daemon=True)
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result.get("value")


def _collect_annotation_names(
    annotation: Any,
    prefix: str,
    names: set[str],
    paths: set[str],
    seen: set[int],
) -> bool:
    """Collect nested field names/paths from a parameter annotation.

    Returns True when the structure is unknown (``Any``/``dict``/
    unresolved): a plain-name rule could match inside it, so typo
    warnings must stay silent rather than false-positive.
    """
    if annotation is Any or annotation is object or isinstance(annotation, str):
        return True
    origin = get_origin(annotation)
    if origin is not None:
        unknown = origin is dict
        for arg in get_args(annotation):
            if arg is type(None):
                continue
            unknown = _collect_annotation_names(
                arg, prefix, names, paths, seen
            ) or unknown
        return unknown
    if not isinstance(annotation, type):
        return True
    if annotation in (dict, list, set, tuple):
        return True
    field_types: dict[str, Any] | None = None
    if issubclass(annotation, BaseModel):
        field_types = {
            name: info.annotation
            for name, info in annotation.model_fields.items()
        }
    elif is_dataclass(annotation):
        try:
            hints = __import__("typing").get_type_hints(annotation)
        except Exception:
            hints = {}
        field_types = {
            f.name: hints.get(f.name, f.type) for f in fields(annotation)
        }
    elif hasattr(annotation, "_fields"):
        try:
            hints = __import__("typing").get_type_hints(annotation)
        except Exception:
            hints = {}
        field_types = {f: hints.get(f, Any) for f in annotation._fields}
    elif hasattr(annotation, "__annotations__") and getattr(
        annotation, "__total__", None
    ) is not None:
        field_types = dict(annotation.__annotations__)
    if field_types is None:
        return False  # scalar parameter: structure fully known
    if id(annotation) in seen:
        return False
    seen.add(id(annotation))
    unknown = False
    for field_name, field_ann in field_types.items():
        names.add(field_name)
        path = f"{prefix}.{field_name}" if prefix else field_name
        paths.add(path)
        unknown = _collect_annotation_names(
            field_ann, path, names, paths, seen
        ) or unknown
    return unknown


def model_argument_names(
    model: Any,
) -> tuple[set[str], set[str]] | None:
    """(names, dotted paths) from a pydantic args_schema, or None."""
    if not (isinstance(model, type) and issubclass(model, BaseModel)):
        return None
    names: set[str] = set()
    paths: set[str] = set()
    _collect_annotation_names(model, "", names, paths, set())
    return names, paths


def schema_argument_names(
    schema: Any,
) -> tuple[set[str], set[str]] | None:
    """(names, dotted paths) from a JSON-schema dict, or None."""
    if not isinstance(schema, dict) or not schema.get("properties"):
        return None
    names: set[str] = set()
    paths: set[str] = set()
    defs = schema.get("$defs") or schema.get("definitions") or {}

    def walk(node: Any, prefix: str, depth: int) -> None:
        if not isinstance(node, dict) or depth > 8:
            return
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.rsplit("/", 1)[-1] in defs:
            walk(defs[ref.rsplit("/", 1)[-1]], prefix, depth + 1)
        for key in ("allOf", "anyOf", "oneOf"):
            for sub in node.get(key) or []:
                walk(sub, prefix, depth + 1)
        walk(node.get("items"), prefix, depth + 1)
        for prop, sub in (node.get("properties") or {}).items():
            names.add(prop)
            path = f"{prefix}.{prop}" if prefix else prop
            paths.add(path)
            walk(sub, path, depth + 1)

    walk(schema, "", 0)
    return (names, paths) if names else None


def payload_argument_names(
    arguments: dict[str, Any],
) -> tuple[set[str], set[str]]:
    """(names, dotted paths) observed in an actual call payload."""
    names: set[str] = set()
    paths: set[str] = set()
    stack: list[tuple[Any, str, int]] = [(arguments, "", 0)]
    seen: set[int] = set()
    while stack:
        value, prefix, depth = stack.pop()
        if depth > 8 or id(value) in seen:
            continue
        if isinstance(value, dict):
            seen.add(id(value))
            for key, item in value.items():
                if not isinstance(key, str):
                    continue
                names.add(key)
                path = f"{prefix}.{key}" if prefix else key
                paths.add(path)
                stack.append((item, path, depth + 1))
        elif isinstance(value, (list, tuple)):
            seen.add(id(value))
            for item in value:
                stack.append((item, prefix, depth + 1))
    return names, paths



def _is_near_miss(rule_tool: str, tool_name: str) -> bool:
    """Typo similarity incl. case and transposition (#70).

    ``Pay`` vs ``pay`` and ``pya`` vs ``pay`` both scored 0.67
    case-sensitively and slipped under the 0.8 ratio threshold.
    """
    a, b = rule_tool.lower(), tool_name.lower()
    if a == b:
        return rule_tool != tool_name
    if sorted(a) == sorted(b):
        return True  # transposed letters: pya/pay
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.8


def _is_numeric_annotation(annotation: Any) -> bool:
    """True for int/float/Decimal/Fraction annotations (incl.
    Optional/Annotated/Union and string forms); bool is not money,
    Any/dict/unknown stay silent rather than warn on a guess."""
    if isinstance(annotation, str):
        return annotation.strip().strip("'\"") in {
            "int", "float", "Decimal", "Fraction",
            "decimal.Decimal", "fractions.Fraction",
        }
    if annotation in (int, float, Decimal, Fraction):
        return True
    return any(
        _is_numeric_annotation(arg)
        for arg in get_args(annotation)
        if arg is not type(None)
    )


class Harness:
    """Govern any callable tools through one pipeline (see module doc)."""

    def __init__(
        self,
        allowed_tools: list[str] | _AllowAllTools,
        approval_gate: HumanApprovalGate | None = None,
        approval_callback: Callable[[ApprovalRequest], bool | ApprovalDecision] | None = None,
        budget: BudgetTracker | None = None,
        estimated_cost_usd: float = 0.0,
        tracer: AirframeTracer | Literal[False] | None = None,
        stall_detector: StallDetector | None = None,
        trace: bool | AirframeTracer | None = None,
        audit_policy: AuditPolicy = "fail_closed",
        amount_arguments: Mapping[str, str | Iterable[str]] | None = None,
        unclassified_numeric: UnclassifiedNumericPolicy | None = None,
    ) -> None:
        # audit_policy (#65): "fail_closed" (default) refuses to
        # execute when the audit trace cannot be written;
        # "best_effort" logs a warning and executes anyway.
        # ``trace`` is canonical (#61): True (default) = local JSONL
        # audit, False = off, or an AirframeTracer instance.
        # ``tracer=`` is a deprecated alias for the same setting.
        if allowed_tools is None:
            raise ValueError(
                "allowed_tools is required: pass an explicit list "
                "([] denies everything) or ALLOW_ALL_TOOLS"
            )
        if not isinstance(allowed_tools, _AllowAllTools):
            # Bare string / tuple / set: normalise or raise — a tuple
            # previously read as "no allowlist" downstream (#70).
            allowed_tools = list(validate_str_collection(
                allowed_tools, "allowed_tools"
            ))
        # Declared amount arguments (#81): validated up front, then
        # merged into the gate (created here if none was supplied)
        # so ceilings/step-up see money fields name detection
        # cannot. Merging mutates a supplied gate's declarations —
        # one policy object, no second copy to drift.
        declared_amounts = _normalise_amount_arguments(amount_arguments)
        # Strict mode (#84 item 1): validated up front, merged
        # into the gate like declarations. None keeps the gate's
        # own setting (default "warn").
        strict_numeric = (
            None if unclassified_numeric is None
            else validate_unclassified_numeric(unclassified_numeric)
        )
        if declared_amounts or strict_numeric is not None:
            if approval_gate is None:
                approval_gate = HumanApprovalGate(
                    amount_arguments=declared_amounts,
                    unclassified_numeric=(
                        strict_numeric or "warn"
                    ),
                )
            else:
                for _tool, _names in declared_amounts.items():
                    if _names:
                        approval_gate.declare_amount_arguments(
                            _tool, _names
                        )
                    else:
                        approval_gate.amount_arguments.setdefault(
                            _tool, ()
                        )
            if strict_numeric is not None and approval_gate is not None:
                approval_gate.unclassified_numeric = strict_numeric
            if isinstance(allowed_tools, list):
                for _tool in declared_amounts:
                    if _tool not in allowed_tools:
                        warnings.warn(
                            f"amount_arguments tool {_tool!r} is not "
                            f"in allowed_tools {allowed_tools}; the "
                            f"declaration can never bind — check "
                            f"for a typo",
                            UserWarning, stacklevel=2,
                        )
        if approval_gate is not None and isinstance(allowed_tools, list):
            for rule in approval_gate.rules:
                if rule.tool not in allowed_tools:
                    # A rule for a tool that can never run is almost
                    # certainly a typo and would silently never match.
                    warnings.warn(
                        f"ApprovalRule tool {rule.tool!r} is not in "
                        f"allowed_tools {allowed_tools}; the rule can "
                        f"never match — check for a typo",
                        UserWarning, stacklevel=2,
                    )
        try:
            _cost_finite = math.isfinite(estimated_cost_usd)
        except OverflowError:
            _cost_finite = False
        if not _cost_finite or estimated_cost_usd < 0:
            raise ValueError("estimated_cost_usd must be finite and >= 0")
        self.registry = ToolRegistry()
        self._approval_required_tools: set[str] = set()
        # (id(original), tool_name) -> (original, governed): wrapping
        # the same original twice returns the governed callable
        # instead of raising duplicate-registration (#70 round 6).
        self._wrapped: dict[tuple[int, str], tuple[Any, Any]] = {}
        self._rule_warned: set[tuple[str, str]] = set()
        self._amount_warned: set[tuple[str, str]] = set()
        if tracer is not None:
            warnings.warn(
                "Harness(tracer=...) is deprecated; use trace=... "
                "(True, False, or an AirframeTracer)",
                DeprecationWarning, stacklevel=2,
            )
            alias = None if tracer is False else tracer
            if trace is not None and trace is not alias and not (
                trace is True and alias is not None
            ) and not (trace is False and tracer is False):
                raise ValueError(
                    "pass only one of trace= and tracer= (deprecated alias)"
                )
            resolved_tracer = alias
        elif trace is False:
            resolved_tracer = None
        elif isinstance(trace, AirframeTracer):
            resolved_tracer = trace
        elif trace is None or trace is True:
            resolved_tracer = AirframeTracer()
        else:
            raise ValueError(
                "trace must be True, False, or an AirframeTracer"
            )
        self.tracer = resolved_tracer
        self._audit_policy = validate_audit_policy(audit_policy)
        # Failed-tool budget: a tool that ran and raised books the
        # estimated spend (unknown outcome — charge-then-timeout
        # may have spent real money); only calls that never
        # executed refund. See _settle_reservation.
        self.runner = ToolRunner(
            registry=self.registry,
            allowed_tools=allowed_tools,
            approval_gate=approval_gate,
            approval_callback=approval_callback,
            tracer=resolved_tracer,
            stall_detector=stall_detector,
            approval_required_tools=self._approval_required_tools,
            audit_policy=audit_policy,
        )
        self.budget = budget
        if budget is not None and resolved_tracer is not None and budget.tracer is None:
            # So reservation-expiry events land in the same audit trace.
            budget.tracer = resolved_tracer
        self.estimated_cost_usd = estimated_cost_usd
        self.policy_version: str | None = None

    @classmethod
    def from_policy(
        cls,
        path: str | Any,
        *,
        approval_callback: Callable[[ApprovalRequest], bool | ApprovalDecision] | None = None,
        trace: bool | AirframeTracer | None = None,
        budget: BudgetTracker | None = None,
        stall_detector: StallDetector | None = None,
        audit_policy: AuditPolicy | None = None,
    ) -> "Harness":
        """Build a :class:`Harness` from a strict YAML or JSON policy file (#34)."""
        from airframe.policy import build_harness_from_policy, load_policy

        config = load_policy(path)
        harness: Harness = build_harness_from_policy(
            config,
            approval_callback=approval_callback,
            trace=trace,
            budget=budget,
            stall_detector=stall_detector,
            audit_policy=audit_policy,
        )
        harness.policy_version = config.version
        return harness

    @property
    def audit_policy(self) -> AuditPolicy:
        runner = self.__dict__.get("runner")
        return runner.audit_policy if runner is not None else self._audit_policy

    @audit_policy.setter
    def audit_policy(self, value: AuditPolicy) -> None:
        # Validated and propagated to the runner: assigning
        # harness.audit_policy used to change only the harness copy
        # (runner kept the old policy), and "bogus" was accepted
        # (#70 round 6).
        validated = validate_audit_policy(value)
        self._audit_policy = validated
        runner = self.__dict__.get("runner")
        if runner is not None:
            runner.audit_policy = validated

    @property
    def amount_arguments(self) -> dict[str, tuple[str, ...]]:
        """Declared amount arguments per tool (#81), a copy."""
        return dict(self.runner.approval_gate.amount_arguments)

    @property
    def unclassified_numeric(self) -> UnclassifiedNumericPolicy:
        """Strict-mode policy for unclassified numeric arguments."""
        return self.runner.approval_gate.unclassified_numeric

    @unclassified_numeric.setter
    def unclassified_numeric(
        self, value: UnclassifiedNumericPolicy
    ) -> None:
        self.runner.approval_gate.unclassified_numeric = (
            validate_unclassified_numeric(value)
        )

    def _warn_undeclared_amount_params(
        self, tool_name: str, func: Callable[..., Any]
    ) -> None:
        """Registration warning: numeric params no amount check sees.

        Fires only when an amount-sensitive policy is configured —
        a step-up threshold, or any amount declaration (the operator
        opted into declaring, so an undeclared tool is likely an
        omission) — and only for tools with no declaration entry.
        Delegation ceilings are runtime objects, so that case warns
        once at validation instead (gate). Unconditional warning
        would flag every quantity/account_id on tools that never
        move money; declaring the field, or ``[]`` for none,
        silences it. Only numeric *annotations* warn: Any/dict/
        unannotated parameters are unknown, not evidence.
        """
        gate = self.runner.approval_gate
        if (
            tool_name in gate.amount_arguments
            or gate.unclassified_numeric == "deny"
        ):
            # Strict mode treats the field as an amount, so
            # "cannot see it" would be a false warning (#84).
            return
        if (
            gate.auth_method_amount_threshold is None
            and not gate.amount_arguments
        ):
            return
        try:
            hints = __import__("typing").get_type_hints(func)
        except Exception:
            hints = getattr(func, "__annotations__", {}) or {}
        rule_arguments = {
            rule.argument for rule in gate.rules
            if rule.tool == tool_name
        }
        for param in inspect.signature(func).parameters.values():
            if param.kind in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            ):
                continue
            annotation = hints.get(param.name, param.annotation)
            if annotation is inspect.Parameter.empty:
                continue
            if (
                not _is_numeric_annotation(annotation)
                or not _is_unrecognised_numeric_name(param.name)
                or param.name in rule_arguments
                or param.name == gate.auth_method_amount_argument
                or (tool_name, param.name) in self._amount_warned
            ):
                continue
            self._amount_warned.add((tool_name, param.name))
            warnings.warn(
                f"tool {tool_name!r} parameter {param.name!r} is "
                f"numeric but neither declared as an amount "
                f"argument nor recognised by name detection; "
                f"delegation ceilings and step-up thresholds "
                f"cannot see it — declare it with "
                f"@harness.govern(amount_argument={param.name!r}) "
                f"if it is money, or amount_arguments="
                f"{{{tool_name!r}: []}} if the tool moves no money",
                UserWarning, stacklevel=3,
            )

    def _warn_declared_amount_typos(self, tool_name: str) -> None:
        """Warn when a declared amount argument cannot exist (#81):
        same typo shape as an ApprovalRule argument that the tool
        does not have (nested fields/dotted paths checked)."""
        declared = self.runner.approval_gate.declared_amount_arguments(
            tool_name
        )
        if not declared or tool_name not in self.registry:
            return
        reg_tool = self.registry.get(tool_name)
        if reg_tool.args_model.model_config.get("extra") == "allow":
            return  # **kwargs tool: any argument is possible
        names = set(reg_tool.args_model.model_fields)
        paths = set(names)
        seen: set[int] = set()
        unknown_structure = False
        for field_name, info in reg_tool.args_model.model_fields.items():
            unknown_structure = _collect_annotation_names(
                info.annotation, field_name, names, paths, seen
            ) or unknown_structure
        if unknown_structure:
            return
        for name in declared:
            present = name in paths if "." in name else name in names
            if present or (tool_name, name) in self._amount_warned:
                continue
            self._amount_warned.add((tool_name, name))
            warnings.warn(
                f"declared amount argument {name!r} is not a "
                f"parameter of tool {tool_name!r} "
                f"(parameters: {sorted(names)[:20]}); it can "
                f"never bind — check for a typo",
                UserWarning, stacklevel=3,
            )

    def _warn_rule_argument_typos(
        self,
        tool_name: str,
        known_names: set[str] | None = None,
        known_paths: set[str] | None = None,
        observed: bool = False,
    ) -> None:
        """Warn once when an ApprovalRule can never match (#70).

        Covers: a rule tool name that is a near-miss of a registered
        tool (the ALLOW_ALL_TOOLS blind spot — no allowlist to check
        against), a rule argument the tool does not have at any
        nesting depth, and a dotted path whose tail is not a field
        of the nested model. Plain names matching nested model
        fields do not warn. ``known_names``/``known_paths`` come
        from adapter schemas (MCP/OpenAI ``**kwargs`` forwarders
        hide the real parameters) or, with ``observed=True``, from
        an actual MCP call payload.
        """
        rules = self.runner.approval_gate.rules
        if not rules:
            return
        allowed = self.runner.allowed_tools
        for rule in rules:
            if rule.tool == tool_name or rule.tool in self.registry:
                continue
            if isinstance(allowed, list) and rule.tool in allowed:
                continue
            key = (f"tool:{rule.tool}", tool_name)
            if key in self._rule_warned:
                continue
            if _is_near_miss(rule.tool, tool_name):
                self._rule_warned.add(key)
                warnings.warn(
                    f"ApprovalRule tool {rule.tool!r} is not registered "
                    f"and looks like a typo of {tool_name!r}; the rule "
                    f"can never match unless {rule.tool!r} is also "
                    f"registered — check for a typo",
                    UserWarning, stacklevel=3,
                )
        unknown_structure = False
        if known_names is None:
            if tool_name not in self.registry:
                return
            reg_tool = self.registry.get(tool_name)
            if reg_tool.args_model.model_config.get("extra") == "allow":
                return  # **kwargs tool: any argument is possible
            names = set(reg_tool.args_model.model_fields)
            paths = set(names)
            seen: set[int] = set()
            for field_name, info in reg_tool.args_model.model_fields.items():
                unknown_structure = _collect_annotation_names(
                    info.annotation, field_name, names, paths, seen
                ) or unknown_structure
        else:
            names = known_names
            paths = known_paths if known_paths is not None else set(names)
        for rule in rules:
            if rule.tool != tool_name:
                continue
            if "." in rule.argument:
                if rule.argument in paths or unknown_structure:
                    continue
            elif rule.argument in names or unknown_structure:
                continue
            if (tool_name, rule.argument) in self._rule_warned:
                continue
            self._rule_warned.add((tool_name, rule.argument))
            suffix = (
                " (based on arguments seen; ignore if the argument "
                "is optional)" if observed else ""
            )
            warnings.warn(
                f"ApprovalRule argument {rule.argument!r} is not a "
                f"parameter of tool {tool_name!r} "
                f"(parameters: {sorted(names)[:20]}); the rule can "
                f"never match — check for a typo{suffix}",
                UserWarning, stacklevel=3,
            )

    def check(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> GovernanceDecision:
        """Dry-run policy for a call: decision + reason, no execution,
        no budget reserved, approval callback not invoked."""
        args = dict(arguments or {})
        self._warn_rule_argument_typos(name)

        def deny(
            code: DenialReason, reason: str, approval: bool = False
        ) -> GovernanceDecision:
            return GovernanceDecision(
                tool=name, arguments=args, allowed=False,
                requires_approval=approval, reason_code=code, reason=reason,
            )

        allowed = self.runner.allowed_tools
        if isinstance(allowed, list) and name not in allowed:
            return deny(
                DenialReason.NOT_ALLOWLISTED,
                f"Disallowed tool '{name}' invoked. Allowed: {list(allowed)}",
            )
        if name not in self.registry:
            return deny(
                DenialReason.TOOL_NOT_FOUND, f"Tool '{name}' is not registered."
            )
        reg_tool = self.registry.get(name)
        try:
            # Same coercion as execution (#61): check and call agree.
            call_kwargs = reg_tool.coerce_arguments(args)
        except Exception as err:
            return deny(
                DenialReason.VALIDATION_ERROR,
                redact_argument_values(format_validation_error(err), args),
            )
        if (
            self.budget is not None
            and self.estimated_cost_usd > 0
            and self.budget.remaining_cost_usd is not None
            and self.estimated_cost_usd > self.budget.remaining_cost_usd
        ):
            return deny(
                DenialReason.BUDGET_EXCEEDED,
                f"Cost budget exceeded: estimated ${self.estimated_cost_usd:.4f} "
                f"> remaining ${self.budget.remaining_cost_usd:.4f}.",
            )
        detector = self.runner.stall_detector
        if detector is not None and detector.is_open_for(name):
            # Parity with call(): an open breaker denies, so the
            # dry run must not report allowed=True (#70 round 6).
            # is_open_for is pure — it does not claim the trial.
            return deny(
                DenialReason.STALL_DETECTED,
                f"Circuit open for tool '{name}' after consecutive "
                f"executed failures; denying until cooldown elapses "
                f"or reset().",
            )
        gate = self.runner.approval_gate
        if name in self._approval_required_tools or gate.requires_approval(
            name, call_kwargs
        ):
            return deny(
                DenialReason.APPROVAL_REQUIRED,
                f"'{name}' requires human approval before execution.",
                approval=True,
            )
        return GovernanceDecision(
            tool=name, arguments=call_kwargs, allowed=True,
            reason="allowlisted, within budget, no approval required",
        )

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        """Execute a registered tool through the full pipeline."""
        self._warn_rule_argument_typos(name)
        audit_unavailable = False
        if self.tracer is not None:
            # Write-check the audit trace before reserving budget or
            # executing: on a read-only filesystem this fails closed
            # before any side effect instead of after it (#63),
            # unless audit_policy="best_effort" (#65).
            try:
                self.tracer.ensure_writable()
            except AuditWriteError:
                if self.audit_policy != "best_effort":
                    raise
                audit_unavailable = True
                logger.warning(
                    "audit trace not writable for tool '%s'; executing "
                    "without an audit record "
                    "(audit_policy='best_effort')",
                    name,
                )
        audit_preflight_done = self.tracer is not None
        reservation = None
        over_ceiling_decision: ApprovalDecision | None = None
        extra_approval_attrs: dict[str, Any] = {}
        if self.budget is not None and self.estimated_cost_usd > 0:
            try:
                reservation = self.budget.reserve(
                    estimated_cost_usd=self.estimated_cost_usd,
                    label=f"tool {name}",
                )
            except BudgetExceededError as err:
                gate = self.runner.approval_gate
                if (
                    gate.approval_store is not None
                    and self.runner.approval_callback is not None
                ):
                    try:
                        # Over-ceiling approval (#52, #112): ask for a
                        # single-use, call-bound one-call exception showing
                        # requested, committed, and ceiling amounts. The
                        # budget ceiling itself NEVER moves.
                        with self.budget._lock:
                            committed_cost = (
                                self.budget.total_cost_usd
                                + self.budget.reserved_cost_usd
                            )
                            ceiling_cost = self.budget.max_cost_usd
                        req = gate.build_request(
                            name,
                            arguments,
                            over_ceiling_exception=True,
                            requested_cost_usd=self.estimated_cost_usd,
                            committed_cost_usd=committed_cost,
                            ceiling_cost_usd=ceiling_cost,
                        )
                        exc_decision = gate.request_approval(
                            req,
                            self.runner.approval_callback,
                            tool_name=name,
                            arguments=arguments,
                        )
                        is_over_ceiling = exc_decision.allow_over_ceiling or bool(
                            exc_decision.approval_token is not None
                            and exc_decision.approval_token.over_ceiling_exception
                        )
                        if not is_over_ceiling:
                            raise ApprovalRejectedError(
                                "Over-ceiling call requires explicit "
                                "allow_over_ceiling=True exception; "
                                "ceiling was not raised",
                                decision=exc_decision,
                                reason_code=DenialReason.BUDGET_EXCEEDED,
                                tool=name,
                                arguments=arguments,
                            )
                        over_ceiling_decision = exc_decision
                        extra_approval_attrs = exc_decision.trace_attributes()
                        extra_approval_attrs["approval.over_ceiling_exception"] = True
                    except ApprovalRejectedError as approval_err:
                        tracer = self.runner.tracer
                        if tracer is not None:
                            try:
                                with tracer.start_span(
                                    f"tool:{name}", kind="tool",
                                    attributes={"tool": name},
                                ) as span:
                                    span.set_attribute("decision", "DENY")
                                    span.set_attribute("reason", str(approval_err))
                                    span.set_attribute(
                                        "reason_code",
                                        approval_err.reason_code.value,
                                    )
                                    if approval_err.decision is not None:
                                        for k, v in (
                                            approval_err.decision.trace_attributes().items()
                                        ):
                                            span.set_attribute(k, v)
                            except Exception as audit_err:
                                if self.audit_policy != "best_effort":
                                    raise AuditWriteError(
                                        "audit trace write failed for tool "
                                        f"'{name}': {type(audit_err).__name__}: "
                                        f"{audit_err}"
                                    ) from audit_err
                        raise GovernanceDenied(
                            str(approval_err),
                            kind=approval_err.reason_code,
                            tool=name,
                            arguments=arguments,
                            trace_id=self.tracer.trace_id if self.tracer else None,
                        ) from approval_err
                if over_ceiling_decision is None:
                    tracer = self.runner.tracer
                    if tracer is not None:
                        try:
                            with tracer.start_span(
                                f"tool:{name}", kind="tool",
                                attributes={"tool": name},
                            ) as span:
                                span.set_attribute("decision", "DENY")
                                span.set_attribute("reason", str(err))
                                span.set_attribute(
                                    "reason_code",
                                    DenialReason.BUDGET_EXCEEDED.value,
                                )
                        except Exception as audit_err:
                            if self.audit_policy != "best_effort":
                                raise AuditWriteError(
                                    "audit trace write failed for tool "
                                    f"'{name}': {type(audit_err).__name__}: "
                                    f"{audit_err}"
                                ) from audit_err
                            logger.warning(
                                "audit trace write failed for tool '%s' "
                                "(%s: %s); continuing "
                                "(audit_policy='best_effort')",
                                name, type(audit_err).__name__, audit_err,
                            )
                    raise GovernanceDenied(
                        str(err),
                        kind=DenialReason.BUDGET_EXCEEDED,
                        tool=name,
                        arguments=arguments,
                        trace_id=self.tracer.trace_id if self.tracer else None,
                    ) from err

        def _record_token_outcome(
            state: Literal["succeeded", "failed_no_effect", "unknown"],
            detail: str | None = None,
        ) -> None:
            store = self.runner.approval_gate.approval_store
            token = (
                over_ceiling_decision.approval_token
                if over_ceiling_decision is not None
                else None
            )
            if store is not None and token is not None:
                store.record_outcome(token.token_id, state, detail=detail)

        def renew_reservation() -> None:
            # Approval may outlive the hold's TTL; re-validate (or
            # re-reserve) immediately before execution so an expired
            # hold denies before the side effect, not at reconcile.
            if self.budget is not None and reservation is not None:
                self.budget.renew(reservation)
                # In flight now: the hold must not expire mid-run
                # and free budget another call then spends (#70).
                self.budget.pin(reservation)

        try:
            result = await self.runner.execute(
                name, arguments, pre_execute_callback=renew_reservation,
                _audit_preflight_done=audit_preflight_done,
                _audit_unavailable=audit_unavailable,
                _extra_approval_attrs=extra_approval_attrs or None,
                _over_ceiling_token=(
                    over_ceiling_decision.approval_token
                    if over_ceiling_decision is not None
                    else None
                ),
            )
        except AuditWriteError as err:
            # Execution completed but its audit record failed to
            # write: the spend happened, so the commit stands —
            # refunding would un-spend real money (#61). Surface
            # the audit failure either way.
            if err.result is not None and err.result.executed:
                if err.result.success:
                    _record_token_outcome("succeeded")
                elif getattr(err.result, "no_side_effect", False):
                    _record_token_outcome("failed_no_effect")
                else:
                    _record_token_outcome("unknown", detail="execution_error")
            self._settle_reservation(
                reservation,
                executed=bool(
                    err.result is not None and err.result.executed
                ),
                success=bool(err.result is not None and err.result.success),
                no_side_effect=bool(
                    err.result is not None
                    and getattr(err.result, "no_side_effect", False)
                ),
            )
            raise
        except ApprovalRejectedError as err:
            if self.budget is not None:
                self.budget.refund(reservation)
            raise GovernanceDenied(
                str(err), kind=err.reason_code,
                tool=name, arguments=arguments,
                trace_id=self.tracer.trace_id if self.tracer else None,
            ) from err
        except BaseException as err:
            # CancelledError, StallDetectedError, anything.
            pending = getattr(err, "_airframe_pending_future", None)
            if pending is not None and reservation is not None \
                    and getattr(err, "_airframe_pending_kind", "tool") == "tool":
                # Sync worker still running after cancellation: its
                # side effect may still land. Hold the reservation
                # (pinned) and settle when the outcome is known —
                # refunding now freed budget for a second spend
                # while the first wire was still in flight (#70).
                def _settle_pending(fut: Any) -> None:
                    result = (
                        None
                        if fut.cancelled() or fut.exception() is not None
                        else fut.result()
                    )
                    if inspect.isawaitable(result):
                        # Sync fn returned a coroutine that will
                        # never be awaited: body never ran.
                        close = getattr(result, "close", None)
                        if callable(close):
                            close()
                        self._settle_reservation(
                            reservation, executed=False, success=False
                        )
                        return
                    self._settle_reservation(
                        reservation,
                        executed=True,
                        success=not fut.cancelled()
                        and fut.exception() is None,
                    )

                pending.add_done_callback(_settle_pending)
            elif isinstance(err, StallDetectedError) and err.executed:
                # Executed failure that tripped the breaker: unknown
                # outcome, book the estimated spend like any other
                # executed failure.
                _record_token_outcome(
                    "failed_no_effect" if err.no_side_effect else "unknown",
                    detail="stall_detected",
                )
                self._settle_reservation(
                    reservation, executed=True, success=False,
                    no_side_effect=err.no_side_effect,
                )
            elif getattr(err, "_airframe_executed_started", False) \
                    and isinstance(
                        err, (asyncio.CancelledError, KeyboardInterrupt)
                    ):
                # Cancelled mid-execution, outcome unknown: book
                # the estimated spend rather than refunding money
                # that may already have moved (fail closed).
                _record_token_outcome("unknown", detail=type(err).__name__)
                self._settle_reservation(
                    reservation, executed=True, success=True
                )
            elif self.budget is not None:
                self.budget.refund(reservation)
            raise
        if not result.success:
            if result.executed:
                _record_token_outcome(
                    "failed_no_effect" if result.no_side_effect else "unknown",
                    detail=result.reason_code.value if result.reason_code else None,
                )
            self._settle_reservation(
                reservation, executed=result.executed, success=False,
                no_side_effect=result.no_side_effect,
            )
            raise GovernanceDenied(
                result.error or "denied",
                kind=result.reason_code or DenialReason.EXECUTION_ERROR,
                tool=name,
                arguments=arguments,
                trace_id=self.tracer.trace_id if self.tracer else None,
                executed=result.executed,
                no_side_effect=result.no_side_effect,
                # Error-as-value result (MCP isError): adapters
                # return it unchanged (reviewer item 83).
                output=result.output,
            )
        _record_token_outcome("succeeded")
        self._settle_reservation(
            reservation,
            executed=True,
            success=True,
            over_ceiling=over_ceiling_decision is not None,
        )
        return result.output

    def _settle_reservation(
        self, reservation: Any, *, executed: bool, success: bool,
        no_side_effect: bool = False,
        over_ceiling: bool = False,
    ) -> None:
        """Reconcile/refund without ever losing the call's outcome.

        A final-commit BudgetExceededError (actual spend crossed
        the ceiling after execution) must not discard a result the
        caller already paid for, nor mask an audit failure: totals
        are committed by the tracker, the breach is logged, and
        the next reserve denies.
        """
        if self.budget is None:
            return
        if reservation is None:
            if over_ceiling and executed and not no_side_effect:
                try:
                    self.budget.record_usage(
                        0, 0, cost_usd=self.estimated_cost_usd
                    )
                except BudgetExceededError:
                    pass
                logger.warning(
                    "over-ceiling call-bound exception executed; spend "
                    "recorded without raising budget ceiling"
                )
            return
        # Executed = unknown outcome on failure: book the estimate
        # rather than refunding spend that may have happened
        # (charge-then-timeout). Never-executed calls refund, as
        # do executed calls whose tool attested NoSideEffectError
        # (bad input rejected before any effect, #70 round 7).
        charge = executed and not no_side_effect
        try:
            if charge:
                self.budget.reconcile(
                    reservation, input_tokens=0, output_tokens=0,
                    cost_usd=self.estimated_cost_usd,
                )
            else:
                self.budget.refund(reservation)
        except BudgetExceededError:
            # Atomic reconcile committed nothing and kept the hold;
            # book the executed spend explicitly (record_usage
            # commits then raises), release the hold, keep result.
            try:
                self.budget.record_usage(
                    0, 0, cost_usd=self.estimated_cost_usd
                )
            except BudgetExceededError:
                pass
            self.budget.refund(reservation)
            logger.warning(
                "budget ceiling crossed by executed call; spend "
                "committed, result stands, further reserves deny",
                exc_info=True,
            )
        except Exception:
            logger.exception("budget settlement failed")

    def wrap(
        self,
        func: Callable[_P, _R],
        name: str | None = None,
        requires_approval: bool = False,
        amount_argument: str | Iterable[str] | None = None,
    ) -> Callable[_P, _R]:
        """Register and return a governed version of ``func``.

        Sync functions stay sync (safe inside a running event loop),
        async stay async. Denials raise GovernanceDenied before the
        original executes. ``requires_approval=True`` always pauses
        for a human, whatever the tool is named.
        ``amount_argument="xyz"`` declares the tool's money field
        (#81) so delegation ceilings and step-up thresholds bind it
        whatever it is named; several names may be given.
        """
        # Validate before any registration side effect (#81).
        declared_names = (
            None if amount_argument is None
            else _normalise_amount_argument_names(
                amount_argument, "amount_argument"
            )
        )

        def declare(tool: str) -> None:
            if declared_names is not None:
                gate = self.runner.approval_gate
                if declared_names:
                    gate.declare_amount_arguments(tool, declared_names)
                else:
                    gate.amount_arguments.setdefault(tool, ())
        already = getattr(func, "_airframe_governed_by", None)
        if already is self:
            # Wrapping twice double-governs (double approval,
            # double budget reserve): return the governed callable.
            if requires_approval:
                self._approval_required_tools.add(
                    name or getattr(func, "__name__", type(func).__name__)
                )
            declare(
                name or getattr(func, "__name__", type(func).__name__)
            )
            return func
        if already is not None:
            raise ValueError(
                "callable is already governed by another Harness; "
                "wrap the original function instead"
            )
        tool_name: str = name or getattr(func, "__name__", type(func).__name__)
        cached = self._wrapped.get((id(func), tool_name))
        if cached is not None and cached[0] is func:
            # wrap(original) twice: same governed callable, no
            # duplicate-registration error (#70 round 6).
            if requires_approval:
                self._approval_required_tools.add(tool_name)
            declare(tool_name)
            return cast("Callable[_P, _R]", cached[1])
        self.registry.register(func, name=tool_name)
        declare(tool_name)
        self._warn_rule_argument_typos(tool_name)
        self._warn_declared_amount_typos(tool_name)
        self._warn_undeclared_amount_params(tool_name, func)
        if requires_approval:
            self._approval_required_tools.add(tool_name)
        signature = inspect.signature(func)

        var_keyword = next(
            (p.name for p in signature.parameters.values()
             if p.kind is inspect.Parameter.VAR_KEYWORD),
            None,
        )

        protected = self.registry.get(tool_name).protected_params

        def bind(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
            try:
                bound = signature.bind_partial(*args, **kwargs)
            except TypeError as err:
                # Unexpected keyword / excess positional / duplicate
                # value: a typed validation denial, not a raw
                # TypeError escaping the governed wrapper (#70 r7,
                # found by the adversarial invariant suite).
                raise GovernanceDenied(
                    f"invalid arguments for tool '{tool_name}': {err}",
                    kind=DenialReason.VALIDATION_ERROR,
                    tool=tool_name, arguments=kwargs,
                ) from err
            explicit = set(bound.arguments)
            if var_keyword is not None:
                explicit.update((bound.arguments.get(var_keyword) or {}).keys())
            bound.apply_defaults()
            arguments = dict(bound.arguments)
            if var_keyword is not None:
                # **kwargs expand to top-level governed arguments,
                # not a nested dict under the parameter name.
                arguments.update(arguments.pop(var_keyword, {}) or {})
            # Drop defaults injected by apply_defaults() for protected
            # dependencies; keep any explicitly supplied value so
            # coerce_arguments still denies spoofing (#93).
            for param_name in protected:
                if param_name not in explicit:
                    arguments.pop(param_name, None)
            return arguments

        if is_async_callable(func):
            @functools.wraps(func)
            async def async_governed(*args: Any, **kwargs: Any) -> Any:
                return await self.call(tool_name, bind(args, kwargs))

            async_governed._airframe_governed_by = self  # type: ignore[attr-defined]
            self._wrapped[(id(func), tool_name)] = (func, async_governed)
            return cast("Callable[_P, _R]", async_governed)

        @functools.wraps(func)
        def governed(*args: Any, **kwargs: Any) -> Any:
            return run_sync(lambda: self.call(tool_name, bind(args, kwargs)))

        governed._airframe_governed_by = self  # type: ignore[attr-defined]
        self._wrapped[(id(func), tool_name)] = (func, governed)
        return cast("Callable[_P, _R]", governed)

    # Adapter constructors: mount this same harness (one policy, one
    # trace) on a framework instead of repeating seven kwargs.
    def langgraph(self, tools: list[Any]) -> list[Any]:
        from airframe.integrations.langgraph import govern_tools

        return govern_tools(tools, harness=self)

    def crewai(self, tools: list[Any]) -> list[Any]:
        from airframe.integrations.crewai import govern_tools

        return govern_tools(tools, harness=self)

    def openai_agents(self, tools: list[Any]) -> list[Any]:
        from airframe.integrations.openai_agents import govern_tools

        return govern_tools(tools, harness=self)

    def mcp(self, session: Any) -> Any:
        from airframe.integrations.mcp import govern_mcp_session

        return govern_mcp_session(session, harness=self)

    @overload
    def govern(self, func: Callable[_P, _R]) -> Callable[_P, _R]: ...
    @overload
    def govern(
        self, func: None = None, **kwargs: Any
    ) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]: ...
    def govern(self, func: Callable[..., Any] | None = None, **kwargs: Any) -> Any:
        """Decorator: ``@harness.govern``,
        ``@harness.govern(requires_approval=True)`` or
        ``@harness.govern(amount_argument="xyz")`` (#81)."""
        if func is not None:
            return self.wrap(func)
        return lambda f: self.wrap(f, **kwargs)

    def flush(self) -> None:
        """Flush buffered audit spans to disk (flush + fsync).

        No-op when tracing is off. Call before process exit if the
        last spans must survive a crash; spans are otherwise flushed
        to the OS per span but not fsynced (#61).
        """
        if self.tracer is not None:
            self.tracer.flush()

    def close(self) -> None:
        """Flush and close the audit trace file. Idempotent; no-op
        when tracing is off. Recording after close reopens lazily,
        so a closed harness remains usable."""
        if self.tracer is not None:
            self.tracer.close()

    def __enter__(self) -> "Harness":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()
