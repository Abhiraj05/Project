"""Fail-open observation helpers shared by Gemini, orchestration and MCP."""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Iterator

from observability.client import get_langfuse
from observability.config import settings
from observability.sanitization import safe_summary, sanitize

logger = logging.getLogger(__name__)


def _payload(value: Any, *, enabled: bool) -> Any:
    return sanitize(value) if enabled else safe_summary(value)


@contextlib.contextmanager
def observation(
    name: str,
    *,
    as_type: str = "span",
    input: Any = None,
    metadata: dict[str, Any] | None = None,
    model: str | None = None,
    model_parameters: dict[str, Any] | None = None,
) -> Iterator[Any | None]:
    """Create an active v5 observation; tracing errors never affect the caller."""
    client = get_langfuse()
    if client is None:
        yield None
        return

    manager = None
    current = None
    try:
        params: dict[str, Any] = {
            "name": name,
            "as_type": as_type,
            "metadata": sanitize(metadata or {}),
        }
        if input is not None:
            params["input"] = _payload(
                input,
                enabled=settings.capture_input or settings.environment.casefold() == "development",
            )
        if model:
            params["model"] = model
        if model_parameters:
            params["model_parameters"] = sanitize(model_parameters)
        manager = client.start_as_current_observation(**params)
        current = manager.__enter__()
    except Exception as exc:
        logger.warning("Langfuse observation start failed: name=%s error=%s", name, type(exc).__name__)
        manager = None
        current = None

    try:
        yield current
    except BaseException as exc:
        failure = {"error_type": type(exc).__name__}
        http_status = getattr(exc, "status_code", None)
        if isinstance(http_status, int):
            failure["http_status"] = http_status
        update_observation(
            current,
            level="ERROR",
            status_message=type(exc).__name__,
            output=failure,
        )
        raise
    finally:
        if manager is not None:
            try:
                manager.__exit__(None, None, None)
            except Exception as exc:
                logger.warning("Langfuse observation end failed: name=%s error=%s", name, type(exc).__name__)


def update_observation(observation_obj: Any, **values: Any) -> None:
    if observation_obj is None:
        return
    try:
        development = settings.environment.casefold() == "development"
        if "input" in values:
            values["input"] = _payload(values["input"], enabled=settings.capture_input or development)
        if "output" in values:
            values["output"] = _payload(values["output"], enabled=settings.capture_output or development)
        if "metadata" in values:
            values["metadata"] = sanitize(values["metadata"])
        observation_obj.update(**values)
    except Exception as exc:
        logger.warning("Langfuse observation update failed: %s", type(exc).__name__)


def record_score(
    observation_obj: Any,
    *,
    name: str,
    value: float | str,
    data_type: str = "NUMERIC",
    comment: str | None = None,
) -> None:
    """Attach a deterministic application outcome score when supported."""
    if observation_obj is None:
        return
    try:
        observation_obj.score(name=name, value=value, data_type=data_type, comment=comment)
    except Exception as exc:
        logger.warning("Langfuse score recording failed: %s", type(exc).__name__)


def langchain_messages(messages: Any) -> list[dict[str, Any]]:
    result = []
    for message in messages or []:
        entry: dict[str, Any] = {
            "role": getattr(message, "type", type(message).__name__),
            "content": getattr(message, "content", ""),
        }
        calls = getattr(message, "tool_calls", None)
        if calls:
            entry["tool_calls"] = calls
        result.append(entry)
    return result


def _message_output(response: Any) -> dict[str, Any]:
    output: dict[str, Any] = {"content": getattr(response, "content", None)}
    calls = getattr(response, "tool_calls", None)
    if calls:
        output["tool_calls"] = calls
    response_metadata = getattr(response, "response_metadata", None)
    if isinstance(response_metadata, dict):
        output["finish_reason"] = response_metadata.get("finish_reason")
    return output


def record_generation_result(observation_obj: Any, response: Any) -> None:
    try:
        usage = getattr(response, "usage_metadata", None)
        usage_details = None
        if isinstance(usage, dict):
            usage_details = {
                name: int(value)
                for name, value in (
                    ("input", usage.get("input_tokens")),
                    ("output", usage.get("output_tokens")),
                    ("total", usage.get("total_tokens")),
                )
                if isinstance(value, (int, float)) and value >= 0
            }
            input_details = usage.get("input_token_details") or {}
            cached = input_details.get("cache_read") if isinstance(input_details, dict) else None
            if isinstance(cached, (int, float)) and cached >= 0:
                usage_details["input_cached"] = int(cached)
        response_metadata = getattr(response, "response_metadata", None)
        candidate_finish_reason = None
        if isinstance(response_metadata, dict):
            candidate_finish_reason = (
                response_metadata.get("candidate_finish_reason")
                or response_metadata.get("finish_reason")
            )
            candidates = response_metadata.get("candidates")
            if candidate_finish_reason is None and isinstance(candidates, list) and candidates:
                first = candidates[0]
                if isinstance(first, dict):
                    candidate_finish_reason = first.get("finish_reason")
        metadata = {
            "usage_available": bool(usage_details),
            "finish_reason": response_metadata.get("finish_reason")
            if isinstance(response_metadata, dict) else None,
            "candidate_finish_reason": candidate_finish_reason,
        }
        values: dict[str, Any] = {"output": _message_output(response), "metadata": metadata}
        if usage_details:
            values["usage_details"] = usage_details
        update_observation(observation_obj, **values)
    except Exception as exc:
        logger.warning("Langfuse generation result recording failed: %s", type(exc).__name__)
