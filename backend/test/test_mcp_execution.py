import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

import mcp_integration.execution as execution


class FakeRedis:
    def __init__(self):
        self.slots = set()
        self.slot_lock = asyncio.Lock()
        self.circuit = "closed"
        self.failures = 0
        self.probe = False

    async def eval(self, script, key_count, *args):
        if script == execution._SLOT_ACQUIRE:
            token, limit, _lease = args[1:]
            async with self.slot_lock:
                if len(self.slots) >= int(limit):
                    return 0
                self.slots.add(token)
                return 1
        if script == execution._SLOT_RELEASE:
            self.slots.discard(args[1])
            return 1
        if script == execution._CIRCUIT_ALLOW:
            if self.circuit == "open":
                return [0, 1]
            if self.circuit == "half_open":
                if self.probe:
                    return [0, 1]
                self.probe = True
            return [1, 0]
        if script == execution._CIRCUIT_SUCCESS:
            self.circuit, self.failures, self.probe = "closed", 0, False
            return 1
        if script == execution._CIRCUIT_FAILURE:
            if self.circuit == "half_open":
                self.circuit = "open"
                self.probe = False
            else:
                self.failures += 1
                if self.failures >= int(args[4]):
                    self.circuit = "open"
            return self.circuit
        raise AssertionError("Unexpected Redis script")


class MCPExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.redis = FakeRedis()
        self.config = SimpleNamespace(
            max_concurrent_calls=2,
            tool_timeout=0.05,
            trip_timeout=120.0,
            max_retries=1,
            retry_base_delay=0.001,
            circuit_breaker_threshold=3,
            circuit_breaker_reset_timeout=0.01,
            concurrency_wait_timeout=1.0,
            max_response_chars=500,
        )
        self.manager = execution.MCPExecutionManager()
        self.manager._semaphore = asyncio.Semaphore(2)
        self.redis_patch = patch.object(execution, "get_redis_client", return_value=self.redis)
        self.config_patch = patch.object(execution, "settings", self.config)
        self.redis_patch.start()
        self.config_patch.start()
        self.addCleanup(self.redis_patch.stop)
        self.addCleanup(self.config_patch.stop)

    async def test_successful_call_returns_result(self):
        result = await self.manager.execute(tool_name="search_flights", operation=lambda: async_value("ok"))
        self.assertEqual(result, "ok")

    async def test_missing_request_id_is_visible_to_nested_work_and_then_restored(self):
        observed_ids = []

        async def operation():
            request_id = execution.request_id_context.get()
            observed_ids.append(request_id)

            async def nested_logging_call():
                observed_ids.append(execution.request_id_context.get())

            await nested_logging_call()
            return request_id

        fallback_id = await self.manager.execute(
            tool_name="search_flights", operation=operation
        )
        self.assertTrue(fallback_id)
        self.assertEqual(observed_ids, [fallback_id, fallback_id])
        self.assertIsNone(execution.request_id_context.get())

    async def test_existing_request_id_is_preserved(self):
        context_token = execution.request_id_context.set("http-request-id")
        try:
            async def operation():
                return execution.request_id_context.get()

            result = await self.manager.execute(
                tool_name="search_flights",
                operation=operation,
                request_id="different-explicit-id",
            )
            self.assertEqual(result, "http-request-id")
            self.assertEqual(execution.request_id_context.get(), "http-request-id")
        finally:
            execution.request_id_context.reset(context_token)

    async def test_fallback_request_id_is_restored_after_operation_error(self):
        observed_ids = []

        async def operation():
            observed_ids.append(execution.request_id_context.get())
            raise ValueError("synthetic operation failure")

        result = await self.manager.execute(
            tool_name="search_flights", operation=operation
        )
        self.assertEqual(json.loads(result)["status"], "error")
        self.assertTrue(observed_ids[0])
        self.assertIsNone(execution.request_id_context.get())

    async def test_fallback_request_id_is_restored_after_cancellation(self):
        observed_ids = []

        async def operation():
            observed_ids.append(execution.request_id_context.get())
            raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await self.manager.execute(tool_name="search_flights", operation=operation)
        self.assertTrue(observed_ids[0])
        self.assertIsNone(execution.request_id_context.get())

    async def test_fallback_request_id_is_restored_if_slot_acquisition_raises(self):
        failing_redis = SimpleNamespace(
            eval=lambda *args: async_raise(RuntimeError("synthetic slot failure"))
        )
        with patch.object(execution, "get_redis_client", return_value=failing_redis):
            with self.assertRaisesRegex(RuntimeError, "synthetic slot failure"):
                await self.manager.execute(
                    tool_name="search_flights", operation=lambda: async_value("unused")
                )
        self.assertIsNone(execution.request_id_context.get())

    async def test_transient_connection_error_retries(self):
        calls = 0
        retry_events = []

        async def operation():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConnectionError("network down")
            return "recovered"

        self.assertEqual(await self.manager.execute(
            tool_name="search_hotels",
            operation=operation,
            on_retry=lambda count, reason: retry_events.append((count, reason)),
        ), "recovered")
        self.assertEqual(calls, 2)
        self.assertEqual(retry_events, [(1, "ConnectionError")])

    async def test_retry_exhaustion_returns_structured_failure(self):
        async def operation():
            raise ConnectionError("provider unavailable")

        result = await self.manager.execute(tool_name="search_flights", operation=operation)
        self.assertEqual(json.loads(result)["status"], "error")
        self.assertEqual(json.loads(result)["retry_count"], 1)

    async def test_auth_failure_is_not_retried(self):
        calls = 0

        class Response:
            status_code = 401
            headers = {}

        class AuthError(Exception):
            response = Response()

        async def operation():
            nonlocal calls
            calls += 1
            raise AuthError()

        await self.manager.execute(tool_name="search_flights", operation=operation)
        self.assertEqual(calls, 1)

    async def test_mcp_wrapper_preserves_permission_error_details(self):
        class MCPWrapperError(Exception):
            def __init__(self):
                super().__init__("MCP tool returned an error")
                self.tool_content = [{"text": "HTTP 403: Experiences API access is not enabled"}]

        async def operation():
            raise MCPWrapperError()

        result = await self.manager.execute(
            tool_name="nuitee__search_experience_tours", operation=operation
        )
        payload = json.loads(result)
        self.assertEqual(payload["error_category"], "ACCOUNT_PERMISSION_DENIED")
        self.assertEqual(payload["http_status"], 403)
        self.assertIn("Experiences API", payload["provider_error_message"])

    async def test_mcp_wrapper_preserves_rate_limit_and_retry_after(self):
        class MCPWrapperError(Exception):
            def __init__(self):
                super().__init__("MCP tool returned an error")
                self.tool_content = [{"text": "HTTP 429: provider request limit exceeded; Retry-After: 12"}]

        async def operation():
            raise MCPWrapperError()

        result = await self.manager.execute(
            tool_name="nuitee__search_experience_tours", operation=operation
        )
        payload = json.loads(result)
        self.assertEqual(payload["error_category"], "RATE_LIMITED")
        self.assertEqual(payload["http_status"], 429)

    async def test_validation_failure_is_not_retried(self):
        calls = 0

        async def operation():
            nonlocal calls
            calls += 1
            raise ValueError("bad arguments")

        await self.manager.execute(tool_name="search_flights", operation=operation)
        self.assertEqual(calls, 1)

    async def test_tool_deadline_triggers_retry(self):
        calls = 0

        async def operation():
            nonlocal calls
            calls += 1
            if calls == 1:
                await asyncio.sleep(0.2)
            return "done"

        self.assertEqual(await self.manager.execute(tool_name="search_flights", operation=operation), "done")
        self.assertEqual(calls, 2)

    async def test_cancellation_is_not_swallowed(self):
        async def operation():
            raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await self.manager.execute(tool_name="search_flights", operation=operation)
        self.assertEqual(len(self.redis.slots), 0)

    async def test_global_concurrency_cap_is_respected(self):
        active = 0
        peak = 0

        async def call():
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return "ok"

        await asyncio.gather(*(
            self.manager.execute(tool_name="search_flights", operation=call)
            for _ in range(8)
        ))
        self.assertLessEqual(peak, 2)

    async def test_semaphore_slot_is_released_after_failure(self):
        async def operation():
            raise ValueError("invalid")

        await self.manager.execute(tool_name="search_flights", operation=operation)
        self.assertEqual(len(self.redis.slots), 0)

    async def test_circuit_opens_after_threshold(self):
        self.config.max_retries = 0

        async def operation():
            raise ConnectionError("down")

        for _ in range(3):
            await self.manager.execute(tool_name="search_flights", operation=operation)
        self.assertEqual(self.redis.circuit, "open")
        with self.assertRaises(HTTPException) as raised:
            await self.manager.execute(tool_name="search_flights", operation=lambda: async_value("no"))
        self.assertEqual(raised.exception.status_code, 503)

    async def test_half_open_success_closes_circuit(self):
        self.redis.circuit = "half_open"
        self.assertEqual(await self.manager.execute(tool_name="search_flights", operation=lambda: async_value("ok")), "ok")
        self.assertEqual(self.redis.circuit, "closed")

    async def test_half_open_allows_only_one_probe(self):
        self.redis.circuit = "half_open"
        self.redis.probe = True
        with self.assertRaises(HTTPException):
            await self.manager.execute(tool_name="search_flights", operation=lambda: async_value("blocked"))

    async def test_partial_tool_failure_does_not_discard_success(self):
        async def failed():
            raise ConnectionError("down")

        success, failure = await asyncio.gather(
            self.manager.execute(tool_name="search_restaurants", operation=lambda: async_value("restaurants")),
            self.manager.execute(tool_name="search_hotels", operation=failed),
        )
        self.assertEqual(success, "restaurants")
        self.assertEqual(json.loads(failure)["status"], "error")

    async def test_retry_after_delta_is_respected(self):
        class Response:
            status_code = 429
            headers = {"Retry-After": "3"}

        class RateLimitError(Exception):
            response = Response()

        self.assertEqual(execution._retry_after_seconds(RateLimitError()), 3.0)

        Response.headers = {"Retry-After": "60"}
        self.assertEqual(execution._retry_after_seconds(RateLimitError()), 60.0)

    async def test_booking_style_operations_can_disable_retries(self):
        calls = 0

        async def operation():
            nonlocal calls
            calls += 1
            raise ConnectionError("unknown booking outcome")

        await self.manager.execute(
            tool_name="create_hotel_booking", operation=operation, retryable=False
        )
        self.assertEqual(calls, 1)

    async def test_tool_response_limit_has_safe_truncation(self):
        from pydantic import BaseModel

        from mcp_integration.runtime import MCPRuntime

        class Args(BaseModel):
            query: str

        class FakeTool:
            name = "search_flights"
            description = "Search flights"
            args_schema = Args
            metadata = None

            async def coroutine(self, **_arguments):
                return (["x" * 700], {"structured": True})

        async def run(**kwargs):
            return await kwargs["operation"]()

        with patch.object(execution, "settings", self.config), patch(
            "mcp_integration.runtime.settings", self.config
        ), patch("mcp_integration.runtime.mcp_execution.execute", side_effect=run):
            self.config.max_response_chars = 100
            guarded = MCPRuntime()._guard_tool(FakeTool(), "ignav")
            content, artifact = await guarded.coroutine(query="flights")

        self.assertIsInstance(content, str)
        self.assertTrue(content.endswith("[truncated]"))
        self.assertIsNone(artifact)

    async def test_concurrent_requests_all_release_redis_leases(self):
        await asyncio.gather(*(
            self.manager.execute(tool_name="search_flights", operation=lambda: async_value("ok"))
            for _ in range(6)
        ))
        self.assertEqual(len(self.redis.slots), 0)

    async def test_redis_cap_is_shared_across_worker_managers(self):
        second_worker = execution.MCPExecutionManager()
        second_worker._semaphore = asyncio.Semaphore(2)
        active = 0
        peak = 0

        async def call():
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return "ok"

        await asyncio.gather(*(
            manager.execute(tool_name="search_flights", operation=call)
            for manager in (self.manager, second_worker)
            for _ in range(3)
        ))
        self.assertLessEqual(peak, self.config.max_concurrent_calls)

    async def test_transient_classification_recognizes_server_errors(self):
        class Response:
            status_code = 503
            headers = {}

        class ServerError(Exception):
            response = Response()

        self.assertTrue(execution._is_transient(ServerError()))

    async def test_transient_classification_rejects_forbidden_errors(self):
        class Response:
            status_code = 403
            headers = {}

        class ForbiddenError(Exception):
            response = Response()

        self.assertFalse(execution._is_transient(ForbiddenError()))

    async def test_circuit_recovery_probe_failure_reopens(self):
        self.redis.circuit = "half_open"
        self.redis.probe = False
        self.config.max_retries = 0

        async def operation():
            raise ConnectionError("still down")

        await self.manager.execute(tool_name="search_flights", operation=operation)
        self.assertEqual(self.redis.circuit, "open")


async def async_value(value):
    return value


async def async_raise(exc):
    raise exc


if __name__ == "__main__":
    unittest.main()
