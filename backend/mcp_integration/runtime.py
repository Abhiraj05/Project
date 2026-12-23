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
from observability.tracing import observation, update_observation
from observability.sanitization import sanitize
from mcp_integration.execution import (
    _is_transient,
    _retry_after_seconds,
    mcp_execution,
    request_id_context,
)
from mcp_integration.clients import MCPServerConfig, configured_servers, create_mcp_client
from mcp_integration.geoapify_mcp_client import _create_client as _create_geoapify_client
from mcp_integration.hotelbeds_client import hotelbeds_activities
from mcp_integration.ignav_mcp_client import _create_client as _create_ignav_client
from mcp_integration.nuitee_mcp_client import _create_client as _create_nuitee_client
from mcp_integration.nuitee_rates import nuitee_hotel_rates
from mcp_integration.schema_validation import (
    schema_properties,
    validate_country_code,
    validate_tool_arguments,
)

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


def _tool_result_summary(content: Any) -> tuple[int, dict[str, int]]:
    """Summarize output size and array counts without logging provider data."""
    if isinstance(content, tuple) and content:
        content = content[0]
    serialized = json.dumps(content, default=str, ensure_ascii=False)
    roots: list[Any] = [content]
    if isinstance(content, str):
        try:
            roots.append(json.loads(content))
        except (TypeError, ValueError):
            pass
    if isinstance(content, list):
        for block in content:
            text = getattr(block, "text", None)
            if isinstance(block, dict):
                text = block.get("text", text)
            if isinstance(text, str):
                try:
                    roots.append(json.loads(text))
                except (TypeError, ValueError):
                    continue

    item_counts: dict[str, int] = {}

    def visit(value: Any, path: str, depth: int) -> None:
        if depth > 4 or len(item_counts) >= 20:
            return
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = f"{path}.{key}" if path else str(key)
                if isinstance(child, list):
                    item_counts[child_path] = len(child)
                visit(child, child_path, depth + 1)
        elif isinstance(value, list):
            for index, child in enumerate(value[:10]):
                visit(child, f"{path}[{index}]", depth + 1)

    for root in roots:
        visit(root, "", 0)
    return len(serialized), item_counts


_RESULT_COLLECTION_KEYS = frozenset({
    "itineraries", "flights", "hotels", "hotel", "restaurants", "places",
    "activities", "tours", "recommendations", "results", "options", "offers",
    "matches", "data", "features", "rates", "rooms",
})
_PRICE_KEYS = frozenset({
    "price", "totalprice", "total_price", "amount", "fare", "total", "value",
})


def _item_price(item: Any, inherited_currency: str = "") -> tuple[float, str] | None:
    """Find a comparable numeric total price in a provider result item."""
    if isinstance(item, dict):
        currency = inherited_currency
        for key, value in item.items():
            if str(key).casefold() in {"currency", "currencycode", "currency_code"} and isinstance(value, str):
                currency = value.upper()
                break
        for key, value in item.items():
            if str(key).casefold() in _PRICE_KEYS:
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    return float(value), currency
                if isinstance(value, str):
                    try:
                        return float(value.replace(",", "")), currency
                    except ValueError:
                        pass
                found = _item_price(value, currency)
                if found is not None:
                    return found
        for value in item.values():
            found = _item_price(value, currency)
            if found is not None:
                return found
    elif isinstance(item, list):
        for child in item:
            found = _item_price(child, inherited_currency)
            if found is not None:
                return found
    return None


def _best_single_result(items: list[Any]) -> list[Any]:
    if len(items) <= 1:
        return items[:1]
    priced = [_item_price(item) for item in items]
    if all(price is not None for price in priced):
        currencies = {price[1] for price in priced if price is not None}
        if len(currencies) == 1:
            return [items[min(range(len(items)), key=lambda index: priced[index][0])]]
    # Keep the provider's first-ranked item when prices are missing or incomparable.
    return items[:1]


def _best_verified_flight_result(items: list[Any]) -> list[Any]:
    """Prefer a verified IGNAV fare before applying the one-itinerary cap."""
    verified: list[tuple[float, str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        price = item.get("price")
        if not isinstance(price, dict) or str(price.get("status", "")).casefold() != "verified":
            continue
        amount = price.get("amount")
        currency = price.get("currency")
        if (isinstance(amount, bool) or not isinstance(amount, (int, float))
                or amount <= 0 or not isinstance(currency, str) or len(currency) != 3):
            continue
        verified.append((float(amount), currency.upper(), item))
    if not verified:
        return _best_single_result(items)
    currency = verified[0][1]
    comparable = [row for row in verified if row[1] == currency]
    return [min(comparable, key=lambda row: row[0])[2]]


def _cap_result_lists(value: Any, key: str | None = None) -> Any:
    """Keep one result per recommendation collection, preserving nested trip data."""
    if isinstance(value, dict):
        return {field: _cap_result_lists(child, str(field).casefold()) for field, child in value.items()}
    if isinstance(value, list):
        if key is None or key in _RESULT_COLLECTION_KEYS:
            return [_cap_result_lists(child) for child in _best_single_result(value)]
        return [_cap_result_lists(child) for child in value]
    if isinstance(value, str) and len(value) > 180:
        return value[:177] + "..."
    return value


_FLIGHT_FIELDS = (
    "price", "fare", "amount", "currency", "total", "airline", "carrier",
    "duration", "stop", "depart", "arrival", "origin", "destination",
    "airport", "flight", "number", "time", "date", "id", "name", "leg",
    "segment", "itinerary", "status",
)
_ACTIVITY_FIELDS = (
    "id", "code", "name", "title", "description", "price", "currency",
    "amount", "total", "duration", "rating", "date", "time", "start",
    "end", "location", "address", "category", "availability",
)
_HOTEL_FIELDS = (
    "id", "code", "name", "title", "address", "city", "country", "rating",
    "stars", "price", "currency", "amount", "total", "room", "occupancy",
    "checkin", "checkout", "rate", "tax", "availability", "status", "board",
    "offer", "cancellation", "refundable", "adult", "child", "mappedroom",
)
_PLACE_FIELDS = (
    "id", "name", "address", "city", "country", "lat", "lon", "latitude",
    "longitude", "category", "distance", "website", "opening", "phone",
)


def _project_result_fields(
    value: Any, fields: tuple[str, ...], depth: int = 0, max_items: int = 3, *, preserve_hotel_rates: bool = False
) -> Any:
    """Drop provider fields the itinerary cannot use and bound nested payloads."""
    if depth > 8:
        return None
    if isinstance(value, dict):
        projected = {}
        for key, child in value.items():
            normalized = str(key).casefold()
            relevant = any(field in normalized for field in fields)
            wrapper = normalized in {"data", "result", "results", "response", "features"}
            if not relevant and not wrapper and not isinstance(child, (dict, list)):
                continue
            compact = _project_result_fields(child, fields, depth + 1, max_items, preserve_hotel_rates=preserve_hotel_rates)
            if compact not in (None, {}, []):
                projected[key] = compact
        return projected
    if isinstance(value, list):
        # For hotel rate searches, preserve all hotel rates (each hotel keeps its own rate)
        # For other searches, select best single result at top level
        if preserve_hotel_rates:
            source = value[:max_items]
        else:
            source = _best_single_result(value) if depth == 0 else value[:max_items]
        return [item for child in source if (item := _project_result_fields(child, fields, depth + 1, max_items, preserve_hotel_rates=preserve_hotel_rates)) not in (None, {}, [])]
    if isinstance(value, str):
        return value[:160]
    return value if isinstance(value, (int, float, bool)) or value is None else str(value)[:160]


def _compact_activity_result(value: Any, depth: int = 0, key: str | None = None) -> Any:
    """Keep a bounded, diverse set of Hotelbeds services with booking-relevant data."""
    if depth > 9:
        return None
    if isinstance(value, dict):
        compacted = {}
        for field, child in value.items():
            normalized = str(field).casefold()
            if normalized in {"images", "media", "pictures", "photos"}:
                continue
            compact_child = _compact_activity_result(child, depth + 1, normalized)
            if compact_child not in (None, {}, []):
                compacted[field] = compact_child
        return compacted
    if isinstance(value, list):
        if key in {"activities", "tours", "experiences"}:
            selected = []
            seen: set[str] = set()
            for item in value:
                if not isinstance(item, dict):
                    continue
                content = item.get("content") if isinstance(item.get("content"), dict) else {}
                identifier = next((
                    item.get(field) or content.get(field)
                    for field in ("activityCode", "activitycode", "serviceCode", "service_code", "id", "code")
                    if item.get(field) or content.get(field)
                ), None)
                if identifier is not None:
                    identity = str(identifier)
                    if identity in seen:
                        continue
                    seen.add(identity)
                selected.append(_compact_activity_result(item, depth + 1))
                if len(selected) >= 12:
                    break
            return selected
        return [compact for child in value[:20]
                if (compact := _compact_activity_result(child, depth + 1)) not in (None, {}, [])]
    if isinstance(value, str):
        return value[:400]
    return value if isinstance(value, (int, float, bool)) or value is None else None


def _compact_flight_result(value: Any, depth: int = 0, key: str | None = None) -> Any:
    """Retain one selected itinerary and its complete round-trip legs/segments."""
    if depth > 7:
        return None
    # Once inside a selected itinerary's legs, preserve provider segment
    # objects intact: field names vary and dropping unknown fields loses data.
    if key in {"legs", "leg", "segments", "segment"}:
        return value
    if isinstance(value, dict):
        compacted = {}
        for key, child in value.items():
            normalized = str(key).casefold()
            relevant = any(field in normalized for field in _FLIGHT_FIELDS)
            if not relevant and not isinstance(child, (dict, list)):
                continue
            compact_child = _compact_flight_result(child, depth + 1, normalized)
            if compact_child not in (None, {}, []):
                compacted[key] = compact_child
        return compacted
    if isinstance(value, list):
        source = (
            _best_verified_flight_result(value)
            if key is None or key in _RESULT_COLLECTION_KEYS
            else value
        )
        items = [_compact_flight_result(child, depth + 1) for child in source]
        return [item for item in items if item not in (None, {}, [])]
    if isinstance(value, (str, int, float, bool)):
        return value
    return None


def _prepare_tool_content(tool_name: str, content: Any) -> Any:
    """Parse JSON tool text, cap result arrays, and compact flight search payloads."""
    parsed = None
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
        except (TypeError, ValueError):
            return content
    elif isinstance(content, list):
        prepared_blocks = []
        changed = False
        for block in content:
            text = getattr(block, "text", None)
            if isinstance(block, dict):
                text = block.get("text", text)
            if not isinstance(text, str):
                prepared_blocks.append(block)
                continue
            try:
                block_data = json.loads(text)
                if tool_name.endswith("__search_flights"):
                    block_data = _compact_flight_result(block_data)
                elif tool_name.endswith("__search_activities"):
                    block_data = _compact_activity_result(block_data)
                elif tool_name.endswith("__search_experience_tours"):
                    block_data = _project_result_fields(block_data, _ACTIVITY_FIELDS, max_items=20)
                elif tool_name.endswith("__get_data_hotels") or tool_name.endswith("__get_public_price"):
                    block_data = _project_result_fields(block_data, _HOTEL_FIELDS, max_items=20)
                elif tool_name.endswith("__search_hotel_rates"):
                    block_data = _project_result_fields(block_data, _HOTEL_FIELDS, max_items=20, preserve_hotel_rates=True)
                elif tool_name.endswith("__search_places") or tool_name.endswith("__geocode_address"):
                    block_data = _project_result_fields(block_data, _PLACE_FIELDS, max_items=20)
                else:
                    block_data = _cap_result_lists(block_data)
                compact_text = json.dumps(block_data, ensure_ascii=False, separators=(",", ":"))
            except (TypeError, ValueError):
                compact_text = text[:180] + "..." if len(text) > 180 else text
            changed = changed or compact_text != text
            if isinstance(block, dict):
                prepared_blocks.append({**block, "text": compact_text})
            elif hasattr(block, "model_copy"):
                prepared_blocks.append(block.model_copy(update={"text": compact_text}))
            else:
                prepared_blocks.append(compact_text)
        if changed:
            return prepared_blocks[0].get("text") if len(prepared_blocks) == 1 and isinstance(prepared_blocks[0], dict) else prepared_blocks
        return _cap_result_lists(content)
    if parsed is None:
        return _cap_result_lists(content)
    if tool_name.endswith("__search_flights"):
        parsed = _compact_flight_result(parsed)
    elif tool_name.endswith("__search_activities"):
        parsed = _compact_activity_result(parsed)
    elif tool_name.endswith("__search_experience_tours"):
        parsed = _project_result_fields(parsed, _ACTIVITY_FIELDS, max_items=20)
    elif tool_name.endswith("__get_data_hotels") or tool_name.endswith("__get_public_price"):
        parsed = _project_result_fields(parsed, _HOTEL_FIELDS, max_items=20)
    elif tool_name.endswith("__search_hotel_rates"):
        parsed = _project_result_fields(parsed, _HOTEL_FIELDS, max_items=20, preserve_hotel_rates=True)
    elif tool_name.endswith("__search_places") or tool_name.endswith("__geocode_address"):
        parsed = _project_result_fields(parsed, _PLACE_FIELDS, max_items=20)
    else:
        parsed = _cap_result_lists(parsed)
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))


def _mcp_attribute(value: Any, *names: str) -> Any:
    """Read SDK-specific MCP response attributes without assuming a SDK model."""
    for name in names:
        if isinstance(value, dict) and name in value:
            return value[name]
        if hasattr(value, name):
            try:
                return getattr(value, name)
            except (AttributeError, TypeError):
                continue
    return None


def _parse_mcp_text(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def normalize_mcp_result(result: Any) -> tuple[Any, Any]:
    """Normalize tuple, CallToolResult, structured-content and text-block responses."""
    artifact = None
    payload = result
    if isinstance(result, tuple):
        if not result:
            return None, None
        payload = result[0]
        if len(result) > 1:
            artifact = result[1]

    structured = _mcp_attribute(payload, "structuredContent", "structured_content")
    is_error = _mcp_attribute(payload, "isError", "is_error")
    content = _mcp_attribute(payload, "content")
    if structured is not None:
        payload = structured
    elif content is not None:
        payload = content

    if isinstance(payload, list):
        blocks: list[Any] = []
        for block in payload:
            if isinstance(block, dict):
                text = block.get("text")
                if text is None:
                    blocks.append(block)
                    continue
            else:
                text = getattr(block, "text", None)
                if text is None:
                    blocks.append(block)
                    continue
            blocks.append(_parse_mcp_text(text) if isinstance(text, str) else text)
        payload = blocks[0] if len(blocks) == 1 else blocks
    elif isinstance(payload, str):
        payload = _parse_mcp_text(payload)

    if is_error:
        if isinstance(payload, dict):
            payload = {**payload, "status": "error"}
        else:
            payload = {"status": "error", "result": payload}
    return payload, artifact


def _enforce_trip_search_limits(
    tool_name: str, arguments: dict[str, Any], supported_fields: set[str] | None = None,
) -> dict[str, Any]:
    """Apply app defaults only to arguments exposed by the discovered schema."""
    bounded = dict(arguments)
    supports = lambda name: supported_fields is None or name in supported_fields
    if tool_name == "ignav__search_flights":
        bounded.pop("max_results", None)
        if supports("market"):
            bounded["market"] = "IN"
    elif tool_name in {
        "nuitee__get_data_hotels",
        "geoapify__search_places",
    }:
        if supports("limit"):
            bounded["limit"] = 20
        if tool_name == "geoapify__search_places" and supports("lang"):
            bounded["lang"] = "en"
    elif tool_name == "nuitee__search_experience_tours":
        if supports("pagination[limit]"):
            bounded["pagination[limit]"] = 20
    return bounded


def _schema_required_fields(schema: Any) -> list[str]:
    """Return required argument names without logging the full provider schema."""
    try:
        definition = schema.model_json_schema() if hasattr(schema, "model_json_schema") else schema
    except Exception:
        return []
    required = definition.get("required", []) if isinstance(definition, dict) else []
    return sorted(str(name) for name in required) if isinstance(required, list) else []


def _safe_error_message(value: Any) -> str:
    """Use the shared sanitizer for provider exception text written to logs."""
    return str(sanitize(str(value)))[:500]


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

            try:
                rates_tool = nuitee_hotel_rates.get_tool()
                if rates_tool is not None:
                    await nuitee_hotel_rates.start()
                    self._tools.append(self._guard_tool(rates_tool, "nuitee"))
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Nuitee hotel rates initialization failed; metadata tools remain available",
                    extra={"provider": "nuitee", "error_category": type(exc).__name__},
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
        await nuitee_hotel_rates.close()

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

        input_schema = source.get_input_schema()
        logger.info(
            "MCP input schema discovered",
            extra={
                "request_id": request_id_context.get(),
                "mcp_server": server_name,
                "mcp_tool": name,
                "schema_type": type(input_schema).__name__,
                "schema_module": type(input_schema).__module__,
            },
        )
        if name.endswith("__get_data_hotels") and "countryCode" in arguments:
            validate_country_code(arguments["countryCode"])
        validated = validate_tool_arguments(input_schema, arguments)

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
            input_schema = getattr(tool, "get_input_schema", None)
            input_schema = input_schema() if callable(input_schema) else getattr(tool, "args_schema", None)
            arguments = _enforce_trip_search_limits(
                qualified_name,
                arguments,
                schema_properties(input_schema),
            )
            is_ignav_flight = qualified_name.endswith("__search_flights")
            execution_phase = "schema_validation"
            if is_ignav_flight:
                logger.info(
                    "IGNAV flight tool schema and effective arguments",
                    extra={
                        "request_id": request_id_context.get(),
                        "mcp_server": server_name,
                        "mcp_tool": qualified_name,
                        "execution_phase": execution_phase,
                        "schema_properties": sorted(schema_properties(input_schema)),
                        "schema_required_fields": _schema_required_fields(input_schema),
                        "effective_arguments": sanitize(arguments),
                    },
                )

            async def invoke() -> Any:
                return await tool.coroutine(**arguments)

            with observation(
                f"mcp_{qualified_name}",
                as_type="tool",
                input={"tool": qualified_name, "arguments": arguments},
                metadata={"server": server_name, "tool": qualified_name},
            ) as tool_observation:
                try:
                    def record_retry(retry_count: int, error_category: str) -> None:
                        update_observation(tool_observation, metadata={
                            "server": server_name,
                            "tool": qualified_name,
                            "retry_count": retry_count,
                            "retry_reason": error_category,
                        })

                    execution_phase = "mcp_invocation"
                    if is_ignav_flight:
                        logger.info(
                            "IGNAV flight MCP invocation started",
                            extra={
                                "request_id": request_id_context.get(),
                                "mcp_server": server_name,
                                "mcp_tool": qualified_name,
                                "execution_phase": execution_phase,
                            },
                        )
                    result = await mcp_execution.execute(
                        tool_name=qualified_name,
                        operation=invoke,
                        retryable=retryable,
                        on_retry=record_retry,
                    )
                    execution_phase = "response_normalization"
                    normalized_content, normalized_artifact = normalize_mcp_result(result)
                    traced_content = normalized_content
                    logger.info(
                        "MCP result response shape",
                        extra={
                            "request_id": request_id_context.get(),
                            "mcp_server": server_name,
                            "mcp_tool": qualified_name,
                            "actual_result_type": type(result).__name__,
                            "response_content_type": type(normalized_content).__name__,
                            "execution_phase": execution_phase,
                            "parsing_outcome": "normalized",
                            "mcp_is_error": bool(_mcp_attribute(result, "isError", "is_error")),
                        },
                    )
                    execution_phase = "error_classification"
                    result_status: dict[str, Any] = {"status": "success"}
                    try:
                        parsed_status = json.loads(traced_content) if isinstance(traced_content, str) else traced_content
                        if isinstance(parsed_status, dict) and parsed_status.get("status") == "error":
                            result_status = {
                                "status": "error",
                                "error_category": parsed_status.get("error_category", "provider_error"),
                                "retry_count": parsed_status.get("retry_count", 0),
                                "original_exception_type": parsed_status.get("original_exception_type"),
                                "original_exception_message": parsed_status.get("original_exception_message"),
                                "http_status": parsed_status.get("http_status"),
                                "provider_error_code": parsed_status.get("provider_error_code"),
                                "provider_error_message": parsed_status.get("provider_error_message"),
                            }
                    except (TypeError, ValueError):
                        result_status = {"status": "malformed_or_plain_text"}
                    if is_ignav_flight:
                        logger.info(
                            "IGNAV flight tool result classified",
                            extra={
                                "request_id": request_id_context.get(),
                                "mcp_server": server_name,
                                "mcp_tool": qualified_name,
                                "execution_phase": execution_phase,
                                "status": result_status.get("status"),
                                "error_category": result_status.get("error_category"),
                                "original_exception_type": result_status.get("original_exception_type"),
                                "original_exception_message": (
                                    _safe_error_message(result_status.get("original_exception_message"))
                                    if result_status.get("original_exception_message") else None
                                ),
                            },
                        )
                    result_chars, result_list_counts = _tool_result_summary(traced_content)
                    update_observation(
                        tool_observation,
                        output=traced_content,
                        metadata={
                            "server": server_name,
                            "tool": qualified_name,
                            "result_chars": result_chars,
                            "result_list_counts": result_list_counts,
                            **result_status,
                        },
                        level="ERROR" if result_status["status"] == "error" else "DEFAULT",
                    )
                except Exception as exc:
                    update_observation(
                        tool_observation,
                        level="ERROR",
                        status_message=type(exc).__name__,
                    )
                    if is_ignav_flight:
                        logger.error(
                            "IGNAV flight tool phase failed",
                            extra={
                                "request_id": request_id_context.get(),
                                "mcp_server": server_name,
                                "mcp_tool": qualified_name,
                                "execution_phase": execution_phase,
                                "original_exception_type": type(exc).__name__,
                                "original_exception_message": _safe_error_message(exc),
                            },
                        )
                    else:
                        logger.exception(
                            "MCP guard invocation failed",
                            extra={"mcp_server": server_name, "mcp_tool": qualified_name},
                        )
                    raise
            content, artifact = normalized_content, normalized_artifact
            content = _prepare_tool_content(qualified_name, content)
            output_chars, item_counts = _tool_result_summary(content)
            logger.warning(
                "MCP tool result summary: tool=%s forwarded_chars=%d forwarded_list_counts=%s",
                qualified_name,
                output_chars,
                item_counts,
            )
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
