import unittest
from decimal import Decimal

from services.budget_feasibility import (
    BudgetFeasibilityOutcome,
    CostAmount,
    calculate_minimum_feasible_budget,
)


class BudgetFeasibilityTests(unittest.TestCase):
    def test_feasible_total(self):
        result = calculate_minimum_feasible_budget(
            flight_cost=10000,
            hotel_cost=12000,
            activity_cost=3000,
            meal_estimate=4000,
            transport_estimate=2000,
            contingency_allowance=1000,
            customer_budget=33000,
        )
        self.assertEqual(result.outcome, BudgetFeasibilityOutcome.FEASIBLE)
        self.assertEqual(result.minimum_budget, Decimal("32000"))

    def test_insufficient_total_reports_shortfall(self):
        result = calculate_minimum_feasible_budget(
            flight_cost=20000,
            hotel_cost=15000,
            activity_cost=5000,
            customer_budget=35000,
        )
        self.assertEqual(result.outcome, BudgetFeasibilityOutcome.BUDGET_INSUFFICIENT)
        self.assertEqual(result.shortfall, Decimal("5000"))

    def test_provider_unavailable_is_not_budget_insufficiency(self):
        result = calculate_minimum_feasible_budget(
            customer_budget=10000,
            provider_failures=("flights",),
        )
        self.assertEqual(result.outcome, BudgetFeasibilityOutcome.PROVIDER_UNAVAILABLE)

    def test_no_results_is_distinct_from_budget_insufficiency(self):
        result = calculate_minimum_feasible_budget(no_results=("activities",))
        self.assertEqual(result.outcome, BudgetFeasibilityOutcome.NO_RESULTS)

    def test_currency_mismatch_is_distinct(self):
        result = calculate_minimum_feasible_budget(
            flight_cost=CostAmount(Decimal("100"), "USD", "verified", "provider"),
            customer_budget=10000,
        )
        self.assertEqual(result.outcome, BudgetFeasibilityOutcome.CURRENCY_MISMATCH)

    def test_components_preserve_basis(self):
        result = calculate_minimum_feasible_budget(
            flight_cost=CostAmount(Decimal("100"), "INR", "verified", "flight-provider"),
            meal_estimate=CostAmount(Decimal("50"), "INR", "estimate", "historical"),
        )
        self.assertEqual([component.basis for component in result.components], ["verified", "estimate"])

    def test_negative_or_nonfinite_allocation_is_invalid(self):
        result = calculate_minimum_feasible_budget(flight_cost=-1)
        self.assertEqual(result.outcome, BudgetFeasibilityOutcome.ALLOCATION_INVALID)

    def test_group_cost_components_are_complete_not_per_person(self):
        flight = CostAmount(Decimal("24000"), "INR", "verified", "flight-provider")
        hotel = CostAmount(Decimal("18000"), "INR", "verified", "hotel-provider")
        result = calculate_minimum_feasible_budget(
            flight_cost=flight,
            hotel_cost=hotel,
            customer_budget=42000,
        )
        self.assertEqual(result.minimum_budget, Decimal("42000"))

    def test_hotel_stay_and_nightly_values_must_be_supplied_as_complete_stay(self):
        # 3000/night * 3 nights is converted to the complete stay by the caller.
        complete_stay = CostAmount(Decimal("9000"), "INR", "verified", "hotel-provider")
        result = calculate_minimum_feasible_budget(
            hotel_cost=complete_stay,
            customer_budget=9000,
        )
        self.assertEqual(result.minimum_budget, Decimal("9000"))

    def test_daily_activities_are_aggregated_once(self):
        daily = [CostAmount(Decimal("500"), "INR", "verified", "activity-provider"),
                 CostAmount(Decimal("700"), "INR", "verified", "activity-provider")]
        aggregate = sum((item.amount for item in daily), Decimal("0"))
        result = calculate_minimum_feasible_budget(
            activity_cost=aggregate,
            customer_budget=1200,
        )
        self.assertEqual(result.minimum_budget, Decimal("1200"))

    def test_estimated_restaurant_price_is_not_claimed_verified(self):
        restaurant = CostAmount(Decimal("3000"), "INR", "estimate", "geoapify-unpriced")
        result = calculate_minimum_feasible_budget(
            meal_estimate=restaurant,
            customer_budget=3000,
        )
        self.assertEqual(result.components[0].basis, "estimate")

    def test_verified_amount_does_not_treat_missing_provider_data_as_zero(self):
        result = calculate_minimum_feasible_budget(
            flight_cost=CostAmount(Decimal("1000"), "INR", "verified", "provider"),
            provider_failures=("hotel",),
        )
        self.assertEqual(result.outcome, BudgetFeasibilityOutcome.PROVIDER_UNAVAILABLE)
        self.assertIsNone(result.minimum_budget)


if __name__ == "__main__":
    unittest.main()
