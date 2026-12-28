# Airframe API reference

Governance core only. Everything below is importable from `airframe`
unless a submodule path is shown. Runnable examples for each area are
in [`examples/`](../examples/).

## Harness: the front door

```python
from airframe import ApprovalRule, BudgetTracker, Harness, HumanApprovalGate

harness = Harness(
    allowed_tools=["get_balance", "refund_payment"],   # required; [] denies all,
                                                       # ALLOW_ALL_TOOLS allows all
    approval_gate=HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]),
    approval_callback=lambda request: False,  # ApprovalRequest: .tool, .arguments
    budget=BudgetTracker(max_cost_usd=1.00),
    estimated_cost_usd=0.05,
)  # trace=True by default: local JSONL audit; trace=False disables

@harness.govern
def refund_payment(account_id: str, amount_inr: float) -> dict: ...

@harness.govern(requires_approval=True)
def delete_customer_record(customer_id: str) -> dict: ...
```

- Pipeline: reserve → allowlist → approval → execute →
  reconcile/refund → trace. Denials raise one type,
  `GovernanceDenied(kind, reason, trace_id)` with `tool`/`arguments`;
  `kind` is a `DenialReason` (`not_allowlisted`, `approval_rejected`,
  `budget_exceeded`, `stale_auth`, ...). Adapters render it as
  `DENIED by Airframe governance [<kind>]: ...`.
- `harness.check(tool, arguments)` dry-runs policy: returns a
  `GovernanceDecision` (allowed / requires_approval / reason_code)
  without executing, reserving budget, or invoking the callback.
- Sync governed functions work inside a running event loop
  (notebooks, FastAPI) but block their caller by contract; async
  stay async. In async code prefer `await harness.call(...)` or an
  async tool: sync tools and sync approval callbacks invoked
  through the async pipeline run in a worker thread so they cannot
  freeze the event loop (cancelling the awaiting task propagates
  `CancelledError`; a sync tool already running in its thread
  cannot be killed and may still complete — verify outcome before
  retrying). Async approval callbacks are awaited; a callback that
  raises denies fail-closed (`invalid_approval`) instead of
  crashing the pipeline.
- Mount the same harness: `harness.langgraph(tools)`,
  `harness.crewai(tools)`, `harness.openai_agents(tools)`,
  `harness.mcp(session)`.
- `approval_callback` receives a structured `ApprovalRequest`
  (`.tool`, `.arguments`); it is also a `str` rendering
  `"tool {json}"`, so text-based callbacks keep working. Return
  bool or `ApprovalDecision` (below).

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

def approval_callback(request) -> ApprovalDecision:  # request.tool/.arguments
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

Amount detection looks inside nested dicts/models/dataclasses/
NamedTuples, not just top-level arguments:
`payment={"amount": 9000}` binds rules, delegation ceilings and
step-up thresholds, as do amount-like names (`refund_amount`,
`grand_total`, `totalAmount`, `priceCents`, `transfer_value`,
`payout`, `fee`, `amt`, `subtotal`, `withdrawal_sum`,
`amount_in_minor_units`, `currency_amount`, `rate_amount`,
`payment_method_amount`, `amount_per_item`, `price_per_item`,
`cost_per_page`, `total_due`, `total_paid`, `total_payable`,
`max_transfer_value`, currency-suffixed `refund_inr`). Strong
money tokens bind even before a count-style ending
(`amount_per_item` is money per item, not a count); weak tokens
(`total`/`sum`/`value`/`minor`) bind only in money-shaped
positions. Metadata names ending in a descriptor token are not
amounts (`price_id`, `total_count`, `amount_type`,
`amount_currency`, `total_pages`, `max_value`, `minor_version`).
Auto-detection is a heuristic, and a money parameter with an
unrecognised name is invisible to it. Declare the field per tool
instead of hoping the name list grows to cover it (#81):

```python
harness = Harness(
    allowed_tools=["refund_payment"],
    amount_arguments={"refund_payment": "xyz"},  # xyz is the money
    approval_gate=HumanApprovalGate(
        allowed_auth_methods={"passkey"},
        auth_method_amount_threshold=10_000),
    approval_callback=...)

@harness.govern(amount_argument="xyz")   # or declare at the tool
def refund_payment(xyz: float) -> dict: ...
```

Declared fields always bind — delegation ceilings, step-up
thresholds and the non-finite-amount check — whatever they are
named, nested or dotted (`"payment.xyz"`); several names per tool
may be declared, and name detection remains the fallback for
everything else (a recognised `amount_inr` beside a declared `xyz`
still binds, the largest by magnitude). `HumanApprovalGate`
accepts the same `amount_arguments=` mapping, every adapter's
`govern_tools` / `govern_mcp_session` forwards it, and
`harness.amount_arguments` reads the merged declaration back.
`Delegation(amount_argument=...)` /
`auth_method_amount_argument=` still pin one explicit field and
suppress auto-detection, but declared fields bind beside them.
An `ApprovalRule` already names its argument explicitly, so
declarations do not rewrite rules. The budget estimate
(`estimated_cost_usd`) is a flat per-call cost, not derived from
the transaction amount, so declarations do not change it.
Invalid declarations (a bare string instead of the mapping, blank
or non-string names) raise `ValueError` at construction.
`amount_arguments={"tool": []}` declares the tool moves no money.
When an amount policy is in play — a step-up threshold or any
declaration at registration, a delegation ceiling at validation —
a numeric parameter that is neither declared nor recognised warns
once, naming the declaration to add; tools with a declaration
entry, and harnesses with no amount policy, stay silent.
Strict mode (`unclassified_numeric="deny"` on `Harness`,
`HumanApprovalGate`, or any adapter; default `"warn"`) treats
such an unclassified numeric argument as an amount instead:
delegation ceilings deny and step-up / amount-rule thresholds
trigger on the largest of it and any recognised sibling, even
beside a pinned `Delegation(amount_argument=...)`. Declaring
the field classifies it, `amount_arguments={"tool": []}`
asserts the tool moves no money and turns strict mode off for
that tool, and judged-benign names (`total_pages`, `quantity`)
never bind. Below-threshold unclassified numerics pass — strict
mode binds them as amounts, it does not ban them. A field
amount-like only via a weaker money noun (`refund_to`,
`paid_by`, `deposit_account`, `balance_due`) counts only when
its value may be an amount — numeric, digit-bearing text such
as `"1,000,000"` / `"10 lakh"`, or a spelled-out amount such
as `"ten lakh"` / `"one million dollars"` (a scale word —
hundred, dozen, thousand, lakh, crore, million, … — alone or
after a cardinal; `k`/`grand`/scale abbreviations
`mn`/`bn`/`mil`/`thou`/`quid`/currency units only after a
cardinal, as in `"ten bn"` / `"twenty quid"`; a currency
code or symbol beside a cardinal, as in `"fifty USD"` /
`"$fifty"`; invisible format characters such as a zero-width
space or soft hyphen are stripped before matching, so a
split word still counts) — which stays unverifiable and
fails closed, so `refund_to="card"`, a bare cardinal
(`payment_due="one day"`) and a bare currency code
(`deposit_account="USD account"`) beside a real amount are
not unverifiable amounts; explicitly named/declared fields
and strong names (`refund_amount="lots"`) still fail closed.
Spelled-out detection is best-effort: a tool that takes
money as text must declare it with `amount_arguments` so
the field binds regardless of wording, instead of relying
on name/word detection.
Minor units compare raw, auto-detected or explicitly named -
set thresholds/ceilings in the units the tool actually sends
(`ApprovalRule(..., "amount_cents", gt=500_000)` for 5,000.00).
Normalising minor units silently made cents-denominated
thresholds 100x laxer, so it was reverted: `amount=5` beside
`amount_cents=900` binds as 900 and may over-trigger approval,
which fails closed.
A payload nested deeper than 100 levels / too large to inspect
fully fails closed (approval required; delegation ceilings deny)
instead of treating a hidden amount as absent. `ApprovalRule` arguments may
also be dotted paths (`"payment.amount"`). A rule naming a tool
outside `allowed_tools`, a near-miss tool name under
`ALLOW_ALL_TOOLS`, or an argument the registered tool does not
have (nested fields and dotted tails checked; adapter schemas
used for MCP/OpenAI `**kwargs` forwarders) warns at
construction/registration instead of silently never matching, and
bare-string policy collections (`Delegation(tools="refund_*"`,
`allowed_tools="get_balance"`) raise instead of iterating
characters (#70). `HumanApprovalGate(sensitive_patterns=[])`
disables the default sensitive-name patterns.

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
budget.refund(reservation)                     # unspent hold: budget restored
```

Settlement follows outcome knowledge, not success: a call that
never executed (denial, approval rejection) refunds; a tool that
ran and raised books the estimated spend — its outcome is unknown
(charge-then-timeout may have spent real money), and refunding
would understate spend and fund a blind retry. The one exception
is a tool that attests it rejected its input before any side
effect by raising `NoSideEffectError` (exported top-level): that
reservation refunds. The distinction cannot be inferred from the
exception type alone — a plain `ValueError` may be raised parsing
a response after a charge — so only the tool's own attestation
counts, and it still records toward the stall breaker. The same applies
to cancellation mid-execution and to a sync worker still running
after cancellation: its hold is kept and settled when the worker
outcome is known. `record_usage` respects active reservations, and a
final commit that crosses the ceiling after execution commits the
spend and logs the breach without discarding the result.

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
than failing at reconcile after execution. Immediately before
execution the hold is pinned (`budget.pin(reservation)`):
pinning extends expiry to a bounded execution deadline —
`pin_ttl_seconds` if configured, else 10x
`reservation_ttl_seconds` — so a hung sync worker (its thread
cannot be killed) cannot lock budget permanently; past the
deadline the sweep reclaims the hold, and a worker that later
finishes still settles (late reconcile commits actuals). Only
with expiry explicitly disabled (`reservation_ttl_seconds=None`
and no `pin_ttl_seconds`) is a pinned hold unbounded. Residual,
bounded: a call that finishes after its pin deadline can still
overspend, because its reclaimed hold may have been re-reserved
by another call meanwhile. The overspend is at most the sum of
the estimates of calls that outlived their pin deadline — size
`pin_ttl_seconds` above real execution windows to keep that set
empty in practice; no design can both reclaim a hung worker's
budget and guarantee its late actuals fit.
`budget.sweep_expired()` forces a sweep and returns what it released.
See
[ADR 0002](adr/0002-budget-concurrency-model.md) and
[`examples/budget_and_traces.py`](../examples/budget_and_traces.py).

## Stall breaker: per-tool, cooldown, half-open

`StallDetector(stall_threshold=3, cooldown_seconds=60)` passed to
`Harness(..., stall_detector=...)` or `ToolRunner` is a per-tool
circuit breaker over *executed* failures: `stall_threshold`
consecutive executed failures of one tool (varying arguments
included) open that tool's breaker; other tools are unaffected,
and policy denials (allowlist, validation, approval, budget)
never count toward the streak — junk non-allowlisted calls cannot
lock out healthy tools. While open, the tool denies before
execution (`StallDetectedError`, `DenialReason.STALL_DETECTED`;
`harness.check()` agrees). After `cooldown_seconds` the breaker
is half-open: one trial call is admitted, success closes the
breaker, failure reopens it for another cooldown.
`detector.reset()` / `reset(tool_name)` is the operator override.
See [ADR 0003](adr/0003-stall-breaker-scoping.md).

## Sensors: verify output in tiers

```python
from airframe import (
    ExitCodeSensor, KeywordSensor, PythonASTSensor, RegexSensor,
    Sensor, SensorPipeline, SensorResult,
)

pipeline = SensorPipeline([PythonASTSensor(), KeywordSensor("k", ["def solve"])])
results = await pipeline.run(candidate_text)   # list[SensorResult]
```

- Tier 1 deterministic: `PythonASTSensor`, `RegexSensor(name, pattern, must_match=True)`,
  `KeywordSensor(name, required_keywords)`, `ExitCodeSensor`.
- Tier 2 semantic:
  `ToolCallValidatorSensor`, `TokenOverlapSensor`.
- Tier 3 judge: `ModelJudgeSensor`
  with a `JudgeRubric`; bring any adapter implementing `JudgeAdapter`.
- Custom sensor: subclass `Sensor`, implement `name`, `tier`,
  `async evaluate(candidate, context=None) -> SensorResult`.
  Tier 1 failures short-circuit expensive tiers.
- Example: [`examples/sensors_and_guards.py`](../examples/sensors_and_guards.py).

## PII redaction (optional extra)

```bash
pip install 'airframe-harness[pii]' && python -m spacy download en_core_web_sm
```

spaCy models are not on PyPI (`pip install en_core_web_sm`
fails on a PyPI index/proxy); offline/air-gapped hosts install
the model wheel from the spaCy GitHub release or an internal
mirror instead.

```python
from airframe import PresidioPIISensor

sensor = PresidioPIISensor(
    mode="redact",                 # or "block"
    score_threshold=0.3,           # Indian phone/PAN score below 0.5
    custom_patterns={"ACCOUNT_ID": r"acct_\d+"},
)
result = await sensor.evaluate(text)
result.diagnostics["redacted_text"]    # redacted (best-effort, see below)
result.diagnostics["entity_counts"]    # types + counts, never values
```

Default entities: PERSON, EMAIL_ADDRESS, PHONE_NUMBER, CREDIT_CARD,
IBAN_CODE, IN_AADHAAR, IN_PAN, IP_ADDRESS. (URL is opt-in: its recognizer fetches the Public Suffix List over the network.)
Example: [`examples/pii_redaction.py`](../examples/pii_redaction.py).

Redaction is **best-effort**, not a guarantee: recognizers miss
entities (unusual formats, names without context, non-English text),
and a low `score_threshold` trades false positives for recall.
Diagnostics carry entity types and counts only, never values. For
hard requirements use `mode="block"`, add `custom_patterns` for your
own ID formats, and keep PII out of prompts/logs upstream — do not
treat `redacted_text` as certified clean.

## Guards: payload bounds + schema

```python
from airframe import ExecutableGuard, PayloadBounds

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
                     approval_callback=lambda request: False,
                     budget=budget, estimated_cost_usd=0.05)
# hand `tools` to ToolNode / bind_tools; denials return as tool results
```

Example: [`examples/langgraph_governance.py`](../examples/langgraph_governance.py).

## Telemetry: audit traces

```python
from airframe import AirframeTracer

tracer = AirframeTracer(trace_dir=".airframe/traces")
with tracer.start_span("agent_run", kind="root"):
    with tracer.start_span("model_call", kind="model", attributes={"label": "call 1"}):
        ...
```

Span kinds: `root`, `supervisor`, `worker`, `model`, `tool`, `sensor`.
Traces are JSONL; inspect with `airframe trace` (`--json` for CI).
Tracing is cheap by default: spans are buffered appends (no fsync
per span; fsync on `tracer.flush()`/`close()`, or
`AirframeTracer(fsync=True)` for per-span durability), in-memory
retention is bounded (`max_spans=1000`), and the trace file is
created lazily on the first span. On `Harness`, `trace=` is the
canonical setting (`True`/`False`/a tracer; `tracer=` is a
deprecated alias, on adapters too). A failed audit write after
successful execution raises `AuditWriteError` and keeps the budget
commit. `audit_policy="fail_closed"` (default, on `Harness`,
`ToolRunner` and every adapter) refuses to execute when the trace
cannot be written — checked before execution, and mid-run write
failures surface the same way; `audit_policy="best_effort"` logs a
warning and executes anyway, accepting a missing audit record.
Assigning `harness.audit_policy` / `runner.audit_policy` is
validated and propagated between the two; bogus values raise
`ValueError` everywhere, including beside `harness=` in adapters.
Trace files are created `0600` (directory `0700`) since spans can
name approvers; agent-controlled strings in spans are truncated
to bounded lengths. `load_trace` skips truncated/malformed lines
instead of failing the whole trace. Cancellation and
KeyboardInterrupt always surface as themselves, never masked as
an audit-write failure. Adapters render governance failures to the agent instead of
crashing the framework loop: `DENIED ... [<kind>]` when the tool
never ran, but `EXECUTED ...` when it already ran - execution
error (`[execution_error]`, side effect may stand, verify before
retrying), stall after execution (`[stall_detected]`), or audit
failure after success (`[audit_write_failed]: ... Do NOT retry`,
with the result). A plain refusal there invites a retry that
double-executes (#70). `GovernanceDenied.executed` carries the
same distinction programmatically. On MCP, an executed-but-
unaudited success returns `isError: False` with the EXECUTED text
so clients do not treat it as a tool error and retry; denials and
executed-but-failed calls return `isError: True`. A server result
with `isError: true` is an executed failure, not a success: the
span records `ERROR`/`execution_error`, the budget estimate is
booked (an error value carries no `NoSideEffectError`
attestation), and the stall breaker counts it — while the caller
still receives the server's result unchanged. The OpenAI Agents
adapter does the same for the SDK's default error string; a
custom `failure_error_function` string is indistinguishable from
a real return value and still records success. `harness.flush()` fsyncs buffered
spans; `harness.close()` flushes and closes (idempotent, no-op with
`trace=False`; `Harness` is also a context manager).

Aggregate denials across traces to tune allowlists/approval rules:
`airframe report [path] [--json] [--top N]`, or
`airframe.report.build_denial_report(paths)` returning decisions and
denials by `reason_code` kind, tool and reason. Example:
[`examples/denial_report.py`](../examples/denial_report.py).

## Advanced: ToolRegistry / ToolRunner

The layered core under `Harness`, public for custom pipelines:
register callables in a `ToolRegistry`, execute through a
`ToolRunner(registry=..., allowed_tools=[...])`. Fail-closed:
`allowed_tools=None` or `[]` denies everything;
`allowed_tools=ALLOW_ALL_TOOLS` is the explicit allow-all.
`ToolExecutionResult` denials carry the same `reason_code`
vocabulary as `GovernanceDenied`; human rejection raises
`ApprovalRejectedError` with `reason_code`/`tool`/`arguments`.
`runner.allowed_tools` returns a copy — mutating it does not
widen the live allowlist; assign a new list (validated) to change
policy. `harness.wrap(fn)` is idempotent for the same original
and name, returning the already-governed callable.

## CLI

```bash
airframe demo     # flagship denial proof, 0 API keys
airframe info     # version and governance surface
airframe trace    # latest audit trace tree
airframe report   # denials by kind/tool/reason (--json for CI)
```

## OpenAI Agents SDK

`airframe.integrations.openai_agents.govern_tools(tools, allowed_tools=[...], approval_gate=..., approval_callback=..., budget=..., estimated_cost_usd=..., trace=..., audit_policy=..., amount_arguments=..., unclassified_numeric=...)`
(extra: `airframe-harness[openai-agents]`) returns governed copies of
function tools for an `Agent`. Denied calls never execute; the agent
receives a `DENIED by Airframe governance: ...` result. See
`examples/openai_agents_governance.py`.

## CrewAI

`airframe.integrations.crewai.govern_tools(tools, allowed_tools=[...], approval_gate=..., approval_callback=..., budget=..., estimated_cost_usd=..., trace=..., audit_policy=..., amount_arguments=..., unclassified_numeric=...)`
(extra: `airframe-harness[crewai]`) returns governed copies of CrewAI
tools. Denied calls never execute; the agent receives a
`DENIED by Airframe governance: ...` result. See
`examples/crewai_governance.py`.

## Adapters + MCP

`govern_tools(tools, allowed_tools=[...], ...)` per framework, or
mount an existing harness: `harness.langgraph(tools)` /
`harness.crewai(tools)` / `harness.openai_agents(tools)` /
`harness.mcp(session)`. Denied calls never execute; the agent
receives `DENIED by Airframe governance [<kind>]: ...`.

MCP sessions (any object with `call_tool(name, arguments)`):

```python
from airframe.integrations.mcp import govern_mcp_session

session = govern_mcp_session(client_session, allowed_tools=["get_balance"],
                             approval_callback=lambda request: False)
result = await session.call_tool("refund_payment", {...})
# denied: {"isError": True, "content": [...]} — never reaches the server
```

Under `allowed_tools=ALLOW_ALL_TOOLS`, names are registered as
they are first called. If the session exposes `list_tools`
(the official SDK does; pagination is followed), a name the
server does not offer denies without consuming a registration
slot or reaching the server. Registrations are an LRU cache
bounded by `max_registered_tools=256` (shared across sessions
on one harness): registering a new name evicts the
least-recently-used idle registration, so invented names cannot
grow the registry without bound *or* permanently lock out a
real tool. Explicit allowlists are operator-sized and uncapped
— prefer one for large servers. Invalid tool names (empty,
overlong, control characters) deny without registering. The
`list_tools` result is cached for
`list_tools_cache_ttl_seconds=30` (0 disables), so invented
names cannot refetch a paginated listing per call. Names the
server does not offer are negative-cached for the TTL and
miss-triggered refreshes are rate-limited per session, so
invented names arriving every couple of seconds deny from
cache instead of refetching a 100-page listing each time. A
newly added real tool that was previously missed is denied
until its negative entry expires;
`session.invalidate_list_tools_cache()` (call it on a
tools/list_changed notification) clears the listing, the
negative cache and the rate limit, and refreshes immediately.
`list_tools` failures are cached only briefly and fall back to
LRU registration, so real tools are not denied.

Examples:
- [`examples/mcp_real_server.py`](../examples/mcp_real_server.py) — real MCP subprocess over stdio (payments & refunds, 0 API keys, `pip install 'airframe-harness[mcp]'`).
- [`examples/mcp_governance.py`](../examples/mcp_governance.py) — lightweight mock session variant (no `[mcp]` extra needed).

To govern a third-party stdio server such as `@modelcontextprotocol/server-filesystem`, swap only `StdioServerParameters`:

```python
params = StdioServerParameters(
    command="npx",
    args=["-y", "@modelcontextprotocol/server-filesystem", "/tmp/demo"],
)
```

## Call-bound approval (#52)

`CallBoundApprovalStore` and `CallBoundApprovalToken` bind a human approval to
one exact canonical call: SHA-256 of `{tool, resolved arguments, policy_version}`.
Tokens are single-use and expire after a short TTL (`default_ttl_seconds=300`).

- **WYSIWYS (single canonicalization path):** `gate.build_request(tool, args)`
  computes `canonical_payload` and `call_hash` together so host UIs display
  exactly the fields that are hashed. Any model-generated explanation goes in
  the separate `untrusted_rationale` attribute and is never hashed.
- **Destination resolution:** pass `payload_resolver=fn` to `HumanApprovalGate`
  (and `resolver=fn` to `store.issue(...)`) so indirect pointers such as
  `payee="vendor_102"` resolve to account/currency fields *before* display and
  hashing.
- **Policy-version binding:** pass `policy_version="..."` to `HumanApprovalGate`
  and `store.issue(...)`. If the policy moves before execution, consumption
  fails closed with `DenialReason.POLICY_VERSION_MISMATCH`.
- **Over-ceiling one-call exceptions:** when `BudgetTracker.reserve()` raises
  `BudgetExceededError` and `approval_store` + `approval_callback` are set,
  returning `ApprovalDecision(approved=True, allow_over_ceiling=True)`
  authorises *that single bound call* without raising `max_cost_usd`. Spend is
  still booked via `record_usage()`, and the trace records
  `approval.token_id`, `approval.call_hash`, `approval.expires_at`,
  `approval.consumed=True`, `approval.policy_version`, and
  `approval.over_ceiling_exception=True`.
- **Unknown-outcome separation:** approval consumption and execution outcome
  are tracked separately (`"pending"`, `"succeeded"`, `"failed_no_effect"`,
  `"unknown"`). A timeout parks the token in `"unknown"` and refuses issuing a
  second approval for the same `idempotency_key` until reconciled upstream.

**Approval-fatigue trade-off:** requiring a fresh approval for every single-field
change prevents silent substitution, but it increases reviewer volume if set
too low. Use `ApprovalRule` amount thresholds (and velocity/structuring checks,
tracked in #49) to reserve call-bound human approvals for high-impact or
anomalous calls rather than routine low-value traffic.
