import os
from dotenv import load_dotenv
from redis.asyncio import Redis

load_dotenv()

REDIS_URL = os.getenv(
    "REDIS_URL",
    "redis://localhost:6379/0"
)

redis_client: Redis | None = None


async def connect_to_redis():
    global redis_client

    client = Redis.from_url(
        REDIS_URL,
        decode_responses=True,
        max_connections=20,
        # redis-py 8 defaults to RESP3 and sends HELLO. Some Redis-compatible
        # services still support only RESP2, which is sufficient for our use.
        protocol=2,
    )

    try:
        await client.ping()
    except Exception:
        await client.aclose()
        raise

    redis_client = client

    print("Redis connection established")


async def close_redis_connection():
    global redis_client

    if redis_client:
        await redis_client.aclose()
        redis_client = None

        print("Redis connection closed")


def get_redis_client() -> Redis:
    if redis_client is None:
        raise RuntimeError("Redis client is not initialized")

    return redis_client
