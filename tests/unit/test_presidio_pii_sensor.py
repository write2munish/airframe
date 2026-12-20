"""Presidio PII sensor: redaction proven with synthetic PII, offline."""

import pytest

pytest.importorskip("presidio_analyzer")
pytest.importorskip("presidio_anonymizer")

from airframe.sensors import PresidioPIISensor, SensorPipeline  # noqa: E402


@pytest.fixture(scope="module")
def sensor() -> PresidioPIISensor:
    return PresidioPIISensor(custom_patterns={"ACCOUNT_ID": r"ACCT-\d{6}"})


def test_redacts_email_card_and_custom_account_id(sensor):
    text = "Mail munish@example.com, card 4111 1111 1111 1111, account ACCT-123456"
    redacted, counts = sensor.redact(text)
    assert "munish@example.com" not in redacted
    assert "4111" not in redacted
    assert "ACCT-123456" not in redacted
    assert counts.get("EMAIL_ADDRESS", 0) >= 1
    assert counts.get("CREDIT_CARD", 0) >= 1
    assert counts.get("ACCOUNT_ID", 0) >= 1


def test_clean_text_unchanged(sensor):
    redacted, counts = sensor.redact("The quarterly report is ready for review.")
    assert counts == {}
    assert redacted == "The quarterly report is ready for review."


@pytest.mark.asyncio
async def test_block_mode_fails_on_pii(sensor):
    blocker = PresidioPIISensor(mode="block")
    result = await blocker.evaluate("Contact munish@example.com for details")
    assert result.passed is False
    assert "munish@example.com" not in result.message
    assert "redacted_text" not in result.diagnostics


@pytest.mark.asyncio
async def test_pipeline_redact_mode_passes_with_redacted_text(sensor):
    pipeline = SensorPipeline([sensor])
    results = await pipeline.run("Reach me at munish@example.com")
    assert results[0].passed is True
    assert "munish@example.com" not in results[0].diagnostics["redacted_text"]
    assert results[0].diagnostics["entity_counts"].get("EMAIL_ADDRESS", 0) >= 1
