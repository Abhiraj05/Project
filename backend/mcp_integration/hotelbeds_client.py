"""Authenticated, read-only Hotelbeds Activities API tools for trip planning."""

from __future__ import annotations

import hashlib
import os
import time
from datetime import date
from typing import Any
import logging
import re

import pycountry

import httpx
from dotenv import load_dotenv
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field, model_validator

from mcp_integration.config import settings
from mcp_integration.execution import request_id_context

load_dotenv()
logger = logging.getLogger(__name__)


class HotelbedsDestinationResolutionError(LookupError):
    """A destination could not be resolved from Hotelbeds' own catalogue."""

    error_category = "hotelbeds_destination_not_found"


class HotelbedsCountryUnresolved(HotelbedsDestinationResolutionError):
    error_category = "destination_country_unresolved"


class HotelbedsDestinationNotFound(HotelbedsDestinationResolutionError):
    error_category = "hotelbeds_destination_not_found"


class HotelbedsDestinationAmbiguous(HotelbedsDestinationResolutionError):
    error_category = "hotelbeds_destination_ambiguous"


class HotelbedsCatalogueInvalid(HotelbedsDestinationResolutionError):
    error_category = "hotelbeds_catalogue_invalid"


class ActivitySearchArgs(BaseModel):
    """Validate a bounded destination and date range for Hotelbeds activity search."""

    destination_code: str = Field(min_length=3, max_length=3, description="Hotelbeds destination code, such as BCN")
    from_date: date
    to_date: date
    page: int = Field(default=1, ge=1, le=100)
    items_per_page: int = Field(default=100, ge=1, le=100)
    language: str = Field(default="en", min_length=2, max_length=2)
    adults: int = Field(default=1, ge=1, le=9)
    segment_code: str | None = Field(default=None, min_length=1, max_length=12)

    @model_validator(mode="after")
    def validate_date_range(self) -> "ActivitySearchArgs":
        if self.to_date < self.from_date:
            raise ValueError("to_date must be on or after from_date")
        if (self.to_date - self.from_date).days > 31:
            raise ValueError("Activity search cannot exceed 32 calendar days")
        return self


class HotelbedsActivitiesClient:
    """Own the pooled Hotelbeds HTTP connection and expose activity search only."""

    def __init__(self) -> None:
        self._http: httpx.AsyncClient | None = None
        self._api_key = (
            os.getenv("HOTELBEDS_API_KEY")
            or os.getenv("HOTELBEDS_ACTIVITIES_API_KEY")
        )
        self._secret = (
            os.getenv("HOTELBEDS_SECRET")
            or os.getenv("HOTELBEDS_API_SECRET")
        )
        self._base_url = os.getenv("HOTELBEDS_BASE_URL", "").rstrip("/")
        self._language = os.getenv("HOTELBEDS_LANGUAGE", "en").lower()
        self._destination_cache: dict[str, tuple[str, str]] = {}

    @property
    def configured(self) -> bool:
        """Report whether all activity API credentials and its base URL are available."""
        return bool(self._api_key and self._secret and self._base_url)

    async def start(self) -> None:
        """Initialize a bounded reusable HTTP connection pool when configured."""
        if not self.configured:
            return
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=httpx.Timeout(settings.tool_timeout),
                limits=httpx.Limits(max_connections=settings.max_concurrent_calls),
                headers={"Accept": "application/json", "Content-Type": "application/json"},
            )

    def _headers(self) -> dict[str, str]:
        if not self._api_key or not self._secret:
            raise RuntimeError("Hotelbeds activities credentials are not configured")
        timestamp = str(int(time.time()))
        signature = hashlib.sha256(
            f"{self._api_key}{self._secret}{timestamp}".encode("utf-8")
        ).hexdigest()
        return {
            "Api-key": self._api_key,
            "X-Signature": signature,
            "Accept": "application/json",
        }

    @staticmethod
    def _normalize(value: Any) -> str:
        return re.sub(r"[^a-z0-9]+", "", str(value).casefold())

    @staticmethod
    def _find_collections(payload: Any, preferred: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                for key, value in node.items():
                    normalized = re.sub(r"[^a-z0-9]+", "", str(key).casefold())
                    if normalized == preferred and isinstance(value, list):
                        found.extend(item for item in value if isinstance(item, dict))
                    walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(payload)
        return found

    @staticmethod
    def country_code_for(value: str) -> str:
        """Resolve a country name or alpha-2 code using pycountry."""
        normalized = re.sub(r"[^a-z]+", " ", str(value).casefold()).strip()
        if re.fullmatch(r"[A-Z]{2}", str(value).upper()):
            country = pycountry.countries.get(alpha_2=str(value).upper())
        else:
            try:
                country = pycountry.countries.search_fuzzy(normalized.title())
            except LookupError:
                country = []
            country = country[0] if country else None
        if country is None:
            raise HotelbedsCountryUnresolved(f"Unknown country: {value}")
        return country.alpha_2

    async def resolve_destination_codes(
        self, destination: str, country_hint: str
    ) -> list[str]:
        """Resolve city or country input to verified Hotelbeds destination codes."""
        request_id = request_id_context.get()
        country_code = None
        catalogue = None
        exact: list[str] = []
        named_area: list[tuple[str, str]] = []
        logger.info(
            "Hotelbeds destination resolution started",
            extra={
                "request_id": request_id,
                "destination": destination,
                "country_hint": country_hint,
            },
        )
        try:
            country_code = self.country_code_for(country_hint)
            logger.info(
                "Hotelbeds destination country resolved",
                extra={"request_id": request_id, "country_code": country_code},
            )
            catalogue = await self._destination_catalogue(country_code)
            logger.info(
                "Hotelbeds destination catalogue loaded",
                extra={
                    "request_id": request_id,
                    "country_code": country_code,
                    "catalogue_result_count": len(catalogue),
                },
            )
            requested = self._normalize(destination)
            country = pycountry.countries.get(alpha_2=country_code)
            country_names = {
                self._normalize(getattr(country, field, ""))
                for field in ("name", "official_name", "common_name")
            }
            is_country_destination = requested in country_names or requested == country_code.casefold()
            if is_country_destination:
                codes = list(dict.fromkeys(code for code, _name in catalogue))
                if not codes:
                    raise LookupError(
                        "No supported Hotelbeds activity destinations were found for this country"
                    )
                selected_codes = codes[:50]
                logger.info(
                    "Hotelbeds destination resolution selected country destinations",
                    extra={
                        "request_id": request_id,
                        "selected_destination_codes": selected_codes,
                    },
                )
                return selected_codes

            exact = [
                code for code, name in catalogue
                if self._normalize(name) == requested
            ]
            named_area = [
                (code, name) for code, name in catalogue
                if requested and len(self._normalize(name)) > len(requested)
                and requested in self._normalize(name)
            ]
            exact_records = [
                {"destination_code": code, "catalogue_name": name}
                for code, name in catalogue
                if self._normalize(name) == requested
            ]
            logger.info(
                "Hotelbeds destination candidates evaluated",
                extra={
                    "request_id": request_id,
                    "destination_candidate_count": len(catalogue),
                    "destination_candidates": [
                        {"destination_code": code, "catalogue_name": name}
                        for code, name in catalogue
                    ],
                    "exact_match_count": len(exact),
                    "exact_match_candidates": exact_records,
                    "named_area_match_count": len(named_area),
                    "named_area_candidate_count": len(named_area),
                    "named_area_candidates": [
                        {"destination_code": code, "catalogue_name": name}
                        for code, name in named_area[:20]
                    ],
                },
            )
            if len(exact) == 1:
                logger.info(
                    "Hotelbeds destination resolution selected code",
                    extra={"request_id": request_id, "destination_code": exact[0]},
                )
                return exact
            if len(exact) > 1:
                raise HotelbedsDestinationAmbiguous(
                    f"Hotelbeds destination has multiple exact matches: {destination}"
                )
            # Hotelbeds sometimes stores a city as a uniquely named area, such as
            # "New York Area - NY". Accept only a single catalogue name containing
            # the complete normalized request; never synthesize a destination code.
            if len(named_area) == 1:
                logger.info(
                    "Hotelbeds destination resolution selected code",
                    extra={"request_id": request_id, "destination_code": named_area[0][0]},
                )
                return [named_area[0][0]]
            if len(named_area) > 1:
                raise HotelbedsDestinationAmbiguous(
                    f"Hotelbeds destination has multiple named-area matches: {destination}"
                )
            raise HotelbedsDestinationNotFound(
                f"Hotelbeds destination could not be resolved uniquely: {destination}"
            )
        except LookupError as exc:
            logger.warning(
                "Hotelbeds destination resolution rejected",
                extra={
                    "request_id": request_id,
                    "destination": destination,
                    "country_hint": country_hint,
                    "country_code": country_code,
                    "catalogue_result_count": len(catalogue) if catalogue is not None else None,
                    "exact_match_candidates": exact,
                    "named_area_candidate_count": len(named_area),
                    "named_area_candidates": [
                        {"destination_code": code, "catalogue_name": name}
                        for code, name in named_area[:20]
                    ],
                    "rejection_reason": str(exc)[:300],
                },
            )
            raise

    async def _destination_catalogue(
        self, country_code: str
    ) -> list[tuple[str, str]]:
        if self._http is None:
            await self.start()
        if self._http is None:
            raise RuntimeError("Hotelbeds activities integration is not configured")

        countries_path = f"/activity-content-api/3.0/countries/{self._language}"
        countries_response = await self._http.get(countries_path, headers=self._headers())
        logger.info(
            "Hotelbeds country catalogue response",
            extra={
                "request_id": request_id_context.get(),
                "endpoint_path": countries_path,
                "http_status": countries_response.status_code,
            },
        )
        countries_response.raise_for_status()
        try:
            countries_payload = countries_response.json()
        except (TypeError, ValueError) as exc:
            raise HotelbedsCatalogueInvalid("Hotelbeds country catalogue response was malformed") from exc
        countries = self._find_collections(countries_payload, "countries")
        if not countries and isinstance(countries_payload, list):
            countries = [item for item in countries_payload if isinstance(item, dict)]
        if not countries:
            raise HotelbedsCatalogueInvalid("Hotelbeds country catalogue response was invalid or empty")
        requested_country = pycountry.countries.get(alpha_2=country_code)
        requested_names = {
            self._normalize(getattr(requested_country, field, ""))
            for field in ("name", "official_name", "common_name")
        }
        matched_country_codes = []
        for row in countries:
            provider_code = str(
                row.get("code") or row.get("countryCode") or row.get("isoCode") or ""
            ).upper()
            provider_name = self._normalize(row.get("name", ""))
            if provider_code == country_code or provider_name in requested_names:
                if provider_code:
                    matched_country_codes.append(provider_code)
        if not matched_country_codes:
            logger.warning(
                "Hotelbeds country was not found in country catalogue",
                extra={
                    "request_id": request_id_context.get(),
                    "country_code": country_code,
                    "country_found": False,
                    "country_catalogue_count": len(countries),
                },
            )
            raise HotelbedsDestinationNotFound(
                f"Country code {country_code} is not present in the Hotelbeds catalogue"
            )

        matched_country_codes = list(dict.fromkeys(matched_country_codes))
        if len(matched_country_codes) != 1:
            raise HotelbedsCatalogueInvalid(
                f"Hotelbeds country catalogue has multiple records for {country_code}"
            )
        provider_country_code = matched_country_codes[0]
        logger.info(
            "Hotelbeds country found in country catalogue",
            extra={
                "request_id": request_id_context.get(),
                "country_code": country_code,
                "hotelbeds_country_code": provider_country_code,
                "country_found": True,
                "country_catalogue_count": len(countries),
            },
        )

        destinations_path = (
            f"/activity-content-api/3.0/destinations/{self._language}/{provider_country_code}"
        )
        response = await self._http.get(destinations_path, headers=self._headers())
        logger.info(
            "Hotelbeds destination catalogue response",
            extra={
                "request_id": request_id_context.get(),
                "country_code": country_code,
                "hotelbeds_country_code": provider_country_code,
                "endpoint_path": destinations_path,
                "http_status": response.status_code,
            },
        )
        response.raise_for_status()
        try:
            payload = response.json()
        except (TypeError, ValueError) as exc:
            raise HotelbedsCatalogueInvalid("Hotelbeds destination catalogue response was malformed") from exc
        rows = self._find_collections(payload, "destinations")
        if not rows:
            rows = [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []
        catalogue: list[tuple[str, str]] = []
        for row in rows:
            code = row.get("code") or row.get("destination") or row.get("destinationCode")
            name = row.get("name") or row.get("description") or row.get("destinationName")
            if code is not None and name is not None:
                catalogue.append((str(code).upper(), str(name)))
        logger.info(
            "Hotelbeds destination catalogue parsed",
            extra={
                "request_id": request_id_context.get(),
                "country_code": country_code,
                "hotelbeds_country_code": provider_country_code,
                "destination_record_count": len(catalogue),
            },
        )
        if not catalogue:
            raise HotelbedsCatalogueInvalid(
                "Hotelbeds destination catalogue response was empty or malformed"
            )
        return catalogue

    async def resolve_destination(self, destination: str, country_code: str) -> str:
        """Resolve a city name to a catalogue destination code from Hotelbeds content."""
        country_code = self.country_code_for(country_code)
        cache_key = f"{country_code}:{self._normalize(destination)}"
        cached = self._destination_cache.get(cache_key)
        if cached:
            return cached[0]
        requested = self._normalize(destination)
        candidates = await self._destination_catalogue(country_code)

        exact = [
            (code, name) for code, name in candidates
            if self._normalize(name) == requested
        ]
        if len(exact) == 1:
            resolved = (exact[0][0], exact[0][1])
            self._destination_cache[cache_key] = resolved
            logger.info("Hotelbeds destination resolved successfully.")
            return resolved[0]
        if not candidates:
            raise LookupError("Hotelbeds destination catalogue returned no usable destinations")
        raise LookupError(
            f"Hotelbeds destination could not be resolved uniquely: {destination}"
        )

    async def resolve_interest_segment(self, interests: list[str]) -> str | None:
        """Return a matching segment code only when the authenticated catalogue confirms it."""
        wanted = []
        for interest in interests:
            normalized = self._normalize(interest)
            if normalized == "adventure":
                wanted.append("outdooractivitiesadventure")
            elif normalized in {"culture", "history"}:
                wanted.append("artculture")
            elif normalized in {"food", "culinary"}:
                wanted.append("gastronomynightlife")
            elif normalized in {"nature", "wildlife"}:
                wanted.append("zooaquariumnature")
        if not wanted:
            return None
        if self._http is None:
            await self.start()
        if self._http is None:
            return None
        try:
            response = await self._http.get(
                f"/activity-content-api/3.0/segments/{self._language}",
                headers=self._headers(),
            )
            response.raise_for_status()
            groups = response.json().get("segmentationGroups", [])
        except Exception as exc:
            logger.info("Hotelbeds interest segment catalogue unavailable: type=%s", type(exc).__name__)
            return None
        for group in groups if isinstance(groups, list) else []:
            segments = group.get("segments", []) if isinstance(group, dict) else []
            for segment in segments if isinstance(segments, list) else []:
                if not isinstance(segment, dict):
                    continue
                name = self._normalize(segment.get("name", ""))
                if any(target in name for target in wanted) and segment.get("code") is not None:
                    return str(segment["code"])
        return None

    async def close(self) -> None:
        """Close the pooled HTTP connection during application shutdown."""
        client, self._http = self._http, None
        if client is not None:
            await client.aclose()

    def get_tools(self) -> list[StructuredTool]:
        """Build read-only activity search tools for the shared guarded tool registry."""
        if not self.configured:
            return []
        return [
            StructuredTool(
                name="search_activities",
                description=(
                    "Search real Hotelbeds activities by destination code and travel dates. "
                    "Returns activity candidates and starting prices; passenger availability is not confirmed."
                ),
                args_schema=ActivitySearchArgs,
                coroutine=self.search_activities,
            )
        ]

    async def search_activities(self, **arguments: Any) -> dict[str, Any]:
        """Search Hotelbeds activities using a signed read-only date-range request."""
        if self._http is None:
            await self.start()
        if self._http is None or not self._api_key or not self._secret:
            raise RuntimeError("Hotelbeds activities integration is not configured")

        request = ActivitySearchArgs.model_validate(arguments)
        timestamp = str(int(time.time()))
        signature = hashlib.sha256(
            f"{self._api_key}{self._secret}{timestamp}".encode("utf-8")
        ).hexdigest()
        filter_items = [{"type": "destination", "value": request.destination_code.upper()}]
        if request.segment_code:
            filter_items.append({"type": "segment", "value": request.segment_code})
        payload = {
            "filters": [{"searchFilterItems": filter_items}],
            "from": request.from_date.isoformat(),
            "to": request.to_date.isoformat(),
            "language": request.language,
            "pagination": {
                "itemsPerPage": request.items_per_page,
                "page": request.page,
            },
            "order": "DEFAULT",
        }
        response = await self._http.post(
            "/activity-api/3.0/activities",
            json=payload,
            headers={"Api-key": self._api_key, "X-Signature": signature},
        )
        logger.info(
            "Hotelbeds activity search completed: destination_code=%s http_status=%s",
            request.destination_code.upper(), response.status_code,
        )
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict):
            pagination = payload.get("pagination")
            activities = payload.get("activities")
            logger.info(
                "Hotelbeds activity response: destination_code=%s total_items=%s raw_activities=%s",
                request.destination_code.upper(),
                pagination.get("totalItems") if isinstance(pagination, dict) else None,
                len(activities) if isinstance(activities, list) else None,
            )
        return payload


hotelbeds_activities = HotelbedsActivitiesClient()
