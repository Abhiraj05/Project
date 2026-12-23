import json
import asyncio
import logging
import time
import traceback
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Any
from fastapi import HTTPException, status
from langchain.agents.structured_output import StructuredOutputError
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_google_genai.chat_models import (
    GoogleAPIError,
    GoogleAuthenticationError,
    GoogleContextOverflowError,
    GoogleInvalidRequestError,
    GooglePermissionDeniedError,
    GoogleRateLimitError,
)
from pydantic import ValidationError
from schemas.provider_results import NormalizedProviderResult
from prompt.preference_recommendation import PREFERENCE_RECOMMENDATION
from core.llm_config import client
from schemas.preference_recommendation_schema import PreferenceRecommendationSchema
from schemas.trip_plan_schema import CustomTripItinerary
from agent.agent_client import (
    TRIP_BUDGET_PROMPT,
    TRIP_RESEARCH_PROMPT,
    get_structured_budget_model,
    get_structured_trip_model,
    get_trip_search_tools,
    llm,
)
from prompt.custom_trip import CUSTOM_TRIP_PROMPT
from mcp_integration.config import settings
from core.gemini_request_budget import GeminiInputBudgetExceeded, enforce_request_budget
from services.trip_budget import (
    BudgetAllocationError,
    select_daily_activity_results,
    validate_budget_allocation,
)
from services.provider_results import normalize_provider_result, collect_provider_ids
from services.required_searches import required_search_outcomes, required_search_failure_status
from observability.tracing import observation, update_observation
from observability.context import generation_stage
from observability.prompts import resolve_prompt
from mcp_integration.schema_validation import (
    validate_country_code,
    validate_tool_arguments,
)

logger = logging.getLogger(__name__)


@dataclass
class AirportResolutionState:
    """Airport candidates scoped to one in-flight custom-trip request."""

    requested_origin: str
    requested_destination: str
    origin_country_code: str | None = None
    destination_country_code: str | None = None
    origin_lookup_query: str | None = None
    destination_lookup_query: str | None = None
    origin_candidates: list[dict[str, Any]] = field(default_factory=list)
    destination_candidates: list[dict[str, Any]] = field(default_factory=list)
    origin_lookup_success: bool = False
    destination_lookup_success: bool = False
    validated_origin_code: str | None = None
    validated_destination_code: str | None = None


_airport_resolution_context: ContextVar[AirportResolutionState | None] = ContextVar(
    "trip_airport_resolution", default=None
)


def _normalized_location(value: Any) -> str:
    return " ".join(str(value).split()).casefold()


def _airport_candidates(value: Any) -> list[dict[str, Any]]:
    """Read only the declared IGNAV airport result shape; retain actual rows."""
    rows = value.get("result") if isinstance(value, dict) else value
    if not isinstance(rows, list):
        return []
    candidates = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if not all(isinstance(row.get(field), str) and row[field].strip()
                   for field in ("code", "name", "city", "country")):
            continue
        candidates.append(dict(row))
    return candidates


def _record_airport_lookup(
    state: AirportResolutionState, query: Any, result: dict[str, Any]
) -> None:
    """Associate actual airport results only with an exact trip-location query."""
    normalized_query = _normalized_location(query)
    origin_match = normalized_query == _normalized_location(state.requested_origin)
    destination_match = normalized_query == _normalized_location(state.requested_destination)
    if origin_match == destination_match:
        return
    candidates = _airport_candidates(result.get("result"))
    succeeded = result.get("status") == "success" and bool(candidates)
    if origin_match:
        state.origin_lookup_query = str(query)
        state.origin_candidates = candidates if succeeded else []
        state.origin_lookup_success = succeeded
    else:
        state.destination_lookup_query = str(query)
        state.destination_candidates = candidates if succeeded else []
        state.destination_lookup_success = succeeded


def _airport_code(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    code = value.strip().upper()
    return code if len(code) == 3 and code.isalpha() else None


def _candidate_codes_for_location(
    candidates: list[dict[str, Any]], requested_country_code: str | None
) -> set[str]:
    if not isinstance(requested_country_code, str):
        return set()
    try:
        country_code = validate_country_code(requested_country_code.strip().upper())
    except ValueError:
        return set()
    return {
        code
        for candidate in candidates
        if (code := _airport_code(candidate.get("code"))) is not None
        if isinstance(candidate.get("country"), str)
        if candidate["country"].strip().upper() == country_code
    }


def _geoapify_country_code(result: dict[str, Any]) -> str | None:
    """Return one unambiguous ISO country code from a successful Geoapify result."""
    if result.get("status") != "success":
        return None
    data = result.get("result")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (TypeError, ValueError):
            return None
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                normalized = "".join(char for char in str(key).casefold() if char.isalnum())
                if normalized == "countrycode" and isinstance(value, str):
                    try:
                        found.add(validate_country_code(value.strip().upper()))
                    except ValueError:
                        pass
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)
    return next(iter(found)) if len(found) == 1 else None


def _validate_flight_airport_selection(
    arguments: dict[str, Any], state: AirportResolutionState | None
) -> tuple[bool, str | None, str | None, str | None]:
    """Require both successful, location-matched lookups before flight execution."""
    if state is None:
        return False, "Airport resolution state is unavailable for this trip", None, None
    if not state.origin_lookup_success or not state.destination_lookup_success:
        return False, "Both origin and destination airport searches must succeed first", None, None

    origin_codes = _candidate_codes_for_location(
        state.origin_candidates, state.origin_country_code
    )
    destination_codes = _candidate_codes_for_location(
        state.destination_candidates, state.destination_country_code
    )
    if not origin_codes or not destination_codes:
        if not state.origin_country_code or not state.destination_country_code:
            return False, "Could not resolve a reliable country code for both requested locations", None, None
        return False, "Airport searches returned no valid candidates in the resolved countries", None, None

    raw_legs = arguments.get("legs")
    if isinstance(raw_legs, list) and raw_legs:
        routes = [
            (_airport_code(leg.get("origin")), _airport_code(leg.get("destination")))
            for leg in raw_legs if isinstance(leg, dict)
        ]
    else:
        routes = [(
            _airport_code(arguments.get("origin")),
            _airport_code(arguments.get("destination")),
        )]
    if not routes or any(origin is None or destination is None for origin, destination in routes):
        return False, "Flight search requires resolved airport codes for every route", None, None

    selected_origin, selected_destination = routes[0]
    if selected_origin not in origin_codes or selected_destination not in destination_codes:
        return False, "Flight route codes do not match the origin and destination airport results", None, None
    allowed_routes = {(selected_origin, selected_destination), (selected_destination, selected_origin)}
    if any(route not in allowed_routes for route in routes):
        return False, "A flight leg uses an airport outside the validated trip route", None, None
    return True, None, selected_origin, selected_destination


def _safe_rejected_value(value: Any) -> Any:
    """Keep validation logs useful while bounding generated/user-provided content."""
    if isinstance(value, date):
        return value.isoformat()
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:120]
    if isinstance(value, dict):
        return {"type": "object", "keys": [str(key)[:60] for key in list(value)[:20]]}
    if isinstance(value, (list, tuple)):
        return {"type": "array", "length": len(value)}
    return {"type": type(value).__name__}


def _itinerary_validation_details(exc: ValidationError) -> list[dict[str, Any]]:
    """Summarize Pydantic issues without logging a full itinerary or provider data."""
    details = []
    for error in exc.errors(include_input=True):
        location = tuple(error.get("loc", ()))
        rejected = error.get("input")
        if not location and isinstance(rejected, dict):
            days = rejected.get("days")
            preview = []
            if isinstance(days, list):
                for index, day in enumerate(days[:8]):
                    if isinstance(day, dict):
                        activities = day.get("activities")
                        preview.append({
                            "index": index,
                            "day_number": day.get("day_number"),
                            "date": _safe_rejected_value(day.get("date")),
                            "activity_count": len(activities) if isinstance(activities, list) else None,
                        })
                    else:
                        preview.append({"index": index, "value": _safe_rejected_value(day)})
            rejected_summary = {
                "departure_date": _safe_rejected_value(rejected.get("departure_date")),
                "return_date": _safe_rejected_value(rejected.get("return_date")),
                "days_count": len(days) if isinstance(days, list) else None,
                "days_preview": preview,
            }
        else:
            rejected_summary = _safe_rejected_value(rejected)
        details.append({
            "location": ".".join(str(part) for part in location) or "<model>",
            "source": "model_validator" if not location else "field_or_nested_validation",
            "error_type": error.get("type", "unknown"),
            "message": str(error.get("msg", "Validation failed"))[:300],
            "rejected_value": rejected_summary,
        })
    return details[:20]


def _flight_travel_dates(
    provider_results: list[dict[str, Any]], departure: date, return_date: date,
    destination: str,
) -> set[date]:
    """Resolve travel dates from IGNAV local timestamps, falling back to request endpoints."""
    travel_dates = {departure, return_date}

    def lookup(node: dict[str, Any], *names: str) -> Any:
        wanted = {"".join(char for char in name.casefold() if char.isalnum()) for name in names}
        return next((value for key, value in node.items()
                     if "".join(char for char in str(key).casefold() if char.isalnum()) in wanted), None)

    def local_date(segment: dict[str, Any], event: str) -> date | None:
        value = lookup(segment, f"{event}_time_local", f"{event}TimeLocal", f"{event}LocalTime")
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
            except ValueError:
                return None
        value = (lookup(segment, f"{event}_time_utc", f"{event}TimeUtc", f"{event}TimeUTC")
                 or lookup(segment, f"{event}_time", f"{event}Time"))
        zone = lookup(segment, f"{event}_timezone", f"{event}Timezone", f"{event}TimeZone")
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if zone:
                parsed = parsed.astimezone(ZoneInfo(str(zone)))
            return parsed.date()
        except (ValueError, KeyError):
            return None

    def itineraries(node: Any):
        if isinstance(node, dict):
            rows = node.get("itineraries")
            if isinstance(rows, list):
                yield from (row for row in rows if isinstance(row, dict))
            else:
                for child in node.values():
                    yield from itineraries(child)
        elif isinstance(node, list):
            for child in node:
                yield from itineraries(child)

    for row in provider_results:
        if not str(row.get("tool", "")).endswith("__search_flights"):
            continue
        data = row.get("data", row.get("result"))
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (TypeError, ValueError):
                continue
        for itinerary in itineraries(data):
            outbound = itinerary.get("outbound")
            inbound = itinerary.get("inbound")
            legs = itinerary.get("legs")
            if isinstance(legs, list):
                outbound = outbound or (legs[0] if legs else None)
                inbound = inbound or (legs[-1] if len(legs) > 1 else None)
            out_segments = outbound.get("segments", []) if isinstance(outbound, dict) else []
            in_segments = inbound.get("segments", []) if isinstance(inbound, dict) else []
            if isinstance(out_segments, list) and out_segments and isinstance(out_segments[-1], dict):
                final_segment = out_segments[-1]
                resolved = local_date(final_segment, "arrival")
                if resolved:
                    travel_dates.add(resolved)
            if isinstance(in_segments, list) and in_segments and isinstance(in_segments[0], dict):
                first_segment = in_segments[0]
                resolved = local_date(first_segment, "departure")
                if resolved:
                    travel_dates.add(resolved)
    return travel_dates


def _usable_flight_itinerary(node: Any) -> dict[str, Any] | None:
    """Find a complete, identified round trip with an explicitly verified fare."""
    if isinstance(node, dict):
        identifier = next((value for key, value in node.items()
                           if str(key).casefold() in {"id", "ignav_id", "flight_id"}
                           and value not in (None, "")), None)
        legs = next((value for key, value in node.items()
                     if str(key).casefold() in {"legs", "itinerary_legs"}), None)
        if not isinstance(legs, list):
            outbound, inbound = node.get("outbound"), node.get("inbound")
            legs = [outbound, inbound] if isinstance(outbound, dict) and isinstance(inbound, dict) else None
        price = node.get("price")
        verified_price = (
            isinstance(price, dict)
            and str(price.get("status", "")).casefold() == "verified"
            and isinstance(price.get("currency"), str)
            and len(price["currency"]) == 3
            and isinstance(price.get("amount"), (int, float))
            and not isinstance(price.get("amount"), bool)
            and price["amount"] > 0
        )
        complete_legs = isinstance(legs, list) and len(legs) >= 2 and all(
            isinstance(leg, dict) and isinstance(next((value for key, value in leg.items()
                if "segment" in str(key).casefold()), None), list)
            and bool(next((value for key, value in leg.items()
                if "segment" in str(key).casefold()), []))
            for leg in legs[:2]
        )
        if identifier and complete_legs and verified_price:
            return node
        for child in node.values():
            found = _usable_flight_itinerary(child)
            if found is not None:
                return found
    elif isinstance(node, list):
        for child in node:
            found = _usable_flight_itinerary(child)
            if found is not None:
                return found
    return None


def _flight_stay_dates(results: list[dict[str, Any]]) -> tuple[date | None, date | None]:
    """Return destination-local arrival and departure dates from a usable flight."""
    for row in results:
        if not str(row.get("tool", "")).endswith("__search_flights") or row.get("status") != "success":
            continue
        data = row.get("data", row.get("result"))
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (TypeError, ValueError):
                continue
        option = _usable_flight_itinerary(data)
        if not option:
            continue
        legs = option.get("legs")
        if not isinstance(legs, list):
            legs = [option.get("outbound"), option.get("inbound")]
        if len(legs) < 2:
            continue
        def date_for(segment: Any, event: str) -> date | None:
            if not isinstance(segment, dict):
                return None
            def get(*keys: str) -> Any:
                normalized = {"".join(c for c in str(k).casefold() if c.isalnum()): v for k, v in segment.items()}
                return next((normalized.get("".join(c for c in key.casefold() if c.isalnum())) for key in keys
                             if normalized.get("".join(c for c in key.casefold() if c.isalnum())) is not None), None)
            local = get(f"{event}_time_local", f"{event}TimeLocal", f"{event}LocalTime")
            value = local or get(f"{event}_time_utc", f"{event}TimeUtc", f"{event}TimeUTC", f"{event}Time", f"{event}_time")
            zone = get(f"{event}_timezone", f"{event}Timezone", f"{event}TimeZone")
            if not isinstance(value, str):
                return None
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if not local and zone:
                    parsed = parsed.astimezone(ZoneInfo(str(zone)))
                return parsed.date()
            except (ValueError, KeyError):
                return None
        outbound = legs[0]
        inbound = legs[-1]
        out_segments = next((v for k, v in outbound.items() if "segment" in str(k).casefold()), []) if isinstance(outbound, dict) else []
        in_segments = next((v for k, v in inbound.items() if "segment" in str(k).casefold()), []) if isinstance(inbound, dict) else []
        if isinstance(out_segments, list) and out_segments and isinstance(in_segments, list) and in_segments:
            return date_for(out_segments[-1], "arrival"), date_for(in_segments[0], "departure")
    return None, None


def _provider_hotel_ids(results: list[dict[str, Any]]) -> list[str]:
    ids: list[str] = []
    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if str(key).casefold().replace("_", "") in {"hotelid", "hotelids"}:
                    values = value if isinstance(value, list) else [value]
                    ids.extend(str(item) for item in values if item not in (None, ""))
                else:
                    walk(value)
        elif isinstance(node, list):
            for child in node:
                walk(child)
    for row in results:
        if str(row.get("tool", "")).endswith("__get_data_hotels") and row.get("status") == "success":
            walk(row.get("result"))
    return list(dict.fromkeys(ids))[:20]


def _reconcile_itinerary_costs(
    value: Any, provider_results: list[dict[str, Any]], allocation: Any,
) -> Any:
    """Replace model arithmetic with provider totals and explicit estimate bases."""
    if hasattr(value, "model_dump"):
        value = value.model_dump()
    if not isinstance(value, dict):
        return value
    normalized = dict(value)
    breakdown = dict(normalized.get("cost_breakdown") or {})
    provenance: dict[str, str] = {}
    limitations = list(normalized.get("data_limitations") or [])
    flight = next((row for row in provider_results
                   if str(row.get("tool", "")).endswith("__search_flights")
                   and row.get("status") == "success"), None)
    flight_data = flight.get("data", flight.get("result")) if flight else None
    if isinstance(flight_data, str):
        try:
            flight_data = json.loads(flight_data)
        except (TypeError, ValueError):
            flight_data = None
    flight_option = _usable_flight_itinerary(flight_data)
    flight_price = flight_option.get("price") if flight_option else None
    if isinstance(flight_price, dict) and str(flight_price.get("currency", "")).upper() == "INR":
        breakdown["flights"] = float(flight_price["amount"])
        provenance["flights"] = "verified"
    else:
        breakdown["flights"] = 0
        provenance["flights"] = "unavailable"
        limitations.append("A verified INR flight total was unavailable.")

    # Hotel metadata and cached public prices are not live stay quotes.
    hotel_total = None
    selected_hotel_id = None
    recommendations = normalized.get("accommodation_recommendations", [])
    if recommendations and isinstance(recommendations[0], dict):
        selected_hotel_id = recommendations[0].get("provider_id")
    # Provider IDs can differ in case/whitespace between the metadata search
    # that produced the recommendation and the rate search response, so all
    # hotel-ID comparisons use one normalized key.
    selected_hotel_key = (
        str(selected_hotel_id).strip().casefold()
        if selected_hotel_id not in (None, "") else None
    )
    
    rate_search_found = False
    for row in provider_results:
        if not str(row.get("tool", "")).endswith("__search_hotel_rates") or row.get("status") != "success":
            continue
        rate_search_found = True
        data = row.get("data", row.get("result"))
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (TypeError, ValueError):
                data = None
        def find_rate(node: Any, matched_hotel: bool = False) -> None:
            nonlocal hotel_total
            if hotel_total is not None:
                return
            if isinstance(node, dict):
                hotel_id = node.get("hotelId") or node.get("hotel_id")
                hotel_key = (
                    str(hotel_id).strip().casefold()
                    if hotel_id not in (None, "") else None
                )
                if hotel_key is not None and (
                    not selected_hotel_key or hotel_key != selected_hotel_key
                ):
                    return
                matched_hotel = matched_hotel or (
                    hotel_key is not None and selected_hotel_key is not None
                    and hotel_key == selected_hotel_key
                )
                retail = (
                    node.get("retailRate") or node.get("retail_rate")
                    or node.get("offerRetailRate")
                )
                total = retail.get("total") if isinstance(retail, dict) else None
                totals = total if isinstance(total, list) else [total]
                for item in totals if matched_hotel else []:
                    if not isinstance(item, dict) or str(item.get("currency", "")).upper() != "INR":
                        continue
                    # The rate tool returns the complete-stay total; assign it
                    # as-is. Never scale by nights or travellers.
                    raw_amount = item.get("amount")
                    if raw_amount is None:
                        raw_amount = item.get("total")
                    try:
                        amount = float(raw_amount)
                    except (TypeError, ValueError):
                        continue
                    if amount > 0:
                        hotel_total = amount
                        return
                for child in node.values():
                    find_rate(child, matched_hotel)
            elif isinstance(node, list):
                for child in node:
                    find_rate(child, matched_hotel)
        find_rate(data)
    
    if hotel_total is None:
        breakdown["accommodation"] = 0
        provenance["accommodation"] = "unavailable"
        if rate_search_found and selected_hotel_id:
            # Rate search was performed but didn't match the selected hotel
            limitations.append(f"Hotel rate search was performed but no INR rate was found for the selected accommodation.")
        elif not rate_search_found:
            limitations.append("No usable live INR hotel stay quote was returned.")
        else:
            limitations.append("No usable live INR hotel stay quote was returned.")
    else:
        breakdown["accommodation"] = hotel_total
        provenance["accommodation"] = "verified"

    activity_total = 0.0
    activity_found = False
    activity_unpriced = False
    for day in normalized.get("days", []):
        if not isinstance(day, dict):
            continue
        for activity in day.get("activities", []) or []:
            if not isinstance(activity, dict) or not activity.get("provider_id"):
                continue
            activity_found = True
            matching = []
            for row in provider_results:
                if row.get("tool") != "search_daily_activities":
                    continue
                data = row.get("data", row.get("result"))
                if isinstance(data, str):
                    try:
                        data = json.loads(data)
                    except (TypeError, ValueError):
                        continue
                for daily in data.get("daily_activity_results", []) if isinstance(data, dict) else []:
                    if daily.get("date") != str(day.get("date")):
                        continue
                    nested = daily.get("result", {})
                    for candidate in nested.get("activities", []) if isinstance(nested, dict) else []:
                        if str(candidate.get("id")) == str(activity["provider_id"]):
                            matching.append(candidate)
            priced = [candidate for candidate in matching
                      if candidate.get("price") is not None and str(candidate.get("currency", "")).upper() == "INR"]
            if priced:
                amount = float(priced[0]["price"])
                activity["estimated_cost"] = amount
                activity["price_status"] = "verified"
                activity["source_amount"] = amount
                activity["source_currency"] = "INR"
                activity["amount_unit_type"] = priced[0].get("amount_unit_type")
                activity_total += amount
            else:
                activity["estimated_cost"] = 0
                activity["price_status"] = "unavailable"
                activity_unpriced = True
    breakdown["activities"] = round(activity_total, 2)
    provenance["activities"] = "unavailable" if (not activity_found or activity_unpriced) else "verified"
    if activity_unpriced:
        limitations.append("One or more selected activities had no usable INR total.")
    elif not activity_found:
        limitations.append("No specific activity provider results were available.")

    # The existing whole-group allocation is an application estimate for these
    # categories; it is never represented as a provider quote.
    breakdown["food"] = float(allocation.food_inr)
    breakdown["transportation"] = float(allocation.transportation_inr)
    provenance["food"] = "estimated"
    provenance["transportation"] = "estimated"
    limitations.append("Geoapify restaurant discovery did not provide meal prices; food uses the application estimate.")
    limitations.append("Transportation has no provider quote; the application allocation is an estimate.")
    normalized["cost_breakdown"] = breakdown
    normalized["cost_provenance"] = provenance
    normalized["data_limitations"] = list(dict.fromkeys(str(item) for item in limitations))[:8]
    normalized["budget_status"] = "incomplete" if any(
        status == "unavailable" for status in provenance.values()
    ) else normalized.get("budget_status", "incomplete")
    return normalized


def _normalize_itinerary_cardinality(
    value: Any, trip_plan_data: dict[str, Any] | None = None,
    provider_results: list[dict[str, Any]] | None = None,
    no_activity_dates: set[date] | None = None,
) -> Any:
    """Canonicalize request-owned trip fields before strict Pydantic validation."""
    if hasattr(value, "model_dump"):
        value = value.model_dump()
    if not isinstance(value, dict):
        return value

    normalized = dict(value)
    if trip_plan_data is not None:
        for field in (
            "origin", "destination", "departure_date", "return_date",
            "travelers", "total_budget",
        ):
            if field in trip_plan_data:
                normalized[field] = trip_plan_data[field]

        departure = trip_plan_data.get("departure_date")
        return_date = trip_plan_data.get("return_date")
        if isinstance(departure, str):
            departure = date.fromisoformat(departure)
        if isinstance(return_date, str):
            return_date = date.fromisoformat(return_date)
        days = normalized.get("days")
        if isinstance(departure, date) and isinstance(return_date, date) and isinstance(days, list):
            expected_day_count = (return_date - departure).days + 1
            # The model supplies day content; the application owns the calendar.
            # Correct labels only when there is already exactly one generated
            # content object per requested date. Missing/extra day objects remain
            # a Pydantic validation error and are never fabricated or discarded.
            if len(days) == expected_day_count:
                normalized_days = []
                for index, day in enumerate(days):
                    if isinstance(day, dict):
                        day = dict(day)
                        day["day_number"] = index + 1
                        day["date"] = departure + timedelta(days=index)
                    normalized_days.append(day)
                normalized["days"] = normalized_days

    flight_information = normalized.get("flight_information")
    if not isinstance(flight_information, dict):
        flight_information = {}
    if isinstance(flight_information, dict):
        flight_information = dict(flight_information)
        provider_option = None
        for result in provider_results or []:
            if not str(result.get("tool", "")).endswith("__search_flights") or result.get("status") != "success":
                continue
            data = result.get("data")
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except (TypeError, ValueError):
                    continue

            provider_option = _usable_flight_itinerary(data)
            if provider_option is not None:
                break

        if provider_option is not None:
            flight_information["search_status"] = "success"
            flight_information["flight_options"] = [provider_option]
            flight_information.pop("search_note", None)
        else:
            flight_information["search_status"] = "unavailable"
            flight_information["flight_options"] = []
            flight_information["search_note"] = (
                "The flight provider did not return usable itinerary details."
            )
        normalized["flight_information"] = flight_information

    accommodation_rows = normalized.get("accommodation_recommendations")
    if isinstance(accommodation_rows, list):
        normalized["accommodation_recommendations"] = accommodation_rows[:1]
    restaurant_rows = normalized.get("restaurant_recommendations")
    if isinstance(restaurant_rows, list):
        distinct = []
        seen_restaurants: set[str] = set()
        for row in restaurant_rows:
            if not isinstance(row, dict):
                continue
            identity = str(row.get("provider_id") or row.get("name", "")).strip().casefold()
            if identity and identity in seen_restaurants:
                continue
            if identity:
                seen_restaurants.add(identity)
            distinct.append(row)
            if len(distinct) == 3:
                break
        normalized["restaurant_recommendations"] = distinct

    days = normalized.get("days")
    if isinstance(days, list):
        candidates_by_date: dict[str, list[dict[str, Any]]] = {}
        for result in provider_results or []:
            if result.get("tool") != "search_daily_activities":
                continue
            data = result.get("data", result.get("result"))
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except (TypeError, ValueError):
                    continue
            for daily in data.get("daily_activity_results", []) if isinstance(data, dict) else []:
                if not isinstance(daily, dict) or daily.get("status") != "success":
                    continue
                nested = daily.get("result")
                candidates = nested.get("activities", []) if isinstance(nested, dict) else []
                if isinstance(candidates, list):
                    candidates_by_date[str(daily.get("date"))] = [
                        candidate for candidate in candidates
                        if isinstance(candidate, dict) and candidate.get("id")
                    ]
        normalized_days = []
        seen_activity_ids: set[str] = set()
        for day in days:
            if not isinstance(day, dict):
                normalized_days.append(day)
                continue
            normalized_day = dict(day)
            try:
                day_date = date.fromisoformat(normalized_day["date"]) if isinstance(normalized_day.get("date"), str) else normalized_day.get("date")
            except ValueError:
                day_date = None
            if day_date in (no_activity_dates or set()):
                normalized_day["activities"] = []
            activities = normalized_day.get("activities")
            if isinstance(activities, list):
                activities = activities[:1]
                day_key = str(normalized_day.get("date"))
                options = candidates_by_date.get(day_key, [])
                if day_date not in (no_activity_dates or set()) and activities and options:
                    chosen = activities[0] if activities and isinstance(activities[0], dict) else {}
                    chosen_id = str(chosen.get("provider_id", ""))
                    allowed = {str(option["id"]) for option in options}
                    if chosen_id not in allowed or chosen_id in seen_activity_ids:
                        replacement = next((option for option in options
                                            if str(option["id"]) not in seen_activity_ids), None)
                        if replacement is not None:
                            provider_data = replacement.get("provider_data")
                            content = provider_data.get("content", {}) if isinstance(provider_data, dict) else {}
                            name = replacement.get("name") or content.get("name") or chosen.get("name")
                            amount = replacement.get("price")
                            currency = replacement.get("currency")
                            replacement_activity = {
                                "provider_id": str(replacement["id"]),
                                "name": name,
                                "description": content.get("description", "") if isinstance(content, dict) else "",
                                "estimated_cost": amount if currency == "INR" and amount is not None else 0,
                                "price_status": "verified" if currency == "INR" and amount is not None else "unavailable",
                                "source_amount": amount,
                                "source_currency": currency,
                                "amount_unit_type": replacement.get("amount_unit_type"),
                            }
                            activities = [replacement_activity]
                for activity in activities:
                    if isinstance(activity, dict) and activity.get("provider_id"):
                        seen_activity_ids.add(str(activity["provider_id"]))
                normalized_day["activities"] = activities
            normalized_days.append(normalized_day)
        normalized["days"] = normalized_days

    for field in ("practical_tips", "data_limitations"):
        rows = normalized.get(field)
        if isinstance(rows, list):
            normalized[field] = rows[:8]
    return normalized

class Preference_LLM_Service:
    async def generate_preference_recommendations(preferences : dict):
        user_prompt = f"""
    Analyze the following user travel preferences:
    {json.dumps(preferences, indent=2)}

    Generate personalized travel destination recommendations
    based on these preferences.

    Return only the required JSON recommendation structure.
    """
        messages = [
            SystemMessage(content=PREFERENCE_RECOMMENDATION),
            HumanMessage(content=user_prompt),
        ]
        enforce_request_budget(messages, call_path="preference_recommendations")
        preference_prompt = await resolve_prompt(
            "preference_recommendation", PREFERENCE_RECOMMENDATION
        )
        messages[0] = SystemMessage(content=preference_prompt.text)
        structured_model = client.with_structured_output(
            PreferenceRecommendationSchema,
            method="json_schema",
        )
        try:
            with generation_stage("preference_recommendation", prompt=preference_prompt):
                response = await structured_model.ainvoke(messages)
        except GoogleRateLimitError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="The recommendation service quota or rate limit was reached. Please retry later.",
            ) from exc
        except (GoogleAuthenticationError, GooglePermissionDeniedError) as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The recommendation service LLM configuration is invalid.",
            ) from exc
        except GoogleContextOverflowError as exc:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="The recommendation request exceeds the Gemini model's context limit.",
            ) from exc
        except (GoogleInvalidRequestError, GoogleAPIError) as exc:
            logger.warning("Gemini preference request failed", extra={"error_type": type(exc).__name__})
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The recommendation service could not complete the request.",
            ) from exc
        if isinstance(response, PreferenceRecommendationSchema):
            return response.model_dump()
        if isinstance(response, dict):
            return PreferenceRecommendationSchema.model_validate(response).model_dump()
        return PreferenceRecommendationSchema.model_validate(response).model_dump()


class Generate_Trip_Service:

    async def generate_trip(trip_plan_data: dict):
        return await Generate_Trip_Service._generate_trip_impl(trip_plan_data)

    @staticmethod
    async def _generate_trip_impl(trip_plan_data: dict):
        airport_state = AirportResolutionState(
            requested_origin=str(trip_plan_data.get("origin", "")),
            requested_destination=str(trip_plan_data.get("destination", "")),
        )
        context_token = _airport_resolution_context.set(airport_state)
        try:
            return await Generate_Trip_Service._generate_trip_with_airport_state(trip_plan_data)
        finally:
            _airport_resolution_context.reset(context_token)

    @staticmethod
    async def _generate_trip_with_airport_state(trip_plan_data: dict):
        from mcp_integration.execution import request_id_context
        
        timeout_start = time.monotonic()
        try:
            async with asyncio.timeout(settings.trip_timeout) as timeout_cm:
                with observation("budget_allocation", metadata={"currency": "INR"}) as budget_span:
                    budget_prompt = await resolve_prompt("trip_budget_allocation", TRIP_BUDGET_PROMPT)
                    with generation_stage("budget_allocation", prompt=budget_prompt):
                        allocation_response = await get_structured_budget_model().ainvoke([
                            SystemMessage(content=budget_prompt.text),
                            HumanMessage(content=json.dumps(trip_plan_data, default=str)),
                        ])
                    try:
                        allocation = validate_budget_allocation(
                            allocation_response, trip_plan_data
                        )
                    except BudgetAllocationError as exc:
                        logger.warning(
                            "Gemini budget allocation failed validation; requesting one correction"
                        )
                        correction_request = {
                            "trip": trip_plan_data,
                            "invalid_allocation": (
                                allocation_response.model_dump(mode="json")
                                if isinstance(allocation_response, TripBudgetAllocation)
                                else allocation_response
                            ),
                            "validation_error": str(exc),
                            "instruction": (
                                "Correct this allocation so it satisfies every budget and date constraint. "
                                "Keep category allocations within the total group budget and ensure each "
                                "daily category sum is at or below its category allocation."
                            ),
                        }
                        with generation_stage("budget_allocation_correction", prompt=budget_prompt):
                            corrected_response = await get_structured_budget_model().ainvoke([
                                SystemMessage(content=budget_prompt.text),
                                HumanMessage(content=json.dumps(correction_request, default=str)),
                            ])
                        allocation = validate_budget_allocation(
                            corrected_response, trip_plan_data
                        )
                    update_observation(budget_span, output={
                        "allocation_inr": allocation.model_dump(mode="json"),
                        "allocated_total_inr": allocation.total_allocated_inr,
                        "validation_status": "passed",
                    })

                with observation("search_planning"):
                    research_prompt = await resolve_prompt("trip_search_planning", TRIP_RESEARCH_PROMPT)
                    tools = await get_trip_search_tools()
                    tool_registry = {tool.name: tool for tool in tools}
                    airport_state = _airport_resolution_context.get()
                    geocode_tool_name = "geoapify__geocode_address"
                    geocode_tool = tool_registry.get(geocode_tool_name)
                    if airport_state is not None and geocode_tool is not None:
                        origin_geocode, destination_geocode = await asyncio.gather(
                            Generate_Trip_Service._execute_planned_tool(
                                {
                                    "name": geocode_tool_name,
                                    "id": "airport-origin-country-resolution",
                                    "args": {"query": airport_state.requested_origin},
                                }, tool_registry, set(),
                            ),
                            Generate_Trip_Service._execute_planned_tool(
                                {
                                    "name": geocode_tool_name,
                                    "id": "airport-destination-country-resolution",
                                    "args": {"query": airport_state.requested_destination},
                                }, tool_registry, set(),
                            ),
                        )
                        airport_state.origin_country_code = _geoapify_country_code(origin_geocode)
                        airport_state.destination_country_code = _geoapify_country_code(destination_geocode)
                    search_model = llm.bind_tools(tools)
                    departure = trip_plan_data["departure_date"]
                    return_date = trip_plan_data["return_date"]
                    if isinstance(departure, str):
                        departure = date.fromisoformat(departure)
                    if isinstance(return_date, str):
                        return_date = date.fromisoformat(return_date)
                    requested_dates = [
                        departure.fromordinal(departure.toordinal() + offset)
                        for offset in range((return_date - departure).days + 1)
                    ]
                    tool_results: list[dict[str, Any]] = []
                    used_searches: set[tuple[str, str]] = set()
                    activity_dates = requested_dates
                    search_messages = [
                        SystemMessage(content=research_prompt.text),
                        HumanMessage(content=(
                            "Customer trip request and Gemini budget allocation (INR, whole group):\n"
                            + json.dumps({
                                "trip": trip_plan_data,
                                "budget_allocation": allocation.model_dump(mode="json"),
                                "verified_flight_search": [],
                                "activity_search_dates": [day.isoformat() for day in activity_dates],
                            }, default=str, ensure_ascii=False)
                            + "\nMANDATORY TOOL EXECUTION: complete the hotel metadata search and "
                            "Geoapify restaurant search with category=catering.restaurant. "
                            "Search Hotelbeds activities only for activity_search_dates, with adults "
                            "equal to trip.travelers. First call airport search for origin and destination "
                            "separately. In the next tool turn, call flight search only with codes selected "
                            "from those actual results, exact dates, adults, and market=IN."
                        )),
                    ]
                    tool_results.extend(await Generate_Trip_Service._run_search_rounds(
                        search_model, search_messages, tool_registry, used_searches, research_prompt
                    ))
                    nationality = trip_plan_data.get("guest_nationality")
                    rate_tool_name = "nuitee__search_hotel_rates"
                    if (nationality and rate_tool_name in tool_registry
                            and not any(row.get("tool") == rate_tool_name for row in tool_results)):
                        checkin, checkout = _flight_stay_dates(tool_results)
                        hotel_ids = _provider_hotel_ids(tool_results)
                        if checkin and checkout and checkout > checkin and hotel_ids:
                            tool_results.append(await Generate_Trip_Service._execute_planned_tool({
                                "name": rate_tool_name,
                                "id": "application-hotel-rate-search",
                                "args": {
                                    "hotel_ids": hotel_ids,
                                    "checkin": checkin.isoformat(),
                                    "checkout": checkout.isoformat(),
                                    "adults": trip_plan_data["travelers"],
                                    "guest_nationality": nationality,
                                },
                            }, tool_registry, used_searches))
                    flight_dates = _flight_travel_dates(
                        tool_results, departure, return_date, str(trip_plan_data["destination"])
                    )
                    activity_dates = [day for day in requested_dates if day not in flight_dates]
                    initial_outcomes = required_search_outcomes(tool_results, requested_dates, activity_dates)
                    missing = [
                        row for row in initial_outcomes
                        if row["mandatory"] and row["status"] != "SUCCESS"
                    ]
                    if missing:
                        missing_names = ", ".join(
                            f"{row['search']} ({row.get('date') or 'trip-wide'})"
                            for row in missing
                        )
                        logger.warning(
                            "Gemini did not request all mandatory tools; starting controlled recovery "
                            "missing=%s",
                            missing_names,
                        )
                        search_messages.append(HumanMessage(content=(
                            "Recovery required: the following mandatory searches were not "
                            f"successfully requested/executed: {missing_names}. Request each "
                            "missing mandatory tool now with the exact trip arguments."
                        )))
                        tool_results.extend(await Generate_Trip_Service._run_search_rounds(
                            search_model, search_messages, tool_registry, used_searches,
                            research_prompt,
                        ))

                flight_dates = _flight_travel_dates(
                    tool_results, departure, return_date, str(trip_plan_data["destination"])
                )
                activity_dates = [day for day in requested_dates if day not in flight_dates]
                with observation(
                    "required_provider_search_validation",
                    metadata={"required_search_count": 3 + len(activity_dates)},
                ) as search_validation_span:
                    required_outcomes = required_search_outcomes(tool_results, requested_dates, activity_dates)
                    failed_outcomes = [
                        outcome for outcome in required_outcomes
                        if outcome["mandatory"] and outcome["status"] != "SUCCESS"
                    ]
                    update_observation(search_validation_span, output={
                        "status": "failed" if failed_outcomes else "passed",
                        "outcomes": required_outcomes,
                    })
                    if failed_outcomes:
                        with observation(
                            "required_search_failure",
                            input={"outcomes": required_outcomes},
                            metadata={"failed_search_count": len(failed_outcomes)},
                        ) as failure_span:
                            update_observation(
                                failure_span,
                                level="ERROR",
                                status_message="RequiredProviderSearchFailed",
                                output={"status": "stopped_before_itinerary_generation"},
                            )
                        failed_names = ", ".join(
                            f"{row['search']} ({row.get('date') or 'trip-wide'}): {row['status']}"
                            for row in failed_outcomes
                        )
                        raise HTTPException(
                            status_code=required_search_failure_status(required_outcomes),
                            detail={
                                "success": False,
                                "error": {
                                    "code": "REQUIRED_PROVIDER_SEARCH_FAILED",
                                    "message": "Trip generation stopped because one or more required provider searches did not return usable results.",
                                    "summary": failed_names,
                                    "details": required_outcomes,
                                },
                            },
                        )

                with observation(
                    "provider_processing",
                    input=tool_results,
                    metadata={"tool_result_count": len(tool_results)},
                ) as provider_span:
                    with observation("provider_compaction", metadata={"input_count": len(tool_results)}):
                        compact_results = Generate_Trip_Service._compact_results(
                            tool_results, departure, return_date
                        )
                    with observation("provider_normalization", metadata={"input_count": len(compact_results)}):
                        verified_results = [
                            normalize_provider_result(row).model_dump(exclude_none=True)
                            for row in compact_results
                        ]
                    update_observation(provider_span, output={
                        "retained_results": verified_results,
                        "statuses": [row.get("status") for row in verified_results],
                    })
                with observation("budget_price_validation", metadata={"result_count": len(verified_results)}):
                    conflicts = Generate_Trip_Service._budget_price_conflicts(
                        verified_results, allocation
                    )
                if conflicts and settings.max_reallocation_cycles:
                    reallocation_request = {
                        "trip": trip_plan_data,
                        "current_allocation": allocation.model_dump(mode="json"),
                        "verified_price_conflicts": conflicts,
                        "instruction": (
                            "Reallocate the same total group budget around these verified INR prices. "
                            "Keep all categories and daily dates, and keep the total at or below budget."
                        ),
                    }
                    with observation("budget_reallocation", input=conflicts):
                        with generation_stage("budget_reallocation", prompt=budget_prompt):
                            revised_response = await get_structured_budget_model().ainvoke([
                                SystemMessage(content=budget_prompt.text),
                                HumanMessage(content=json.dumps(reallocation_request, default=str)),
                            ])
                        revised_allocation = validate_budget_allocation(
                            revised_response, trip_plan_data
                        )
                    if revised_allocation != allocation:
                        allocation = revised_allocation
                        search_messages.append(HumanMessage(content=(
                            "One controlled reallocation cycle: updated group INR allocation follows. "
                            "Search again only for categories whose verified price exceeded the old allocation; "
                            "use a cheaper result if available.\n"
                            + json.dumps({
                                "budget_allocation": allocation.model_dump(mode="json"),
                                "price_conflicts": conflicts,
                            }, ensure_ascii=False, default=str)
                        )))
                        used_searches.clear()
                        tool_results.extend(await Generate_Trip_Service._run_search_rounds(
                            search_model, search_messages, tool_registry, used_searches, research_prompt
                        ))
                        # Reallocation can trigger another search round. Validate the
                        # complete accumulated results again before any model sees them.
                        flight_dates = _flight_travel_dates(
                            tool_results, departure, return_date, str(trip_plan_data["destination"])
                        )
                        activity_dates = [day for day in requested_dates if day not in flight_dates]
                        with observation(
                            "required_provider_search_validation_after_reallocation",
                            metadata={"required_search_count": 3 + len(activity_dates)},
                        ) as reallocation_validation_span:
                            reallocation_outcomes = required_search_outcomes(
                                tool_results, requested_dates, activity_dates
                            )
                            reallocation_failures = [
                                outcome for outcome in reallocation_outcomes
                                if outcome["mandatory"] and outcome["status"] != "SUCCESS"
                            ]
                            update_observation(reallocation_validation_span, output={
                                "status": "failed" if reallocation_failures else "passed",
                                "outcomes": reallocation_outcomes,
                            })
                            if reallocation_failures:
                                with observation(
                                    "required_search_failure",
                                    input={"outcomes": reallocation_outcomes},
                                    metadata={"failed_search_count": len(reallocation_failures)},
                                ) as failure_span:
                                    update_observation(
                                        failure_span,
                                        level="ERROR",
                                        status_message="RequiredProviderSearchFailedAfterReallocation",
                                        output={"status": "stopped_before_itinerary_generation"},
                                    )
                                failed_names = ", ".join(
                                    f"{row['search']} ({row.get('date') or 'trip-wide'}): {row['status']}"
                                    for row in reallocation_failures
                                )
                                raise HTTPException(
                                    status_code=required_search_failure_status(reallocation_outcomes),
                                    detail={
                                        "success": False,
                                        "error": {
                                            "code": "REQUIRED_PROVIDER_SEARCH_FAILED",
                                            "message": "Trip generation stopped because one or more required provider searches did not return usable results.",
                                            "summary": failed_names,
                                            "details": reallocation_outcomes,
                                        },
                                    },
                                )
                        compact_results = Generate_Trip_Service._compact_results(
                            tool_results, departure, return_date
                        )
                        verified_results = [
                            normalize_provider_result(row).model_dump(exclude_none=True)
                            for row in compact_results
                        ]
                        remaining_conflicts = Generate_Trip_Service._budget_price_conflicts(
                            verified_results, allocation
                        )
                        if remaining_conflicts:
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail="Verified provider prices exceed the trip's available category budget.",
                            )
                flight_date_strings = {day.isoformat() for day in flight_dates}
                for result in tool_results:
                    if result.get("tool") != "search_daily_activities":
                        continue
                    activity_payload = result.get("result")
                    if isinstance(activity_payload, str):
                        try:
                            activity_payload = json.loads(activity_payload)
                        except (TypeError, ValueError):
                            continue
                    if isinstance(activity_payload, dict) and isinstance(
                        activity_payload.get("daily_activity_results"), list
                    ):
                        activity_payload = dict(activity_payload)
                        activity_payload["daily_activity_results"] = [
                            row for row in activity_payload["daily_activity_results"]
                            if not isinstance(row, dict) or str(row.get("date")) not in flight_date_strings
                        ]
                        result["result"] = activity_payload
                compact_results = Generate_Trip_Service._compact_results(
                    tool_results, departure, return_date
                )
                verified_results = [
                    normalize_provider_result(row).model_dump(exclude_none=True)
                    for row in compact_results
                ]
                inclusive_dates = [
                    departure + timedelta(days=offset)
                    for offset in range((return_date - departure).days + 1)
                ]
                final_prompt = json.dumps({
                    "trip_request": trip_plan_data,
                    "inclusive_duration": {
                        "departure_date": departure.isoformat(),
                        "return_date": return_date.isoformat(),
                        "expected_day_count": len(inclusive_dates),
                        "inclusive_dates": [day.isoformat() for day in inclusive_dates],
                        "flight_travel_dates": sorted(day.isoformat() for day in flight_dates),
                        "activity_dates": [day.isoformat() for day in activity_dates],
                    },
                    "gemini_budget_allocation_inr": allocation.model_dump(mode="json"),
                    "provider_results": verified_results,
                }, ensure_ascii=False, separators=(",", ":"), default=str)
                with observation("itinerary_generation", input={
                    "trip_request": trip_plan_data,
                    "budget_allocation_inr": allocation.model_dump(mode="json"),
                    "verified_provider_results": verified_results,
                }, metadata={"provider_result_count": len(verified_results)}) as itinerary_span:
                    itinerary_prompt = await resolve_prompt("trip_final_itinerary", CUSTOM_TRIP_PROMPT)
                    with generation_stage("final_itinerary", prompt=itinerary_prompt):
                        itinerary = await get_structured_trip_model().ainvoke([
                            SystemMessage(content=itinerary_prompt.text),
                            HumanMessage(content=(
                                "Generate one itinerary from this request and supplied provider data. "
                                f"MANDATORY: return exactly {len(inclusive_dates)} day objects "
                                f"for the inclusive dates {inclusive_dates[0].isoformat()} through "
                                f"{inclusive_dates[-1].isoformat()}. "
                                "Do not return fewer or additional days. "
                                "Use an empty activities array on flight travel dates and zero or one date-valid provider activity on each activity date. Avoid reusing an activity ID when distinct returned candidates are available. "
                                "Use only provider results for IDs, availability and provider prices.\n"
                                + final_prompt
                            )),
                        ])
                    update_observation(itinerary_span, output={
                        "structured_output_status": "parsed",
                        "itinerary": itinerary,
                    })
        except BudgetAllocationError as exc:
            logger.warning("Gemini budget allocation rejected: %s", str(exc))
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Trip planner could not create a valid budget allocation.",
            ) from exc
        except StructuredOutputError as exc:
            cause = exc.__cause__
            cause_details = (
                _itinerary_validation_details(cause)
                if isinstance(cause, ValidationError)
                else (str(cause)[:300] if cause is not None else None)
            )
            logger.warning(
                "Gemini itinerary structured output failed: stage=parse cause_type=%s details=%s",
                type(cause).__name__ if cause is not None else "unknown",
                cause_details,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Trip planner could not produce a valid itinerary. Please retry.",
            ) from exc
        except TimeoutError as exc:
            timeout_duration = time.monotonic() - timeout_start
            timeout_expired = timeout_cm.expired()
            logger.error(
                "DIAGNOSTIC: Application timeout handler | "
                "request_id=%s timeout_expired=%s duration=%.2fs limit=%.1fs",
                request_id_context.get(),
                timeout_expired,
                timeout_duration,
                settings.trip_timeout,
            )
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail="Trip planning timed out while waiting for travel services.",
            ) from exc
        except asyncio.CancelledError:
            timeout_duration = time.monotonic() - timeout_start
            timeout_expired = timeout_cm.expired()
            logger.error(
                "DIAGNOSTIC: CancelledError in application timeout context | "
                "request_id=%s timeout_expired=%s duration=%.2fs limit=%.1fs",
                request_id_context.get(),
                timeout_expired,
                timeout_duration,
                settings.trip_timeout,
            )
            raise
        except GeminiInputBudgetExceeded as exc:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=str(exc),
            ) from exc
        except GoogleRateLimitError as exc:
            logger.warning("Gemini trip request quota/rate limit exceeded")
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="The trip planner quota or rate limit was reached. Please retry later.",
            ) from exc
        except (GoogleAuthenticationError, GooglePermissionDeniedError) as exc:
            logger.warning("Gemini trip request authentication/configuration failed")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The trip planner LLM configuration is invalid.",
            ) from exc
        except GoogleContextOverflowError as exc:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="The trip request exceeds the Gemini model's context limit. Shorten the request and try again.",
            ) from exc
        except (GoogleInvalidRequestError, GoogleAPIError) as exc:
            provider_error = exc.__cause__
            provider_message = getattr(provider_error, "message", None)
            provider_code = getattr(provider_error, "code", None) or getattr(exc, "code", None)
            provider_status = getattr(provider_error, "status", None) or getattr(exc, "status", None)
            provider_status_text = str(provider_status).upper()
            logger.warning(
                "Gemini trip request failed: type=%s provider_code=%s provider_status=%s reason=%s",
                type(exc).__name__,
                provider_code,
                provider_status,
                (provider_message or str(exc))[:300],
            )
            if provider_code in (504, "504") or "DEADLINE" in provider_status_text:
                raise HTTPException(
                    status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                    detail="Gemini timed out while completing the trip request. Please retry.",
                ) from exc
            if provider_code in (503, "503") or "UNAVAILABLE" in provider_status_text:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Gemini is temporarily busy. Please retry the trip request shortly.",
                    headers={"Retry-After": "2"},
                ) from exc
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="The trip planner could not complete the request. Please retry.",
            ) from exc

        try:
            with observation("itinerary_schema_validation") as schema_span:
                itinerary = CustomTripItinerary.model_validate(
                    _reconcile_itinerary_costs(
                        _normalize_itinerary_cardinality(
                            itinerary, trip_plan_data, verified_results,
                            no_activity_dates=set(flight_dates),
                        ),
                        verified_results, allocation,
                    )
                )
                update_observation(schema_span, output={
                    "status": "passed",
                    "day_count": len(itinerary.days),
                    "budget_status": itinerary.budget_status,
                    "calculated_total_inr": itinerary.estimated_total_cost,
                })
        except ValidationError as exc:
            logger.warning(
                "Gemini itinerary failed local Pydantic validation: stage=validation errors=%s",
                _itinerary_validation_details(exc),
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Trip planner returned an itinerary that did not match the required format.",
            ) from exc

        try:
            with observation("provider_reference_validation", metadata={"provider_result_count": len(verified_results)}) as reference_span:
                Generate_Trip_Service._validate_provider_references(
                    itinerary, verified_results, activity_dates
                )
                update_observation(reference_span, output={"status": "passed"})
        except ValueError as exc:
            logger.warning("Provider reference validation failed: %s", str(exc))
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Trip planner returned a provider reference that was not in verified search results.",
            ) from exc

        with observation("request_consistency_validation"):
            for field in (
                "origin",
                "destination",
                "departure_date",
                "return_date",
                "travelers",
                "total_budget",
            ):
                requested_value = trip_plan_data[field]
                if field in {"origin", "destination"}:
                    matches = (
                        getattr(itinerary, field).strip().casefold()
                        == str(requested_value).strip().casefold()
                    )
                else:
                    matches = getattr(itinerary, field) == requested_value

                if not matches:
                    logger.warning("Gemini itinerary does not match the request field=%s", field)
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=f"Trip planner returned a plan that does not match the requested {field}.",
                    )

        return itinerary.model_dump(mode="json")

    @staticmethod
    def _geocode_hotel_identifier(
        geocode_results: list[dict[str, Any]],
    ) -> tuple[str, Any] | None:
        """Extract one supported identifier from a successful Geoapify geocode result."""
        for row in geocode_results:
            if row.get("status") != "success":
                continue
            data = row.get("result")
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except (TypeError, ValueError):
                    continue

            candidates: list[tuple[str, Any]] = []

            def walk(node: Any) -> None:
                if isinstance(node, dict):
                    normalized = {
                        "".join(char for char in str(key).casefold() if char.isalnum()): value
                        for key, value in node.items()
                    }
                    for key in ("placeid", "place_id"):
                        if normalized.get(key) not in (None, ""):
                            candidates.append(("placeId", normalized[key]))
                    latitude = normalized.get("lat")
                    if latitude is None:
                        latitude = normalized.get("latitude")
                    longitude = normalized.get("lon")
                    if longitude is None:
                        longitude = normalized.get("lng")
                    if longitude is None:
                        longitude = normalized.get("longitude")
                    if latitude is not None and longitude is not None:
                        candidates.append(("latitude", latitude))
                        candidates.append(("longitude", longitude))
                    for child in node.values():
                        walk(child)
                elif isinstance(node, list):
                    for child in node:
                        walk(child)

            walk(data)
            place_id = next((item for item in candidates if item[0] == "placeId"), None)
            if place_id:
                return place_id
            latitude = next((item for item in candidates if item[0] == "latitude"), None)
            longitude = next((item for item in candidates if item[0] == "longitude"), None)
            if latitude and longitude:
                return ("lat_lon", (latitude[1], longitude[1]))
        return None

    @staticmethod
    async def _run_search_rounds(
        search_model: Any,
        messages: list[Any],
        tool_registry: dict[str, Any],
        used_searches: set[tuple[str, str]],
        prompt: Any = None,
    ) -> list[dict[str, Any]]:
        """Run at most the configured finite number of Gemini tool-call turns."""
        results_out: list[dict[str, Any]] = []
        geocode_results: list[dict[str, Any]] = []
        for _round in range(settings.max_research_rounds):
            with generation_stage("tool_selection", prompt=prompt):
                assistant_message = await search_model.ainvoke(messages)
            calls = getattr(assistant_message, "tool_calls", []) or []
            if not calls:
                break
            messages.append(assistant_message)
            geocode_calls = [call for call in calls if str(call.get("name", "")).endswith("__geocode_address")]
            other_calls = [call for call in calls if call not in geocode_calls]
            for call in calls:
                logger.info(
                    "Gemini requested MCP/application tool",
                    extra={
                        "mcp_tool": call.get("name", ""),
                        "tool_requested_by_gemini": True,
                        "tool_execution_occurred": False,
                    },
                )
            results: list[dict[str, Any]] = []
            newly_geocoded: list[dict[str, Any]] = []
            if geocode_calls:
                newly_geocoded = await asyncio.gather(*(
                    Generate_Trip_Service._execute_planned_tool(
                        call, tool_registry, used_searches
                    )
                    for call in geocode_calls
                ))
                geocode_results.extend(newly_geocoded)
                results.extend(newly_geocoded)
                for call, result in zip(geocode_calls, newly_geocoded):
                    messages.append(ToolMessage(
                        content=json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str),
                        tool_call_id=call.get("id", "unknown"),
                    ))

            prepared_other: list[dict[str, Any]] = []
            for call in other_calls:
                prepared_other.append(dict(call))

            results.extend(await asyncio.gather(*(
                Generate_Trip_Service._execute_planned_tool(
                    call, tool_registry, used_searches
                )
                for call in prepared_other
            )))
            other_results = results[len(newly_geocoded):]
            for call, result in zip(prepared_other, other_results):
                messages.append(ToolMessage(
                    content=json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str),
                    tool_call_id=call.get("id", "unknown"),
                ))
            result_by_call_id = {
                call.get("id", "unknown"): result
                for call, result in (
                    list(zip(geocode_calls, newly_geocoded))
                    + list(zip(prepared_other, other_results))
                )
            }
            for call in calls:
                result = result_by_call_id.get(call.get("id", "unknown"))
                if result is None:
                    continue
                logger.info(
                    "Gemini tool execution completed",
                    extra={
                        "mcp_tool": call.get("name", ""),
                        "tool_requested_by_gemini": True,
                        "tool_execution_occurred": result.get("status") not in {"rejected", "skipped"},
                        "tool_execution_status": result.get("status"),
                    },
                )
                results_out.append(result)
        return results_out

    @staticmethod
    def _budget_price_conflicts(
        results: list[dict[str, Any]], allocation: Any
    ) -> list[dict[str, Any]]:
        category_fields = {
            "flight": "flights_inr",
            "hotel": "accommodation_inr",
            "restaurant": "food_inr",
            "activity": "activities_inr",
        }
        conflicts: list[dict[str, Any]] = []
        candidates: dict[str, list[float]] = {}
        candidate_ids: dict[str, list[str | None]] = {}
        for raw in results:
            normalized = NormalizedProviderResult.model_validate(raw)
            if normalized.status != "success":
                continue
            tool = normalized.tool
            if tool.endswith("__search_flights"):
                category = "flight"
            elif tool.endswith("__search_hotel_rates"):
                category = "hotel"
            elif tool.endswith("__search_places"):
                category = "restaurant" if "restaurant" in str(normalized.arguments.get("category", "")) else "activity"
            elif tool == "search_daily_activities":
                category = "activity"
            else:
                continue
            for record in normalized.records:
                if category == "flight":
                    option = _usable_flight_itinerary(normalized.data)
                    price = option.get("price") if option else None
                    if not isinstance(price, dict) or str(price.get("status", "")).casefold() != "verified":
                        continue
                if category == "hotel" and tool.endswith("__search_hotel_rates"):
                    # Normalized records can expose metadata prices; the live rate
                    # total is extracted separately for final cost reconciliation.
                    continue
                if record.amount is None or record.currency != "INR":
                    continue
                bucket = f"{category}:{record.date}" if category == "activity" else category
                candidates.setdefault(bucket, []).append(record.amount)
                candidate_ids.setdefault(bucket, []).append(record.provider_id)
        for bucket, amounts in candidates.items():
            category, _, activity_date = bucket.partition(":")
            field = category_fields[category]
            category_budget = getattr(allocation, field)
            if category == "activity":
                daily_budget = next((
                    row.amount_inr for row in allocation.daily_activities
                    if row.date.isoformat() == activity_date
                ), category_budget)
                current_budget = daily_budget
            else:
                current_budget = category_budget
            cheapest = min(amounts)
            if cheapest > current_budget:
                conflicts.append({
                    "category": category,
                    "date": activity_date or None,
                    "provider_id": candidate_ids[bucket][amounts.index(cheapest)],
                    "verified_price_inr": cheapest,
                    "current_category_budget_inr": current_budget,
                })
        return conflicts

    @staticmethod
    async def _execute_planned_tool(
        call: dict[str, Any],
        tool_registry: dict[str, Any],
        used_searches: set[tuple[str, str]],
    ) -> dict[str, Any]:
        """Validate a Gemini tool call, enforce the stage allowlist, then execute."""
        name = call.get("name", "")
        arguments = call.get("args", {})
        tool = tool_registry.get(name)
        call_id = call.get("id", "unknown")
        if tool is None:
            return {"tool": name, "status": "rejected", "reason": "Tool is not registered."}
        if not isinstance(arguments, dict):
            return {"tool": name, "status": "rejected", "reason": "Tool arguments must be an object."}

        if name == "ignav__search_airports":
            discriminator = _normalized_location(arguments.get("query", ""))
        elif name.endswith("__search_places"):
            discriminator = str(arguments.get("category", ""))
        else:
            discriminator = ""
        search_key = (name, discriminator)
        if search_key in used_searches:
            return {"tool": name, "status": "skipped", "reason": "Duplicate search request."}
        used_searches.add(search_key)

        try:
            schema = tool.args_schema
            with observation(
                "tool_argument_validation",
                input={"tool": name, "arguments": arguments},
                metadata={"tool": name},
            ) as validation_span:
                try:
                    if name.endswith("__get_data_hotels") and "countryCode" in arguments:
                        validate_country_code(arguments["countryCode"])
                    validated = validate_tool_arguments(schema, arguments)
                    airport_state = _airport_resolution_context.get()
                    if name == "ignav__search_airports":
                        if airport_state is None:
                            raise ValueError("Airport resolution state is unavailable for this trip")
                        query = _normalized_location(validated.get("query", ""))
                        locations = [
                            _normalized_location(airport_state.requested_origin),
                            _normalized_location(airport_state.requested_destination),
                        ]
                        if locations.count(query) != 1:
                            raise ValueError("Airport query must match exactly one requested trip location")
                    if name == "ignav__search_flights":
                        valid, reason, selected_origin, selected_destination = (
                            _validate_flight_airport_selection(validated, airport_state)
                        )
                        if not valid:
                            return {
                                "tool": name,
                                "status": "rejected",
                                "error_category": "airport_resolution_validation",
                                "reason": reason,
                            }
                        airport_state.validated_origin_code = selected_origin
                        airport_state.validated_destination_code = selected_destination
                    if name == "search_daily_activities" and airport_state is not None:
                        if not airport_state.destination_country_code:
                            return {
                                "tool": name,
                                "status": "rejected",
                                "error_category": "destination_country_unresolved",
                                "reason": "Geoapify did not resolve a reliable destination country code",
                            }
                        validated["country_hint"] = airport_state.destination_country_code
                except Exception as exc:
                    update_observation(
                        validation_span,
                        level="ERROR",
                        status_message=type(exc).__name__,
                        metadata={
                            "tool": name,
                            "exception_type": type(exc).__name__,
                            "exception_message": str(exc)[:500],
                            "traceback": traceback.format_exc()[-4000:],
                        },
                    )
                    raise
            result = await tool.coroutine(**validated)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Trip search tool call failed: tool=%s error_type=%s",
                name,
                type(exc).__name__,
            )
            return {
                "tool": name,
                "status": "unavailable",
                "error_category": type(exc).__name__,
                "error_message": str(exc)[:500],
                "traceback": traceback.format_exc()[-4000:],
            }

        content = result[0] if isinstance(result, tuple) and result else result
        if not isinstance(content, (str, int, float, bool, dict, list)) and content is not None:
            content = str(content)
        if isinstance(content, str):
            try:
                parsed = json.loads(content)
            except (TypeError, ValueError):
                parsed = content
        else:
            parsed = content
        status_value = "unavailable" if (
            isinstance(parsed, dict) and str(parsed.get("status", "")).casefold() == "error"
        ) else "success"
        outcome = {
            "tool": name,
            "status": status_value,
            "arguments": arguments,
            "result": parsed,
            "tool_call_id": call_id,
        }
        if isinstance(parsed, dict):
            if parsed.get("error_category"):
                outcome["error_category"] = str(parsed["error_category"])[:80]
            for field in ("original_exception_type", "original_exception_message", "traceback"):
                if parsed.get(field):
                    outcome[field] = str(parsed[field])[:4000]
            try:
                outcome["retry_count"] = max(0, int(parsed.get("retry_count", 0)))
            except (TypeError, ValueError):
                outcome["retry_count"] = 0
        if name == "ignav__search_airports":
            airport_state = _airport_resolution_context.get()
            if airport_state is not None:
                _record_airport_lookup(airport_state, arguments.get("query", ""), outcome)
        return outcome

    @staticmethod
    def _compact_results(
        results: list[dict[str, Any]], departure: date, return_date: date
    ) -> list[dict[str, Any]]:
        """Deduplicate provider searches and retain one activity result per date."""
        latest: dict[tuple[str, str], dict[str, Any]] = {}
        daily_rows: list[dict[str, Any]] = []
        for row in results:
            tool = row.get("tool", "")
            if tool == "search_daily_activities":
                value = row.get("result")
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except (TypeError, ValueError):
                        value = {}
                if isinstance(value, dict):
                    daily_rows.extend(value.get("daily_activity_results", []))
                continue
            if tool.endswith("__search_places"):
                category = str(row.get("arguments", {}).get("category", "unknown"))
                key = (tool, category)
            else:
                key = (tool, "")
            latest[key] = {field: value for field, value in row.items() if field != "tool_call_id"}

        compact = list(latest.values())

        if daily_rows:
            selected = select_daily_activity_results(daily_rows, departure, return_date)
            compact.append({
                "tool": "search_daily_activities",
                "status": "success" if selected else "unavailable",
                "result": {"daily_activity_results": selected},
            })
        return compact

    @staticmethod
    def _validate_provider_references(
        itinerary: CustomTripItinerary,
        results: list[dict[str, Any]],
        required_activity_dates: list[date] | None = None,
    ) -> None:
        by_category: dict[str, set[str]] = {
            "flight": set(), "hotel": set(), "restaurant": set(), "activity": set()
        }
        records_by_category: dict[str, dict[str, list[Any]]] = {
            category: {} for category in by_category
        }
        daily_activity_ids: dict[str, set[str]] = {}
        for raw in results:
            result = NormalizedProviderResult.model_validate(raw)
            if result.status != "success":
                continue
            name = result.tool
            if name == "search_daily_activities" and isinstance(result.data, dict):
                for daily in result.data.get("daily_activity_results", []):
                    nested = daily.get("result", {}) if isinstance(daily, dict) else {}
                    activities = nested.get("activities", []) if isinstance(nested, dict) else []
                    daily_activity_ids[str(daily.get("date"))] = {
                        str(item.get("id")) for item in activities
                        if isinstance(item, dict) and item.get("id")
                    }
            category = None
            if name.endswith("__search_flights"):
                category = "flight"
            elif name.endswith("__get_data_hotels") or name.endswith("__get_public_price") or name.endswith("__search_hotel_rates"):
                category = "hotel"
            elif name.endswith("__search_places"):
                place_category = str(result.arguments.get("category", ""))
                category = "restaurant" if "restaurant" in place_category else "activity"
            elif name == "search_daily_activities":
                category = "activity"
            if category:
                for record in result.records:
                    if not record.provider_id:
                        continue
                    by_category[category].add(record.provider_id)
                    records_by_category[category].setdefault(record.provider_id, []).append(record)

        references: list[tuple[str, str]] = []
        for recommendation in itinerary.accommodation_recommendations:
            if recommendation.provider_id:
                references.append(("hotel", recommendation.provider_id))
        for recommendation in itinerary.restaurant_recommendations:
            if recommendation.provider_id:
                references.append(("restaurant", recommendation.provider_id))
        for day in itinerary.days:
            for activity in day.activities:
                if activity.provider_id:
                    references.append(("activity", activity.provider_id))
        for category, reference in references:
            if reference not in by_category[category]:
                raise ValueError(f"unverified {category} reference")

        if required_activity_dates is not None:
            expected = {value.isoformat() for value in required_activity_dates}
            for day in itinerary.days:
                if day.date.isoformat() not in expected and any(
                    activity.provider_id for activity in day.activities
                ):
                    raise ValueError("provider activity was assigned to a non-eligible travel date")

        seen_activity_ids: set[str] = set()
        for day in itinerary.days:
            for activity in day.activities:
                if activity.provider_id and activity.provider_id in seen_activity_ids:
                    raise ValueError("activity service repeated across itinerary days")
                if activity.provider_id:
                    seen_activity_ids.add(activity.provider_id)
                matches = records_by_category["activity"].get(activity.provider_id, [])
                if activity.provider_id and not matches:
                    raise ValueError("unverified activity reference")
                dated_ids = daily_activity_ids.get(day.date.isoformat())
                if activity.provider_id and daily_activity_ids and (
                    dated_ids is None or activity.provider_id not in dated_ids
                ):
                    raise ValueError("activity was not available on the requested itinerary date")
                dated = [record for record in matches if record.date]
                if activity.provider_id and dated and not any(record.date == day.date.isoformat() for record in dated):
                    raise ValueError("activity date does not match the requested itinerary day")
                priced = [
                    record.amount for record in matches
                    if record.amount is not None and record.currency == "INR"
                ]
                if activity.provider_id and priced and activity.estimated_cost not in priced:
                    raise ValueError("activity price does not match provider data")

        if itinerary.flight_information.search_status == "success":
            if not itinerary.flight_information.flight_options:
                raise ValueError("flight search marked successful without an itinerary")
            if not by_category["flight"]:
                raise ValueError("flight search marked successful without a verified provider itinerary")

        for option in itinerary.flight_information.flight_options:
            option_ids = collect_provider_ids(NormalizedProviderResult(
                tool="flight-output", provider="model", status="success", data=option
            ))
            if option_ids and not option_ids.issubset(by_category["flight"]):
                raise ValueError("unverified flight reference")
            if by_category["flight"] and not option_ids:
                raise ValueError("flight result omitted its verified provider reference")
