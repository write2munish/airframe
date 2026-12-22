"""Shared governance pipeline: one audited path for every adapter.

reserve -> allowlist -> approval -> execute -> reconcile/refund -> trace

LangGraph, MCP and future adapters wrap their tools with a Harness
instead of re-implementing governance per framework.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
from typing import Any, Callable

from airframe.governance import (
    ApprovalDecision,
    ApprovalRejectedError,
    BudgetExceededError,
    BudgetTracker,
    HumanApprovalGate,
)
from airframe.telemetry import AirframeTracer
from airframe.tools import ToolRegistry, ToolRunner


class GovernanceDenied(Exception):
    """A governed call was denied before execution; reason in message."""


class Harness:
    """Govern any callable tools through one pipeline.

    >>> harness = Harness(allowed_tools=["get_balance"],
    ...                   approval_callback=lambda action: False,
    ...                   budget=BudgetTracker(max_cost_usd=1.00),
    ...                   estimated_cost_usd=0.05)
    >>> governed = harness.wrap(get_balance)
    """

    def __init__(
        self,
        allowed_tools: list[str] | None = None,
        approval_gate: HumanApprovalGate | None = None,
        approval_callback: Callable[[str], bool | ApprovalDecision] | None = None,
        budget: BudgetTracker | None = None,
        estimated_cost_usd: float = 0.0,
        tracer: AirframeTracer | None = None,
    ) -> None:
        self.registry = ToolRegistry()
        self.runner = ToolRunner(
            registry=self.registry,
            allowed_tools=allowed_tools,
            approval_gate=approval_gate,
            approval_callback=approval_callback,
            tracer=tracer,
        )
        self.budget = budget
        if budget is not None and tracer is not None and budget.tracer is None:
            # So reservation-expiry events land in the same audit trace.
            budget.tracer = tracer
        self.estimated_cost_usd = estimated_cost_usd

    async def call(self, name: str, arguments: dict[str, Any]) -> Any:
        """Execute a registered tool through the full pipeline."""
        reservation = None
        if self.budget is not None and self.estimated_cost_usd > 0:
            try:
                reservation = self.budget.reserve(
                    estimated_cost_usd=self.estimated_cost_usd,
                    label=f"tool {name}",
                )
            except BudgetExceededError as err:
                tracer = self.runner.tracer
                if tracer is not None:
                    with tracer.start_span(
                        f"tool:{name}", kind="tool", attributes={"tool": name}
                    ) as span:
                        span.set_attribute("decision", "DENY")
                        span.set_attribute("reason", str(err))
                raise GovernanceDenied(str(err)) from err
        def renew_reservation() -> None:
            # Approval may outlive the hold's TTL; re-validate (or
            # re-reserve) immediately before execution so an expired
            # hold denies before the side effect, not at reconcile.
            if self.budget is not None and reservation is not None:
                self.budget.renew(reservation)

        try:
            result = await self.runner.execute(
                name, arguments, pre_execute_callback=renew_reservation
            )
        except ApprovalRejectedError as err:
            if self.budget is not None:
                self.budget.refund(reservation)
            raise GovernanceDenied(str(err)) from err
        except BaseException:
            # CancelledError, StallDetectedError, anything: never leak.
            if self.budget is not None:
                self.budget.refund(reservation)
            raise
        if not result.success:
            if self.budget is not None:
                self.budget.refund(reservation)
            raise GovernanceDenied(result.error or "denied")
        if self.budget is not None and reservation is not None:
            self.budget.reconcile(
                reservation, input_tokens=0, output_tokens=0,
                cost_usd=self.estimated_cost_usd,
            )
        return result.output

    def wrap(self, func: Callable[..., Any], name: str | None = None) -> Callable[..., Any]:
        """Register and return a governed version of ``func``.

        Sync functions stay sync, async stay async. Denials raise
        GovernanceDenied before the original executes.
        """
        tool_name = name or func.__name__
        self.registry.register(func, name=tool_name)
        signature = inspect.signature(func)

        def bind(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
            bound = signature.bind_partial(*args, **kwargs)
            bound.apply_defaults()
            return dict(bound.arguments)

        if inspect.iscoroutinefunction(func):
            @functools.wraps(func)
            async def async_governed(*args: Any, **kwargs: Any) -> Any:
                return await self.call(tool_name, bind(args, kwargs))

            return async_governed

        @functools.wraps(func)
        def governed(*args: Any, **kwargs: Any) -> Any:
            return asyncio.run(self.call(tool_name, bind(args, kwargs)))

        return governed

    def govern(self, func: Callable[..., Any] | None = None, **kwargs: Any) -> Any:
        """Decorator form: ``@harness.govern``."""
        if func is not None:
            return self.wrap(func)
        return lambda f: self.wrap(f, **kwargs)
