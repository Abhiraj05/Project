"""Focused tests for accommodation total assignment in _reconcile_itinerary_costs.

These tests execute the REAL production function source extracted from
backend/services/llm_services.py (via ast), so they validate the shipped code
rather than a copy. Only external modules the function needs (json, typing.Any)
and a flight-helper stub are injected; nothing under test is mocked.

Contract under test:
- The matching hotel's retailRate.total complete-stay amount is assigned
  directly to cost_breakdown.accommodation.
- The amount is never multiplied by nights or travellers.
- A valid matching rate is never overwritten with zero.
- Existing hotel-ID matching semantics (prune other hotels, require INR,
  zero/unavailable when no usable rate exists) are preserved.
"""

import ast
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_ROOT))

SOURCE_PATH = BACKEND_ROOT / "services" / "llm_services.py"


def load_real_reconcile_function():
    """Extract and exec the genuine _reconcile_itinerary_costs source."""
    source = SOURCE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    function_node = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_reconcile_itinerary_costs"
    )
    segment = ast.get_source_segment(source, function_node)
    namespace = {
        "json": json,
        "Any": Any,
        # The flight branch is not under test; a None-returning stub keeps the
        # function runnable without importing langchain-dependent helpers.
        "_usable_flight_itinerary": lambda data: None,
    }
    exec(compile(segment, str(SOURCE_PATH), "exec"), namespace)
    return namespace["_reconcile_itinerary_costs"]


reconcile = load_real_reconcile_function()


def base_itinerary(accommodation_recommendation=None):
    """Minimal valid itinerary dict shaped like Gemini's structured output."""
    return {
        "origin": "Goa",
        "destination": "London",
        "departure_date": "2026-12-30",
        "return_date": "2027-01-17",
        "travelers": 2,
        "total_budget": 1000000,
        "currency": "INR",
        "summary": "Trip 17 reference itinerary.",
        "cost_breakdown": {
            "flights": 205232,
            "accommodation": 276232.94,
            "food": 140000,
            "transportation": 0,
            "activities": 0,
        },
        "accommodation_recommendations": [accommodation_recommendation],
        "days": [],
    }


def rate_row(payload):
    return {
        "tool": "nuitee__search_hotel_rates",
        "status": "success",
        "data": payload,
    }


ALLOCATION = SimpleNamespace(food_inr=140000, transportation_inr=60000)


class AccommodationRateAssignmentTests(unittest.TestCase):

    def test_matching_hotel_total_assigned_directly(self):
        """Trip 17 reference case: selected hotel's own complete-stay total."""
        itinerary = base_itinerary({
            "name": "The Marble Arch Hotel, by Thistle",
            "provider_id": "lp19c23",
            "price_note": "Total stay cost for 2 travelers is 276232.94 INR.",
        })
        provider_results = [rate_row({
            "data": [{
                "hotelId": "lp19c23",
                "retailRate": {"total": [{"amount": 276232.94, "currency": "INR"}]},
            }],
        })]

        result = reconcile(itinerary, provider_results, ALLOCATION)

        self.assertEqual(result["cost_breakdown"]["accommodation"], 276232.94)
        self.assertEqual(result["cost_provenance"]["accommodation"], "verified")

    def test_total_not_multiplied_by_nights_or_travellers(self):
        """18 nights / 2 travellers must not scale the returned stay total."""
        itinerary = base_itinerary({"name": "Stay", "provider_id": "hotel-1"})
        provider_results = [rate_row({
            "data": [{
                "hotelId": "hotel-1",
                "retailRate": {"total": [{"amount": 100.0, "currency": "INR"}]},
            }],
        })]

        result = reconcile(itinerary, provider_results, ALLOCATION)

        self.assertEqual(result["cost_breakdown"]["accommodation"], 100.0)
        self.assertNotEqual(result["cost_breakdown"]["accommodation"], 3600.0)

    def test_selected_hotel_not_first_keeps_own_rate(self):
        """A cheaper first result must never leak onto the selected hotel."""
        itinerary = base_itinerary({"name": "Selected", "provider_id": "lp19e0b"})
        provider_results = [rate_row({
            "data": [
                {"hotelId": "lp31b8d",
                 "retailRate": {"total": [{"amount": 276232.94, "currency": "INR"}]}},
                {"hotelId": "lp19e0b",
                 "retailRate": {"total": [{"amount": 745699.18, "currency": "INR"}]}},
            ],
        })]

        result = reconcile(itinerary, provider_results, ALLOCATION)

        self.assertEqual(result["cost_breakdown"]["accommodation"], 745699.18)
        self.assertNotEqual(result["cost_breakdown"]["accommodation"], 276232.94)

    def test_hotel_id_case_and_whitespace_differences_still_match(self):
        """lp19c23 vs ' LP19C23 ' must resolve to the same provider hotel."""
        itinerary = base_itinerary({"name": "Case", "provider_id": "lp19c23"})
        provider_results = [rate_row({
            "data": [{
                "hotelId": " LP19C23 ",
                "retailRate": {"total": [{"amount": 276232.94, "currency": "INR"}]},
            }],
        })]

        result = reconcile(itinerary, provider_results, ALLOCATION)

        self.assertEqual(result["cost_breakdown"]["accommodation"], 276232.94)
        self.assertEqual(result["cost_provenance"]["accommodation"], "verified")

    def test_nested_roomtypes_rates_structure_supported(self):
        """Total buried under roomTypes[].rates[].retailRate is still found."""
        itinerary = base_itinerary({"name": "Nested", "provider_id": "hotel-9"})
        provider_results = [rate_row({
            "data": [{
                "hotelId": "hotel-9",
                "roomTypes": [{
                    "rates": [{
                        "retailRate": {"total": {"amount": 318000.0, "currency": "INR"}},
                    }],
                }],
            }],
        })]

        result = reconcile(itinerary, provider_results, ALLOCATION)

        self.assertEqual(result["cost_breakdown"]["accommodation"], 318000.0)

    def test_amount_exposed_under_total_key_is_used(self):
        """retailRate.total rows may expose the figure as 'total' not 'amount'."""
        itinerary = base_itinerary({"name": "Alt", "provider_id": "hotel-alt"})
        provider_results = [rate_row({
            "data": [{
                "hotelId": "hotel-alt",
                "retailRate": {"total": [{"total": 276232.94, "currency": "INR"}]},
            }],
        })]

        result = reconcile(itinerary, provider_results, ALLOCATION)

        self.assertEqual(result["cost_breakdown"]["accommodation"], 276232.94)

    def test_valid_rate_survives_without_being_overwritten_by_zero(self):
        """Explicit regression guard for the Trip 17 zero-overwrite defect."""
        itinerary = base_itinerary({"name": "Guard", "provider_id": "lp19c23"})
        itinerary["data_limitations"] = []
        provider_results = [rate_row({
            "data": [{
                "hotelId": "lp19c23",
                "retailRate": {"total": [{"amount": 276232.94, "currency": "INR"}]},
            }],
        })]

        result = reconcile(itinerary, provider_results, ALLOCATION)

        self.assertNotEqual(result["cost_breakdown"]["accommodation"], 0)
        self.assertEqual(result["cost_breakdown"]["accommodation"], 276232.94)

    def test_non_inr_rate_stays_unavailable(self):
        """Foreign-currency totals are never silently treated as INR."""
        itinerary = base_itinerary({"name": "USD", "provider_id": "hotel-usd"})
        provider_results = [rate_row({
            "data": [{
                "hotelId": "hotel-usd",
                "retailRate": {"total": [{"amount": 3200.0, "currency": "USD"}]},
            }],
        })]

        result = reconcile(itinerary, provider_results, ALLOCATION)

        self.assertEqual(result["cost_breakdown"]["accommodation"], 0)
        self.assertEqual(result["cost_provenance"]["accommodation"], "unavailable")
        self.assertIn(
            "no INR rate was found for the selected accommodation",
            " ".join(result["data_limitations"]),
        )

    def test_selected_hotel_absent_from_rate_rows_stays_unavailable(self):
        """A different hotel's rate must never be attached to the selection."""
        itinerary = base_itinerary({"name": "Absent", "provider_id": "lp19c23"})
        provider_results = [rate_row({
            "data": [{
                "hotelId": "lp31b8d",
                "retailRate": {"total": [{"amount": 276232.94, "currency": "INR"}]},
            }],
        })]

        result = reconcile(itinerary, provider_results, ALLOCATION)

        self.assertEqual(result["cost_breakdown"]["accommodation"], 0)
        self.assertEqual(result["cost_provenance"]["accommodation"], "unavailable")

    def test_no_rate_search_row_stays_unavailable(self):
        """No rate search performed keeps the prior unavailable contract."""
        itinerary = base_itinerary({"name": "None", "provider_id": "hotel-x"})

        result = reconcile(itinerary, [], ALLOCATION)

        self.assertEqual(result["cost_breakdown"]["accommodation"], 0)
        self.assertEqual(result["cost_provenance"]["accommodation"], "unavailable")
        self.assertIn(
            "No usable live INR hotel stay quote was returned.",
            result["data_limitations"],
        )

    def test_multiple_hotels_each_keep_their_own_total(self):
        """Every returned hotel's rate stays associated with its own ID."""
        itinerary = base_itinerary({"name": "Third", "provider_id": "lp3f160"})
        provider_results = [rate_row({
            "data": [
                {"hotelId": "lp31b8d",
                 "retailRate": {"total": [{"amount": 276232.94, "currency": "INR"}]}},
                {"hotelId": "lp1bee9",
                 "retailRate": {"total": [{"amount": 391145.03, "currency": "INR"}]}},
                {"hotelId": "lp3f160",
                 "retailRate": {"total": [{"amount": 407874.60, "currency": "INR"}]}},
                {"hotelId": "lp19e0b",
                 "retailRate": {"total": [{"amount": 745699.18, "currency": "INR"}]}},
            ],
        })]

        result = reconcile(itinerary, provider_results, ALLOCATION)

        self.assertEqual(result["cost_breakdown"]["accommodation"], 407874.60)


if __name__ == "__main__":
    unittest.main()
