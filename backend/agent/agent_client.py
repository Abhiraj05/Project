import asyncio
import os
import logging
import time
from dotenv import load_dotenv

from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_google_genai.chat_models import GoogleAPIError
from langchain_core.outputs import ChatResult
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun

from services.tool_registry import get_all_tools
from schemas.trip_plan_schema import CustomTripItinerary, TripBudgetAllocation
from core.gemini_request_budget import enforce_request_budget
from tools.daily_activity_search import get_daily_activity_tool
from observability.tracing import (
    langchain_messages,
    observation,
    record_generation_result,
    update_observation,
)
from observability.context import current_generation_metadata

load_dotenv()
logger = logging.getLogger(__name__)

# The MCP servers also expose large documentation and discovery catalogs. Keep
# only the trip-search tools in this agent's prompt to avoid sending those schemas
# to Gemini on every agent turn. Other MCP callers retain the full guarded registry.
TRIP_AGENT_TOOL_ALLOWLIST = frozenset({
    "ignav__search_airports",
    "ignav__search_flights",
    "nuitee__get_data_hotels",
    "nuitee__search_hotel_rates",
    "nuitee__get_public_price",
    "geoapify__geocode_address",
    "geoapify__search_places",
})
TRIP_RESEARCH_PROMPT = """Select only registered read-only search tools that are relevant to the request. The origin and destination in the trip request are human-readable locations. In your first tool-call turn, call ignav__search_airports separately for the exact origin and destination query, and do not call ignav__search_flights in that turn. Inspect both actual result sets; use only returned airport or metro codes that match the respective requested location, and never invent or interchange codes. In a later tool-call turn, call ignav__search_flights only after both lookups returned suitable candidates, using selected codes in the correct origin and destination positions. If either lookup fails or has no suitable candidate, do not call flight search. Mandatory searches also include one hotel metadata search, one Geoapify restaurant search and one daily activity search. Call search_daily_activities once with the complete eligible trip date list; the application performs one Hotelbeds date-range Search with pagination. For activities, use exact dates and interests; do not schedule activities on flight travel dates when flight results establish those dates. Passenger ages are unavailable, so Hotelbeds passenger-specific availability and total prices are not confirmed; preserve any provider starting price as a starting price only. The application resolves only verified Hotelbeds destination codes and, when the selected interest matches, a segment code from the authenticated Contents API catalogue. Use the provider's DEFAULT ordering and preserve multiple candidates; do not request or select only one activity. Do not invent Hotelbeds segment codes, activity details, operational dates, availability, or prices. Do not use a provisional budget allocation as a restrictive flight or hotel search cap. For flights use the exact route, round-trip dates, party count and market=IN; do not add max_stops or max_results unless the discovered provider schema explicitly supports and the user requested them. Keep cabin and other optional filters open unless the user requests a restriction. For Nuitee, interpret the destination and use a valid cityName and ISO alpha-2 countryCode only when supported by the tool. Search multiple hotel metadata candidates. If an actual guest_nationality is present, call search_hotel_rates using discovered hotelIds, the exact stay dates, and the requested adult count; the app currently assumes one shared room. Do not infer nationality. get_public_price is a cached public-source price, not a live room-rate or availability quote. Do not describe metadata or cached public prices as bookable rates. Geoapify restaurant results contain place discovery information, not menu pricing; search for multiple distinct candidates and do not invent prices. Use only fields allowed by bound tool schemas. Never invent provider data. Do not book, make payments or return a final itinerary during the search phase."""
TRIP_BUDGET_PROMPT = """Allocate the customer's total INR budget for the entire travelling group and entire trip. All category and daily amounts must be non-negative INR amounts for the whole travelling group, never per person. Use destination, dates, duration, traveler count, interests and stated preferences to decide category amounts; do not use fixed percentage rules. Allocate amounts for flights, accommodation, food, activities, local transportation and other/contingency. Their sum must not exceed the supplied group budget; preserve this total-budget constraint and leave any unallocated remainder explicit by keeping it in other_inr. Category allocations are the maximum available budgets for their respective categories. Provide exactly one daily_food and daily_activities amount for every inclusive trip date. Allocate daily amounts across the trip dates while considering the corresponding category total; do not allocate each date independently. The sum of daily_food must never exceed food_inr, and the sum of daily_activities must never exceed activities_inr. Daily amounts are breakdowns of their category totals, not additional expense categories. Do not claim these are provider prices; this stage only sets search and spending envelopes."""

class BudgetedChatGoogleGenerativeAI(ChatGoogleGenerativeAI):
    """Check request size and report Gemini usage metadata for LangChain calls."""

    @staticmethod
    def _log_usage(result: ChatResult, call_path: str) -> None:
        for generation in result.generations:
            message = generation.message
            usage = getattr(message, "usage_metadata", None)
            if usage:
                logger.info("Gemini usage: path=%s usage=%s", call_path, usage)

    def _generate(
        self,
        messages,
        stop=None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs,
    ) -> ChatResult:
        enforce_request_budget(
            messages,
            {key: kwargs[key] for key in ("tools", "response_format") if key in kwargs},
            call_path="trip_agent_sync",
        )
        with observation(
            "gemini_generation",
            as_type="generation",
            input={
                "messages": langchain_messages(messages),
                "tool_definitions": kwargs.get("tools"),
                "response_format": kwargs.get("response_format"),
            },
            metadata={**current_generation_metadata(), "retry_count": 0},
            model=self.model,
            model_parameters={"temperature": self.temperature},
        ) as generation:
            try:
                result = super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
            except Exception as exc:
                update_observation(generation, level="ERROR", status_message=type(exc).__name__)
                raise
            if result.generations:
                record_generation_result(generation, result.generations[0].message)
            self._log_usage(result, "trip_agent_sync")
            return result

    async def _agenerate(
        self,
        messages,
        stop=None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs,
    ) -> ChatResult:
        from mcp_integration.execution import request_id_context
        
        enforce_request_budget(
            messages,
            {key: kwargs[key] for key in ("tools", "response_format") if key in kwargs},
            call_path="trip_agent_async",
        )
        
        gemini_start = time.monotonic()
        with observation(
            "gemini_generation",
            as_type="generation",
            input={
                "messages": langchain_messages(messages),
                "tool_definitions": kwargs.get("tools"),
                "response_format": kwargs.get("response_format"),
            },
            metadata={**current_generation_metadata(), "retry_count": 0},
            model=self.model,
            model_parameters={"temperature": self.temperature},
        ) as generation:
            retry_count = 0
            try:
                try:
                    result = await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
                except GoogleAPIError as exc:
                    cause = exc.__cause__
                    provider_code = getattr(cause, "code", None) or getattr(exc, "code", None)
                    provider_status = getattr(cause, "status", None) or getattr(exc, "status", None)
                    provider_status_text = str(provider_status).upper()
                    if provider_code not in (503, "503") and "UNAVAILABLE" not in provider_status_text:
                        raise
                    logger.info("Gemini temporarily unavailable; retrying once")
                    retry_count = 1
                    await asyncio.sleep(1.0)
                    result = await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
            except asyncio.CancelledError:
                gemini_duration = time.monotonic() - gemini_start
                logger.error(
                    "DIAGNOSTIC: Gemini SDK CancelledError | "
                    "request_id=%s retry_count=%d duration=%.2fs",
                    request_id_context.get(),
                    retry_count,
                    gemini_duration,
                )
                update_observation(
                    generation,
                    level="ERROR",
                    status_message="CancelledError",
                    metadata={"retry_count": retry_count},
                )
                raise
            except Exception as exc:
                gemini_duration = time.monotonic() - gemini_start
                logger.error(
                    "DIAGNOSTIC: Gemini SDK exception | "
                    "request_id=%s exception=%s retry_count=%d duration=%.2fs",
                    request_id_context.get(),
                    type(exc).__name__,
                    retry_count,
                    gemini_duration,
                )
                update_observation(
                    generation,
                    level="ERROR",
                    status_message=type(exc).__name__,
                    metadata={
                        "retry_count": retry_count,
                        "provider_code": getattr(exc, "code", None),
                        "provider_status": getattr(exc, "status", None),
                    },
                )
                raise
            if result.generations:
                record_generation_result(generation, result.generations[0].message)
            update_observation(generation, metadata={"retry_count": retry_count})
            self._log_usage(result, "trip_agent_async")
            return result


llm = BudgetedChatGoogleGenerativeAI(
    model=os.getenv("GEMINI_MODEL"),
    google_api_key=os.getenv("GEMINI_API_KEY"),
    temperature=0,
    max_retries=0,
    max_output_tokens=int(os.getenv("GEMINI_MAX_OUTPUT_TOKENS", "12000")),
    request_timeout=float(os.getenv("GEMINI_REQUEST_TIMEOUT", "90")),
)


async def get_trip_search_tools():
    discovered_tools = await get_all_tools()
    tools = [
        tool.model_copy(update={
            "description": {
                "ignav__search_airports": "Search IGNAV's airport directory for a city, metro area, airport name or IATA code. Query the exact requested location and select only a suitable returned code.",
                "ignav__search_flights": "Search one complete round-trip itinerary. Use exact route, dates, adults and market; max_stops and other filters are optional.",
                "nuitee__get_data_hotels": "Search multiple hotel metadata candidates using a supported cityName and ISO-3166-1 alpha-2 countryCode. This returns metadata, not rates.",
                "nuitee__search_hotel_rates": "Search live full-stay Nuitee rates for the discovered hotelIds, exact dates, requested adults, and actual guest_nationality. Assume one shared room. Never infer nationality.",
                "nuitee__get_public_price": "Get a cached USD public price for one hotel ID, dates, and adults; not live availability.",
                "geoapify__geocode_address": "Resolve one destination name to coordinates.",
                "geoapify__search_places": "Find multiple places in a valid geographic area; restaurant discovery does not provide menu prices.",
            }[tool.name]
        })
        for tool in discovered_tools
        if tool.name in TRIP_AGENT_TOOL_ALLOWLIST
    ]
    tools.append(get_daily_activity_tool())
    return tools


async def get_travel_agent():
    """Compatibility helper returning a model bound to the finite search tool set."""
    return llm.bind_tools(await get_trip_search_tools())


def get_structured_budget_model():
    schema = _gemini_compatible_schema(TripBudgetAllocation.model_json_schema())
    return llm.with_structured_output(schema, method="json_schema")


def _gemini_compatible_schema(schema):
    """Remove JSON Schema keywords unsupported by Gemini while retaining Pydantic constraints."""
    if isinstance(schema, dict):
        simplified = {}
        for key, child in schema.items():
            if key in {"$schema", "additionalProperties"}:
                continue
            if key == "const":
                simplified["enum"] = [_gemini_compatible_schema(child)]
                continue
            simplified[key] = _gemini_compatible_schema(child)
        return simplified
    if isinstance(schema, list):
        return [_gemini_compatible_schema(child) for child in schema]
    return schema


def get_structured_trip_model():
    """Use Gemini native structured output after the tool-calling phase is done."""
    schema = CustomTripItinerary.model_json_schema()

    gemini_schema = _gemini_compatible_schema(schema)
    # Gemini expands bounded array counts into serving states. `days` can hold
    # 31 nested TripDay/TripActivity objects, exceeding that limit. Pydantic
    # still enforces max_length=31 when the generated itinerary is validated.
    gemini_schema["properties"]["days"].pop("maxItems", None)
    return llm.with_structured_output(
        gemini_schema,
        method="json_schema",
    )
