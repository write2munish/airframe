# ADR 0002: Budget Gate Concurrency Model — In-Process Atomic Reservation vs. Cross-Process & Lock-File Accounting

* **Status:** Accepted (amended 2026-12-24, §7)
* **Date:** 2026-11-11
* **Deciders:** Core Engineering Team
* **Tags:** `architecture`, `governance`, `concurrency`, `budget`, `toctou`, `orchestration`
* **Note:** Runtime components named below (`WorkflowRunner`, `SupervisorAgent`) are archived on `archive/runtime-v0.1`; the budget model itself is governance core. Settlement semantics in §3–§5 were amended 2026-12-24 — §7 is authoritative where they differ.
* **Related:** [`src/airframe/governance/budget.py`](../../src/airframe/governance/budget.py), [`src/airframe/harness.py`](../../src/airframe/harness.py), [`tests/unit/test_governance_core.py`](../../tests/unit/test_governance_core.py), [ADR 0003](0003-stall-breaker-scoping.md)

---

## 1. Context & Problem Statement

In Phase 1 of Airframe's correctness gates, [`tests/unit/test_governance_core.py`](../../tests/unit/test_governance_core.py) proved a Time-of-Check to Time-of-Use (**TOCTOU**) concurrency hazard in budget enforcement:

* `BudgetTracker` previously offered only `record_usage(input_tokens, output_tokens, cost_usd)`, invoked **post-hoc** after `await adapter.invoke_contract(...)` returned.
* When $N$ concurrent async workers share one `BudgetTracker` with a tight ceiling (e.g., 6 workers racing on a 100-token cap at 80 tokens/call), every coroutine observes unexhausted committed totals before hitting `await`, dispatches all $N$ model calls in parallel, and overshoots the budget $N$-fold ($480 > 100$) before `BudgetExceededError` finally fires too late.
* Similarly, `SupervisorAgent.delegate_subtask` (`src/airframe/orchestration/supervisor.py`) previously spawned child coroutines with `asyncio.create_task(runner(subtask))` without gating task creation against remaining budget headroom or reclaiming leaked reservations when tasks fail or cancel.

This forces an explicit architectural decision on Airframe's worker execution model and budget synchronization primitive:

> **What worker execution boundary does Airframe's runtime target today (in-process vs. cross-process), and how must `BudgetTracker` synchronize concurrent admission (in-process atomic reservation ledger vs. OS advisory lock files vs. an external quota service)?**

---

## 2. Execution Topology Analysis: In-Process vs. Cross-Process Workers

Inspecting Airframe's runtime components clarifies the exact boundary of shared execution today:

| Component | Module | Execution Primitive | Shared State Scope |
| :--- | :--- | :--- | :--- |
| **`WorkflowRunner`** | `src/airframe/runner/engine.py` | Single `BudgetTracker` per `run()` | Single Python process (coroutine tasks) |
| **`SupervisorAgent`** | `src/airframe/orchestration/supervisor.py` | `asyncio.create_task(runner(subtask))` | Single event loop / process |
| **`EventBus` & `LifecycleManager`** | `src/airframe/ipc/{bus,lifecycle}.py` | In-memory `asyncio.Queue` & `asyncio.Task` registry | Single Python process |
| **`DiskStateManager` & `WorktreeManager`** | `src/airframe/state/disk.py`, `src/airframe/isolation/worktree.py` | `fcntl.flock` + `fsync` JSON/markdown files | Cross-process crash durability on disk |

Airframe's model calls, tool loops, and supervisor/worker delegation execute under an **In-Process Worker Model**: workers are concurrent `asyncio` tasks (and optionally worker threads sharing one `BudgetTracker` instance) living inside a single host OS process. Cross-process OS workers communicating over sockets or containers are out of scope for the governance core.

---

## 3. Options Considered

### Option 1: Post-Hoc Accounting Only (`record_usage` After Completion) — *Rejected*
Commit token and dollar totals only after an LLM invocation finishes.

* **Why rejected:** Disproved by Phase 1's TOCTOU test. Permits arbitrary $N$-fold overshoot bounded only by concurrency fan-out.

### Option 2: Advisory Lock Files (`fcntl.flock` Around Budget Reads/Writes) — *Rejected*
Persist budget state to a temporary file protected by POSIX `fcntl.flock` before/after model calls.

* **Cons:**
  * **Wrong abstraction for in-process coroutines:** Holding an `flock` across `await adapter.invoke_contract(...)` would block OS threads inside an async event loop and serialize parallel workers behind every slow HTTP round-trip; releasing the lock before `await` without a reservation ledger does not close the TOCTOU race at all.
  * **Unnecessary filesystem overhead & failure modes:** Adds file-descriptor creation, temp-directory lifecycle, and stale-lock cleanup onto pure in-memory unit runs and high-frequency LLM dispatch paths, and behaves inconsistently across Windows/virtualized filesystems.
  * `fcntl.flock` in Airframe is reserved strictly for durable disk artifacts (`DiskStateManager`, `WorktreeManager`) where cross-process file mutation actually occurs.

### Option 3: In-Process Atomic Reservation Ledger (`threading.Lock` + `reserve` / `reconcile` / `refund` / `release`) — *Selected*
Model budget accounting as a two-phase in-memory ledger protected by a short-lived `threading.Lock`:

1. **Debit Reserve (Pre-Flight Admission):** Before spawning a worker (`asyncio.create_task`) or invoking a model (`await adapter.invoke_contract(...)`), atomically check `(committed + reserved + requested) <= ceiling` and create a unique `BudgetReservation` hold.
2. **Preserve Async Parallelism:** `BudgetTracker._lock` protects only microsecond-scale in-memory arithmetic and dict updates — it is **never held across `await`**. Up to $K$ workers that legitimately fit inside remaining budget still execute in parallel.
3. **Reconcile on Completion:** When `await adapter.invoke_contract(...)` succeeds, atomically remove the reservation hold, commit actual `input_tokens`, `output_tokens`, and `cost_usd`, and validate actual ceilings.
4. **Refund / Release on Failure or Cancellation:** In `except BaseException:` / `finally:` guards, release unspent reservations back to the pool so failed retries, timeouts, or cancelled subtasks never leak phantom "ghost debt." *(Amended §7: settlement follows outcome knowledge — executed failures book the estimate, only never-executed calls refund.)*

* **Pros:** Zero disk I/O latency, works across both single-event-loop `asyncio` tasks and multi-threaded `ThreadPoolExecutor` harnesses, zero new runtime dependencies, and deterministic in-flight admission bounds.
* **Cons:** Enforces ceilings within a single OS process only; independent OS processes running separate `BudgetTracker` instances do not see each other's holds.

### Option 4: External Transactional Quota Service (SQLite WAL / Redis / HTTP Lease Server) — *Deferred*
Back `BudgetTracker` with an external transactional store using TTL leases.

* **Why deferred:** Adds operational setup friction and latency disproportionate to Airframe's in-process governance core.

---

## 4. Decision & System Invariants

We adopt **Option 3: In-Process Worker Model with an Atomic Pre-Flight Reservation Ledger** (`BudgetTracker.reserve`, `reconcile`, `refund`, `release`), **not budget lock files**.

```mermaid
sequenceDiagram
    participant W as Worker Coroutine / Supervisor
    participant BT as BudgetTracker (threading.Lock)
    participant M as ModelAdapter.invoke_contract

    W->>BT: reserve(est_tokens, est_cost)
    alt projected > max_tokens or max_cost_usd
        BT-->>W: raise BudgetExceededError (no await / no create_task)
    else headroom available
        BT-->>W: BudgetReservation(id, tokens, cost)
        W->>M: await invoke_contract(...) [parallel across admitted workers]
        alt model call succeeds
            M-->>W: ModelResponse(actual usage)
            W->>BT: reconcile(reservation, actual_in, actual_out, actual_cost)
        else exception / timeout / CancelledError
            W->>BT: refund(reservation)
        end
    end
```

### Mandatory Runtime Invariants

1. **Process Scope Guarantee:** A `BudgetTracker` instance enforces tight token and USD ceilings deterministically across all concurrent `asyncio` tasks and OS threads inside one Airframe process.
2. **Pre-Flight Check-and-Debit:** Every model dispatch path in `WorkflowRunner` (single-agent direct, single-agent multi-turn ReAct, orchestrator planning, orchestrator synthesis) MUST `reserve()` before `await adapter.invoke_contract(...)`.
3. **Pre-Spawn Supervisor Guard:** `SupervisorAgent.delegate_subtask` MUST `reserve()` before calling `asyncio.create_task(...)` and MUST `release()` the reservation inside an unconditional `finally:` block across success, exception, and cancellation. `BudgetExceededError` must propagate rather than being coerced into a silent `FAILED` handoff.
4. **Never Hold Locks Across `await`:** `BudgetTracker._lock` must remain strictly synchronous and non-blocking so unrelated async tasks cannot deadlock on an awaited coroutine holding the lock.
5. **Conservative Pre-Flight Token Floor:** Pre-flight estimation charges `max(min_output_floor, estimated_prompt_tokens + min_output_floor)` so tight token ceilings prevent excessive concurrent dispatches even before response token counts are known, while cost estimation tracks observed `cost_usd / total_tokens` rate once committed telemetry exists.

---

## 5. Consequences

### Positive
* Closes the $N$-worker TOCTOU overshoot gate (`test_governance_core.py`) without serializing model HTTP calls or creating filesystem lock files.
* Eliminates silent reservation leaks across failed model calls, timeouts, and cancelled asyncio tasks via idempotent `refund`/`release` and bounded hold expiry (§7).
* Preserves backward compatibility for direct `BudgetTracker.record_usage(...)` unit callers while making all mutations thread-safe.

### Negative / Tradeoffs
* **Single-process boundary:** Two separate CLI invocations or future OS-level worker subprocesses do not share one `BudgetTracker` limit unless a parent coordinator aggregates leases.
* **Cold-start cost opacity:** Before the first model call completes (`total_tokens == 0`), a workflow with a tight `max_cost_usd` ceiling and generous `max_tokens` ceiling relies on fallback cost estimation until the first response establishes an observed cost-per-token rate (unless explicit `estimated_cost_usd` is provided on subtask metadata).

---

## 6. Tipping Points for Cross-Process Budget Coordination

Revisit this ADR and introduce an external transactional lease backend (e.g., SQLite WAL store on local host or Redis/RPC TTL leases across containers/nodes) when any of the following occur:

| Trigger | Concrete Threshold | Migration Path |
| :--- | :--- | :--- |
| **1. Subprocess Worker Pools** | `SupervisorAgent` delegates work across `multiprocessing` / `subprocess` workers that invoke `ModelAdapter` directly. | Extract `BudgetLedger` protocol behind `BudgetTracker`; swap in-process dict for SQLite `BEGIN IMMEDIATE` reservation rows with PID/lease TTL. |
| **2. Containerized Execution** | `"container"` workspace agents hold provider credentials directly inside isolated Docker/MicroVM runtimes. | Proxy model calls through a host quota sidecar issuing short-lived `BudgetReservation` leases over IPC/HTTP. |
| **3. Multi-Host / Tenant SaaS Quotas** | Multiple Airframe coordinator replicas serve one shared tenant spending cap. | Back the reservation ledger with Redis Lua atomic scripts or transactional DB leases with expiry reaping. |

---

## 7. Amendment (2026-12-24): Hold Lifecycle, Pin Deadline, Unknown-Outcome Settlement

Reviewer rounds on issue #70 probed the seams §3–§5 left
unspecified: approval outliving a hold's TTL, a hold expiring
mid-execution, cancellation while a sync worker thread keeps
running, and tools that spend then fail. The decisions below are
implemented in `BudgetTracker` (`governance/budget.py`) and the
`Harness.call` pipeline (`harness.py`); where they differ from
§3–§5, this section wins.

### 7.1 Hold lifecycle

1. **Reserve** atomically before execution (`Harness.call`
   reserves `estimated_cost_usd` when a budget is configured;
   direct `BudgetTracker` callers may also reserve tokens).
   Expired holds are swept lazily first — no background thread.
2. **TTL expiry:** a hold not settled within
   `reservation_ttl_seconds` (default 300s, `None` disables,
   per-hold override on `reserve`) is released by the lazy sweep
   on the next reserve/check, emitting a
   `budget:reservation_expired` audit span and the
   `on_reservation_expired` callback. Late `reconcile` commits
   actuals only; late `refund` is a no-op — budget is never
   credited twice.
3. **Renew before execution:** approval can outlive the TTL, so
   immediately before invocation the hold is renewed — an active
   hold is extended, an expired hold is re-reserved, and if the
   freed budget was taken the call denies *before* its side
   effect rather than failing at reconcile after execution.
4. **Pin with a bounded deadline:** the renewed hold is pinned
   for execution. Pinning extends expiry to an execution
   deadline — `pin_ttl_seconds` if configured, else 10x
   `reservation_ttl_seconds` — it does **not** clear expiry.
   Clearing it (the first implementation) let a hung sync worker,
   whose thread cannot be killed, lock its budget permanently and
   defeat TTL reclaim. Past the deadline the sweep reclaims the
   hold; a worker that later finishes still settles (late
   reconcile commits actuals, late refund no-ops), so the
   overspend window is bounded by the deadline — precisely:
   at most the sum of the estimates of calls that outlive their
   pin deadline and then settle, since each such hold may have
   been re-reserved meanwhile. That residual is inherent to
   reclaiming hung workers (the alternative, never reclaiming,
   is the permanent lockout above); sizing `pin_ttl_seconds`
   above real execution windows keeps the set empty in
   practice. Only explicit
   `reservation_ttl_seconds=None` with no `pin_ttl_seconds`
   leaves a pinned hold unbounded — an operator choice, not a
   default. Long-running tools should size
   `reservation_ttl_seconds` / `pin_ttl_seconds` to their real
   execution window.
5. **Atomic settlement:** `reconcile` checks the effective total
   (new committed + other active holds) before mutating; a failed
   reconcile commits nothing and keeps the hold for retry.
   `record_usage` respects active reservations and is
   commit-then-raise: spend that happened stays booked even past
   the ceiling. A final commit crossing the ceiling after
   execution books the spend, logs the breach, and keeps the
   executed result — the next reserve denies.

### 7.2 Settlement follows outcome knowledge, not success

| Outcome | Settlement |
| :--- | :--- |
| Success | Reconcile estimate |
| Never executed (allowlist/validation/approval/budget denial) | Refund |
| Executed and raised (incl. charge-then-timeout, stall trip) | **Book the estimate** — outcome unknown |
| Executed, raised `NoSideEffectError` (tool attests rejection before any side effect) | Refund — outcome known; still counts toward the stall breaker |
| Cancelled before execution / during approval | Refund |
| Cancelled mid-execution (async) | Book the estimate — outcome unknown |
| Cancelled, sync worker still running | Hold kept (pinned, bounded §7.1.4); settle on worker outcome — success or failure both book, a never-awaited coroutine refunds |
| Audit write failed after execution | Commit stands; `AuditWriteError` surfaces with the result |

Refunding an executed failure understates spend and funds a
blind retry of a call whose side effect may already stand — the
payments unknown-outcome rule: never guess, never refund money
that may have moved. The estimate is the bounded charge; tools
that report actual spend reconcile it via `record_usage`.

### 7.3 Cancellation is never masked

`CancelledError` / `KeyboardInterrupt` / stall propagate as
themselves even when the audit write also fails, so
`task.cancelled()` stays true and task groups/timeouts see the
cancel. Sync tools and sync approval callbacks run on daemon
worker threads so they cannot freeze the event loop or hold
process exit hostage; a sync tool already running cannot be
killed, which is exactly the hung-worker case §7.1.4 bounds.

### 7.4 Invariants replacing §4 items 2, 3 and 5

The archived runtime's dispatch paths and token-floor estimation
no longer exist. Current invariants: every governed execution
reserves before invocation; the hold is renewed and pinned
immediately before execution; settlement follows §7.2; the
tracker lock is never held across `await` or tool execution.
The single-process boundary (§5, §6) is unchanged: ceilings bind
one `BudgetTracker` in one process, and cross-process quotas
still require the external lease backend deferred in §3 Option 4.
