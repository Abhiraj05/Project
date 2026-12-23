import unittest

from prompt.custom_trip import CUSTOM_TRIP_PROMPT
from schemas.trip_plan_schema import TripDay


class CustomTripPromptCompatibilityTests(unittest.TestCase):
    def test_prompt_matches_required_daily_activity_schema(self):
        activities = TripDay.model_json_schema()["properties"]["activities"]
        prompt = " ".join(CUSTOM_TRIP_PROMPT.split())
        self.assertNotIn("minItems", activities)
        self.assertEqual(activities["maxItems"], 1)
        self.assertIn("Return no activity on flight departure, arrival, or return travel dates", prompt)
        self.assertIn("zero or one activity on each normal activity date", prompt)
        self.assertIn("Do not invent a substitute", prompt)

    def test_prompt_requires_inclusive_dates_and_preserves_provider_evidence(self):
        prompt = " ".join(CUSTOM_TRIP_PROMPT.split())
        self.assertIn("(return_date - departure_date) + 1", prompt)
        self.assertIn("Return exactly that number of day objects", prompt)
        self.assertIn("Never invent provider results, IDs, availability", prompt)
        self.assertIn("Never convert foreign-currency prices", prompt)


if __name__ == "__main__":
    unittest.main()
