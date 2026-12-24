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
import inspect
import logging
from collections import OrderedDict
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

#: Cap on tool names an ALLOW_ALL_TOOLS MCP session may keep
#: registered in the harness registry. Without it, an agent
#: inventing names grows the registry without bound (5,000
#: invented names = 5,000 entries, #70 round 6). The cap is an
#: LRU cache, not a hard refusal: registering a new name evicts
#: the least-recently-used idle registration, so invented names
#: cannot permanently lock out a real tool until restart (#70
#: round 7). When the server exposes ``list_tools``, names it
#: does not offer deny without consuming a slot at all.
#: Explicit allowlists are operator-sized and uncapped.
DEFAULT_MAX_REGISTERED_TOOLS = 256
_MAX_TOOL_NAME_CHARS = 512
# Bounds for trusting a server's list_tools as authoritative: a
# list larger than this is treated as unavailable (LRU fallback)
# rather than denying real tools past the bound.
_MAX_LISTED_TOOLS = 4096
_MAX_LIST_PAGES = 100

logger = logging.getLogger("airframe")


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

    def _lru_state(
        self,
    ) -> tuple[OrderedDict[str, None], dict[str, int]]:
        """Shared (per-harness) LRU registrations + in-flight counts."""
        registered = getattr(self._harness, "_mcp_registered_names", None)
        if not isinstance(registered, OrderedDict):
            registered = OrderedDict(
                (name, None) for name in (registered or ())
            )
            self._harness._mcp_registered_names = registered  # type: ignore[attr-defined]
        inflight = getattr(self._harness, "_mcp_inflight", None)
        if not isinstance(inflight, dict):
            inflight = {}
            self._harness._mcp_inflight = inflight  # type: ignore[attr-defined]
        return registered, inflight

    def _trim_lru(self, protected: str | None = None) -> None:
        """Evict least-recently-used idle registrations past the cap.

        In-flight names are never evicted (their call is about to
        look them up); if every registration is in flight the cap
        is exceeded temporarily and trimmed as calls complete —
        the bound is on idle registrations, so invented names
        cannot lock out a real tool (#70 round 7).
        """
        registered, inflight = self._lru_state()
        while len(registered) > self._max_registered_tools:
            victim = next(
                (
                    name for name in registered
                    if name != protected and not inflight.get(name)
                ),
                None,
            )
            if victim is None:
                return
            del registered[victim]
            self._harness.registry.unregister(victim)

    async def _server_tool_names(self) -> set[str] | None:
        """Authoritative tool names from ``list_tools``, or None.

        None means unavailable/untrustworthy (no ``list_tools``,
        it raised, malformed or oversized/paginated beyond
        bounds): the caller falls back to LRU registration under
        ALLOW_ALL. A returned set — even empty — is authoritative:
        names outside it deny without consuming a registration
        slot or reaching the server (#70 round 7).
        """
        list_tools = getattr(self._session, "list_tools", None)
        if not callable(list_tools):
            return None
        try:
            params = inspect.signature(list_tools).parameters
            accepts_cursor = "cursor" in params or any(
                param.kind is inspect.Parameter.VAR_KEYWORD
                for param in params.values()
            )
        except (TypeError, ValueError):
            accepts_cursor = True
        names: set[str] = set()
        cursor: Any = None
        seen_cursors: set[Any] = set()
        for _page in range(_MAX_LIST_PAGES):
            try:
                result = (
                    list_tools(cursor=cursor)
                    if accepts_cursor and cursor is not None
                    else list_tools()
                )
                if inspect.isawaitable(result):
                    result = await result
            except Exception as err:
                if not getattr(self, "_list_tools_warned", False):
                    self._list_tools_warned = True
                    logger.warning(
                        "MCP list_tools failed (%s: %s); falling "
                        "back to LRU registration under ALLOW_ALL",
                        type(err).__name__, err,
                    )
                return None
            if isinstance(result, dict):
                tools = result.get("tools")
                cursor = result.get("nextCursor") or result.get(
                    "next_cursor"
                )
            elif isinstance(result, (list, tuple, set, frozenset)):
                tools = result
                cursor = None
            else:
                tools = getattr(result, "tools", None)
                cursor = getattr(result, "nextCursor", None) or getattr(
                    result, "next_cursor", None
                )
            if not isinstance(tools, (list, tuple, set, frozenset)):
                return None
            for item in tools:
                tool_name: Any
                if isinstance(item, str):
                    tool_name = item
                elif isinstance(item, dict):
                    tool_name = item.get("name")
                else:
                    tool_name = getattr(item, "name", None)
                if not isinstance(tool_name, str) or not tool_name.strip():
                    return None  # malformed list: not authoritative
                names.add(tool_name)
                if len(names) > _MAX_LISTED_TOOLS:
                    return None
            if not cursor:
                return names
            if cursor in seen_cursors:
                return None
            seen_cursors.add(cursor)
            if not accepts_cursor:
                return None  # paginated but cannot follow: partial
        return None  # too many pages: partial list, not authoritative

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
        # cannot grow the registry. Non-allowlisted calls are
        # denied by the pipeline without registration. Under
        # ALLOW_ALL, names the server does not offer (per
        # list_tools, when available) deny without consuming a
        # slot, and registrations are an LRU cache bounded by
        # max_registered_tools (shared across sessions on this
        # harness): invented names evict each other, never
        # permanently lock out a real tool (#70 round 7).
        mcp_managed = self._allowed is None
        registered, inflight = self._lru_state()
        if mcp_managed and name not in registered:
            offered = await self._server_tool_names()
            if offered is not None and name not in offered:
                return self._denial_result(GovernanceDenied(
                    f"MCP server does not offer tool '{name}'",
                    kind=DenialReason.TOOL_NOT_FOUND,
                    tool=name, arguments=args,
                ))
        if (mcp_managed or name in (self._allowed or ())) \
                and name not in self._harness.registry:
            self._harness.registry.register(_forward, name=name)
            if mcp_managed:
                registered[name] = None
                self._trim_lru(protected=name)
        elif mcp_managed and name in registered:
            registered.move_to_end(name)
        if args:
            # The **kwargs forwarder hides real parameters; warn on
            # rule arguments absent from the observed payload.
            known_names, known_paths = payload_argument_names(args)
            self._harness._warn_rule_argument_typos(
                name, known_names, known_paths, observed=True
            )
        pinned = mcp_managed and name in registered
        if pinned:
            inflight[name] = inflight.get(name, 0) + 1
        try:
            return await self._harness.call(name, args)
        except (GovernanceDenied, AuditWriteError, StallDetectedError) as err:
            return self._denial_result(err)
        finally:
            if pinned:
                remaining = inflight.get(name, 1) - 1
                if remaining > 0:
                    inflight[name] = remaining
                else:
                    inflight.pop(name, None)
                self._trim_lru()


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
