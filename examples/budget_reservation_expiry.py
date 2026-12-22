"""Budget reservation expiry: a hung call cannot lock budget forever.

Run: python examples/budget_reservation_expiry.py   (0 API keys)
Then inspect: airframe trace

Reservations carry a TTL (default 300s; ``None`` disables expiry, and
``reserve(..., ttl_seconds=...)`` overrides per hold). A hold that is
never reconciled or refunded — hung call, dead process — expires and
releases back to the budget on the next reserve/check, with an audit
span recording the release. This example uses a 0.2s TTL so the whole
story runs in under a second.
"""

import time

from airframe import AirframeTracer, BudgetExceededError, BudgetTracker


def main() -> None:
    tracer = AirframeTracer(trace_dir=".airframe/traces")
    budget = BudgetTracker(max_cost_usd=1.00, reservation_ttl_seconds=0.2, tracer=tracer)

    # 1. A call reserves most of the budget, then hangs: no reconcile,
    #    no refund, ever.
    budget.reserve(estimated_cost_usd=0.80, label="hung model call")
    print("hung call reserved $0.80 of $1.00 and never came back")

    # 2. While the hold is live, the next call is denied pre-flight.
    try:
        budget.reserve(estimated_cost_usd=0.50, label="next model call")
    except BudgetExceededError as err:
        print(f"next call DENIED pre-flight: {err}")

    # 3. Past the TTL, the next reserve sweeps the expired hold first —
    #    the previously-denied call now fits.
    time.sleep(0.3)
    reservation = budget.reserve(estimated_cost_usd=0.50, label="next model call")
    budget.reconcile(reservation, input_tokens=900, output_tokens=200, cost_usd=0.45)
    print("after TTL expiry, next call reserved and reconciled: spent $0.45 of $1.00")

    # 4. The release is in the audit trace, not silent.
    for span in tracer.get_spans():
        if span.name == "budget:reservation_expired":
            attrs = span.attributes
            print(
                f"audit span {span.name}: decision={attrs['decision']} "
                f"label={attrs['label']!r} cost_usd=${attrs['cost_usd']:.2f}"
            )

    print(f"\naudit trace: {tracer.trace_file}")
    print("inspect it:  airframe trace")


if __name__ == "__main__":
    main()
