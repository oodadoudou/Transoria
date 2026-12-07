from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Mapping

from transoria.llm import LlmClient, ModelConfig, ProviderFormat, ThinkingLevel
from transoria.llm.client import ChatMessage, ChatRequest, TransportResult
from transoria.llm.tools import ToolSpec

SEARCH = ToolSpec(
    name="search",
    description="Find segments.",
    parameters={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
)


@dataclass
class FakeTransport:
    responses: list[TransportResult] = field(default_factory=list)
    calls: list[dict[str, object]] = field(default_factory=list)

    async def execute(
        self, url: str, headers: Mapping[str, str], payload: Mapping[str, object], timeout: float
    ) -> TransportResult:
        self.calls.append({"url": url, "payload": deepcopy(dict(payload))})
        return self.responses.pop(0)


def _model(provider: ProviderFormat, thinking: ThinkingLevel = ThinkingLevel.OFF) -> ModelConfig:
    return ModelConfig(
        id="m",
        display_name="m",
        provider_format=provider,
        base_url="https://example/api",
        model_id="model-x",
        api_keys=("k1",),
        thinking_level=thinking,
        timeout_seconds=10.0,
    )


def _chat(transport: FakeTransport, request: ChatRequest):
    return asyncio.run(LlmClient(transport=transport).chat(request))


def _round_trip(provider: ProviderFormat, first_body: dict, final_body: dict, thinking=ThinkingLevel.OFF):
    transport = FakeTransport(responses=[TransportResult(200, first_body), TransportResult(200, final_body)])
    model = _model(provider, thinking)
    first = _chat(
        transport,
        ChatRequest(model=model, system_prompt="sys", user_prompt="find 민지", tools=(SEARCH,), stream=True),
    )
    history = (
        ChatMessage(role="user", content="find 민지"),
        first.assistant_message(),
        *(
            ChatMessage(role="tool", content=f"result {call.arguments.get('query', '')}", tool_call_id=call.id, tool_name=call.name)
            for call in first.tool_calls
        ),
    )
    final = _chat(
        transport,
        ChatRequest(model=model, system_prompt="sys", user_prompt="", history=history, tools=(SEARCH,)),
    )
    return first, final, transport.calls


def test_openai_tool_calls_round_trip_with_reasoning_content() -> None:
    message = {
        "role": "assistant",
        "content": None,
        "reasoning_content": "think",
        "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "search", "arguments": '{"query":"민지"}'}},
            {"id": "c2", "type": "function", "function": {"name": "search", "arguments": "not json"}},
        ],
    }
    first, final, calls = _round_trip(
        ProviderFormat.OPENAI,
        {"choices": [{"message": message, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 5, "completion_tokens": 3}},
        {"choices": [{"message": {"role": "assistant", "content": "done"}}]},
        thinking=ThinkingLevel.MEDIUM,
    )

    assert [(call.id, call.name, dict(call.arguments)) for call in first.tool_calls] == [
        ("c1", "search", {"query": "민지"}),
        ("c2", "search", {}),
    ]
    assert first.tool_calls[1].invalid_arguments == "not json"
    assert first.reasoning == "think"
    assert final.content == "done" and final.tool_calls == ()
    first_payload, second_payload = calls[0]["payload"], calls[1]["payload"]
    assert "stream" not in first_payload
    assert first_payload["tools"][0]["function"]["name"] == "search"
    sent = second_payload["messages"]
    assert [item["role"] for item in sent] == ["system", "user", "assistant", "tool", "tool"]
    assert sent[2] == message
    assert sent[3] == {"role": "tool", "tool_call_id": "c1", "content": "result 민지"}


def test_anthropic_tool_use_round_trip_keeps_thinking_signature() -> None:
    blocks = [
        {"type": "thinking", "thinking": "plan", "signature": "sig-1"},
        {"type": "text", "text": "Searching."},
        {"type": "tool_use", "id": "tu1", "name": "search", "input": {"query": "민지"}},
        {"type": "tool_use", "id": "tu2", "name": "search", "input": {"query": "오빠"}},
    ]
    first, final, calls = _round_trip(
        ProviderFormat.ANTHROPIC,
        {"content": blocks, "stop_reason": "tool_use", "usage": {"input_tokens": 5, "output_tokens": 3}},
        {"content": [{"type": "text", "text": "done"}], "stop_reason": "end_turn"},
        thinking=ThinkingLevel.MEDIUM,
    )

    assert [call.id for call in first.tool_calls] == ["tu1", "tu2"]
    assert first.content == "Searching." and first.reasoning == "plan"
    assert final.content == "done"
    assert calls[0]["payload"]["tools"][0]["input_schema"]["required"] == ["query"]
    sent = calls[1]["payload"]["messages"]
    assert [item["role"] for item in sent] == ["user", "assistant", "user"]
    assert sent[1]["content"] == blocks
    results = sent[2]["content"]
    assert [item["tool_use_id"] for item in results] == ["tu1", "tu2"]
    assert results[-1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in results[0]


def test_google_function_call_round_trip_keeps_thought_signature() -> None:
    parts = [
        {"text": "plan", "thought": True},
        {"functionCall": {"name": "search", "args": {"query": "민지"}}, "thoughtSignature": "sig-g"},
    ]
    first, final, calls = _round_trip(
        ProviderFormat.GOOGLE,
        {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}]},
        {"candidates": [{"content": {"role": "model", "parts": [{"text": "done"}]}, "finishReason": "STOP"}]},
        thinking=ThinkingLevel.MEDIUM,
    )

    assert [(call.name, dict(call.arguments)) for call in first.tool_calls] == [("search", {"query": "민지"})]
    assert first.content == "" and first.reasoning == "plan"
    assert final.content == "done"
    assert calls[0]["payload"]["tools"][0]["functionDeclarations"][0]["name"] == "search"
    assert calls[0]["payload"]["generationConfig"]["thinkingConfig"]["includeThoughts"] is True
    sent = calls[1]["payload"]["contents"]
    assert [item["role"] for item in sent] == ["user", "model", "user"]
    assert sent[1]["parts"] == parts
    assert sent[2]["parts"] == [{"functionResponse": {"name": "search", "response": {"content": "result 민지"}}}]


def test_plain_requests_still_send_the_user_prompt_last() -> None:
    transport = FakeTransport(
        responses=[TransportResult(200, {"choices": [{"message": {"role": "assistant", "content": "ok"}}]})]
    )
    _chat(transport, ChatRequest(model=_model(ProviderFormat.OPENAI), system_prompt="", user_prompt="ping"))

    payload = transport.calls[0]["payload"]
    assert payload["messages"] == [{"role": "user", "content": "ping"}]
    assert "tools" not in payload
