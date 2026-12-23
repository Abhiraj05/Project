"""Deterministic market and estimate feasibility calculations."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Iterable


class BudgetFeasibilityOutcome(str, Enum):
    FEASIBLE = "FEASIBLE"
    BUDGET_INSUFFICIENT = "BUDGET_INSUFFICIENT"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    NO_RESULTS = "NO_RESULTS"
    ALLOCATION_INVALID = "ALLOCATION_INVALID"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"


@dataclass(frozen=True)
class CostAmount:
    amount: Decimal
    currency: str
    basis: str
    source: str


@dataclass(frozen=True)
class BudgetFeasibilityResult:
    outcome: BudgetFeasibilityOutcome
    currency: str
    minimum_budget: Decimal | None = None
    shortfall: Decimal | None = None
    components: tuple[CostAmount, ...] = ()
    issues: tuple[str, ...] = ()


def _amount(value: CostAmount | Decimal | int | float | str, currency: str) -> CostAmount:
    if isinstance(value, CostAmount):
        if not value.amount.is_finite() or value.amount < 0:
            raise ValueError("Cost amount must be finite and non-negative")
        return value
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Cost amount must be numeric") from exc
    if not parsed.is_finite() or parsed < 0:
        raise ValueError("Cost amount must be finite and non-negative")
    return CostAmount(parsed, currency, "estimate", "application")


def calculate_minimum_feasible_budget(
    *,
    currency: str = "INR",
    flight_cost: CostAmount | Decimal | int | float | str | None = None,
    hotel_cost: CostAmount | Decimal | int | float | str | None = None,
    activity_cost: CostAmount | Decimal | int | float | str | None = None,
    meal_estimate: CostAmount | Decimal | int | float | str | None = None,
    transport_estimate: CostAmount | Decimal | int | float | str | None = None,
    contingency_allowance: CostAmount | Decimal | int | float | str = 0,
    customer_budget: Decimal | int | float | str | None = None,
    provider_failures: Iterable[str] = (),
    no_results: Iterable[str] = (),
) -> BudgetFeasibilityResult:
    """Sum complete-group costs without conversion or provider-price fabrication.

    Callers must supply verified amounts and clearly marked estimates in the
    requested currency. Missing verified provider prices are not treated as zero.
    """
    failures = tuple(provider_failures)
    empty = tuple(no_results)
    if failures:
        return BudgetFeasibilityResult(
            BudgetFeasibilityOutcome.PROVIDER_UNAVAILABLE,
            currency,
            issues=tuple(f"Provider unavailable: {name}" for name in failures),
        )
    if empty:
        return BudgetFeasibilityResult(
            BudgetFeasibilityOutcome.NO_RESULTS,
            currency,
            issues=tuple(f"No suitable results: {name}" for name in empty),
        )

    supplied = (
        ("flight", flight_cost),
        ("hotel", hotel_cost),
        ("activities", activity_cost),
        ("meals", meal_estimate),
        ("transport", transport_estimate),
        ("contingency", contingency_allowance),
    )
    components: list[CostAmount] = []
    mismatches: list[str] = []
    for name, value in supplied:
        if value is None:
            continue
        try:
            component = _amount(value, currency)
        except ValueError as exc:
            return BudgetFeasibilityResult(
                BudgetFeasibilityOutcome.ALLOCATION_INVALID,
                currency,
                issues=(f"{name}: {exc}",),
            )
        if component.amount == 0:
            continue
        if component.currency.upper() != currency.upper():
            mismatches.append(f"{name}={component.currency}")
        components.append(component)

    if mismatches:
        return BudgetFeasibilityResult(
            BudgetFeasibilityOutcome.CURRENCY_MISMATCH,
            currency,
            issues=tuple(mismatches),
        )

    minimum = sum((item.amount for item in components), Decimal("0"))
    if customer_budget is None:
        return BudgetFeasibilityResult(
            BudgetFeasibilityOutcome.FEASIBLE,
            currency,
            minimum_budget=minimum,
            components=tuple(components),
        )
    try:
        budget = Decimal(str(customer_budget))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Customer budget must be numeric") from exc
    if not budget.is_finite() or budget < 0:
        return BudgetFeasibilityResult(
            BudgetFeasibilityOutcome.ALLOCATION_INVALID,
            currency,
            issues=("Customer budget must be finite and non-negative",),
        )
    if minimum > budget:
        return BudgetFeasibilityResult(
            BudgetFeasibilityOutcome.BUDGET_INSUFFICIENT,
            currency,
            minimum_budget=minimum,
            shortfall=minimum - budget,
            components=tuple(components),
        )
    return BudgetFeasibilityResult(
        BudgetFeasibilityOutcome.FEASIBLE,
        currency,
        minimum_budget=minimum,
        components=tuple(components),
    )


evaluate_budget_feasibility = calculate_minimum_feasible_budget
