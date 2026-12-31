# Getting Started with Airframe

Airframe wraps your agent's tool calls so the model can never talk its way past your rules. You keep your model and framework — Airframe adds the safety layer around tool execution.

This guide walks you from **zero to a production-ready setup** in 6 small steps. Stop at whichever step matches your app today.

---

## Step 1 — See it work in 60 seconds

Install the package and run the built-in demo (no API keys needed):

```bash
pip install airframe-harness
airframe demo
```

You'll see one allowed call and three blocked calls — all stopped **before** the tool runs:

- Allowed read-only call (`get_balance`)
- Blocked tool not on the allowlist (`refund_payment`)
- Blocked sensitive call rejected by human (`delete_customer_record`)
- Blocked call over budget (`$25.00`)

Now inspect the trace Airframe wrote automatically:

```bash
airframe trace
airframe report
```

---

## Step 2 — Put a fence around your tools

Every Airframe setup starts with **one object** (`Harness`) and **an explicit allowlist**. Anything not in `allowed_tools` is denied before it runs.

What to wire:
- List only the tools this agent actually needs (`allowed_tools=[...]`; `[]` denies everything).
- Wrap each tool with `harness.wrap(fn)` (or `@harness.govern`).
- Keep `trace=True` (the default) so every allow and deny writes a local JSONL audit file (`0600`, fail-closed).

```python
from airframe import Harness

harness = Harness(allowed_tools=["get_balance"])
get_balance = harness.wrap(get_balance_fn)

# Test a policy decision without executing the tool:
harness.check("refund_payment", {"account_id": "acct_42", "amount_inr": 500})
```

**Good stopping point for prototypes:** Your agent can no longer call tools you never granted, and you have a trace of every attempt.

---

## Step 3 — Pause for a human on risky calls

When an allowed tool *is* risky (large refund, prod deploy, big export), add a `HumanApprovalGate` with rules and wire `approval_callback` to your Slack button, web UI, or CLI prompt.

What to wire:
- **Rules:** Use `ApprovalRule(tool, argument, gt=...)` or `equals=...` (dotted paths like `"plan.destroy_count"` also work).
- **Callback:** Receives `ApprovalRequest` (`.tool`, `.arguments`). Return `False` (or let it time out / raise) to **deny fail-closed**.
- **Exact-call binding:** `HumanApprovalGate` enables `CallBoundApprovalStore` by default. If arguments change between the human's "yes" and execution, Airframe denies with `approval_hash_mismatch`. If a token is replayed or expired, it denies.

```python
from airframe import ApprovalRule, Harness, HumanApprovalGate

harness = Harness(
    allowed_tools=["get_balance", "refund_payment"],
    approval_gate=HumanApprovalGate(
        rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
    ),
    approval_callback=ask_human_in_slack,  # timeout or error = deny
)
```

> **Tip for non-money tools (like DevOps):** A deploy tool has numbers like `traffic` or `replicas`. Pass `amount_arguments={"deploy": []}` once so strict mode (`unclassified_numeric="deny"`) knows that tool moves no money.

---

## Step 4 — Lock down *who* approved, *budget*, and *timeouts*

Before letting an agent touch real money or production, add three safeguards:

1. **Identity & step-up auth:** Return an `ApprovalDecision` (instead of a plain `bool`) with `approver`, `auth_method`, `authenticated_at`, and optional `Delegation`. Set `require_identity=True`, `max_auth_age_seconds=300`, and `allowed_auth_methods={"passkey"}` on `HumanApprovalGate`.
2. **Budget cap:** Pass `budget=BudgetTracker(max_cost_usd=1.00)` and `estimated_cost_usd=0.05`. Airframe reserves budget *before* calling the tool so parallel calls cannot overshoot.
3. **Timeout safety:** If a tool never ran (denied), Airframe refunds the hold. If a tool **ran and timed out**, Airframe **keeps the hold** — never blindly retry a side effect whose outcome is unknown. Only raise `NoSideEffectError` inside your tool when you are certain nothing happened (e.g., invalid input rejected before charging).

Also attach `StallDetector(stall_threshold=3, cooldown_seconds=60)` if you want repeated tool failures to pause automatically.

---

## Step 5 — Add the checks Airframe can't know

Airframe enforces **rules on tool calls**. It does not know your database, your cloud, or who a vendor really is. Run those checks right **before** calling the governed tool (and on outputs before returning them):

| Domain | Check your app supplies before calling the tool |
| :--- | :--- |
| **Payments** | Verify the payee in your registry (or external intel), decode any signing blob to match the billed amount & payer, and use `idempotency_key` on retries. |
| **DevOps** | Verify CI is green for that exact digest, check your deploy-freeze calendar, enforce `approver ≠ requester`, and verify rollout health before promoting. |
| **Data & Comms** | Confirm the recipient in your CRM/directory, classify the data, and run `PresidioPIISensor(mode="block")` on outbound text. |
| **Purchasing & Ops** | Confirm the order exists and matches the payee/amount, apply category risk rules (e.g., gift cards), and reconcile timed-out calls before retrying. |

*Two easy rules of thumb:*
- **Never trust the model's summary** — always show the human real resolved fields (`payload_resolver`) or facts your own code extracted (like `terraform show -json` counts).
- **Small calls can still hit the wrong target** — check unknown or look-alike destinations even when they are under your numeric limit.

---

## Step 6 — Move policy to YAML & mount your framework

Once your rules settle, pull them out of Python into a reviewed `policy.yaml` file and mount the same `Harness` onto whatever framework you use:

```bash
pip install 'airframe-harness[yaml]'
airframe check policy.yaml
```

```python
harness = Harness.from_policy("policy.yaml", approval_callback=ask_human_in_slack)

# Mount the same policy and trace anywhere:
session = harness.mcp(mcp_client_session)      # [mcp]
tools = harness.langgraph(my_tools)            # [langgraph]
tools = harness.openai_agents(my_tools)        # [openai-agents]
tools = harness.crewai(my_tools)               # [crewai]
```

In CI or incident review, inspect denials directly with `airframe report --json` or `airframe trace --json`.

---

## Before you go live (5-second check)

- [ ] `allowed_tools` contains only what this agent needs
- [ ] Risky calls require `ApprovalDecision` with real IdP identity and fresh auth
- [ ] `amount_arguments` declared for non-standard money fields (or `[]` for non-money tools)
- [ ] Your app checks target truth (payee, env, recipient, order) even on small calls
- [ ] Timed-out calls are reconciled before retrying — never retried blindly

---

## Limits to know today (`v0.6.0`)

- **In-process state:** `BudgetTracker` and `CallBoundApprovalStore` are per-process ([ADR 0002](adr/0002-budget-concurrency-model.md)).
- **Sync approvals:** Durable pause/persist/resume is planned ([#10](https://github.com/write2munish/airframe/issues/10)).
- **One denial at a time:** No collect-all multi-reason receipts, `pre_sensors` hook, or `WARN` tier yet ([#128](https://github.com/write2munish/airframe/issues/128)).
- **Unsigned local traces:** `.airframe/traces/` JSONL is local; signed exports ([#47](https://github.com/write2munish/airframe/issues/47)) and universal policy-version stamping ([#71](https://github.com/write2munish/airframe/issues/71)) are planned.
- **On the roadmap:** Under-limit destination policy ([#125](https://github.com/write2munish/airframe/issues/125)), layered caps ([#124](https://github.com/write2munish/airframe/issues/124)), category guardrails ([#127](https://github.com/write2munish/airframe/issues/127)), velocity checks ([#49](https://github.com/write2munish/airframe/issues/49)), separation of duties ([#68](https://github.com/write2munish/airframe/issues/68)), external proof anchors ([#116](https://github.com/write2munish/airframe/issues/116)), scoped outcome finality ([#126](https://github.com/write2munish/airframe/issues/126)), prompt-injection sensor ([#12](https://github.com/write2munish/airframe/issues/12)), and input provenance ([#131](https://github.com/write2munish/airframe/issues/131)).

**Next reads:** [What Airframe blocks vs. what your app brings](boundary.md) · [`docs/API.md`](API.md) · [`examples/policy.yaml`](../examples/policy.yaml) · Payments starter kit ([#120](https://github.com/write2munish/airframe/issues/120))
