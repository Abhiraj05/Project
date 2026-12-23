"""Policy and safe outcome classification for mandatory trip searches."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from services.provider_results import normalize_provider_result


REQUIRED_SEARCH_POLICY = {
    "flight": {
        "tool": "ignav__search_flights", "provider": "ignav", "mandatory": True,
        "expected_keys": {"itineraries", "flights", "legs", "results", "options", "offers"},
    },
    "hotel": {
        "tool": "nuitee__get_data_hotels", "provider": "nuitee", "mandatory": True,
        "expected_keys": {"hotels", "hotel", "hotelids", "data", "results", "rooms", "offers"},
    },
    "restaurant": {
        "tool": "geoapify__search_places", "provider": "geoapify", "mandatory": True,
        "expected_keys": {"results", "features", "places", "restaurants"},
    },
    "activities": {
        "tool": "search_daily_activities", "provider": "hotelbeds", "mandatory": True,
        "expected_keys": {"tours", "activities", "results", "experiences", "data", "offers"},
    },
}

OPTIONAL_SEARCH_POLICY = {
    "hotel_price": {
        "tool": "nuitee__get_public_price", "provider": "nuitee", "mandatory": False,
        "purpose": "supplemental price verification",
    },
}

_FAILURE_MESSAGES = {
    "NO_RESULTS": "The provider returned no usable results.",
    "TOOL_ERROR": "The required provider search failed.",
    "TIMEOUT": "The required provider search timed out.",
    "INVALID_RESPONSE": "The provider returned a malformed or unusable response.",
    "UNAVAILABLE": "The required provider is temporarily unavailable.",
    "PROVIDER_ERROR": "The provider returned an error.",
    "INVALID_ARGUMENTS": "The search arguments were invalid.",
    "ACCOUNT_PERMISSION_DENIED": "The provider account does not have permission for this search.",
    "RATE_LIMITED": "The provider rate limit was reached.",
}


def _decode(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return None
    return value


def _collection_state(value: Any, keys: set[str]) -> tuple[bool, int]:
    """Return whether an expected collection exists and its total item count."""
    found = False
    count = 0

    def visit(node: Any, depth: int = 0) -> None:
        nonlocal found, count
        if depth > 6:
            return
        if isinstance(node, dict):
            for key, child in node.items():
                normalized = "".join(char for char in str(key).casefold() if char.isalnum())
                if normalized in keys and isinstance(child, list):
                    found = True
                    count += len(child)
                visit(child, depth + 1)
        elif isinstance(node, list):
            for child in node[:20]:
                visit(child, depth + 1)

    visit(value)
    return found, count


def _failure_status(row: dict[str, Any]) -> str | None:
    status = str(row.get("status", "success")).casefold()
    if status in {"empty", "no_results"}:
        return "NO_RESULTS"
    if status in {"skipped", "rejected"}:
        return "TOOL_ERROR"
    if status == "unavailable":
        category = str(row.get("error_category", "")).casefold()
        if any(term in category for term in (
            "unsupported_destination", "destination_not_found", "destination_ambiguous",
            "destination_country_unresolved", "invalid_request_arguments",
        )):
            return "INVALID_ARGUMENTS"
        if any(term in category for term in (
            "invalid_response", "malformed", "catalogue_invalid",
        )):
            return "INVALID_RESPONSE"
        if any(term in category for term in (
            "accountpermission", "permissiondenied", "403", "authentication_failure",
        )):
            return "ACCOUNT_PERMISSION_DENIED"
        if "ratelimit" in category or "429" in category:
            return "RATE_LIMITED"
        if any(word in category for word in ("invalid_argument", "validation")):
            return "INVALID_ARGUMENTS"
        if "timeout" in category:
            return "TIMEOUT"
        if any(word in category for word in ("connection", "unavailable", "network")):
            return "UNAVAILABLE"
        return "PROVIDER_ERROR"
    return None


def classify_provider_search(row: dict[str, Any], expected_keys: set[str]) -> tuple[str, int, str | None]:
    """Classify one provider result without including raw provider messages."""
    execution_failure = _failure_status(row)
    if execution_failure:
        return execution_failure, 0, row.get("error_category")

    data = _decode(row.get("result"))
    if data is None:
        return "INVALID_RESPONSE", 0, "invalid_json"
    if isinstance(data, dict) and str(data.get("status", "")).casefold() == "error":
        category = str(data.get("error_category", "provider_error"))
        normalized_category = category.casefold()
        if "accountpermission" in normalized_category or "403" in normalized_category:
            return "ACCOUNT_PERMISSION_DENIED", 0, category
        if "ratelimit" in normalized_category or "429" in normalized_category:
            return "RATE_LIMITED", 0, category
        if "timeout" in normalized_category:
            return "TIMEOUT", 0, category
        if any(word in normalized_category for word in ("connection", "unavailable", "network")):
            return "UNAVAILABLE", 0, category
        return "PROVIDER_ERROR", 0, category
    if isinstance(data, dict) and any(key in data for key in ("error", "errors")):
        return "TOOL_ERROR", 0, "provider_error_response"

    normalized = normalize_provider_result({**row, "result": data})
    if normalized.status == "malformed":
        return "INVALID_RESPONSE", 0, normalized.error_category
    if normalized.status == "error":
        category = normalized.error_category or "provider_error"
        return "TOOL_ERROR", 0, category
    if normalized.records:
        return "SUCCESS", len(normalized.records), None

    collection_found, item_count = _collection_state(data, expected_keys)
    if collection_found and item_count == 0:
        return "NO_RESULTS", 0, None
    if not collection_found:
        return "INVALID_RESPONSE", 0, "expected_result_collection_missing"
    return "INVALID_RESPONSE", 0, "result_items_not_usable"


def _outcome(
    *, search: str, tool: str, provider: str, result: tuple[str, int, str | None] | None,
    mandatory: bool = True, day: str | None = None, retry_count: int = 0,
) -> dict[str, Any]:
    status, count, category = result or ("TOOL_ERROR", 0, "required_search_not_requested")
    entry = {
        "search": search,
        "tool": tool,
        "provider": provider,
        "status": status,
        "mandatory": mandatory,
        "result_count": count,
        "retry_count": retry_count,
        "recoverable": status in {"TIMEOUT", "UNAVAILABLE"},
    }
    if day:
        entry["date"] = day
    if status != "SUCCESS":
        entry["message"] = _FAILURE_MESSAGES.get(status, "The required search was not executed.")
        if category:
            # Categories are exception class or internal policy labels, never provider bodies.
            entry["error_category"] = str(category)[:80]
    return entry


def required_search_outcomes(
    rows: list[dict[str, Any]], requested_dates: list[date],
    activity_dates: list[date] | None = None,
) -> list[dict[str, Any]]:
    """Return one mandatory outcome per search and one per requested activity date."""
    outcomes: list[dict[str, Any]] = []

    def candidates(predicate):
        return [row for row in rows if predicate(row)]

    def choose(search: str, tool_name: str, provider: str, matching: list[dict[str, Any]], keys: set[str], day=None):
        classified = [(row, classify_provider_search(row, keys)) for row in matching]
        successful = next((value for _, value in classified if value[0] == "SUCCESS"), None)
        selected = successful or (classified[-1][1] if classified else None)
        retry_count = 0
        if matching:
            try:
                retry_count = max(int(row.get("retry_count", 0)) for row in matching)
            except (TypeError, ValueError):
                retry_count = 0
        return _outcome(
            search=search, tool=tool_name, provider=provider, result=selected,
            day=day, retry_count=retry_count,
        )

    flights = candidates(lambda row: str(row.get("tool", "")).endswith("__search_flights"))
    flight_policy = REQUIRED_SEARCH_POLICY["flight"]
    outcomes.append(choose("flight", flight_policy["tool"], flight_policy["provider"], flights,
                           flight_policy["expected_keys"]))

    hotel_policy = REQUIRED_SEARCH_POLICY["hotel"]
    hotels = candidates(lambda row: row.get("tool") == hotel_policy["tool"])
    outcomes.append(choose("hotel", hotel_policy["tool"], hotel_policy["provider"], hotels,
                           hotel_policy["expected_keys"]))

    restaurants = candidates(lambda row: (
        str(row.get("tool", "")).endswith("__search_places")
        and "restaurant" in str(row.get("arguments", {}).get("category", "")).casefold()
    ))
    restaurant_policy = REQUIRED_SEARCH_POLICY["restaurant"]
    outcomes.append(choose("restaurant", restaurant_policy["tool"], restaurant_policy["provider"], restaurants,
                           restaurant_policy["expected_keys"]))

    daily_rows: list[dict[str, Any]] = []
    daily_calls = candidates(lambda row: row.get("tool") == "search_daily_activities")
    successful_range_search = False
    for row in daily_calls:
        payload = _decode(row.get("result"))
        if isinstance(payload, dict) and isinstance(payload.get("daily_activity_results"), list):
            daily_rows.extend(item for item in payload["daily_activity_results"] if isinstance(item, dict))
            successful_range_search = successful_range_search or (
                row.get("status") == "success" and payload.get("provider_status") == "SUCCESS"
            )

    for trip_day in (requested_dates if activity_dates is None else activity_dates):
        day = trip_day.isoformat()
        matching_days = [item for item in daily_rows if str(item.get("date", "")) == day]
        # A malformed aggregate call is an invalid result for every absent requested date.
        day_results = []
        for item in matching_days:
            day_status = str(item.get("status", "success")).casefold()
            day_result = item.get("result")
            if day_status in {"unavailable", "no_results", "empty"}:
                category = item.get("error_category") or "activity_search_unavailable"
                category_text = str(category).casefold()
                kind = "NO_RESULTS" if day_status in {"no_results", "empty"} else (
                    "INVALID_ARGUMENTS" if any(term in category_text for term in (
                        "unsupported_destination", "destination_not_found", "destination_ambiguous",
                        "destination_country_unresolved", "invalid_request_arguments",
                    ))
                    else "INVALID_RESPONSE" if any(term in category_text for term in (
                        "invalid_response", "malformed", "catalogue_invalid",
                    ))
                    else "ACCOUNT_PERMISSION_DENIED" if any(term in category_text for term in (
                        "accountpermission", "403", "authentication_failure",
                    ))
                    else "RATE_LIMITED" if "ratelimit" in category_text or "429" in category_text
                    else "TIMEOUT" if "timeout" in category_text
                    else "UNAVAILABLE" if any(term in category_text for term in ("connection", "unavailable", "network"))
                    else "PROVIDER_ERROR"
                )
                day_results.append((kind, 0, None if kind == "NO_RESULTS" else category))
            else:
                day_results.append(classify_provider_search({
                    "tool": "search_daily_activities", "status": "success", "result": day_result,
                }, REQUIRED_SEARCH_POLICY["activities"]["expected_keys"]))
        selected = next((result for result in day_results if result[0] == "SUCCESS"), None)
        if selected is None and day_results:
            selected = day_results[-1]
        optional_empty_date = (
            successful_range_search
            and (not matching_days or selected is not None and selected[0] == "NO_RESULTS")
        )
        if not matching_days and daily_calls:
            aggregate = classify_provider_search(daily_calls[-1], {"daily_activity_results"})
            if aggregate[0] in {"TIMEOUT", "UNAVAILABLE", "TOOL_ERROR"} and not successful_range_search:
                selected = aggregate
            elif successful_range_search:
                selected = ("NO_RESULTS", 0, "no_operational_activities_for_date")
            else:
                selected = ("INVALID_RESPONSE", 0, "requested_activity_date_missing")
        entry = _outcome(
            search="activity", tool=REQUIRED_SEARCH_POLICY["activities"]["tool"], provider=REQUIRED_SEARCH_POLICY["activities"]["provider"],
            result=selected, day=day, mandatory=not optional_empty_date,
        )
        outcomes.append(entry)

    return outcomes


def required_search_failure_status(outcomes: list[dict[str, Any]]) -> int:
    statuses = {row["status"] for row in outcomes if row["mandatory"] and row["status"] != "SUCCESS"}
    if "TIMEOUT" in statuses:
        return 504
    if "UNAVAILABLE" in statuses:
        return 503
    if "ACCOUNT_PERMISSION_DENIED" in statuses:
        return 403
    if "RATE_LIMITED" in statuses:
        return 429
    if "PROVIDER_ERROR" in statuses or "TOOL_ERROR" in statuses or "INVALID_RESPONSE" in statuses:
        return 502
    return 422
