"""Identity-bound approval: who approved, under what delegation.

Run: python examples/identity_bound_approval.py   (0 API keys)
Then inspect: airframe trace

A bool approval proves *someone* clicked yes. It does not prove the
right person did — a SIM-swap attacker on a stale session passes a
bool gate perfectly. Return an ApprovalDecision instead and the gate
validates identity, auth freshness and delegation scope/ceiling/expiry
before the tool executes, and names the approver in the audit trace.
Plain bool callbacks keep working unchanged.
"""

import time

from airframe import (
    ApprovalDecision,
    ApprovalRule,
    Delegation,
    GovernanceDenied,
    Harness,
    HumanApprovalGate,
)
from airframe.telemetry import AirframeTracer

# The callback stands in for your approval UI / IdP: it reports who
# approved, how they authenticated, and the mandate they act under.
DECISIONS = iter([
    # 1. SIM-swap shape: right name, sms_otp, authenticated 2h ago.
    ApprovalDecision(
        approver="munish", auth_method="sms_otp",
        authenticated_at=time.time() - 7200,
        delegation=Delegation(tools=("refund_payment",), max_amount=10_000,
                              expires_at=time.time() + 3600),
    ),
    # 2. Fresh passkey, but the delegation expired yesterday.
    ApprovalDecision(
        approver="munish", auth_method="passkey",
        authenticated_at=time.time() - 20,
        delegation=Delegation(tools=("refund_payment",), max_amount=10_000,
                              expires_at=time.time() - 86_400),
    ),
    # 3. Fresh passkey, live delegation — but ceiling is 10,000.
    ApprovalDecision(
        approver="munish", auth_method="passkey",
        authenticated_at=time.time() - 20,
        delegation=Delegation(tools=("refund_payment",), max_amount=10_000,
                              expires_at=time.time() + 3600),
    ),
    # 4. Fresh, in scope, within ceiling.
    ApprovalDecision(
        approver="munish", auth_method="passkey",
        authenticated_at=time.time() - 20,
        delegation=Delegation(tools=("refund_payment",), max_amount=10_000,
                              expires_at=time.time() + 3600,
                              granted_by="ops-lead"),
    ),
])


def main() -> None:
    tracer = AirframeTracer(trace_dir=".airframe/traces")
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)],
            max_auth_age_seconds=300,   # auth older than 5 min denies
            require_identity=True,      # anonymous approval denies
        ),
        approval_callback=lambda _action: next(DECISIONS),
        tracer=tracer,
    )

    @harness.govern
    def refund_payment(account_id: str, amount_inr: float) -> dict:
        """Refund a payment."""
        return {"refunded_inr": amount_inr}

    for label, amount in [
        ("stale sms_otp session (SIM-swap shape)", 8_000),
        ("expired delegation", 8_000),
        ("amount above delegation ceiling", 20_000),
        ("fresh passkey, live delegation", 8_000),
    ]:
        try:
            result = refund_payment("acct_42", amount)
            print(f"ALLOW {label}: {result}")
        except GovernanceDenied as err:
            print(f"DENY  {label}: {err}")

    print(f"\naudit trace: {tracer.trace_file}")
    print("inspect it:  airframe trace   # approver named on every span")


if __name__ == "__main__":
    main()
