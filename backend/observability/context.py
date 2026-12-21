"""Async-safe context shared by pipeline spans and Gemini generations."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

_generation_context: ContextVar[dict[str, object]] = ContextVar(
    "langfuse_generation_context", default={"stage": "unspecified"}
)


def current_generation_stage() -> str:
    return str(_generation_context.get().get("stage", "unspecified"))


def current_generation_metadata() -> dict[str, object]:
    return dict(_generation_context.get())


@contextmanager
def generation_stage(name: str, *, prompt: object | None = None) -> Iterator[None]:
    metadata: dict[str, object] = {"stage": name}
    if prompt is not None:
        metadata.update({
            "prompt_name": getattr(prompt, "name", None),
            "prompt_source": getattr(prompt, "source", "local"),
            "prompt_version": getattr(prompt, "version", None),
            "prompt_label": getattr(prompt, "label", None),
        })
    token = _generation_context.set(metadata)
    try:
        yield
    finally:
        _generation_context.reset(token)
