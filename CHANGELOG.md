# Changelog

All notable changes to Airframe are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- `LICENSE` (MIT), `SECURITY.md`, and this changelog.

### Fixed
- Removed the invalid `typer[all]` extra from the dependency declaration
  (newer Typer releases no longer provide an `all` extra, which produced an
  install warning).
- Set `asyncio_default_fixture_loop_scope` explicitly for pytest-asyncio to
  silence the deprecation warning.

## [0.1.0]

### Added
- Swappable model-engine adapters (Gemini, Anthropic, OpenAI-compatible).
- Executable guards and a multi-tier sensor pipeline (deterministic,
  semantic, LLM judge) with fast-fail short-circuiting.
- Atomic budget gating: in-process reservation, reconciliation, and refund
  (ADR 0002), including supervisor spawn gating.
- Workspace isolation modes: inherit, branch (git worktree), sandbox.
- Self-contained workflow packs under `workflows/`, including a 0-API-key
  mock demo: `airframe run workflows/patch-verifier --mock --trace`.
