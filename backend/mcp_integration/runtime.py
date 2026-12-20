from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import random
from types import SimpleNamespace
from contextlib import suppress
from typing import Any

from langchain.mcp import MCPAdapter
from fastapi import HTTPException, status
from langchain_core.tools import StructuredTool

from cache.redis_client import get_redis_client
from mcp_integration.config import settings
from mcp_integration.execution import (
    _is_transient,
    _retry_after_seconds,
    mcp_execution,
)
from mcp_integration.clients import MCPServerConfig, configured_servers, create_mcp_client
from mcp_integration.geoapify_mcp_client import _create_client as _create_geoapify_client
from mcp_integration.hotelbeds_client import hotelbeds_activities
from mcp_integration.ignav_mcp_client import _create_client as _create_ignav_client
from mcp_integration.nuitee_mcp_client import _create_client as _create_nuitee_client

logger = logging.getLogger(__name__)
_CLIENT_FACTORIES = {
    "ignav": _create_ignav_client,
    "nuitee": _create_nuitee_client,
    "geoapify": _create_geoapify_client,
}

# Booking and other write operations are intentionally unavailable to the planner.
SIDE_EFFECT_TOOLS = frozenset({"prepare_hotel_booking", "create_hotel_booking"})
NUITEE_ALLOWED_EXACT = frozenset({
    "list_endpoints",
    "search_docs",
    "fetch_docs_page",
    "fetch_documentation",
    "search_dashboard_kb",
    "fetch_dashboard_feature",
    "search_experience_tours",
    "get_data_hotels",
    "get_data_hotel",
    "get_data_reviews",
    "get_data_places",
    "get_price_index_city",
    "get_price_index_hotels",
    "get_public_price",
    "get_hotel_tax_schema",
    "get_data_cities",
    "get_data_countries",
    "get_data_facilities",
    "get_data_hoteltypes",
    "get_data_chains",
    "get_data_languages",
})
NUITEE_ALLOWED_PREFIXES = (
    "get_experience_tour_",
    "get_hotels_match_",
    "get_rooms_match_",
    "get_data_hotels_",
    "get_data_places_",
)
NUITEE_BLOCKED_TERMS = (
    "book", "cancel", "create", "delete", "modify", "payment", "reserve", "update",
)


class MCPRuntime:
    """Own the app-lifetime MCP session and expose guarded read-only tools."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._adapters: dict[str, MCPAdapter] = {}
        self._tools: list[StructuredTool] = []
        self._source_tools: dict[str, tuple[str, Any]] = {}
        self._started = False

    async def start(self) -> None:
        async with self._lock:
            if self._started:
                return

            last_error: Exception | None = None
            server_configs = configured_servers()
            for server in server_configs:
                try:
                    adapter, tools = await self._connect_server(server)
                    self._adapters[server.name] = adapter
                    self._tools.extend(tools)
                    logger.info(
                        "MCP server connected and tools discovered",
                        extra={"mcp_server": server.name, "tool_names": [tool.name for tool in tools]},
                    )
                except asyncio.CancelledError:
                    await self._close_adapters()
                    raise
                except Exception as exc:
                    last_error = exc
                    logger.warning(
                        "MCP server initialization failed; other servers remain available",
                        extra={"mcp_server": server.name, "error_category": type(exc).__name__},
                    )

            try:
                await hotelbeds_activities.start()
                hotelbeds_tools = [
                    self._guard_tool(tool, "hotelbeds")
                    for tool in hotelbeds_activities.get_tools()
                ]
                self._tools.extend(hotelbeds_tools)
                if hotelbeds_tools:
                    logger.info(
                        "Hotelbeds read-only tools initialized",
                        extra={"tool_names": [tool.name for tool in hotelbeds_tools]},
                    )
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Hotelbeds initialization failed; other providers remain available",
                    extra={"provider": "hotelbeds", "error_category": type(exc).__name__},
                )

            if not self._tools:
                await self._close_adapters()
                if last_error is not None:
                    raise last_error
                raise RuntimeError("No configured travel provider exposed an allowed read-only tool")
            self._started = True

    async def _connect_server(
        self, server: MCPServerConfig
    ) -> tuple[MCPAdapter, list[StructuredTool]]:
        """Initialize one server session, discover safe tools, and retry transient failures."""
        last_error: Exception | None = None
        for attempt in range(settings.max_retries + 1):
            client_factory = _CLIENT_FACTORIES.get(server.name)
            client = client_factory() if client_factory else create_mcp_client(server)
            adapter = MCPAdapter(client)
            entered = False
            try:
                async with asyncio.timeout(settings.tool_timeout):
                    await adapter.__aenter__()
                    entered = True
                    discovered = await adapter.list_tools(cache_mode="refresh")
                selected = [tool for tool in discovered if self._tool_is_allowed(server, tool.name)]
                if not selected:
                    raise RuntimeError(f"{server.name} returned no allowed read-only tools")
                wrapped = [self._guard_tool(tool, server.name) for tool in selected]
                return adapter, wrapped
            except asyncio.CancelledError:
                if entered:
                    with suppress(Exception):
                        await adapter.__aexit__(None, None, None)
                raise
            except Exception as exc:
                last_error = exc
                if entered:
                    with suppress(Exception):
                        await adapter.__aexit__(None, None, None)
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                if status_code == 429 or attempt >= settings.max_retries or not _is_transient(exc):
                    break
                delay = _retry_after_seconds(exc)
                if delay is None:
                    delay = settings.retry_base_delay * (2 ** attempt) * random.uniform(0.75, 1.25)
                await asyncio.sleep(delay)
        assert last_error is not None
        raise last_error

    @staticmethod
    def _tool_is_allowed(server: MCPServerConfig, tool_name: str) -> bool:
        """Keep provider tools read-only and restrict Nuitee to search or lookup operations."""
        if server.allowed_tools is not None:
            return tool_name in server.allowed_tools
        if server.name != "nuitee":
            return True
        normalized = tool_name.casefold()
        if any(term in normalized for term in NUITEE_BLOCKED_TERMS):
            return False
        return normalized in NUITEE_ALLOWED_EXACT or normalized.startswith(NUITEE_ALLOWED_PREFIXES)

    @staticmethod
    def _qualified_tool_name(server_name: str, tool_name: str) -> str:
        """Namespace discovered tools so providers cannot collide in the agent registry."""
        return f"{server_name}__{tool_name}"

    async def _close_adapters(self) -> None:
        """Reset cached sessions and close each opened remote MCP connection."""
        adapters, self._adapters = self._adapters, {}
        self._tools = []
        self._source_tools = {}
        self._started = False
        for adapter in adapters.values():
            with suppress(Exception):
                await adapter.__aexit__(None, None, None)
        await hotelbeds_activities.close()

    async def get_tools(self) -> list[StructuredTool]:
        try:
            await self.start()
        except Exception as exc:
            logger.warning(
                "Travel MCP tools are unavailable for this request",
                extra={"error_category": type(exc).__name__},
            )
            retry_after = _retry_after_seconds(exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Travel search is temporarily unavailable.",
                headers={"Retry-After": str(max(int(retry_after or 5), 1))},
            ) from exc
        return list(self._tools)

    async def close(self) -> None:
        async with self._lock:
            await self._close_adapters()

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        """Execute a named provider tool for legacy wrappers through the same guard."""
        await self.start()
        source_entry = self._source_tools.get(name)
        if source_entry is None:
            matches = [entry for qualified, entry in self._source_tools.items() if qualified.endswith(f"__{name}")]
            source_entry = matches[0] if len(matches) == 1 else None
        if source_entry is None:
            raise ValueError(f"MCP tool {name!r} is not available")
        server_name, source = source_entry

        input_model = source.get_input_schema()
        validated = input_model.model_validate(arguments).model_dump(exclude_unset=True)

        tool_name = source.name
        if tool_name in SIDE_EFFECT_TOOLS:
            canonical = json.dumps(validated, sort_keys=True, separators=(",", ":"), default=str)
            api_key = os.getenv({"ignav": "IGNAV_API_KEY", "nuitee": "NUITEE_API_KEY", "geoapify": "GEOAPIFY_API_KEY"}.get(server_name, ""))
            if not api_key:
                raise RuntimeError("IGNAV_API_KEY is required for booking deduplication")
            fingerprint = hmac.new(
                api_key.encode(),
                f"{tool_name}:{canonical}".encode(),
                digestmod="sha256",
            ).hexdigest()
            claimed = await get_redis_client().set(
                f"mcp:{server_name}:booking_dedupe:{fingerprint}",
                "attempted",
                ex=settings.booking_dedupe_ttl,
                nx=True,
            )
            if not claimed:
                return SimpleNamespace(content=[json.dumps({
                    "status": "error",
                    "tool": tool_name,
                    "error": (
                        "A matching booking operation was already attempted. "
                        "Check its status with the provider before submitting again."
                    ),
                })])

        guarded = self._guard_tool(
            source,
            retryable=tool_name not in SIDE_EFFECT_TOOLS,
            server_name=server_name,
        )
        content, _artifact = await guarded.coroutine(**validated)
        return SimpleNamespace(content=content)

    def _guard_tool(
        self, tool: Any, server_name: str, *, retryable: bool = True
    ) -> StructuredTool:
        qualified_name = self._qualified_tool_name(server_name, tool.name)
        self._source_tools[qualified_name] = (server_name, tool)

        async def guarded_call(**arguments: Any) -> tuple[Any, Any]:
            async def invoke() -> Any:
                return await tool.coroutine(**arguments)

            result = await mcp_execution.execute(
                tool_name=qualified_name,
                operation=invoke,
                retryable=retryable,
            )
            if isinstance(result, str):
                return result, None

            content, artifact = result
            serialized = json.dumps(content, default=str, ensure_ascii=False)
            if len(serialized) > settings.max_response_chars:
                serialized = serialized[: settings.max_response_chars] + " [truncated]"
                return serialized, None
            return content, artifact

        return StructuredTool(
            name=qualified_name,
            description=tool.description,
            args_schema=tool.args_schema,
            coroutine=guarded_call,
            response_format="content_and_artifact",
            metadata=tool.metadata,
            handle_tool_error=True,
        )


mcp_runtime = MCPRuntime()
