"""Extract clean JSON from model output (markdown fences, prose wrappers)."""

from __future__ import annotations

import json
import re


def extract_json_payload(raw_text: str) -> str:
    """Extract clean JSON substring from model output, stripping markdown fencing if present."""
    text = raw_text.strip()

    # 1. Strip exact outer markdown fence first (safe when JSON strings contain nested backticks)
    outer_fence_match = re.match(r"^```(?:json)?\s*\n([\s\S]*)\n```\s*$", text)
    if outer_fence_match:
        inner = outer_fence_match.group(1).strip()
        try:
            json.loads(inner)
            return inner
        except Exception:
            pass

    # 2. Match outermost JSON object { ... } if it parses as valid JSON
    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
        brace_slice = text[first_brace : last_brace + 1]
        try:
            json.loads(brace_slice)
            return brace_slice
        except Exception:
            pass

    # 3. Fallback to fenced code block extraction
    code_block_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if code_block_match:
        return code_block_match.group(1).strip()

    # 4. Fallback to outermost brace slice so callers/validators see exact JSON error details
    if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
        return text[first_brace : last_brace + 1]

    return text


