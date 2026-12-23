"""One trip-level Hotelbeds Search call per page, with provider-backed date mapping."""

from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field, model_validator

from mcp_integration.runtime import mcp_runtime
from mcp_integration.hotelbeds_client import hotelbeds_activities
from mcp_integration.execution import request_id_context

logger = logging.getLogger(__name__)


class DailyActivitySearchArgs(BaseModel):
    destination: str = Field(min_length=2, max_length=100)
    country_hint: str = Field(
        default="", max_length=100,
        description="Internally resolved destination country code; callers may omit it",
    )
    dates: list[date] = Field(min_length=1, max_length=31)
    interests: list[str] = Field(default_factory=list, max_length=6)
    daily_budgets_inr: list[int] = Field(min_length=1, max_length=31)
    adults: int = Field(default=1, ge=1, le=9)

    @model_validator(mode="after")
    def validate_dates_and_budgets(self):
        if len(self.dates) != len(self.daily_budgets_inr):
            raise ValueError("Provide exactly one daily budget for each date")
        if self.dates != sorted(set(self.dates)):
            raise ValueError("Activity search dates must be unique and chronological")
        if any(amount < 0 for amount in self.daily_budgets_inr):
            raise ValueError("Daily activity budgets cannot be negative")
        return self


def _decode_content(content: Any) -> Any:
    if isinstance(content, list) and len(content) == 1:
        block = content[0]
        text = block.get("text") if isinstance(block, dict) else getattr(block, "text", None)
        if isinstance(text, str):
            content = text
    if isinstance(content, str):
        try:
            return json.loads(content)
        except (TypeError, ValueError):
            return content
    return content


def _normalized_key(value: Any) -> str:
    return "".join(character for character in str(value).casefold() if character.isalnum())


def _activities(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    for key, value in payload.items():
        if _normalized_key(key) == "activities" and isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _activity_destination_codes(activity: dict[str, Any]) -> set[str]:
    """Collect explicit Hotelbeds destination codes attached to a product."""
    codes: set[str] = set()

    def walk(node: Any, parent: str = "") -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                normalized = _normalized_key(key)
                if normalized in {"node", "destinationcode"} and value not in (None, ""):
                    codes.add(str(value).upper())
                elif normalized == "code" and parent in {"destination", "destinations"} and value:
                    codes.add(str(value).upper())
                walk(value, normalized)
        elif isinstance(node, list):
            for child in node:
                walk(child, parent)

    walk(activity)
    return codes


def _first_nested(node: Any, keys: set[str]) -> Any:
    if isinstance(node, dict):
        for key, value in node.items():
            if _normalized_key(key) in keys and value not in (None, "", [], {}):
                return value
        for value in node.values():
            found = _first_nested(value, keys)
            if found not in (None, "", [], {}):
                return found
    elif isinstance(node, list):
        for value in node:
            found = _first_nested(value, keys)
            if found not in (None, "", [], {}):
                return found
    return None


def _duration_days(value: Any) -> float | None:
    """Parse Hotelbeds modality duration without assuming every payload is scalar.

    The Availability API documents modality duration in days. Some provider
    responses represent this as a number while detailed responses can wrap a
    value and metric in an object. Unknown duration is retained as unknown; it
    must not crash the whole date search.
    """
    if isinstance(value, dict):
        metric = str(value.get("metric") or "DAY").strip().casefold()
        if metric not in {"day", "days", "d"}:
            return None
        value = value.get("value")
    try:
        duration = float(value)
    except (TypeError, ValueError):
        return None
    if not __import__("math").isfinite(duration) or duration < 0:
        return None
    return duration


def _activity_party_total(activity: dict[str, Any]) -> tuple[float | None, str | None, str | None]:
    """Use the provider total for a selected passenger distribution, never amountsFrom."""
    modalities = activity.get("modalities")
    if not isinstance(modalities, list) or not modalities:
        return None, None, None
    totals: list[tuple[float, str | None, str | None]] = []
    for modality in modalities:
        if not isinstance(modality, dict):
            continue
        rates = modality.get("rates")
        if not isinstance(rates, list):
            continue
        for rate in rates:
            details = rate.get("rateDetails") if isinstance(rate, dict) else None
            if isinstance(details, list):
                detail_rows = details
            elif isinstance(details, dict):
                detail_rows = [details]
            else:
                detail_rows = []
            for detail in detail_rows:
                total = detail.get("totalAmount") if isinstance(detail, dict) else None
                if isinstance(total, dict):
                    amount = total.get("amount")
                    try:
                        amount = float(amount)
                    except (TypeError, ValueError):
                        continue
                    if amount < 0 or not __import__("math").isfinite(amount):
                        continue
                    currency = activity.get("currency") or activity.get("currencyCode") or activity.get("currencyName")
                    currency = str(currency).upper() if isinstance(currency, str) and len(currency) == 3 else None
                    totals.append((amount, currency, modality.get("amountUnitType")))
    distinct = {(amount, currency, unit) for amount, currency, unit in totals}
    if len(distinct) != 1:
        return None, None, None
    return next(iter(distinct))


def _normalize_activity(activity: dict[str, Any], requested_codes: set[str]) -> dict[str, Any] | None:
    destination_codes = _activity_destination_codes(activity)
    if destination_codes and not destination_codes.issubset(requested_codes):
        return None
    identifier = activity.get("activityCode") or activity.get("activitycode")
    if identifier is None:
        identifier = _first_nested(activity, {"id", "code"})
    content = activity.get("content")
    name = content.get("name") if isinstance(content, dict) else None
    if not isinstance(name, str) or not name.strip():
        name = activity.get("activityName") or _first_nested(activity, {"activityname", "title", "name"})
    if identifier is None or not isinstance(name, str) or not name.strip():
        return None
    modalities = activity.get("modalities")
    provider_data = activity
    if isinstance(modalities, list):
        parsed = [
            (row, _duration_days(row.get("duration")))
            for row in modalities if isinstance(row, dict)
        ]
        known_durations = [duration for _row, duration in parsed if duration is not None]
        if known_durations:
            # Keep modalities with duration ≤ 1 day or unknown duration
            one_day_modalities = [
                row for row, duration in parsed if duration is None or duration <= 1
            ]
            # Reject only if ALL modalities have known duration > 1 day
            # Accept if at least one has duration ≤ 1 OR unknown duration
            has_valid_modality = any(
                duration is None or duration <= 1
                for _row, duration in parsed
            )
            if not has_valid_modality:
                # All modalities are confirmed multi-day, reject
                return None
            if one_day_modalities:
                provider_data = {**activity, "modalities": one_day_modalities}
    starting_price, currency = _activity_starting_price(activity)
    modalities = provider_data.get("modalities")
    modality = next((row for row in modalities if isinstance(row, dict)), None) if isinstance(modalities, list) else None
    summary = content.get("summary") if isinstance(content, dict) else None
    if not isinstance(summary, str) and isinstance(content, dict):
        summary = content.get("description")
    return {
        "id": str(identifier),
        "name": name.strip(),
        "summary": summary.strip()[:500] if isinstance(summary, str) and summary.strip() else None,
        "price": None,
        "starting_price": starting_price,
        "price_status": "starting_price" if starting_price is not None else "unavailable",
        "currency": str(currency) if currency is not None else None,
        "amount_unit_type": str(modality.get("amountUnitType")) if modality and modality.get("amountUnitType") else None,
        "modality_code": str(modality.get("code")) if modality and modality.get("code") is not None else None,
        "modality_name": str(modality.get("name")) if modality and modality.get("name") is not None else None,
        "duration": modality.get("duration") if modality else None,
        "destination_code": next(iter(destination_codes), None),
        "availability_status": "MISSING_PASSENGER_AGES",
        "provider_data": provider_data,
    }


def _total_items(payload: dict[str, Any]) -> int | None:
    for key, value in payload.items():
        if _normalized_key(key) in {"totalitems", "total"}:
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    pagination = payload.get("pagination")
    if isinstance(pagination, dict):
        for key, value in pagination.items():
            if _normalized_key(key) in {"totalitems", "total"}:
                try:
                    return int(value)
                except (TypeError, ValueError):
                    return None
    return None


def _activity_starting_price(activity: dict[str, Any]) -> tuple[float | None, str | None]:
    """Read Hotelbeds' amountsFrom only as a starting price, never as a party total."""
    values: list[float] = []
    modalities = activity.get("modalities")
    rows = modalities if isinstance(modalities, list) else []
    amount_sources = []
    for modality in rows:
        amounts = modality.get("amountsFrom") if isinstance(modality, dict) else None
        amount_rows = amounts if isinstance(amounts, list) else [amounts]
        amount_sources.extend(amount_rows)
    if not amount_sources:
        top_level_amounts = activity.get("amountsFrom")
        amount_sources.extend(top_level_amounts if isinstance(top_level_amounts, list) else [top_level_amounts])
    for amount_row in amount_sources:
        value = amount_row.get("amount") if isinstance(amount_row, dict) else None
        try:
            amount = float(value)
        except (TypeError, ValueError):
            continue
        if __import__("math").isfinite(amount) and amount >= 0:
            values.append(amount)
    raw_currency = activity.get("currency") or activity.get("currencyCode") or activity.get("currencyName")
    currency = str(raw_currency).upper() if isinstance(raw_currency, str) and len(raw_currency) == 3 else None
    return (min(values) if values else None), currency


_WEEKDAY_NUMBERS = {
    "monday": 0, "mon": 0, "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2, "thursday": 3, "thu": 3, "thur": 3,
    "thurs": 3, "friday": 4, "fri": 4, "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}


def _activity_operational_dates(activity: dict[str, Any], requested_dates: list[date]) -> list[date]:
    """Filter requested days by Hotelbeds operationDays/operationDates when returned."""
    weekday_codes: set[int] = set()
    operation_ranges: list[tuple[date, date]] = []
    saw_schedule = False

    def parse_day(value: Any) -> int | None:
        if isinstance(value, bool):
            return None
        text = str(value).strip().casefold()
        if text in _WEEKDAY_NUMBERS:
            return _WEEKDAY_NUMBERS[text]
        if text.isdigit():
            number = int(text)
            # Hotelbeds day codes use ISO weekday numbering in some responses.
            if 1 <= number <= 7:
                return number - 1
            if number == 0:
                return 0
        return None

    def collect_days(value: Any) -> None:
        if isinstance(value, dict):
            matched = False
            for field in ("code", "name"):
                parsed = parse_day(value.get(field))
                if parsed is not None:
                    weekday_codes.add(parsed)
                    matched = True
            if not matched:
                for child in value.values():
                    collect_days(child)
        elif isinstance(value, list):
            for child in value:
                collect_days(child)
        else:
            parsed = parse_day(value)
            if parsed is not None:
                weekday_codes.add(parsed)

    def walk(node: Any, key_name: str = "") -> None:
        nonlocal saw_schedule
        if isinstance(node, dict):
            normalized_key = _normalized_key(key_name)
            if normalized_key == "operationdays":
                saw_schedule = True
                collect_days(node)
            if normalized_key == "operationdates":
                date_rows = node if isinstance(node, list) else [node]
                for row in date_rows:
                    if not isinstance(row, dict):
                        continue
                    try:
                        start = date.fromisoformat(str(row.get("from")))
                        end = date.fromisoformat(str(row.get("to") or row.get("from")))
                    except (TypeError, ValueError):
                        continue
                    if end >= start:
                        operation_ranges.append((start, end))
                        saw_schedule = True
            for child_key, child in node.items():
                walk(child, str(child_key))
        elif isinstance(node, list):
            for child in node:
                walk(child, key_name)

    walk(activity)
    if not saw_schedule or (not weekday_codes and not operation_ranges):
        return []
    supported = []
    for day in requested_dates:
        weekday_matches = not weekday_codes or day.weekday() in weekday_codes
        date_matches = not operation_ranges or any(start <= day <= end for start, end in operation_ranges)
        if weekday_matches and date_matches:
            supported.append(day)
    return supported


async def search_daily_activities(
    destination: str,
    dates: list[date],
    interests: list[str] | None = None,
    daily_budgets_inr: list[int] | None = None,
    country_hint: str | None = None,
    adults: int = 1,
) -> str:
    request = DailyActivitySearchArgs.model_validate({
        "destination": destination,
        "country_hint": country_hint or "",
        "dates": dates,
        "interests": interests or [],
        "daily_budgets_inr": daily_budgets_inr or [],
        "adults": adults,
    })
    search_call_count = 0

    def failure_payload(
        provider_status: str,
        error_category: str,
        *,
        http_status: int | None = None,
        retry_after: Any = None,
        error_type: str | None = None,
    ) -> str:
        return json.dumps({
            "trip_start_date": request.dates[0].isoformat(),
            "trip_end_date": request.dates[-1].isoformat(),
            "search_call_count": search_call_count,
            "provider_status": provider_status,
            "availability_status": "MISSING_PASSENGER_AGES",
            "daily_activity_results": [
                {
                    "date": day.isoformat(),
                    "daily_budget_inr": budget,
                    "status": "unavailable",
                    "error_category": error_category,
                    **({"http_status": http_status} if http_status is not None else {}),
                    **({"retry_after": str(retry_after)} if retry_after is not None else {}),
                    **({"error_type": error_type} if error_type else {}),
                }
                for day, budget in zip(request.dates, request.daily_budgets_inr)
            ],
        })

    try:
        destination_codes = await hotelbeds_activities.resolve_destination_codes(
            request.destination, request.country_hint
        )
        segment_code = await hotelbeds_activities.resolve_interest_segment(request.interests)
    except Exception as exc:
        error_category = getattr(exc, "error_category", None)
        if not error_category:
            name = type(exc).__name__.casefold()
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None) or getattr(exc, "status_code", None)
            if status_code == 401:
                error_category = "hotelbeds_authentication_failure"
            elif status_code == 403:
                error_category = "AccountPermissionDenied"
            elif isinstance(exc, TimeoutError) or "timeout" in name:
                error_category = "hotelbeds_timeout"
            elif "connect" in name or "network" in name:
                error_category = "hotelbeds_network_failure"
            else:
                error_category = "hotelbeds_destination_resolution_failure"
        logger.warning(
            "Hotelbeds destination resolution failed before activity API invocation",
            extra={
                "request_id": request_id_context.get(),
                "error_type": type(exc).__name__,
                "error_category": error_category,
                "hotelbeds_activity_api_invoked": False,
                "search_call_count": 0,
            },
        )
        return failure_payload(str(error_category).upper(), str(error_category), error_type=type(exc).__name__)

    payloads: list[tuple[str, dict[str, Any]]] = []
    provider_total_items = 0
    pagination_complete = True
    for destination_code in destination_codes:
        for page in range(1, 101):
            arguments = {
                "destination_code": destination_code,
                "from_date": request.dates[0],
                "to_date": request.dates[-1],
                "page": page,
                "items_per_page": 100,
                **({"segment_code": segment_code} if segment_code else {}),
            }
            search_call_count += 1
            try:
                response = await mcp_runtime.call_tool("hotelbeds__search_activities", arguments)
                payload = _decode_content(response.content)
            except Exception as exc:
                response = getattr(exc, "response", None)
                status_code = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
                headers = getattr(exc, "headers", None) or getattr(response, "headers", None) or {}
                name = type(exc).__name__.casefold()
                if status_code == 401:
                    error_category = "hotelbeds_authentication_failure"
                elif status_code == 403:
                    error_category = "AccountPermissionDenied"
                elif status_code == 429:
                    error_category = "ProviderRateLimit"
                elif status_code == 400:
                    error_category = "invalid_request_arguments"
                elif isinstance(exc, TimeoutError) or "timeout" in name:
                    error_category = "hotelbeds_timeout"
                elif "connect" in name or "network" in name:
                    error_category = "hotelbeds_network_failure"
                else:
                    error_category = "hotelbeds_provider_api_failure"
                return failure_payload(
                    "TOOL_ERROR", error_category, http_status=status_code,
                    retry_after=headers.get("Retry-After"), error_type=type(exc).__name__,
                )

            if isinstance(payload, dict) and str(payload.get("status", "")).casefold() == "error":
                error_category = str(payload.get("error_category") or "hotelbeds_provider_api_failure")
                http_status = payload.get("http_status")
                if http_status == 401:
                    error_category = "hotelbeds_authentication_failure"
                elif http_status == 403:
                    error_category = "AccountPermissionDenied"
                elif http_status == 429:
                    error_category = "ProviderRateLimit"
                elif http_status == 400:
                    error_category = "invalid_request_arguments"
                return failure_payload("TOOL_ERROR", error_category, http_status=http_status)
            if not isinstance(payload, dict) or not isinstance(payload.get("activities"), list):
                return failure_payload("INVALID_RESPONSE", "malformed_provider_response")
            errors = payload.get("errors")
            if isinstance(errors, list) and errors:
                first_error = errors[0] if isinstance(errors[0], dict) else {}
                error_code = str(first_error.get("code", "")).casefold()
                category = "invalid_request_arguments" if "argument" in error_code or "request" in error_code else "hotelbeds_provider_api_failure"
                return failure_payload("TOOL_ERROR", category)
            total_items = _total_items(payload)
            if total_items is None:
                return failure_payload("INVALID_RESPONSE", "malformed_pagination_metadata")
            if total_items > 0 and not payload["activities"]:
                return failure_payload("INVALID_RESPONSE", "activities_missing_for_positive_total")
            if page == 1:
                provider_total_items += total_items
            payloads.append((destination_code, payload))
            if page * 100 >= total_items:
                break
        else:
            pagination_complete = False

    normalized_candidates: dict[str, dict[str, Any]] = {}
    candidates_by_date: dict[date, list[dict[str, Any]]] = {day: [] for day in request.dates}
    for destination_code, payload in payloads:
        for activity in _activities(payload):
            normalized = _normalize_activity(activity, {destination_code})
            if normalized is None:
                continue
            operational_dates = _activity_operational_dates(activity, request.dates)
            normalized["operational_dates"] = [day.isoformat() for day in operational_dates]
            normalized_candidates.setdefault(normalized["id"], normalized)
            for day in operational_dates:
                day_candidates = candidates_by_date[day]
                if len(day_candidates) < 12 and all(row["id"] != normalized["id"] for row in day_candidates):
                    day_candidates.append(normalized)

    daily_results = []
    for day, budget in zip(request.dates, request.daily_budgets_inr):
        activities = candidates_by_date[day]
        daily_results.append({
            "date": day.isoformat(),
            "daily_budget_inr": budget,
            "status": "success" if activities else "no_results",
            "availability_status": "MISSING_PASSENGER_AGES",
            **({"result": {"activities": activities}} if activities else {
                "error_category": "no_operational_activities_for_date"
            }),
        })

    if provider_total_items == 0:
        provider_status = "NO_RESULTS"
    elif normalized_candidates:
        provider_status = "SUCCESS" if pagination_complete else "PARTIAL_RESULTS"
    else:
        provider_status = "INVALID_RESPONSE"
        for row in daily_results:
            if row["status"] == "no_results":
                row["status"] = "unavailable"
                row["error_category"] = "no_usable_operational_date_data"
    return json.dumps({
        "trip_start_date": request.dates[0].isoformat(),
        "trip_end_date": request.dates[-1].isoformat(),
        "search_call_count": search_call_count,
        "page_size": 100,
        "provider_total_items": provider_total_items,
        "provider_status": provider_status,
        "pagination_complete": pagination_complete,
        "availability_status": "MISSING_PASSENGER_AGES",
        "availability_note": (
            "Passenger ages are not present in the trip request. Hotelbeds Search results are candidates "
            "with starting prices; passenger-specific availability and total prices were not checked."
        ),
        "unassigned_activity_candidate_count": sum(
            1 for candidate in normalized_candidates.values() if not candidate["operational_dates"]
        ),
        "daily_activity_results": daily_results,
    })

def get_daily_activity_tool() -> StructuredTool:
    return StructuredTool(
        name="search_daily_activities",
        description=(
            "Search Hotelbeds once across the supplied trip date range. "
            "Provide natural-language destination and country_hint; the application resolves the country "
            "internally and uses only a destination code returned by Hotelbeds' own catalogue. "
            "Search gives candidates and starting prices, not passenger-specific confirmed availability."
        ),
        args_schema=DailyActivitySearchArgs,
        coroutine=search_daily_activities,
    )
