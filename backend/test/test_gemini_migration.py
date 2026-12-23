import os
import unittest
from unittest.mock import AsyncMock, patch

from core.gemini_request_budget import enforce_request_budget
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_google_genai.chat_models import GoogleAPIError, GoogleRateLimitError
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from agent import agent_client
from schemas.trip_plan_schema import CustomTripItinerary


class GeminiRequestBudgetTests(unittest.TestCase):
    def test_request_budget_uses_configured_gemini_limit(self):
        with patch.dict(os.environ, {"GEMINI_INPUT_TOKEN_BUDGET": "500000"}):
            report = enforce_request_budget(
                [{"role": "user", "content": "Find a hotel"}],
                call_path="test",
            )
        self.assertGreater(report["estimated_input_tokens"], 0)


class ProviderDependencyTests(unittest.TestCase):
    def test_flight_option_schema_has_a_typed_object_item(self):
        schema = CustomTripItinerary.model_json_schema()
        flight_schema = schema["$defs"]["FlightInformation"]
        self.assertEqual(flight_schema["properties"]["flight_options"]["items"]["type"], "object")

    def test_gemini_model_is_initialized_from_environment_without_retries(self):
        self.assertIsInstance(agent_client.llm, ChatGoogleGenerativeAI)
        self.assertEqual(agent_client.llm.model, os.environ["GEMINI_MODEL"])
        self.assertEqual(agent_client.llm.max_retries, 0)

    def test_structured_output_uses_native_json_schema(self):
        with patch.object(agent_client.BudgetedChatGoogleGenerativeAI, "with_structured_output") as structured:
            agent_client.get_structured_trip_model()
        structured.assert_called_once()
        schema = structured.call_args.args[0]
        self.assertEqual(structured.call_args.kwargs, {"method": "json_schema"})
        self.assertEqual(schema["title"], "CustomTripItinerary")

        def contains_unsupported_keyword(value):
            if isinstance(value, dict):
                if {"$schema", "additionalProperties"} & value.keys():
                    return True
                return any(contains_unsupported_keyword(child) for child in value.values())
            if isinstance(value, list):
                return any(contains_unsupported_keyword(child) for child in value)
            return False

        self.assertFalse(contains_unsupported_keyword(schema))
        self.assertNotIn("maxItems", schema["properties"]["days"])
        self.assertEqual(schema["properties"]["days"]["minItems"], 1)
        self.assertEqual(schema["$defs"]["TripDay"]["properties"]["activities"]["maxItems"], 1)
        self.assertEqual(schema["$defs"]["TripDay"]["properties"]["day_number"]["maximum"], 31)

    def test_no_legacy_provider_packages_in_requirements(self):
        requirements_path = os.path.join(
            os.path.dirname(os.path.dirname(__file__)), "requirements.txt"
        )
        with open(requirements_path, encoding="utf-8") as requirements_file:
            requirements = requirements_file.read().lower()
        legacy_package = "g" + "roq"
        self.assertNotIn(legacy_package, requirements)
        self.assertNotIn("langchain-" + legacy_package, requirements)


class GeminiAgentTests(unittest.IsolatedAsyncioTestCase):
    def test_gemini_schema_removes_only_unsupported_keywords_and_keeps_constraints(self):
        schema = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "name": {"type": "string", "minLength": 2, "maxLength": 20},
                "kind": {"const": "trip"},
            },
            "required": ["name", "kind"],
        }

        converted = agent_client._gemini_compatible_schema(schema)

        self.assertNotIn("$schema", converted)
        self.assertNotIn("additionalProperties", converted)
        self.assertEqual(converted["properties"]["name"]["minLength"], 2)
        self.assertEqual(converted["properties"]["kind"]["enum"], ["trip"])
        self.assertEqual(converted["required"], ["name", "kind"])

    async def test_transient_503_is_retried_once(self):
        model = agent_client.BudgetedChatGoogleGenerativeAI(
            model="gemini-test", google_api_key="test-key", max_retries=0
        )
        result = ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])
        unavailable = GoogleAPIError(503, {"error": {"status": "UNAVAILABLE"}})
        with patch.object(
            ChatGoogleGenerativeAI,
            "_agenerate",
            new=AsyncMock(side_effect=[unavailable, result]),
        ) as generate, patch.object(agent_client.asyncio, "sleep", new=AsyncMock()) as sleep:
            response = await model._agenerate([])

        self.assertEqual(response.generations[0].message.content, "ok")
        self.assertEqual(generate.await_count, 2)
        sleep.assert_awaited_once_with(1.0)

    async def test_only_trip_tools_are_bound_to_agent(self):
        tools = [
            SimpleTool(name="ignav__search_airports"),
            SimpleTool(name="ignav__search_flights"),
            SimpleTool(name="nuitee__search_docs"),
        ]
        fake_agent = object()
        with patch.object(agent_client, "get_all_tools", new=AsyncMock(return_value=tools)), patch.object(
            agent_client.BudgetedChatGoogleGenerativeAI, "bind_tools", return_value=fake_agent
        ) as bind_tools:
            result = await agent_client.get_travel_agent()

        self.assertIs(result, fake_agent)
        bound_tools = bind_tools.call_args.args[0]
        self.assertIn("ignav__search_airports", [tool.name for tool in bound_tools])
        self.assertIn("ignav__search_flights", [tool.name for tool in bound_tools])
        self.assertNotIn("nuitee__search_docs", [tool.name for tool in bound_tools])
        self.assertIn("search_daily_activities", [tool.name for tool in bound_tools])


class SimpleTool:
    def __init__(self, *, name):
        self.name = name
        self.description = "test"

    def model_copy(self, *, update):
        clone = SimpleTool(name=self.name)
        clone.description = update["description"]
        return clone


if __name__ == "__main__":
    unittest.main()
