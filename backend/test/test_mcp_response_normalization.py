import json
import unittest
from types import SimpleNamespace

from mcp_integration.runtime import normalize_mcp_result


class MCPResponseNormalizationTests(unittest.TestCase):
    def test_structured_flight_response_is_normalized(self):
        response = SimpleNamespace(
            content=[],
            structuredContent={"itineraries": [{"id": "flight-1"}]},
            isError=False,
        )
        content, _ = normalize_mcp_result(response)
        self.assertEqual(content["itineraries"][0]["id"], "flight-1")

    def test_text_hotel_response_is_normalized(self):
        response = SimpleNamespace(
            content=[SimpleNamespace(text=json.dumps({"hotels": [{"id": "hotel-1"}]}))],
            structuredContent=None,
            isError=False,
        )
        content, _ = normalize_mcp_result(response)
        self.assertEqual(content["hotels"][0]["id"], "hotel-1")

    def test_error_flag_is_preserved_as_safe_error_status(self):
        response = SimpleNamespace(
            content=[SimpleNamespace(text="provider failure")],
            structuredContent=None,
            isError=True,
        )
        content, _ = normalize_mcp_result(response)
        self.assertEqual(content["status"], "error")

    def test_none_and_empty_responses_normalize_safely(self):
        self.assertEqual(normalize_mcp_result(None)[0], None)
        self.assertEqual(normalize_mcp_result([])[0], [])

    def test_malformed_structured_content_is_not_assumed_usable(self):
        response = SimpleNamespace(
            content=[],
            structuredContent=["not", "a", "provider", "object"],
            isError=False,
        )
        content, _ = normalize_mcp_result(response)
        self.assertEqual(content, ["not", "a", "provider", "object"])


if __name__ == "__main__":
    unittest.main()
