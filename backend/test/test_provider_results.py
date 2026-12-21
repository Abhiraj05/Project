import unittest

from services.provider_results import collect_provider_ids, normalize_provider_result


class ProviderResultTests(unittest.TestCase):
    def test_normalizes_mcp_text_and_preserves_price_currency_and_id(self):
        result = normalize_provider_result({
            "tool": "geoapify__search_places",
            "arguments": {"category": "catering.restaurant"},
            "result": '{"results":[{"place_id":"restaurant-7","name":"Example Bistro","lat":12.9,"lon":77.6,"price":{"amount":40,"currency":"USD"}}]}',
        })
        self.assertEqual(result.status, "success")
        self.assertEqual(collect_provider_ids(result), {"restaurant-7"})
        self.assertEqual(result.records[0].amount, 40)
        self.assertEqual(result.records[0].currency, "USD")
        self.assertEqual(result.records[0].latitude, 12.9)

    def test_marks_malformed_and_empty_provider_results(self):
        malformed = normalize_provider_result({"tool": "nuitee__search_experience_tours", "result": "not json"})
        empty = normalize_provider_result({"tool": "nuitee__get_data_hotels", "result": "{}"})
        self.assertEqual(malformed.status, "malformed")
        self.assertEqual(empty.status, "empty")

    def test_marks_negative_price_as_invalid_provider_data(self):
        result = normalize_provider_result({
            "tool": "nuitee__search_experience_tours",
            "result": {"data": [{"id": "tour-1", "name": "Museum", "price": -1}]},
        })
        self.assertEqual(result.status, "malformed")
        self.assertEqual(result.error_category, "invalid_provider_field")


if __name__ == "__main__":
    unittest.main()
