from contextlib import asynccontextmanager

from fastapi import FastAPI

from cache.redis_client import connect_to_redis, close_redis_connection
from mcp_integration.runtime import mcp_runtime
import logging

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await connect_to_redis()
    try:
        try:
            await mcp_runtime.start()
        except Exception:
            logger.exception("Initial travel MCP connection failed; requests can retry later")
        yield
    finally:
        try:
            await mcp_runtime.close()
        finally:
            await close_redis_connection()
