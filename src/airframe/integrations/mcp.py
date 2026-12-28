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

import asyncio
import copy as _copy
import inspect
import logging
import math
import time
from collections import OrderedDict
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
    DenialReason,
    _AllowAllTools,
    _ExecutedResultFailure,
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
#: How long a ``list_tools`` result is trusted under ALLOW_ALL
#: (#70 item 80). Without a cache, every invented name refetched
#: the full listing — 20 invented names against a 100-page server
#: meant 2,000 page requests. Names the server does not offer
#: are negative-cached for the TTL and miss-triggered refreshes
#: are rate-limited per session (#84 item 2): at normal agent
#: pacing (a name every couple of seconds) the old 1s cooldown
#: still refetched the full listing on every call. A newly added
#: real tool that was previously missed is denied until the
#: negative entry expires; call
#: ``GovernedMCPSession.invalidate_list_tools_cache()`` on a
#: tools/list_changed notification to refresh immediately.
#: ``list_tools_cache_ttl_seconds=0`` disables caching.
DEFAULT_LIST_TOOLS_CACHE_TTL_SECONDS = 30.0
_LIST_TOOLS_MISS_REFRESH_SECONDS = 10.0
_LIST_TOOLS_FAILURE_CACHE_SECONDS = 1.0
# Bound on negative-cached invented names (LRU-evicted): the
# negative cache must not become the unbounded registry it
# replaced.
_MAX_NEGATIVE_TOOL_NAMES = 4096

logger = logging.getLogger("airframe")


def _result_is_error(result: Any) -> bool:
    """True when an MCP result reports tool failure as a value.

    MCP tools do not raise for tool-level failures: the server
    returns ``isError=true`` (``is_error`` on SDK objects) in a
    normal result. Returning that value through the pipeline
    recorded a success — ALLOW span, budget reconciled, stall
    streak reset (reviewer item 83). Strictly ``True``: the spec
    type is boolean, and a truthy string like ``"false"`` in a
    benign payload must not flip a success into a failure.
    """
    if isinstance(result, dict):
        return result.get("isError") is True or (
            result.get("is_error") is True
        )
    for attr in ("isError", "is_error"):
        try:
            if getattr(result, attr, None) is True:
                return True
        except Exception:
            continue  # a hostile property must not crash the call
    return False


class GovernedMCPSession:
    """Wraps an MCP ClientSession with Airframe governance."""

    def __init__(self, session: Any, harness: Harness,
                 allowed_tools: list[str] | _AllowAllTools | None = None,
                 max_registered_tools: int = DEFAULT_MAX_REGISTERED_TOOLS,
                 list_tools_cache_ttl_seconds: float = (
                     DEFAULT_LIST_TOOLS_CACHE_TTL_SECONDS
                 ),
                 _clock: Callable[[], float] = time.monotonic,
                 ) -> None:
        if (
            isinstance(max_registered_tools, bool)
            or not isinstance(max_registered_tools, int)
            or max_registered_tools < 1
        ):
            raise ValueError("max_registered_tools must be an integer >= 1")
        if (
            isinstance(list_tools_cache_ttl_seconds, bool)
            or not isinstance(list_tools_cache_ttl_seconds, (int, float))
            or not math.isfinite(list_tools_cache_ttl_seconds)
            or list_tools_cache_ttl_seconds < 0
        ):
            raise ValueError(
                "list_tools_cache_ttl_seconds must be a finite number "
                ">= 0 (0 disables the cache)"
            )
        if not callable(_clock):
            raise ValueError("_clock must be callable")
        self._session = session
        self._harness = harness
        self._max_registered_tools = max_registered_tools
        self._list_tools_cache_ttl = float(list_tools_cache_ttl_seconds)
        self._clock = _clock
        # (expires_at, offered names | None-for-failure) | None
        self._list_tools_cache: (
            tuple[float, frozenset[str] | None] | None
        ) = None
        self._list_tools_fetched_at: float | None = None
        # name -> negative-cache expiry (#84 item 2)
        self._negative_tool_names: OrderedDict[str, float] = OrderedDict()
        self._last_miss_refresh_at: float | None = None
        self._list_tools_lock: asyncio.Lock | None = None
        self._list_tools_generation = 0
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
        if isinstance(state.get("_negative_tool_names"), OrderedDict):
            state["_negative_tool_names"] = OrderedDict(
                state["_negative_tool_names"])
        # A lock belongs to one event-loop user; the clone gets
        # its own (created lazily) but shares the cached listing.
        if state:
            state["_list_tools_lock"] = None
        clone.__dict__.update(state)
        return clone

    def __deepcopy__(self, memo: dict[int, Any]) -> GovernedMCPSession:
        cls = type(self)
        clone = cls.__new__(cls)
        memo[id(self)] = clone
        state = {
            k: v for k, v in self.__dict__.items()
            if k != "_list_tools_lock"
        }
        clone.__dict__.update(_copy.deepcopy(state, memo))
        if state:
            clone.__dict__["_list_tools_lock"] = None
        return clone

    def __getstate__(self) -> dict[str, Any]:
        state = dict(self.__dict__)
        if isinstance(state.get("_allowed"), set):
            state["_allowed"] = set(state["_allowed"])
        if isinstance(state.get("_negative_tool_names"), OrderedDict):
            state["_negative_tool_names"] = OrderedDict(
                state["_negative_tool_names"])
        state.pop("_list_tools_lock", None)  # not picklable
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        if not state:
            return
        self.__dict__.update(state)
        # Defaults for state pickled before the cache existed.
        self.__dict__.setdefault(
            "_list_tools_cache_ttl",
            DEFAULT_LIST_TOOLS_CACHE_TTL_SECONDS)
        self.__dict__.setdefault("_clock", time.monotonic)
        self.__dict__.setdefault("_list_tools_cache", None)
        self.__dict__.setdefault("_list_tools_fetched_at", None)
        self.__dict__.setdefault("_list_tools_generation", 0)
        self.__dict__.setdefault(
            "_negative_tool_names", OrderedDict())
        self.__dict__.setdefault("_last_miss_refresh_at", None)
        self.__dict__["_list_tools_lock"] = None

    def invalidate_list_tools_cache(self) -> None:
        """Drop the cached ``list_tools`` result (#70 item 80).

        Call this when the server signals its tool list changed
        (MCP ``notifications/tools/list_changed``) so the next
        unregistered name refetches immediately instead of
        waiting out the TTL / miss-refresh cooldown.
        """
        self._list_tools_cache = None
        self._list_tools_fetched_at = None
        # Negative entries and the miss-refresh rate limit go
        # too: list_changed means a previously missed name may
        # now be real (#84 item 2).
        negative = getattr(self, "_negative_tool_names", None)
        if isinstance(negative, OrderedDict):
            negative.clear()
        self._last_miss_refresh_at = None
        # A fetch already in flight must not repopulate the
        # cache with a pre-change listing when it lands.
        self._list_tools_generation = (
            getattr(self, "_list_tools_generation", 0) + 1)

    def _denial_result(self, err: BaseException) -> Any:
        text = denial_text(err)
        is_error = denial_is_error(err)
        try:
            from mcp.types import CallToolResult, TextContent

            # is_error/isError field name varies by SDK version:
            # newer SDKs renamed the attribute to is_error, and
            # model_validate may not accept the other spelling
            # as an alias, silently dropping the flag. Use
            # whichever field this SDK actually declares.
            fields = getattr(CallToolResult, "model_fields", {})
            error_key = "is_error" if "is_error" in fields else "isError"
            return CallToolResult.model_validate(
                {error_key: is_error,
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

    def _negative_cache(self) -> OrderedDict[str, float]:
        negative = getattr(self, "_negative_tool_names", None)
        if not isinstance(negative, OrderedDict):
            negative = OrderedDict()
            self._negative_tool_names = negative
        return negative

    def _remember_negative(self, name: str, expires_at: float) -> None:
        negative = self._negative_cache()
        negative[name] = expires_at
        negative.move_to_end(name)
        while len(negative) > _MAX_NEGATIVE_TOOL_NAMES:
            negative.popitem(last=False)

    async def _server_tool_names(
        self, requested: str | None = None
    ) -> frozenset[str] | None:
        """Authoritative tool names from ``list_tools``, or None.

        Cached for ``list_tools_cache_ttl_seconds`` (#70 item 80):
        invented-name floods must not refetch a paginated listing
        per name. A name the server does not offer is
        negative-cached for the TTL, and miss-triggered refreshes
        are rate-limited per session (#84 item 2) — invented
        names arriving every couple of seconds deny from cache
        instead of refetching a 100-page listing each time. A
        newly added real tool that was previously missed is
        denied until its negative entry expires or
        ``invalidate_list_tools_cache()`` is called (the
        tools/list_changed path). Failures are cached only
        briefly, then retried; while a failure is cached the
        caller falls back to LRU registration, so real tools are
        not denied, and failures never negative-cache a name.
        """
        ttl = self._list_tools_cache_ttl
        if ttl <= 0:
            return await self._fetch_server_tool_names()
        clock = self._clock
        lock = self._list_tools_lock
        if lock is None:
            lock = asyncio.Lock()
            self._list_tools_lock = lock
        # The lock dedupes concurrent fetches: a parallel flood
        # waits for the first listing, then reads the cache.
        async with lock:
            now = clock()
            negative = self._negative_cache()
            if requested is not None:
                expiry = negative.get(requested)
                if expiry is not None:
                    if now < expiry:
                        negative.move_to_end(requested)
                        # Authoritative miss for this name: the
                        # caller denies without a refetch.
                        return frozenset()
                    del negative[requested]
            cache = self._list_tools_cache
            miss_refresh = False
            if cache is not None and now < cache[0]:
                offered = cache[1]
                if offered is None:
                    return None  # recent failure: LRU fallback
                if requested is None or requested in offered:
                    return offered
                # Miss against a valid listing. Refresh at most
                # once per rate-limit window per session; other
                # misses deny from cache and negative-cache.
                window = min(_LIST_TOOLS_MISS_REFRESH_SECONDS, ttl)
                last = getattr(self, "_last_miss_refresh_at", None)
                fetched_at = self._list_tools_fetched_at
                baseline = max(
                    t for t in (last, fetched_at) if t is not None
                ) if (last is not None or fetched_at is not None) else None
                if baseline is not None and now - baseline < window:
                    self._remember_negative(requested, now + ttl)
                    return offered
                miss_refresh = True
            generation = self._list_tools_generation
            offered = await self._fetch_server_tool_names()
            fetched_at = clock()
            if generation != self._list_tools_generation:
                return offered  # invalidated mid-fetch: do not cache
            self._list_tools_fetched_at = fetched_at
            if offered is None:
                # No list_tools at all is cheap to recheck and
                # must not mask a session gaining one; only
                # cache failures of an existing list_tools.
                if callable(getattr(self._session, "list_tools", None)):
                    self._list_tools_cache = (
                        fetched_at + min(
                            _LIST_TOOLS_FAILURE_CACHE_SECONDS, ttl),
                        None,
                    )
                else:
                    self._list_tools_cache = None
            else:
                self._list_tools_cache = (fetched_at + ttl, offered)
                # Names now offered are no longer negative.
                for name in list(negative):
                    if name in offered:
                        del negative[name]
                if requested is not None and requested not in offered:
                    self._remember_negative(
                        requested, fetched_at + ttl)
                    # A fetch that ends in a miss starts the
                    # rate-limit window, whether it was the
                    # first fetch or a miss-triggered refresh:
                    # the next invented name seconds later must
                    # not refetch the whole listing.
                    self._last_miss_refresh_at = fetched_at
                elif miss_refresh:
                    self._last_miss_refresh_at = fetched_at
            return offered

    async def _fetch_server_tool_names(self) -> frozenset[str] | None:
        """One uncached ``list_tools`` fetch, or None.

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
                return frozenset(names)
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
            result = await self._session.call_tool(name, kwargs)
            if _result_is_error(result):
                # Executed failure reported as a value: raise so
                # the pipeline records ERROR / books the estimate
                # / counts the breaker, carrying the result so
                # call_tool returns it unchanged (item 83). The
                # message stays content-free — it lands in the
                # audit span, result content must not.
                raise _ExecutedResultFailure(
                    f"MCP tool '{name}' returned isError=true",
                    output=result,
                )
            return result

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
            offered = await self._server_tool_names(name)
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
        except (GovernanceDenied, StallDetectedError) as err:
            if err.output is not None:
                # The server's own isError result, already
                # recorded as an executed failure: return it
                # unchanged, not a rendered denial (item 83).
                return err.output
            return self._denial_result(err)
        except AuditWriteError as err:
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
    amount_arguments: Mapping[str, str | Iterable[str]] | None = None,
    unclassified_numeric: UnclassifiedNumericPolicy | None = None,
    max_registered_tools: int = DEFAULT_MAX_REGISTERED_TOOLS,
    list_tools_cache_ttl_seconds: float = (
        DEFAULT_LIST_TOOLS_CACHE_TTL_SECONDS
    ),
    _clock: Callable[[], float] = time.monotonic,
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
    return GovernedMCPSession(
        session, harness,
        max_registered_tools=max_registered_tools,
        list_tools_cache_ttl_seconds=list_tools_cache_ttl_seconds,
        _clock=_clock,
        allowed_tools=(
            allowed_tools
            if allowed_tools is not None
            else (list(harness.runner.allowed_tools)
                  if isinstance(harness.runner.allowed_tools, list) else None)
        ),
    )
