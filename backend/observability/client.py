"""Lazy, reusable Langfuse v5 client construction."""

from __future__ import annotations

import logging
import threading
from typing import Any

from observability.config import settings

logger = logging.getLogger(__name__)
_client: Any = None
_lock = threading.Lock()
_warned = False
_initialization_failed = False


def get_langfuse() -> Any | None:
    global _client, _warned, _initialization_failed
    if not settings.enabled:
        return None
    if _initialization_failed:
        return None
    if _client is not None:
        return _client
    with _lock:
        if _client is not None:
            return _client
        if _initialization_failed:
            return None
        try:
            settings.validate()
            from langfuse import Langfuse

            _client = Langfuse(
                public_key=settings.public_key,
                secret_key=settings.secret_key,
                base_url=settings.base_url,
                environment=settings.environment,
                tracing_enabled=True,
            )
        except Exception as exc:
            _initialization_failed = True
            if not _warned:
                logger.warning("Langfuse unavailable; tracing disabled for this process: %s", type(exc).__name__)
                _warned = True
            return None
    return _client


def initialize_langfuse() -> bool:
    """Initialize once at startup without making a network request."""
    if not settings.enabled:
        return False
    return get_langfuse() is not None


def flush_langfuse() -> None:
    client = get_langfuse()
    if client is None:
        return
    try:
        client.flush()
    except Exception as exc:
        logger.warning("Langfuse flush failed: %s", type(exc).__name__)
    finally:
        try:
            client.shutdown()
        except Exception as exc:
            logger.warning("Langfuse client shutdown failed: %s", type(exc).__name__)
