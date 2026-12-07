"""How many input tokens a model accepts, when the profile does not say."""

from __future__ import annotations

from collections.abc import Mapping

DEFAULT_CONTEXT_WINDOW = 128_000

# Model list fields that carry the window, across OpenAI-compatible hosts and Google.
_ENTRY_FIELDS = ("context_length", "context_window", "max_context_length", "max_model_len", "inputTokenLimit")

# Checked in order, so more specific names come first.
_KNOWN = (
    ("gemini", 1_048_576),
    ("gpt-4.1", 1_047_576),
    ("gpt-5", 400_000),
    ("claude", 200_000),
)


def entry_context_window(entry: Mapping[str, object]) -> int:
    for key in _ENTRY_FIELDS:
        value = entry.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return int(value)
    provider = entry.get("top_provider")
    return entry_context_window(provider) if isinstance(provider, Mapping) else 0


def known_context_window(model_id: str) -> int:
    name = model_id.lower()
    return next((window for marker, window in _KNOWN if marker in name), 0)


__all__ = ["DEFAULT_CONTEXT_WINDOW", "entry_context_window", "known_context_window"]
