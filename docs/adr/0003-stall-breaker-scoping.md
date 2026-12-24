# ADR 0003: Stall Breaker Scoping — Per-Tool Breaker with Cooldown vs. Global Failure Streak

* **Status:** Accepted
* **Date:** 2026-12-24
* **Deciders:** Core Engineering Team
* **Tags:** `architecture`, `governance`, `circuit-breaker`, `stall-detection`, `dos`
* **Related:** [`src/airframe/governance/budget.py`](../../src/airframe/governance/budget.py) (`StallDetector`), [`src/airframe/tools/runner.py`](../../src/airframe/tools/runner.py), [ADR 0002](0002-budget-concurrency-model.md)

---

## 1. Context & Problem Statement

`StallDetector` originally kept one global consecutive-failure
streak: any `stall_threshold` failures — alternating tools,
varying arguments — tripped it, and once open it denied every
call before execution until an operator called `reset()`. Two
defects followed (issue #70, round 6):

* **Junk-call lockout:** policy denials (non-allowlisted names,
  tool-not-found, sensor rejections) recorded toward the streak,
  while validation errors did not. Three invented tool names —
  exactly what a prompt-injected agent produces — opened the
  breaker and locked out every healthy tool on a shared harness,
  across all sessions sharing it. The governed thing decided
  when governance shut off service.
* **No bounded escape:** an open breaker stayed open until a
  human reset it. A transient downstream outage that healed
  still denied every call indefinitely.

> **What scope should the stall breaker have, what counts toward
> it, and how does it recover without operator intervention?**

## 2. Options Considered

### Option 1: Global Streak, Operator Reset Only — *Rejected*

One streak for the harness, reset by hand. Simple, and it stops
an agent shuffling between failing tools — but it couples
unrelated tools, lets junk/policy denials trip it, and has no
recovery path short of a human. Rejected on the lockout above.

### Option 2: Per-Tool Breaker, Executed Failures Only, Cooldown + Half-Open — *Selected*

Each tool has its own breaker state (consecutive executed
failures, open-until timestamp, half-open trial claim). Only
executed outcomes record: success resets that tool's streak,
failure increments it. Policy denials — allowlist,
tool-not-found, validation, approval, budget — never count, so
the counting rule is consistent and junk names cannot trip
anything. After `cooldown_seconds` (default 60) the breaker is
half-open and admits one trial call; success closes it, failure
reopens it for another cooldown. `reset()` / `reset(tool_name)`
remains the operator override.

### Option 3: Global Executed-Failure Breaker with Cooldown — *Rejected*

Counting only executed failures fixes the junk-call trip, and
cooldown fixes recovery, but one genuinely broken tool still
denies every other tool on the harness. The blast radius is the
problem, not just the trigger.

## 3. Decision & Invariants

We adopt **Option 2** (`StallDetector(stall_threshold=3,
cooldown_seconds=60)`):

1. **Per-tool scope.** A tool's breaker opens only on its own
   consecutive executed failures (varying arguments included);
   other tools keep executing. Direct-API signatures scope by
   their `tool:` prefix unless `tool_name=` is given.
2. **Executed outcomes only.** `ToolRunner` records success /
   execution-error (including a sync worker finishing after
   cancellation). Denials before execution never record.
3. **Deny before execution, check agrees.** An open breaker
   denies pre-execution with `StallDetectedError`
   (`DenialReason.STALL_DETECTED`, `executed=False`);
   `Harness.check()` reports the same denial without claiming
   the half-open trial.
4. **Bounded recovery.** Cooldown, then a single half-open
   trial (concurrent calls deny while it is in flight; the trial
   claim itself is time-bounded so a cancelled/denied trial
   cannot wedge the breaker). Trial failure reopens for another
   cooldown; `cooldown_seconds=0` makes every next call the
   trial. No state waits on a human by default.
5. **Bounded memory.** Tracked-tool state is capped; invented
   names cannot grow it without bound (they never record, and
   closed breakers evict first).

## 4. Consequences

### Positive

* A broken or attacked tool cannot deny service to healthy
  tools; prompt-injected junk names trip nothing.
* Transient outages self-heal through the half-open trial
  instead of waiting for an operator.
* Counting is consistent: every pre-execution denial kind is
  excluded, every executed outcome is included.

### Negative / Tradeoffs

* An agent alternating failures across many tools no longer
  trips a single breaker; each tool trips independently after
  its own threshold. Cross-tool loop detection, if ever needed,
  belongs in the denial report / operator alerting, not in a
  shared deny switch.
* During cooldown the tool is unavailable even if it recovers
  early; `cooldown_seconds` trades recovery latency against
  hammering a failing downstream. `reset(tool_name)` overrides.
* Breaker state is in-process, like the budget ledger
  (ADR 0002): replicas do not share breaker state.
