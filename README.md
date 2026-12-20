# ✈️ Airframe

> **The governance harness for AI agents: executable guards, atomic budget gating, approval gates and audit traces — outside the prompt, where the model cannot negotiate them away.**

$$\text{Agent} = \text{Engine (Model)} + \text{Airframe (Harness)}$$

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![CI](https://github.com/write2munish/airframe/actions/workflows/ci.yml/badge.svg)](https://github.com/write2munish/airframe/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/airframe-harness.svg)](https://pypi.org/project/airframe-harness/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Keep your framework and your model — LangGraph included. Airframe is the governance layer around them:
tool allowlists, human-approval gates, hard spend ceilings reserved
atomically before a call runs, and sensors that check outputs in code —
not rules in a prompt the model can argue with.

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

### What governance means here

| Threat | Mechanism, in code |
| :--- | :--- |
| Agent calls a tool it was never granted | **Tool allowlist** — non-allowlisted calls denied before execution |
| Agent does something destructive | **Human-approval gate** — destructive tools pause for a person, snake_case names included |
| Agent burns budget in a retry loop | **Atomic budget gating** — reserve before the call, reconcile after, refund on failure (ADR 0002) |
| Agent output violates the contract | **Executable guards + sensors** — deterministic, semantic and LLM-judge tiers with fast-fail |
| Nobody can reconstruct what happened | **Audit traces** — every turn, tool call and denial in a trace tree |
| PII leaks into prompts, logs or traces | **Presidio PII sensor** — redacts before use, audits entity types only (`pip install airframe-harness[pii]`) |

---

## Overview

In aerospace, an **airframe** is the structure around the engine —
controls, sensors and safety barriers that hold whichever engine you
mount. Airframe is that structure for agents: keep your framework and
model, mount governance around them.

- **Governance first**: allowlists, approval gates, atomic budget gating, audit traces (table above)
- **Executable guards + sensors**: Pydantic contracts and deterministic/semantic/LLM-judge checks with self-repair, not prose rules
- **Framework-neutral**: plain callables, LangGraph tools today (`airframe.integrations.langgraph`), MCP next
- **Slim core**: governance, tools, sensors, telemetry, guards — the former agent runtime (packs, topologies, isolation) is archived on the `archive/runtime-v0.1` branch

---

## ⚡ Installation & Quickstart

### 1. Install

```bash
pip install airframe-harness
airframe --version
```

Python 3.10+. No API keys needed for the demo below.

### 2. See governance deny, in 60 seconds (0 API keys)

```bash
airframe demo
```

Source: [`examples/payments_agent_denial.py`](examples/payments_agent_denial.py) (same logic, readable).

### 3. Mount it on your stack

Plain callables via `ToolRunner`, or LangGraph tools via
`airframe.integrations.langgraph.govern_tools` — see the code example below.
Optional extras: `airframe-harness[pii]` (Presidio redaction),
`airframe-harness[langgraph]`.

### Developing Airframe itself

```bash
git clone https://github.com/write2munish/airframe.git
cd airframe
pip install -e ".[dev]"   # or: uv pip install -e ".[dev]"
PYTHONPATH=src pytest tests/unit -v
ruff check --select E9 src tests
```

---

## 🚀 30-Second Code Example

Governance in code, no API key — an allowlisted tool runs, a
non-allowlisted tool is denied before execution, and an over-ceiling
budget reservation raises:

```python
import asyncio
from airframe import BudgetTracker, HumanApprovalGate, ToolRegistry, ToolRunner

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
    BudgetTracker(max_cost_usd=1.00).reserve(estimated_cost_usd=25.00)
    # raises BudgetExceededError before any spend

asyncio.run(main())
```

Mount it on LangGraph tools you already have:

```bash
pip install 'airframe-harness[langgraph]'
```

```python
from airframe.integrations.langgraph import govern_tools

tools = govern_tools(
    [get_balance, refund_payment],          # your LangChain tools
    allowed_tools=["get_balance"],          # refund is denied before execution
    approval_callback=lambda action: False, # human says no to destructive tools
)
# hand `tools` to ToolNode / bind_tools as usual
```

Runnable: [`examples/langgraph_governance.py`](examples/langgraph_governance.py), [`examples/pii_redaction.py`](examples/pii_redaction.py), [`examples/sensors_and_guards.py`](examples/sensors_and_guards.py), [`examples/budget_and_traces.py`](examples/budget_and_traces.py).

Full version with the human-approval denial:
[`examples/payments_agent_denial.py`](examples/payments_agent_denial.py).

---

## 🗺️ Roadmap

Shipped in v0.1.0: executable guards, atomic budget gating, approval
gates, audit traces, LangGraph mounting, PII redaction. Next, in order:

1. **MCP governance** — wrap MCP tool calls in the same
   allowlist / budget / approval / audit path
2. **More framework adapters** — LangGraph shipped (`airframe.integrations.langgraph`);
   OpenAI Agents SDK next
3. **Durable approval gate** — pause, persist, resume after a human decides
4. **Prompt-injection sensor** (PII redaction shipped: `PresidioPIISensor`, `airframe-harness[pii]`)
5. **OpenTelemetry packaging** — the optional bridge exists; ship it as an installable extra with docs

Honest limits today: budget gating is in-process (ADR 0002); there is no
MCP client/server yet. Starter issues track each item.

---

## CLI

```bash
airframe demo        # flagship denial proof, 0 keys
airframe info        # version and governance surface
airframe trace       # latest audit trace tree (--json for CI)
```

---

## Documentation

* **[docs/API.md](docs/API.md)**: API reference — tools, budget, sensors, PII, guards, LangGraph, telemetry.
* **[docs/adr/0002-budget-concurrency-model.md](docs/adr/0002-budget-concurrency-model.md)**: ADR 0002: Budget Gate Concurrency Model — in-process atomic reservation.
* **Examples**: [`examples/payments_agent_denial.py`](examples/payments_agent_denial.py), [`examples/langgraph_governance.py`](examples/langgraph_governance.py), [`examples/pii_redaction.py`](examples/pii_redaction.py), [`examples/sensors_and_guards.py`](examples/sensors_and_guards.py), [`examples/budget_and_traces.py`](examples/budget_and_traces.py)
* **Archived runtime**: workflow packs, topologies and isolation from v0.1 live on the `archive/runtime-v0.1` branch.
