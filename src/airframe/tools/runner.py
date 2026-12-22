"""Sandboxed ToolRunner integrating ToolCallValidatorSensor, HumanApprovalGate, and StallDetector."""

from __future__ import annotations

import inspect
import json
import time
from typing import TYPE_CHECKING, Any, Callable

from pydantic import BaseModel

from airframe.governance.circuit_breakers import (
    ApprovalDecision,
    ApprovalRejectedError,
    BudgetExceededError,
    HumanApprovalGate,
    StallDetector,
)
from airframe.sensors.tier2_semantic import ToolCallValidatorSensor
from airframe.tools.registry import ToolNotFoundError, ToolRegistry

if TYPE_CHECKING:
    from airframe.telemetry import AirframeTracer


class ToolExecutionResult(BaseModel):
    """Normalized execution result from ToolRunner."""

    tool_name: str
    success: bool
    output: Any = None
    error: str | None = None
    latency_ms: float = 0.0


class ToolRunner:
    """Executes registered tools safely with whitelist, HITL approval, and stall detection."""

    def __init__(
        self,
        registry: ToolRegistry,
        allowed_tools: list[str] | None = None,
        approval_gate: HumanApprovalGate | None = None,
        stall_detector: StallDetector | None = None,
        approval_callback: Callable[[str], bool | ApprovalDecision] | None = None,
        tracer: AirframeTracer | None = None,
    ) -> None:
        self.registry = registry
        self.allowed_tools = allowed_tools
        self.approval_gate = approval_gate or HumanApprovalGate()
        self.stall_detector = stall_detector
        self.approval_callback = approval_callback
        self.tracer = tracer

    async def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        allowed_tools: list[str] | None = None,
        pre_execute_callback: Callable[[], None] | None = None,
    ) -> ToolExecutionResult:
        """Validate, govern, and execute a registered tool.

        Every outcome — ALLOW, DENY, approval rejection, error — is
        recorded as an audit span when a tracer is configured.
        ``pre_execute_callback`` runs after approval, immediately before
        invocation (e.g. to re-validate a budget hold that may have
        expired while approval was pending); a ``BudgetExceededError``
        from it denies the call before the tool runs.
        """
        if self.tracer is None:
            return await self._execute(
                tool_name, arguments, allowed_tools, pre_execute_callback
            )
        approval_attrs: dict[str, Any] = {}
        with self.tracer.start_span(
            f"tool:{tool_name}", kind="tool", attributes={"tool": tool_name}
        ) as span:
            try:
                result = await self._execute(
                    tool_name, arguments, allowed_tools, pre_execute_callback,
                    approval_attrs,
                )
            except ApprovalRejectedError as err:
                span.set_attribute("decision", "DENY")
                span.set_attribute("reason", str(err))
                if err.decision is not None:
                    for key, value in err.decision.trace_attributes().items():
                        span.set_attribute(key, value)
                raise
            for key, value in approval_attrs.items():
                span.set_attribute(key, value)
            span.set_attribute("decision", "ALLOW" if result.success else "DENY")
            if result.error:
                span.set_attribute("reason", result.error)
            return result

    async def _execute(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        allowed_tools: list[str] | None = None,
        pre_execute_callback: Callable[[], None] | None = None,
        approval_attrs: dict[str, Any] | None = None,
    ) -> ToolExecutionResult:
        args = dict(arguments or {})
        effective_allowed = allowed_tools if allowed_tools is not None else self.allowed_tools

        canonical_sig = f"{tool_name}({json.dumps(args, sort_keys=True, default=str)})"
        start_t = time.perf_counter()

        # 1. Lookup tool
        try:
            reg_tool = self.registry.get(tool_name)
        except ToolNotFoundError as err:
            err_msg = str(err)
            if self.stall_detector is not None:
                self.stall_detector.record_attempt(canonical_sig, success=False, error_message=err_msg)
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error=err_msg,
                latency_ms=(time.perf_counter() - start_t) * 1000.0,
            )

        # 2. Tier 2 ToolCallValidatorSensor check (whitelist & required params)
        validator = ToolCallValidatorSensor(
            allowed_tools=effective_allowed or [],
            required_params={tool_name: reg_tool.spec.required_params},
        )
        sensor_res = await validator.evaluate({"tool_name": tool_name, "arguments": args})
        if not sensor_res.passed:
            if self.stall_detector is not None:
                self.stall_detector.record_attempt(
                    canonical_sig,
                    success=False,
                    error_message=sensor_res.message,
                )
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error=sensor_res.message,
                latency_ms=(time.perf_counter() - start_t) * 1000.0,
            )

        # 3. Coerce arguments BEFORE approval: rules must see typed values,
        #    not raw strings ("99999" must not bypass a >5000 rule).
        try:
            call_kwargs = reg_tool.args_model(**args).model_dump()
        except Exception as validation_err:
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error=f"ValidationError: {validation_err}",
                latency_ms=(time.perf_counter() - start_t) * 1000.0,
            )

        # 4. Human-in-the-Loop approval gate check for destructive operations
        action_text = f"{tool_name} {json.dumps(call_kwargs, default=str)}"
        if self.approval_gate.requires_approval(tool_name, call_kwargs):
            if self.approval_callback is None:
                raise ApprovalRejectedError(
                    f"Operation '{action_text}' requires interactive human approval, "
                    "but no approval_callback was configured."
                )
            decision = self.approval_gate.request_approval(
                action_text, self.approval_callback,
                tool_name=tool_name, arguments=call_kwargs,
            )
            if approval_attrs is not None:
                approval_attrs.update(decision.trace_attributes())

        # 4b. Re-validate just before invocation: approval may have taken
        # longer than a budget hold's TTL. Deny here, before any side
        # effect, rather than failing at reconcile after execution.
        if pre_execute_callback is not None:
            try:
                pre_execute_callback()
            except BudgetExceededError as budget_err:
                return ToolExecutionResult(
                    tool_name=tool_name,
                    success=False,
                    error=str(budget_err),
                    latency_ms=(time.perf_counter() - start_t) * 1000.0,
                )

        # 5. Invoke with coerced arguments
        try:

            if inspect.iscoroutinefunction(reg_tool.fn):
                output = await reg_tool.fn(**call_kwargs)
            else:
                output = reg_tool.fn(**call_kwargs)

            elapsed_ms = (time.perf_counter() - start_t) * 1000.0
            if self.stall_detector is not None:
                self.stall_detector.record_attempt(canonical_sig, success=True)

            return ToolExecutionResult(
                tool_name=tool_name,
                success=True,
                output=output,
                latency_ms=elapsed_ms,
            )
        except Exception as exec_err:
            elapsed_ms = (time.perf_counter() - start_t) * 1000.0
            err_str = f"{type(exec_err).__name__}: {exec_err}"
            if self.stall_detector is not None:
                self.stall_detector.record_attempt(
                    canonical_sig,
                    success=False,
                    error_message=err_str,
                )
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error=err_str,
                latency_ms=elapsed_ms,
            )
