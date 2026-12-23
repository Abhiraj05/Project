import unittest
from datetime import date

from services.trip_budget import (
    BudgetAllocationError,
    select_daily_activity_results,
    validate_budget_allocation,
)


def allocation_data():
    return {
        "currency": "INR",
        "flights_inr": 10000,
        "accommodation_inr": 10000,
        "food_inr": 5000,
        "activities_inr": 5000,
        "transportation_inr": 5000,
        "other_inr": 15000,
        "daily_food": [
            {"date": "2027-04-01", "amount_inr": 2500},
            {"date": "2027-04-02", "amount_inr": 2500},
        ],
        "daily_activities": [
            {"date": "2027-04-01", "amount_inr": 2500},
            {"date": "2027-04-02", "amount_inr": 2500},
        ],
    }


class TripBudgetTests(unittest.TestCase):
    def setUp(self):
        self.trip = {
            "departure_date": date(2027, 4, 1),
            "return_date": date(2027, 4, 2),
            "travelers": 3,
            "total_budget": 50000,
        }

    def test_validates_gemini_group_allocation_and_daily_totals(self):
        allocation = validate_budget_allocation(allocation_data(), self.trip)
        self.assertEqual(allocation.total_allocated_inr, 50000)
        self.assertEqual(len(allocation.daily_activities), 2)

    def test_accepts_daily_allocations_below_category_allocations(self):
        data = allocation_data()
        data["food_inr"] = 6000
        data["other_inr"] = 14000
        allocation = validate_budget_allocation(data, self.trip)
        self.assertLess(
            sum(row.amount_inr for row in allocation.daily_food), allocation.food_inr
        )

    def test_rejects_allocation_over_total(self):
        data = allocation_data()
        data["other_inr"] = 15001
        with self.assertRaises(BudgetAllocationError):
            validate_budget_allocation(data, self.trip)

    def test_rejects_negative_or_missing_category(self):
        data = allocation_data()
        data["food_inr"] = -1
        with self.assertRaises(BudgetAllocationError):
            validate_budget_allocation(data, self.trip)
        data = allocation_data()
        del data["transportation_inr"]
        with self.assertRaises(BudgetAllocationError):
            validate_budget_allocation(data, self.trip)

    def test_rejects_daily_date_mismatch(self):
        data = allocation_data()
        data["daily_food"][1]["date"] = "2027-04-03"
        with self.assertRaises(BudgetAllocationError):
            validate_budget_allocation(data, self.trip)

    def test_rejects_daily_food_sum_over_category(self):
        data = allocation_data()
        data["daily_food"][0]["amount_inr"] = 5001
        with self.assertRaises(BudgetAllocationError):
            validate_budget_allocation(data, self.trip)

    def test_rejects_daily_activity_sum_over_category(self):
        data = allocation_data()
        data["daily_activities"][0]["amount_inr"] = 6000
        with self.assertRaises(BudgetAllocationError):
            validate_budget_allocation(data, self.trip)

    def test_daily_activity_selection_keeps_one_result_per_requested_date(self):
        results = [
            {"date": "2027-04-02", "provider_id": "tour-2"},
            {"date": "2027-04-01", "provider_id": "tour-1"},
            {"date": "2027-04-02", "provider_id": "duplicate"},
            {"date": "2027-04-10", "provider_id": "outside-trip"},
        ]
        selected = select_daily_activity_results(
            results, date(2027, 4, 1), date(2027, 4, 3)
        )
        self.assertEqual([item["provider_id"] for item in selected], ["tour-1", "tour-2"])


if __name__ == "__main__":
    unittest.main()
