"""Policy as config: load governance from examples/policy.yaml (#34).

Install PyYAML with: pip install 'airframe-harness[yaml]'
Run: python examples/policy_from_yaml.py
"""

from pathlib import Path

from airframe import BudgetExceededError, GovernanceDenied, Harness


def main() -> None:
    policy_path = Path(__file__).with_name("policy.yaml")
    harness = Harness.from_policy(
        policy_path,
        approval_callback=lambda _req: False,  # human says no
    )

    @harness.govern
    def get_balance(account_id: str) -> dict[str, object]:
        return {"account_id": account_id, "balance_inr": 12500}

    @harness.govern
    def refund_payment(account_id: str, amount_inr: float) -> dict[str, object]:
        return {"account_id": account_id, "refunded_inr": amount_inr}

    @harness.govern
    def delete_customer_record(customer_id: str) -> dict[str, object]:
        return {"customer_id": customer_id, "deleted": True}

    print("ALLOW ", get_balance("acct_42"))
    for label, fn in (
        ("refund_payment", lambda: refund_payment("acct_42", 99999)),
        ("delete_customer_record", lambda: delete_customer_record("cust_7")),
    ):
        try:
            fn()
        except GovernanceDenied as err:
            print(f"DENY   {label} [{err.kind.value}] -> {err}")

    assert harness.budget is not None
    try:
        harness.budget.reserve(estimated_cost_usd=25.00, label="runaway loop")
    except BudgetExceededError as err:
        print(f"DENY   budget reserve $25.00 -> {err}")


if __name__ == "__main__":
    main()
