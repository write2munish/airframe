# Changelog

All notable changes to Airframe are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.6.0] - 2026-12-28

### Added
- `policy.yaml` front door and `Harness.from_policy()` with the
  `[yaml]` extra and `airframe check` validator CLI (`version` maps
  to `gate.policy_version`; exits 1 on warnings unless
  `--allow-warnings`) (#34, #99, #102).
- Call-bound single-use approval tokens and WYSIWYS verification:
  `CallBoundApprovalToken`, `CallBoundApprovalStore`,
  `payload_resolver` destination resolution before display/hashing,
  policy-version binding, and explicit `allow_over_ceiling=True`
  single-call budget exception tokens (#52, #100, #102).
- Strict mode for unclassified numeric arguments (#84 item 1):
  `unclassified_numeric="deny"` on `Harness`, `HumanApprovalGate`
  and every adapter treats a numeric argument name detection
  cannot classify (e.g. `premium` beside a recognised `fee`) as
  an amount, so delegation ceilings deny and step-up / amount-rule
  thresholds trigger on it instead of executing under them with
  only a warning. Default `"warn"` is unchanged. Declaring the
  field classifies it; `amount_arguments={"tool": []}` asserts
  the tool moves no money and turns strict mode off for that tool.
- Real MCP stdio payments/refunds server example
  (`examples/mcp_real_server.py`) using the official `mcp` SDK
  (`MCPServer` on `mcp 2.x` with `FastMCP` fallback on `1.x`),
  with `AirframeTracer` enabled by default and end-to-end tests
  proving denied calls never cross the wire (#44, #119).

### Changed
- `CallBoundApprovalStore` is now enabled by default on
  `HumanApprovalGate`, with deeply frozen immutable snapshots
  (`MappingProxyType` / `tuple` / `frozenset`) and pre-invocation
  `verify_snapshot()` checks on isolated deep copies (#105, #117).
- Over-ceiling approval prompts include exact requested, committed,
  and ceiling amounts (`[OVER-CEILING EXCEPTION: requested=$...,
  committed=$..., ceiling=$...]`), and rejected over-ceiling budget
  exceptions label the reason clearly (#102, #112, #117).
- Consolidated unit test suite by subsystem (40 → 14 files) with
  shared `tests/conftest.py` helpers (`FakeClock`, `make_harness`,
  `assert_denied_without_execution`) and registered `slow` marker
  (#114, #115).
- `auth_method_amount_threshold` exposed as a validated property on
  `HumanApprovalGate` (#102).

### Security
- Canonical typed binary call encoding (`_canonical_encode`) with
  strict length prefixing, depth cap (`MAX_CANONICAL_HASH_DEPTH =
  64`), arbitrary-precision ints, exact `Decimal`, distinct key
  types, and fail-closed rejection of cycles, `NaN`, and
  unsupported types (#104, #117).
- Fixed strict-mode exemption matching to require exact canonical
  whole-name matches (`max_premium` and obfuscated variants fail
  closed), closed formatted/bytes/bytearray/memoryview/list/tuple/
  deque/UTF-16 gaps across `ApprovalRule`, `Delegation` ceiling,
  and step-up threshold checks, and made `canonical_call_payload`
  fail closed on `copy.deepcopy` errors (#103, #118, #121).
- Enforced WYSIWYS snapshot verification and `copy.deepcopy`
  isolation on the over-ceiling budget exception path by forwarding
  `over_ceiling_decision.approval_token` into `ToolRunner.execute`
  across all call sites (`trace=True`, `trace=False`,
  `audit_policy="best_effort"`) (#105, #121).
- Separate `compute_idempotency_hash` (NFKC/strip/casefold) with
  `_unknown_idempotency_hashes` blocks trivial retry variations of
  unknown-outcome calls (#110, #117).
- Closed high-severity governance bugs: protected parameter
  handling, fullwidth strict-mode bypass, exact float/Decimal
  comparison precision, and whitespace rule mismatch (#93, #94,
  #95, #96, #98).
- Hardened `RegisteredTool.invoke()` binding against positional
  shifts and closed NFKC/`Cf`-strip tool-name matching and
  `bytes`/`bytearray`/`deque` scanner gaps (#106, Ref #107 items 1
  & 7, #118).

### Fixed
- Blocked plain approval (`approved=True` without
  `allow_over_ceiling=True`) from executing over-ceiling calls
  (#109, #113).
- Wrapped `payload_resolver` errors in `canonical_call_payload()`
  as `ApprovalRejectedError(INVALID_APPROVAL)` naming only the
  exception class (#111, #113).
- Pre-review `call_hash` binding prevents payee swaps during human
  review, and outcome tracking now covers normal approved calls via
  `_unknown_call_hashes` (#102).
- Stabilized linear-time `_may_be_number_word_amount` scaling test
  (Ref #107 item 8, #102, #113).
- Formatted money strings in weaker money-word fields
  (`balance_due="1,000,000"`, `"$10,000,000"`, `"10 lakh"`)
  executed under delegation ceilings and step-up thresholds:
  the #84 item 3 text-field fix counted such fields only when
  the value parsed as a number, dropping formatted amounts
  whole (released 0.5.0 denied the same calls; no PyPI version
  affected). Digit-bearing unparseable values are unverifiable
  and fail closed again, including unicode digits; digit-free
  text (`refund_to="card"`) still passes (#86). Spelled-out
  amounts (`balance_due="ten lakh"`, `"one million dollars"`)
  are digit-free too and executed the same way; a scale word
  (hundred/dozen/thousand/lakh/crore/million/…) now fails
  closed, while a bare cardinal (`payment_due="one day"`)
  still passes (#88 item 86b). Scale abbreviations
  (`"ten bn"`/`"ten mn"`/`"ten mil"`/`"ten thou"`), currency
  beside a cardinal (`"fifty USD"`, `"$fifty"`,
  `"twenty quid"`) and words split by invisible format
  characters (zero-width space, soft hyphen) fail closed
  too, while a bare currency code (`"USD account"`) still
  passes (#90 item 86c). Spelled-out detection is
  best-effort; tools taking money as text should declare
  `amount_arguments`.
- `PresidioPIISensor` with a missing spaCy model surfaced
  Presidio's raw model-download network error instead of the
  install hint. Construction now preflight-checks the model
  (never starting a download) and raises `ImportError` leading
  with `python -m spacy download en_core_web_sm` (spaCy models
  are not on PyPI; offline hosts install the model wheel from
  the spaCy GitHub release or an internal mirror) and naming
  `airframe-harness[pii]` (#85, #88 item 85b).
- MCP `list_tools` miss handling (#84 item 2): names the server
  does not offer are negative-cached for
  `list_tools_cache_ttl_seconds` and miss-triggered refreshes are
  rate-limited per session, so invented names at agent pacing no
  longer refetch a paginated listing on every call.
  `invalidate_list_tools_cache()` (tools/list_changed) clears the
  listing, negative cache and rate limit.
- Text fields whose names contain weaker money words
  (`refund_to="card"`, `paid_by`, `deposit_account`) no longer
  read as unverifiable amounts and deny delegation ceilings;
  they count only when the value may be an amount — numeric,
  digit-bearing, or spelled out with a scale word
  (#84 item 3, #86, #88 item 86b).
  Strong names and explicitly declared fields still fail closed.
- `airframe info` no longer drops `[pii]` / `[langgraph]` as
  rich markup, and lists all four adapters (LangGraph, MCP,
  OpenAI Agents, CrewAI) (#84 item 4).
- `total_at_checkout`, `total_charged` and `total_refunded` now
  bind step-up thresholds and delegation ceilings (#84 item 5).

### Documentation
- Rewrote `README.md` for clearer positioning, MCP quickstart, and
  scannability; updated `docs/API.md` and `CONTRIBUTING.md`
  (#92, #97, #102, #114, #119).

## [0.5.0] - 2026-12-26

### Security
- Guard bypass via unicode escapes (advisory D):
  `ExecutableGuard` forbidden-substring/pattern checks matched
  the raw text only, so an escaped payload such as
  `\u0044ROP TABLE` passed the check and decoded to
  `DROP TABLE` downstream. Guards now also check
  unicode-unescaped, JSON-decoded and NFKC-normalised variants,
  and `SchemaSensor` applies bounds + revalidation to model
  instances instead of skipping them. Affected: <= 0.4.0.
  Patched: 0.5.0.
- Approval-rule bypass via spaced tool names (advisory E): tool
  names containing spaces (e.g. `"Refund Payment"`, common in
  CrewAI/LangChain tools) never matched their `ApprovalRule`, so
  the call executed without the required approval. Tool names
  are now matched verbatim, spaces included. Affected:
  <= 0.4.0. Patched: 0.5.0.
- Upgrade: `pip install --upgrade airframe-harness`. See
  [security advisories](https://github.com/write2munish/airframe/security/advisories).

### Added
- Declared amount arguments (#81): name detection is a heuristic,
  so a money parameter with an unrecognised name was invisible to
  delegation ceilings and step-up thresholds.
  `Harness(amount_arguments={"refund_payment": "xyz"})`,
  `@harness.govern(amount_argument="xyz")` /
  `wrap(..., amount_argument=...)`, the same mapping on
  `HumanApprovalGate`, and forwarding from every adapter declare
  the field per tool (several names, nested/dotted paths, `[]`
  for none); declared fields always bind, name detection remains
  the fallback, and invalid declarations raise `ValueError` at
  construction. A numeric parameter neither declared nor
  recognised warns once when an amount policy is in play
  (step-up/declaration at registration, delegation ceiling at
  validation).
- Denial report (#51): `airframe report [path] [--json] [--top N]`
  and `airframe.report.build_denial_report(paths)` aggregate audit
  traces into decisions and denials by `reason_code` kind, tool and
  reason, for tuning allowlists/approval rules from evidence.
  Example: `examples/denial_report.py`.
- Audit policy (#65): `audit_policy="fail_closed"` (default) or
  `"best_effort"` on `Harness`, `ToolRunner` and every adapter,
  governing both the pre-execution trace write-check and mid-run
  write failures. New `DenialReason.AUDIT_WRITE_FAILED`; adapters
  return it as a `DENIED [audit_write_failed]` tool result instead
  of crashing. `Harness.flush()`/`close()` (plus context-manager
  support) delegate to the tracer. Adapters accept canonical
  `trace=`; their `tracer=` is now a deprecated alias.

### Changed
- Breaking validations and semantics (#70, all rounds; config
  that used to fail open or silently no-op now raises, warns, or
  fails closed):
  - Bare-string policy collections raise `ValueError`
    (`Delegation(tools="refund_*")`, `allowed_tools="..."`,
    `sensitive_patterns="..."`, single-rule `rules=`,
    `KeywordSensor` keywords, registry name collections);
    tuple/set allowlists normalise instead of reading as
    no-allowlist.
  - `Budget` rejects unknown/typo'd fields and strict cap types;
    `BudgetTracker` rejects `budget=` plus scalar caps together,
    bool/str/huge/non-finite caps, estimates, usage and TTLs.
  - Rule thresholds, delegation ceilings, auth thresholds,
    timestamps (incl. ISO strings, non-finite expiry) and
    identity fields are type-validated at construction;
    predicate-less `ApprovalRule` matches its tool;
    `sensitive_patterns=[]` disables defaults; invalid regex /
    non-`ApprovalRule` entries raise at gate construction.
  - Adapter `audit_policy` defaults to `None` (harness policy
    wins; bogus values raise even beside `harness=`, including
    falsy `""`); assigning `harness.audit_policy` /
    `runner.audit_policy` validates and propagates;
    `runner.allowed_tools` returns a copy (mutating it does not
    widen policy; assignment is validated).
  - Wrapping an already-governed callable returns it (same
    harness) or raises (another harness); `wrap(original)` twice
    returns the same governed callable.
  - Minor-unit amounts compare raw; amount-name detection is
    broader (nested/camelCase/minor-unit/`subtotal`/
    `currency_amount` etc. bind; metadata suffixes do not), so
    some calls now require approval / hit ceilings that did not.
  - Executed failures book the estimated spend (unknown outcome)
    instead of refunding; only never-executed calls refund.
    Pinned budget holds expire at a bounded execution deadline
    (`pin_ttl_seconds`, default 10x reservation TTL) instead of
    never.
  - `StallDetector` is per-tool with cooldown/half-open trial
    (ADR 0003): policy denials never count, alternating tools no
    longer share a streak, `reset(tool_name)` scopes the reset.
  - MCP `ALLOW_ALL_TOOLS` registration cap
    (`max_registered_tools=256`): an LRU cache validated against
    the server's `list_tools` when available (round 7);
    invalid tool names deny without registering.
  - `GovernanceDenied` is a `GovernanceError`; adapters render
    `EXECUTED ...` (not `DENIED`) for executed failures and MCP
    executed-but-unaudited success is `isError: False`;
    `check()`/`call()` denial kinds agree (allowlist first,
    stall parity).
  - Registry `load_from_file` refuses silent overwrite
    (`overwrite=True` to replace); sensors fail closed on
    non-text/bad-typed candidates; judge prompt format is
    JSON-framed untrusted data; trace files are `0600`.
  - Python >=3.11 (was >=3.10, untested): classifiers and README
    aligned to 3.11+; `Typing :: Typed` added (`py.typed`
    shipped). CI tests Python 3.11, 3.12 and 3.13 (#65).

### Fixed
- Reviewer item 83: MCP tool failures are values, not exceptions
  — a server result with `isError=true` was forwarded through the
  pipeline as a success (ALLOW span, budget reconciled, stall
  streak reset, denial report blind). It now records an executed
  failure (ERROR span, estimate booked, breaker counts) while the
  caller still receives the server's result unchanged. Same fix
  for the OpenAI Agents SDK's default error string; LangGraph and
  CrewAI register the raw callable, which raises, and were
  verified not to share the pattern.
- Reviewer round 8 (#70 items 79-80): amount-name detection
  checked count-style endings (item/page/record/line) before
  strong money tokens and bound `total`/`value` only in narrow
  positions, so 20 of 24 realistic money names
  (`amount_per_item`, `price_per_item`, `cost_per_page`,
  `total_due`, `total_paid`, `total_payable`,
  `max_transfer_value`, ...) silently stopped binding step-up
  and delegation ceilings — a ceiling bound a small detected
  sibling instead of the real amount. Strong/secondary money
  tokens now bind wherever they appear, weak tokens bind in
  money-shaped positions, and a two-direction regression table
  (benign names must pass AND money names must bind) pins the
  heuristic. MCP `list_tools` results are now cached
  (`list_tools_cache_ttl_seconds=30`, 0 disables): invented
  names no longer refetch a paginated listing per call, a
  missing name refreshes once after a 1-second cooldown so a
  newly added real tool is not stale-denied for the TTL, and
  `invalidate_list_tools_cache()` refreshes immediately.
- Reviewer round 7 (#70): MCP `ALLOW_ALL_TOOLS` registration cap
  could be exhausted by invented names, permanently locking out
  real tools until restart — names the server does not offer
  (per `list_tools`, pagination followed) now deny without
  consuming a slot, and registrations are an LRU cache
  (`max_registered_tools`) evicting idle names instead of
  refusing new ones. Benign fields (`total_pages`,
  `total_items`, `minor_version`, `max_value`, `default_value`,
  `sum_of_squares`, bare `sum`/`align`) no longer auto-detect as
  amounts and trip ceilings/step-up; explicitly named
  `amount_argument`/rule arguments are unaffected. A tool that
  attests rejection before any side effect via the new
  `NoSideEffectError` refunds its budget reservation instead of
  booking the estimate (undeclared executed failures still book
  — outcome unknown). `Harness(tracer=False, trace=False)` and
  the adapter equivalent no longer raise when the deprecated
  alias agrees. Pin-deadline residual documented: overspend is
  bounded by the sum of estimates of calls outliving their pin
  deadline (ADR 0002 §7.1.4). Adversarial invariant/fuzz suite
  added (seeded, no new dependency): random nested/huge/unicode
  payloads assert never-fail-open, no raw crashes, budget and
  breaker/MCP-cap availability invariants.
- Reviewer final round (#70), bug fixes only: cancellation /
  KeyboardInterrupt / stall are never masked as audit-write
  failures (`task.cancelled()` stays true); sync tools and sync
  approval callbacks run in a worker thread in the async pipeline
  so they cannot freeze the event loop (async callbacks awaited;
  raising callbacks deny fail-closed). Budget: `record_usage`
  respects active reservations, failed `reconcile` keeps the hold
  and mutates nothing, final-commit overspend books the spend
  without discarding the executed result, strict numeric/type
  validation at construction (rule thresholds, delegation ceiling,
  timestamps incl. ISO strings; predicate-less rules now match
  their tool instead of never firing). Trace tooling tolerates
  truncated/non-UTF8 lines and hostile `start_ns`, bounds
  agent-controlled span strings, writes trace files `0600`,
  escapes rich markup in CLI output, and executed-but-failed
  spans record `ERROR`/`decision=ERROR`. Registry:
  `load_from_file` no longer silently overwrites, `_private` /
  `model_dump` parameters govern correctly, agent-supplied values
  cannot override injected dependency defaults. Sensors fail
  closed on bad input types; judge prompt frames candidate/context
  as untrusted JSON data. `ApprovalRequest` copy/pickle no longer
  corrupts; MCP session copy no longer recurses; adapter kwargs
  beside `harness=` warn instead of being silently ignored;
  redaction also catches derived renderings (case, grouping,
  decimals, masked last-4, short PINs); `best_effort` warns once;
  `check()` and `call()` agree on denial kind (allowlist first).
- Release blockers (#70): list-of-models amounts after the first
  were hidden by id() reuse in the argument scan (fail-open);
  `unit_price` / `price_per_unit` / `amount_at_risk` bypassed
  step-up via the metadata-token veto; minor-unit normalisation
  made cents thresholds 100x laxer (reverted, raw comparison);
  spaced tool names ("Refund Payment") never matched rules;
  cancelling a sync tool refunded budget while its worker thread
  still executed (settlement now waits for the worker outcome,
  daemon threads, hold pinned during execution); an open stall
  breaker denies before execution (per-tool with cooldown —
  see round 6 below).
- Reviewer round 3 findings (#70): execution errors and stalls
  after a tool ran render `EXECUTED ...` in every adapter (never a
  plain `DENIED` inviting a blind retry; `GovernanceDenied.executed`,
  `StallDetectedError` caught by adapters, new
  `DenialReason.STALL_DETECTED`); MCP executed-but-unaudited success
  returns `isError: False`. Amount detection covers
  dataclass/NamedTuple params, camelCase (`totalAmount`,
  `priceCents`) and non-token names (`payout`, `principal`, `fee`,
  `amt`, `transfer_value`, `refund_inr`); depth/node cut-off fails
  closed instead of silently missing a hidden amount. `price_id` /
  `total_count` are no longer amounts; minor units compare raw
  (see release-blocker entry above).
  Typo warnings cover `ALLOW_ALL_TOOLS` near-miss tool names,
  dotted-path tails and MCP/OpenAI schema parameters, without
  false-positiving plain names that match nested fields. Argument
  traversal is shared across rules (once per gate evaluation, not
  per rule). Huge ints (`10**5000`) no longer crash rendering /
  signature / config paths. Bare strings rejected in
  `load_from_file(allowed_names=)`, `list_specs(names=)` and
  `bind_phase(tool_names=)`; `sensitive_patterns=[]` now disables
  the defaults instead of re-enabling them.
- Reviewer round 3b findings (#70): `ExecutableGuard` forbidden
  substrings/patterns also check unicode-unescaped, JSON-decoded
  and NFKC-normalised text (`\u0044ROP TABLE` no longer bypasses);
  `SchemaSensor` model instances get bounds + revalidation.
  `StallDetector` trips on consecutive executed failures
  (per-tool scope since round 6). `Budget` rejects typo'd fields
  instead of silently dropping the cap. Async `__call__` tools and
  sync tools returning coroutines actually execute; `wrap()`
  governs `*args`/`**kwargs`. `trace_id` cannot escape `trace_dir`;
  `airframe trace` picks the newest trace by mtime. Smaller:
  `ExitCodeSensor(False)` fails, `KeywordSensor` bare string
  raises, `PythonASTSensor` renders Memory/Recursion errors,
  pipeline skip messages name the failed sensor, judge tolerates
  missing usage and non-JSON context, `GovernanceDenied` is a
  `GovernanceError`, `py.typed` shipped.
- Reviewer round 2 Med findings (#70): huge finite amounts
  (`10**400`) bind as inf instead of crashing `OverflowError`;
  adapters render a post-execution audit failure as
  `EXECUTED ... Do NOT retry` with the result, not a plain refusal;
  bare-string policy collections (`Delegation(tools="refund_*")`,
  `allowed_tools=...`, `sensitive_patterns=...`, `rules=...`) raise
  instead of iterating characters fail-open; typo'd `ApprovalRule`
  tool/argument warns at construction/registration; nested-model
  and minor-unit (`amount_cents`) amounts bind rules, delegation
  ceilings and step-up thresholds (minor units compare raw).

- Reviewer round 6 (#70), bounded escapes for hold-harder fixes:
  pinned budget holds get a bounded execution deadline
  (`pin_ttl_seconds`, default 10x reservation TTL) so a hung sync
  worker cannot lock budget permanently — sweep reclaims, late
  settlement still books actuals. `StallDetector` is per-tool
  with `cooldown_seconds` half-open trial (ADR 0003); policy
  denials (allowlist/validation/approval/budget) never count, so
  junk names cannot lock out healthy tools; `harness.check()`
  respects the open breaker. MCP `ALLOW_ALL_TOOLS` registration
  cap (`max_registered_tools=256`, shared per harness) plus
  tool-name validation. Amount names `amount_in_minor_units`,
  `currency_amount`, `rate_amount`, `payment_method_amount`,
  `subtotal`, `withdrawal_sum` bind step-up/ceilings (metadata
  veto is suffix-only). Executed failures book the estimated
  spend instead of refunding (unknown outcome).
  `wrap(original)` twice is idempotent. `audit_policy`
  assignment validates/propagates; `runner.allowed_tools` is a
  copy. Lone-surrogate payloads are guard violations, not raw
  `UnicodeEncodeError`. Argument scan depth 32 -> 100 so deep
  benign payloads do not force approval. ADR 0002 amended
  (hold lifecycle, pin/TTL, cancellation, unknown-outcome
  settlement); ADR 0003 added (breaker scoping).

### Documentation
- PII redaction documented as best-effort in README and API docs
  (#65): recognizers miss entities; block mode / upstream handling
  for hard requirements.

## [0.4.0] - 2026-12-22

### Security
- Approval/budget bypass fixes for crafted amount values, empty
  allowlist, typed-param validation, trace value leakage, and audit
  failure after execution. Affected: < 0.4.0. See
  [security advisories](https://github.com/write2munish/airframe/security/advisories)
  and upgrade: `pip install --upgrade airframe-harness`.

### Changed
- Developer front door: README/API lead with a 12-line `Harness`
  example; `allowed_tools` is required (`[]` denies everything,
  `ALLOW_ALL_TOOLS` is the explicit allow-all; `ToolRunner`
  `None`/`[]` deny all). Audit tracing on by default
  (`trace=True`, local JSONL; `trace=False` disables).
- One structured denial type: `GovernanceDenied(kind, reason,
  trace_id)` with `tool`/`arguments`; `kind` is a `DenialReason`
  enum shared by `ToolExecutionResult.reason_code`,
  `ApprovalRejectedError`, and adapter `DENIED [<kind>]` strings.
- `approval_callback` receives a structured `ApprovalRequest`
  (`.tool`, `.arguments`); it remains a `str` for text callbacks.
- `harness.check(tool, arguments)` dry-run, `@harness.govern(
  requires_approval=True)`, adapter constructors
  `harness.langgraph/crewai/openai_agents/mcp(...)`, sync governed
  calls safe inside a running event loop across adapters.
- Shallow imports for the full documented surface
  (`AirframeTracer`, `RegexSensor`, `ExecutableGuard`, ...),
  `airframe-harness[all]` extra, governance split into
  `errors.py`/`budget.py`/`approval.py` (circuit_breakers shim kept).

### Fixed
- Rule and audit failure (#63): an `ApprovalRule` argument that is
  present but unreadable as a number (`"99999x"`, `None`, a dict/list
  from an untyped/`Any`/`str` parameter) now requires approval instead of
  skipping the rule; delegation ceilings and step-up thresholds
  already failed closed on the same shape. An unwritable audit
  trace (read-only filesystem, containers/serverless) now fails
  closed before execution — `AuditWriteError` naming the trace path
  and the `trace=False` opt-out — instead of erroring after the
  side effect and inviting a retry to run the tool twice. The
  trace default is unchanged.
- Pending-fixes sweep (#61): `Decimal`/`Fraction` amounts can no
  longer bypass `ApprovalRule`, delegation ceilings or step-up
  thresholds (Decimal NaN/Infinity fail closed); default-on tracing
  no longer fsyncs per span, retains unbounded spans, or creates a
  trace file per unused `Harness` (lazy file, bounded ring buffer,
  fsync on `flush()`/`close()` or `AirframeTracer(fsync=True)`);
  LangGraph async-only tools register their coroutine, not `_run`;
  a failed audit write after successful execution keeps the budget
  commit and surfaces `AuditWriteError` instead of refunding;
  reservation-expiry audit/callback failures are logged, not fatal;
  `trace=` is the canonical tracing setting (`tracer=` deprecated
  alias); registry schema/annotation failures log warnings instead
  of vanishing; `GovernanceDenied` defaults to kind `denied`, not
  `approval_rejected`; `harness.check` and execution coerce
  arguments through one shared path. `SECURITY.md` now lists
  0.3.x as supported.
- Numeric bypass (#57): `ApprovalRule(gt=...)` binds amount
  magnitude, so a negative amount cannot slip under an approval
  threshold (NaN/inf/decoy amounts were already denied).
- Argument values no longer leak into denial reasons or persisted
  traces (#59): approval-rejection, validation (no Pydantic
  `input_value=`), execution-error and delegation-ceiling reasons
  carry tool names, reason codes and thresholds only; stall
  signatures are hashed; schema-guard details drop raw payloads.
  `GovernanceDenied.arguments` remains available to the caller.
- Empty allowlist no longer allows everything; NaN/inf budget
  ceilings, estimates and approval thresholds rejected;
  `Literal[...]` parameters no longer skipped from validation;
  nested Pydantic models reach tools as models, not dicts;
  unknown arguments are validation errors.

### Removed
- Dead code: telemetry scorecard diff, `RecursionLimiter`,
  unenforced `Budget` fields/aliases. `SchemaSensor` now delegates
  to `ExecutableGuard` (one implementation).

### Added
- Auth-method allowlist (#54): `HumanApprovalGate(allowed_auth_methods=
  {"passkey", "hardware_key"}, auth_method_amount_threshold=...)` adds
  payments-style step-up authentication — above the threshold a fresh
  SMS OTP no longer approves; omit the threshold to require strong
  methods for every approval. Matching
  `ApprovalRule(allowed_auth_methods=...)` narrows further (allowlists
  intersect). Missing `auth_method` denies fail-closed when an
  allowlist applies (plain bool callbacks included); below the
  threshold they are unaffected. Crossing the threshold demands
  approval even without an `ApprovalRule`, and amount magnitude
  binds, so a negative amount cannot slip under the threshold or a
  delegation ceiling. Audit spans record
  `approval.required_auth_methods` beside the presented method.
- Identity-bound approval (#48): `approval_callback` may return an
  `ApprovalDecision` (approver, auth method, `authenticated_at`,
  `Delegation` with tool scope, amount ceiling and expiry) instead of
  a plain bool, which keeps working unchanged. The gate denies before
  execution on expired delegation, out-of-scope tool, amount above
  the delegation ceiling, stale authentication
  (`HumanApprovalGate(max_auth_age_seconds=...)`) and anonymous
  approval (`require_identity=True`). Audit spans name the approver
  and delegation on ALLOW and DENY. Runnable example:
  `examples/identity_bound_approval.py`.
- Budget reservation expiry (#46): reservations carry a TTL
  (`BudgetTracker(reservation_ttl_seconds=300)` by default, `None`
  disables, `reserve(ttl_seconds=...)` overrides per hold). Expired
  holds are swept lazily on the next reserve/check and released back
  to the budget, emitting a `budget:reservation_expired` audit span;
  late reconcile/refund after expiry never double-credits. `Harness`
  re-validates the hold (`budget.renew(...)`) after approval and
  immediately before execution, so a slow approval past the TTL denies
  before the side effect instead of failing at reconcile.
- Runnable examples for the new surface:
  `examples/budget_reservation_expiry.py` (hung hold expires, audit
  span) and `examples/developer_front_door.py` (`harness.check`
  dry-run, `@govern(requires_approval=True)`, `GovernanceDenied.kind`
  handling, `harness.langgraph(...)` adapter constructor).

## [0.3.0] - 2026-12-21

### Added
- OpenTelemetry bridge packaged as `airframe-harness[otel]` extra
  (contributed by @oijiqsoji, #33): opt-in span mirroring to an OTLP
  collector; installing the extra alone enables nothing.
- CrewAI adapter (`airframe.integrations.crewai.govern_tools`,
  optional `airframe-harness[crewai]` extra) with runnable 0-key example.
- OpenAI Agents SDK adapter (`airframe.integrations.openai_agents.govern_tools`,
  optional `airframe-harness[openai-agents]` extra) with runnable 0-key example.

## [0.2.0] - 2026-12-20

### Added
- `airframe demo`: the flagship governance proof ships inside the package.
  `pip install airframe-harness && airframe demo` prints 1 allow / 3 denials
  with zero API keys and no clone.
- Top-level governance API: `from airframe import ToolRegistry, ToolRunner,
  BudgetTracker, HumanApprovalGate, PresidioPIISensor, SensorPipeline`.
- `PresidioPIISensor` (optional `airframe-harness[pii]` extra): PII redaction
  via Microsoft Presidio before prompt/log/trace, including IN_AADHAAR and
  IN_PAN recognizers and custom account-ID patterns. Diagnostics carry
  entity types and counts only, never original values.
- LangGraph governance adapter (`airframe.integrations.langgraph.govern_tools`,
  optional `airframe-harness[langgraph]` extra) with runnable example.
- MCP governance (`airframe.integrations.mcp.govern_mcp_session`): wrap any
  MCP session so tool calls pass the same allowlist, approval, atomic
  budget and audit-trace path; denied calls return an MCP-style error
  result and never reach the server.
- Shared `Harness` pipeline (`airframe.Harness`, `@harness.govern`): one
  reserve → allowlist → approval → execute → reconcile/refund → trace path
  reused by the LangGraph and MCP adapters.
- Argument-aware approval rules (`ApprovalRule`, e.g. require a human when
  `refund_payment.amount_inr > 5000`); approval matching now covers
  snake_case, camelCase and hyphenated tool names without false-positiving
  on arguments such as `{"date_format": "ISO"}`.
- Animated terminal demo and an honest framework comparison table in the
  README; `airframe demo` writes a real audit trace that `airframe trace`
  renders with decision, status, duration and reason.
- Issue and PR templates; starter issues for durable approval,
  prompt-injection sensor and OTel packaging.

### Changed
- README restructured around governance: pip-install-first quickstart,
  threat-to-mechanism table, examples table, forward roadmap.
- Examples for every capability plus `docs/API.md` reference.
- Slimmed to the governance core: the agent runtime (workflow packs,
  topologies, isolation, adapters) is archived on `archive/runtime-v0.1`.
  Dependencies shrink to pydantic + typer + rich.
- CLI help and package docstring use governance-harness positioning
  everywhere; unused imports removed across src and tests.

### Removed
- Agent runtime from main: `airframe run/test/compare/init`, workflow
  packs, topologies, isolation and model adapters. Archived on
  `archive/runtime-v0.1`; pin 0.1.0 for those.

### Fixed
- PII sensor: URL entity no longer in defaults — its recognizer fetched
  the Public Suffix List over the network and false-positived in emails.
- Telemetry: OpenTelemetry bridge is opt-in (`AIRFRAME_OTEL=1` or
  `OTEL_EXPORTER_OTLP_ENDPOINT`); installed opentelemetry alone no
  longer exports spans to a default localhost collector.
- Approval rules are evaluated on Pydantic-coerced arguments, so a
  string-encoded number (`amount_inr="99999"`) can no longer bypass a
  threshold rule.
- Budget reservations are refunded on any exception (including
  cancellation), reconciled on success, and budget denials are recorded
  in the audit trace; the LangGraph adapter no longer leaks reservations
  or crashes inside async runs.

## [0.1.0]

First public release, published to PyPI as `airframe-harness`
(import name: `airframe`).

### Added
- The governance harness for AI agents: executable guards, atomic budget
  gating, human-approval gates and audit traces outside the prompt.
- Swappable model-engine adapters (Gemini, Anthropic, OpenAI-compatible).
- Executable guards and a multi-tier sensor pipeline (deterministic,
  semantic, LLM judge) with fast-fail short-circuiting.
- Atomic budget gating: in-process reservation, reconciliation, and refund
  (ADR 0002), including supervisor spawn gating.
- Workspace isolation modes: inherit, branch (git worktree), sandbox.
- Self-contained workflow packs under `workflows/`, including a 0-API-key
  mock demo: `airframe run workflows/patch-verifier --mock --trace`.
- Flagship 0-API-key example, `examples/payments_agent_denial.py`: a payments
  agent is allowed a balance check and denied a non-allowlisted refund, a
  human-rejected destructive tool call, and an over-ceiling budget
  reservation, each with an audit record.
- `LICENSE` (MIT), `SECURITY.md`, and this changelog.
- Trusted-publishing release workflow (`.github/workflows/publish.yml`):
  publishing a GitHub Release uploads to PyPI via OIDC, no API token.

### Fixed
- `HumanApprovalGate` now matches destructive verbs in snake_case tool names
  (for example `delete_customer_record`); previously `\bdelete\b` did not
  match across the underscore, so such tools ran without approval.
- Removed the invalid `typer[all]` extra from the dependency declaration
  (newer Typer releases no longer provide an `all` extra, which produced an
  install warning).
- Set `asyncio_default_fixture_loop_scope` explicitly for pytest-asyncio to
  silence the deprecation warning.
