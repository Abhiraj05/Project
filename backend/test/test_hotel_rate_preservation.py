"""Test hotel rate preservation across multiple hotels in Nuitee rate search responses."""

import unittest
import sys
from pathlib import Path

# Add backend to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from mcp_integration.runtime import _project_result_fields, _HOTEL_FIELDS


class TestHotelRatePreservation(unittest.TestCase):
    """Test that hotel rates are preserved for each hotel, not reduced to cheapest."""

    def test_multiple_hotel_rates_preserved_with_flag(self):
        """Test that all hotel rates are preserved when preserve_hotel_rates=True."""
        mock_rate_response = {
            "data": [
                {
                    "hotelId": "lp31b8d",
                    "retailRate": {"total": [{"amount": 276232.94, "currency": "INR"}]},
                    "roomTypes": [{"name": "Standard"}]
                },
                {
                    "hotelId": "lp1bee9",
                    "retailRate": {"total": [{"amount": 391145.03, "currency": "INR"}]},
                    "roomTypes": [{"name": "Deluxe"}]
                },
                {
                    "hotelId": "lp3f160",
                    "retailRate": {"total": [{"amount": 407874.60, "currency": "INR"}]},
                    "roomTypes": [{"name": "Suite"}]
                },
                {
                    "hotelId": "lp19e0b",
                    "retailRate": {"total": [{"amount": 745699.18, "currency": "INR"}]},
                    "roomTypes": [{"name": "Premium"}]
                }
            ]
        }

        result = _project_result_fields(
            mock_rate_response,
            _HOTEL_FIELDS,
            max_items=20,
            preserve_hotel_rates=True
        )

        # Verify all 4 hotels are preserved
        self.assertIn("data", result)
        self.assertEqual(len(result["data"]), 4)
        
        # Verify each hotel has correct ID and rate
        hotel_ids = [hotel["hotelId"] for hotel in result["data"]]
        self.assertIn("lp31b8d", hotel_ids)
        self.assertIn("lp1bee9", hotel_ids)
        self.assertIn("lp3f160", hotel_ids)
        self.assertIn("lp19e0b", hotel_ids)
        
        # Verify Royal Lancaster (lp19e0b) has correct rate
        royal_lancaster = next(h for h in result["data"] if h["hotelId"] == "lp19e0b")
        self.assertEqual(royal_lancaster["retailRate"]["total"][0]["amount"], 745699.18)
        self.assertEqual(royal_lancaster["retailRate"]["total"][0]["currency"], "INR")

    def test_multiple_hotel_rates_all_rows_survive_compaction(self):
        """Nested hotel rows survive projection regardless of the flag.

        `_best_single_result` only applies to a depth-0 result list; hotel
        payloads nest rows under a `data` wrapper, so every hotel keeps its
        own ID and rate association (Trip 16 preservation contract).
        """
        mock_rate_response = {
            "data": [
                {
                    "hotelId": "lp31b8d",
                    "retailRate": {"total": [{"amount": 276232.94, "currency": "INR"}]},
                },
                {
                    "hotelId": "lp19e0b",
                    "retailRate": {"total": [{"amount": 745699.18, "currency": "INR"}]},
                }
            ]
        }

        result = _project_result_fields(
            mock_rate_response,
            _HOTEL_FIELDS,
            max_items=20,
            preserve_hotel_rates=False
        )

        # Every nested hotel row survives with its own rate, not just cheapest.
        self.assertIn("data", result)
        self.assertEqual(len(result["data"]), 2)
        returned_ids = {hotel["hotelId"] for hotel in result["data"]}
        self.assertEqual(returned_ids, {"lp31b8d", "lp19e0b"})
        for hotel in result["data"]:
            expected = 745699.18 if hotel["hotelId"] == "lp19e0b" else 276232.94
            self.assertEqual(hotel["retailRate"]["total"][0]["amount"], expected)

    def test_hotel_metadata_search_preserves_candidates(self):
        """Metadata candidates nested under `data` also survive projection.

        The LLM receives every metadata candidate so it can select any hotel;
        ID/price association is preserved for each row.
        """
        mock_metadata_response = {
            "data": [
                {"hotel_id": "lp19e0b", "name": "Royal Lancaster", "price": 500},
                {"hotel_id": "lp31b8d", "name": "Park Plaza", "price": 300},
            ]
        }

        result = _project_result_fields(
            mock_metadata_response,
            _HOTEL_FIELDS,
            max_items=20,
            preserve_hotel_rates=False
        )

        self.assertIn("data", result)
        self.assertEqual(len(result["data"]), 2)
        returned_ids = {row["hotel_id"] for row in result["data"]}
        self.assertEqual(returned_ids, {"lp19e0b", "lp31b8d"})

    def test_selected_hotel_matches_its_own_rate(self):
        """Test end-to-end: selected hotel ID must match its rate."""
        # This simulates the reconciliation scenario
        rate_response = {
            "data": [
                {
                    "hotelId": "lp31b8d",
                    "name": "Park Plaza",
                    "retailRate": {"total": [{"amount": 276232.94, "currency": "INR"}]},
                },
                {
                    "hotelId": "lp19e0b",
                    "name": "Royal Lancaster",
                    "retailRate": {"total": [{"amount": 745699.18, "currency": "INR"}]},
                }
            ]
        }

        compacted = _project_result_fields(
            rate_response,
            _HOTEL_FIELDS,
            max_items=20,
            preserve_hotel_rates=True
        )

        # Verify both hotels and their rates are present
        self.assertEqual(len(compacted["data"]), 2)
        
        # Find Royal Lancaster
        royal = next((h for h in compacted["data"] if h["hotelId"] == "lp19e0b"), None)
        self.assertIsNotNone(royal)
        self.assertEqual(royal["name"], "Royal Lancaster")
        self.assertEqual(royal["retailRate"]["total"][0]["amount"], 745699.18)
        
        # Find Park Plaza
        park = next((h for h in compacted["data"] if h["hotelId"] == "lp31b8d"), None)
        self.assertIsNotNone(park)
        self.assertEqual(park["name"], "Park Plaza")
        self.assertEqual(park["retailRate"]["total"][0]["amount"], 276232.94)

    def test_hotel_rate_above_budget_preserved(self):
        """Test that expensive hotel rates are not silently discarded."""
        mock_rate_response = {
            "data": [
                {
                    "hotelId": "luxury_hotel",
                    "retailRate": {"total": [{"amount": 999999.99, "currency": "INR"}]},
                }
            ]
        }

        result = _project_result_fields(
            mock_rate_response,
            _HOTEL_FIELDS,
            max_items=20,
            preserve_hotel_rates=True
        )

        # Even if above budget, rate must be preserved
        self.assertEqual(len(result["data"]), 1)
        self.assertEqual(result["data"][0]["hotelId"], "luxury_hotel")
        self.assertEqual(result["data"][0]["retailRate"]["total"][0]["amount"], 999999.99)

    def test_missing_rate_for_hotel(self):
        """Test hotel with no rate is still preserved in structure."""
        mock_rate_response = {
            "data": [
                {"hotelId": "hotel_with_rate", "retailRate": {"total": [{"amount": 1000, "currency": "INR"}]}},
                {"hotelId": "hotel_no_rate", "name": "No Rate Hotel"},
            ]
        }

        result = _project_result_fields(
            mock_rate_response,
            _HOTEL_FIELDS,
            max_items=20,
            preserve_hotel_rates=True
        )

        self.assertEqual(len(result["data"]), 2)
        hotel_ids = [h["hotelId"] for h in result["data"]]
        self.assertIn("hotel_with_rate", hotel_ids)
        self.assertIn("hotel_no_rate", hotel_ids)


if __name__ == "__main__":
    unittest.main()
