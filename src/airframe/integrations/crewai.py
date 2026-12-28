"""Mount Airframe governance on CrewAI tools.

Install with ``pip install airframe-harness[crewai]``. Wrap the tools
you would hand to a CrewAI ``Agent``; every call then passes the same
allowlist / approval / budget governance as a native Airframe tool,
before execution, with denials returned to the agent as tool results.

    from airframe.integrations.crewai import govern_tools

    tools = govern_tools(
        [get_balance, refund_payment],
        allowed_tools=["get_balance"],
        approval_callback=lambda request: False,
    )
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
    "CrewAI integration requires the optional extra: "
    "pip install 'airframe-harness[crewai]'"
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
    """Return governed copies of CrewAI tools, same names and schemas.

    Denied calls never execute the underlying tool; the agent receives a
    ``DENIED by Airframe governance: ...`` tool result instead.
    """
    try:
        from crewai.tools import BaseTool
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
    gov = harness
    for tool in tools:
        gov.registry.register(tool._run, name=tool.name)
        known = model_argument_names(
            getattr(tool, "args_schema", None)
        ) or schema_argument_names(getattr(tool, "args_schema", None))
        if known is not None:
            gov._warn_rule_argument_typos(tool.name, known[0], known[1])

    def make_governed(tool: Any) -> Any:
        class GovernedTool(BaseTool):
            name: str = tool.name
            description: str = tool.description
            args_schema: Any = tool.args_schema

            async def _arun(self, **kwargs: Any) -> Any:
                # Async path: never blocks the event loop.
                try:
                    return await gov.call(tool.name, kwargs)
                except (GovernanceDenied, AuditWriteError, StallDetectedError) as err:
                    return denial_text(err)

            def _run(self, **kwargs: Any) -> Any:
                # Sync CrewAI entry point; blocks its caller by
                # contract — prefer _arun in async code.
                return run_sync(lambda: self._arun(**kwargs))

        return GovernedTool()

    return [make_governed(tool) for tool in tools]
