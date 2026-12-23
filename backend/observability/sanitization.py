"""Minimize and redact data before it is sent to Langfuse."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from observability.config import settings

_SENSITIVE_KEYS = {
    "authorization", "cookie", "setcookie", "password", "passwd", "token",
    "apikey", "secret", "clientsecret", "credential", "credentials", "email",
    "phone", "telephone", "fullname", "firstname", "lastname",
    "customername", "username", "address", "postaladdress", "homeaddress",
    "dateofbirth", "birthdate", "dob", "passport", "nationalid", "databaseurl",
}
_PERSON_NAME_PREFIXES = (
    "full", "first", "last", "given", "family", "customer", "user", "account",
    "contact", "person", "passenger", "traveler", "traveller",
)
_TECHNICAL_NAME_PARENTS = {
    "toolcalls", "functioncalls", "schema", "properties", "fields", "provider",
    "server", "model", "module", "class", "event", "metric", "trace", "span",
    "resource", "operation", "route", "endpoint", "argument", "request", "response",
    "result", "error", "exception", "task", "service", "database", "table", "column",
}
_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_PHONE = re.compile(r"(?<!\w)(?:\+\d{1,3}[ .-]?)?(?:\(\d{2,4}\)|\d{3})[ .-]?\d{3}[ .-]?\d{4}(?!\w)")
_CREDENTIALS = re.compile(
    r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+|\bAIza[0-9A-Za-z_-]{30,}|\bsk-lf-[0-9A-Za-z_-]{10,}"
)
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?ix)"
    r"(?P<key>(?:x[-_ ]?)?(?:api[-_ ]?key|authorization|"
    r"(?:(?:access|refresh|auth|bearer)[-_ ]?)?token|password|passwd|"
    r"secret|cookie|credential))"
    r"\s*[\"']?\s*[:=]\s*"
    r"(?:Bearer\s+[^\s,;}\]]+|\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)"
)


def _normalized_key(key: str) -> str:
    # Convert camelCase and separator variants to one case-insensitive form.
    camel_separated = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    normalized = re.sub(r"[^a-z0-9]+", "_", camel_separated.casefold()).strip("_")
    return normalized.replace("_", "")


def _is_sensitive_key(key: str, parent_key: str = "") -> bool:
    compact = _normalized_key(key)
    configured = {
        re.sub(r"[^a-z0-9]+", "", field.casefold())
        for field in settings.sensitive_fields
    }
    if compact in _SENSITIVE_KEYS or compact in configured:
        return True
    if compact == "name":
        return _normalized_key(parent_key) not in _TECHNICAL_NAME_PARENTS
    if any(marker in compact for marker in (
        "password", "passwd", "authorization", "cookie", "apikey", "token",
        "secret", "credential", "email", "phone", "telephone", "address",
    )):
        return True
    return compact.endswith("name") and any(
        compact.startswith(prefix) for prefix in _PERSON_NAME_PREFIXES
    )


def _redact_text(value: str) -> str:
    value = _CREDENTIAL_ASSIGNMENT.sub(
        lambda match: f"{match.group('key')}=[REDACTED_SECRET]", value
    )
    value = _CREDENTIALS.sub("[REDACTED_SECRET]", value)
    return _PHONE.sub("[REDACTED_PHONE]", _EMAIL.sub("[REDACTED_EMAIL]", value))


def sanitize(
    value: Any, *, max_string: int = 4000, depth: int = 0, _parent_key: str = ""
) -> Any:
    if depth > 10:
        return "[TRUNCATED_DEPTH]"
    if isinstance(value, dict):
        output = {}
        for key, child in list(value.items())[:100]:
            key_text = str(key)
            if _is_sensitive_key(key_text, _parent_key):
                output[key_text] = "[REDACTED]"
            else:
                output[key_text[:100]] = sanitize(
                    child, max_string=max_string, depth=depth + 1, _parent_key=key_text
                )
        return output
    if isinstance(value, (list, tuple)):
        return [
            sanitize(child, max_string=max_string, depth=depth + 1, _parent_key=_parent_key)
            for child in list(value)[:100]
        ]
    if isinstance(value, str):
        clean = _redact_text(value)
        return clean if len(clean) <= max_string else clean[:max_string] + "...[TRUNCATED]"
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if hasattr(value, "model_dump"):
        return sanitize(
            value.model_dump(mode="json"), max_string=max_string,
            depth=depth + 1, _parent_key=_parent_key,
        )
    return _redact_text(str(value))[:max_string]


def safe_summary(value: Any) -> dict[str, Any]:
    try:
        encoded = json.dumps(sanitize(value), ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:
        encoded = repr(type(value).__name__)
    return {"captured": False, "sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest(), "characters": len(encoded)}
