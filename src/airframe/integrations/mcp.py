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

import copy as _copy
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
from airframe.governance.errors import _AllowAllTools, validate_str_collection
from airframe.harness import (
    GovernanceDenied,
    Harness,
    denial_is_error,
    denial_text,
    payload_argument_names,
    resolve_adapter_trace,
    warn_ignored_adapter_kwargs,
)
from airframe.telemetry import AirframeTracer


class GovernedMCPSession:
    """Wraps an MCP ClientSession with Airframe governance."""

    def __init__(self, session: Any, harness: Harness,
                 allowed_tools: list[str] | _AllowAllTools | None = None) -> None:
        self._session = session
        self._harness = harness
        # ALLOW_ALL_TOOLS: register any name the server is asked
        # for (the harness allowlist is the gate); a bare sentinel
        # used to crash validate_str_collection (#70).
        self._allowed = (
            None
            if allowed_tools is None
            or isinstance(allowed_tools, _AllowAllTools)
            else set(validate_str_collection(allowed_tools, "allowed_tools"))
        )

    def __getattr__(self, item: str) -> Any:
        # Private/dunder lookups never delegate: copy/pickle probe
        # for __deepcopy__/__getstate__/... on partially-built
        # objects, and delegating ``_session`` itself recursed
        # forever when it was not set yet.
        if item.startswith("_"):
            raise AttributeError(item)
        try:
            session = object.__getattribute__(self, "_session")
        except AttributeError:
            raise AttributeError(item) from None
        return getattr(session, item)

    def __copy__(self) -> GovernedMCPSession:
        cls = type(self)
        clone = cls.__new__(cls)
        state = dict(self.__dict__)
        if isinstance(state.get("_allowed"), set):
            state["_allowed"] = set(state["_allowed"])
        clone.__dict__.update(state)
        return clone

    def __deepcopy__(self, memo: dict[int, Any]) -> GovernedMCPSession:
        cls = type(self)
        clone = cls.__new__(cls)
        memo[id(self)] = clone
        clone.__dict__.update(_copy.deepcopy(self.__dict__, memo))
        return clone

    def __getstate__(self) -> dict[str, Any]:
        state = dict(self.__dict__)
        if isinstance(state.get("_allowed"), set):
            state["_allowed"] = set(state["_allowed"])
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        self.__dict__.update(state)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        args = dict(arguments or {})

        async def _forward(**kwargs: Any) -> Any:
            return await self._session.call_tool(name, kwargs)

        # Only allowlisted names are registered: unknown-name spam
        # cannot grow the registry. Non-allowlisted calls are denied
        # by the pipeline without registration.
        if (self._allowed is None or name in self._allowed) and name not in self._harness.registry:
            self._harness.registry.register(_forward, name=name)
        if args:
            # The **kwargs forwarder hides real parameters; warn on
            # rule arguments absent from the observed payload.
            known_names, known_paths = payload_argument_names(args)
            self._harness._warn_rule_argument_typos(
                name, known_names, known_paths, observed=True
            )
        try:
            return await self._harness.call(name, args)
        except (GovernanceDenied, AuditWriteError, StallDetectedError) as err:
            text = denial_text(err)
            is_error = denial_is_error(err)
            try:
                from mcp.types import CallToolResult, TextContent

                # is_error/isError kwarg name varies by SDK version.
                return CallToolResult.model_validate(
                    {"isError": is_error,
                     "content": [TextContent(type="text", text=text)]}
                )
            except ImportError:
                return {"isError": is_error,
                        "content": [{"type": "text", "text": text}]}


def govern_mcp_session(
    session: Any,
    allowed_tools: list[str] | _AllowAllTools | None = None,
    harness: Harness | None = None,
    approval_gate: HumanApprovalGate | None = None,
    approval_callback: Callable[[ApprovalRequest], bool | ApprovalDecision] | None = None,
    budget: BudgetTracker | None = None,
    estimated_cost_usd: float = 0.0,
    tracer: AirframeTracer | Literal[False] | None = None,
    trace: bool | AirframeTracer | None = None,
    audit_policy: AuditPolicy | None = None,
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
            audit_policy=audit_policy or "fail_closed",
        )
    else:
        warn_ignored_adapter_kwargs(
            harness, allowed_tools=allowed_tools,
            approval_callback=approval_callback, budget=budget,
            estimated_cost_usd=estimated_cost_usd,
            approval_gate=approval_gate, tracer=tracer, trace=trace,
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
