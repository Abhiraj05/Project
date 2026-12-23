"""Tests for cost reconciliation fixes: hotel pricing and cost provenance."""

import unittest
from types import SimpleNamespace

from services import llm_services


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


class CostReconciliationFixTests(unittest.TestCase):
    """Test fixes for cost reconciliation issues identified in Trip ID 15."""

    def test_empty_activities_marked_unavailable_not_verified(self):
        """Activities provenance must be 'unavailable' when no activities exist."""
        itinerary = base_itinerary(
            days=[
                {"day_number": 1, "date": "2027-01-01", "title": "Day 1", "activities": []},
                {"day_number": 2, "date": "2027-01-02", "title": "Day 2", "activities": []},
            ]
        )
        
        result = llm_services._reconcile_itinerary_costs(
            itinerary,
            [],  # No provider results
            SimpleNamespace(food_inr=10000, transportation_inr=5000),
        )
        
        # Empty activities should be marked unavailable, NOT verified
        self.assertEqual(result["cost_provenance"]["activities"], "unavailable")
        self.assertEqual(result["cost_breakdown"]["activities"], 0)
        self.assertIn("No specific activity provider results were available", 
                      str(result.get("data_limitations", [])))

    def test_activities_with_prices_marked_verified(self):
        """Activities with valid INR prices should be marked verified."""
        itinerary = base_itinerary(
            days=[
                {
                    "day_number": 1, 
                    "date": "2027-01-01", 
                    "title": "Day 1", 
                    "activities": [{"provider_id": "act1", "name": "Activity 1"}]
                },
            ]
        )
        
        provider_results = [{
            "tool": "search_daily_activities",
            "status": "success",
            "result": {
                "daily_activity_results": [{
                    "date": "2027-01-01",
                    "result": {
                        "activities": [{
                            "id": "act1",
                            "name": "Activity 1",
                            "price": 5000.0,
                            "currency": "INR",
                            "amount_unit_type": "PAX",
                        }]
                    }
                }]
            }
        }]
        
        result = llm_services._reconcile_itinerary_costs(
            itinerary,
            provider_results,
            SimpleNamespace(food_inr=10000, transportation_inr=5000),
        )
        
        self.assertEqual(result["cost_provenance"]["activities"], "verified")
        self.assertEqual(result["cost_breakdown"]["activities"], 5000.0)
        self.assertEqual(result["days"][0]["activities"][0]["price_status"], "verified")

    def test_activities_without_prices_marked_unavailable(self):
        """Activities without INR prices should be marked unavailable."""
        itinerary = base_itinerary(
            days=[
                {
                    "day_number": 1,
                    "date": "2027-01-01",
                    "title": "Day 1",
                    "activities": [{"provider_id": "act1", "name": "Activity 1"}]
                },
            ]
        )
        
        provider_results = [{
            "tool": "search_daily_activities",
            "status": "success",
            "result": {
                "daily_activity_results": [{
                    "date": "2027-01-01",
                    "result": {
                        "activities": [{
                            "id": "act1",
                            "name": "Activity 1",
                            # No price field
                        }]
                    }
                }]
            }
        }]
        
        result = llm_services._reconcile_itinerary_costs(
            itinerary,
            provider_results,
            SimpleNamespace(food_inr=10000, transportation_inr=5000),
        )
        
        self.assertEqual(result["cost_provenance"]["activities"], "unavailable")
        self.assertEqual(result["cost_breakdown"]["activities"], 0)

    def test_hotel_rate_extraction_with_matching_id(self):
        """Hotel rate should be extracted when hotel ID matches."""
        itinerary = base_itinerary(
            accommodation_recommendations=[{
                "provider_id": "hotel123",
                "name": "Test Hotel",
            }]
        )
        
        provider_results = [{
            "tool": "nuitee__search_hotel_rates",
            "status": "success",
            "result": {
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
        }]
        
        result = llm_services._reconcile_itinerary_costs(
            itinerary,
            provider_results,
            SimpleNamespace(food_inr=10000, transportation_inr=5000),
        )
        
        self.assertEqual(result["cost_provenance"]["accommodation"], "verified")
        self.assertEqual(result["cost_breakdown"]["accommodation"], 50000.0)

    def test_hotel_rate_not_extracted_with_mismatched_id(self):
        """Hotel rate should NOT be extracted when hotel ID doesn't match."""
        itinerary = base_itinerary(
            accommodation_recommendations=[{
                "provider_id": "hotel123",
                "name": "Test Hotel",
            }]
        )
        
        provider_results = [{
            "tool": "nuitee__search_hotel_rates",
            "status": "success",
            "result": {
                "data": [{
                    "hotelId": "hotel999",  # Different ID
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
        }]
        
        result = llm_services._reconcile_itinerary_costs(
            itinerary,
            provider_results,
            SimpleNamespace(food_inr=10000, transportation_inr=5000),
        )
        
        self.assertEqual(result["cost_provenance"]["accommodation"], "unavailable")
        self.assertEqual(result["cost_breakdown"]["accommodation"], 0)
        self.assertIn("no INR rate was found for the selected accommodation",
                      str(result.get("data_limitations", [])))

    def test_hotel_rate_unavailable_when_no_search_performed(self):
        """Hotel accommodation should be unavailable when no rate search was performed."""
        itinerary = base_itinerary(
            accommodation_recommendations=[{
                "provider_id": "hotel123",
                "name": "Test Hotel",
            }]
        )
        
        result = llm_services._reconcile_itinerary_costs(
            itinerary,
            [],  # No rate search results
            SimpleNamespace(food_inr=10000, transportation_inr=5000),
        )
        
        self.assertEqual(result["cost_provenance"]["accommodation"], "unavailable")
        self.assertEqual(result["cost_breakdown"]["accommodation"], 0)

    def test_hotel_rate_ignores_non_inr_currency(self):
        """Hotel rate in non-INR currency should not be extracted."""
        itinerary = base_itinerary(
            accommodation_recommendations=[{
                "provider_id": "hotel123",
                "name": "Test Hotel",
            }]
        )
        
        provider_results = [{
            "tool": "nuitee__search_hotel_rates",
            "status": "success",
            "result": {
                "data": [{
                    "hotelId": "hotel123",
                    "roomTypes": [{
                        "rates": [{
                            "retailRate": {
                                "total": [{
                                    "amount": 500.0,
                                    "currency": "USD"  # Not INR
                                }]
                            }
                        }]
                    }]
                }]
            }
        }]
        
        result = llm_services._reconcile_itinerary_costs(
            itinerary,
            provider_results,
            SimpleNamespace(food_inr=10000, transportation_inr=5000),
        )
        
        self.assertEqual(result["cost_provenance"]["accommodation"], "unavailable")
        self.assertEqual(result["cost_breakdown"]["accommodation"], 0)


if __name__ == "__main__":
    unittest.main()
