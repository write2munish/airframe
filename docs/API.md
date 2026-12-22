# Airframe API reference

Governance core only. Everything below is importable from `airframe`
unless a submodule path is shown. Runnable examples for each area are
in [`examples/`](../examples/).

## Tools: allowlist + approval

```python
from airframe import HumanApprovalGate, ToolRegistry, ToolRunner

registry = ToolRegistry()
registry.register(get_balance)                 # sync or async callable
registry.load_from_file("tools.py")            # or load a module of tools

runner = ToolRunner(
    registry=registry,
    allowed_tools=["get_balance"],             # everything else denied
    approval_gate=HumanApprovalGate(),         # destructive names need a human
    approval_callback=lambda action: False,    # your UI / Slack / CLI prompt
)
result = await runner.execute("get_balance", {"account_id": "acct_42"})
# result.success / result.output / result.error
```

- `HumanApprovalGate(sensitive_patterns=None)` — regex list; defaults
  catch `delete`, `drop table`, `rm -rf`, `push --force`, `format`,
  `shutdown`. Snake_case names are normalised, so
  `delete_customer_record` matches `\bdelete\b`.
- Denials raise/return before execution: `ApprovalRejectedError` for
  human rejection; non-allowlisted tools return a failed result.

### Identity-bound approval: who approved, under what delegation

A bool callback proves someone clicked yes, not that the right person
did — a SIM-swap attacker on a stale session passes it perfectly.
Return an `ApprovalDecision` instead and the gate validates it before
execution; plain bool returns keep working unchanged.

```python
import time
from airframe import ApprovalDecision, Delegation, HumanApprovalGate

gate = HumanApprovalGate(
    max_auth_age_seconds=300,   # stale authentication denies
    require_identity=True,      # anonymous approval denies
    # Step-up auth: above 10,000 only strong methods approve.
    # Omit the threshold to require them for every approval.
    allowed_auth_methods={"passkey", "hardware_key"},
    auth_method_amount_threshold=10_000,
)

def approval_callback(action: str) -> ApprovalDecision:
    # from your approval UI / IdP — never put secrets in these fields
    return ApprovalDecision(
        approver="munish",
        auth_method="passkey",
        authenticated_at=time.time() - 20,   # epoch or datetime (naive = UTC)
        delegation=Delegation(
            tools=("refund_payment",),       # None = any; "*" wildcards ok
            max_amount=10_000,               # amount auto-detected
            expires_at=time.time() + 3600,   # None = standing delegation
            granted_by="ops-lead",
        ),
    )
```

Denied before execution, with reasons: expired delegation, tool
outside delegation scope, amount above the delegation ceiling
(string-encoded amounts are coerced; an unverifiable amount fails
closed), authentication older than `max_auth_age_seconds`, and —
with `require_identity=True` — approvals naming no approver.

Freshness is not strength: a fresh SMS OTP is still not a passkey.
`allowed_auth_methods` ranks methods, optionally as step-up auth
above `auth_method_amount_threshold` (amount auto-detected like the
delegation ceiling, binding the largest amount-like argument by
magnitude, so a negative amount cannot slip under; an unverifiable
amount cannot prove it is below the threshold, so the allowlist
applies). The threshold is also a trigger: crossing it demands
approval even with no `ApprovalRule` and a non-sensitive tool name. A matching
`ApprovalRule(..., allowed_auth_methods={...})` narrows further —
gate and rule allowlists intersect. Method names compare
case-insensitively. When an allowlist applies, an approval with no
`auth_method` — including a plain bool callback — denies
fail-closed; below the threshold (or with no allowlist configured)
bool callbacks are unaffected. The audit span records
`approval.approver`, `approval.auth_method`,
`approval.required_auth_methods`, `approval.authenticated_at` and
the delegation scope/ceiling/expiry on both ALLOW and DENY. Example:
[`examples/identity_bound_approval.py`](../examples/identity_bound_approval.py).

## Budget: atomic reserve / reconcile / refund

```python
from airframe import BudgetExceededError, BudgetTracker

budget = BudgetTracker(max_cost_usd=1.00)      # and/or max_tokens=...
reservation = budget.reserve(estimated_cost_usd=0.40, label="model call")
# ... make the call ...
budget.reconcile(reservation, input_tokens=1200, output_tokens=300, cost_usd=0.30)
budget.refund(reservation)                     # failed call: budget restored
```

Reservations are atomic under concurrency — parallel agents cannot
overshoot the ceiling. Overshoot raises `BudgetExceededError` at
reserve time, before money is spent.

Reservations expire: a hold not reconciled or refunded within
`reservation_ttl_seconds` (default 300, `None` disables, per-hold
override via `reserve(..., ttl_seconds=...)`) is released back to the
budget on the next reserve/check — no background thread, so a hung
call cannot lock budget forever. Expiry emits a
`budget:reservation_expired` audit span when a tracer is configured
(`BudgetTracker(..., tracer=...)`, or automatically via `Harness`),
and `on_reservation_expired=` receives the expired reservation.
Late `reconcile`/`refund` after expiry is safe and idempotent: only
actual consumption is committed, the budget is never credited twice.
Because approval can outlive the TTL, `Harness` re-validates the hold
immediately before execution via `budget.renew(reservation)`: an active
hold is extended, an expired hold is re-reserved, and if the freed
budget has been taken the call is denied before its side effect rather
than failing at reconcile after execution.
`budget.sweep_expired()` forces a sweep and returns what it released.
See
[ADR 0002](adr/0002-budget-concurrency-model.md) and
[`examples/budget_and_traces.py`](../examples/budget_and_traces.py).

## Sensors: verify output in tiers

```python
from airframe import Sensor, SensorPipeline, SensorResult
from airframe.sensors.tier1_deterministic import (
    ExitCodeSensor, KeywordSensor, PythonASTSensor, RegexSensor,
)

pipeline = SensorPipeline([PythonASTSensor(), KeywordSensor("k", ["def solve"])])
results = await pipeline.run(candidate_text)   # list[SensorResult]
```

- Tier 1 deterministic: `PythonASTSensor`, `RegexSensor(name, pattern, must_match=True)`,
  `KeywordSensor(name, required_keywords)`, `ExitCodeSensor`.
- Tier 2 semantic (`airframe.sensors.tier2_semantic`):
  `ToolCallValidatorSensor`, `TokenOverlapSensor`.
- Tier 3 judge (`airframe.sensors.tier3_judge`): `ModelJudgeSensor`
  with a `JudgeRubric`; bring any adapter implementing `JudgeAdapter`.
- Custom sensor: subclass `Sensor`, implement `name`, `tier`,
  `async evaluate(candidate, context=None) -> SensorResult`.
  Tier 1 failures short-circuit expensive tiers.
- Example: [`examples/sensors_and_guards.py`](../examples/sensors_and_guards.py).

## PII redaction (optional extra)

```bash
pip install 'airframe-harness[pii]' && python -m spacy download en_core_web_sm
```

```python
from airframe import PresidioPIISensor

sensor = PresidioPIISensor(
    mode="redact",                 # or "block"
    score_threshold=0.3,           # Indian phone/PAN score below 0.5
    custom_patterns={"ACCOUNT_ID": r"acct_\d+"},
)
result = await sensor.evaluate(text)
result.diagnostics["redacted_text"]    # safe for prompt/log/trace
result.diagnostics["entity_counts"]    # types + counts, never values
```

Default entities: PERSON, EMAIL_ADDRESS, PHONE_NUMBER, CREDIT_CARD,
IBAN_CODE, IN_AADHAAR, IN_PAN, IP_ADDRESS. (URL is opt-in: its recognizer fetches the Public Suffix List over the network.)
Example: [`examples/pii_redaction.py`](../examples/pii_redaction.py).

## Guards: payload bounds + schema

```python
from airframe.guards.executable import ExecutableGuard, PayloadBounds

guard = ExecutableGuard(schema=MyPydanticModel,
                        bounds=PayloadBounds(max_bytes=8192, max_lines=200,
                                             forbidden_substrings=["sk-"]))
guard.check_bounds(raw_text)       # raises GuardViolationError
```

## LangGraph mounting (optional extra)

```bash
pip install 'airframe-harness[langgraph]'
```

```python
from airframe.integrations.langgraph import govern_tools

tools = govern_tools([get_balance, refund_payment],
                     allowed_tools=["get_balance"],
                     approval_callback=lambda action: False,
                     budget=budget, estimated_cost_usd=0.05)
# hand `tools` to ToolNode / bind_tools; denials return as tool results
```

Example: [`examples/langgraph_governance.py`](../examples/langgraph_governance.py).

## Telemetry: audit traces

```python
from airframe.telemetry import AirframeTracer

tracer = AirframeTracer(trace_dir=".airframe/traces")
with tracer.start_span("agent_run", kind="root"):
    with tracer.start_span("model_call", kind="model", attributes={"label": "call 1"}):
        ...
```

Span kinds: `root`, `supervisor`, `worker`, `model`, `tool`, `sensor`.
Traces are durable JSONL; inspect with `airframe trace` (`--json` for CI).

## CLI

```bash
airframe demo     # flagship denial proof, 0 API keys
airframe info     # version and governance surface
airframe trace    # latest audit trace tree
```

## OpenAI Agents SDK

`airframe.integrations.openai_agents.govern_tools(tools, allowed_tools=[...], approval_gate=..., approval_callback=..., budget=..., estimated_cost_usd=..., tracer=...)`
(extra: `airframe-harness[openai-agents]`) returns governed copies of
function tools for an `Agent`. Denied calls never execute; the agent
receives a `DENIED by Airframe governance: ...` result. See
`examples/openai_agents_governance.py`.

## CrewAI

`airframe.integrations.crewai.govern_tools(tools, allowed_tools=[...], approval_gate=..., approval_callback=..., budget=..., estimated_cost_usd=..., tracer=...)`
(extra: `airframe-harness[crewai]`) returns governed copies of CrewAI
tools. Denied calls never execute; the agent receives a
`DENIED by Airframe governance: ...` result. See
`examples/crewai_governance.py`.

## Shared Harness + MCP

One pipeline for every adapter: reserve → allowlist → approval →
execute → reconcile/refund → trace.

```python
from airframe import ApprovalRule, Harness, HumanApprovalGate

harness = Harness(
    allowed_tools=["get_balance", "refund_payment"],
    approval_gate=HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
    ),
    approval_callback=lambda action: False,
)

@harness.govern
def refund_payment(account_id: str, amount_inr: float) -> dict: ...
# small refunds run; >5000 needs a human; denials raise GovernanceDenied
```

Approval matching is name-based across snake_case/camelCase/hyphenated
forms; argument values are not pattern-matched (except shell `command`
arguments). Use `ApprovalRule` for thresholds.

MCP sessions (any object with `call_tool(name, arguments)`):

```python
from airframe.integrations.mcp import govern_mcp_session

session = govern_mcp_session(client_session, allowed_tools=["get_balance"],
                             approval_callback=lambda action: False)
result = await session.call_tool("refund_payment", {...})
# denied: {"isError": True, "content": [...]} — never reaches the server
```

Example: [`examples/mcp_governance.py`](../examples/mcp_governance.py).
