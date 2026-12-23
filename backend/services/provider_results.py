"""Parse and normalize compact MCP results before they reach Gemini."""

from __future__ import annotations

import json
import math
import re
from typing import Any

from schemas.provider_results import NormalizedProviderRecord, NormalizedProviderResult

_ID_KEYS = {"id", "providerid", "provider_id", "placeid", "place_id", "hotelid", "hotel_id", "tourid", "tour_id", "flightid", "flight_id", "ignav_id", "ignavid", "reference", "ref"}
_NAME_KEYS = {"name", "title", "hotelname", "hotel_name", "activityname", "activity_name", "restaurantname", "restaurant_name"}
_LOCATION_KEYS = {"location", "address", "city", "cityname", "city_name", "destination", "country", "locality", "formatted"}
_PRICE_KEYS = {"price", "amount", "fare", "total", "totalprice", "total_price", "value", "retailrate", "retail_rate"}
_CURRENCY_KEYS = {"currency", "currencycode", "currency_code"}


def _key(value: Any) -> str:
    return re.sub(r"[^a-z0-9_]", "", str(value).casefold())


def _decode_content(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return None
    if isinstance(value, list):
        decoded = []
        for block in value:
            if isinstance(block, dict):
                text = block.get("text")
            else:
                text = getattr(block, "text", None)
            if isinstance(text, str):
                try:
                    decoded.append(json.loads(text))
                except (TypeError, ValueError):
                    decoded.append(text)
            else:
                decoded.append(block)
        return decoded
    return value


def _first_value(item: dict[str, Any], keys: set[str]) -> Any:
    for key, value in item.items():
        if _key(key) in keys and value not in (None, "", [], {}):
            return value
    return None


def _compact_detail(value: Any, depth: int = 0) -> Any:
    if depth >= 5:
        return None
    if isinstance(value, str):
        return value[:300]
    if isinstance(value, dict):
        return {
            str(key)[:80]: compact
            for key, child in list(value.items())[:20]
            if (compact := _compact_detail(child, depth + 1)) not in (None, {}, [])
        }
    if isinstance(value, list):
        return [compact for child in value[:5]
                if (compact := _compact_detail(child, depth + 1)) not in (None, {}, [])]
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return str(value)[:300]


def _as_amount(value: Any) -> float | None:
    if isinstance(value, list):
        amounts = [_as_amount(item) for item in value]
        return next((amount for amount in amounts if amount is not None), None)
    if isinstance(value, dict):
        value = _first_value(value, {"amount", "value", "total", "price", "fare"})
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        raise ValueError("Provider returned an invalid negative or non-finite price")
    return number


def _nested_currency(value: Any) -> Any:
    if isinstance(value, dict):
        direct = _first_value(value, _CURRENCY_KEYS)
        if direct is not None:
            return direct
        for child in value.values():
            currency = _nested_currency(child)
            if currency is not None:
                return currency
    elif isinstance(value, list):
        for child in value:
            currency = _nested_currency(child)
            if currency is not None:
                return currency
    return None


def _candidate_records(value: Any):
    if isinstance(value, dict):
        identifier = _first_value(value, _ID_KEYS)
        if identifier is None:
            for key, child in value.items():
                if _key(key) in {"hotelids", "placeids", "tourids", "activityids"} and isinstance(child, list):
                    for list_id in child:
                        if list_id not in (None, ""):
                            yield {"provider_id": str(list_id)}
        name = _first_value(value, _NAME_KEYS)
        if identifier is not None or name is not None:
            yield value
        elif any(
            _key(key) in {"legs", "segments", "flights", "itinerary", "itineraries"}
            for key in value
        ) and any(_key(key) in _PRICE_KEYS for key in value):
            yield value
        for child in value.values():
            yield from _candidate_records(child)
    elif isinstance(value, list):
        for child in value:
            yield from _candidate_records(child)


def _record(item: dict[str, Any]) -> NormalizedProviderRecord:
    identifier = _first_value(item, _ID_KEYS)
    name = _first_value(item, _NAME_KEYS)
    location = _first_value(item, _LOCATION_KEYS)
    latitude = _first_value(item, {"lat", "latitude"})
    longitude = _first_value(item, {"lon", "lng", "longitude"})
    price_value = _first_value(item, _PRICE_KEYS)
    currency = _first_value(item, _CURRENCY_KEYS)
    amount = _as_amount(price_value)
    if amount is None:
        amount = _as_amount(_first_value(item, {"amount", "fare", "totalprice", "total_price"}))
    if currency is None and isinstance(price_value, (dict, list)):
        currency = _nested_currency(price_value)

    relevant_details = {
        str(key): _compact_detail(child)
        for key, child in item.items()
        if any(term in _key(key) for term in (
            "leg", "segment", "airline", "carrier", "depart", "arrival",
            "duration", "rating", "category", "facility", "amenity", "time",
        ))
    }
    return NormalizedProviderRecord(
        provider_id=str(identifier)[:512] if identifier is not None else None,
        name=str(name)[:200] if name is not None else None,
        location=str(location)[:300] if location is not None else None,
        latitude=latitude if isinstance(latitude, (int, float)) else None,
        longitude=longitude if isinstance(longitude, (int, float)) else None,
        amount=amount,
        currency=str(currency)[:3] if currency is not None and len(str(currency)) == 3 else None,
        date=str(_first_value(item, {"date", "activitydate", "departuredate", "checkin"}))[:40]
        if _first_value(item, {"date", "activitydate", "departuredate", "checkin"}) is not None else None,
        availability=str(_first_value(item, {"availability", "status"}))[:80]
        if _first_value(item, {"availability", "status"}) is not None else None,
        details=relevant_details,
    )


def normalize_provider_result(row: dict[str, Any]) -> NormalizedProviderResult:
    tool = str(row.get("tool", "unknown"))
    provider = "hotelbeds" if tool == "search_daily_activities" else (
        tool.split("__", 1)[0] if "__" in tool else "local"
    )
    status = row.get("status", "success")
    data = _decode_content(row.get("result"))
    error_category = row.get("error_category")

    if status in {"unavailable", "rejected", "skipped"}:
        return NormalizedProviderResult(
            tool=tool, provider=provider, status="error",
            arguments=row.get("arguments", {}),
            error_category=str(error_category or status),
        )
    if data is None:
        return NormalizedProviderResult(
            tool=tool, provider=provider, status="malformed",
            arguments=row.get("arguments", {}), error_category="invalid_json"
        )
    if isinstance(data, dict) and str(data.get("status", "")).casefold() == "error":
        return NormalizedProviderResult(
            tool=tool, provider=provider, status="error",
            arguments=row.get("arguments", {}),
            error_category=str(data.get("error_category", "provider_error")),
        )
    if data in ({}, [], ""):
        return NormalizedProviderResult(
            tool=tool, provider=provider, status="empty", arguments=row.get("arguments", {})
        )

    records: list[NormalizedProviderRecord] = []
    seen: set[tuple[str | None, str | None]] = set()
    try:
        for item in _candidate_records(data):
            record = _record(item)
            key = (record.provider_id, record.name)
            if key not in seen:
                records.append(record)
                seen.add(key)
    except (TypeError, ValueError):
        return NormalizedProviderResult(
            tool=tool, provider=provider, status="malformed",
            arguments=row.get("arguments", {}), error_category="invalid_provider_field",
        )
    return NormalizedProviderResult(
        tool=tool,
        provider=provider,
        status="success",
        arguments=row.get("arguments", {}),
        records=records,
        data=data,
    )


def collect_provider_ids(result: NormalizedProviderResult) -> set[str]:
    ids = {record.provider_id for record in result.records if record.provider_id}

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if _key(key) in _ID_KEYS and child not in (None, ""):
                    ids.add(str(child))
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(result.data)
    return ids
