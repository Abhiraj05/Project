import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import BaseModel
from langchain_core.tools import StructuredTool

import mcp_integration.runtime as runtime_module
from mcp_integration.runtime import MCPRuntime


class Args(BaseModel):
    query: str


def fake_tool(name):
    async def call(**_kwargs):
        return (["result"], None)

    return StructuredTool(
        name=name,
        description=name,
        args_schema=Args,
        coroutine=call,
        response_format="content_and_artifact",
    )


class FakeAdapter:
    def __init__(self, _client, *, tools=None, enter_error=None):
        self.tools = tools or []
        self.enter_error = enter_error
        self.entered = False
        self.closed = False

    async def __aenter__(self):
        if self.enter_error:
            raise self.enter_error
        self.entered = True
        return self

    async def __aexit__(self, *_args):
        self.closed = True

    async def list_tools(self, **_kwargs):
        return self.tools


class MCPRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_discovers_caches_and_filters_to_read_only_tools(self):
        adapter = FakeAdapter(
            None,
            tools=[
                fake_tool("search_airports"),
                fake_tool("search_flights"),
                fake_tool("search_hotels"),
                fake_tool("search_restaurants"),
                fake_tool("create_hotel_booking"),
            ],
        )
        runtime = MCPRuntime()
        server = runtime_module.MCPServerConfig("ignav", "URL", "KEY", "X-Key", frozenset({"search_airports", "search_flights", "search_hotels", "search_restaurants"}))
        with patch.object(runtime_module, "configured_servers", return_value=(server,)), patch.object(
            runtime_module, "MCPAdapter", return_value=adapter
        ), patch.dict(runtime_module._CLIENT_FACTORIES, {"ignav": lambda: object()}), patch.object(
            runtime_module.hotelbeds_activities, "start", new=AsyncMock()
        ), patch.object(runtime_module.hotelbeds_activities, "get_tools", return_value=[]), patch.object(
            runtime_module.nuitee_hotel_rates, "get_tool", return_value=None
        ):
            first = await runtime.get_tools()
            second = await runtime.get_tools()
            self.assertEqual([tool.name for tool in first], [
                "ignav__search_airports", "ignav__search_flights", "ignav__search_hotels", "ignav__search_restaurants"
            ])
            self.assertEqual([tool.name for tool in second], [tool.name for tool in first])
            self.assertTrue(adapter.entered)
            self.assertFalse(adapter.closed)
            await runtime.close()
        self.assertTrue(adapter.closed)

    async def test_connection_failure_is_reported_and_not_cached(self):
        adapter = FakeAdapter(None, enter_error=ConnectionError("offline"))
        runtime = MCPRuntime()
        settings = SimpleNamespace(
            max_retries=0,
            tool_timeout=0.1,
            retry_base_delay=0.001,
        )
        server = runtime_module.MCPServerConfig("ignav", "URL", "KEY", "X-Key", frozenset({"search_flights"}))
        with patch.object(runtime_module, "settings", settings), patch.object(
            runtime_module, "configured_servers", return_value=(server,)
        ), patch.object(runtime_module, "MCPAdapter", return_value=adapter), patch.dict(
            runtime_module._CLIENT_FACTORIES, {"ignav": lambda: object()}
        ), patch.object(runtime_module.hotelbeds_activities, "start", new=AsyncMock()), patch.object(
            runtime_module.hotelbeds_activities, "get_tools", return_value=[]
        ), patch.object(runtime_module.nuitee_hotel_rates, "get_tool", return_value=None):
            with self.assertRaises(ConnectionError):
                await runtime.start()
        self.assertEqual(runtime._adapters, {})

    async def test_no_supported_tools_fails_and_closes_adapter(self):
        adapter = FakeAdapter(None, tools=[fake_tool("create_hotel_booking")])
        runtime = MCPRuntime()
        settings = SimpleNamespace(
            max_retries=0,
            tool_timeout=0.1,
            retry_base_delay=0.001,
        )
        server = runtime_module.MCPServerConfig("ignav", "URL", "KEY", "X-Key", frozenset())
        with patch.object(runtime_module, "settings", settings), patch.object(
            runtime_module, "configured_servers", return_value=(server,)
        ), patch.object(runtime_module, "MCPAdapter", return_value=adapter), patch.dict(
            runtime_module._CLIENT_FACTORIES, {"ignav": lambda: object()}
        ), patch.object(runtime_module.hotelbeds_activities, "start", new=AsyncMock()), patch.object(
            runtime_module.hotelbeds_activities, "get_tools", return_value=[]
        ), patch.object(runtime_module.nuitee_hotel_rates, "get_tool", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "no allowed read-only tools"):
                await runtime.start()
        self.assertTrue(adapter.closed)

    async def test_duplicate_booking_payload_is_not_retried_or_resubmitted(self):
        calls = 0

        class BookingTool:
            name = "create_hotel_booking"
            description = "Create booking"
            args_schema = Args
            metadata = None

            def get_input_schema(self):
                return Args

            async def coroutine(self, **_kwargs):
                nonlocal calls
                calls += 1
                return (["booking submitted"], None)

        redis = AsyncMock()
        redis.set.side_effect = ["OK", None]
        runtime = MCPRuntime()
        runtime._adapters = {"ignav": object()}
        runtime._started = True
        runtime._source_tools = {"ignav__create_hotel_booking": ("ignav", BookingTool())}
        settings = SimpleNamespace(max_response_chars=500, booking_dedupe_ttl=86400)

        async def run(**kwargs):
            return await kwargs["operation"]()

        with patch.object(runtime_module, "settings", settings), patch.object(
            runtime_module, "get_redis_client", return_value=redis
        ), patch.object(runtime_module.mcp_execution, "execute", side_effect=run) as execute:
            first = await runtime.call_tool(
                "create_hotel_booking", {"query": "booking details"}
            )
            duplicate = await runtime.call_tool(
                "create_hotel_booking", {"query": "booking details"}
            )

        self.assertEqual(calls, 1)
        execute.assert_awaited_once()
        self.assertIn("already attempted", duplicate.content[0])


if __name__ == "__main__":
    unittest.main()
