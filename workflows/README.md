# Workflow Packs

Optional runtime proof surface — not required to use the governance layer
on your own stack (LangGraph, MCP, plain callables). These packs prove the
harness on real work, ranked by how much governance they demonstrate.
Start with `airframe demo`; come here for depth.

## Showcase

| Pack | Topology | What it proves |
| :--- | :--- | :--- |
| [`patch-verifier`](patch-verifier/workflow.yaml) | evaluator-optimizer | 0-API-key mock demo, AST safety sensors, trace tree |
| [`code-auditor-swarm`](code-auditor-swarm/workflow.yaml) | orchestrator-workers | Multi-agent swarm, parallel tool delegation |
| [`java-jwt-triage`](java-jwt-triage/workflow.yaml) | single-agent | 6 real `auth0/java-jwt` bugs, regression-gated playbook evolution |
| [`pr-reviewer`](pr-reviewer/workflow.yaml) | single-agent | Security auditing, contract assertions, engine comparison |

## Tutorial

| Pack | Topology | What it proves |
| :--- | :--- | :--- |
| [`calculator`](calculator/workflow.yaml) | single-agent | Contract-guarded tools (`calculate`, `calculate_compound_interest`), independent math sensor. Absorbed the former `basic-calculator` pack. |

## Reference

| Pack | Topology | What it proves |
| :--- | :--- | :--- |
| [`weather-forecaster`](weather-forecaster/workflow.yaml) | single-agent | Async payload pruning, zero-hallucination sensors. Kept as a sensor reference, not a headline demo. |
