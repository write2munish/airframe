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
import functools
import inspect
import logging
import math
import threading
import warnings
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from airframe.governance import (
    ApprovalDecision,
    ApprovalRejectedError,
    ApprovalRequest,
    AuditWriteError,
    BudgetExceededError,
    BudgetTracker,
    DenialReason,
    HumanApprovalGate,
    StallDetector,
)
from airframe.governance.errors import (
    AuditPolicy,
    _AllowAllTools,
    format_validation_error,
    redact_argument_values,
    validate_str_collection,
)
from airframe.telemetry import AirframeTracer
from airframe.tools import ToolRegistry, ToolRunner

logger = logging.getLogger("airframe")


def denial_text(err: BaseException) -> str:
    """Render a governance failure as an adapter denial string.

    Adapters return this to the agent instead of crashing the
    framework loop — including ``AuditWriteError`` (#65). When the
    tool already executed before the audit write failed, the text
    must not read as a plain refusal (#70): it says EXECUTED, tells
    the agent not to retry (a retry could double-execute, e.g. a
    second refund), and carries the result/error. Only a call that
    never ran reads DENIED.
    """
    if isinstance(err, GovernanceDenied):
        return f"DENIED by Airframe governance [{err.kind.value}]: {err}"
    result = getattr(err, "result", None)
    executed = result is not None and (
        result.success
        or result.reason_code is DenialReason.EXECUTION_ERROR
    )
    if executed and result is not None:
        if result.success:
            outcome = f"result: {result.output!r}"[:600]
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
        if trace is not None:
            raise ValueError(
                "pass only one of trace= and tracer= (deprecated alias)"
            )
        return tracer
    return True if trace is None else trace


class GovernanceDenied(Exception):
    """A governed call was denied before execution.

    Structured: ``kind``/``reason_code`` (a :class:`DenialReason`),
    ``reason``, ``trace_id``, ``tool`` and ``arguments`` — never
    string-match the message.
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
        self.arguments = dict(arguments or {})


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

    thread = threading.Thread(target=lambda: ctx.run(_thread))
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result.get("value")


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
        if not math.isfinite(estimated_cost_usd) or estimated_cost_usd < 0:
            raise ValueError("estimated_cost_usd must be finite and >= 0")
        self.registry = ToolRegistry()
        self._approval_required_tools: set[str] = set()
        self._rule_warned: set[tuple[str, str]] = set()
        if tracer is not None:
            warnings.warn(
                "Harness(tracer=...) is deprecated; use trace=... "
                "(True, False, or an AirframeTracer)",
                DeprecationWarning, stacklevel=2,
            )
            alias = None if tracer is False else tracer
            if trace is not None and trace is not alias and not (
                trace is True and alias is not None
            ):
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
        self.audit_policy = audit_policy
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

    def _warn_rule_argument_typos(self, tool_name: str) -> None:
        """Warn once when an ApprovalRule names an argument the
        registered tool does not have — it would silently never
        match (#70). Skipped for **kwargs tools (any argument is
        possible) and dotted paths whose head is a real parameter."""
        if tool_name not in self.registry:
            return
        reg_tool = self.registry.get(tool_name)
        if reg_tool.args_model.model_config.get("extra") == "allow":
            return
        params = set(reg_tool.args_model.model_fields)
        for rule in self.runner.approval_gate.rules:
            if rule.tool != tool_name:
                continue
            head = rule.argument.split(".")[0]
            if head in params or (tool_name, rule.argument) in self._rule_warned:
                continue
            self._rule_warned.add((tool_name, rule.argument))
            warnings.warn(
                f"ApprovalRule argument {rule.argument!r} is not a "
                f"parameter of tool {tool_name!r} "
                f"(parameters: {sorted(params)}); the rule can never "
                f"match — check for a typo",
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
                logger.warning(
                    "audit trace not writable for tool '%s'; executing "
                    "without an audit record "
                    "(audit_policy='best_effort')",
                    name,
                )
        reservation = None
        if self.budget is not None and self.estimated_cost_usd > 0:
            try:
                reservation = self.budget.reserve(
                    estimated_cost_usd=self.estimated_cost_usd,
                    label=f"tool {name}",
                )
            except BudgetExceededError as err:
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

        def renew_reservation() -> None:
            # Approval may outlive the hold's TTL; re-validate (or
            # re-reserve) immediately before execution so an expired
            # hold denies before the side effect, not at reconcile.
            if self.budget is not None and reservation is not None:
                self.budget.renew(reservation)

        try:
            result = await self.runner.execute(
                name, arguments, pre_execute_callback=renew_reservation
            )
        except AuditWriteError as err:
            # Execution completed but its audit record failed to
            # write: the spend happened, so the commit stands —
            # refunding would un-spend real money (#61). Surface
            # the audit failure either way.
            if self.budget is not None and reservation is not None:
                if err.result is not None and err.result.success:
                    self.budget.reconcile(
                        reservation, input_tokens=0, output_tokens=0,
                        cost_usd=self.estimated_cost_usd,
                    )
                else:
                    self.budget.refund(reservation)
            raise
        except ApprovalRejectedError as err:
            if self.budget is not None:
                self.budget.refund(reservation)
            raise GovernanceDenied(
                str(err), kind=err.reason_code,
                tool=name, arguments=arguments,
                trace_id=self.tracer.trace_id if self.tracer else None,
            ) from err
        except BaseException:
            # CancelledError, StallDetectedError, anything: never leak.
            if self.budget is not None:
                self.budget.refund(reservation)
            raise
        if not result.success:
            if self.budget is not None:
                self.budget.refund(reservation)
            raise GovernanceDenied(
                result.error or "denied",
                kind=result.reason_code or DenialReason.EXECUTION_ERROR,
                tool=name,
                arguments=arguments,
                trace_id=self.tracer.trace_id if self.tracer else None,
            )
        if self.budget is not None and reservation is not None:
            self.budget.reconcile(
                reservation, input_tokens=0, output_tokens=0,
                cost_usd=self.estimated_cost_usd,
            )
        return result.output

    def wrap(
        self,
        func: Callable[..., Any],
        name: str | None = None,
        requires_approval: bool = False,
    ) -> Callable[..., Any]:
        """Register and return a governed version of ``func``.

        Sync functions stay sync (safe inside a running event loop),
        async stay async. Denials raise GovernanceDenied before the
        original executes. ``requires_approval=True`` always pauses
        for a human, whatever the tool is named.
        """
        tool_name = name or func.__name__
        self.registry.register(func, name=tool_name)
        self._warn_rule_argument_typos(tool_name)
        if requires_approval:
            self._approval_required_tools.add(tool_name)
        signature = inspect.signature(func)

        def bind(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
            bound = signature.bind_partial(*args, **kwargs)
            bound.apply_defaults()
            return dict(bound.arguments)

        if inspect.iscoroutinefunction(func):
            @functools.wraps(func)
            async def async_governed(*args: Any, **kwargs: Any) -> Any:
                return await self.call(tool_name, bind(args, kwargs))

            return async_governed

        @functools.wraps(func)
        def governed(*args: Any, **kwargs: Any) -> Any:
            return run_sync(lambda: self.call(tool_name, bind(args, kwargs)))

        return governed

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

    def govern(self, func: Callable[..., Any] | None = None, **kwargs: Any) -> Any:
        """Decorator: ``@harness.govern`` or
        ``@harness.govern(requires_approval=True)``."""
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
