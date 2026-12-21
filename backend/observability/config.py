"""Validated settings for optional Langfuse observability."""

from __future__ import annotations

import os
import logging
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)


def _flag(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    lowered = value.strip().casefold()
    if lowered in {"true", "1", "yes", "on"}:
        return True
    if lowered in {"false", "0", "no", "off"}:
        return False
    logger.warning("Invalid Langfuse boolean configuration for %s; using default", name)
    return default


@dataclass(frozen=True)
class LangfuseSettings:
    enabled: bool = _flag("LANGFUSE_ENABLED", False)
    public_key: str | None = os.getenv("LANGFUSE_PUBLIC_KEY")
    secret_key: str | None = os.getenv("LANGFUSE_SECRET_KEY")
    base_url: str = os.getenv("LANGFUSE_BASE_URL", "https://cloud.langfuse.com")
    environment: str = os.getenv("LANGFUSE_ENVIRONMENT", "development")
    capture_input: bool = _flag("LANGFUSE_CAPTURE_INPUT", False)
    capture_output: bool = _flag("LANGFUSE_CAPTURE_OUTPUT", False)
    prompt_management: bool = _flag("LANGFUSE_PROMPT_MANAGEMENT", False)
    prompt_label: str = os.getenv("LANGFUSE_PROMPT_LABEL", "production")
    sensitive_fields: frozenset[str] = frozenset(
        field.strip().casefold().replace("-", "_")
        for field in os.getenv("LANGFUSE_SENSITIVE_FIELDS", "").split(",")
        if field.strip()
    )

    def validate(self) -> None:
        if not self.enabled:
            return
        if not self.public_key or not self.secret_key:
            raise ValueError("LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are required when enabled")
        if not self.base_url.startswith(("https://", "http://")):
            raise ValueError("LANGFUSE_BASE_URL must be an HTTP(S) URL")


settings = LangfuseSettings()
