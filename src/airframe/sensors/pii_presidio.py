"""PII redaction sensor built on Microsoft Presidio (optional extra).

Install with ``pip install airframe-harness[pii]``. Presidio is imported
lazily so the core package stays light; constructing this sensor without
the extra raises an actionable ImportError.

Governance contract: PII is redacted before it reaches a prompt, log or
trace, and diagnostics record entity types and counts only — never the
original values. The audit trail proves redaction happened without
storing what was redacted.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

from airframe.governance.errors import safe_str, validate_str_collection
from airframe.sensors.base import Sensor, SensorResult

DEFAULT_ENTITIES = [
    "PERSON",
    "EMAIL_ADDRESS",
    "PHONE_NUMBER",
    "CREDIT_CARD",
    "IBAN_CODE",
    "IN_AADHAAR",
    "IN_PAN",
    "IP_ADDRESS",
    # URL deliberately excluded: Presidio's URL recognizer fetches the
    # Public Suffix List over the network (tldextract), which breaks
    # offline/air-gapped use and false-positives inside email addresses.
    # Opt in explicitly with entities=[..., "URL"] if you need it.
]

_INSTALL_HINT = (
    "PresidioPIISensor requires the optional PII extra: "
    "pip install 'airframe-harness[pii]' "
    "(presidio-analyzer + presidio-anonymizer + a spaCy model, "
    "e.g. python -m spacy download en_core_web_sm)"
)


def _model_install_hint(spacy_model: str) -> str:
    """Actionable hint when the spaCy model is missing/broken (#85).

    Presidio auto-downloads a missing model over the network, so
    offline the raw network error surfaced instead of this hint.
    The sensor preflight-checks the model and never lets that
    download start.

    Lead with ``python -m spacy download`` (#88 item 85b):
    spaCy models are not on PyPI, so the earlier hint's first
    command (``pip install <model>``) failed with "No matching
    distribution found" on a PyPI index/proxy. Offline hosts
    install the model wheel from the spaCy GitHub release or
    an internal mirror instead.
    """
    return (
        f"PresidioPIISensor requires the spaCy model "
        f"{spacy_model!r}, which is not installed (or could not "
        f"be loaded): python -m spacy download {spacy_model}; "
        f"spaCy models are not on PyPI, so offline/air-gapped "
        f"hosts should install the model wheel from the spaCy "
        f"GitHub release or an internal mirror instead "
        f"(pip install <model-wheel>); the PII extra itself is "
        f"pip install 'airframe-harness[pii]'"
    )


class PresidioPIISensor(Sensor):
    """Detect and redact PII in candidate text using Presidio.

    Args:
        entities: Presidio entity types to detect. Defaults to a
            payments-relevant set including Indian identifiers.
        mode: ``"redact"`` passes with ``redacted_text`` in diagnostics;
            ``"block"`` fails the sensor when any PII is found.
        score_threshold: Minimum Presidio confidence (0-1).
        custom_patterns: ``{entity_type: regex}`` for identifiers only
            your organisation knows (account IDs, customer IDs).
        language: Presidio language code.
        spacy_model: spaCy model for NER recognizers. The small model
            keeps installs light; use ``en_core_web_lg`` for best recall.
        name: Sensor name.
    """

    def __init__(
        self,
        entities: list[str] | None = None,
        mode: str = "redact",
        score_threshold: float = 0.5,
        custom_patterns: dict[str, str] | None = None,
        language: str = "en",
        spacy_model: str = "en_core_web_sm",
        name: str = "presidio_pii",
    ) -> None:
        if mode not in ("redact", "block"):
            raise ValueError(f"mode must be 'redact' or 'block', got {mode!r}")
        # Validate config before the optional-dependency import so
        # bad configuration fails the same with/without Presidio:
        # bare-string entities would iterate characters, an empty
        # list silently fell back to defaults, and an out-of-range
        # threshold disables detection.
        validated_entities = (
            list(DEFAULT_ENTITIES) if entities is None else list(
                validate_str_collection(
                    entities, "entities", allow_empty=False
                )
            )
        )
        if isinstance(score_threshold, bool) or not isinstance(
            score_threshold, (int, float)
        ) or not math.isfinite(score_threshold) or not (
            0.0 <= score_threshold <= 1.0
        ):
            raise ValueError(
                "score_threshold must be a number between 0 and 1, "
                f"got {score_threshold!r}"
            )
        if custom_patterns is not None and not isinstance(
            custom_patterns, dict
        ):
            raise ValueError(
                "custom_patterns must be a dict of entity -> regex, "
                f"got {type(custom_patterns).__name__}"
            )
        validated_patterns: dict[str, str] = {}
        for entity, regex in (custom_patterns or {}).items():
            if not isinstance(entity, str) or not entity.strip():
                raise ValueError(
                    "custom_patterns keys must be non-empty strings, "
                    f"got {entity!r}"
                )
            if not isinstance(regex, str) or not regex:
                raise ValueError(
                    f"custom_patterns[{entity!r}] must be a non-empty "
                    f"regex string, got {regex!r}"
                )
            try:
                re.compile(regex)
            except re.error as exc:
                raise ValueError(
                    f"invalid custom pattern for {entity!r}: {exc}"
                ) from exc
            validated_patterns[entity] = regex
        if not isinstance(spacy_model, str) or not spacy_model.strip():
            raise ValueError(
                "spacy_model must be a non-empty string, "
                f"got {spacy_model!r}"
            )
        if not isinstance(language, str) or not language.strip():
            raise ValueError(
                f"language must be a non-empty string, got {language!r}"
            )
        try:
            from presidio_analyzer import AnalyzerEngine, Pattern, PatternRecognizer
            from presidio_analyzer.nlp_engine import NlpEngineProvider
            from presidio_anonymizer import AnonymizerEngine
        except ImportError as exc:
            raise ImportError(_INSTALL_HINT) from exc
        # Preflight the spaCy model (#85): Presidio's engine
        # auto-downloads a missing model, so offline/air-gapped
        # construction died with a raw network error instead of
        # the install hint. Check first; never start a download
        # from a governance sensor constructor. A local model
        # directory path is as valid as an installed package.
        try:
            import spacy
        except ImportError as exc:
            raise ImportError(_INSTALL_HINT) from exc
        if not (
            spacy.util.is_package(spacy_model)
            or Path(spacy_model).exists()
        ):
            raise ImportError(_model_install_hint(spacy_model))

        self._name = name
        # Copies: caller mutation of entities/custom_patterns (or
        # of DEFAULT_ENTITIES) must not alias into this sensor.
        self.entities = list(validated_entities)
        self.mode = mode
        self.score_threshold = float(score_threshold)
        self.language = language

        provider = NlpEngineProvider(
            nlp_configuration={
                "nlp_engine_name": "spacy",
                "models": [{"lang_code": language, "model_name": spacy_model}],
            }
        )
        try:
            self._analyzer = AnalyzerEngine(
                nlp_engine=provider.create_engine(),
                supported_languages=[language],
            )
        except (ImportError, OSError) as exc:
            # Model present but unloadable/incompatible, or a
            # download/network failure slipped past the preflight
            # (URLError/ConnectionError are OSError): the fix is
            # the same install hint, not the raw error (#85).
            raise ImportError(
                _model_install_hint(spacy_model)
            ) from exc
        # India recognizers ship with Presidio but are not in the default
        # registry; register them explicitly (payments-relevant IDs).
        try:
            from presidio_analyzer.predefined_recognizers import (
                InAadhaarRecognizer,
                InPanRecognizer,
            )

            self._analyzer.registry.add_recognizer(InAadhaarRecognizer())
            self._analyzer.registry.add_recognizer(InPanRecognizer())
        except ImportError:
            pass
        for entity, regex in validated_patterns.items():
            self._analyzer.registry.add_recognizer(
                PatternRecognizer(
                    supported_entity=entity,
                    patterns=[Pattern(name=f"{entity.lower()}_pattern", regex=regex, score=0.9)],
                )
            )
            if entity not in self.entities:
                self.entities.append(entity)
        self._anonymizer = AnonymizerEngine()  # type: ignore[no-untyped-call]

    @property
    def name(self) -> str:
        return self._name

    @property
    def tier(self) -> int:
        return 1

    def redact(self, text: str) -> tuple[str, dict[str, int]]:
        """Return (redacted_text, {entity_type: count}). Originals never returned."""
        if isinstance(text, (bytes, bytearray)):
            text = bytes(text).decode("utf-8", errors="replace")
        elif not isinstance(text, str):
            text = safe_str(text)
        results = self._analyzer.analyze(
            text=text,
            language=self.language,
            entities=list(self.entities),
            score_threshold=self.score_threshold,
        )
        counts = dict(Counter(r.entity_type for r in results))
        if not results:
            return text, counts
        redacted = self._anonymizer.anonymize(
            text=text, analyzer_results=results  # type: ignore[arg-type]
        ).text
        return redacted, counts

    async def evaluate(self, candidate: Any, context: dict[str, Any] | None = None) -> SensorResult:
        if isinstance(candidate, (bytes, bytearray)):
            text = bytes(candidate).decode("utf-8", errors="replace")
        elif isinstance(candidate, str):
            text = candidate
        else:
            text = safe_str(candidate)
        redacted, counts = self.redact(text)
        total = sum(counts.values())
        if total == 0:
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=True,
                message="No PII detected.",
                diagnostics={"entity_counts": {}, "redacted_text": text},
            )
        if self.mode == "block":
            return SensorResult(
                sensor_name=self.name,
                tier=self.tier,
                passed=False,
                message=f"PII detected and blocked: {counts}.",
                diagnostics={"entity_counts": counts},
            )
        return SensorResult(
            sensor_name=self.name,
            tier=self.tier,
            passed=True,
            message=f"PII redacted before use: {counts}.",
            diagnostics={"entity_counts": counts, "redacted_text": redacted},
        )
