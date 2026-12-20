# Changelog

All notable changes to Airframe are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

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
- Issue and PR templates; starter issues for MCP governance, durable
  approval, prompt-injection sensor and OTel packaging.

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
