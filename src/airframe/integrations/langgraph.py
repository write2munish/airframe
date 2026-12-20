"""Mount Airframe governance on LangChain / LangGraph tools.

Install with ``pip install airframe-harness[langgraph]``. Wrap the tools
you would hand to a LangGraph ``ToolNode``; every call then passes the
same allowlist / approval / budget governance as a native Airframe tool,
before execution, with denials returned to the agent as tool results.

    from airframe.integrations.langgraph import govern_tools

    tools = govern_tools(
        [get_balance, refund_payment],
        allowed_tools=["get_balance"],
        approval_callback=lambda action: False,
    )
    # hand `tools` to ToolNode / bind_tools as usual
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from airframe.governance import (
    ApprovalRejectedError,
    BudgetExceededError,
    BudgetTracker,
    HumanApprovalGate,
)
from airframe.tools import ToolRegistry, ToolRunner

_INSTALL_HINT = (
    "LangGraph integration requires the optional extra: "
    "pip install 'airframe-harness[langgraph]'"
)


def govern_tools(
    tools: list[Any],
    allowed_tools: list[str],
    approval_callback: Callable[[str], bool] | None = None,
    budget: BudgetTracker | None = None,
    estimated_cost_usd: float = 0.0,
) -> list[Any]:
    """Return governed copies of LangChain tools, same names and schemas.

    Denied calls never execute the underlying tool; the agent receives a
    ``DENIED by Airframe governance: ...`` tool result instead.
    """
    try:
        from langchain_core.tools import StructuredTool
    except ImportError as exc:
        raise ImportError(_INSTALL_HINT) from exc

    registry = ToolRegistry()
    for tool in tools:
        func = getattr(tool, "func", None) or getattr(tool, "_run", None)
        if func is None:
            raise TypeError(f"Cannot govern tool {tool!r}: no callable found")
        registry.register(func, name=tool.name)

    runner = ToolRunner(
        registry=registry,
        allowed_tools=allowed_tools,
        approval_gate=HumanApprovalGate(),
        approval_callback=approval_callback or (lambda _action: False),
    )

    def make_governed(tool: Any) -> Any:
        async def governed_async(**kwargs: Any) -> Any:
            reservation = None
            if budget is not None and estimated_cost_usd > 0:
                try:
                    reservation = budget.reserve(
                        estimated_cost_usd=estimated_cost_usd,
                        label=f"langgraph tool {tool.name}",
                    )
                except BudgetExceededError as err:
                    return f"DENIED by Airframe governance: {err}"
            try:
                result = await runner.execute(tool.name, kwargs)
            except ApprovalRejectedError as err:
                if budget is not None:
                    budget.refund(reservation)
                return f"DENIED by Airframe governance: {err}"
            if not result.success:
                if budget is not None:
                    budget.refund(reservation)
                return f"DENIED by Airframe governance: {result.error}"
            if budget is not None and reservation is not None:
                budget.reconcile(
                    reservation, input_tokens=0, output_tokens=0,
                    cost_usd=estimated_cost_usd,
                )
            return result.output

        def governed(**kwargs: Any) -> Any:
            return asyncio.run(governed_async(**kwargs))

        return StructuredTool.from_function(
            func=governed,
            coroutine=governed_async,
            name=tool.name,
            description=tool.description,
            args_schema=tool.args_schema,
        )

    return [make_governed(tool) for tool in tools]
