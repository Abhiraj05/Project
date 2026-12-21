import json
import unittest

from mcp_integration.runtime import _enforce_trip_search_limits, _prepare_tool_content


class ToolResultCompactionTests(unittest.TestCase):
    def test_supported_provider_result_limits_are_enforced(self):
        flight = _enforce_trip_search_limits(
            "ignav__search_flights", {"max_results": 10, "market": "US"}
        )
        places = _enforce_trip_search_limits(
            "geoapify__search_places", {"limit": 20, "category": "tourism"}
        )
        tours = _enforce_trip_search_limits(
            "nuitee__search_experience_tours", {"pagination[limit]": 50}
        )

        self.assertEqual((flight["max_results"], flight["market"]), (1, "IN"))
        self.assertEqual(places["limit"], 1)
        self.assertEqual(tours["pagination[limit]"], 1)

    def test_flight_result_keeps_one_cheapest_itinerary_and_complete_route(self):
        payload = {
            "itineraries": [
                {
                    "price": {"amount": amount, "currency": "USD"},
                    "legs": [
                        {"segments": [{"flightNumber": "AA1"}, {"flightNumber": "AA2"}]},
                        {"segments": [{"flightNumber": "AA3"}]},
                    ],
                    "extra": "x" * 400,
                }
                for amount in (900, 500, 700)
            ]
        }

        result = json.loads(
            _prepare_tool_content("ignav__search_flights", json.dumps(payload))
        )

        self.assertEqual(len(result["itineraries"]), 1)
        self.assertEqual(result["itineraries"][0]["price"]["amount"], 500)
        self.assertEqual(len(result["itineraries"][0]["legs"]), 2)
        self.assertEqual(len(result["itineraries"][0]["legs"][0]["segments"]), 2)
        self.assertNotIn("extra", result["itineraries"][0])

    def test_restaurant_result_keeps_one_lowest_price_with_same_currency(self):
        payload = {
            "restaurants": [
                {"name": "A", "price": {"amount": 900, "currency": "INR"}},
                {"name": "B", "price": {"amount": 500, "currency": "INR"}},
            ]
        }

        result = json.loads(
            _prepare_tool_content("ignav__search_restaurants", json.dumps(payload))
        )

        self.assertEqual(result["restaurants"], [
            {"name": "B", "price": {"amount": 500, "currency": "INR"}}
        ])


if __name__ == "__main__":
    unittest.main()
