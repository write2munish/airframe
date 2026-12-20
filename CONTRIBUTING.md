# Contributing to Airframe

## 1. Local Setup

```bash
python -m pip install -e ".[dev]"
```

## 2. Required Verification Checks

CI runs both `pytest` and `ruff` via [`.github/workflows/ci.yml`](.github/workflows/ci.yml) on pushes and pull requests to `main`:

```bash
pytest tests/unit -v
ruff check --select E9 src tests
ruff check --select E4,E7,E9,F,I src/airframe/cli.py tests/unit/test_budget_concurrency.py tests/unit/test_workflows_and_diff.py
```

* Optional-extra tests (Presidio, LangGraph) skip cleanly when the extra is not installed.

## 3. Commit Message Policy

* **Never write test pass counts in commit messages** (for example, do not write `"86/86 tests passing"` or `"all 55 tests pass"`). Static counts rot immediately on subsequent commits and create unverified claims.
* **Cite the CI run or verification command instead** — e.g.:
  * `Verified by CI (pytest + ruff): <run URL>`
  * `Local check before push: pytest tests/unit tests/integration`

## 4. Correctness Gates

* **Denial proofs:** New governance behaviour must include a test proving the denial happens before execution (call tracking), not only that the feature exists.
* **Concurrency & governance:** New race or budget-bypass fixes must start with a deterministic concurrency test reproducing the hazard before changing runtime enforcement code.
