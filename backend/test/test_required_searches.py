import unittest
from datetime import date

from services.required_searches import required_search_failure_status, required_search_outcomes


def complete_searches():
    return [
        {"tool": "ignav__search_flights", "status": "success", "result": {"itineraries": [{"id": "f1"}]}},
        {"tool": "nuitee__get_data_hotels", "status": "success", "result": {"hotelIds": ["h1"]}},
        {"tool": "geoapify__search_places", "status": "success", "arguments": {"category": "catering.restaurant"}, "result": {"results": [{"place_id": "r1", "name": "Cafe"}]}},
        {"tool": "search_daily_activities", "status": "success", "result": {"daily_activity_results": [
            {"date": "2027-02-20", "status": "success", "result": {"tours": [{"id": "a1", "name": "Museum"}]}},
            {"date": "2027-02-21", "status": "success", "result": {"tours": [{"id": "a2", "name": "Garden"}]}},
        ]}},
    ]


class RequiredSearchPolicyTests(unittest.TestCase):
    dates = [date(2027, 2, 20), date(2027, 2, 21)]

    def test_all_required_searches_and_each_activity_date_must_succeed(self):
        outcomes = required_search_outcomes(complete_searches(), self.dates)
        self.assertTrue(all(item["status"] == "SUCCESS" for item in outcomes))
        self.assertEqual([item.get("date") for item in outcomes if item["search"] == "activity"], [
            "2027-02-20", "2027-02-21",
        ])

    def test_empty_search_result_is_no_results_and_uses_422(self):
        rows = complete_searches()
        rows[0] = {"tool": "ignav__search_flights", "status": "success", "result": {"itineraries": []}}
        outcomes = required_search_outcomes(rows, self.dates)
        flight = next(item for item in outcomes if item["search"] == "flight")
        self.assertEqual(flight["status"], "NO_RESULTS")
        self.assertEqual(required_search_failure_status(outcomes), 422)

    def test_timeout_and_provider_error_are_classified(self):
        rows = complete_searches()
        rows[0] = {"tool": "ignav__search_flights", "status": "unavailable", "error_category": "TimeoutError"}
        rows[1] = {"tool": "nuitee__get_data_hotels", "status": "unavailable", "error_category": "ProviderError"}
        outcomes = required_search_outcomes(rows, self.dates)
        self.assertEqual(next(item for item in outcomes if item["search"] == "flight")["status"], "TIMEOUT")
        self.assertEqual(next(item for item in outcomes if item["search"] == "hotel")["status"], "TOOL_ERROR")
        self.assertEqual(required_search_failure_status(outcomes), 504)

    def test_malformed_and_missing_activity_date_are_not_treated_as_success(self):
        rows = complete_searches()
        rows[0] = {"tool": "ignav__search_flights", "status": "success", "result": "not-json"}
        rows[-1]["result"]["daily_activity_results"].pop()
        outcomes = required_search_outcomes(rows, self.dates)
        self.assertEqual(next(item for item in outcomes if item["search"] == "flight")["status"], "INVALID_RESPONSE")
        missing_day = next(item for item in outcomes if item.get("date") == "2027-02-21")
        self.assertEqual(missing_day["status"], "INVALID_RESPONSE")

    def test_required_tools_not_selected_are_reported(self):
        outcomes = required_search_outcomes([], self.dates)
        self.assertEqual(len([item for item in outcomes if item["status"] != "SUCCESS"]), 5)


if __name__ == "__main__":
    unittest.main()
