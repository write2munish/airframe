"""Identity-bound approval: who approved, under what delegation.

Run: python examples/identity_bound_approval.py   (0 API keys)
Then inspect: airframe trace

A bool approval proves *someone* clicked yes. It does not prove the
right person did — a SIM-swap attacker on a stale session passes a
bool gate perfectly. Return an ApprovalDecision instead and the gate
validates identity, auth freshness and delegation scope/ceiling/expiry
before the tool executes, and names the approver in the audit trace.
Plain bool callbacks keep working unchanged.

Freshness is not strength, though: a *fresh* SMS OTP still is not a
passkey. ``allowed_auth_methods`` with an amount threshold adds
payments-style step-up auth — above the threshold only strong methods
approve; below it, SMS is fine.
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


def decision(method: str, *, age: float = 20, ceiling: float = 10_000,
             delegation_age: float = -3600) -> ApprovalDecision:
    """Stand-in for your approval UI / IdP reporting who approved, how
    they authenticated, and the mandate they act under."""
    return ApprovalDecision(
        approver="munish", auth_method=method,
        authenticated_at=time.time() - age,
        delegation=Delegation(
            tools=("refund_payment",), max_amount=ceiling,
            expires_at=time.time() - delegation_age,
            granted_by="ops-lead",
        ),
    )


DECISIONS = iter([
    decision("sms_otp", age=7200),                 # 1. SIM-swap shape
    decision("passkey", delegation_age=86_400),    # 2. delegation expired
    decision("passkey"),                           # 3. ceiling is 10,000
    decision("sms_otp"),                           # 4. fresh, below step-up
    decision("sms_otp", ceiling=50_000),           # 5. fresh, above step-up
    decision("passkey", ceiling=50_000),           # 6. strong method, in mandate
])


def main() -> None:
    tracer = AirframeTracer(trace_dir=".airframe/traces")
    harness = Harness(
        allowed_tools=["refund_payment"],
        approval_gate=HumanApprovalGate(
            rules=[ApprovalRule("refund_payment", "amount_inr", gt=5000)],
            max_auth_age_seconds=300,   # auth older than 5 min denies
            require_identity=True,      # anonymous approval denies
            # Step-up: above 10,000 only passkey / hardware key approve.
            # A bool callback carries no method, so it would deny there.
            allowed_auth_methods={"passkey", "hardware_key"},
            auth_method_amount_threshold=10_000,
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
        ("fresh sms_otp below step-up threshold", 8_000),
        ("fresh sms_otp above step-up threshold", 20_000),
        ("fresh passkey above step-up threshold", 20_000),
    ]:
        try:
            result = refund_payment("acct_42", amount)
            print(f"ALLOW {label}: {result}")
        except GovernanceDenied as err:
            print(f"DENY  {label}: {err}")

    print(f"\naudit trace: {tracer.trace_file}")
    print("inspect it:  airframe trace   # approver + required method on every span")


if __name__ == "__main__":
    main()
