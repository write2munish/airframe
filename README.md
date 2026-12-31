# ✈️ Airframe

> **Stop trusting system prompts with money and `rm -rf`.**
> Airframe is the framework-neutral governance harness for AI agents — allowlists, argument-aware human approvals, atomic budget gating, and audit traces **enforced in code, outside the prompt.**

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![CI](https://github.com/write2munish/airframe/actions/workflows/ci.yml/badge.svg)](https://github.com/write2munish/airframe/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/airframe-harness.svg)](https://pypi.org/project/airframe-harness/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

In aerospace, an **airframe** is the structure around the engine — controls, sensors, and safety barriers that hold whichever engine you mount. Airframe does the same for AI agents: keep your model and orchestration framework (MCP, LangGraph, CrewAI, OpenAI Agents SDK), and wrap tool execution in a fail-closed governance layer the model cannot talk its way past.

![airframe demo and trace](assets/demo.svg)

## ⚡ 60-second proof (0 API keys)

```bash
pip install airframe-harness
airframe demo
```

A payments agent that may only read a balance tries three things it must not do. Every denial happens in code, before execution:

```text
ALLOW  get_balance -> {'account_id': 'acct_42', 'balance_inr': 12500}
DENY   refund_payment -> Disallowed tool 'refund_payment' invoked. Allowed: [...]
DENY   delete_customer_record -> Operation rejected by human operator: ...
DENY   budget reserve $25.00 -> Cost budget exceeded on pre-flight reserve: ...
```

## 🚀 Quickstart

New here? Read the 30-second [boundary page](docs/boundary.md) or the [6-step getting started guide](docs/getting-started.md).

### Option 1: Govern any MCP session

```python
from airframe import ApprovalRule, BudgetTracker, HumanApprovalGate
from airframe.integrations.mcp import govern_mcp_session

session = govern_mcp_session(
    mcp_client_session,
    allowed_tools=["get_balance", "refund_payment"],
    approval_gate=HumanApprovalGate(rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]),
    approval_callback=lambda request: False,  # deny until a human approves
    budget=BudgetTracker(max_cost_usd=1.00),
    estimated_cost_usd=0.05,
)
result = await session.call_tool("refund_payment", {"account_id": "acct_42", "amount_inr": 99999})
# Denied before reaching the MCP server; returns an MCP error result with trace recorded.
```

### Option 2: Govern Python functions directly

```python
from airframe import ApprovalRule, BudgetTracker, Harness, HumanApprovalGate

harness = Harness(
    allowed_tools=["get_balance", "refund_payment"],   # required; [] denies all
    approval_gate=HumanApprovalGate(rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]),
    approval_callback=lambda request: False,           # request.tool / request.arguments
    budget=BudgetTracker(max_cost_usd=1.00),
    estimated_cost_usd=0.05,
)

@harness.govern
def refund_payment(account_id: str, amount_inr: float) -> dict: ...
# <=5000 runs; >5000 pauses for approval; denials raise GovernanceDenied(kind=...)
```

Dry-run any call without executing it: `harness.check("refund_payment", {"account_id": "acct_42", "amount_inr": 99999})`.

### Option 3: Mount on LangGraph, OpenAI Agents SDK, or CrewAI

```python
# pip install 'airframe-harness[langgraph]'
from airframe.integrations.langgraph import govern_tools

tools = govern_tools(
    [get_balance, refund_payment],
    allowed_tools=["get_balance"],           # refund_payment denied before execution
    approval_callback=lambda request: False,
)
# hand `tools` to ToolNode / bind_tools as usual
```

Or reuse a single `Harness` policy and trace across frameworks: `harness.mcp(session)`, `harness.langgraph(tools)`, `harness.openai_agents(tools)`, `harness.crewai(tools)`.

Optional extras: `[yaml]`, `[mcp]`, `[langgraph]`, `[openai-agents]`, `[crewai]`, `[pii]`, `[otel]`, or `[all]`.

## What Airframe enforces (outside the prompt)

| Threat | Mechanism, in code |
| :--- | :--- |
| Agent calls a tool it was never granted | **Tool allowlist** — non-allowlisted calls denied before execution |
| Agent runs a destructive or high-value action | **Human-approval gate** — destructive tool names + argument-aware `ApprovalRule` thresholds + identity/delegation/step-up checks |
| Agent burns budget in a retry loop | **Atomic budget gating** — reserve before execution, reconcile on success; executed failures book the estimate, denials refund ([ADR 0002](docs/adr/0002-budget-concurrency-model.md)) |
| Agent output breaks a contract or sneaks past bans | **Executable guards & sensors** — schema, bounds, unicode/JSON-normalized forbidden checks, and semantic/judge tiers |
| PII leaks into prompts, logs, or traces | **Presidio PII sensor** — redacts or blocks before use; audits entity types only (`[pii]` extra) |
| Nobody can reconstruct what happened | **Local JSONL audit traces** — on by default (`0600`, fail-closed), inspectable with `airframe trace` and `airframe report`, optional OTLP/HTTP export (`[otel]`) |

## How Airframe compares

Airframe is **not** an orchestration framework — it is the governance layer around one (✅ built-in, ◐ partial / via callbacks or hosted platform, — not a feature):

| Capability | LangGraph | CrewAI | OpenAI Agents SDK | Google ADK | Airframe |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Orchestration / agent runtime | ✅ | ✅ | ✅ | ✅ | — (by design) |
| Framework-neutral governance layer | — | — | — | — | ✅ |
| Human approval before tool execution | ✅ interrupt | ◐ hooks | ◐ guardrails | ◐ callbacks | ✅ |
| Argument-aware approval (e.g. refund > ₹5,000) | ◐ hand-rolled | ◐ hand-rolled | ◐ hand-rolled | ◐ hand-rolled | ✅ `ApprovalRule` |
| Atomic pre-flight budget reserve | — | — | — | — | ✅ |
| MCP tool-call gating | ◐ adapter | ◐ adapter | ◐ local MCP | ◐ callbacks | ✅ `govern_mcp_session` |
| Standalone audit log (no hosted platform) | ◐ LangSmith | ◐ AMP | ◐ dashboard | ◐ OTEL | ✅ JSONL traces |
| PII redaction sensor | — | — | — | — | ✅ Presidio |

## CLI

```bash
airframe demo              # flagship denial proof, 0 API keys
airframe info              # version and governance surface
airframe check policy.yaml # validate a policy.yaml / policy.json file
airframe trace             # latest audit trace tree (--json for CI)
airframe report            # aggregate denials by kind/tool/reason (--json for CI)
```

## Examples (0 API keys unless noted)

| Example | Shows |
| :--- | :--- |
| [`mcp_real_server.py`](examples/mcp_real_server.py) | Real MCP stdio server governed end-to-end — payments, refunds, allowlist, approval, budget (`[mcp]` extra) |
| [`mcp_governance.py`](examples/mcp_governance.py) | MCP tool calls governed — allowlist, approval, budget, audit (mock server) |
| [`langgraph_governance.py`](examples/langgraph_governance.py) | Governance mounted on LangGraph tools |
| [`openai_agents_governance.py`](examples/openai_agents_governance.py) | Governance mounted on OpenAI Agents SDK tools |
| [`crewai_governance.py`](examples/crewai_governance.py) | Governance mounted on CrewAI tools |
| [`payments_agent_denial.py`](examples/payments_agent_denial.py) | Allowlist, approval, and budget denials |
| [`policy_from_yaml.py`](examples/policy_from_yaml.py) | Load allowlist, rules, and budget from [`policy.yaml`](examples/policy.yaml) (`[yaml]` extra) |
| [`identity_bound_approval.py`](examples/identity_bound_approval.py) | Approver identity, delegations, and stale-auth denials |
| [`budget_and_traces.py`](examples/budget_and_traces.py) | Atomic budget lifecycle + audit traces |
| [`budget_reservation_expiry.py`](examples/budget_reservation_expiry.py) | Hung budget hold expires on TTL with audit event |
| [`sensors_and_guards.py`](examples/sensors_and_guards.py) | Sensor tiers, custom sensor, payload guards |
| [`pii_redaction.py`](examples/pii_redaction.py) | PII redaction/block (`[pii]` extra + spaCy model) |
| [`developer_front_door.py`](examples/developer_front_door.py) | `harness.check()` dry-run and typed denials by `kind` |
| [`denial_report.py`](examples/denial_report.py) | Aggregate denials from audit traces (`airframe report`) |

## Advanced configuration

<details>
<summary><strong>Policy as config (<code>policy.yaml</code> / <code>policy.json</code>)</strong></summary>

Install the optional extra with `pip install 'airframe-harness[yaml]'` (JSON works with stdlib only), then load the same `Harness`, `HumanApprovalGate`, `ApprovalRule`, `BudgetTracker`, and `StallDetector` objects from a reviewed config file:

```python
from airframe import Harness

harness = Harness.from_policy("examples/policy.yaml", approval_callback=lambda req: False)
```

Unknown keys, duplicate keys, string-encoded numbers, and negative budgets fail loudly. Validate in CI with `airframe check examples/policy.yaml`.
</details>

<details>
<summary><strong>Declared amount fields & strict mode</strong></summary>

Delegation ceilings and step-up thresholds auto-detect common money parameter names as a fallback. For non-standard names (e.g., `xyz`), declare them explicitly:

```python
Harness(..., amount_arguments={"refund_payment": "xyz"})
# or on the decorator:
@harness.govern(amount_argument="xyz")
def refund_payment(account_id: str, xyz: float) -> dict: ...
```

Opt into strict mode with `unclassified_numeric="deny"` so any **numeric** argument detection cannot classify is treated as an amount rather than only warning (default `"warn"`). Text-encoded or spelled-out amounts are not covered by `unclassified_numeric`; declare them via `amount_arguments`. Declare `amount_arguments={"my_tool": []}` to mark a tool as moving no money.
</details>

<details>
<summary><strong>Audit policy & flushing</strong></summary>

Audit tracing writes local JSONL files under `.airframe/traces/` by default (`trace=False` disables it). If the trace cannot be written, execution refuses by default (`audit_policy="fail_closed"`); pass `audit_policy="best_effort"` to log a warning and execute anyway. Call `harness.flush()` / `harness.close()` (or use `with Harness(...) as harness:`) to fsync and close the trace file.
</details>

<details>
<summary><strong>OpenTelemetry export</strong></summary>

Install the optional bridge with `pip install 'airframe-harness[otel]'`. Airframe continues to write its JSONL audit log; mirroring spans to OpenTelemetry is opt-in:

```python
import os
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from airframe import AirframeTracer

os.environ["AIRFRAME_OTEL"] = "1"
os.environ.setdefault("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
provider = TracerProvider()
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
trace.set_tracer_provider(provider)

tracer = AirframeTracer()
with tracer.start_span("example", kind="tool"):
    pass
provider.shutdown()
```

Setting `OTEL_EXPORTER_OTLP_ENDPOINT` also enables the bridge. Installing the extra alone does not configure an exporter or enable mirroring.
</details>

## Documentation

- **[Getting started](docs/getting-started.md)** — step-by-step from `airframe demo` to production wiring
- **[What Airframe blocks vs. what your app brings](docs/boundary.md)** — half-page boundary summary
- **[API reference](docs/API.md)** — tools, budget, sensors, PII, guards, adapters, telemetry
- **[ADR 0002](docs/adr/0002-budget-concurrency-model.md)** — budget gate concurrency model
- **[ADR 0003](docs/adr/0003-stall-breaker-scoping.md)** — stall breaker scoping
- **[Security policy](SECURITY.md)** — reporting vulnerabilities and past advisories

## Roadmap & honest limits

**Shipped:** allowlists, argument-aware & identity-bound approvals, call-bound single-use approval tokens (#52), `policy.yaml` front door (#34), real MCP stdio server example (#44), atomic budget gating, executable guards, Presidio PII sensor, JSONL/OTel traces, MCP / LangGraph / OpenAI Agents SDK / CrewAI adapters, denial report CLI.

**Next:**
1. **Velocity / structuring checks** (#49)
2. **Durable approval gate** — pause, persist, resume (#10)
3. **Prompt-injection sensor** (#12) & **Google ADK adapter** (#38)
4. **Signed, exportable audit traces** (#47)

**Honest limits today:**
- Budget gating is **in-process** only (see [ADR 0002](docs/adr/0002-budget-concurrency-model.md)); cross-process quota leases are not built yet.
- Approvals are **synchronous** (durable pause/resume is tracked in #10).
- Auto-detected amount names and text parsing are best-effort; declare `amount_arguments` for money fields (including text-encoded amounts) or enable `unclassified_numeric="deny"` for strict enforcement on numeric arguments.
- PII redaction is best-effort — use `mode="block"` or keep sensitive data out of prompts for hard requirements.

## Developing

```bash
git clone https://github.com/write2munish/airframe.git
cd airframe
pip install -e ".[dev,langgraph,pii,mcp,otel,openai-agents,crewai,yaml]"
python -m spacy download en_core_web_sm   # PII tests/example only
pytest tests/unit -v
ruff check --select E4,E7,E9,F,I src tests examples
```

The former agent runtime (workflow packs, topologies, isolation) is archived on `archive/runtime-v0.1`; `main` is the governance core only.

## License

MIT
