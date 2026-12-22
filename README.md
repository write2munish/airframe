# ✈️ Airframe

> **The governance harness for AI agents: executable guards, atomic budget gating, approval gates and audit traces — outside the prompt, where the model cannot negotiate them away.**

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![CI](https://github.com/write2munish/airframe/actions/workflows/ci.yml/badge.svg)](https://github.com/write2munish/airframe/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/airframe-harness.svg)](https://pypi.org/project/airframe-harness/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Keep your framework and your model — LangGraph included. Airframe is the
governance layer around them: tool allowlists, human-approval gates, hard
spend ceilings reserved atomically before a call runs, and sensors that
check outputs in code — not rules in a prompt the model can argue with.

In aerospace, an **airframe** is the structure around the engine —
controls, sensors and safety barriers that hold whichever engine you
mount. Same idea, for agents.

![airframe demo and trace](assets/demo.svg)

## ⚡ 60-second proof (0 API keys)

```bash
pip install airframe-harness
airframe demo
```

A payments agent that may read a balance tries three things it must not
do. Every denial happens in code, before execution:

```text
ALLOW  get_balance -> {'account_id': 'acct_42', 'balance_inr': 12500}
DENY   refund_payment -> Disallowed tool 'refund_payment' invoked. Allowed: [...]
DENY   delete_customer_record -> Operation rejected by human operator: ...
DENY   budget reserve $25.00 -> Cost budget exceeded on pre-flight reserve: ...
```

That is the whole idea: **authorisation, limits and operability for
agents, enforced like payments infrastructure** — because a limit the
model can talk its way past is not a limit.

## What governance means here

| Threat | Mechanism, in code |
| :--- | :--- |
| Agent calls a tool it was never granted | **Tool allowlist** — non-allowlisted calls denied before execution |
| Agent does something destructive | **Human-approval gate** — destructive tools pause for a person, snake_case names included |
| Agent burns budget in a retry loop | **Atomic budget gating** — reserve before the call, reconcile after, refund on failure ([ADR 0002](docs/adr/0002-budget-concurrency-model.md)) |
| Agent output violates the contract | **Executable guards + sensors** — deterministic, semantic and LLM-judge tiers with fast-fail |
| PII leaks into prompts, logs or traces | **Presidio PII sensor** — redacts before use, audits entity types only (`airframe-harness[pii]`) |
| Nobody can reconstruct what happened | **Audit traces** — every turn, tool call and denial in a trace tree |

## 🚀 Use it

Python 3.10+. Plain callables, governed:

```python
import asyncio
from airframe import BudgetExceededError, BudgetTracker, HumanApprovalGate, ToolRegistry, ToolRunner

def get_balance(account_id: str) -> dict:
    """Read an account balance."""
    return {"account_id": account_id, "balance_inr": 12500}

def refund_payment(account_id: str, amount_inr: float) -> dict:
    """Issue a refund. Registered, but not allowlisted below."""
    return {"refunded_inr": amount_inr}

async def main():
    registry = ToolRegistry()
    registry.register(get_balance)
    registry.register(refund_payment)
    runner = ToolRunner(registry=registry, allowed_tools=["get_balance"],
                        approval_gate=HumanApprovalGate(),
                        approval_callback=lambda _action: False)
    print(await runner.execute("get_balance", {"account_id": "acct_42"}))
    # ALLOW: success=True, balance returned
    print(await runner.execute("refund_payment",
                               {"account_id": "acct_42", "amount_inr": 99999}))
    # DENY: success=False, "Disallowed tool 'refund_payment' invoked"
    try:
        BudgetTracker(max_cost_usd=1.00).reserve(estimated_cost_usd=25.00)
    except BudgetExceededError:
        print("DENY: budget ceiling, before any spend")

asyncio.run(main())
```

Or mount it on LangGraph tools you already have
(`pip install 'airframe-harness[langgraph]'`):

```python
from airframe.integrations.langgraph import govern_tools

tools = govern_tools(
    [get_balance, refund_payment],          # your LangChain tools
    allowed_tools=["get_balance"],          # refund is denied before execution
    approval_callback=lambda action: False, # human says no to destructive tools
)
# hand `tools` to ToolNode / bind_tools as usual
```

Optional extras: `airframe-harness[pii]` (Presidio redaction),
`airframe-harness[langgraph]`.

### OpenTelemetry

Install the optional bridge with `pip install 'airframe-harness[otel]'`.
Airframe continues to write its JSONL audit log; mirroring spans to
OpenTelemetry is opt-in. Configure a tracer provider and exporter in your
application before creating an `AirframeTracer`. For an OTLP/HTTP collector:

```python
import os
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from airframe.telemetry import AirframeTracer

os.environ["AIRFRAME_OTEL"] = "1"
os.environ.setdefault("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
provider = TracerProvider()
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
trace.set_tracer_provider(provider)

tracer = AirframeTracer()
with tracer.start_span("example", kind="tool"):
    pass
provider.shutdown()  # Flush before the application exits.
```

Run an OTLP/HTTP collector at the configured endpoint and inspect its trace
backend for the `example` span. Alternatively, setting
`OTEL_EXPORTER_OTLP_ENDPOINT` enables the bridge and configures the OTLP
exporter's base endpoint. Installing the extra alone does not configure an
exporter or enable mirroring.

## Examples

Every capability has a runnable example, 0 API keys unless noted:

| Example | Shows |
| :--- | :--- |
| [`payments_agent_denial.py`](examples/payments_agent_denial.py) | Allowlist, approval and budget denials |
| [`langgraph_governance.py`](examples/langgraph_governance.py) | Governance mounted on LangGraph tools |
| [`pii_redaction.py`](examples/pii_redaction.py) | PII redaction/block (`[pii]` extra + spaCy model) |
| [`sensors_and_guards.py`](examples/sensors_and_guards.py) | Sensor tiers, custom sensor, payload guards |
| [`budget_and_traces.py`](examples/budget_and_traces.py) | Budget lifecycle + audit traces |
| [`identity_bound_approval.py`](examples/identity_bound_approval.py) | Who approved, under what delegation: stale-auth / expired-delegation denials |
| [`mcp_governance.py`](examples/mcp_governance.py) | MCP tool calls governed, mock server, 0 keys |
| [`openai_agents_governance.py`](examples/openai_agents_governance.py) | Governance mounted on OpenAI Agents SDK tools, 0 keys |
| [`crewai_governance.py`](examples/crewai_governance.py) | Governance mounted on CrewAI tools, 0 keys |

## CLI

```bash
airframe demo        # flagship denial proof, 0 keys
airframe info        # version and governance surface
airframe trace       # latest audit trace tree (--json for CI)
```

## Documentation

- **[API reference](docs/API.md)** — tools, budget, sensors, PII, guards, LangGraph, telemetry
- **[ADR 0002](docs/adr/0002-budget-concurrency-model.md)** — budget gate concurrency model

## How Airframe compares

Airframe is not an orchestration framework — it is the governance layer
you mount on one. Honest comparison (✅ built-in, ◐ partial / via
callbacks or hosted platform, — not a feature):

| Capability | LangGraph | CrewAI | OpenAI Agents SDK | Google ADK | Airframe |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Orchestration / agent runtime | ✅ | ✅ | ✅ | ✅ | — (by design) |
| Framework-neutral governance layer | — | — | — | — | ✅ |
| Human approval before tool execution | ✅ interrupt | ◐ hooks | ◐ guardrails | ◐ callbacks | ✅ |
| Argument-aware approval (e.g. refund > ₹5,000) | ◐ hand-rolled | ◐ hand-rolled | ◐ hand-rolled | ◐ hand-rolled | ✅ ApprovalRule |
| Atomic pre-flight budget reserve | — | — | — | — | ✅ |
| MCP tool-call gating | ◐ adapter | ◐ adapter | ◐ local MCP | ◐ callbacks | ✅ govern_mcp_session |
| Standalone audit log (no hosted platform) | ◐ LangSmith | ◐ AMP | ◐ dashboard | ◐ OTEL | ✅ JSONL traces |
| PII redaction sensor | — | — | — | — | ✅ Presidio |

Keep your framework for orchestration. Add Airframe for authorisation,
limits and audit.

## Roadmap

Shipped: executable guards, atomic budget gating, approval gates, audit
traces, LangGraph + MCP mounting, PII redaction, shared Harness pipeline. Next, in order:

1. **Durable approval gate** — pause, persist, resume after a human decides
2. **Prompt-injection sensor**
3. ~~OpenAI Agents SDK adapter~~ — shipped (`airframe.integrations.openai_agents`)
4. ~~OpenTelemetry packaging~~ — shipped the optional bridge as an installable extra

Honest limits today: budget gating is in-process (ADR 0002); approval is
synchronous (durable pause/resume is roadmap). Starter issues track each item.

## Developing

```bash
git clone https://github.com/write2munish/airframe.git
cd airframe
pip install -e ".[dev,langgraph,pii]"
python -m spacy download en_core_web_sm   # PII tests/example only
pytest tests/unit -v
ruff check --select E4,E7,E9,F,I src tests examples
```

The former agent runtime (workflow packs, topologies, isolation) is
archived on the `archive/runtime-v0.1` branch; main is the governance
core only.

## License

MIT
