"""Validate Gemini budget allocations and select date-matched activities."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from pydantic import ValidationError

from schemas.trip_plan_schema import TripBudgetAllocation


class BudgetAllocationError(ValueError):
    """Gemini returned a structurally valid but unusable budget allocation."""


def _as_date(value: Any) -> date:
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def validate_budget_allocation(
    allocation: Any,
    trip: dict[str, Any],
) -> TripBudgetAllocation:
    """Validate structure, arithmetic, currency, and all requested daily dates."""
    try:
        validated = (
            allocation
            if isinstance(allocation, TripBudgetAllocation)
            else TripBudgetAllocation.model_validate(allocation)
        )
    except ValidationError as exc:
        raise BudgetAllocationError("Gemini returned an invalid budget allocation") from exc

    total_budget = int(trip["total_budget"])
    if validated.total_allocated_inr > total_budget:
        raise BudgetAllocationError("Budget allocation exceeds the requested group budget")

    departure = _as_date(trip["departure_date"])
    return_date = _as_date(trip["return_date"])
    expected_dates = [
        departure + timedelta(days=offset)
        for offset in range((return_date - departure).days + 1)
    ]
    for field_name, daily_rows, category_budget in (
        ("daily_food", validated.daily_food, validated.food_inr),
        ("daily_activities", validated.daily_activities, validated.activities_inr),
    ):
        actual_dates = [row.date for row in daily_rows]
        if actual_dates != expected_dates:
            raise BudgetAllocationError(
                f"{field_name} must contain exactly one allocation for every trip date"
            )
        if sum(row.amount_inr for row in daily_rows) > category_budget:
            raise BudgetAllocationError(
                f"{field_name} exceeds its category allocation"
            )
    return validated


def select_daily_activity_results(
    results: list[dict[str, Any]], departure_date: date, return_date: date
) -> list[dict[str, Any]]:
    """Keep at most one source-backed activity result for each requested date."""
    by_date: dict[date, dict[str, Any]] = {}
    for result in results:
        raw_date = result.get("date")
        if not raw_date:
            continue
        try:
            activity_date = _as_date(raw_date)
        except (TypeError, ValueError):
            continue
        if departure_date <= activity_date <= return_date and activity_date not in by_date:
            by_date[activity_date] = result
    return [
        by_date[departure_date + timedelta(days=offset)]
        for offset in range((return_date - departure_date).days + 1)
        if departure_date + timedelta(days=offset) in by_date
    ]
