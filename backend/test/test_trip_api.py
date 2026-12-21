import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app import app
from auth.jwt_token import get_current_user
from db.db_connection import create_db_connection
from dependencies.trip_rate_limit import trip_generation_rate_limit
from services.trip_generation_service import Trip_Generation_Service


class TripEndpointIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_custom_trip_endpoint_preserves_auth_and_response_contract(self):
        user = type("User", (), {"email": "test@example.com", "id": 9})()

        async def db_override():
            yield object()

        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[create_db_connection] = db_override
        app.dependency_overrides[trip_generation_rate_limit] = lambda: None
        try:
            expected = {"trip": {"id": 1}, "itinerary": {"destination": "Paris"}}
            with patch.object(
                Trip_Generation_Service, "generate_trip", new=AsyncMock(return_value=expected)
            ) as generate:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    response = await client.post("/trip/custom-trip-plan", json={
                        "origin": "New York",
                        "destination": "Paris",
                        "departure_date": "2027-02-20",
                        "return_date": "2027-02-21",
                        "total_budget": 50000,
                        "travelers": 2,
                        "travel_interests": ["culture"],
                    })

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), expected)
            generate.assert_awaited_once()
        finally:
            app.dependency_overrides.clear()

    async def test_custom_trip_endpoint_rejects_invalid_date_range(self):
        user = type("User", (), {"email": "test@example.com", "id": 9})()
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[trip_generation_rate_limit] = lambda: None
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post("/trip/custom-trip-plan", json={
                    "origin": "New York",
                    "destination": "Paris",
                    "departure_date": "2027-02-20",
                    "return_date": "2027-02-20",
                    "total_budget": 50000,
                    "travelers": 2,
                })
            self.assertEqual(response.status_code, 422)
        finally:
            app.dependency_overrides.clear()
