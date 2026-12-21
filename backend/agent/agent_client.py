import asyncio
import os
import logging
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
    "ignav__search_flights",
    "nuitee__get_data_hotels",
    "nuitee__get_public_price",
    "geoapify__geocode_address",
    "geoapify__search_places",
})
TRIP_RESEARCH_PROMPT = """Select only registered read-only search tools that are relevant to the request. Mandatory: call one complete round-trip flight search, one hotel search, one Geoapify restaurant search, and one daily activity search covering every supplied trip date. Also search tourism places only if the itinerary contract asks for them. Use at most one call per mandatory search category (Geoapify places may be called once per distinct category). The daily activity tool performs one date-filtered provider request for each supplied trip date. Use exact customer dates, route, destination, occupancy and supplied group INR allocations. For flights use max_results=1, market=IN, and the flight allocation as max_price only when route IATA codes and provider schema allow it. For hotels, search metadata once with limit=1 and request public price only when a real hotelId is returned; that quote is cached USD and not confirmed availability. Geoapify place results do not provide meal prices. Use only fields allowed by the bound tool schema. Never invent provider data. Do not book, make payments, return a final itinerary, or call a search tool more than once (Geoapify places may be called once per distinct category)."""
TRIP_BUDGET_PROMPT = """Allocate the customer's total INR budget for the entire group and entire trip. Use destination, dates, duration, traveler count, interests and stated preferences to decide category amounts; do not use fixed percentage rules. Allocate non-negative INR amounts for flights, accommodation, food, activities, local transportation and other/contingency. Their sum must not exceed the supplied group budget; leave any unallocated remainder explicit by keeping it in other_inr. Provide exactly one daily_food and daily_activities amount for every inclusive trip date. Each daily series must sum to no more than its category amount. Do not claim these are provider prices; this stage only sets search and spending envelopes."""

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
        enforce_request_budget(
            messages,
            {key: kwargs[key] for key in ("tools", "response_format") if key in kwargs},
            call_path="trip_agent_async",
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
            except Exception as exc:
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
    request_timeout=float(os.getenv("GEMINI_REQUEST_TIMEOUT", "90")),
)


async def get_trip_search_tools():
    discovered_tools = await get_all_tools()
    tools = [
        tool.model_copy(update={
            "description": {
                "ignav__search_flights": "Search one round-trip fare; supports max_price and max_results.",
                "nuitee__get_data_hotels": "Search one hotel metadata result by city; does not verify date availability or room price.",
                "nuitee__get_public_price": "Get a cached USD public price for one hotel ID, dates, and adults; not live availability.",
                "geoapify__geocode_address": "Resolve one destination name to coordinates.",
                "geoapify__search_places": "Find one place near coordinates; supported categories include catering.restaurant and tourism.",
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
    return llm.with_structured_output(
        gemini_schema,
        method="json_schema",
    )
