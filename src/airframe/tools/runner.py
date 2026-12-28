"""Sandboxed ToolRunner integrating ToolCallValidatorSensor, HumanApprovalGate, and StallDetector."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import logging
import time
from typing import TYPE_CHECKING, Any, Callable

from pydantic import BaseModel

from airframe.governance import (
    ApprovalDecision,
    ApprovalRejectedError,
    ApprovalRequest,
    AuditWriteError,
    BudgetExceededError,
    DenialReason,
    HumanApprovalGate,
    NoSideEffectError,
    StallDetectedError,
    StallDetector,
)
from airframe.governance.errors import (
    AuditPolicy,
    _AllowAllTools,
    _ExecutedResultFailure,
    format_validation_error,
    redact_argument_values,
    safe_json_dumps,
    validate_audit_policy,
    validate_str_collection,
)
from airframe.sensors.tier2_semantic import ToolCallValidatorSensor
from airframe.tools.registry import (
    ToolNotFoundError,
    ToolRegistry,
    run_in_daemon_thread,
)

if TYPE_CHECKING:
    from airframe.governance.call_bound import CallBoundApprovalToken
    from airframe.telemetry import AirframeTracer

logger = logging.getLogger("airframe")


class ToolExecutionResult(BaseModel):
    """Normalized execution result from ToolRunner.

    Denials carry the same ``reason_code`` vocabulary as
    ``GovernanceDenied`` — never string-match ``error``.
    """

    tool_name: str
    success: bool
    output: Any = None
    error: str | None = None
    latency_ms: float = 0.0
    reason_code: DenialReason | None = None
    arguments: dict[str, Any] = {}
    # True when the tool actually ran (success or execution error):
    # adapters must render EXECUTED, not a refusal (#70 r3).
    executed: bool = False
    # Tool attested NoSideEffectError: ran but rejected its input
    # before any side effect, so budget refunds (#70 round 7).
    no_side_effect: bool = False


class ToolRunner:
    """Executes registered tools safely with whitelist, HITL approval, and stall detection."""

    def __init__(
        self,
        registry: ToolRegistry,
        allowed_tools: list[str] | _AllowAllTools | None = None,
        approval_gate: HumanApprovalGate | None = None,
        stall_detector: StallDetector | None = None,
        approval_callback: Callable[[ApprovalRequest], bool | ApprovalDecision] | None = None,
        tracer: AirframeTracer | None = None,
        approval_required_tools: set[str] | None = None,
        audit_policy: AuditPolicy = "fail_closed",
    ) -> None:
        self._audit_policy: AuditPolicy = validate_audit_policy(
            audit_policy
        )
        self.registry = registry
        # Fail closed: None and [] both deny everything. Allow every
        # registered tool only via the explicit ALLOW_ALL_TOOLS.
        self._allowed_tools: list[str] | _AllowAllTools = []
        self.allowed_tools = allowed_tools  # validated by setter
        if approval_required_tools is None:
            self._approval_required_tools: set[str] = set()
        elif isinstance(approval_required_tools, set):
            # Keep identity: Harness adds requires_approval tools to
            # this same set after construction.
            validate_str_collection(
                approval_required_tools, "approval_required_tools"
            )
            self._approval_required_tools = approval_required_tools
        else:
            self._approval_required_tools = set(validate_str_collection(
                approval_required_tools, "approval_required_tools"
            ))
        self.approval_gate = approval_gate or HumanApprovalGate()
        self.stall_detector = stall_detector
        self.approval_callback = approval_callback
        self.tracer = tracer

    @property
    def audit_policy(self) -> AuditPolicy:
        return self._audit_policy

    @audit_policy.setter
    def audit_policy(self, value: AuditPolicy) -> None:
        # Assignment is validated too: runner.audit_policy = "bogus"
        # used to be accepted and then compared unequal to both
        # policies downstream (#70 round 6).
        self._audit_policy = validate_audit_policy(value)

    @property
    def allowed_tools(self) -> list[str] | _AllowAllTools:
        # A copy: mutating the returned list (append a tool) must
        # not widen the live allowlist (#70 round 6).
        if isinstance(self._allowed_tools, _AllowAllTools):
            return self._allowed_tools
        return list(self._allowed_tools)

    @allowed_tools.setter
    def allowed_tools(
        self, value: list[str] | _AllowAllTools | None
    ) -> None:
        if value is None:
            self._allowed_tools = []
        elif isinstance(value, _AllowAllTools):
            self._allowed_tools = value
        else:
            # Bare string/tuple/set normalised or rejected (#70): a
            # non-list previously read as "no allowlist" in execute.
            self._allowed_tools = list(validate_str_collection(
                value, "allowed_tools"
            ))

    @property
    def approval_required_tools(self) -> set[str]:
        # A copy: removing a tool from the returned set must not
        # drop its approval requirement. Harness shares the
        # internal set by identity at construction.
        return set(self._approval_required_tools)

    @approval_required_tools.setter
    def approval_required_tools(self, value: Any) -> None:
        self._approval_required_tools = set(validate_str_collection(
            value, "approval_required_tools"
        ))

    def _record_stall(
        self,
        canonical_sig: str,
        *,
        success: bool,
        error_message: str | None,
        executed: bool,
        tool_name: str,
        no_side_effect: bool = False,
        output: Any = None,
    ) -> None:
        if self.stall_detector is None:
            return
        try:
            self.stall_detector.record_attempt(
                canonical_sig, success=success,
                error_message=error_message, tool_name=tool_name,
            )
        except StallDetectedError as err:
            err.executed = executed
            err.tool_name = tool_name
            err.no_side_effect = no_side_effect
            # Error-as-value result (MCP isError): the adapter
            # returns it unchanged even when this failure trips
            # the breaker (reviewer item 83).
            err.output = output
            raise

    async def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        allowed_tools: list[str] | _AllowAllTools | None = None,
        pre_execute_callback: Callable[[], None] | None = None,
        _audit_preflight_done: bool = False,
        _audit_unavailable: bool = False,
        _extra_approval_attrs: dict[str, Any] | None = None,
        _over_ceiling_token: CallBoundApprovalToken | None = None,
    ) -> ToolExecutionResult:
        """Validate, govern, and execute a registered tool.

        Every outcome — ALLOW, DENY, approval rejection, error — is
        recorded as an audit span when a tracer is configured.
        ``pre_execute_callback`` runs after approval, immediately before
        invocation (e.g. to re-validate a budget hold that may have
        expired while approval was pending); a ``BudgetExceededError``
        from it denies the call before the tool runs.
        """
        if self.tracer is None or _audit_unavailable:
            # _audit_unavailable: Harness preflight already failed
            # under best_effort and warned once; attempting the span
            # would only warn again for the same failure (#70).
            return await self._execute(
                tool_name, arguments, allowed_tools, pre_execute_callback,
                _over_ceiling_token=_over_ceiling_token,
            )
        # Fail closed before execution if the audit trace cannot be
        # written, rather than erroring after the side effect (#63).
        # The preflight is one-time (once the file is open it cannot
        # prove later writes succeed), so audit_policy (#65) also
        # governs mid-run write failures below: fail_closed surfaces
        # AuditWriteError; best_effort logs and proceeds unaudited.
        try:
            if not _audit_preflight_done:
                self.tracer.ensure_writable()
        except AuditWriteError:
            if self.audit_policy != "best_effort":
                raise
            logger.warning(
                "audit trace not writable for tool '%s'; executing "
                "without an audit record (audit_policy='best_effort')",
                tool_name,
            )
            return await self._execute(
                tool_name, arguments, allowed_tools, pre_execute_callback,
                _over_ceiling_token=_over_ceiling_token,
            )
        approval_attrs: dict[str, Any] = dict(_extra_approval_attrs or {})
        span_ctx = self.tracer.start_span(
            f"tool:{tool_name}", kind="tool", attributes={"tool": tool_name}
        )
        span = span_ctx.__enter__()
        result: ToolExecutionResult | None = None
        pending: BaseException | None = None
        try:
            result = await self._execute(
                tool_name, arguments, allowed_tools, pre_execute_callback,
                approval_attrs,
                _over_ceiling_token=_over_ceiling_token,
            )
        except ApprovalRejectedError as err:
            span.set_attribute("decision", "DENY")
            span.set_attribute("reason", str(err))
            span.set_attribute("reason_code", err.reason_code.value)
            if err.decision is not None:
                for key, value in err.decision.trace_attributes().items():
                    span.set_attribute(key, value)
            pending = err
        except BaseException as err:  # cancellation, stall, ...
            pending = err
            if isinstance(err, asyncio.CancelledError):
                span.set_attribute("decision", "CANCELLED")
                span.set_attribute("reason", "call cancelled")
            elif isinstance(err, StallDetectedError):
                # Executed-then-stalled is ERROR, not DENY: denial
                # reports must not count it as a refusal (#70).
                span.set_attribute(
                    "decision", "ERROR" if err.executed else "DENY"
                )
                span.set_attribute(
                    "reason_code", DenialReason.STALL_DETECTED.value
                )
                span.set_attribute("reason", str(err))
        if result is not None:
            for key, value in approval_attrs.items():
                span.set_attribute(key, value)
            # Executed-but-failed is ERROR, not DENY: denial reports
            # must not count charge-then-timeout as a refusal.
            span.set_attribute(
                "decision",
                "ALLOW" if result.success
                else "ERROR" if result.executed else "DENY",
            )
            if result.error:
                span.set_attribute("reason", result.error)
            if result.reason_code is not None:
                span.set_attribute("reason_code", result.reason_code.value)
        try:
            span_ctx.__exit__(
                type(pending) if pending is not None else None,
                pending,
                pending.__traceback__ if pending is not None else None,
            )
        except Exception as audit_err:
            if pending is not None and (
                not isinstance(pending, Exception)
                or isinstance(pending, StallDetectedError)
            ):
                # Cancellation / KeyboardInterrupt / stall must
                # surface as themselves, never masked as an audit
                # failure: task groups and timeouts key on
                # CancelledError (task.cancelled() must be True).
                logger.warning(
                    "audit trace write failed for tool '%s' (%s: %s) "
                    "while handling %s; original outcome stands",
                    tool_name, type(audit_err).__name__, audit_err,
                    type(pending).__name__,
                )
                raise pending
            if self.audit_policy == "best_effort":
                # Mid-run write failure (disk full, closed handle):
                # the call's outcome stands, the record may not.
                logger.warning(
                    "audit trace write failed for tool '%s' (%s: %s); "
                    "continuing (audit_policy='best_effort')",
                    tool_name, type(audit_err).__name__, audit_err,
                )
                if pending is not None:
                    raise pending
                assert result is not None
                return result
            # The call already ran (or was denied); surface the audit
            # failure with the result attached so the caller can keep
            # the budget commit for a successful execution (#61)
            # instead of refunding spend that actually happened.
            raise AuditWriteError(
                f"audit trace write failed for tool '{tool_name}': "
                f"{type(audit_err).__name__}: {audit_err}",
                result=result,
            ) from audit_err
        if pending is not None:
            raise pending
        assert result is not None
        return result

    async def _execute(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        allowed_tools: list[str] | _AllowAllTools | None = None,
        pre_execute_callback: Callable[[], None] | None = None,
        approval_attrs: dict[str, Any] | None = None,
        _over_ceiling_token: CallBoundApprovalToken | None = None,
    ) -> ToolExecutionResult:
        args = dict(arguments or {})
        if allowed_tools is None or isinstance(allowed_tools, _AllowAllTools):
            effective_allowed = (
                self.allowed_tools if allowed_tools is None else allowed_tools
            )
        else:
            effective_allowed = list(validate_str_collection(
                allowed_tools, "allowed_tools"
            ))

        # Hash, never store raw argument values in stall signatures (#59).
        canonical_sig = tool_name + ":" + hashlib.sha256(
            safe_json_dumps(args).encode()
        ).hexdigest()
        start_t = time.perf_counter()

        # 0. Open stall breaker for THIS tool denies before it
        # executes again: raising only after each executed failure
        # never stopped the loop (#70). Per-tool scope + cooldown/
        # half-open trial (#70 round 6): other tools are unaffected.
        if self.stall_detector is not None:
            try:
                self.stall_detector.check(tool_name, claim_trial=True)
            except StallDetectedError as err:
                err.executed = False
                err.tool_name = tool_name
                raise

        # Policy denials below (allowlist / not-found / validation /
        # approval / budget) never record toward the stall breaker:
        # counting them let junk non-allowlisted calls open the
        # breaker and lock out healthy tools (#70 round 6). Only
        # executed outcomes record, success or failure.
        #
        # 1. Allowlist before lookup, matching Harness.check():
        # a non-allowlisted name is NOT_ALLOWLISTED whether or not
        # it happens to be registered (and registry contents are
        # not probeable through denial kinds).
        if isinstance(effective_allowed, list) and \
                tool_name not in effective_allowed:
            err_msg = (
                f"Disallowed tool '{tool_name}' invoked. "
                f"Allowed: {list(effective_allowed)}"
            )
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error=err_msg,
                latency_ms=(time.perf_counter() - start_t) * 1000.0,
                reason_code=DenialReason.NOT_ALLOWLISTED,
                arguments=args,
            )

        # 2. Lookup tool
        try:
            reg_tool = self.registry.get(tool_name)
        except ToolNotFoundError as err:
            err_msg = str(err)
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error=err_msg,
                latency_ms=(time.perf_counter() - start_t) * 1000.0,
                reason_code=DenialReason.TOOL_NOT_FOUND,
                arguments=args,
            )

        # 3. Tier 2 ToolCallValidatorSensor check (required params)
        validator = ToolCallValidatorSensor(
            allowed_tools=(
                None if not isinstance(effective_allowed, list) else list(effective_allowed)
            ),
            required_params={tool_name: reg_tool.spec.required_params},
        )
        sensor_res = await validator.evaluate({"tool_name": tool_name, "arguments": args})
        if not sensor_res.passed:
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error=redact_argument_values(sensor_res.message, args),
                latency_ms=(time.perf_counter() - start_t) * 1000.0,
                reason_code=(
                    DenialReason.NOT_ALLOWLISTED
                    if "allowed_tools" in sensor_res.diagnostics
                    else DenialReason.VALIDATION_ERROR
                ),
                arguments=args,
            )

        # 3. Coerce arguments BEFORE approval: rules must see typed values,
        #    not raw strings ("99999" must not bypass a >5000 rule).
        try:
            call_kwargs = reg_tool.coerce_arguments(args)
        except Exception as validation_err:
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error=redact_argument_values(
                    format_validation_error(validation_err), args
                ),
                latency_ms=(time.perf_counter() - start_t) * 1000.0,
                reason_code=DenialReason.VALIDATION_ERROR,
                arguments=args,
            )

        # 4. Human-in-the-Loop approval gate check for destructive operations
        approval_token = None
        if tool_name in self._approval_required_tools or (
            self.approval_gate.requires_approval(tool_name, call_kwargs)
        ):
            # Built only when approval is actually required: it
            # deep-copies and JSON-renders the arguments, a
            # per-call cost on every governed call (#70).
            request = self.approval_gate.build_request(tool_name, call_kwargs)
            if self.approval_callback is None:
                raise ApprovalRejectedError(
                    f"Operation '{tool_name}' requires interactive human approval, "
                    "but no approval_callback was configured.",
                    reason_code=DenialReason.APPROVAL_REQUIRED,
                    tool=tool_name,
                    arguments=call_kwargs,
                )
            # Sync callbacks (a human at a UI) run in a thread so a
            # slow approver cannot freeze the event loop; async
            # callbacks are awaited. Cancellation while waiting
            # propagates (the callback thread, if any, is orphaned
            # and its decision ignored).
            if inspect.iscoroutinefunction(self.approval_callback) or \
                    inspect.iscoroutinefunction(
                        getattr(type(self.approval_callback), "__call__", None)
                    ):
                decision = await self.approval_gate._request_approval_async(
                    request, self.approval_callback,
                    tool_name=tool_name, arguments=call_kwargs,
                )
            else:
                decision = await run_in_daemon_thread(
                    self.approval_gate.request_approval,
                    request, self.approval_callback,
                    _pending_kind="approval",
                    tool_name=tool_name, arguments=call_kwargs,
                )
            approval_token = decision.approval_token
            if approval_attrs is not None:
                approval_attrs.update(decision.trace_attributes())

        def _record_outcome(state: str, detail: str | None = None) -> None:
            store = self.approval_gate.approval_store
            if store is not None and approval_token is not None:
                store.record_outcome(
                    approval_token.token_id,
                    state,  # type: ignore[arg-type]
                    detail=detail,
                )

        # 4b. Re-validate just before invocation: approval may have taken
        # longer than a budget hold's TTL. Deny here, before any side
        # effect, rather than failing at reconcile after execution.
        if pre_execute_callback is not None:
            try:
                pre_execute_callback()
            except BudgetExceededError as budget_err:
                _record_outcome("failed_no_effect", detail="budget_exceeded")
                return ToolExecutionResult(
                    tool_name=tool_name,
                    success=False,
                    error=str(budget_err),
                    latency_ms=(time.perf_counter() - start_t) * 1000.0,
                    reason_code=DenialReason.BUDGET_EXCEEDED,
                    arguments=call_kwargs,
                )

        # 4c. Re-verify the approved call hash right before invocation (#105):
        # detects post-consume mutations to caller-owned nested dicts/lists/sets
        # (on both normal approval and over-ceiling exception paths) and
        # executes an isolated copy of the verified arguments.
        exec_kwargs = call_kwargs
        store = self.approval_gate.approval_store
        if store is not None and (
            approval_token is not None or _over_ceiling_token is not None
        ):
            if _over_ceiling_token is not None:
                try:
                    store.verify_snapshot(
                        _over_ceiling_token,
                        tool_name=tool_name,
                        arguments=args,
                        resolver=self.approval_gate.payload_resolver,
                        current_policy_version=self.approval_gate.policy_version,
                    )
                except ApprovalRejectedError:
                    store.record_outcome(
                        _over_ceiling_token.token_id,
                        "failed_no_effect",
                        detail="post_consume_mutation",
                    )
                    raise
            if approval_token is not None and approval_token != _over_ceiling_token:
                try:
                    store.verify_snapshot(
                        approval_token,
                        tool_name=tool_name,
                        arguments=call_kwargs,
                        resolver=self.approval_gate.payload_resolver,
                        current_policy_version=self.approval_gate.policy_version,
                    )
                except ApprovalRejectedError:
                    _record_outcome("failed_no_effect", detail="post_consume_mutation")
                    raise
            exec_kwargs = copy.deepcopy(call_kwargs)

        # 5. Invoke with coerced arguments
        try:
            output = await reg_tool.invoke(exec_kwargs)

            elapsed_ms = (time.perf_counter() - start_t) * 1000.0
            _record_outcome("succeeded")
            self._record_stall(
                canonical_sig, success=True, error_message=None,
                executed=True, tool_name=tool_name,
            )
            return ToolExecutionResult(
                tool_name=tool_name,
                success=True,
                output=output,
                latency_ms=elapsed_ms,
                executed=True,
            )
        except BaseException as exec_err:
            if not isinstance(exec_err, Exception):
                # Cancellation/interrupt during execution: outcome
                # unknown. Mark it so budget settlement does not
                # refund spend that may have happened; a pending
                # worker future (sync tool) settles on completion.
                _record_outcome("unknown", detail=type(exec_err).__name__)
                exec_err._airframe_executed_started = True  # type: ignore[attr-defined]
                pending = getattr(
                    exec_err, "_airframe_pending_future", None
                )
                if pending is not None and self.stall_detector is not None:
                    def _record_pending(fut: Any) -> None:
                        result = (
                            None if fut.cancelled() or fut.exception()
                            else fut.result()
                        )
                        if inspect.isawaitable(result):
                            close = getattr(result, "close", None)
                            if callable(close):
                                close()
                            return
                        try:
                            self._record_stall(
                                canonical_sig,
                                success=not fut.cancelled()
                                and fut.exception() is None,
                                error_message=(
                                    None if fut.exception() is None
                                    else type(fut.exception()).__name__
                                ),
                                executed=True, tool_name=tool_name,
                            )
                        except StallDetectedError:
                            pass  # breaker open; next call denies

                    pending.add_done_callback(_record_pending)
                raise
            elapsed_ms = (time.perf_counter() - start_t) * 1000.0
            # Error-as-value failure (MCP isError=true, OpenAI
            # Agents default error string): the adapter forwarder
            # raised _ExecutedResultFailure carrying the original
            # result. It is an executed failure like any other —
            # ERROR span, breaker counts, estimate booked (an
            # error value carries no NoSideEffect attestation) —
            # and the result rides back in ``output`` so the
            # adapter returns it unchanged (reviewer item 83).
            # Its message is adapter-written and content-free;
            # never render the result itself into the span reason.
            result_failure = isinstance(exec_err, _ExecutedResultFailure)
            err_str = redact_argument_values(
                str(exec_err) if result_failure
                else f"{type(exec_err).__name__}: {exec_err}",
                call_kwargs,
            )
            # Only the tool's own NoSideEffectError attestation
            # distinguishes bad-input-before-effect from
            # charge-then-timeout; every other executed failure
            # keeps the unknown-outcome treatment (#70 round 7).
            # It still records toward the stall breaker: refunding
            # budget must not remove the loop brake.
            no_side_effect = isinstance(exec_err, NoSideEffectError)
            _record_outcome(
                "failed_no_effect" if no_side_effect else "unknown",
                detail=type(exec_err).__name__,
            )
            output = (
                exec_err.output
                if isinstance(exec_err, _ExecutedResultFailure)
                else None
            )
            self._record_stall(
                canonical_sig, success=False, error_message=err_str,
                executed=True, tool_name=tool_name,
                no_side_effect=no_side_effect, output=output,
            )
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                output=output,
                error=err_str,
                latency_ms=elapsed_ms,
                reason_code=DenialReason.EXECUTION_ERROR,
                arguments=call_kwargs,
                executed=True,
                no_side_effect=no_side_effect,
            )
