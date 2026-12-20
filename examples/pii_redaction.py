"""PII redaction before prompt, log or trace — Presidio sensor.

Install: pip install 'airframe-harness[pii]'
         python -m spacy download en_core_web_sm
Run:     python examples/pii_redaction.py

Synthetic data only. Diagnostics record entity types and counts,
never original values — the audit trail proves redaction happened
without storing what was redacted.
"""

import asyncio

from airframe import PresidioPIISensor

TICKET = (
    "Customer Priya Sharma (priya.sharma@example.com, +91 98765 43210) "
    "reports a failed refund to card 4111 1111 1111 1111, "
    "account acct_42, PAN ABCDE1234F."
)


async def main() -> None:
    sensor = PresidioPIISensor(
        # Indian identifiers score lower; 0.3 catches phone + PAN.
        score_threshold=0.3,
        custom_patterns={"ACCOUNT_ID": r"acct_\d+"},
    )
    result = await sensor.evaluate(TICKET)
    print("passed:      ", result.passed)
    print("redacted:    ", result.diagnostics["redacted_text"])
    print("entities:    ", result.diagnostics["entity_counts"])

    blocker = PresidioPIISensor(mode="block", score_threshold=0.3)
    blocked = await blocker.evaluate(TICKET)
    print("block mode:  ", "passed" if blocked.passed else f"FAILED — {blocked.message}")


if __name__ == "__main__":
    asyncio.run(main())
