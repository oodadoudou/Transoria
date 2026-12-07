"""Tool calling across the OpenAI-compatible, Anthropic and Google wire formats."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: Mapping[str, object]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Mapping[str, object]
    # Set when the model's argument text was not a JSON object.
    invalid_arguments: str = ""


@dataclass(frozen=True)
class ChatMessage:
    role: str
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str = ""
    tool_name: str = ""
    # The provider's own assistant message, replayed verbatim so thinking
    # signatures and reasoning text survive the round trip.
    native: object = field(default=None, compare=False)

    def to_payload(self) -> dict[str, str]:
        return {"role": self.role, "content": self.content}


def _arguments_from_json(text: object) -> tuple[Mapping[str, object], str]:
    if isinstance(text, Mapping):
        return dict(text), ""
    raw = "" if text is None else str(text)
    if not raw.strip():
        return {}, ""
    try:
        value = json.loads(raw)
    except ValueError:
        return {}, raw
    return (value, "") if isinstance(value, Mapping) else ({}, raw)


# OpenAI-compatible -------------------------------------------------------

_OPENAI_REPLAY_KEYS = ("role", "content", "tool_calls", "reasoning_content", "reasoning_details")


def openai_tools(tools: Sequence[ToolSpec]) -> list[dict[str, object]]:
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": dict(tool.parameters),
            },
        }
        for tool in tools
    ]


def openai_messages(history: Iterable[ChatMessage]) -> list[dict[str, object]]:
    messages: list[dict[str, object]] = []
    for message in history:
        if message.role == "tool":
            messages.append(
                {"role": "tool", "tool_call_id": message.tool_call_id, "content": message.content}
            )
        elif message.role == "assistant" and isinstance(message.native, Mapping):
            messages.append({key: message.native[key] for key in _OPENAI_REPLAY_KEYS if key in message.native})
        elif message.role == "assistant" and message.tool_calls:
            messages.append(
                {
                    "role": "assistant",
                    "content": message.content or None,
                    "tool_calls": [
                        {
                            "id": call.id,
                            "type": "function",
                            "function": {
                                "name": call.name,
                                "arguments": json.dumps(call.arguments, ensure_ascii=False),
                            },
                        }
                        for call in message.tool_calls
                    ],
                }
            )
        else:
            messages.append(message.to_payload())
    return messages


def openai_tool_calls(message: Mapping[str, object]) -> tuple[ToolCall, ...]:
    raw_calls = message.get("tool_calls")
    if not isinstance(raw_calls, list):
        return ()
    calls: list[ToolCall] = []
    for index, raw in enumerate(raw_calls):
        if not isinstance(raw, Mapping):
            continue
        function = raw.get("function")
        if not isinstance(function, Mapping) or not function.get("name"):
            continue
        arguments, invalid = _arguments_from_json(function.get("arguments"))
        calls.append(
            ToolCall(
                id=str(raw.get("id") or f"call_{index}"),
                name=str(function["name"]),
                arguments=arguments,
                invalid_arguments=invalid,
            )
        )
    return tuple(calls)


# Anthropic ---------------------------------------------------------------


def anthropic_tools(tools: Sequence[ToolSpec]) -> list[dict[str, object]]:
    return [
        {"name": tool.name, "description": tool.description, "input_schema": dict(tool.parameters)}
        for tool in tools
    ]


def anthropic_messages(history: Iterable[ChatMessage]) -> list[dict[str, object]]:
    messages: list[dict[str, object]] = []
    for message in history:
        if message.role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": message.tool_call_id,
                "content": message.content,
            }
            previous = messages[-1] if messages else None
            if (
                previous is not None
                and previous["role"] == "user"
                and isinstance(previous["content"], list)
                and all(item.get("type") == "tool_result" for item in previous["content"])
            ):
                previous["content"] = [*previous["content"], block]
            else:
                messages.append({"role": "user", "content": [block]})
        elif message.role == "assistant" and isinstance(message.native, list):
            messages.append({"role": "assistant", "content": list(message.native)})
        elif message.role == "assistant" and message.tool_calls:
            blocks: list[dict[str, object]] = []
            if message.content:
                blocks.append({"type": "text", "text": message.content})
            blocks.extend(
                {"type": "tool_use", "id": call.id, "name": call.name, "input": dict(call.arguments)}
                for call in message.tool_calls
            )
            messages.append({"role": "assistant", "content": blocks})
        else:
            messages.append(message.to_payload())
    return messages


def anthropic_cache_last_message(messages: list[dict[str, object]]) -> None:
    """Mark the newest message so the next agent step reads the shared prefix from cache."""

    if not messages:
        return
    last = messages[-1]
    content = last["content"]
    if isinstance(content, str):
        last["content"] = [{"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}]
    elif isinstance(content, list) and content:
        last["content"] = [*content[:-1], {**content[-1], "cache_control": {"type": "ephemeral"}}]


def anthropic_tool_calls(blocks: Sequence[object]) -> tuple[ToolCall, ...]:
    calls: list[ToolCall] = []
    for block in blocks:
        if not isinstance(block, Mapping) or block.get("type") != "tool_use":
            continue
        arguments, invalid = _arguments_from_json(block.get("input"))
        calls.append(
            ToolCall(
                id=str(block.get("id") or f"call_{len(calls)}"),
                name=str(block.get("name", "")),
                arguments=arguments,
                invalid_arguments=invalid,
            )
        )
    return tuple(calls)


# Google ------------------------------------------------------------------


def google_tools(tools: Sequence[ToolSpec]) -> list[dict[str, object]]:
    return [
        {
            "functionDeclarations": [
                {"name": tool.name, "description": tool.description, "parameters": dict(tool.parameters)}
                for tool in tools
            ]
        }
    ]


def google_contents(history: Iterable[ChatMessage]) -> list[dict[str, object]]:
    contents: list[dict[str, object]] = []
    for message in history:
        if message.role == "tool":
            part = {
                "functionResponse": {
                    "name": message.tool_name,
                    "response": {"content": message.content},
                }
            }
            previous = contents[-1] if contents else None
            if (
                previous is not None
                and previous["role"] == "user"
                and all("functionResponse" in item for item in previous["parts"])
            ):
                previous["parts"] = [*previous["parts"], part]
            else:
                contents.append({"role": "user", "parts": [part]})
        elif message.role == "assistant" and isinstance(message.native, list):
            contents.append({"role": "model", "parts": list(message.native)})
        elif message.role == "assistant" and message.tool_calls:
            parts: list[dict[str, object]] = []
            if message.content:
                parts.append({"text": message.content})
            parts.extend(
                {"functionCall": {"name": call.name, "args": dict(call.arguments)}}
                for call in message.tool_calls
            )
            contents.append({"role": "model", "parts": parts})
        else:
            contents.append(
                {
                    "role": "model" if message.role == "assistant" else message.role,
                    "parts": [{"text": message.content}],
                }
            )
    return contents


def google_tool_calls(parts: Sequence[object]) -> tuple[ToolCall, ...]:
    calls: list[ToolCall] = []
    for part in parts:
        if not isinstance(part, Mapping):
            continue
        function = part.get("functionCall")
        if not isinstance(function, Mapping) or not function.get("name"):
            continue
        arguments, invalid = _arguments_from_json(function.get("args"))
        calls.append(
            ToolCall(
                id=str(function.get("id") or f"call_{len(calls)}"),
                name=str(function["name"]),
                arguments=arguments,
                invalid_arguments=invalid,
            )
        )
    return tuple(calls)


__all__ = [
    "ChatMessage",
    "ToolCall",
    "ToolSpec",
    "anthropic_cache_last_message",
    "anthropic_messages",
    "anthropic_tool_calls",
    "anthropic_tools",
    "google_contents",
    "google_tool_calls",
    "google_tools",
    "openai_messages",
    "openai_tool_calls",
    "openai_tools",
]
