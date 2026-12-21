"""Minimize and redact data before it is sent to Langfuse."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from observability.config import settings

_SENSITIVE_KEYS = {
    "authorization", "cookie", "set_cookie", "password", "passwd", "token",
    "access_token", "refresh_token", "api_key", "apikey", "secret", "secret_key",
    "client_secret", "credential", "credentials", "email", "phone", "telephone",
    "full_name", "firstname", "lastname", "first_name", "last_name", "customer_name",
    "user_name", "address", "home_address", "database_url",
}
_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_PHONE = re.compile(r"(?<!\w)(?:\+\d{1,3}[ .-]?)?(?:\(\d{2,4}\)|\d{3})[ .-]?\d{3}[ .-]?\d{4}(?!\w)")
_CREDENTIALS = re.compile(
    r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+|\bAIza[0-9A-Za-z_-]{30,}|\bsk-lf-[0-9A-Za-z_-]{10,}"
)


def _is_sensitive_key(key: str) -> bool:
    normalized = key.casefold().replace("-", "_")
    if normalized in _SENSITIVE_KEYS or normalized in settings.sensitive_fields:
        return True
    return any(marker in normalized for marker in (
        "password", "passwd", "authorization", "cookie", "api_key", "access_token",
        "refresh_token", "client_secret", "private_key", "credential", "email", "phone",
    ))


def _redact_text(value: str) -> str:
    value = _CREDENTIALS.sub("[REDACTED_SECRET]", value)
    return _PHONE.sub("[REDACTED_PHONE]", _EMAIL.sub("[REDACTED_EMAIL]", value))


def sanitize(value: Any, *, max_string: int = 4000, depth: int = 0) -> Any:
    if depth > 10:
        return "[TRUNCATED_DEPTH]"
    if isinstance(value, dict):
        output = {}
        for key, child in list(value.items())[:100]:
            key_text = str(key)
            if _is_sensitive_key(key_text):
                output[key_text] = "[REDACTED]"
            else:
                output[key_text[:100]] = sanitize(child, max_string=max_string, depth=depth + 1)
        return output
    if isinstance(value, (list, tuple)):
        return [sanitize(child, max_string=max_string, depth=depth + 1) for child in list(value)[:100]]
    if isinstance(value, str):
        clean = _redact_text(value)
        return clean if len(clean) <= max_string else clean[:max_string] + "...[TRUNCATED]"
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if hasattr(value, "model_dump"):
        return sanitize(value.model_dump(mode="json"), max_string=max_string, depth=depth + 1)
    return _redact_text(str(value))[:max_string]


def safe_summary(value: Any) -> dict[str, Any]:
    try:
        encoded = json.dumps(sanitize(value), ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:
        encoded = repr(type(value).__name__)
    return {"captured": False, "sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest(), "characters": len(encoded)}
