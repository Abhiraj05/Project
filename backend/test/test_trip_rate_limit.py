import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

import middleware.rate_limiter as limiter


class TripRateLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_redis_script_increments_scoped_counter(self):
        redis = AsyncMock()
        redis.eval.return_value = [2, 45]
        with patch.object(limiter, "get_redis_client", return_value=redis):
            await limiter.enforce_rate_limit("user@example.com", limit=5, window_seconds=60)
        redis.eval.assert_awaited_once_with(
            limiter.RATE_LIMIT_SCRIPT,
            1,
            "rate_limit:trip_generation:user@example.com",
            60,
        )

    async def test_limit_exceeded_returns_429_and_retry_after(self):
        redis = AsyncMock()
        redis.eval.return_value = [6, 23]
        with patch.object(limiter, "get_redis_client", return_value=redis):
            with self.assertRaises(HTTPException) as raised:
                await limiter.enforce_rate_limit("user-1", limit=5, window_seconds=60)
        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.headers["Retry-After"], "23")


if __name__ == "__main__":
    unittest.main()
