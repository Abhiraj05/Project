import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _positive_int(name: str, default: int, *, minimum: int = 1) -> int:
    value = int(os.getenv(name, str(default)))
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def _positive_float(name: str, default: float, *, minimum: float = 0.1) -> float:
    value = float(os.getenv(name, str(default)))
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def _bounded_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    value = int(os.getenv(name, str(default)))
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


@dataclass(frozen=True)
class MCPSettings:
    max_concurrent_calls: int = _positive_int("MCP_MAX_CONCURRENT_CALLS", 8)
    tool_timeout: float = _positive_float("MCP_TOOL_TIMEOUT", 20.0)
    trip_timeout: float = _positive_float("MCP_TRIP_TIMEOUT", 120.0)
    max_research_rounds: int = _bounded_int(
        "TRIP_MAX_RESEARCH_ROUNDS", 2, minimum=1, maximum=2
    )
    activity_search_concurrency: int = _bounded_int(
        "ACTIVITY_SEARCH_CONCURRENT", 3, minimum=1, maximum=5
    )
    max_reallocation_cycles: int = _bounded_int(
        "TRIP_MAX_REALLOCATION_CYCLES", 1, minimum=0, maximum=1
    )
    max_retries: int = _positive_int("MCP_MAX_RETRIES", 2, minimum=0)
    retry_base_delay: float = _positive_float("MCP_RETRY_BASE_DELAY", 0.5)
    circuit_breaker_threshold: int = _positive_int(
        "MCP_CIRCUIT_BREAKER_THRESHOLD", 5
    )
    circuit_breaker_reset_timeout: float = _positive_float(
        "MCP_CIRCUIT_BREAKER_RESET_TIMEOUT", 30.0
    )
    concurrency_wait_timeout: float = _positive_float(
        "MCP_CONCURRENCY_WAIT_TIMEOUT", 10.0
    )
    max_response_chars: int = _positive_int("MCP_MAX_RESPONSE_CHARS", 20000)
    booking_dedupe_ttl: int = _positive_int(
        "MCP_BOOKING_DEDUPE_TTL", 86400
    )


settings = MCPSettings()
