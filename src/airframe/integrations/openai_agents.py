"""Mount Airframe governance on OpenAI Agents SDK function tools.

Install with ``pip install airframe-harness[openai-agents]``. Wrap the
tools you would hand to an ``Agent``; every call then passes the same
allowlist / approval / budget governance as a native Airframe tool,
before execution, with denials returned to the agent as tool results.

    from airframe.integrations.openai_agents import govern_tools

    tools = govern_tools(
        [get_balance, refund_payment],
        allowed_tools=["get_balance"],
        approval_callback=lambda request: False,
    )
    agent = Agent(name="payments", tools=tools)
"""

from __future__ import annotations

import contextvars
import json
from collections.abc import Iterable, Mapping
from typing import Any, Callable, Literal

from airframe.governance import (
    ApprovalDecision,
    ApprovalRequest,
    AuditPolicy,
    AuditWriteError,
    BudgetTracker,
    HumanApprovalGate,
    StallDetectedError,
    UnclassifiedNumericPolicy,
)
from airframe.governance.errors import (
    _AllowAllTools,
    _ExecutedResultFailure,
    safe_json_dumps,
)
from airframe.harness import (
    GovernanceDenied,
    Harness,
    denial_text,
    resolve_adapter_trace,
    schema_argument_names,
    warn_ignored_adapter_kwargs,
)
from airframe.telemetry import AirframeTracer

_INSTALL_HINT = (
    "OpenAI Agents integration requires the optional extra: "
    "pip install 'airframe-harness[openai-agents]'"
)

_current_ctx: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "airframe_openai_agents_ctx", default=None
)

# The SDK's default failure_error_function converts a tool
# exception into an error *string* returned normally, and marks
# the ToolContext with this attribute when it does. Without
# checking it, a failed tool recorded as a governance success —
# ALLOW span, budget reconciled, stall streak reset (reviewer
# item 83, same pattern as MCP isError). The marker distinguishes
# the SDK's error string from a tool legitimately returning the
# same text. A custom failure_error_function sets no marker and
# its string is indistinguishable from a real return value, so
# that configuration still records success — documented in
# docs/API.md.
#
# Older SDK versions (<0.23, still resolved in some environments)
# set no marker and return a longer default string including the
# exception text. When the marker attribute is absent entirely,
# fall back to matching the known default strings across SDK
# versions. On marker-capable SDKs the marker alone decides, so a
# tool legitimately returning the default text still records
# success there; on old SDKs that exact return is indistinguishable
# and records failure (fail-closed).
_SDK_DEFAULT_FAILURE_ATTR = "_function_tool_default_failure_handled"
_SDK_DEFAULT_FAILURE_TEXTS = (
    "An error occurred while running the tool.",
    "An error occurred while running the tool. Please try again.",
)
_SDK_DEFAULT_FAILURE_PREFIX = (
    "An error occurred while running the tool. Please try again. Error: "
)


def _sdk_sets_failure_marker() -> bool:
    try:
        from agents import tool as _sdk_tool
    except Exception:
        return False
    return hasattr(_sdk_tool, "_DEFAULT_FAILURE_HANDLED_ATTR") or hasattr(
        _sdk_tool, "_consume_function_tool_default_failure"
    )


def _is_sdk_default_failure(ctx: Any, result: Any) -> bool:
    if getattr(ctx, _SDK_DEFAULT_FAILURE_ATTR, False):
        return True
    if _sdk_sets_failure_marker() or not isinstance(result, str):
        return False
    return result in _SDK_DEFAULT_FAILURE_TEXTS or result.startswith(
        _SDK_DEFAULT_FAILURE_PREFIX
    )


def govern_tools(
    tools: list[Any],
    allowed_tools: list[str] | _AllowAllTools | None = None,
    harness: Harness | None = None,
    approval_callback: Callable[[ApprovalRequest], bool | ApprovalDecision] | None = None,
    budget: BudgetTracker | None = None,
    estimated_cost_usd: float = 0.0,
    approval_gate: HumanApprovalGate | None = None,
    tracer: AirframeTracer | Literal[False] | None = None,
    trace: bool | AirframeTracer | None = None,
    audit_policy: AuditPolicy | None = None,
    amount_arguments: Mapping[str, str | Iterable[str]] | None = None,
    unclassified_numeric: UnclassifiedNumericPolicy | None = None,
) -> list[Any]:
    """Return governed copies of OpenAI Agents SDK function tools.

    Denied calls never execute the underlying tool; the agent receives a
    ``DENIED by Airframe governance: ...`` tool result instead.
    """
    try:
        from agents.tool import FunctionTool
    except ImportError as exc:
        raise ImportError(_INSTALL_HINT) from exc

    if harness is None:
        if allowed_tools is None:
            raise ValueError("allowed_tools is required (or pass harness=)")
        harness = Harness(
            allowed_tools=allowed_tools,
            approval_gate=approval_gate,
            approval_callback=approval_callback or (lambda _action: False),
            budget=budget,
            estimated_cost_usd=estimated_cost_usd,
            trace=resolve_adapter_trace(trace, tracer),
            audit_policy=(
                audit_policy if audit_policy is not None
                else "fail_closed"
            ),
            amount_arguments=amount_arguments,
            unclassified_numeric=unclassified_numeric,
        )

    else:
        warn_ignored_adapter_kwargs(
            harness, allowed_tools=allowed_tools,
            approval_callback=approval_callback, budget=budget,
            estimated_cost_usd=estimated_cost_usd,
            approval_gate=approval_gate, tracer=tracer, trace=trace,
            audit_policy=audit_policy,
            amount_arguments=amount_arguments,
            unclassified_numeric=unclassified_numeric,
        )
    def make_governed(tool: Any) -> Any:
        original_invoke = tool.on_invoke_tool

        async def _forward(**kwargs: Any) -> Any:
            ctx = _current_ctx.get()
            # A reused context must not carry a previous call's
            # failure marker into this one.
            try:
                setattr(ctx, _SDK_DEFAULT_FAILURE_ATTR, False)
            except Exception:
                pass
            result = await original_invoke(ctx, safe_json_dumps(kwargs))
            if _is_sdk_default_failure(ctx, result):
                raise _ExecutedResultFailure(
                    f"OpenAI Agents tool '{tool.name}' failed "
                    f"(SDK returned its default error result)",
                    output=result,
                )
            return result

        harness.registry.register(_forward, name=tool.name)
        known = schema_argument_names(
            getattr(tool, "params_json_schema", None)
        )
        if known is not None:
            harness._warn_rule_argument_typos(tool.name, known[0], known[1])

        async def governed_invoke(ctx: Any, input_json: str) -> Any:
            try:
                arguments = json.loads(input_json) if input_json else {}
            except ValueError:
                # JSONDecodeError, and huge-int digit-limit errors:
                # malformed input governs as empty, never crashes.
                arguments = {}
            if not isinstance(arguments, dict):
                arguments = {"value": arguments}
            token = _current_ctx.set(ctx)
            try:
                return await harness.call(tool.name, arguments)
            except (GovernanceDenied, StallDetectedError) as err:
                if err.output is not None:
                    # SDK error-as-value result, already recorded
                    # as an executed failure: return unchanged.
                    return err.output
                return denial_text(err)
            except AuditWriteError as err:
                return denial_text(err)
            finally:
                _current_ctx.reset(token)

        return FunctionTool(
            name=tool.name,
            description=tool.description,
            params_json_schema=tool.params_json_schema,
            on_invoke_tool=governed_invoke,
            strict_json_schema=getattr(tool, "strict_json_schema", True),
        )

    return [make_governed(tool) for tool in tools]
