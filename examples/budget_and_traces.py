"""Budget lifecycle + audit traces from your own code.

Run: python examples/budget_and_traces.py   (0 API keys)
Then inspect: airframe trace

Reserve before the call, reconcile with actuals after, refund on
failure. The ceiling is atomic: concurrent reservations cannot
overshoot it. Every decision lands in a JSONL audit trace.
"""

from airframe import BudgetExceededError, BudgetTracker
from airframe.telemetry import AirframeTracer


def main() -> None:
    budget = BudgetTracker(max_cost_usd=1.00)
    tracer = AirframeTracer(trace_dir=".airframe/traces")

    with tracer.start_span("agent_run", kind="root"):
        # 1. Reserve before spending.
        reservation = budget.reserve(estimated_cost_usd=0.40, label="model call 1")
        with tracer.start_span("model_call", kind="model", attributes={"label": "call 1"}):
            actual_cost = 0.30  # from provider usage metadata
        budget.reconcile(reservation, input_tokens=1200, output_tokens=300, cost_usd=actual_cost)
        print(f"call 1 reconciled: spent ${actual_cost:.2f} of $1.00")

        # 2. A call that would overshoot is denied before it happens.
        try:
            budget.reserve(estimated_cost_usd=0.90, label="model call 2")
        except BudgetExceededError as err:
            print(f"call 2 DENIED pre-flight: {err}")

        # 3. Failed call: refund the reservation, budget is whole again.
        reservation = budget.reserve(estimated_cost_usd=0.50, label="model call 3")
        budget.refund(reservation)
        print("call 3 failed upstream: reservation refunded")

    print(f"\naudit trace: {tracer.trace_file}")
    print("inspect it:  airframe trace")


if __name__ == "__main__":
    main()
