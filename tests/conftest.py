"""Shared pytest helpers and fixtures for Airframe unit tests (#114)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from airframe import DenialReason, GovernanceDenied, Harness


class FakeClock:
    """Deterministic monotonic/epoch clock for TTL, expiry, and token tests."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def fake_clock() -> FakeClock:
    """Return a deterministic :class:`FakeClock` starting at 1000.0."""
    return FakeClock()


def make_harness(**kwargs: Any) -> Harness:
    """Build a :class:`Harness` with tracing disabled unless explicitly passed."""
    kwargs.setdefault("trace", False)
    return Harness(**kwargs)


def assert_denied_without_execution(
    fn: Callable[[], Any],
    executed: list[Any],
    *,
    reason_code: DenialReason | None = None,
) -> GovernanceDenied:
    """Assert ``fn()`` raises :class:`GovernanceDenied` before any side effect."""
    with pytest.raises(GovernanceDenied) as exc_info:
        fn()
    assert executed == [], f"Expected denial before execution, but ran: {executed!r}"
    if reason_code is not None:
        assert exc_info.value.reason_code is reason_code
    return exc_info.value
