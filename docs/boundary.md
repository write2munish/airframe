# What Airframe Blocks vs. What Your App Brings

**Your app decides what is true. Airframe enforces the boundary before the tool runs — and records what happened.**

Airframe is intentionally framework-neutral. It has no access to your bank, cloud, CRM, or identity provider, so it enforces the **governance layer** while your app supplies the **domain facts**.

---

## What Airframe blocks out of the box

| Risk | Blocked by |
| :--- | :--- |
| Agent calls a tool it was never granted | Explicit `allowed_tools` allowlist |
| High-value or sensitive action runs unattended | `HumanApprovalGate` + `ApprovalRule` (`gt`, `lt`, `equals`, dotted paths) |
| Approval reused, expired, or args swapped after "yes" | Single-use `CallBoundApprovalStore` (on by default) |
| Weak or stale approval, or wrong delegation scope | `ApprovalDecision` + `Delegation` (freshness, step-up auth, ceilings) |
| Parallel calls burn past budget, or tool fails in a loop | `BudgetTracker` (atomic in-process reserve) + `StallDetector` |
| Unaudited execution | Local JSONL trace (`0600`, `audit_policy="fail_closed"` by default) |

*Also built-in as opt-in helpers you wire in:* `PresidioPIISensor` (`[pii]` extra, `mode="block"` or `"redact"`), `ExecutableGuard` / `PayloadBounds`, `SensorPipeline`, and `policy.yaml` validation (`airframe check`).

---

## The 3 checks your app brings

1. **Is the target right?**
   Airframe only checks targets when an action hits the approval path (`payload_resolver`). Your app verifies *who* or *where* every call touches — known payee, right environment, valid CRM recipient, matching order — including look-alikes and small under-limit calls.

2. **Does the payload match the story?**
   Airframe checks tool arguments and declared numeric fields (`amount_arguments` / `unclassified_numeric="deny"`). Your app decodes opaque payloads (signing blobs, Terraform plans, SQL queries), checks external gates (CI green, deploy freeze, category rules), and never trusts the model's prose summary.

3. **Who acted, and what happened on timeout?**
   Airframe *records* identity fields and blocks re-approving `"unknown"` calls, but it does not log anyone in or call upstream APIs. Your app authenticates agents/humans in your IdP, enforces `approver ≠ requester` when needed, and reconciles timed-out side effects by `idempotency_key` before retrying.

---

## Two honest runtime limits today (`v0.6.0`)

- **In-process, synchronous:** `BudgetTracker` and `CallBoundApprovalStore` live in memory per process ([ADR 0002](adr/0002-budget-concurrency-model.md)), and approvals block synchronously.
- **Local unsigned traces:** `.airframe/traces/` JSONL is local and stops on the first denial.

**Next:** [Getting Started](getting-started.md) · [API Reference](API.md)
