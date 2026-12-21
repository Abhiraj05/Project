"""Approximate and protect per-request Gemini input size."""

from __future__ import annotations

import json
import logging
import math
import os
from collections import Counter
from typing import Any

logger = logging.getLogger(__name__)

# This is a request-size safety cap, not a model or account quota. The default
# leaves ample room for normal prompts while avoiding accidental oversized calls.
DEFAULT_INPUT_TOKEN_BUDGET = 100_000


class GeminiInputBudgetExceeded(ValueError):
    """Raised before a request whose estimated input exceeds the configured budget."""


def _serialize(value: Any) -> str:
    if isinstance(value, str):
        return value
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json", exclude_none=True)
    elif hasattr(value, "dict") and callable(value.dict):
        value = value.dict()
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def _estimate_tokens(text: str) -> int:
    return math.ceil(len(text.encode("utf-8")) / 3)


def inspect_request(messages: Any, tools: Any = None) -> dict[str, Any]:
    rows = list(messages or [])
    categories: Counter[str] = Counter()
    tool_result_chars = 0
    tool_result_count = 0
    tool_result_payloads: Counter[str] = Counter()
    for message in rows:
        if isinstance(message, dict):
            role = message.get("role", "unknown")
            content = message.get("content", "")
            is_tool_result = role == "tool"
        else:
            role = getattr(message, "type", "unknown")
            content = getattr(message, "content", "")
            is_tool_result = role == "tool"
        serialized = _serialize(message)
        category = "system_prompt" if role == "system" else (
            "tool_results" if is_tool_result else f"messages_{role}"
        )
        categories[category] += len(serialized.encode("utf-8"))
        if is_tool_result:
            tool_result_count += 1
            tool_result_chars += len(serialized)
            tool_result_payloads[serialized] += 1

    tool_chars = len(_serialize(tools).encode("utf-8")) if tools else 0
    component_tokens = {name: _estimate_tokens(" " * size) for name, size in categories.items()}
    if tool_chars:
        component_tokens["tool_definitions"] = _estimate_tokens(" " * tool_chars)
    estimate = sum(component_tokens.values()) + (len(rows) * 8) + 64
    return {
        "estimated_input_tokens": estimate,
        "message_count": len(rows),
        "tool_result_count": tool_result_count,
        "tool_result_chars": tool_result_chars,
        "duplicate_tool_result_count": sum(count - 1 for count in tool_result_payloads.values()),
        "component_tokens": component_tokens,
        "largest_component": max(component_tokens, key=component_tokens.get) if component_tokens else "overhead",
    }


def enforce_request_budget(messages: Any, tools: Any = None, *, call_path: str) -> dict[str, Any]:
    report = inspect_request(messages, tools)
    budget = int(os.getenv("GEMINI_INPUT_TOKEN_BUDGET", str(DEFAULT_INPUT_TOKEN_BUDGET)))
    logger.info(
        "Gemini request input estimate: path=%s estimated_tokens=%d budget=%d "
        "largest_component=%s tool_results=%d/%d_chars",
        call_path,
        report["estimated_input_tokens"],
        budget,
        report["largest_component"],
        report["tool_result_count"],
        report["tool_result_chars"],
    )
    if report["estimated_input_tokens"] > budget:
        raise GeminiInputBudgetExceeded(
            f"Estimated Gemini input ({report['estimated_input_tokens']} tokens) exceeds "
            f"the configured {budget}-token request-size budget; "
            f"largest component: {report['largest_component']}."
        )
    return report
