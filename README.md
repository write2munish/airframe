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
- **Swappable engines**: Gemini, Claude, OpenAI-compatible, Ollama/vLLM adapters
- **Optional runtime**: workflow packs, topologies, worktree isolation and long-horizon state ship as proof surface under [`workflows/`](workflows/README.md) — not required to use the governance layer on your own stack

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

Then run a workflow pack offline and inspect its audit trace:

```bash
airframe run workflows/patch-verifier -i "Write solve(x: int) -> int" --mock --trace
airframe trace
```

Pack index: [workflows/README.md](workflows/README.md)

### 3. Run live (optional)

Set credentials only for the provider you plan to use; local Ollama works
with zero keys at `http://localhost:11434/v1`:

```bash
export GEMINI_API_KEY=...
export ANTHROPIC_API_KEY=...
export OPENAI_API_KEY=...
```

### Developing Airframe itself

```bash
git clone https://github.com/write2munish/airframe.git
cd airframe
pip install -e ".[dev]"   # or: uv pip install -e ".[dev]"
PYTHONPATH=src pytest tests/unit tests/integration -v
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

Runnable: [`examples/langgraph_governance.py`](examples/langgraph_governance.py).

Full version with the human-approval denial:
[`examples/payments_agent_denial.py`](examples/payments_agent_denial.py).

---

## 🗺️ Roadmap

Shipped in v0.1.0: executable guards, atomic budget gating, approval
gates, audit traces, swappable engines, workflow packs. Next, in order:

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

## Adding a Workflow

```bash
airframe init workflow my-task --light   # minimal single-file pack
airframe init workflow customer-support  # full multi-agent pack
airframe run workflows/my-task -i "..." --mock --trace
airframe test workflows/my-task --mock
airframe compare workflows/my-task --baseline gemini-2.0-flash --candidate claude-3-5-sonnet --mock
```

Step-by-step: [docs/WRITING_WORKFLOWS.md](docs/WRITING_WORKFLOWS.md)

### CLI tour

```bash
airframe demo                                   # flagship denial proof, 0 keys
airframe run workflows/patch-verifier -i "Write solve(x: int) -> int" --mock --trace
airframe run workflows/code-auditor-swarm -i "Audit login.py for SQL injection" --mock --trace
airframe trace                                  # latest audit trace tree (--json for CI)
airframe test workflows/pr-reviewer --mock      # semantic assertions + sensors, offline
airframe compare workflows/pr-reviewer --baseline gemini-2.0-flash --candidate claude-3-5-sonnet --mock
python3 workflows/java-jwt-triage/evolve.py     # regression-gated playbook evolution, 6 real bugs
```

---

## Documentation

* **[docs/WRITING_WORKFLOWS.md](docs/WRITING_WORKFLOWS.md)**: Step-by-step guide to creating `--light` and multi-agent Workflow Packs.
* **[docs/EXTENDING.md](docs/EXTENDING.md)**: Guide to extending adapters, tools, sensors, workspaces, topologies, traces, and self-improving loops.
* **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**: Core architectural principles, FR-1..FR-15 verification matrix, and NFRs.
* **[docs/adr/0001-workflow-vs-container-isolation.md](docs/adr/0001-workflow-vs-container-isolation.md)**: ADR 0001: Workflow-Level Isolation vs. Container-Based Isolation.
* **[docs/adr/0002-budget-concurrency-model.md](docs/adr/0002-budget-concurrency-model.md)**: ADR 0002: Budget Gate Concurrency Model — In-Process Atomic Reservation vs. Cross-Process & Lock-File Accounting.
