# Contributing to Airframe

## 1. Local Setup

```bash
python -m pip install -e ".[dev]"
```

## 2. Required Verification Checks

CI runs both `pytest` and `ruff` via [`.github/workflows/ci.yml`](.github/workflows/ci.yml) on pushes and pull requests to `main`:

```bash
pytest tests/unit -v
pytest tests/unit -m "not slow"   # fast local iteration
ruff check --select E9 src tests
ruff check --select E4,E7,E9,F,I src tests examples
```

* Optional-extra tests (Presidio, LangGraph, OpenAI Agents SDK, CrewAI) skip cleanly when the extra is not installed.

## 3. Commit Message Policy

* **Never write test pass counts in commit messages** (for example, do not write `"86/86 tests passing"` or `"all 55 tests pass"`). Static counts rot immediately on subsequent commits and create unverified claims.
* **Cite the CI run or verification command instead** — e.g.:
  * `Verified by CI (pytest + ruff): <run URL>`
  * `Local check before push: pytest tests/unit -q`

## 4. Test Organization & Correctness Gates

* **Subsystem test files:** Do **not** add new `test_issue*.py` files. Add tests (preferably as `@pytest.mark.parametrize` cases) to the owning subsystem file under `tests/unit/`, referencing the issue number in docstrings or comments. Reuse shared helpers (`FakeClock`, `make_harness`, `assert_denied_without_execution`) from `tests/conftest.py`.
* **Denial proofs:** New governance behaviour must include a test proving the denial happens before execution (call tracking), not only that the feature exists.
* **Concurrency & governance:** New race or budget-bypass fixes must start with a deterministic concurrency test reproducing the hazard before changing runtime enforcement code.
