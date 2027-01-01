"""Measure provider round trips without logging requests, responses or identifiers."""
from __future__ import annotations

import logging
from time import perf_counter

logger = logging.getLogger(__name__)
_MODELS = frozenset(("gpt-6-luna", "gpt-6.1-terra", "gpt-6.1-sol", "text-embedding-3-small"))


def timed_call(operation, call, /, *args, **kwargs):
    """Use a fixed operation label. A returned response still needs domain validation."""
    model = kwargs.get("model")
    if operation == "openai.vlm":
        model = kwargs["json"]["model"]
    label = model if isinstance(model, str) and model in _MODELS else "other"
    started = perf_counter()
    outcome = "exception"
    try:
        result = call(*args, **kwargs)
        outcome = "returned"
        if operation == "openai.vlm" and result.status_code != 200:
            outcome = "http_error"
        return result
    finally:
        logger.info(
            "AI_PROVIDER_LATENCY | operation=%s | model=%s | outcome=%s | elapsed_ms=%.1f",
            operation, label, outcome, (perf_counter() - started) * 1000,
        )
