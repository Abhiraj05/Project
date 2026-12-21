import unittest
import json
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from langchain_google_genai.chat_models import GoogleAPIError, GoogleAuthenticationError, GoogleRateLimitError
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel

from schemas.trip_plan_schema import CustomTripItinerary, TripBudgetAllocation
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


def successful_provider_searches():
    return [
        {"tool": "ignav__search_flights", "status": "success", "result": {"itineraries": [{"id": "flight-1", "price": 10000}]}},
        {"tool": "nuitee__get_data_hotels", "status": "success", "result": {"hotelIds": ["hotel-1"]}},
        {"tool": "geoapify__search_places", "status": "success", "arguments": {"category": "catering.restaurant"}, "result": {"results": [{"place_id": "restaurant-1", "name": "Cafe"}]}},
        {"tool": "search_daily_activities", "status": "success", "result": {"daily_activity_results": [
            {"date": "2027-02-20", "status": "success", "result": {"tours": [{"id": "tour-1", "name": "Museum"}]}},
            {"date": "2027-02-21", "status": "success", "result": {"tours": [{"id": "tour-2", "name": "Garden"}]}},
        ]}},
    ]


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

    def test_single_option_and_activity_limits_are_validated(self):
        data = itinerary_data()
        data["flight_information"]["flight_options"] = [{"id": "one"}, {"id": "two"}]
        with self.assertRaises(ValueError):
            CustomTripItinerary.model_validate(data)

        data = itinerary_data()
        data["days"][0]["activities"].append({"name": "Second activity"})
        with self.assertRaises(ValueError):
            CustomTripItinerary.model_validate(data)

    def test_data_limitations_force_incomplete_budget_status(self):
        itinerary = CustomTripItinerary.model_validate(
            itinerary_data(
                budget_status="within_budget",
                data_limitations=["Hotel price was not available for the requested dates."],
            )
        )
        self.assertEqual(itinerary.budget_status, "incomplete")


class TripGenerationServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        class FakeBudgetModel:
            async def ainvoke(self, messages):
                trip = json.loads(messages[1].content)
                departure = date.fromisoformat(trip["departure_date"]) if isinstance(trip["departure_date"], str) else trip["departure_date"]
                return {
                    "currency": "INR", "flights_inr": 0, "accommodation_inr": 0,
                    "food_inr": 0, "activities_inr": 0, "transportation_inr": 0,
                    "other_inr": trip["total_budget"],
                    "daily_food": [
                        {"date": (departure + timedelta(days=i)).isoformat(), "amount_inr": 0}
                        for i in range((date.fromisoformat(str(trip["return_date"])) - departure).days + 1)
                    ],
                    "daily_activities": [
                        {"date": (departure + timedelta(days=i)).isoformat(), "amount_inr": 0}
                        for i in range((date.fromisoformat(str(trip["return_date"])) - departure).days + 1)
                    ],
                }

        class FakeSearchModel:
            async def ainvoke(self, _messages):
                return AIMessage(content="No more searches are needed.")

        self.budget_patch = patch.object(
            llm_services, "get_structured_budget_model", return_value=FakeBudgetModel()
        )
        self.tools_patch = patch.object(
            llm_services, "get_trip_search_tools", new=AsyncMock(return_value=[])
        )
        self.model_patch = patch.object(
            llm_services.llm.__class__, "bind_tools", return_value=FakeSearchModel()
        )
        self.budget_patch.start()
        self.tools_patch.start()
        self.model_patch.start()
        self.addCleanup(self.budget_patch.stop)
        self.addCleanup(self.tools_patch.stop)
        self.addCleanup(self.model_patch.stop)
        self.search_rounds_method = llm_services.Generate_Trip_Service._run_search_rounds
        self.search_round_patch = patch.object(
            llm_services.Generate_Trip_Service,
            "_run_search_rounds",
            new=AsyncMock(return_value=successful_provider_searches()),
        )
        self.search_round_patch.start()
        self.addCleanup(self.search_round_patch.stop)

    async def test_missing_required_provider_searches_stop_before_final_model(self):
        final_model = SimpleNamespace(ainvoke=AsyncMock())
        request = {
            "origin": "New York", "destination": "Paris",
            "departure_date": date(2027, 2, 20), "return_date": date(2027, 2, 21),
            "travelers": 2, "total_budget": 50000,
        }

        with patch.object(
            llm_services.Generate_Trip_Service,
            "_run_search_rounds",
            new=AsyncMock(return_value=[]),
        ), patch.object(llm_services, "get_structured_trip_model", return_value=final_model):
            with self.assertRaises(HTTPException) as raised:
                await llm_services.Generate_Trip_Service.generate_trip(request)

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.detail["error"]["code"], "REQUIRED_PROVIDER_SEARCH_FAILED")
        self.assertEqual(raised.exception.detail["error"]["details"][0]["search"], "flight")
        final_model.ainvoke.assert_not_awaited()

    async def test_generated_result_is_capped_before_pydantic_validation(self):
        data = itinerary_data()
        data["flight_information"]["flight_options"] = [
            {"id": "chosen"}, {"id": "extra"}
        ]
        long_provider_id = "provider-" + ("x" * 180)
        data["days"][0]["activities"][0]["provider_id"] = None

        class FakeStructuredModel:
            async def ainvoke(self, _messages):
                return data

        request = {
            "origin": "New York", "destination": "Paris",
            "departure_date": date(2027, 2, 20), "return_date": date(2027, 2, 21),
            "travelers": 2, "total_budget": 50000,
        }
        with patch.object(llm_services, "get_structured_trip_model", return_value=FakeStructuredModel()), patch.object(
            llm_services.Generate_Trip_Service, "_validate_provider_references"
        ):
            result = await llm_services.Generate_Trip_Service.generate_trip(request)

        self.assertEqual(len(result["flight_information"]["flight_options"]), 1)
        self.assertEqual(result["flight_information"]["flight_options"][0]["id"], "chosen")
        self.assertIsNone(result["days"][0]["activities"][0]["provider_id"])
        self.assertEqual(
            CustomTripItinerary.model_validate(
                itinerary_data(days=[
                    {"day_number": 1, "date": "2027-02-20", "title": "One", "activities": [{"name": "a", "provider_id": long_provider_id}]},
                    {"day_number": 2, "date": "2027-02-21", "title": "Two", "activities": [{"name": "b"}]},
                ])
            ).days[0].activities[0].provider_id,
            long_provider_id,
        )

    async def test_empty_flight_placeholder_is_not_reported_as_success(self):
        data = itinerary_data()
        data["flight_information"] = {
            "search_status": "success", "flight_options": [{}]
        }

        class FakeStructuredModel:
            async def ainvoke(self, _messages):
                return data

        normalized = llm_services._normalize_itinerary_cardinality(data)
        self.assertEqual(normalized["flight_information"]["search_status"], "unavailable")
        self.assertEqual(normalized["flight_information"]["flight_options"], [])

    async def test_mcp_tool_result_is_forwarded_to_final_gemini_stage(self):
        class SearchArgs(BaseModel):
            query: str

        async def provider_search(**_kwargs):
            return ('{"itineraries":[{"id":"flight-1","price":10000}]}', None)

        tool = StructuredTool(
            name="ignav__search_flights", description="search flights", args_schema=SearchArgs,
            coroutine=provider_search, response_format="content_and_artifact",
        )

        class FakeSearchModel:
            def __init__(self):
                self.round = 0

            async def ainvoke(self, _messages):
                self.round += 1
                if self.round == 1:
                    return AIMessage(content="", tool_calls=[{
                        "name": "ignav__search_flights", "args": {"query": "JFK to CDG"}, "id": "call-1"
                    }])
                return AIMessage(content="No more searches are needed.")

        class FakeStructuredModel:
            def __init__(self):
                self.messages = None

            async def ainvoke(self, messages):
                self.messages = messages
                return CustomTripItinerary.model_validate(itinerary_data(
                    flight_information={
                        "search_status": "success",
                        "flight_options": [{"id": "flight-1", "price": 10000}],
                    }
                ))

        request = {
            "origin": "New York", "destination": "Paris",
            "departure_date": date(2027, 2, 20), "return_date": date(2027, 2, 21),
            "travelers": 2, "total_budget": 50000,
        }
        model = FakeStructuredModel()
        real_run_search_rounds = self.search_rounds_method

        async def run_search_rounds_with_other_required_providers(*args, **kwargs):
            actual = await real_run_search_rounds(*args, **kwargs)
            return actual + [row for row in successful_provider_searches() if row["tool"] != "ignav__search_flights"]

        with patch.object(llm_services.Generate_Trip_Service, "_run_search_rounds", new=run_search_rounds_with_other_required_providers), patch.object(
            llm_services, "get_trip_search_tools", new=AsyncMock(return_value=[tool])
        ), patch.object(
            llm_services.llm.__class__, "bind_tools", return_value=FakeSearchModel()
        ), patch.object(llm_services, "get_structured_trip_model", return_value=model):
            await llm_services.Generate_Trip_Service.generate_trip(request)

        self.assertIn("flight-1", model.messages[1].content)

    async def test_daily_activity_results_survive_compaction_for_reference_validation(self):
        compact = llm_services.Generate_Trip_Service._compact_results([
            {
                "tool": "search_daily_activities",
                "status": "success",
                "result": {"daily_activity_results": [
                    {"date": "2027-02-20", "status": "success", "result": {
                        "activities": [{"id": "tour-1", "name": "Museum visit", "price": 1000, "currency": "INR"}]
                    }}
                ]},
            }
        ], date(2027, 2, 20), date(2027, 2, 20))

        normalized = [
            llm_services.normalize_provider_result(row).model_dump(exclude_none=True)
            for row in compact
        ]
        ids = set().union(*(
            llm_services.collect_provider_ids(
                llm_services.NormalizedProviderResult.model_validate(row)
            ) for row in normalized
        ))
        self.assertIn("tour-1", ids)

    def test_budget_conflict_uses_cheapest_candidate_not_every_candidate(self):
        allocation = {
            "currency": "INR", "flights_inr": 10000, "accommodation_inr": 10000,
            "food_inr": 5000, "activities_inr": 5000, "transportation_inr": 0,
            "other_inr": 0, "daily_food": [], "daily_activities": [],
        }
        results = [{
            "tool": "ignav__search_flights", "provider": "ignav", "status": "success",
            "arguments": {}, "records": [
                {"provider_id": "expensive", "amount": 30000, "currency": "INR"},
                {"provider_id": "cheap", "amount": 9000, "currency": "INR"},
            ], "data": {},
        }]
        self.assertEqual(
            llm_services.Generate_Trip_Service._budget_price_conflicts(
                results, TripBudgetAllocation.model_validate(allocation)
            ), []
        )

    async def test_invalid_gemini_key_is_reported_without_retry(self):
        class FakeBudgetModel:
            async def ainvoke(self, _messages):
                raise GoogleAuthenticationError("invalid API key")

        request = {
            "origin": "New York", "destination": "Paris",
            "departure_date": date(2027, 2, 20), "return_date": date(2027, 2, 21),
            "travelers": 2, "total_budget": 50000,
        }
        with patch.object(llm_services, "get_structured_budget_model", return_value=FakeBudgetModel()):
            with self.assertRaises(HTTPException) as raised:
                await llm_services.Generate_Trip_Service.generate_trip(request)
        self.assertEqual(raised.exception.status_code, 502)
        self.assertIn("configuration is invalid", raised.exception.detail)

    async def test_gemini_quota_error_is_reported_as_rate_limit(self):
        class FakeBudgetModel:
            async def ainvoke(self, _messages):
                raise GoogleRateLimitError("quota exceeded")

        request = {
            "origin": "New York", "destination": "Paris",
            "departure_date": date(2027, 2, 20), "return_date": date(2027, 2, 21),
            "travelers": 2, "total_budget": 50000,
        }
        with patch.object(llm_services, "get_structured_budget_model", return_value=FakeBudgetModel()):
            with self.assertRaises(HTTPException) as raised:
                await llm_services.Generate_Trip_Service.generate_trip(request)
        self.assertEqual(raised.exception.status_code, 429)

    async def test_persistent_gemini_unavailable_is_reported_as_503(self):
        class FakeBudgetModel:
            async def ainvoke(self, _messages):
                raise GoogleAPIError(503, {"error": {"status": "UNAVAILABLE"}})

        request = {
            "origin": "New York", "destination": "Paris",
            "departure_date": date(2027, 2, 20), "return_date": date(2027, 2, 21),
            "travelers": 2, "total_budget": 50000,
        }
        with patch.object(llm_services, "get_structured_budget_model", return_value=FakeBudgetModel()):
            with self.assertRaises(HTTPException) as raised:
                await llm_services.Generate_Trip_Service.generate_trip(request)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.headers["Retry-After"], "2")

    async def test_validates_structured_response_against_the_request(self):
        itinerary = CustomTripItinerary.model_validate(itinerary_data())

        class FakeStructuredModel:
            calls = 0

            async def ainvoke(self, _messages):
                self.calls += 1
                return itinerary

        request = {
            "origin": "New York",
            "destination": "Paris",
            "departure_date": date(2027, 2, 20),
            "return_date": date(2027, 2, 21),
            "travelers": 2,
            "total_budget": 50000,
        }

        structured_model = FakeStructuredModel()
        with patch.object(llm_services, "get_structured_trip_model", return_value=structured_model), patch.object(
            llm_services.Generate_Trip_Service, "_validate_provider_references"
        ):
            result = await llm_services.Generate_Trip_Service.generate_trip(request)

        self.assertEqual(structured_model.calls, 1)
        self.assertEqual(result["origin"], "New York")
        self.assertEqual(result["destination"], "Paris")
        self.assertEqual(result["estimated_total_cost"], 28000)

    async def test_invalid_structured_response_returns_bad_gateway(self):
        class FakeStructuredModel:
            async def ainvoke(self, _messages):
                return {"origin": "New York"}

        request = {
            "origin": "New York",
            "destination": "Paris",
            "departure_date": date(2027, 2, 20),
            "return_date": date(2027, 2, 21),
            "travelers": 2,
            "total_budget": 50000,
        }

        with patch.object(llm_services, "get_structured_trip_model", return_value=FakeStructuredModel()):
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
