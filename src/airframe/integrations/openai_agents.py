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
from typing import Any, Callable, Literal

from airframe.governance import (
    ApprovalDecision,
    ApprovalRequest,
    AuditPolicy,
    AuditWriteError,
    BudgetTracker,
    HumanApprovalGate,
    StallDetectedError,
)
from airframe.governance.errors import _AllowAllTools, safe_json_dumps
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
        )

    else:
        warn_ignored_adapter_kwargs(
            harness, allowed_tools=allowed_tools,
            approval_callback=approval_callback, budget=budget,
            estimated_cost_usd=estimated_cost_usd,
            approval_gate=approval_gate, tracer=tracer, trace=trace,
            audit_policy=audit_policy,
        )
    def make_governed(tool: Any) -> Any:
        original_invoke = tool.on_invoke_tool

        async def _forward(**kwargs: Any) -> Any:
            return await original_invoke(_current_ctx.get(), safe_json_dumps(kwargs))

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
            except (GovernanceDenied, AuditWriteError, StallDetectedError) as err:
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
