import json
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tools.daily_activity_search import search_daily_activities


class DailyActivitySearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_searches_each_date_once_with_only_supported_filters(self):
        async def fake_call(tool_name, arguments):
            self.assertEqual(tool_name, "nuitee__search_experience_tours")
            self.assertEqual(arguments["dateRange[from]"], arguments["dateRange[to]"])
            self.assertEqual(arguments["pagination[limit]"], 1)
            self.assertEqual(arguments["sort[field]"], "price")
            self.assertEqual(arguments["sort[direction]"], "ASC")
            self.assertNotIn("currency", arguments)
            self.assertNotIn("price[max]", arguments)
            return SimpleNamespace(content=json.dumps({"tours": [{"id": "tour"}]}))

        with patch(
            "tools.daily_activity_search.mcp_runtime.call_tool",
            new=AsyncMock(side_effect=fake_call),
        ) as call_tool:
            output = await search_daily_activities(
                destination="Paris",
                dates=[date(2027, 4, 1), date(2027, 4, 2)],
                interests=["culture"],
                daily_budgets_inr=[5000, 5000],
            )

        result = json.loads(output)["daily_activity_results"]
        self.assertEqual(call_tool.await_count, 2)
        self.assertEqual([item["date"] for item in result], ["2027-04-01", "2027-04-02"])
        self.assertTrue(all(item["status"] == "success" for item in result))


if __name__ == "__main__":
    unittest.main()
