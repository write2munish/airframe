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
from airframe.governance.errors import (
    DenialReason,
    _AllowAllTools,
    validate_str_collection,
)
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

#: Cap on tool names an ALLOW_ALL_TOOLS MCP session may register
#: into the harness registry. Without it, an agent inventing names
#: grows the registry without bound (5,000 invented names = 5,000
#: entries, #70 round 6). Explicit allowlists are operator-sized
#: and uncapped; servers with more tools should pass an explicit
#: allowlist (or raise ``max_registered_tools``).
DEFAULT_MAX_REGISTERED_TOOLS = 256
_MAX_TOOL_NAME_CHARS = 512


class GovernedMCPSession:
    """Wraps an MCP ClientSession with Airframe governance."""

    def __init__(self, session: Any, harness: Harness,
                 allowed_tools: list[str] | _AllowAllTools | None = None,
                 max_registered_tools: int = DEFAULT_MAX_REGISTERED_TOOLS
                 ) -> None:
        if (
            isinstance(max_registered_tools, bool)
            or not isinstance(max_registered_tools, int)
            or max_registered_tools < 1
        ):
            raise ValueError("max_registered_tools must be an integer >= 1")
        self._session = session
        self._harness = harness
        self._max_registered_tools = max_registered_tools
        # ALLOW_ALL_TOOLS: register names the server is asked for
        # (the harness allowlist is the gate), bounded by the cap
        # above; a bare sentinel used to crash
        # validate_str_collection (#70).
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

    def _denial_result(self, err: BaseException) -> Any:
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

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        args = dict(arguments or {})
        if (
            not isinstance(name, str)
            or not name.strip()
            or len(name) > _MAX_TOOL_NAME_CHARS
            or any(ord(c) < 32 or ord(c) == 127 for c in name)
        ):
            return self._denial_result(GovernanceDenied(
                "invalid MCP tool name",
                kind=DenialReason.TOOL_NOT_FOUND,
                tool=name if isinstance(name, str) else None,
                arguments=args,
            ))

        async def _forward(**kwargs: Any) -> Any:
            return await self._session.call_tool(name, kwargs)

        # Only allowlisted names are registered: unknown-name spam
        # cannot grow the registry. Non-allowlisted calls are denied
        # by the pipeline without registration. Under ALLOW_ALL the
        # registered-name set is capped (shared across sessions on
        # this harness): invented names past the cap deny without
        # registering or forwarding.
        if (self._allowed is None or name in self._allowed) and name not in self._harness.registry:
            if self._allowed is None:
                registered = getattr(
                    self._harness, "_mcp_registered_names", None
                )
                if registered is None:
                    registered = set()
                    self._harness._mcp_registered_names = registered  # type: ignore[attr-defined]
                if len(registered) >= self._max_registered_tools:
                    return self._denial_result(GovernanceDenied(
                        f"MCP tool registration cap "
                        f"({self._max_registered_tools}) reached; "
                        f"refusing to register new tool name "
                        f"'{name}' — pass an explicit allowed_tools "
                        f"list for large servers",
                        kind=DenialReason.TOOL_NOT_FOUND,
                        tool=name, arguments=args,
                    ))
                registered.add(name)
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
            return self._denial_result(err)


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
    max_registered_tools: int = DEFAULT_MAX_REGISTERED_TOOLS,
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
    return GovernedMCPSession(
        session, harness,
        max_registered_tools=max_registered_tools,
        allowed_tools=(
            allowed_tools
            if allowed_tools is not None
            else (list(harness.runner.allowed_tools)
                  if isinstance(harness.runner.allowed_tools, list) else None)
        ),
    )
