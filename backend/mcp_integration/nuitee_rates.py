"""Read-only Nuitee/LiteAPI hotel-rate search using the existing API credential."""

from __future__ import annotations

import os
from datetime import date
from typing import Any

import httpx
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field, field_validator, model_validator

from mcp_integration.config import settings


class HotelRateSearchArgs(BaseModel):
    hotel_ids: list[str] = Field(min_length=1, max_length=20)
    checkin: date
    checkout: date
    adults: int = Field(ge=1, le=9)
    guest_nationality: str = Field(min_length=2, max_length=2)

    @field_validator("guest_nationality")
    @classmethod
    def normalize_nationality(cls, value: str) -> str:
        value = value.upper()
        if not value.isalpha():
            raise ValueError("guest_nationality must be an ISO alpha-2 country code")
        return value

    @model_validator(mode="after")
    def validate_dates_and_ids(self):
        if self.checkout <= self.checkin:
            raise ValueError("checkout must be after checkin")
        self.hotel_ids = list(dict.fromkeys(item.strip() for item in self.hotel_ids if item.strip()))
        if not self.hotel_ids:
            raise ValueError("At least one hotel ID is required")
        return self


class NuiteeHotelRatesClient:
    def __init__(self) -> None:
        self._api_key = os.getenv("NUITEE_API_KEY")
        self._http: httpx.AsyncClient | None = None

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    async def start(self) -> None:
        if self.configured and self._http is None:
            self._http = httpx.AsyncClient(
                base_url="https://api.liteapi.travel/v3.0",
                timeout=httpx.Timeout(settings.tool_timeout),
                limits=httpx.Limits(max_connections=settings.max_concurrent_calls),
            )

    async def close(self) -> None:
        client, self._http = self._http, None
        if client is not None:
            await client.aclose()

    def get_tool(self) -> StructuredTool | None:
        if not self.configured:
            return None
        return StructuredTool(
            name="search_hotel_rates",
            description=(
                "Search live Nuitee room rates for discovered hotel IDs. Requires the real guest nationality. "
                "Returns availability, room, board, cancellation, offer ID and full-stay total; does not book."
            ),
            args_schema=HotelRateSearchArgs,
            coroutine=self.search_hotel_rates,
        )

    async def search_hotel_rates(self, **arguments: Any) -> dict[str, Any]:
        request = HotelRateSearchArgs.model_validate(arguments)
        await self.start()
        if self._http is None or not self._api_key:
            raise RuntimeError("Nuitee hotel rates are not configured")
        response = await self._http.post(
            "/hotels/rates",
            headers={"X-API-Key": self._api_key, "Accept": "application/json"},
            json={
                "hotelIds": request.hotel_ids,
                "checkin": request.checkin.isoformat(),
                "checkout": request.checkout.isoformat(),
                "occupancies": [{"adults": request.adults}],
                "currency": "INR",
                "guestNationality": request.guest_nationality,
                "roomMapping": True,
                "maxRatesPerHotel": 1,
                "includeHotelData": True,
            },
        )
        response.raise_for_status()
        return response.json()


nuitee_hotel_rates = NuiteeHotelRatesClient()
