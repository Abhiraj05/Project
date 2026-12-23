"""Normalized, bounded provider result models for trip-planning context."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


# Validates one normalized place, hotel, activity, or flight result.
class NormalizedProviderRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: str | None = Field(default=None, max_length=512)
    name: str | None = Field(default=None, max_length=200)
    location: str | None = Field(default=None, max_length=300)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    amount: float | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    date: str | None = Field(default=None, max_length=40)
    availability: str | None = Field(default=None, max_length=80)
    details: dict[str, Any] = Field(default_factory=dict)

    @field_validator("currency")
    @classmethod
    def uppercase_currency(cls, value: str | None) -> str | None:
        return value.upper() if value else value


# Represents the normalized status, arguments, and records from a provider call.
class NormalizedProviderResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str
    provider: str
    status: Literal["success", "empty", "error", "malformed"]
    arguments: dict[str, Any] = Field(default_factory=dict)
    records: list[NormalizedProviderRecord] = Field(default_factory=list)
    error_category: str | None = None
    data: Any = None
