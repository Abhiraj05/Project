import unittest
from datetime import date

from services.required_searches import (
    REQUIRED_SEARCH_POLICY,
    required_search_failure_status,
    required_search_outcomes,
)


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

    def test_activity_provider_mapping_is_hotelbeds(self):
        self.assertEqual(REQUIRED_SEARCH_POLICY["activities"]["provider"], "hotelbeds")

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
        self.assertEqual(next(item for item in outcomes if item["search"] == "hotel")["status"], "PROVIDER_ERROR")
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

    def test_successful_flight_survives_hotel_and_activity_failures(self):
        rows = complete_searches()
        rows[1]["status"] = "unavailable"
        rows[1]["error_category"] = "AccountPermissionDenied"
        rows[-1]["status"] = "unavailable"
        rows[-1]["error_category"] = "ProviderRateLimit"
        outcomes = required_search_outcomes(rows, self.dates)
        flight = next(item for item in outcomes if item["search"] == "flight")
        self.assertEqual(flight["status"], "SUCCESS")
        self.assertGreater(flight["result_count"], 0)

    def test_trace_flight_shape_with_price_is_successful(self):
        rows = complete_searches()
        rows[0]["result"] = {
            "itineraries": [{
                "legs": [{"segments": [{"departure": "BOM", "arrival": "MOW"}]}],
                "price": {"amount": 211892, "currency": "INR"},
            }]
        }
        outcomes = required_search_outcomes(rows, self.dates)
        flight = next(item for item in outcomes if item["search"] == "flight")
        self.assertEqual(flight["status"], "SUCCESS")
        self.assertGreater(flight["result_count"], 0)

    def test_activity_403_and_429_are_distinguished(self):
        rows = complete_searches()
        rows[-1]["status"] = "success"
        rows[-1]["result"] = {"daily_activity_results": [
            {"date": "2027-02-20", "status": "unavailable", "error_category": "AccountPermissionDenied", "http_status": 403},
            {"date": "2027-02-21", "status": "unavailable", "error_category": "ProviderRateLimit", "http_status": 429},
        ]}
        outcomes = required_search_outcomes(rows, self.dates)
        activity = [item for item in outcomes if item["search"] == "activity"]
        self.assertEqual(activity[0]["status"], "ACCOUNT_PERMISSION_DENIED")
        self.assertEqual(activity[1]["status"], "RATE_LIMITED")

    def test_activity_unsupported_destination_and_invalid_response_are_distinguished(self):
        rows = complete_searches()
        rows[-1]["result"] = {"daily_activity_results": [
            {"date": "2027-02-20", "status": "unavailable", "error_category": "unsupported_destination"},
            {"date": "2027-02-21", "status": "unavailable", "error_category": "invalid_response"},
        ]}
        outcomes = required_search_outcomes(rows, self.dates)
        activity = [item for item in outcomes if item["search"] == "activity"]
        self.assertEqual(activity[0]["status"], "INVALID_ARGUMENTS")
        self.assertEqual(activity[1]["status"], "INVALID_RESPONSE")

    def test_successful_range_search_allows_dates_with_no_operational_activity(self):
        rows = complete_searches()
        rows[-1]["result"]["provider_status"] = "SUCCESS"
        rows[-1]["result"]["availability_status"] = "MISSING_PASSENGER_AGES"
        rows[-1]["result"]["daily_activity_results"][1] = {
            "date": "2027-02-21", "status": "no_results",
            "error_category": "no_operational_activities_for_date",
        }
        outcomes = required_search_outcomes(rows, self.dates)
        empty_day = next(item for item in outcomes if item.get("date") == "2027-02-21")
        self.assertEqual(empty_day["status"], "NO_RESULTS")
        self.assertFalse(empty_day["mandatory"])
        self.assertFalse(any(
            item["mandatory"] and item["status"] != "SUCCESS" for item in outcomes
        ))


if __name__ == "__main__":
    unittest.main()
