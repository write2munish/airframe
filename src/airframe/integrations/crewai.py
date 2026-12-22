"""Mount Airframe governance on CrewAI tools.

Install with ``pip install airframe-harness[crewai]``. Wrap the tools
you would hand to a CrewAI ``Agent``; every call then passes the same
allowlist / approval / budget governance as a native Airframe tool,
before execution, with denials returned to the agent as tool results.

    from airframe.integrations.crewai import govern_tools

    tools = govern_tools(
        [get_balance, refund_payment],
        allowed_tools=["get_balance"],
        approval_callback=lambda action: False,
    )
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from airframe.governance import ApprovalDecision, BudgetTracker, HumanApprovalGate
from airframe.harness import GovernanceDenied, Harness
from airframe.telemetry import AirframeTracer

_INSTALL_HINT = (
    "CrewAI integration requires the optional extra: "
    "pip install 'airframe-harness[crewai]'"
)


def govern_tools(
    tools: list[Any],
    allowed_tools: list[str],
    approval_callback: Callable[[str], bool | ApprovalDecision] | None = None,
    budget: BudgetTracker | None = None,
    estimated_cost_usd: float = 0.0,
    approval_gate: HumanApprovalGate | None = None,
    tracer: AirframeTracer | None = None,
) -> list[Any]:
    """Return governed copies of CrewAI tools, same names and schemas.

    Denied calls never execute the underlying tool; the agent receives a
    ``DENIED by Airframe governance: ...`` tool result instead.
    """
    try:
        from crewai.tools import BaseTool
    except ImportError as exc:
        raise ImportError(_INSTALL_HINT) from exc

    harness = Harness(
        allowed_tools=allowed_tools,
        approval_gate=approval_gate,
        approval_callback=approval_callback or (lambda _action: False),
        budget=budget,
        estimated_cost_usd=estimated_cost_usd,
        tracer=tracer,
    )
    for tool in tools:
        harness.registry.register(tool._run, name=tool.name)

    def make_governed(tool: Any) -> Any:
        class GovernedTool(BaseTool):
            name: str = tool.name
            description: str = tool.description
            args_schema: Any = tool.args_schema

            def _run(self, **kwargs: Any) -> Any:
                async def _call() -> Any:
                    try:
                        return await harness.call(tool.name, kwargs)
                    except GovernanceDenied as err:
                        return f"DENIED by Airframe governance: {err}"

                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    return asyncio.run(_call())
                # Inside a running loop: run governance on a helper thread
                # loop so we never crash with "asyncio.run() in loop".
                import threading

                result: dict[str, Any] = {}

                def _thread() -> None:
                    result["value"] = asyncio.run(_call())

                thread = threading.Thread(target=_thread)
                thread.start()
                thread.join()
                return result["value"]

        return GovernedTool()

    return [make_governed(tool) for tool in tools]
