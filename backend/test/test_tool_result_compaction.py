import json
import unittest

from mcp_integration.runtime import _enforce_trip_search_limits, _prepare_tool_content


class ToolResultCompactionTests(unittest.TestCase):
    def test_ignav_itinerary_fields_and_segments_survive_flight_compaction(self):
        itinerary = {
            "ignav_id": "368a6300e8b6350802aa8647097d23cd",
            "price": {"amount": 167746, "currency": "INR"},
            "legs": [
                {"origin": "JFK", "destination": "GOI", "segments": [
                    {"flightNumber": "AI101", "departureTime": "2027-02-20T10:00:00Z", "arrivalTime": "2027-02-21T03:00:00Z", "aircraft": "787-8"},
                ]},
                {"origin": "GOI", "destination": "JFK", "segments": [
                    {"flightNumber": "AI102", "departureTime": "2027-02-27T10:00:00Z", "arrivalTime": "2027-02-27T22:00:00Z", "aircraft": "787-8"},
                ]},
            ],
        }
        payload = {"itineraries": [itinerary]}
        result = json.loads(_prepare_tool_content("ignav__search_flights", json.dumps(payload)))
        self.assertEqual(result["itineraries"][0], itinerary)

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

        self.assertNotIn("max_results", flight)
        self.assertEqual(flight["market"], "IN")
        self.assertEqual(places["limit"], 20)
        self.assertEqual(tours["pagination[limit]"], 20)

    def test_provider_defaults_are_limited_to_discovered_mcp_arguments(self):
        flight = _enforce_trip_search_limits(
            "ignav__search_flights", {"origin": "JFK"}, {"origin", "destination"}
        )
        places = _enforce_trip_search_limits(
            "geoapify__search_places", {"category": "catering.restaurant"}, {"category"}
        )
        self.assertNotIn("market", flight)
        self.assertNotIn("limit", places)

        supported = _enforce_trip_search_limits(
            "geoapify__search_places", {"category": "catering.restaurant"}, {"category", "limit", "lang"}
        )
        self.assertEqual(supported["limit"], 20)
        self.assertEqual(supported["lang"], "en")

    def test_hotelbeds_compaction_keeps_multiple_services_by_service_id(self):
        payload = {"activities": [
            {"activityCode": f"A{index}", "content": {"name": f"Activity {index}", "description": "d" * 600},
             "modalities": [{"code": f"M{index}", "duration": 1}],
             "rates": [{"rateDetails": {"totalAmount": {"amount": index * 10, "currency": "INR"}}}]}
            for index in range(24)
        ] + [{"activityCode": "A0", "content": {"name": "duplicate"}}]}
        result = json.loads(_prepare_tool_content("hotelbeds__search_activities", json.dumps(payload)))
        self.assertEqual(len(result["activities"]), 12)
        self.assertEqual([row["activityCode"] for row in result["activities"]], [f"A{index}" for index in range(12)])
        self.assertEqual(len(result["activities"][0]["content"]["description"]), 400)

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

    def test_flight_compaction_never_prefers_an_unverified_placeholder_over_verified_fare(self):
        payload = {"itineraries": [
            {"ignav_id": "placeholder", "price": {"amount": 0, "currency": "INR", "status": "unverified"},
             "legs": [{"segments": [{"flightNumber": "X1"}]}, {"segments": [{"flightNumber": "X2"}]}]},
            {"ignav_id": "verified", "price": {"amount": 120000, "currency": "INR", "status": "verified"},
             "legs": [{"segments": [{"flightNumber": "Y1"}]}, {"segments": [{"flightNumber": "Y2"}]}]},
        ]}
        result = json.loads(_prepare_tool_content("ignav__search_flights", json.dumps(payload)))
        self.assertEqual(result["itineraries"][0]["ignav_id"], "verified")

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
