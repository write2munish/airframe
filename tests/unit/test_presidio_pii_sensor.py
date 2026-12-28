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


# --- item 85: missing spaCy model shows the install hint ---
#
# Presidio auto-downloads a missing model; offline that surfaced
# a raw network error. The sensor preflight-checks the model and
# raises the hint without starting any download. Item 85b (#88):
# the hint must lead with `python -m spacy download <model>` —
# spaCy models are not on PyPI, so `pip install <model>` fails
# on a PyPI index/proxy; offline hosts install the model wheel
# from the spaCy GitHub release or an internal mirror.


def test_missing_spacy_model_raises_install_hint(monkeypatch):
    import spacy
    from presidio_analyzer.nlp_engine import NlpEngineProvider

    monkeypatch.setattr(
        spacy.util, "is_package", lambda name: False)
    download_attempted = []

    def _must_not_run(self):
        download_attempted.append(True)
        raise OSError("Failed to establish a new connection")

    monkeypatch.setattr(
        NlpEngineProvider, "create_engine", _must_not_run)
    with pytest.raises(ImportError) as excinfo:
        PresidioPIISensor()
    message = str(excinfo.value)
    assert "python -m spacy download en_core_web_sm" in message
    assert "pip install en_core_web_sm" not in message
    assert "not on PyPI" in message
    assert "model wheel" in message
    assert "GitHub release" in message
    assert "internal mirror" in message
    assert "airframe-harness[pii]" in message
    assert "connection" not in message
    assert download_attempted == []


def test_custom_missing_model_hint_names_that_model():
    with pytest.raises(ImportError) as excinfo:
        PresidioPIISensor(spacy_model="en_core_web_missing_xyz")
    message = str(excinfo.value)
    # Parameterised: the download command names the custom model.
    assert (
        "python -m spacy download en_core_web_missing_xyz"
        in message
    )
    assert "pip install en_core_web_missing_xyz" not in message


def test_model_load_network_error_becomes_install_hint(monkeypatch):
    # Model passes preflight but loading fails (broken/incompatible
    # install, download error): hint, not the raw network error.
    from presidio_analyzer.nlp_engine import NlpEngineProvider

    def _boom(self):
        raise OSError("Failed to establish a new connection")

    monkeypatch.setattr(NlpEngineProvider, "create_engine", _boom)
    with pytest.raises(ImportError) as excinfo:
        PresidioPIISensor()
    assert (
        "python -m spacy download en_core_web_sm"
        in str(excinfo.value)
    )
    assert "pip install en_core_web_sm" not in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, OSError)
