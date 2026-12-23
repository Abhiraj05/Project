import json
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from fastapi import HTTPException

from tools.daily_activity_search import search_daily_activities
from mcp_integration.hotelbeds_client import (
    HotelbedsCatalogueInvalid,
    HotelbedsCountryUnresolved,
    HotelbedsDestinationAmbiguous,
    HotelbedsDestinationNotFound,
    hotelbeds_activities,
)


class DailyActivitySearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        resolver = patch.object(
            hotelbeds_activities,
            "resolve_destination_codes",
            new=AsyncMock(return_value=["PAR"]),
        )
        resolver.start()
        self.addCleanup(resolver.stop)

    async def test_fourteen_day_trip_uses_one_trip_range_request(self):
        async def fake_call(_tool_name, arguments):
            self.assertEqual(arguments["from_date"], date(2027, 2, 20))
            self.assertEqual(arguments["to_date"], date(2027, 3, 5))
            self.assertGreaterEqual(arguments["from_date"], date(2027, 2, 20))
            self.assertLessEqual(arguments["to_date"], date(2027, 3, 5))
            self.assertEqual(arguments["items_per_page"], 100)
            self.assertNotIn("adults", arguments)
            return SimpleNamespace(content=json.dumps({
                "pagination": {"totalItems": 0},
                "activities": [],
            }))

        dates = [date(2027, 2, 20) + timedelta(days=index) for index in range(14)]
        with patch(
            "tools.daily_activity_search.mcp_runtime.call_tool",
            new=AsyncMock(side_effect=fake_call),
        ) as call_tool:
            output = await search_daily_activities(
                destination="Moscow",
                country_hint="Russia",
                dates=dates,
                interests=["culture"],
                daily_budgets_inr=[1000] * 14,
            )
        self.assertEqual(call_tool.await_count, 1)
        self.assertEqual(json.loads(output)["provider_status"], "NO_RESULTS")

    async def test_empty_range_results_are_no_results(self):
        async def fake_call(_tool_name, _arguments):
            return SimpleNamespace(content=json.dumps({
                "pagination": {"totalItems": 0},
                "activities": [],
            }))

        with patch(
            "tools.daily_activity_search.mcp_runtime.call_tool",
            new=AsyncMock(side_effect=fake_call),
        ):
            output = await search_daily_activities(
                destination="Paris",
                country_hint="France",
                dates=[date(2027, 4, 1)],
                daily_budgets_inr=[1000],
            )
        self.assertEqual(json.loads(output)["provider_status"], "NO_RESULTS")

    async def test_range_search_uses_resolved_code_and_provider_operation_dates(self):
        async def fake_call(tool_name, arguments):
            self.assertEqual(tool_name, "hotelbeds__search_activities")
            self.assertEqual(arguments["destination_code"], "PAR")
            self.assertEqual(arguments["from_date"], date(2027, 4, 1))
            self.assertEqual(arguments["to_date"], date(2027, 4, 2))
            self.assertEqual(arguments["items_per_page"], 100)
            self.assertNotIn("adults", arguments)
            payload = {
                "pagination": {"totalItems": 1},
                "activities": [{
                    "activityCode": "tour",
                    "content": {"name": "Paris tour"},
                    "modalities": [{"code": "standard", "duration": 1, "amountUnitType": "PAX",
                                    "amountsFrom": {"amount": "30.00", "boxOfficeAmount": "45.00"}}],
                    "currencyName": "EUR",
                    "country": {"destinations": [{"node": "PAR", "name": "Paris"}]},
                    "operationDays": [{"code": "THURSDAY", "name": "Thursday"}],
                }],
            }
            return SimpleNamespace(content=json.dumps(payload))

        with patch(
            "tools.daily_activity_search.mcp_runtime.call_tool",
            new=AsyncMock(side_effect=fake_call),
        ) as call_tool:
            output = await search_daily_activities(
                destination="Paris",
                country_hint="France",
                dates=[date(2027, 4, 1), date(2027, 4, 2)],
                interests=["culture"],
                daily_budgets_inr=[5000, 5000],
                adults=2,
            )

        result = json.loads(output)["daily_activity_results"]
        self.assertEqual(call_tool.await_count, 1)
        self.assertEqual([item["date"] for item in result], ["2027-04-01", "2027-04-02"])
        self.assertEqual(result[0]["status"], "success")
        self.assertEqual(result[1]["status"], "no_results")
        activity = result[0]["result"]["activities"][0]
        self.assertEqual(activity["id"], "tour")
        self.assertEqual(activity["name"], "Paris tour")
        self.assertIsNone(activity["price"])
        self.assertEqual(activity["starting_price"], 30.0)
        self.assertEqual(activity["price_status"], "starting_price")
        self.assertEqual(activity["currency"], "EUR")
        self.assertEqual(activity["destination_code"], "PAR")
        self.assertEqual(activity["availability_status"], "MISSING_PASSENGER_AGES")

    async def test_paginates_using_provider_total_even_when_a_page_is_not_full(self):
        pages = []

        async def fake_call(_tool_name, arguments):
            pages.append(arguments["page"])
            return SimpleNamespace(content=json.dumps({
                "pagination": {"totalItems": 150},
                "activities": [{"activityCode": f"tour-{arguments['page']}",
                                "content": {"name": f"Tour {arguments['page']}"},
                                "operationDays": [{"code": "THURSDAY"}]}],
            }))

        with patch("tools.daily_activity_search.mcp_runtime.call_tool", new=AsyncMock(side_effect=fake_call)):
            result = json.loads(await search_daily_activities(
                destination="Paris", country_hint="France", dates=[date(2027, 4, 1)], daily_budgets_inr=[1000],
            ))
        self.assertEqual(pages, [1, 2])
        self.assertEqual([row["id"] for row in result["daily_activity_results"][0]["result"]["activities"]], ["tour-1", "tour-2"])

    async def test_stops_pagination_after_twelve_distinct_activity_candidates(self):
        async def fake_call(_tool_name, _arguments):
            return SimpleNamespace(content=json.dumps({
                "pagination": {"totalItems": 200},
                "activities": [
                    {"activityCode": f"tour-{index}", "content": {"name": f"Tour {index}"},
                     "operationDays": [{"code": "THURSDAY"}]}
                    for index in range(20)
                ],
            }))

        with patch("tools.daily_activity_search.mcp_runtime.call_tool", new=AsyncMock(side_effect=fake_call)) as call_tool:
            result = json.loads(await search_daily_activities(
                destination="Paris", country_hint="France", dates=[date(2027, 4, 1)], daily_budgets_inr=[1000],
            ))
        self.assertEqual(call_tool.await_count, 2)
        self.assertEqual(len(result["daily_activity_results"][0]["result"]["activities"]), 12)

    async def test_duplicate_hotelbeds_service_ids_are_deduplicated_per_date(self):
        async def fake_call(_tool_name, _arguments):
            return SimpleNamespace(content=json.dumps({"pagination": {"totalItems": 2}, "activities": [
                {"activityCode": "same", "content": {"name": "One"}, "operationDays": [{"code": "THURSDAY"}]},
                {"activityCode": "same", "content": {"name": "Duplicate"}, "operationDays": [{"code": "THURSDAY"}]},
            ]}))

        with patch("tools.daily_activity_search.mcp_runtime.call_tool", new=AsyncMock(side_effect=fake_call)):
            result = json.loads(await search_daily_activities(
                destination="Paris", country_hint="France", dates=[date(2027, 4, 1)], daily_budgets_inr=[1000],
            ))
        activities = result["daily_activity_results"][0]["result"]["activities"]
        self.assertEqual([row["id"] for row in activities], ["same"])

    async def test_multiday_modality_is_not_selected_and_wrapped_duration_is_safe(self):
        async def fake_call(_tool_name, _arguments):
            return SimpleNamespace(content=json.dumps({
                "pagination": {"totalItems": 2},
                "activities": [
                    {"activityCode": "multi-day", "content": {"name": "Two day trek"},
                     "modalities": [{"duration": {"value": 2, "metric": "DAYS"}}], "operationDays": [{"code": "THURSDAY"}]},
                    {"activityCode": "unknown-duration", "content": {"name": "Guided hike"},
                     "modalities": [{"duration": {"unexpected": True}}], "operationDays": [{"code": "THURSDAY"}]},
                    {"activityCode": "mixed-duration", "content": {"name": "Coastal tour"},
                     "modalities": [{"code": "day", "duration": 1},
                                    {"code": "multi-day", "duration": 3}], "operationDays": [{"code": "THURSDAY"}]},
                ],
            }))

        with patch("tools.daily_activity_search.mcp_runtime.call_tool", new=AsyncMock(side_effect=fake_call)):
            result = json.loads(await search_daily_activities(
                destination="Paris", country_hint="France", dates=[date(2027, 4, 1)], daily_budgets_inr=[1000],
            ))
        rows = result["daily_activity_results"][0]["result"]["activities"]
        self.assertEqual([row["id"] for row in rows], ["unknown-duration", "mixed-duration"])
        self.assertEqual(
            [row["code"] for row in rows[1]["provider_data"]["modalities"]], ["day"]
        )

    async def test_search_starting_price_is_not_treated_as_passenger_total(self):
        async def fake_call(_tool_name, arguments):
            self.assertNotIn("adults", arguments)
            return SimpleNamespace(content=json.dumps({
                "pagination": {"totalItems": 1},
                "activities": [{
                    "activityCode": "party-total",
                    "content": {"name": "Two person kayak"},
                    "currencyName": "INR",
                    "modalities": [{
                        "duration": 1,
                        "amountUnitType": "PAX",
                        "amountsFrom": {"amount": "1200", "boxOfficeAmount": "1800"},
                        "code": "standard",
                    }],
                    "operationDays": [{"code": "THURSDAY"}],
                }],
            }))

        with patch("tools.daily_activity_search.mcp_runtime.call_tool", new=AsyncMock(side_effect=fake_call)):
            result = json.loads(await search_daily_activities(
                destination="Paris", country_hint="France", dates=[date(2027, 4, 1)],
                daily_budgets_inr=[5000], adults=2,
            ))
        activity = result["daily_activity_results"][0]["result"]["activities"][0]
        self.assertIsNone(activity["price"])
        self.assertEqual(activity["starting_price"], 1200)
        self.assertEqual(activity["amount_unit_type"], "PAX")
        self.assertEqual(activity["currency"], "INR")

    async def test_activity_from_another_destination_is_rejected(self):
        async def fake_call(_tool_name, _arguments):
            return SimpleNamespace(content=json.dumps({
                "pagination": {"totalItems": 1},
                "activities": [{
                    "activityCode": "wrong-city-tour",
                    "content": {"name": "Other city tour"},
                    "country": {"destinations": [{"node": "LYO", "name": "Lyon"}]},
                    "availability": [{"date": "2027-04-01"}],
                }],
            }))

        with patch("tools.daily_activity_search.mcp_runtime.call_tool", new=AsyncMock(side_effect=fake_call)):
            result = json.loads(await search_daily_activities(
                destination="Paris", country_hint="France", dates=[date(2027, 4, 1)], daily_budgets_inr=[1000],
            ))
        self.assertEqual(result["provider_status"], "INVALID_RESPONSE")
        self.assertEqual(result["daily_activity_results"][0]["status"], "unavailable")

    async def test_malformed_empty_object_is_not_no_results(self):
        with patch("tools.daily_activity_search.mcp_runtime.call_tool", new=AsyncMock(
            return_value=SimpleNamespace(content=json.dumps({}))
        )):
            result = json.loads(await search_daily_activities(
                destination="Paris", country_hint="France", dates=[date(2027, 4, 1)], daily_budgets_inr=[1000],
            ))
        self.assertEqual(result["provider_status"], "INVALID_RESPONSE")

    async def test_two_trip_requests_use_only_their_own_resolved_codes(self):
        seen = []
        async def resolver(destination, country_hint):
            self.assertEqual(country_hint, "India")
            return {"Goa": ["GOO"], "Agra": ["AGR"]}[destination]
        async def fake_call(_tool_name, arguments):
            seen.append(arguments["destination_code"])
            return SimpleNamespace(content=json.dumps({"pagination": {"totalItems": 0}, "activities": []}))
        with patch.object(hotelbeds_activities, "resolve_destination_codes", new=AsyncMock(side_effect=resolver)), \
             patch("tools.daily_activity_search.mcp_runtime.call_tool", new=AsyncMock(side_effect=fake_call)):
            for city in ("Goa", "Agra"):
                await search_daily_activities(
                    destination=city, country_hint="India", dates=[date(2027, 4, 1)], daily_budgets_inr=[1000],
                )
        self.assertEqual(seen, ["GOO", "AGR"])


class HotelbedsDestinationResolutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_gb_resolves_through_hotelbeds_uk_code_and_real_london_code(self):
        # The live Content API shape uses countries[].code=UK and
        # country.destinations[]; the fixture preserves that observed shape.
        responses = [
            SimpleNamespace(
                status_code=200,
                raise_for_status=lambda: None,
                json=lambda: {"countries": [{"code": "UK", "name": "United Kingdom"}]},
            ),
            SimpleNamespace(
                status_code=200,
                raise_for_status=lambda: None,
                json=lambda: {"country": {"destinations": [{"code": "LON", "name": "London"}]}},
            ),
        ]
        http = SimpleNamespace(get=AsyncMock(side_effect=responses))
        client = hotelbeds_activities
        previous_http = client._http
        client._http = http
        try:
            self.assertEqual(client.country_code_for("gb"), "GB")
            self.assertEqual(await client.resolve_destination_codes("London", "gb"), ["LON"])
        finally:
            client._http = previous_http
        self.assertEqual(
            http.get.await_args_list[1].args[0],
            "/activity-content-api/3.0/destinations/en/UK",
        )

    async def test_gb_matches_only_its_hotelbeds_country_record(self):
        country_response = SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {"countries": [{"code": "IN", "name": "India"}]},
        )
        http = SimpleNamespace(get=AsyncMock(return_value=country_response))
        client = hotelbeds_activities
        previous_http = client._http
        client._http = http
        try:
            with self.assertRaises(HotelbedsDestinationNotFound):
                await client._destination_catalogue("GB")
        finally:
            client._http = previous_http
        self.assertEqual(http.get.await_count, 1)

    async def test_case_whitespace_and_punctuation_matching_uses_catalogue_code(self):
        catalogue = [("LON1", "Greater London (London Area)")]
        with patch.object(hotelbeds_activities, "_destination_catalogue", new=AsyncMock(return_value=catalogue)):
            self.assertEqual(
                await hotelbeds_activities.resolve_destination_codes("  london! ", "GB"),
                ["LON1"],
            )

    async def test_multiple_named_area_matches_are_ambiguous(self):
        catalogue = [("LON1", "London North"), ("LON2", "London South")]
        with patch.object(hotelbeds_activities, "_destination_catalogue", new=AsyncMock(return_value=catalogue)):
            with self.assertRaises(HotelbedsDestinationAmbiguous):
                await hotelbeds_activities.resolve_destination_codes("London", "GB")

    async def test_missing_city_and_country_are_distinct_resolution_errors(self):
        with patch.object(
            hotelbeds_activities, "_destination_catalogue",
            new=AsyncMock(return_value=[("MAN", "Manchester")]),
        ):
            with self.assertRaises(HotelbedsDestinationNotFound):
                await hotelbeds_activities.resolve_destination_codes("London", "GB")
        with self.assertRaises(HotelbedsCountryUnresolved):
            await hotelbeds_activities.resolve_destination_codes("London", "Atlantis")

    async def test_empty_destination_catalogue_is_invalid_not_unsupported_city(self):
        countries = SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {"countries": [{"code": "GB"}]},
        )
        destinations = SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {"country": {"destinations": []}},
        )
        client = hotelbeds_activities
        client._http = SimpleNamespace(get=AsyncMock(side_effect=[countries, destinations]))
        try:
            with self.assertRaises(HotelbedsCatalogueInvalid):
                await client._destination_catalogue("GB")
        finally:
            client._http = None

    async def test_catalogue_failure_is_not_retried(self):
        catalogue = AsyncMock(side_effect=ConnectionError("catalogue unavailable"))
        with patch.object(hotelbeds_activities, "_destination_catalogue", new=catalogue):
            with self.assertRaises(ConnectionError):
                await hotelbeds_activities.resolve_destination_codes("London", "GB")
        catalogue.assert_awaited_once_with("GB")

    async def test_search_request_uses_range_without_fabricated_passengers(self):
        response = SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {"pagination": {"totalItems": 0}, "activities": []},
        )
        client = hotelbeds_activities
        previous = (client._http, client._api_key, client._secret)
        http = SimpleNamespace(post=AsyncMock(return_value=response))
        client._http = http
        client._api_key = "test-key"
        client._secret = "test-secret"
        try:
            await client.search_activities(
                destination_code="LON", from_date=date(2027, 1, 2), to_date=date(2027, 1, 18),
                adults=2, page=1, items_per_page=100,
            )
        finally:
            client._http, client._api_key, client._secret = previous
        request = http.post.await_args.kwargs["json"]
        self.assertEqual(request["from"], "2027-01-02")
        self.assertEqual(request["to"], "2027-01-18")
        self.assertEqual(request["pagination"], {"itemsPerPage": 100, "page": 1})
        self.assertNotIn("paxes", request)

    async def test_adventure_segment_is_resolved_from_provider_catalogue(self):
        client = hotelbeds_activities
        response = SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"segmentationGroups": [{"name": "Categories", "segments": [
                {"code": 7, "name": "Outdoor activities & Adventure"},
            ]}]},
        )
        client._http = SimpleNamespace(get=AsyncMock(return_value=response))
        try:
            self.assertEqual(await client.resolve_interest_segment(["adventure"]), "7")
        finally:
            client._http = None

    async def test_city_codes_are_resolved_only_from_matching_country_catalogue(self):
        catalogue = [
            ("GOO", "Goa"), ("AGR", "Agra"), ("BOM", "Mumbai"),
            ("NYC", "New York Area - NY"),
        ]
        with patch.object(hotelbeds_activities, "_destination_catalogue", new=AsyncMock(return_value=catalogue)):
            self.assertEqual(await hotelbeds_activities.resolve_destination_codes("Goa", "India"), ["GOO"])
            self.assertEqual(await hotelbeds_activities.resolve_destination_codes("Agra", "India"), ["AGR"])
            self.assertEqual(await hotelbeds_activities.resolve_destination_codes("Mumbai", "India"), ["BOM"])
            self.assertEqual(await hotelbeds_activities.resolve_destination_codes("New York", "United States"), ["NYC"])

    async def test_country_level_search_uses_catalogue_and_unsupported_city_is_rejected(self):
        catalogue = [("GOO", "Goa"), ("AGR", "Agra"), ("BOM", "Mumbai")]
        with patch.object(hotelbeds_activities, "_destination_catalogue", new=AsyncMock(return_value=catalogue)):
            self.assertEqual(await hotelbeds_activities.resolve_destination_codes("India", "India"), ["GOO", "AGR", "BOM"])
            with self.assertRaises(LookupError):
                await hotelbeds_activities.resolve_destination_codes("Atlantis", "India")

    async def test_destination_catalogue_failure_is_not_called_unsupported(self):
        with patch.object(
            hotelbeds_activities, "resolve_destination_codes",
            new=AsyncMock(side_effect=RuntimeError("catalogue unavailable")),
        ):
            result = json.loads(await search_daily_activities(
                destination="Goa", country_hint="India", dates=[date(2027, 4, 1)], daily_budgets_inr=[1000],
            ))
        self.assertEqual(result["provider_status"], "HOTELBEDS_DESTINATION_RESOLUTION_FAILURE")
        self.assertEqual(result["daily_activity_results"][0]["error_category"], "hotelbeds_destination_resolution_failure")


class DailyActivitySearchFailureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        resolver = patch.object(
            hotelbeds_activities,
            "resolve_destination_codes",
            new=AsyncMock(return_value=["PAR"]),
        )
        resolver.start()
        self.addCleanup(resolver.stop)

    async def test_provider_search_is_one_date_range_call(self):
        searched_ranges = []

        async def fake_call(_tool_name, arguments):
            searched_ranges.append((arguments["from_date"], arguments["to_date"]))
            return SimpleNamespace(content=json.dumps({"pagination": {"totalItems": 0}, "activities": []}))

        with patch("tools.daily_activity_search.mcp_runtime.call_tool", new=AsyncMock(side_effect=fake_call)):
            await search_daily_activities(
                destination="Paris",
                country_hint="France",
                dates=[date(2027, 4, 1), date(2027, 4, 2), date(2027, 4, 3)],
                interests=["culture"],
                daily_budgets_inr=[1000, 1000, 1000],
            )
        self.assertEqual(searched_ranges, [(date(2027, 4, 1), date(2027, 4, 3))])

    async def test_permission_denied_is_not_retried_as_budget_failure(self):
        async def forbidden(_tool_name, _arguments):
            raise HTTPException(
                status_code=403,
                detail="Experiences API access is not enabled",
            )

        with patch(
            "tools.daily_activity_search.mcp_runtime.call_tool",
            new=AsyncMock(side_effect=forbidden),
        ):
            output = await search_daily_activities(
                destination="Paris",
                country_hint="France",
                dates=[date(2027, 4, 1)],
                interests=["culture"],
                daily_budgets_inr=[1000],
            )
        row = json.loads(output)["daily_activity_results"][0]
        self.assertEqual(row["error_category"], "AccountPermissionDenied")
        self.assertEqual(row["http_status"], 403)

    async def test_rate_limit_preserves_retry_after(self):
        async def limited(_tool_name, _arguments):
            raise HTTPException(
                status_code=429,
                detail="Provider request limit exceeded",
                headers={"Retry-After": "12"},
            )

        with patch(
            "tools.daily_activity_search.mcp_runtime.call_tool",
            new=AsyncMock(side_effect=limited),
        ):
            output = await search_daily_activities(
                destination="Paris",
                country_hint="France",
                dates=[date(2027, 4, 1)],
                interests=["culture"],
                daily_budgets_inr=[1000],
            )
        row = json.loads(output)["daily_activity_results"][0]
        self.assertEqual(row["error_category"], "ProviderRateLimit")
        self.assertEqual(row["http_status"], 429)
        self.assertEqual(row["retry_after"], "12")

    async def test_structured_mcp_failure_is_not_reported_as_success(self):
        async def failed(_tool_name, _arguments):
            return SimpleNamespace(content=json.dumps({
                "status": "error",
                "error_category": "_MCPToolExecutionError",
                "original_exception_type": "_MCPToolExecutionError",
                "retry_count": 0,
            }))

        with patch(
            "tools.daily_activity_search.mcp_runtime.call_tool",
            new=AsyncMock(side_effect=failed),
        ):
            output = await search_daily_activities(
                destination="Paris",
                country_hint="France",
                dates=[date(2027, 4, 1)],
                interests=["culture"],
                daily_budgets_inr=[1000],
            )
        row = json.loads(output)["daily_activity_results"][0]
        self.assertEqual(row["status"], "unavailable")
        self.assertEqual(row["error_category"], "_MCPToolExecutionError")


if __name__ == "__main__":
    unittest.main()
