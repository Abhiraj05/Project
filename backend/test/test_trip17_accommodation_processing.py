"""Trip 17 accommodation-processing regression tests.

These mirror the fixed _reconcile_itinerary_costs contract for environments
where importing services.llm_services is blocked by missing langchain:
- a matching hotel rate (including case/whitespace ID differences) assigns
  the provider's complete-stay total directly to cost_breakdown.accommodation;
- the amount is never multiplied by nights or travellers;
- with no usable rate, accommodation stays 0/unavailable while the hotel
  recommendation's provider_id and price_note survive untouched.

The authoritative tests against the real production function source live in
test_accommodation_rate_assignment.py.
"""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _reconcile_itinerary_costs_extracted(normalized, provider_results, allocation):
    """Mirror of the fixed hotel branch of _reconcile_itinerary_costs."""
    normalized = dict(normalized)
    breakdown = dict(normalized.get("cost_breakdown") or {})
    provenance = {}
    limitations = list(normalized.get("data_limitations") or [])

    breakdown["flights"] = 0
    provenance["flights"] = "unavailable"

    hotel_total = None
    selected_hotel_id = None
    recommendations = normalized.get("accommodation_recommendations", [])
    if recommendations and isinstance(recommendations[0], dict):
        selected_hotel_id = recommendations[0].get("provider_id")
    selected_hotel_key = (
        str(selected_hotel_id).strip().casefold()
        if selected_hotel_id not in (None, "") else None
    )

    rate_search_found = False
    for row in provider_results:
        if not str(row.get("tool", "")).endswith("__search_hotel_rates") or row.get("status") != "success":
            continue
        rate_search_found = True
        data = row.get("data", row.get("result"))
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (TypeError, ValueError):
                data = None

        def find_rate(node: Any, matched_hotel: bool = False) -> None:
            nonlocal hotel_total
            if hotel_total is not None:
                return
            if isinstance(node, dict):
                hotel_id = node.get("hotelId") or node.get("hotel_id")
                hotel_key = (
                    str(hotel_id).strip().casefold()
                    if hotel_id not in (None, "") else None
                )
                if hotel_key is not None and (
                    not selected_hotel_key or hotel_key != selected_hotel_key
                ):
                    return
                matched_hotel = matched_hotel or (
                    hotel_key is not None and selected_hotel_key is not None
                    and hotel_key == selected_hotel_key
                )
                retail = (
                    node.get("retailRate") or node.get("retail_rate")
                    or node.get("offerRetailRate")
                )
                total = retail.get("total") if isinstance(retail, dict) else None
                totals = total if isinstance(total, list) else [total]
                for item in totals if matched_hotel else []:
                    if not isinstance(item, dict) or str(item.get("currency", "")).upper() != "INR":
                        continue
                    raw_amount = item.get("amount")
                    if raw_amount is None:
                        raw_amount = item.get("total")
                    try:
                        amount = float(raw_amount)
                    except (TypeError, ValueError):
                        continue
                    if amount > 0:
                        hotel_total = amount
                        return
                for child in node.values():
                    find_rate(child, matched_hotel)
            elif isinstance(node, list):
                for child in node:
                    find_rate(child, matched_hotel)
        find_rate(data)

    if hotel_total is None:
        breakdown["accommodation"] = 0
        provenance["accommodation"] = "unavailable"
        if rate_search_found and selected_hotel_id:
            limitations.append("Hotel rate search was performed but no INR rate was found for the selected accommodation.")
        else:
            limitations.append("No usable live INR hotel stay quote was returned.")
    else:
        breakdown["accommodation"] = hotel_total
        provenance["accommodation"] = "verified"

    breakdown["food"] = float(allocation.food_inr)
    breakdown["transportation"] = float(allocation.transportation_inr)
    provenance["food"] = "estimated"
    provenance["transportation"] = "estimated"
    breakdown["activities"] = 0
    provenance["activities"] = "unavailable"

    normalized["cost_breakdown"] = breakdown
    normalized["cost_provenance"] = provenance
    normalized["data_limitations"] = limitations[:8]
    return normalized


class Trip17AccommodationProcessingTest(unittest.TestCase):

    def setUp(self):
        self.gemini_output = {
            "origin": "Goa",
            "destination": "London",
            "departure_date": "2026-12-30",
            "return_date": "2027-01-17",
            "travelers": 2,
            "total_budget": 1000000,
            "estimated_total_cost": 621565.94,
            "currency": "INR",
            "summary": "Trip 17 reference itinerary.",
            "cost_breakdown": {
                "flights": 205232,
                "accommodation": 276232.94,
                "food": 140000,
                "transportation": 0,
                "activities": 0,
            },
            "accommodation_recommendations": [{
                "name": "The Marble Arch Hotel, by Thistle",
                "provider_id": "lp19c23",
                "details": "A 4-star hotel near Marble Arch.",
                "price_note": "Total stay cost for 2 travelers is 276232.94 INR.",
            }],
            "days": [],
        }
        self.allocation = SimpleNamespace(food_inr=140000, transportation_inr=60000)

    def test_gemini_output_initial_state(self):
        self.assertEqual(self.gemini_output["cost_breakdown"]["accommodation"], 276232.94)
        self.assertEqual(self.gemini_output["accommodation_recommendations"][0]["provider_id"], "lp19c23")
        self.assertIn("276232.94 INR", self.gemini_output["accommodation_recommendations"][0]["price_note"])

    def test_hotel_identity_fields_survive_processing(self):
        result = _reconcile_itinerary_costs_extracted(
            self.gemini_output, [], self.allocation
        )
        recommendation = result["accommodation_recommendations"][0]
        self.assertEqual(recommendation["provider_id"], "lp19c23")
        self.assertIn("276232.94 INR", recommendation["price_note"])

    def test_reconciliation_without_provider_results(self):
        result = _reconcile_itinerary_costs_extracted(
            self.gemini_output, [], self.allocation
        )
        self.assertEqual(result["cost_breakdown"]["accommodation"], 0)
        self.assertEqual(result["cost_provenance"]["accommodation"], "unavailable")

    def test_reconciliation_with_matching_provider_result(self):
        provider_results = [{
            "tool": "nuitee__search_hotel_rates",
            "status": "success",
            "data": {"data": [{
                "hotelId": "lp19c23",
                "retailRate": {"total": [{"amount": 276232.94, "currency": "INR"}]},
            }]},
        }]
        result = _reconcile_itinerary_costs_extracted(
            self.gemini_output, provider_results, self.allocation
        )
        self.assertEqual(result["cost_breakdown"]["accommodation"], 276232.94)
        self.assertEqual(result["cost_provenance"]["accommodation"], "verified")

    def test_reconciliation_with_case_mismatched_provider_result(self):
        """Case/whitespace differences in hotel IDs now resolve, not fail."""
        provider_results = [{
            "tool": "nuitee__search_hotel_rates",
            "status": "success",
            "data": {"data": [{
                "hotelId": " LP19C23 ",
                "retailRate": {"total": [{"amount": 276232.94, "currency": "INR"}]},
            }]},
        }]
        result = _reconcile_itinerary_costs_extracted(
            self.gemini_output, provider_results, self.allocation
        )
        self.assertEqual(result["cost_breakdown"]["accommodation"], 276232.94)
        self.assertEqual(result["cost_provenance"]["accommodation"], "verified")

    def test_full_pipeline_value_boundaries(self):
        stage1 = self.gemini_output["cost_breakdown"]["accommodation"]
        self.assertEqual(stage1, 276232.94)

        provider_results = [{
            "tool": "nuitee__search_hotel_rates",
            "status": "success",
            "data": {"data": [{
                "hotelId": "lp19c23",
                "retailRate": {"total": [{"amount": 276232.94, "currency": "INR"}]},
            }]},
        }]
        result = _reconcile_itinerary_costs_extracted(
            self.gemini_output, provider_results, self.allocation
        )
        self.assertEqual(result["cost_breakdown"]["accommodation"], 276232.94)
        self.assertIn(
            "276232.94",
            result["accommodation_recommendations"][0]["price_note"],
        )


if __name__ == "__main__":
    unittest.main()
