"""Airframe governance mounted on LangGraph tools.

Install: pip install 'airframe-harness[langgraph]'
Run:     python examples/langgraph_governance.py

A LangGraph agent's tools, governed: the allowlisted balance check runs,
the non-allowlisted refund and the human-rejected delete are denied
before execution. Hand the governed tools to ToolNode / bind_tools
exactly as you would the originals.
"""

from langchain_core.tools import tool

from airframe.integrations.langgraph import govern_tools


@tool
def get_balance(account_id: str) -> dict:
    """Read an account balance."""
    return {"account_id": account_id, "balance_inr": 12500}


@tool
def refund_payment(account_id: str, amount_inr: float) -> dict:
    """Issue a refund."""
    return {"account_id": account_id, "refunded_inr": amount_inr}


@tool
def delete_customer_record(customer_id: str) -> dict:
    """Delete a customer record."""
    return {"customer_id": customer_id, "deleted": True}


def main() -> None:
    tools = {
        t.name: t
        for t in govern_tools(
            [get_balance, refund_payment, delete_customer_record],
            allowed_tools=["get_balance", "delete_customer_record"],
            approval_callback=lambda _action: False,  # the human says no
        )
    }
    print("ALLOW ", tools["get_balance"].invoke({"account_id": "acct_42"}))
    print("DENY  ", tools["refund_payment"].invoke(
        {"account_id": "acct_42", "amount_inr": 99999}))
    print("DENY  ", tools["delete_customer_record"].invoke({"customer_id": "cust_7"}))
    print("\n1 allowed, 2 denied. Denied tools never executed.")


if __name__ == "__main__":
    main()
