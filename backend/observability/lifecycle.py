"""FastAPI startup/shutdown hooks for the shared Langfuse client."""

import asyncio
import logging

from observability.client import flush_langfuse, initialize_langfuse

logger = logging.getLogger(__name__)


async def startup_observability() -> None:
    try:
        initialize_langfuse()
    except Exception as exc:
        logger.warning("Langfuse startup failed; application remains available: %s", type(exc).__name__)


async def shutdown_observability() -> None:
    try:
        await asyncio.to_thread(flush_langfuse)
    except Exception as exc:
        logger.warning("Langfuse shutdown failed; application cleanup continues: %s", type(exc).__name__)
