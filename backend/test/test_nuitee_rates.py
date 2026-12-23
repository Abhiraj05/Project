import unittest
from unittest.mock import patch

import httpx

from mcp_integration.nuitee_rates import NuiteeHotelRatesClient


class NuiteeHotelRatesTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_rate_request_uses_actual_dates_party_and_nationality(self):
        captured = {}

        async def handler(request):
            captured["url"] = str(request.url)
            captured["body"] = request.read()
            return httpx.Response(200, json={"data": []})

        with patch.dict("os.environ", {"NUITEE_API_KEY": "test-key"}):
            client = NuiteeHotelRatesClient()
            client._http = httpx.AsyncClient(
                base_url="https://api.liteapi.travel/v3.0",
                transport=httpx.MockTransport(handler),
            )
            try:
                result = await client.search_hotel_rates(
                    hotel_ids=["lp33cba", "lp33cba"],
                    checkin="2027-02-21", checkout="2027-03-05",
                    adults=2, guest_nationality="IN",
                )
            finally:
                await client.close()

        self.assertEqual(result, {"data": []})
        self.assertTrue(captured["url"].endswith("/hotels/rates"))
        import json
        payload = json.loads(captured["body"])
        self.assertEqual(payload["hotelIds"], ["lp33cba"])
        self.assertEqual(payload["occupancies"], [{"adults": 2}])
        self.assertEqual(payload["guestNationality"], "IN")
        self.assertEqual(payload["checkin"], "2027-02-21")
        self.assertEqual(payload["checkout"], "2027-03-05")
        self.assertEqual(payload["currency"], "INR")

    async def test_rate_search_rejects_inferred_or_invalid_nationality_shape(self):
        with patch.dict("os.environ", {"NUITEE_API_KEY": "test-key"}):
            client = NuiteeHotelRatesClient()
            with self.assertRaises(ValueError):
                await client.search_hotel_rates(
                    hotel_ids=["lp33cba"], checkin="2027-02-21", checkout="2027-03-05",
                    adults=2, guest_nationality="USA",
                )


if __name__ == "__main__":
    unittest.main()
