"""Mount Airframe governance on LangChain / LangGraph tools.

Install with ``pip install airframe-harness[langgraph]``. Wrap the tools
you would hand to a LangGraph ``ToolNode``; every call then passes the
same allowlist / approval / budget governance as a native Airframe tool,
before execution, with denials returned to the agent as tool results.

    from airframe.integrations.langgraph import govern_tools

    tools = govern_tools(
        [get_balance, refund_payment],
        allowed_tools=["get_balance"],
        approval_callback=lambda request: False,
    )
    # hand `tools` to ToolNode / bind_tools as usual
"""

from __future__ import annotations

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
from airframe.governance.errors import _AllowAllTools
from airframe.harness import (
    GovernanceDenied,
    Harness,
    denial_text,
    model_argument_names,
    resolve_adapter_trace,
    run_sync,
    schema_argument_names,
    warn_ignored_adapter_kwargs,
)
from airframe.telemetry import AirframeTracer

_INSTALL_HINT = (
    "LangGraph integration requires the optional extra: "
    "pip install 'airframe-harness[langgraph]'"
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
    """Return governed copies of LangChain tools, same names and schemas.

    Denied calls never execute the underlying tool; the agent receives a
    ``DENIED by Airframe governance: ...`` tool result instead.
    """
    try:
        from langchain_core.tools import StructuredTool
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
    for tool in tools:
        # Async-only tools have func=None and a coroutine; registering
        # their inherited _run (which demands a config arg) breaks
        # every governed call (#61). Prefer the real callable.
        func = (
            getattr(tool, "func", None)
            or getattr(tool, "coroutine", None)
            or getattr(tool, "_run", None)
        )
        if func is None:
            raise TypeError(f"Cannot govern tool {tool!r}: no callable found")
        harness.registry.register(func, name=tool.name)
        known = model_argument_names(
            getattr(tool, "args_schema", None)
        ) or schema_argument_names(getattr(tool, "args_schema", None))
        if known is not None:
            harness._warn_rule_argument_typos(tool.name, known[0], known[1])

    def make_governed(tool: Any) -> Any:
        async def governed_async(**kwargs: Any) -> Any:
            try:
                return await harness.call(tool.name, kwargs)
            except (GovernanceDenied, AuditWriteError, StallDetectedError) as err:
                return denial_text(err)

        def governed(**kwargs: Any) -> Any:
            return run_sync(lambda: governed_async(**kwargs))

        return StructuredTool.from_function(
            func=governed,
            coroutine=governed_async,
            name=tool.name,
            description=tool.description,
            args_schema=tool.args_schema,
        )

    return [make_governed(tool) for tool in tools]
