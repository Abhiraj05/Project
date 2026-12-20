"""Authenticated, read-only Hotelbeds Activities API tools for trip planning."""

from __future__ import annotations

import hashlib
import os
import time
from datetime import date
from typing import Any

import httpx
from dotenv import load_dotenv
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field, model_validator

from mcp_integration.config import settings

load_dotenv()


class ActivitySearchArgs(BaseModel):
    """Validate a bounded destination and date range for Hotelbeds activity search."""

    destination_code: str = Field(min_length=3, max_length=3, description="Hotelbeds destination code, such as BCN")
    from_date: date
    to_date: date
    page: int = Field(default=1, ge=1, le=100)
    items_per_page: int = Field(default=10, ge=1, le=100)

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
        self._api_key = os.getenv("HOTELBEDS_ACTIVITIES_API_KEY")
        self._secret = os.getenv("HOTELBEDS_API_SECRET")
        self._base_url = os.getenv("HOTELBEDS_BASE_URL", "").rstrip("/")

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
                    "Returns provider prices with their original currency; this tool does not book."
                ),
                args_schema=ActivitySearchArgs,
                coroutine=self.search_activities,
            )
        ]

    async def search_activities(self, **arguments: Any) -> dict[str, Any]:
        """Search Hotelbeds activities using a signed read-only availability request."""
        if self._http is None:
            await self.start()
        if self._http is None or not self._api_key or not self._secret:
            raise RuntimeError("Hotelbeds activities integration is not configured")

        request = ActivitySearchArgs.model_validate(arguments)
        timestamp = str(int(time.time()))
        signature = hashlib.sha256(
            f"{self._api_key}{self._secret}{timestamp}".encode("utf-8")
        ).hexdigest()
        payload = {
            "filters": [{
                "searchFilterItems": [{
                    "type": "destination",
                    "value": request.destination_code.upper(),
                }]
            }],
            "from": request.from_date.isoformat(),
            "to": request.to_date.isoformat(),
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
        response.raise_for_status()
        return response.json()


hotelbeds_activities = HotelbedsActivitiesClient()
