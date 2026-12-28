"""Issue #70 round 8: list_tools caching (item 80).

Without a cache every invented name refetched the full paginated
listing (20 invented names = 2,000 page requests against a
100-page server). The cache must bound refetches without
stale-denying a newly added real tool for the whole TTL.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from airframe import ALLOW_ALL_TOOLS
from airframe.integrations.mcp import govern_mcp_session


def _text(result: Any) -> str:
    if isinstance(result, dict):
        return str(result["content"][0]["text"])
    return str(result.content[0].text)


class _PagedSession:
    """100-page list_tools; counts page requests."""

    def __init__(self, tools: list[str]) -> None:
        self.tools = tools
        self.page_requests = 0
        self.executed: list[str] = []

    async def list_tools(
        self, cursor: str | None = None
    ) -> dict[str, Any]:
        self.page_requests += 1
        page = 0 if cursor is None else int(cursor)
        result: dict[str, Any] = {
            "tools": [{"name": self.tools[0]}] if page == 0 else [],
        }
        if page < 99:
            result["nextCursor"] = str(page + 1)
        return result

    async def call_tool(self, name: str, arguments: dict) -> dict:
        self.executed.append(name)
        return {"name": name}


async def test_invented_names_do_not_refetch_listing() -> None:
    clock = [1000.0]
    session = _PagedSession(["get_balance"])
    governed = govern_mcp_session(
        session, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        _clock=lambda: clock[0])
    for i in range(20):
        result = await governed.call_tool(f"invented_{i}", {})
        assert "DENIED" in _text(result)
    # One 100-page listing total, not one per invented name.
    assert session.page_requests == 100
    assert session.executed == []
    # Real tool still works off the cached listing.
    assert await governed.call_tool("get_balance", {}) == {
        "name": "get_balance"}
    assert session.page_requests == 100


async def test_new_tool_negative_cached_until_ttl_or_invalidate() -> None:
    clock = [1000.0]

    class Simple:
        def __init__(self) -> None:
            self.tools = ["get_balance"]
            self.fetches = 0

        async def list_tools(self) -> dict[str, Any]:
            self.fetches += 1
            return {"tools": [{"name": t} for t in self.tools]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    simple = Simple()
    governed = govern_mcp_session(
        simple, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        _clock=lambda: clock[0])
    assert "DENIED" in _text(await governed.call_tool("invented", {}))
    assert simple.fetches == 1
    simple.tools.append("new_tool")
    # #84 item 2: the miss negative-caches the name for the TTL
    # (miss refreshes are rate-limited), so a just-added tool
    # that was previously missed denies until the entry expires
    # or invalidate_list_tools_cache() is called on
    # tools/list_changed.
    assert "DENIED" in _text(await governed.call_tool("new_tool", {}))
    assert simple.fetches == 1
    clock[0] += 1.1
    assert "DENIED" in _text(await governed.call_tool("new_tool", {}))
    assert simple.fetches == 1
    clock[0] += 30.0
    assert await governed.call_tool("new_tool", {}) == {
        "name": "new_tool"}
    assert simple.fetches == 2


async def test_invalidate_cache_refetches_immediately() -> None:
    clock = [1000.0]

    class Simple:
        def __init__(self) -> None:
            self.tools = ["get_balance"]
            self.fetches = 0

        async def list_tools(self) -> dict[str, Any]:
            self.fetches += 1
            return {"tools": [{"name": t} for t in self.tools]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    simple = Simple()
    governed = govern_mcp_session(
        simple, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        _clock=lambda: clock[0])
    assert "DENIED" in _text(await governed.call_tool("new_tool", {}))
    simple.tools.append("new_tool")
    governed.invalidate_list_tools_cache()
    assert await governed.call_tool("new_tool", {}) == {
        "name": "new_tool"}
    assert simple.fetches == 2


async def test_cache_ttl_expiry_refetches() -> None:
    clock = [1000.0]

    class Simple:
        def __init__(self) -> None:
            self.fetches = 0

        async def list_tools(self) -> dict[str, Any]:
            self.fetches += 1
            return {"tools": [{"name": "get_balance"}]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    simple = Simple()
    governed = govern_mcp_session(
        simple, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        list_tools_cache_ttl_seconds=10.0, _clock=lambda: clock[0])
    assert "DENIED" in _text(await governed.call_tool("invented", {}))
    clock[0] += 5  # inside TTL + miss-refresh rate limit: cached
    assert "DENIED" in _text(await governed.call_tool("invented2", {}))
    assert simple.fetches == 1
    clock[0] += 11  # past TTL: refetch
    assert "DENIED" in _text(await governed.call_tool("invented3", {}))
    assert simple.fetches == 2


async def test_list_tools_failure_cached_briefly_then_retried() -> None:
    clock = [1000.0]

    class Flaky:
        def __init__(self) -> None:
            self.fetches = 0
            self.down = True

        async def list_tools(self) -> dict[str, Any]:
            self.fetches += 1
            if self.down:
                raise RuntimeError("server down")
            return {"tools": [{"name": "get_balance"}]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    flaky = Flaky()
    governed = govern_mcp_session(
        flaky, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        _clock=lambda: clock[0])
    # Failure falls back to LRU: real tools are not denied, and
    # the failure is not refetched per name.
    for i in range(5):
        assert await governed.call_tool(f"tool_{i}", {}) == {
            "name": f"tool_{i}"}
    assert flaky.fetches == 1
    flaky.down = False
    clock[0] += 1.1  # failure cache expires: retry succeeds
    assert "DENIED" in _text(await governed.call_tool("invented", {}))
    assert flaky.fetches == 2


async def test_concurrent_invented_names_share_one_fetch() -> None:
    class Slow:
        def __init__(self) -> None:
            self.fetches = 0

        async def list_tools(self) -> dict[str, Any]:
            self.fetches += 1
            await asyncio.sleep(0.05)
            return {"tools": [{"name": "get_balance"}]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    slow = Slow()
    governed = govern_mcp_session(
        slow, allowed_tools=ALLOW_ALL_TOOLS, trace=False)
    results = await asyncio.gather(*(
        governed.call_tool(f"invented_{i}", {}) for i in range(10)))
    assert all("DENIED" in _text(r) for r in results)
    assert slow.fetches == 1


async def test_zero_ttl_disables_cache() -> None:
    class Simple:
        def __init__(self) -> None:
            self.fetches = 0

        async def list_tools(self) -> dict[str, Any]:
            self.fetches += 1
            return {"tools": [{"name": "get_balance"}]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    simple = Simple()
    governed = govern_mcp_session(
        simple, allowed_tools=ALLOW_ALL_TOOLS, trace=False,
        list_tools_cache_ttl_seconds=0)
    for i in range(3):
        assert "DENIED" in _text(
            await governed.call_tool(f"invented_{i}", {}))
    assert simple.fetches == 3


def test_invalid_cache_ttl_raises() -> None:
    class Simple:
        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {}

    for bad in (-1.0, float("nan"), float("inf"), True, "30"):
        with pytest.raises(ValueError):
            govern_mcp_session(
                Simple(), allowed_tools=ALLOW_ALL_TOOLS, trace=False,
                list_tools_cache_ttl_seconds=bad)  # type: ignore[arg-type]


async def test_invalidate_during_fetch_does_not_repopulate() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class Slow:
        def __init__(self) -> None:
            self.tools = ["get_balance"]
            self.fetches = 0

        async def list_tools(self) -> dict[str, Any]:
            self.fetches += 1
            if self.fetches == 1:
                started.set()
                await release.wait()
            return {"tools": [{"name": t} for t in self.tools]}

        async def call_tool(self, name: str, arguments: dict) -> dict:
            return {"name": name}

    slow = Slow()
    governed = govern_mcp_session(
        slow, allowed_tools=ALLOW_ALL_TOOLS, trace=False)
    pending = asyncio.create_task(governed.call_tool("invented", {}))
    await started.wait()
    slow.tools.append("new_tool")
    governed.invalidate_list_tools_cache()
    release.set()
    assert "DENIED" in _text(await pending)
    # The pre-change listing was not cached: next call refetches
    # immediately (no cooldown wait) and sees the new tool.
    assert await governed.call_tool("new_tool", {}) == {
        "name": "new_tool"}
    assert slow.fetches == 2
