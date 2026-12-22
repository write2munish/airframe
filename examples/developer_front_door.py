"""Developer front door: one Harness, dry-run checks, typed denials.

Run: python examples/developer_front_door.py   (0 API keys)
LangGraph section needs: pip install 'airframe-harness[langgraph]'
(skipped with a note if not installed)

Shows the 0.4.0 front door:
1. ``harness.check(...)`` — dry-run policy, nothing executes;
2. ``@harness.govern(requires_approval=True)`` — approval per tool;
3. catching ``GovernanceDenied`` by ``kind`` — no string matching;
4. ``harness.langgraph(tools)`` — same policy mounted on a framework.
"""

from airframe import (
    ApprovalRule,
    DenialReason,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)


def main() -> None:
    harness = Harness(
        allowed_tools=["get_balance", "refund_payment", "delete_customer_record", "lookup_account"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)]
        ),
        approval_callback=lambda request: False,  # the human says no
    )

    @harness.govern
    def get_balance(account_id: str) -> dict:
        return {"account_id": account_id, "balance_inr": 12500}

    @harness.govern
    def refund_payment(account_id: str, amount_inr: float) -> dict:
        return {"account_id": account_id, "refunded_inr": amount_inr}

    @harness.govern(requires_approval=True)
    def delete_customer_record(customer_id: str) -> dict:
        return {"customer_id": customer_id, "deleted": True}

    # 1. Dry-run: ask policy before the model ever calls. No execution,
    #    no budget reserved, approval callback not invoked.
    for tool, args in [
        ("get_balance", {"account_id": "acct_42"}),
        ("refund_payment", {"account_id": "acct_42", "amount_inr": 99999}),
        ("wire_money", {"amount_inr": 99999}),
    ]:
        decision = harness.check(tool, args)
        verdict = (
            "allowed"
            if decision.allowed
            else f"denied [{decision.reason_code.value if decision.reason_code else '-'}]"
            + (" (needs approval)" if decision.requires_approval else "")
        )
        print(f"check {tool:24} -> {verdict}")

    # 2. Real calls: denials raise one typed error, branch on kind.
    print("\nALLOW ", get_balance("acct_42"))
    for label, call in [
        ("refund 99999", lambda: refund_payment("acct_42", 99999)),
        ("delete cust_7", lambda: delete_customer_record("cust_7")),
    ]:
        try:
            call()
        except GovernanceDenied as denied:
            if denied.kind is DenialReason.APPROVAL_REJECTED:
                print(f"DENY  {label}: human rejected [{denied.kind.value}]")
            else:
                print(f"DENY  {label}: [{denied.kind.value}] {denied.reason}")

    # 3. Same harness, mounted on LangGraph tools — one policy, one trace.
    try:
        from langchain_core.tools import tool
    except ImportError:
        print("\nLangGraph section skipped: pip install 'airframe-harness[langgraph]'")
        return

    @tool
    def lookup_account(account_id: str) -> dict:
        """Read an account balance."""
        return {"account_id": account_id, "balance_inr": 12500}

    governed = harness.langgraph([lookup_account])
    print("\nLangGraph ALLOW", governed[0].invoke({"account_id": "acct_42"}))


if __name__ == "__main__":
    main()
