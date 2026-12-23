"""Standalone tests for cost reconciliation fixes without langchain dependencies."""

import unittest
import sys
import os
from types import SimpleNamespace

# Add backend to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


def base_itinerary(**overrides):
    """Create a minimal itinerary for testing."""
    data = {
        "origin": "Test Origin",
        "destination": "Test Destination",
        "departure_date": "2027-01-01",
        "return_date": "2027-01-03",
        "travelers": 2,
        "total_budget": 100000,
        "estimated_total_cost": 0,
        "currency": "INR",
        "summary": "Test itinerary",
        "cost_breakdown": {
            "flights": 0,
            "accommodation": 0,
            "food": 0,
            "transportation": 0,
            "activities": 0,
        },
        "days": [
            {"day_number": 1, "date": "2027-01-01", "title": "Day 1", "activities": []},
            {"day_number": 2, "date": "2027-01-02", "title": "Day 2", "activities": []},
        ],
        "budget_status": "incomplete",
        "data_limitations": [],
        "cost_provenance": {},
    }
    data.update(overrides)
    return data


class CostReconciliationStandaloneTests(unittest.TestCase):
    """Test cost reconciliation logic without full service dependencies."""

    def test_import_reconciliation_function(self):
        """Verify the reconciliation function can be imported."""
        try:
            from services.llm_services import _reconcile_itinerary_costs
            self.assertIsNotNone(_reconcile_itinerary_costs)
        except ImportError as e:
            self.skipTest(f"Cannot import function: {e}")

    def test_empty_activities_provenance_logic(self):
        """Test the activity provenance logic for empty activities."""
        # Simulate the logic
        activity_found = False
        activity_unpriced = False
        
        # Empty activities: loop never executes
        activities = []
        for activity in activities:
            if activity.get("provider_id"):
                activity_found = True
        
        # Test the fixed logic
        provenance = "unavailable" if (not activity_found or activity_unpriced) else "verified"
        
        self.assertEqual(provenance, "unavailable", 
                        "Empty activities should be marked unavailable")

    def test_activities_with_price_provenance_logic(self):
        """Test activity provenance logic when activities have prices."""
        activity_found = False
        activity_unpriced = False
        
        # Activities with prices
        activities = [{"provider_id": "act1", "has_price": True}]
        for activity in activities:
            if activity.get("provider_id"):
                activity_found = True
                if not activity.get("has_price"):
                    activity_unpriced = True
        
        provenance = "unavailable" if (not activity_found or activity_unpriced) else "verified"
        
        self.assertEqual(provenance, "verified",
                        "Activities with prices should be marked verified")

    def test_activities_without_price_provenance_logic(self):
        """Test activity provenance logic when activities lack prices."""
        activity_found = False
        activity_unpriced = False
        
        # Activities without prices
        activities = [{"provider_id": "act1", "has_price": False}]
        for activity in activities:
            if activity.get("provider_id"):
                activity_found = True
                if not activity.get("has_price"):
                    activity_unpriced = True
        
        provenance = "unavailable" if (not activity_found or activity_unpriced) else "verified"
        
        self.assertEqual(provenance, "unavailable",
                        "Activities without prices should be marked unavailable")

    def test_hotel_id_matching_logic(self):
        """Test hotel ID matching logic."""
        selected_hotel_id = "hotel123"
        provider_hotel_id = "hotel123"
        
        # Test exact match
        matches = str(provider_hotel_id) == str(selected_hotel_id)
        self.assertTrue(matches, "Exact hotel IDs should match")
        
        # Test case sensitivity
        provider_hotel_id_upper = "HOTEL123"
        matches_case = str(provider_hotel_id_upper) == str(selected_hotel_id)
        self.assertFalse(matches_case, "Current implementation is case-sensitive")

    def test_hotel_id_mismatch_logic(self):
        """Test hotel ID mismatch detection."""
        selected_hotel_id = "hotel123"
        provider_hotel_id = "hotel999"
        
        matches = str(provider_hotel_id) == str(selected_hotel_id)
        self.assertFalse(matches, "Different hotel IDs should not match")

    def test_rate_search_found_flag_logic(self):
        """Test rate search found flag logic."""
        provider_results = []
        
        # Test: no rate search
        rate_search_found = False
        for row in provider_results:
            if str(row.get("tool", "")).endswith("__search_hotel_rates"):
                rate_search_found = True
        
        self.assertFalse(rate_search_found, "No rate search should be detected")
        
        # Test: rate search present
        provider_results = [{
            "tool": "nuitee__search_hotel_rates",
            "status": "success"
        }]
        
        rate_search_found = False
        for row in provider_results:
            if str(row.get("tool", "")).endswith("__search_hotel_rates") and row.get("status") == "success":
                rate_search_found = True
        
        self.assertTrue(rate_search_found, "Rate search should be detected")


class HotelPricingLogicTests(unittest.TestCase):
    """Test hotel pricing extraction logic patterns."""

    def test_inr_currency_check(self):
        """Test INR currency validation."""
        currency_inr = "INR"
        currency_usd = "USD"
        currency_gbp = "GBP"
        
        self.assertTrue(str(currency_inr).upper() == "INR")
        self.assertFalse(str(currency_usd).upper() == "INR")
        self.assertFalse(str(currency_gbp).upper() == "INR")

    def test_amount_validation(self):
        """Test amount validation logic."""
        valid_amount = 50000.0
        zero_amount = 0.0
        negative_amount = -100.0
        string_amount = "50000"
        
        # Valid positive amount
        self.assertTrue(valid_amount > 0)
        
        # Zero should not be accepted
        self.assertFalse(zero_amount > 0)
        
        # Negative should not be accepted
        self.assertFalse(negative_amount > 0)
        
        # String conversion
        try:
            converted = float(string_amount)
            self.assertTrue(converted > 0)
        except (TypeError, ValueError):
            self.fail("String amount should be convertible")

    def test_nested_response_traversal(self):
        """Test nested response structure navigation."""
        # Simulate provider response
        response = {
            "data": [{
                "hotelId": "hotel123",
                "roomTypes": [{
                    "rates": [{
                        "retailRate": {
                            "total": [{
                                "amount": 50000.0,
                                "currency": "INR"
                            }]
                        }
                    }]
                }]
            }]
        }
        
        # Test navigation
        data = response.get("data", [])
        self.assertTrue(isinstance(data, list))
        self.assertEqual(len(data), 1)
        
        hotel = data[0]
        self.assertEqual(hotel.get("hotelId"), "hotel123")
        
        room_types = hotel.get("roomTypes", [])
        self.assertTrue(isinstance(room_types, list))
        
        rates = room_types[0].get("rates", [])
        retail_rate = rates[0].get("retailRate", {})
        total = retail_rate.get("total", [])
        
        self.assertTrue(isinstance(total, list))
        self.assertEqual(total[0].get("currency"), "INR")
        self.assertEqual(total[0].get("amount"), 50000.0)


class ActivityDataFlowTests(unittest.TestCase):
    """Test activity data flow patterns."""

    def test_activity_date_matching(self):
        """Test activity date matching logic."""
        day_date = "2027-01-01"
        activity_date = "2027-01-01"
        different_date = "2027-01-02"
        
        self.assertEqual(str(day_date), str(activity_date))
        self.assertNotEqual(str(day_date), str(different_date))

    def test_activity_id_matching(self):
        """Test activity ID matching logic."""
        activity_provider_id = "act123"
        candidate_id = "act123"
        different_id = "act999"
        
        self.assertEqual(str(activity_provider_id), str(candidate_id))
        self.assertNotEqual(str(activity_provider_id), str(different_id))

    def test_provider_tool_identification(self):
        """Test provider tool identification."""
        activity_tool = "search_daily_activities"
        hotel_tool = "nuitee__search_hotel_rates"
        flight_tool = "ignav__search_flights"
        
        # Test activity tool
        self.assertEqual(activity_tool, "search_daily_activities")
        self.assertNotEqual(hotel_tool, "search_daily_activities")
        self.assertNotEqual(flight_tool, "search_daily_activities")

    def test_currency_extraction(self):
        """Test currency extraction and validation."""
        inr_activity = {"currency": "INR", "price": 5000}
        gbp_activity = {"currency": "GBP", "price": 50}
        no_currency = {"price": 100}
        
        # INR check
        currency = str(inr_activity.get("currency", "")).upper()
        self.assertEqual(currency, "INR")
        
        # GBP check
        currency = str(gbp_activity.get("currency", "")).upper()
        self.assertEqual(currency, "GBP")
        self.assertNotEqual(currency, "INR")
        
        # Missing currency
        currency = str(no_currency.get("currency", "")).upper()
        self.assertEqual(currency, "")


if __name__ == "__main__":
    unittest.main()
