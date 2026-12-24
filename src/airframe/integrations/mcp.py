"""Mount Airframe governance on MCP tool calls.

Works with any MCP client session exposing ``call_tool(name, arguments)``
(the official ``mcp`` SDK's ClientSession shape) — no hard dependency.
Every call passes allowlist / approval / atomic budget / audit trace
before it reaches the server; denials return an MCP-style error result
instead of executing.

    from airframe.integrations.mcp import govern_mcp_session

    governed = govern_mcp_session(session, allowed_tools=["get_balance"],
                                  approval_callback=lambda request: False)
    result = await governed.call_tool("refund_payment", {...})  # denied
"""

from __future__ import annotations

from typing import Any, Callable, Literal

from airframe.governance import (
    ApprovalDecision,
    ApprovalRequest,
    AuditPolicy,
    AuditWriteError,
    BudgetTracker,
    HumanApprovalGate,
)
from airframe.governance.errors import validate_str_collection
from airframe.harness import (
    GovernanceDenied,
    Harness,
    denial_text,
    resolve_adapter_trace,
)
from airframe.telemetry import AirframeTracer


class GovernedMCPSession:
    """Wraps an MCP ClientSession with Airframe governance."""

    def __init__(self, session: Any, harness: Harness,
                 allowed_tools: list[str] | None = None) -> None:
        self._session = session
        self._harness = harness
        self._allowed = (
            None if allowed_tools is None else set(
                validate_str_collection(allowed_tools, "allowed_tools")
            )
        )

    def __getattr__(self, item: str) -> Any:
        return getattr(self._session, item)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        args = dict(arguments or {})

        async def _forward(**kwargs: Any) -> Any:
            return await self._session.call_tool(name, kwargs)

        # Only allowlisted names are registered: unknown-name spam
        # cannot grow the registry. Non-allowlisted calls are denied
        # by the pipeline without registration.
        if (self._allowed is None or name in self._allowed) and name not in self._harness.registry:
            self._harness.registry.register(_forward, name=name)
        try:
            return await self._harness.call(name, args)
        except (GovernanceDenied, AuditWriteError) as err:
            text = denial_text(err)
            try:
                from mcp.types import CallToolResult, TextContent

                # is_error/isError kwarg name varies by SDK version.
                return CallToolResult.model_validate(
                    {"isError": True,
                     "content": [TextContent(type="text", text=text)]}
                )
            except ImportError:
                return {"isError": True,
                        "content": [{"type": "text", "text": text}]}


def govern_mcp_session(
    session: Any,
    allowed_tools: list[str] | None = None,
    harness: Harness | None = None,
    approval_gate: HumanApprovalGate | None = None,
    approval_callback: Callable[[ApprovalRequest], bool | ApprovalDecision] | None = None,
    budget: BudgetTracker | None = None,
    estimated_cost_usd: float = 0.0,
    tracer: AirframeTracer | Literal[False] | None = None,
    trace: bool | AirframeTracer | None = None,
    audit_policy: AuditPolicy = "fail_closed",
) -> GovernedMCPSession:
    """Return a governed wrapper around an MCP client session."""
    if harness is None:
        if allowed_tools is None:
            raise ValueError("allowed_tools is required (or pass harness=)")
        harness = Harness(
            allowed_tools=allowed_tools,
            approval_gate=approval_gate,
            approval_callback=approval_callback,
            budget=budget,
            estimated_cost_usd=estimated_cost_usd,
            trace=resolve_adapter_trace(trace, tracer),
            audit_policy=audit_policy,
        )
    return GovernedMCPSession(
        session, harness,
        allowed_tools=(
            allowed_tools
            if allowed_tools is not None
            else (list(harness.runner.allowed_tools)
                  if isinstance(harness.runner.allowed_tools, list) else None)
        ),
    )
