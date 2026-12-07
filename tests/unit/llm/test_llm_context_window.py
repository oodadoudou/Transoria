from __future__ import annotations

from contextlib import contextmanager

import httpx

from tests.unit.bridge.test_bridge_handlers_model_profiles import _StubHttpClient, _StubHttpResponse
from transoria.bridge.handlers.model_profiles import detect_context_window
from transoria.llm.config import ModelConfig, ProviderFormat
from transoria.llm.context_window import entry_context_window, known_context_window


def _profile(model_id: str, provider: ProviderFormat = ProviderFormat.OPENAI, keys: tuple[str, ...] = ("k",)) -> ModelConfig:
    return ModelConfig(
        id="p", display_name="P", provider_format=provider, base_url="https://host/v1", model_id=model_id, api_keys=keys
    )


def _factory(payload: object, status: int = 200):
    client = _StubHttpClient(response=_StubHttpResponse(status_code=status, text="", json_payload=payload))

    @contextmanager
    def factory(timeout: float):
        yield client

    return factory


def test_entry_fields_across_providers() -> None:
    assert entry_context_window({"id": "a", "context_length": 262_144}) == 262_144
    assert entry_context_window({"name": "models/gemini", "inputTokenLimit": 1_048_576}) == 1_048_576
    assert entry_context_window({"id": "a", "max_model_len": 32_768}) == 32_768
    assert entry_context_window({"id": "a", "top_provider": {"context_length": 65_536}}) == 65_536
    assert entry_context_window({"id": "a", "context_length": True}) == 0
    assert entry_context_window({"id": "a"}) == 0


def test_known_families() -> None:
    assert known_context_window("google/gemini-2.5-pro") == 1_048_576
    assert known_context_window("gpt-4.1-mini") == 1_047_576
    assert known_context_window("claude-sonnet-4") == 200_000
    assert known_context_window("deepseek-v4.1-flash") == 0


def test_detect_reads_the_matching_model_from_the_list() -> None:
    payload = {"data": [{"id": "other", "context_length": 8_000}, {"id": "deepseek/deepseek-v3.2", "context_length": 163_840}]}
    assert detect_context_window(_profile("deepseek/deepseek-v3.2"), _factory(payload)) == 163_840
    assert detect_context_window(_profile("missing"), _factory(payload)) == 0


def test_detect_gives_zero_without_a_key_for_anthropic_or_on_failure() -> None:
    payload = {"data": [{"id": "m", "context_length": 1}]}
    assert detect_context_window(_profile("m", keys=()), _factory(payload)) == 0
    assert detect_context_window(_profile("m", provider=ProviderFormat.ANTHROPIC), _factory(payload)) == 0
    assert detect_context_window(_profile("m"), _factory({}, status=500)) == 0

    @contextmanager
    def broken(timeout: float):
        raise httpx.ConnectError("offline")
        yield

    assert detect_context_window(_profile("m"), broken) == 0
