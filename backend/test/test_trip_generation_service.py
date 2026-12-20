import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from schemas.trip_plan_schema import CustomTripItinerary
from services import llm_services
from services.trip_generation_service import Trip_Generation_Service
from schemas.trip_plan_schema import TripPlanCreate


def itinerary_data(**updates):
    data = {
        "origin": "New York",
        "destination": "Paris",
        "departure_date": "2027-02-20",
        "return_date": "2027-02-21",
        "travelers": 2,
        "total_budget": 50000,
        "estimated_total_cost": 49000,
        "currency": "INR",
        "summary": "A concise two-day Paris itinerary.",
        "cost_breakdown": {
            "flights": 10000,
            "accommodation": 10000,
            "food": 3000,
            "transportation": 2000,
            "activities": 3000,
        },
        "flight_information": {
            "search_status": "success",
            "flight_options": [{"price": 10000}],
        },
        "days": [
            {
                "day_number": 1,
                "date": "2027-02-20",
                "title": "Arrival",
                "activities": [{"name": "Explore nearby streets"}],
            },
            {
                "day_number": 2,
                "date": "2027-02-21",
                "title": "Departure",
                "activities": [{"name": "Visit a local market"}],
            },
        ],
    }
    data.update(updates)
    return data


class CustomTripItineraryTests(unittest.TestCase):
    def test_computes_total_and_accepts_optional_details(self):
        itinerary = CustomTripItinerary.model_validate(itinerary_data())

        self.assertEqual(itinerary.estimated_total_cost, 28000)
        self.assertIsNone(itinerary.days[0].activities[0].time)
        self.assertEqual(itinerary.days[0].activities[0].estimated_cost, 0)
        self.assertEqual(itinerary.practical_tips, [])
        self.assertEqual(itinerary.accommodation_recommendations, [])
        self.assertEqual(itinerary.restaurant_recommendations, [])

    def test_over_budget_plan_is_reported_instead_of_rejected(self):
        itinerary = CustomTripItinerary.model_validate(
            itinerary_data(total_budget=25000, budget_status="within_budget")
        )

        self.assertEqual(itinerary.estimated_total_cost, 28000)
        self.assertEqual(itinerary.budget_status, "over_budget")


class TripGenerationServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_validates_structured_response_against_the_request(self):
        itinerary = CustomTripItinerary.model_validate(itinerary_data())

        class FakeAgent:
            async def ainvoke(self, _payload):
                return {"structured_response": itinerary}

        request = {
            "origin": "New York",
            "destination": "Paris",
            "departure_date": date(2027, 2, 20),
            "return_date": date(2027, 2, 21),
            "travelers": 2,
            "total_budget": 50000,
        }

        with patch.object(llm_services, "get_travel_agent", return_value=FakeAgent()):
            result = await llm_services.Generate_Trip_Service.generate_trip(request)

        self.assertEqual(result["origin"], "New York")
        self.assertEqual(result["destination"], "Paris")
        self.assertEqual(result["estimated_total_cost"], 28000)

    async def test_invalid_structured_response_returns_bad_gateway(self):
        class FakeAgent:
            async def ainvoke(self, _payload):
                return {"structured_response": {"origin": "New York"}}

        request = {
            "origin": "New York",
            "destination": "Paris",
            "departure_date": date(2027, 2, 20),
            "return_date": date(2027, 2, 21),
            "travelers": 2,
            "total_budget": 50000,
        }

        with patch.object(llm_services, "get_travel_agent", return_value=FakeAgent()):
            with self.assertRaises(HTTPException) as raised:
                await llm_services.Generate_Trip_Service.generate_trip(request)

        self.assertEqual(raised.exception.status_code, 502)


class TripPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_does_not_persist_when_itinerary_generation_fails(self):
        trip_request = TripPlanCreate(
            origin="New York",
            destination="Paris",
            departure_date=date(2027, 2, 20),
            return_date=date(2027, 2, 21),
            total_budget=50000,
            travelers=2,
        )
        db = SimpleNamespace(
            add=AsyncMock(),
            commit=AsyncMock(),
            refresh=AsyncMock(),
            rollback=AsyncMock(),
        )

        with patch.object(
            llm_services.Generate_Trip_Service,
            "generate_trip",
            AsyncMock(side_effect=HTTPException(status_code=502, detail="failed")),
        ):
            with self.assertRaises(HTTPException):
                await Trip_Generation_Service.generate_trip(
                    trip_request,
                    SimpleNamespace(id=7),
                    db,
                )

        db.add.assert_not_called()
        db.commit.assert_not_called()
