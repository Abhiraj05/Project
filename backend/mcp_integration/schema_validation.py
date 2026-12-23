"""Validation helpers for Pydantic and JSON-Schema MCP tool arguments."""

from __future__ import annotations

import re
from typing import Any


def validate_tool_arguments(schema: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    """Validate discovered MCP arguments without assuming a Pydantic schema."""
    if isinstance(schema, type) or hasattr(schema, "model_validate"):
        try:
            validated = schema.model_validate(arguments)
        except AttributeError as exc:
            # Some SDKs provide a Pydantic class only as an instance-like schema
            # wrapper. Do not hide the wrapper shape: report it explicitly.
            raise TypeError(
                f"Pydantic MCP schema wrapper {type(schema).__name__} is not callable "
                "as a Pydantic model"
            ) from exc
        if hasattr(validated, "model_dump"):
            return validated.model_dump(by_alias=True, exclude_unset=True)
        return dict(validated)

    if isinstance(schema, dict):
        try:
            from jsonschema import Draft202012Validator
        except ImportError as exc:
            raise RuntimeError("JSON Schema validation requires the jsonschema package") from exc

        validator = Draft202012Validator(schema)
        errors = sorted(validator.iter_errors(arguments), key=lambda error: list(error.absolute_path))
        if errors:
            problem = errors[0]
            location = ".".join(str(part) for part in problem.absolute_path)
            raise ValueError(f"{location + ': ' if location else ''}{problem.message}")
        return dict(arguments)

    raise TypeError(
        f"Unsupported MCP argument schema type: {type(schema).__name__}"
    )


def schema_properties(schema: Any) -> set[str]:
    """Return discovered MCP schema property names, if exposed."""
    if hasattr(schema, "model_json_schema"):
        try:
            data = schema.model_json_schema()
        except Exception:
            return set()
        if isinstance(data, dict):
            return {str(key) for key in data.get("properties", {})}
    if isinstance(schema, dict):
        properties = schema.get("properties", {})
        if isinstance(properties, dict):
            return {str(key) for key in properties}
    return set()


def validate_country_code(value: Any) -> str:
    """Validate an MCP countryCode using ISO-3166-1 alpha-2 shape."""
    if not isinstance(value, str) or re.fullmatch(r"[A-Z]{2}", value) is None:
        raise ValueError("countryCode must be a two-letter uppercase ISO-3166-1 alpha-2 code")
    return value
