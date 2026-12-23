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


def _trace_files(paths: Iterable[str | Path]) -> list[Path]:
    files: list[Path] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            files.extend(sorted(path.glob("*.jsonl")))
        elif path.is_file():
            files.append(path)
    return files


def build_denial_report(
    paths: Iterable[str | Path], *, top_reasons: int = 10
) -> dict[str, Any]:
    """Aggregate ALLOW/DENY/EXPIRED decisions from trace JSONL.

    ``paths`` may mix trace files and directories (all ``*.jsonl``
    inside). Malformed lines are counted, never fatal. Only fields
    the tracer actually writes are aggregated.
    """
    files = _trace_files(paths)
    decisions: Counter[str] = Counter()
    by_kind: Counter[str] = Counter()
    by_tool: Counter[str] = Counter()
    by_reason: Counter[str] = Counter()
    spans = 0
    malformed = 0
    first_ns: int | None = None
    last_ns: int | None = None

    for trace_file in files:
        for line in trace_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                span = json.loads(line)
            except json.JSONDecodeError:
                malformed += 1
                continue
            if not isinstance(span, dict):
                malformed += 1
                continue
            spans += 1
            start_ns = span.get("start_ns")
            if isinstance(start_ns, int):
                first_ns = start_ns if first_ns is None else min(first_ns, start_ns)
                last_ns = start_ns if last_ns is None else max(last_ns, start_ns)
            attrs = span.get("attributes")
            if not isinstance(attrs, dict):
                continue
            decision = attrs.get("decision")
            if not isinstance(decision, str):
                continue
            decisions[decision] += 1
            if decision != "DENY":
                continue
            kind = attrs.get("reason_code")
            by_kind[kind if isinstance(kind, str) and kind else "denied"] += 1
            tool = attrs.get("tool")
            if not isinstance(tool, str) or not tool:
                name = span.get("name")
                tool = (
                    name.removeprefix("tool:")
                    if isinstance(name, str) and name.startswith("tool:")
                    else "unknown"
                )
            by_tool[tool] += 1
            reason = attrs.get("reason") or span.get("error")
            if isinstance(reason, str) and reason:
                by_reason[reason] += 1

    def iso(ns: int | None) -> str | None:
        if ns is None:
            return None
        return datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).isoformat()

    return {
        "files": [str(f) for f in files],
        "spans": spans,
        "malformed_lines": malformed,
        "decisions": dict(decisions.most_common()),
        "denials": decisions.get("DENY", 0),
        "denials_by_kind": dict(by_kind.most_common()),
        "denials_by_tool": dict(by_tool.most_common()),
        "top_denial_reasons": [
            {"reason": reason, "count": count}
            for reason, count in by_reason.most_common(top_reasons)
        ],
        "first_span_at": iso(first_ns),
        "last_span_at": iso(last_ns),
    }
