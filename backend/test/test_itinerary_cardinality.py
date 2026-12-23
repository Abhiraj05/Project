import unittest
from datetime import date, timedelta

from schemas.trip_plan_schema import CustomTripItinerary


def itinerary_data(day_count: int) -> dict:
    departure = date(2027, 2, 20)
    return {
        "origin": "Mumbai",
        "destination": "Goa",
        "departure_date": departure,
        "return_date": departure + timedelta(days=day_count - 1),
        "travelers": 2,
        "total_budget": 50000,
        "summary": "A verified trip itinerary for cardinality testing.",
        "cost_breakdown": {
            "flights": 0,
            "accommodation": 0,
            "food": 0,
            "transportation": 0,
            "activities": 0,
        },
        "flight_information": {"search_status": "unavailable", "flight_options": []},
        "days": [
            {
                "day_number": index + 1,
                "date": departure + timedelta(days=index),
                "title": f"Day {index + 1}",
                "activities": [{
                    "provider_id": f"activity-{index + 1}",
                    "name": f"Activity {index + 1}",
                }],
            }
            for index in range(day_count)
        ],
    }


class ItineraryCardinalityTests(unittest.TestCase):
    def test_2_7_and_14_day_itineraries_validate(self):
        for day_count in (2, 7, 14):
            with self.subTest(day_count=day_count):
                itinerary = CustomTripItinerary.model_validate(itinerary_data(day_count))
                self.assertEqual(len(itinerary.days), day_count)

    def test_incomplete_14_day_itinerary_is_rejected(self):
        data = itinerary_data(14)
        data["days"] = data["days"][:2]
        with self.assertRaisesRegex(ValueError, "expected 14"):
            CustomTripItinerary.model_validate(data)

    def test_nonconsecutive_dates_are_rejected(self):
        data = itinerary_data(7)
        data["days"][3]["date"] = date(2027, 4, 1)
        with self.assertRaisesRegex(ValueError, "expected day_number"):
            CustomTripItinerary.model_validate(data)


if __name__ == "__main__":
    unittest.main()
