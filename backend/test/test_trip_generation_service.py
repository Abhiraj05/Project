import unittest
import json
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from langchain_google_genai.chat_models import GoogleAPIError, GoogleAuthenticationError, GoogleRateLimitError
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ValidationError

from schemas.trip_plan_schema import CustomTripItinerary, TripActivity, TripBudgetAllocation
from services import llm_services
from services.trip_generation_service import Trip_Generation_Service
from schemas.trip_plan_schema import TripPlanCreate
from mcp_integration.runtime import _prepare_tool_content, normalize_mcp_result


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

    def test_accepts_a_valid_three_day_itinerary(self):
        data = itinerary_data(return_date="2027-02-22")
        data["days"].append({
            "day_number": 3,
            "date": "2027-02-22",
            "title": "Departure",
            "activities": [{"name": "Visit a local market"}],
        })
        itinerary = CustomTripItinerary.model_validate(data)
        self.assertEqual(len(itinerary.days), 3)

    def test_missing_required_field_reports_its_location(self):
        data = itinerary_data()
        data.pop("summary")
        with self.assertRaises(ValidationError) as raised:
            CustomTripItinerary.model_validate(data)
        self.assertEqual(raised.exception.errors()[0]["loc"], ("summary",))

    def test_incorrect_day_sequence_reports_expected_and_received_values(self):
        data = itinerary_data()
        data["days"][1]["date"] = "2027-02-23"
        with self.assertRaises(ValidationError) as raised:
            CustomTripItinerary.model_validate(data)
        error = raised.exception.errors()[0]
        self.assertEqual(error["loc"], ())
        self.assertIn("day_number=2 and date=2027-02-23", error["msg"])
        self.assertIn("expected day_number=2 and date=2027-02-21", error["msg"])

    def test_missing_activity_name_is_rejected_as_nested_field_error(self):
        data = itinerary_data()
        data["days"][0]["activities"] = [{"description": "A walk"}]
        with self.assertRaises(ValidationError) as raised:
            CustomTripItinerary.model_validate(data)
        self.assertEqual(raised.exception.errors()[0]["loc"], ("days", 0, "activities", 0, "name"))

    def test_negative_cost_is_rejected(self):
        data = itinerary_data()
        data["cost_breakdown"]["food"] = -1
        with self.assertRaises(ValidationError) as raised:
            CustomTripItinerary.model_validate(data)
        self.assertEqual(raised.exception.errors()[0]["loc"], ("cost_breakdown", "food"))

    def test_root_validator_log_summary_preserves_exact_date_rule(self):
        data = itinerary_data(return_date="2027-02-22")
        with self.assertRaises(ValidationError) as raised:
            CustomTripItinerary.model_validate(data)
        details = llm_services._itinerary_validation_details(raised.exception)
        self.assertEqual(details[0]["source"], "model_validator")
        self.assertIn("contains 2 days; expected 3", details[0]["message"])
        self.assertEqual(details[0]["rejected_value"]["days_count"], 2)

    def test_request_dates_and_day_labels_are_canonicalized_before_validation(self):
        data = itinerary_data(
            origin="Wrong Origin",
            destination="Wrong Destination",
            departure_date="2027-02-19",
            return_date="2027-02-20",
            travelers=9,
            total_budget=1,
        )
        data["days"][0]["day_number"] = 3
        data["days"][0]["date"] = "2027-03-01"
        data["days"][1]["day_number"] = 4
        data["days"][1]["date"] = "2027-03-02"
        request = {
            "origin": "New York", "destination": "Paris",
            "departure_date": date(2027, 2, 20), "return_date": date(2027, 2, 21),
            "travelers": 2, "total_budget": 50000,
        }
        itinerary = CustomTripItinerary.model_validate(
            llm_services._normalize_itinerary_cardinality(data, request)
        )
        self.assertEqual(itinerary.origin, "New York")
        self.assertEqual(itinerary.destination, "Paris")
        self.assertEqual(itinerary.travelers, 2)
        self.assertEqual(itinerary.total_budget, 50000)
        self.assertEqual([day.day_number for day in itinerary.days], [1, 2])
        self.assertEqual([day.date for day in itinerary.days], [date(2027, 2, 20), date(2027, 2, 21)])

    def test_wrong_day_count_is_not_repaired_or_accepted(self):
        data = itinerary_data(return_date="2027-02-22")
        normalized = llm_services._normalize_itinerary_cardinality(
            data,
            {"departure_date": date(2027, 2, 20), "return_date": date(2027, 2, 22)},
        )
        with self.assertRaises(ValidationError) as raised:
            CustomTripItinerary.model_validate(normalized)
        self.assertIn("contains 2 days; expected 3", raised.exception.errors()[0]["msg"])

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

        self.assertEqual(result["flight_information"]["search_status"], "unavailable")
        self.assertEqual(result["flight_information"]["flight_options"], [])
        self.assertEqual(result["days"][0]["activities"], [])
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

    async def test_ignav_verified_round_trip_survives_through_final_normalization(self):
        supplied = {
            "itineraries": [{
                "ignav_id": "368a6300e8b6350802aa8647097d23cd",
                "price": {"amount": 167746, "currency": "INR", "status": "verified"},
                "legs": [
                    {"origin": "JFK", "destination": "GOI", "segments": [
                        {"flightNumber": "AI101", "departureTime": "2027-02-20T10:00:00Z", "arrivalTime": "2027-02-21T03:00:00Z", "aircraft": "787-8"},
                    ]},
                    {"origin": "GOI", "destination": "JFK", "segments": [
                        {"flightNumber": "AI102", "departureTime": "2027-02-27T10:00:00Z", "arrivalTime": "2027-02-27T22:00:00Z", "aircraft": "787-8"},
                    ]},
                ],
            }]
        }
        raw, _ = normalize_mcp_result((json.dumps(supplied), None))
        prepared = json.loads(_prepare_tool_content("ignav__search_flights", json.dumps(raw)))
        rows = llm_services.Generate_Trip_Service._compact_results([
            {"tool": "ignav__search_flights", "status": "success", "result": prepared},
            *[row for row in successful_provider_searches() if row["tool"] != "ignav__search_flights"],
        ], date(2027, 2, 20), date(2027, 2, 21))
        verified = [llm_services.normalize_provider_result(row).model_dump(exclude_none=True) for row in rows]
        final_input = json.dumps({"provider_results": verified}, ensure_ascii=False)

        generated = itinerary_data(flight_information={"search_status": "unavailable", "flight_options": []})
        normalized = llm_services._normalize_itinerary_cardinality(generated, provider_results=verified)
        itinerary = CustomTripItinerary.model_validate(normalized)
        llm_services.Generate_Trip_Service._validate_provider_references(itinerary, verified)

        option = itinerary.flight_information.flight_options[0]
        self.assertIn("368a6300e8b6350802aa8647097d23cd", final_input)
        self.assertEqual(option["ignav_id"], "368a6300e8b6350802aa8647097d23cd")
        self.assertEqual(option["price"], {"amount": 167746, "currency": "INR", "status": "verified"})
        self.assertEqual([leg["origin"] for leg in option["legs"]], ["JFK", "GOI"])
        self.assertEqual([leg["destination"] for leg in option["legs"]], ["GOI", "JFK"])
        self.assertEqual([leg["segments"][0]["flightNumber"] for leg in option["legs"]], ["AI101", "AI102"])
        self.assertEqual(itinerary.flight_information.search_status, "success")

    async def test_ignav_local_segment_dates_mark_destination_travel_days(self):
        result = {"tool": "ignav__search_flights", "status": "success", "result": {"itineraries": [{
            "ignav_id": "flight-local-dates",
            "price": {"amount": 200000, "currency": "INR", "status": "verified"},
            "legs": [
                {"segments": [{"arrivalTimeLocal": "2027-02-21T16:40:00+05:30"}]},
                {"segments": [{"departureTimeLocal": "2027-03-05T19:45:00+05:30"}]},
            ],
        }]}}
        dates = llm_services._flight_travel_dates(
            [result], date(2027, 2, 20), date(2027, 3, 5), "Goa"
        )
        self.assertEqual(dates, {date(2027, 2, 20), date(2027, 2, 21), date(2027, 3, 5)})

    async def test_unverified_or_zero_fare_cannot_mark_flights_successful(self):
        itinerary = {"itineraries": [{
            "ignav_id": "placeholder",
            "price": {"amount": 0, "currency": "INR", "status": "unverified"},
            "legs": [{"segments": [{"flightNumber": "A1"}]}, {"segments": [{"flightNumber": "A2"}]}],
        }]}
        normalized = llm_services._normalize_itinerary_cardinality(
            itinerary_data(), provider_results=[{
                "tool": "ignav__search_flights", "status": "success", "result": itinerary,
            }]
        )
        self.assertEqual(normalized["flight_information"]["search_status"], "unavailable")
        self.assertEqual(normalized["flight_information"]["flight_options"], [])

    async def test_cost_reconciliation_uses_party_quote_once_and_marks_missing_hotel(self):
        flight = {"tool": "ignav__search_flights", "status": "success", "result": {"itineraries": [{
            "ignav_id": "flight-total", "price": {"amount": 167746, "currency": "INR", "status": "verified"},
            "legs": [{"segments": [{"flightNumber": "AI101"}]}, {"segments": [{"flightNumber": "AI102"}] }],
        }]}}
        raw = llm_services._reconcile_itinerary_costs(
            itinerary_data(), [flight], SimpleNamespace(food_inr=12000, transportation_inr=5000)
        )
        raw["total_budget"] = 300000
        self.assertEqual(raw["cost_breakdown"]["flights"], 167746)
        self.assertEqual(raw["cost_provenance"]["flights"], "verified")
        self.assertEqual(raw["cost_breakdown"]["accommodation"], 0)
        self.assertEqual(raw["cost_provenance"]["accommodation"], "unavailable")
        final = CustomTripItinerary.model_validate(raw)
        self.assertEqual(final.estimated_total_cost, sum(final.cost_breakdown.model_dump().values()))
        self.assertEqual(final.budget_status, "incomplete")

    async def test_hotel_quote_is_full_stay_total_for_selected_hotel_only(self):
        data = itinerary_data(accommodation_recommendations=[{
            "provider_id": "hotel-one", "name": "Selected hotel",
        }])
        rate_result = {"tool": "nuitee__search_hotel_rates", "status": "success", "result": {"data": [
            {"hotelId": "hotel-one", "roomTypes": [{"rates": [{"retailRate": {
                "total": [{"amount": "318000", "currency": "INR"}],
            }}]}]},
            {"hotelId": "hotel-two", "roomTypes": [{"rates": [{"retailRate": {
                "total": [{"amount": "1000", "currency": "INR"}],
            }}]}]},
        ]}}
        raw = llm_services._reconcile_itinerary_costs(
            data, [rate_result], SimpleNamespace(food_inr=10000, transportation_inr=5000)
        )
        self.assertEqual(raw["cost_breakdown"]["accommodation"], 318000)
        self.assertEqual(raw["cost_provenance"]["accommodation"], "verified")

    async def test_repeated_activity_uses_another_same_date_provider_candidate(self):
        data = itinerary_data()
        data["days"][0]["activities"] = [{"provider_id": "same", "name": "Chosen"}]
        data["days"][1]["activities"] = [{"provider_id": "same", "name": "Chosen"}]
        daily = {"daily_activity_results": [
            {"date": "2027-02-20", "status": "success", "result": {"activities": [
                {"id": "same", "name": "Chosen"}, {"id": "day1-alt", "name": "Day one alternative"},
            ]}},
            {"date": "2027-02-21", "status": "success", "result": {"activities": [
                {"id": "same", "name": "Chosen"}, {"id": "day2-alt", "name": "Day two alternative"},
            ]}},
        ]}
        normalized = llm_services._normalize_itinerary_cardinality(
            data, provider_results=[{"tool": "search_daily_activities", "status": "success", "result": daily}]
        )
        self.assertEqual([day["activities"][0]["provider_id"] for day in normalized["days"]], ["same", "day2-alt"])

    async def test_mcp_tool_result_is_forwarded_to_final_gemini_stage(self):
        class SearchArgs(BaseModel):
            origin: str
            destination: str
            departure_date: str
            return_date: str
            adults: int
            market: str

        class AirportArgs(BaseModel):
            query: str

        class GeocodeArgs(BaseModel):
            query: str

        async def flight_search(**_kwargs):
            return ('{"itineraries":[{"id":"flight-1","price":10000}]}', None)

        async def airport_search(query):
            if query == "New York":
                rows = [{"code": "JFK", "name": "John F Kennedy", "city": "New York", "country": "US"}]
            else:
                rows = [{"code": "CDG", "name": "Charles de Gaulle", "city": "Paris", "country": "FR"}]
            return (json.dumps({"result": rows}), None)

        async def geocode_search(query):
            country_code = "us" if query == "New York" else "fr"
            return (json.dumps({"features": [{"properties": {"country_code": country_code}}]}), None)

        flight_tool = StructuredTool(
            name="ignav__search_flights", description="search flights", args_schema=SearchArgs,
            coroutine=flight_search, response_format="content_and_artifact",
        )
        airport_tool = StructuredTool(
            name="ignav__search_airports", description="search airports", args_schema=AirportArgs,
            coroutine=airport_search, response_format="content_and_artifact",
        )
        geocode_tool = StructuredTool(
            name="geoapify__geocode_address", description="geocode", args_schema=GeocodeArgs,
            coroutine=geocode_search, response_format="content_and_artifact",
        )

        class FakeSearchModel:
            def __init__(self):
                self.round = 0
                self.flight_call_count = 0

            async def ainvoke(self, messages):
                self.round += 1
                if self.round == 1:
                    return AIMessage(content="", tool_calls=[{
                        "name": "ignav__search_airports", "args": {"query": "New York"}, "id": "airport-origin"
                    }, {
                        "name": "ignav__search_airports", "args": {"query": "Paris"}, "id": "airport-destination"
                    }])
                if self.round == 2:
                    airport_messages = [message for message in messages if isinstance(message, ToolMessage)]
                    self.asserted_candidate_results = [message.content for message in airport_messages]
                    self.flight_call_count += 1
                    return AIMessage(content="", tool_calls=[{
                        "name": "ignav__search_flights", "args": {
                            "origin": "JFK", "destination": "CDG",
                            "departure_date": "2027-02-20", "return_date": "2027-02-21",
                            "adults": 2, "market": "IN",
                        }, "id": "flight-call"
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
        search_model = FakeSearchModel()
        real_run_search_rounds = self.search_rounds_method

        async def run_search_rounds_with_other_required_providers(*args, **kwargs):
            actual = await real_run_search_rounds(*args, **kwargs)
            return actual + [row for row in successful_provider_searches() if row["tool"] != "ignav__search_flights"]

        with patch.object(llm_services.Generate_Trip_Service, "_run_search_rounds", new=run_search_rounds_with_other_required_providers), patch.object(
            llm_services, "get_trip_search_tools", new=AsyncMock(return_value=[geocode_tool, airport_tool, flight_tool])
        ), patch.object(
            llm_services.llm.__class__, "bind_tools", return_value=search_model
        ), patch.object(llm_services, "get_structured_trip_model", return_value=model):
            await llm_services.Generate_Trip_Service.generate_trip(request)

        self.assertEqual(search_model.flight_call_count, 1)
        self.assertEqual(len(search_model.asserted_candidate_results), 2)
        self.assertTrue(any('"code":"JFK"' in row for row in search_model.asserted_candidate_results))
        self.assertTrue(any('"code":"CDG"' in row for row in search_model.asserted_candidate_results))
        self.assertIn("flight-1", model.messages[1].content)

    async def test_flight_codes_outside_selected_location_candidates_are_rejected(self):
        class FlightArgs(BaseModel):
            origin: str
            destination: str

        invoked = False

        async def flight_search(**_kwargs):
            nonlocal invoked
            invoked = True
            return '{"itineraries":[]}'

        tool = StructuredTool(
            name="ignav__search_flights", description="search flights", args_schema=FlightArgs,
            coroutine=flight_search,
        )
        state = llm_services.AirportResolutionState(
            requested_origin="New York", requested_destination="Paris",
            origin_country_code="US", destination_country_code="FR",
            origin_candidates=[{"code": "JFK", "name": "JFK", "city": "New York", "country": "US"}],
            destination_candidates=[{"code": "CDG", "name": "CDG", "city": "Paris", "country": "FR"}],
            origin_lookup_success=True, destination_lookup_success=True,
        )
        token = llm_services._airport_resolution_context.set(state)
        try:
            result = await llm_services.Generate_Trip_Service._execute_planned_tool({
                "name": "ignav__search_flights", "args": {"origin": "CDG", "destination": "JFK"},
            }, {tool.name: tool}, set())
        finally:
            llm_services._airport_resolution_context.reset(token)

        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["error_category"], "airport_resolution_validation")
        self.assertFalse(invoked)

    async def test_activity_tool_receives_trusted_resolved_destination_country(self):
        class ActivityArgs(BaseModel):
            country_hint: str

        received = []

        async def activity_search(country_hint):
            received.append(country_hint)
            return json.dumps({"provider_status": "NO_RESULTS", "daily_activity_results": []})

        tool = StructuredTool(
            name="search_daily_activities", description="activities", args_schema=ActivityArgs,
            coroutine=activity_search,
        )
        state = llm_services.AirportResolutionState(
            requested_origin="Goa", requested_destination="London",
            destination_country_code="GB",
        )
        token = llm_services._airport_resolution_context.set(state)
        try:
            await llm_services.Generate_Trip_Service._execute_planned_tool({
                "name": "search_daily_activities", "args": {"country_hint": "France"},
            }, {tool.name: tool}, set())
        finally:
            llm_services._airport_resolution_context.reset(token)
        self.assertEqual(received, ["GB"])

    async def test_activity_tool_rejects_missing_trusted_destination_country(self):
        class ActivityArgs(BaseModel):
            country_hint: str

        invoked = False

        async def activity_search(**_kwargs):
            nonlocal invoked
            invoked = True
            return "{}"

        tool = StructuredTool(
            name="search_daily_activities", description="activities", args_schema=ActivityArgs,
            coroutine=activity_search,
        )
        state = llm_services.AirportResolutionState(
            requested_origin="Goa", requested_destination="London",
        )
        token = llm_services._airport_resolution_context.set(state)
        try:
            result = await llm_services.Generate_Trip_Service._execute_planned_tool({
                "name": "search_daily_activities", "args": {"country_hint": "United Kingdom"},
            }, {tool.name: tool}, set())
        finally:
            llm_services._airport_resolution_context.reset(token)
        self.assertEqual(result["error_category"], "destination_country_unresolved")
        self.assertFalse(invoked)

    def test_itinerary_may_leave_a_date_empty_but_rejects_provider_activity_on_travel_day(self):
        provider_results = [{
            "tool": "search_daily_activities", "status": "success", "result": {
                "daily_activity_results": [{
                    "date": "2027-02-21", "status": "success",
                    "result": {"activities": [{"id": "tour-1", "name": "Museum"}]},
                }],
            },
        }]
        provider_results = [
            llm_services.normalize_provider_result(row).model_dump(exclude_none=True)
            for row in provider_results
        ]
        itinerary = CustomTripItinerary.model_validate(itinerary_data(days=[
            {"day_number": 1, "date": "2027-02-20", "title": "Travel", "activities": []},
            {"day_number": 2, "date": "2027-02-21", "title": "Museum", "activities": [
                {"provider_id": "tour-1", "name": "Museum"},
            ]},
        ]))
        itinerary.flight_information.search_status = "unavailable"
        itinerary.flight_information.flight_options = []
        llm_services.Generate_Trip_Service._validate_provider_references(
            itinerary, provider_results, [date(2027, 2, 21)]
        )
        itinerary.days[0].activities = [
            TripActivity(provider_id="tour-1", name="Museum")
        ]
        with self.assertRaisesRegex(ValueError, "non-eligible travel date"):
            llm_services.Generate_Trip_Service._validate_provider_references(
                itinerary, provider_results, [date(2027, 2, 21)]
            )

    def test_itinerary_normalization_does_not_fill_an_intentionally_empty_activity_day(self):
        data = itinerary_data()
        data["days"][0]["activities"] = []
        provider_results = [{
            "tool": "search_daily_activities", "status": "success", "result": {
                "daily_activity_results": [{
                    "date": "2027-02-20", "status": "success",
                    "result": {"activities": [{"id": "tour-1", "name": "Museum"}]},
                }],
            },
        }]
        normalized = llm_services._normalize_itinerary_cardinality(
            data, provider_results=provider_results
        )
        self.assertEqual(normalized["days"][0]["activities"], [])

    def test_airport_candidates_are_filtered_by_resolved_country_and_code(self):
        cases = [
            ("Goa", "IN", {"code": "GOI", "name": "Dabolim", "city": "Dabolim", "country": "IN"}, True),
            ("Goa", "IN", {"code": "GOX", "name": "Mopa", "city": "Mopa", "country": "IN"}, True),
            ("Goa", "IN", {"code": "GOA", "name": "Genova", "city": "Genova", "country": "IT"}, False),
            ("London", "GB", {"code": "LHR", "name": "Heathrow", "city": "London", "country": "GB"}, True),
        ]
        for location, country_code, candidate, expected in cases:
            with self.subTest(location=location, code=candidate["code"]):
                state = llm_services.AirportResolutionState(
                    requested_origin=location,
                    requested_destination="Paris",
                    origin_country_code=country_code,
                    destination_country_code="FR",
                    origin_candidates=[candidate],
                    destination_candidates=[{"code": "CDG", "name": "CDG", "city": "Paris", "country": "FR"}],
                    origin_lookup_success=True,
                    destination_lookup_success=True,
                )
                valid, _, _, _ = llm_services._validate_flight_airport_selection(
                    {"origin": candidate["code"], "destination": "CDG"}, state
                )
                self.assertEqual(valid, expected)

    def test_unknown_airport_code_and_missing_country_resolution_fail_safely(self):
        state = llm_services.AirportResolutionState(
            requested_origin="Goa", requested_destination="London",
            origin_country_code="IN", destination_country_code="GB",
            origin_candidates=[{"code": "GOI", "name": "Dabolim", "city": "Dabolim", "country": "IN"}],
            destination_candidates=[{"code": "LHR", "name": "Heathrow", "city": "London", "country": "GB"}],
            origin_lookup_success=True, destination_lookup_success=True,
        )
        unknown, _, _, _ = llm_services._validate_flight_airport_selection(
            {"origin": "GOX", "destination": "LHR"}, state
        )
        state.origin_country_code = None
        missing_country, reason, _, _ = llm_services._validate_flight_airport_selection(
            {"origin": "GOI", "destination": "LHR"}, state
        )
        self.assertFalse(unknown)
        self.assertFalse(missing_country)
        self.assertIn("country code", reason)

    def test_existing_multi_leg_route_validation_is_preserved(self):
        state = llm_services.AirportResolutionState(
            requested_origin="Goa", requested_destination="London",
            origin_country_code="IN", destination_country_code="GB",
            origin_candidates=[{"code": "GOX", "name": "Mopa", "city": "Mopa", "country": "IN"}],
            destination_candidates=[{"code": "LHR", "name": "Heathrow", "city": "London", "country": "GB"}],
            origin_lookup_success=True, destination_lookup_success=True,
        )
        valid, _, _, _ = llm_services._validate_flight_airport_selection({
            "legs": [
                {"origin": "GOX", "destination": "LHR"},
                {"origin": "LHR", "destination": "GOX"},
            ],
        }, state)
        invalid, _, _, _ = llm_services._validate_flight_airport_selection({
            "legs": [
                {"origin": "GOX", "destination": "LHR"},
                {"origin": "LHR", "destination": "CDG"},
            ],
        }, state)
        self.assertTrue(valid)
        self.assertFalse(invalid)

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
        self.assertEqual(
            result["estimated_total_cost"],
            sum(result["cost_breakdown"].values()),
        )
        self.assertEqual(result["cost_provenance"]["flights"], "unavailable")
        self.assertEqual(result["cost_provenance"]["accommodation"], "unavailable")
        self.assertEqual(result["budget_status"], "incomplete")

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
