"""Denial report: aggregate audit traces to tune policy (#51).

Reads the JSONL audit spans the tracer writes (``decision``,
``reason_code``, ``reason``, ``tool`` attributes on ``tool:<name>``
spans) and aggregates denials by kind, tool and reason — so an
allowlist or approval rule can be tuned from evidence instead of
guesswork, without weakening it blindly.

    from airframe.report import build_denial_report
    report = build_denial_report([".airframe/traces"])

Or from the shell: ``airframe report`` (``--json`` for CI).
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# Counter keys are agent-controlled: bound them so a 1MB tool name or
# reason cannot bloat the report, and normalise whitespace so
# "budget  exceeded" / " budget exceeded\n" count as one reason.
MAX_TOOL = 256
MAX_REASON = 512
MAX_KIND = 128
MAX_DECISION = 64
_TRUNCATION_MARKER = "…[truncated]"
# Largest ns timestamp datetime can represent (9999-12-31T23:59:59Z).
_MAX_NS = 253_402_300_799_999_999_999


def _normalise(text: str, cap: int) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= cap:
        return collapsed
    return collapsed[: cap - len(_TRUNCATION_MARKER)] + _TRUNCATION_MARKER


def _trace_files(
    paths: Iterable[str | Path],
) -> tuple[list[Path], list[str]]:
    files: list[Path] = []
    missing: list[str] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            files.extend(sorted(path.glob("*.jsonl")))
        elif path.is_file():
            files.append(path)
        else:
            # Surface it: silently skipping a typo'd path makes an
            # empty report look like "no denials".
            missing.append(str(path))
    return files, missing


def _valid_start_ns(value: Any) -> int | None:
    """Only a real, in-range int timestamp counts.

    bool is an int subclass, floats/negatives/huge ints (10**30)
    must not crash or poison the first/last conversion.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > _MAX_NS:
        return None
    return value


def build_denial_report(
    paths: Iterable[str | Path], *, top_reasons: int = 10
) -> dict[str, Any]:
    """Aggregate ALLOW/DENY/EXPIRED decisions from trace JSONL.

    ``paths`` may mix trace files and directories (all ``*.jsonl``
    inside). Malformed lines — including non-UTF8 ones — are
    counted, never fatal. Paths that do not exist are returned in
    ``missing_paths`` rather than silently skipped. Files are
    streamed line by line. Only fields the tracer actually writes
    are aggregated.
    """
    files, missing_paths = _trace_files(paths)
    decisions: Counter[str] = Counter()
    by_kind: Counter[str] = Counter()
    by_tool: Counter[str] = Counter()
    by_reason: Counter[str] = Counter()
    spans = 0
    malformed = 0
    first_ns: int | None = None
    last_ns: int | None = None

    for trace_file in files:
        try:
            handle = trace_file.open("rb")
        except OSError:
            missing_paths.append(str(trace_file))
            continue
        with handle:
            for raw in handle:
                if not raw.strip():
                    continue
                try:
                    line = raw.decode("utf-8")
                    span = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                    malformed += 1
                    continue
                if not isinstance(span, dict):
                    malformed += 1
                    continue
                spans += 1
                start_ns = _valid_start_ns(span.get("start_ns"))
                if start_ns is not None:
                    first_ns = (
                        start_ns if first_ns is None else min(first_ns, start_ns)
                    )
                    last_ns = (
                        start_ns if last_ns is None else max(last_ns, start_ns)
                    )
                attrs = span.get("attributes")
                if not isinstance(attrs, dict):
                    continue
                raw_decision = attrs.get("decision")
                if not isinstance(raw_decision, str):
                    continue
                decision = _normalise(raw_decision, MAX_DECISION).upper()
                if not decision:
                    continue
                decisions[decision] += 1
                if decision != "DENY":
                    continue
                kind = attrs.get("reason_code")
                by_kind[
                    _normalise(kind, MAX_KIND)
                    if isinstance(kind, str) and kind.strip()
                    else "denied"
                ] += 1
                tool = attrs.get("tool")
                if not isinstance(tool, str) or not tool.strip():
                    name = span.get("name")
                    tool = (
                        name.removeprefix("tool:")
                        if isinstance(name, str) and name.startswith("tool:")
                        else "unknown"
                    )
                by_tool[_normalise(tool, MAX_TOOL) or "unknown"] += 1
                reason = attrs.get("reason") or span.get("error")
                if isinstance(reason, str):
                    normalised = _normalise(reason, MAX_REASON)
                    if normalised:
                        by_reason[normalised] += 1

    def iso(ns: int | None) -> str | None:
        if ns is None:
            return None
        try:
            return datetime.fromtimestamp(
                ns / 1e9, tz=timezone.utc
            ).isoformat()
        except (OverflowError, OSError, ValueError):
            return None

    return {
        "files": [str(f) for f in files],
        "missing_paths": missing_paths,
        "spans": spans,
        "malformed_lines": malformed,
        "decisions": dict(decisions.most_common()),
        "denials": decisions.get("DENY", 0),
        "denials_by_kind": dict(by_kind.most_common()),
        "denials_by_tool": dict(by_tool.most_common()),
        "top_denial_reasons": [
            {"reason": reason, "count": count}
            for reason, count in by_reason.most_common(max(0, top_reasons))
        ],
        "first_span_at": iso(first_ns),
        "last_span_at": iso(last_ns),
    }
