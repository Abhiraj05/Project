"""Opt-in Langfuse prompt retrieval with bounded local fallback behavior."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from observability.client import get_langfuse
from observability.config import settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PromptText:
    name: str
    text: str
    source: str
    version: int | None
    label: str


async def resolve_prompt(name: str, local_fallback: str) -> PromptText:
    """Fetch an optional Langfuse text prompt; local source remains authoritative fallback."""
    if not settings.enabled or not settings.prompt_management:
        return PromptText(name, local_fallback, "local", None, settings.prompt_label)
    client = get_langfuse()
    if client is None:
        return PromptText(name, local_fallback, "local_fallback", None, settings.prompt_label)
    try:
        prompt = await asyncio.to_thread(
            client.get_prompt,
            name,
            label=settings.prompt_label,
            type="text",
            fallback=local_fallback,
            max_retries=0,
            fetch_timeout_seconds=2,
        )
        text = prompt.compile()
        version = getattr(prompt, "version", None)
        source = "langfuse" if isinstance(version, int) else "local_fallback"
        return PromptText(name, text, source, version if isinstance(version, int) else None, settings.prompt_label)
    except Exception as exc:
        logger.warning("Langfuse prompt retrieval failed; using local prompt: name=%s error=%s", name, type(exc).__name__)
        return PromptText(name, local_fallback, "local_fallback", None, settings.prompt_label)
