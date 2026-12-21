"""One compact, date-specific activity search per day in a trip."""

from __future__ import annotations

import asyncio
import json
from datetime import date
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field, model_validator

from mcp_integration.runtime import mcp_runtime


class DailyActivitySearchArgs(BaseModel):
    destination: str = Field(min_length=2, max_length=100)
    dates: list[date] = Field(min_length=1, max_length=31)
    interests: list[str] = Field(default_factory=list, max_length=6)
    daily_budgets_inr: list[int] = Field(min_length=1, max_length=31)

    @model_validator(mode="after")
    def validate_dates_and_budgets(self):
        if len(self.dates) != len(self.daily_budgets_inr):
            raise ValueError("Provide exactly one daily budget for each date")
        if self.dates != sorted(set(self.dates)):
            raise ValueError("Activity search dates must be unique and chronological")
        if any(amount < 0 for amount in self.daily_budgets_inr):
            raise ValueError("Daily activity budgets cannot be negative")
        return self


def _compact_result(content: Any) -> Any:
    if isinstance(content, list):
        if len(content) == 1:
            item = content[0]
            text = getattr(item, "text", None)
            if isinstance(item, dict):
                text = item.get("text", text)
            if isinstance(text, str):
                try:
                    return json.loads(text)
                except ValueError:
                    return text[:500]
        return [str(item)[:180] for item in content[:1]]
    if isinstance(content, str):
        try:
            return json.loads(content)
        except ValueError:
            return content[:500]
    return content


async def _search_one_day(
    day: date,
    destination: str,
    interests: list[str],
    daily_budget: int,
) -> dict[str, Any]:
    query = " ".join([destination, *interests]).strip()
    arguments = {
        "textSearch": query,
        "dateRange[from]": day.isoformat(),
        "dateRange[to]": day.isoformat(),
        "sort[field]": "price",
        "sort[direction]": "ASC",
        "pagination[limit]": 1,
    }
    try:
        response = await mcp_runtime.call_tool(
            "nuitee__search_experience_tours", arguments
        )
        result = _compact_result(response.content)
        unavailable = result in (None, [], {})
        return {
            "date": day.isoformat(),
            "daily_budget_inr": daily_budget,
            "status": "no_results" if unavailable else "success",
            "result": result,
        }
    except Exception as exc:
        return {
            "date": day.isoformat(),
            "daily_budget_inr": daily_budget,
            "status": "unavailable",
            "error_category": type(exc).__name__,
        }


async def search_daily_activities(
    destination: str,
    dates: list[date],
    interests: list[str] | None = None,
    daily_budgets_inr: list[int] | None = None,
) -> str:
    request = DailyActivitySearchArgs.model_validate({
        "destination": destination,
        "dates": dates,
        "interests": interests or [],
        "daily_budgets_inr": daily_budgets_inr or [],
    })
    results = await asyncio.gather(*(
        _search_one_day(day, request.destination, request.interests, budget)
        for day, budget in zip(request.dates, request.daily_budgets_inr)
    ))
    return json.dumps({"daily_activity_results": results}, ensure_ascii=False, separators=(",", ":"))


def get_daily_activity_tool() -> StructuredTool:
    return StructuredTool(
        name="search_daily_activities",
        description=(
            "Search for one lowest-price tour/activity on each supplied trip date. "
            "Use the supplied destination, interests, dates, and provisional daily group budgets."
        ),
        args_schema=DailyActivitySearchArgs,
        coroutine=search_daily_activities,
    )
