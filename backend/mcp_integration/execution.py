"""Bounded, observable execution for tools discovered from the MCP provider."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
import traceback
import uuid
from contextvars import ContextVar
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, TypeVar

from fastapi import HTTPException, status

from cache.redis_client import get_redis_client
from mcp_integration.config import settings
from observability.sanitization import sanitize

logger = logging.getLogger(__name__)
request_id_context: ContextVar[str | None] = ContextVar("request_id", default=None)
T = TypeVar("T")

_SLOT_ACQUIRE = """
redis.replicate_commands()
local now_parts = redis.call('TIME')
local now = now_parts[1] * 1000 + math.floor(now_parts[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) < tonumber(ARGV[2]) then
  redis.call('ZADD', KEYS[1], now + tonumber(ARGV[3]), ARGV[1])
  redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[3]))
  return 1
end
return 0
"""
_SLOT_RELEASE = "return redis.call('ZREM', KEYS[1], ARGV[1])"

_CIRCUIT_ALLOW = """
redis.replicate_commands()
local state = redis.call('GET', KEYS[1]) or 'closed'
if state == 'open' then
  local until_ms = tonumber(redis.call('GET', KEYS[2]) or '0')
  local now_parts = redis.call('TIME')
  local now = now_parts[1] * 1000 + math.floor(now_parts[2] / 1000)
  if now < until_ms then return {0, math.ceil((until_ms - now) / 1000)} end
  redis.call('SET', KEYS[1], 'half_open')
  state = 'half_open'
end
if state == 'half_open' then
  if redis.call('SET', KEYS[3], '1', 'NX', 'PX', ARGV[1]) then return {1, 0} end
  return {0, 1}
end
return {1, 0}
"""
_CIRCUIT_SUCCESS = """
redis.call('SET', KEYS[1], 'closed')
redis.call('DEL', KEYS[2], KEYS[3], KEYS[4])
return 1
"""
_CIRCUIT_FAILURE = """
redis.replicate_commands()
local state = redis.call('GET', KEYS[1]) or 'closed'
local failures = redis.call('INCR', KEYS[2])
redis.call('PEXPIRE', KEYS[2], ARGV[3])
if state == 'half_open' or failures >= tonumber(ARGV[1]) then
  local now_parts = redis.call('TIME')
  local now = now_parts[1] * 1000 + math.floor(now_parts[2] / 1000)
  redis.call('SET', KEYS[1], 'open')
  redis.call('SET', KEYS[3], now + tonumber(ARGV[2]))
  redis.call('DEL', KEYS[4])
  return 'open'
end
return state
"""


def _retry_after_seconds(exc: BaseException) -> float | None:
    tool_content = getattr(exc, "tool_content", None)
    if tool_content:
        text = " ".join(
            block.get("text", "") if isinstance(block, dict)
            else getattr(block, "text", "") or str(block)
            for block in tool_content
        )
        match = __import__("re").search(r"retry[- ]after[:= ]+(\d+(?:\.\d+)?)", text, __import__("re").I)
        if match:
            try:
                return max(0.0, min(float(match.group(1)), settings.trip_timeout))
            except (TypeError, ValueError):
                pass
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {})
    value = headers.get("Retry-After") if headers else None
    if not value:
        return None
    try:
        return max(0.0, min(float(value), settings.trip_timeout))
    except (TypeError, ValueError):
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(
                0.0,
                min(
                    (retry_at - datetime.now(timezone.utc)).total_seconds(),
                    settings.trip_timeout,
                ),
            )
        except (TypeError, ValueError, OverflowError):
            return None


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError)):
        return True
    status_code = getattr(getattr(exc, "response", None), "status_code", None)
    if status_code is None:
        tool_content = getattr(exc, "tool_content", None)
        text = " ".join(
            block.get("text", "") if isinstance(block, dict)
            else getattr(block, "text", "") or str(block)
            for block in (tool_content or [])
        )
        if "429" in text or "rate limit" in text.casefold() or "too many requests" in text.casefold():
            status_code = 429
        if "403" in text or "permission" in text.casefold() or "not enabled" in text.casefold():
            status_code = 403
    if status_code == 429 or (isinstance(status_code, int) and status_code >= 500):
        return True
    if status_code in (401, 403, 400, 404, 422):
        return False
    mcp_code = getattr(exc, "code", None)
    if isinstance(mcp_code, int):
        return -32099 <= mcp_code <= -32000 or mcp_code == -32603
    name = type(exc).__name__.lower()
    module = type(exc).__module__.lower()
    return any(token in name for token in (
        "timeout", "connecterror", "networkerror", "transporterror",
        "endofstream", "closedresource", "brokenpipe",
    )) or (
        module.startswith("httpx") and any(token in name for token in ("error", "exception"))
    )


def _exception_text(exc: BaseException) -> str:
    tool_content = getattr(exc, "tool_content", None)
    if tool_content:
        return " ".join(
            block.get("text", "") if isinstance(block, dict)
            else getattr(block, "text", "") or str(block)
            for block in tool_content
        ).strip()
    return str(exc)


def _provider_error_details(exc: BaseException) -> dict[str, Any]:
    text = _exception_text(exc)
    response = getattr(exc, "response", None)
    http_status = getattr(response, "status_code", None)
    if http_status is None:
        import re
        match = re.search(r"\b(403|429|[45]\d{2})\b", text)
        if match:
            http_status = int(match.group(1))
    import re
    code_match = re.search(r"(?:provider[_ ]?error[_ ]?code|error[_ ]?code|code)\s*[:=]\s*[\"']?([^,\s\"']+)", text, re.I)
    provider_error_code = code_match.group(1) if code_match else None
    lower = text.casefold()
    if http_status == 403 or "not enabled" in lower or "permission" in lower:
        category = "ACCOUNT_PERMISSION_DENIED"
    elif http_status == 429 or "rate limit" in lower or "too many requests" in lower:
        category = "RATE_LIMITED"
    else:
        category = type(exc).__name__
    return {
        "http_status": http_status,
        "provider_error_code": provider_error_code,
        "provider_error_category": category,
        "provider_error_message": text[:500],
        "provider_error_text": text[:1000],
    }


class MCPExecutionManager:
    """Per-worker local semaphore plus Redis-wide provider slots and circuit state."""

    def __init__(self) -> None:
        self._semaphore = asyncio.Semaphore(settings.max_concurrent_calls)
        self._slot_key = "mcp:ignav:active_calls"
        self._circuit_keys = (
            "mcp:ignav:circuit:state",
            "mcp:ignav:circuit:open_until_ms",
            "mcp:ignav:circuit:half_open_probe",
            "mcp:ignav:circuit:failures",
        )

    async def _acquire_provider_slot(self, token: str) -> None:
        lease_ms = int(
            (settings.tool_timeout * (settings.max_retries + 1)
             + 30 * settings.max_retries
             + settings.retry_base_delay * (2 ** settings.max_retries) + 5) * 1000
        )
        deadline = time.monotonic() + settings.concurrency_wait_timeout
        redis = get_redis_client()
        while True:
            acquired = await redis.eval(
                _SLOT_ACQUIRE, 1, self._slot_key,
                token, settings.max_concurrent_calls, lease_ms,
            )
            if acquired:
                return
            if time.monotonic() >= deadline:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Travel provider is at capacity. Please retry shortly.",
                    headers={"Retry-After": "2"},
                )
            await asyncio.sleep(min(0.1, max(0.0, deadline - time.monotonic())))

    async def _release_provider_slot(self, token: str) -> None:
        await get_redis_client().eval(_SLOT_RELEASE, 1, self._slot_key, token)

    async def _circuit_admit(self) -> None:
        allowed, retry_after = await get_redis_client().eval(
            _CIRCUIT_ALLOW, 3, *self._circuit_keys[:3],
            int(settings.circuit_breaker_reset_timeout * 1000),
        )
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Travel provider is temporarily unavailable.",
                headers={"Retry-After": str(max(int(retry_after), 1))},
            )

    async def _circuit_success(self) -> None:
        await get_redis_client().eval(_CIRCUIT_SUCCESS, 4, *self._circuit_keys)

    async def _circuit_failure(self) -> str:
        return await get_redis_client().eval(
            _CIRCUIT_FAILURE, 4,
            self._circuit_keys[0], self._circuit_keys[3],
            self._circuit_keys[1], self._circuit_keys[2],
            settings.circuit_breaker_threshold,
            int(settings.circuit_breaker_reset_timeout * 1000),
            int(settings.circuit_breaker_reset_timeout * 2000),
        )

    async def execute(
        self,
        *,
        tool_name: str,
        operation: Callable[[], Awaitable[T]],
        retryable: bool = True,
        request_id: str | None = None,
        on_retry: Callable[[int, str], None] | None = None,
    ) -> T | str:
        existing_request_id = request_id_context.get()
        context_token = None
        if existing_request_id:
            request_id = existing_request_id
        else:
            request_id = request_id or str(uuid.uuid4())
            context_token = request_id_context.set(request_id)
        try:
            return await self._execute_with_request_id(
                tool_name=tool_name,
                operation=operation,
                retryable=retryable,
                request_id=request_id,
                on_retry=on_retry,
            )
        finally:
            if context_token is not None:
                request_id_context.reset(context_token)

    async def _execute_with_request_id(
        self,
        *,
        tool_name: str,
        operation: Callable[[], Awaitable[T]],
        retryable: bool = True,
        request_id: str | None = None,
        on_retry: Callable[[int, str], None] | None = None,
    ) -> T | str:
        request_id = request_id or request_id_context.get() or str(uuid.uuid4())
        token = str(uuid.uuid4())
        started = time.monotonic()
        retries = 0

        async with self._semaphore:
            await self._acquire_provider_slot(token)
            try:
                await self._circuit_admit()
                while True:
                    try:
                        async with asyncio.timeout(settings.tool_timeout):
                            result = await operation()
                        try:
                            await self._circuit_success()
                        except Exception:
                            logger.exception(
                                "Failed to update shared MCP circuit state after success",
                                extra={"request_id": request_id, "mcp_tool": tool_name},
                            )
                        self._log(request_id, tool_name, started, "success", retries, None)
                        return result
                    except asyncio.CancelledError:
                        raise
                    except HTTPException:
                        raise
                    except Exception as exc:
                        transient = _is_transient(exc)
                        circuit_state = "closed"
                        if isinstance(exc, (AttributeError, TypeError, KeyError)):
                            logger.error(
                                "MCP programming or response parsing error; retry disabled",
                                extra={
                                    "request_id": request_id,
                                    "mcp_tool": tool_name,
                                    "error_category": type(exc).__name__,
                                    "original_exception_message": str(sanitize(str(exc)))[:500],
                                },
                            )
                            raise
                        if transient:
                            try:
                                circuit_state = await self._circuit_failure()
                            except Exception:
                                logger.exception(
                                    "Failed to update shared MCP circuit state after error",
                                    extra={"request_id": request_id, "mcp_tool": tool_name},
                                )
                        if transient and retryable and retries < settings.max_retries:
                            delay = _retry_after_seconds(exc)
                            if delay is None:
                                delay = settings.retry_base_delay * (2 ** retries)
                                delay *= random.uniform(0.75, 1.25)
                            retries += 1
                            if on_retry is not None:
                                try:
                                    on_retry(retries, type(exc).__name__)
                                except Exception:
                                    logger.debug("MCP retry observer failed", extra={"mcp_tool": tool_name})
                            logger.warning(
                                "MCP transient failure; retry scheduled",
                                extra={
                                    "request_id": request_id,
                                    "mcp_tool": tool_name,
                                    "retry_count": retries,
                                    "error_category": type(exc).__name__,
                                    "circuit_state": circuit_state,
                                },
                            )
                            await asyncio.sleep(delay)
                            continue
                        self._log(
                            request_id, tool_name, started, "failure", retries,
                            "transient" if transient else "tool_or_provider_error",
                        )
                        provider_details = _provider_error_details(exc)
                        logger.error(
                            "MCP tool/provider failure",
                            extra={
                                "request_id": request_id,
                                "mcp_tool": tool_name,
                                "original_exception_type": type(exc).__name__,
                                "original_exception_message": str(sanitize(str(exc)))[:500],
                                **sanitize(provider_details),
                            },
                        )
                        message = {
                            "status": "error",
                            "tool": tool_name,
                            "error": "Travel provider request failed; no result was available.",
                            "error_category": provider_details["provider_error_category"],
                            "retry_count": retries,
                            "request_id": request_id,
                            "original_exception_type": type(exc).__name__,
                            "original_exception_message": str(exc)[:500],
                            **provider_details,
                            "traceback": traceback.format_exc()[-4000:],
                        }
                        return json.dumps(message)
            finally:
                try:
                    await asyncio.shield(self._release_provider_slot(token))
                except Exception:
                    logger.exception(
                        "Failed to release distributed MCP concurrency slot",
                        extra={"request_id": request_id, "mcp_tool": tool_name},
                    )

    @staticmethod
    def _log(
        request_id: str,
        tool_name: str,
        started: float,
        outcome: str,
        retries: int,
        category: str | None,
    ) -> None:
        logger.info(
            "MCP tool execution finished",
            extra={
                "request_id": request_id,
                "mcp_server": "ignav",
                "mcp_tool": tool_name,
                "duration_ms": round((time.monotonic() - started) * 1000, 2),
                "outcome": outcome,
                "retry_count": retries,
                "error_category": category,
            },
        )


mcp_execution = MCPExecutionManager()
