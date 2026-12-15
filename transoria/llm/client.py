"""OpenAI-compatible chat client with API-key rotation and pluggable transport.

The client is async-first because the task runtime in Section 10 needs
asyncio-friendly concurrency limits and cooperative cancellation. Tests inject
a fake :class:`ChatTransport`; production uses :class:`HttpxChatTransport`.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit
from typing import Callable, Mapping, Protocol

import httpx

from transoria.llm.config import ModelConfig, ProviderFormat, ThinkingLevel
from transoria.llm.glm import (
    glm_anthropic_fields,
    glm_requires_thinking,
    glm_thinking_fields,
)
from transoria.llm.io_log import log_error, log_recv, log_send
from transoria.llm.usage import TokenUsage, estimate_tokens_from_text
from transoria.llm.tools import (
    ChatMessage,
    ToolCall,
    ToolSpec,
    anthropic_cache_last_message,
    anthropic_messages,
    anthropic_tool_calls,
    anthropic_tools,
    google_contents,
    google_tool_calls,
    google_tools,
    openai_messages,
    openai_tool_calls,
    openai_tools,
)
from transoria.runtime.key_pool import AllKeysFailedError, KeyPool
from transoria.runtime.rate_limit import check_request_stop, request_guard, shared_rpm_limiter
from transoria.runtime.request_log import RequestLogHandle, begin_llm_request


class LlmRequestError(RuntimeError):
    """Raised when the provider returns a non-recoverable error.

    Carries a stable ``code`` string for frontend localization. The default
    is ``llm.error``; specific call sites set codes like
    ``llm.http_error``, ``llm.line_count_mismatch``, ``llm.transport_error``,
    or ``llm.no_api_key`` (subclass) so the UI can render localized messages
    without parsing the human-readable text.
    """

    code: str = "llm.error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class NoApiKeyError(LlmRequestError):
    """Raised when the model has no resolved API keys."""

    code: str = "llm.no_api_key"


class LlmDegenerateOutputError(LlmRequestError):
    code: str = "llm.degenerate_output"

    def __init__(self, partial_response: str, usage: TokenUsage) -> None:
        super().__init__(
            "Model output entered a runaway repetition loop.",
            code=self.code,
        )
        self.partial_response = partial_response
        self.usage = usage


class LlmTruncatedResponseError(LlmRequestError):
    """Raised when a provider returns usable content cut off by its token cap."""

    code: str = "llm.length_truncated"

    def __init__(
        self,
        partial_response: str,
        usage: TokenUsage,
        *,
        finish_reason: str,
        model_id: str,
    ) -> None:
        super().__init__(
            f"Provider returned finish_reason={finish_reason!r} "
            f"for model {model_id!r}.",
            code=self.code,
        )
        self.partial_response = partial_response
        self.usage = usage
        self.finish_reason = finish_reason


class LlmFilteredResponseError(LlmRequestError):
    """Raised when a provider filters a response after emitting usable text."""

    code: str = "llm.content_filter"

    def __init__(
        self,
        partial_response: str,
        usage: TokenUsage,
        *,
        finish_reason: str,
        model_id: str,
    ) -> None:
        super().__init__(
            f"Provider returned finish_reason={finish_reason!r} "
            f"for model {model_id!r}.",
            code=self.code,
        )
        self.partial_response = partial_response
        self.usage = usage
        self.finish_reason = finish_reason


@dataclass(frozen=True)
class ChatRequest:
    model: ModelConfig
    system_prompt: str
    user_prompt: str
    history: tuple[ChatMessage, ...] = field(default_factory=tuple)
    temperature: float | None = None
    stream: bool = False
    detect_stream_repetition: bool = False
    # Optional task-scoped key pool. When provided, the client picks
    # keys via round-robin from the pool instead of iterating
    # ``model.api_keys`` in order. Persistent auth failures evict
    # the offending key; pool exhaustion raises
    # ``llm.all_keys_failed``.
    key_pool: KeyPool | None = None
    # Free-form tag the runner sets to identify this request in stderr
    # IO logs, e.g. ``"glossary chunk-00012"``.
    log_label: str = ""
    # Explicit per-request output cap; None keeps each provider's own default.
    max_output_tokens: int | None = None
    tools: tuple[ToolSpec, ...] = ()
    on_partial: Callable[[str], None] | None = None
    on_reasoning_partial: Callable[[str], None] | None = None


@dataclass(frozen=True)
class ChatResponse:
    content: str
    usage: TokenUsage
    raw: Mapping[str, object] | None = None
    finish_reason: str | None = None
    unsupported_parameters: tuple[str, ...] = ()
    tool_calls: tuple[ToolCall, ...] = ()
    native_message: object = None
    # Reasoning text the provider returned alongside the answer, for display only.
    reasoning: str = ""

    def assistant_message(self) -> ChatMessage:
        return ChatMessage(
            role="assistant",
            content=self.content,
            tool_calls=self.tool_calls,
            native=self.native_message,
        )


@dataclass(frozen=True)
class TransportResult:
    status_code: int
    body: Mapping[str, object]


class ChatTransport(Protocol):
    async def execute(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, object],
        timeout: float,
    ) -> TransportResult: ...


class HttpxChatTransport:
    """Default transport using ``httpx.AsyncClient``.

    When the request payload sets ``stream=True`` the transport opens a
    streaming connection and accumulates Server-Sent-Events ``data:`` lines
    into the synthesized response body. This keeps the public return type
    stable (``TransportResult``) while letting the caller cancel mid-stream
    via ``asyncio.CancelledError`` — the underlying connection closes
    immediately rather than waiting for the full response to drain.

    ``proxy`` (when set to a non-empty URL) routes every outbound LLM
    call through that proxy. Empty / ``None`` falls back to httpx's
    default which honors ``HTTPS_PROXY`` / ``HTTP_PROXY`` env vars; this
    matches the App Settings hint that promises proxy support.
    """

    _MAX_CONNECTIONS = 100
    _MAX_KEEPALIVE_CONNECTIONS = 100
    _KEEPALIVE_EXPIRY_SECONDS = 30.0
    _REQUEST_LOG_PROGRESS_SECONDS = 15.0
    _REQUEST_LOG_PROGRESS_CHARS = 4096

    def __init__(self, proxy: str | None = None) -> None:
        self._proxy = proxy or None  # normalize "" → None
        self._client: httpx.AsyncClient | None = None

    def _client_kwargs(self) -> dict[str, object]:
        kwargs: dict[str, object] = {
            "limits": httpx.Limits(
                max_connections=self._MAX_CONNECTIONS,
                max_keepalive_connections=self._MAX_KEEPALIVE_CONNECTIONS,
                keepalive_expiry=self._KEEPALIVE_EXPIRY_SECONDS,
            )
        }
        if self._proxy is not None:
            kwargs["proxy"] = self._proxy
        return kwargs

    def _get_client(self) -> httpx.AsyncClient:
        client = self._client
        if client is None or client.is_closed:
            client = httpx.AsyncClient(**self._client_kwargs())
            self._client = client
        return client

    async def aclose(self) -> None:
        client = self._client
        if client is not None:
            await client.aclose()
            self._client = None

    async def execute(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, object],
        timeout: float,
    ) -> TransportResult:
        return await self.execute_observed(
            url, headers, payload, timeout, request_log=None
        )

    async def execute_observed(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, object],
        timeout: float,
        request_log: RequestLogHandle | None,
        detect_stream_repetition: bool = False,
        on_partial: Callable[[str], None] | None = None,
        on_reasoning_partial: Callable[[str], None] | None = None,
    ) -> TransportResult:
        if bool(payload.get("stream")):
            return await self._execute_streaming(
                url,
                headers,
                payload,
                timeout,
                request_log=request_log,
                detect_stream_repetition=detect_stream_repetition,
                on_partial=on_partial,
                on_reasoning_partial=on_reasoning_partial,
            )
        response = await self._get_client().post(
            url,
            headers=dict(headers),
            json=dict(payload),
            timeout=timeout,
        )
        try:
            body = response.json()
        except ValueError:
            body = {"raw_text": response.text}
        return TransportResult(status_code=response.status_code, body=body)

    async def _execute_streaming(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, object],
        timeout: float,
        *,
        request_log: RequestLogHandle | None = None,
        detect_stream_repetition: bool = False,
        on_partial: Callable[[str], None] | None = None,
        on_reasoning_partial: Callable[[str], None] | None = None,
    ) -> TransportResult:
        import json

        chunks: list[str] = []
        stream_done = False
        calls: dict[int, dict] = {}
        reasoning: list[str] = []
        last_reasoning_preview = 0.0
        last_preview = 0.0
        usage: Mapping[str, object] | None = None
        finish_reason: str | None = None
        status_code = 0
        last_progress_at = time.monotonic()
        last_progress_chars = 0
        current_chars = 0
        first_token_logged = False
        thinking_detected = False
        last_repetition_check_chars = 0
        prompt_text = (
            _prompt_text_from_payload(payload) if detect_stream_repetition else ""
        )
        async with self._get_client().stream(
            "POST",
            url,
            headers=dict(headers),
            json=dict(payload),
            timeout=timeout,
        ) as response:
            status_code = response.status_code
            if request_log is not None:
                request_log.progress(
                    phase="headers_received", status_code=status_code
                )
            if status_code >= 400:
                body_text = await response.aread()
                return TransportResult(
                    status_code=status_code,
                    body={"raw_text": body_text.decode("utf-8", "replace")},
                )
            if "application/json" in response.headers.get("content-type", ""):
                await response.aread()
                return TransportResult(status_code=status_code, body=response.json())
            async for line in response.aiter_lines():
                if not line:
                    continue
                if line.startswith(":") or line.startswith("event:"):
                    continue
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    stream_done = True
                    break
                try:
                    event = json.loads(data)
                except ValueError:
                    continue
                thinking_detected = thinking_detected or _response_has_thinking(event)
                # OpenAI / Volcengine: ``choices[*].delta.content``
                choices = event.get("choices") or []
                for choice in choices:
                    if choice.get("index", 0) != 0:
                        continue
                    delta = choice.get("delta") or {}
                    if payload.get("tools"):
                        thought = delta.get("reasoning_content") or delta.get("reasoning")
                        if isinstance(thought, str):
                            reasoning.append(thought)
                            if on_reasoning_partial and time.monotonic() - last_reasoning_preview >= 0.12:
                                on_reasoning_partial("".join(reasoning))
                                last_reasoning_preview = time.monotonic()
                        for part in delta.get("tool_calls") or ():
                            index = int(part.get("index", 0))
                            call = calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                            if part.get("id"):
                                call["id"] = part["id"]
                            for key in ("name", "arguments"):
                                call["function"][key] += (part.get("function") or {}).get(key) or ""
                    text = delta.get("content")
                    if isinstance(text, str):
                        chunks.append(text)
                        current_chars += len(text)
                        if on_partial and time.monotonic() - last_preview >= 0.12:
                            on_partial("".join(chunks))
                            last_preview = time.monotonic()
                    fr = choice.get("finish_reason")
                    if isinstance(fr, str) and fr:
                        finish_reason = fr
                # Anthropic: ``content_block_delta`` carries
                # ``delta.text``; ``message_delta`` carries ``usage``;
                # ``message_start`` carries an initial ``usage`` block.
                event_type = event.get("type")
                if event_type == "content_block_delta":
                    delta = event.get("delta") or {}
                    if isinstance(delta, Mapping):
                        text = delta.get("text")
                        if isinstance(text, str):
                            chunks.append(text)
                            current_chars += len(text)
                if event_type == "message_delta":
                    delta = event.get("delta") or {}
                    if isinstance(delta, Mapping):
                        sr = delta.get("stop_reason")
                        if isinstance(sr, str) and sr:
                            finish_reason = sr
                if request_log is not None and current_chars > 0:
                    now = time.monotonic()
                    if not first_token_logged:
                        request_log.progress(
                            phase="first_token",
                            status_code=status_code,
                            response_text="".join(chunks),
                            response_chars=current_chars,
                        )
                        first_token_logged = True
                        last_progress_at = now
                        last_progress_chars = current_chars
                    elif (
                        now - last_progress_at >= self._REQUEST_LOG_PROGRESS_SECONDS
                        or current_chars - last_progress_chars
                        >= self._REQUEST_LOG_PROGRESS_CHARS
                    ):
                        request_log.progress(
                            phase="streaming",
                            status_code=status_code,
                            response_text="".join(chunks),
                            response_chars=current_chars,
                        )
                        last_progress_at = now
                        last_progress_chars = current_chars
                if (
                    detect_stream_repetition
                    and current_chars - last_repetition_check_chars >= 128
                ):
                    accumulated = "".join(chunks)
                    last_repetition_check_chars = current_chars
                    if _runaway_repetition_unit(
                        accumulated,
                        prompt_text=prompt_text,
                    ):
                        usage = TokenUsage.from_openai_usage(
                            _estimate_stream_usage(payload, accumulated)
                        )
                        if request_log is not None:
                            request_log.fail(
                                error=(
                                    "[llm.degenerate_output] Model output entered "
                                    "a runaway repetition loop."
                                ),
                                status_code=status_code,
                                response_text=accumulated,
                                response_chars=current_chars,
                                usage=usage,
                            )
                        raise LlmDegenerateOutputError(accumulated, usage)
                if event_type in ("message_start", "message_delta"):
                    message_block = event.get("message") or {}
                    message_usage = (
                        message_block.get("usage")
                        if isinstance(message_block, Mapping)
                        else None
                    )
                    if isinstance(message_usage, Mapping):
                        usage = {**(usage or {}), **dict(message_usage)}
                    delta_usage = event.get("usage")
                    if isinstance(delta_usage, Mapping):
                        usage = {**(usage or {}), **dict(delta_usage)}
                if "usage" in event and isinstance(event["usage"], Mapping):
                    usage = {**(usage or {}), **dict(event["usage"])}

        if payload.get("tools") and not (stream_done or finish_reason):
            raise httpx.ReadError("Connection closed before the assistant response finished")
        accumulated = "".join(chunks)
        call_text = "".join(call["function"]["name"] + call["function"]["arguments"] for call in calls.values())
        usage_text = accumulated + "".join(reasoning) + call_text
        if usage_text and (
            usage is None or not _usage_has_token_counts(usage)
        ):
            usage = {
                **dict(usage or {}),
                **_estimate_stream_usage(payload, usage_text),
            }
        # Synthesize a body that satisfies all three provider parsers — the
        # streaming transport doesn't know which provider it served, but the
        # subsequent parser does, and each looks at a different field.
        body: dict[str, object] = {
            # OpenAI / Sakura / Custom
            "choices": [
                {
                    "message": {
                        "role": "assistant", "content": accumulated,
                        **({"tool_calls": [calls[i] for i in sorted(calls)]} if calls else {}),
                        **({"reasoning_content": "".join(reasoning)} if reasoning else {}),
                    },
                    **({"finish_reason": finish_reason} if finish_reason else {}),
                }
            ],
            # Anthropic
            "content": [{"type": "text", "text": accumulated}],
            **({"stop_reason": finish_reason} if finish_reason else {}),
            # Google generateContent
            "candidates": [
                {
                    "content": {"parts": [{"text": accumulated}]},
                    **({"finishReason": finish_reason} if finish_reason else {}),
                }
            ],
        }
        if thinking_detected:
            body["_thinking_detected"] = True
        if usage is not None:
            body["usage"] = dict(usage)
            # Mirror to Google's usageMetadata for parser symmetry.
            usage_meta: dict[str, object] = {}
            if "input_tokens" in usage:
                usage_meta["promptTokenCount"] = usage["input_tokens"]
            if "output_tokens" in usage:
                usage_meta["candidatesTokenCount"] = usage["output_tokens"]
            if "prompt_tokens" in usage:
                usage_meta.setdefault("promptTokenCount", usage["prompt_tokens"])
            if "completion_tokens" in usage:
                usage_meta.setdefault(
                    "candidatesTokenCount", usage["completion_tokens"]
                )
            if "cachedContentTokenCount" in usage:
                usage_meta["cachedContentTokenCount"] = usage[
                    "cachedContentTokenCount"
                ]
            if usage.get("transoria_estimated"):
                usage_meta["transoriaEstimated"] = True
            if usage_meta:
                body["usageMetadata"] = usage_meta
        return TransportResult(status_code=status_code, body=body)


# HTTP statuses that warrant rotating to the next API key.
_ROTATABLE_STATUSES: frozenset[int] = frozenset({401, 403, 429})


# OpenAI-compatible thinking flag. We state our intent explicitly so
# reasoning-default providers can honor OFF without burning reasoning
# tokens. Some strict OpenAI-compatible endpoints reject the extension
# instead of ignoring it; the send path detects that exact rejection,
# retries without the field, and remembers the capability for later calls.
def _thinking_payload(level: ThinkingLevel) -> dict[str, object] | None:
    if level is ThinkingLevel.OFF:
        return {"type": "disabled"}
    return {"type": "enabled"}


def _on_openrouter(model: ModelConfig) -> bool:
    host = (urlsplit(model.base_url).hostname or "").lower()
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


# Anthropic's ``/v1/messages`` requires a non-zero ``max_tokens``; sending
# 0 is rejected outright. Mirror the convention used by other tooling: a
# user value of 0 / negative is treated as "auto" and replaced with this
# minimum so the API accepts the request and the model has enough headroom
# for typical translation responses.
_ANTHROPIC_AUTO_MAX_TOKENS: int = 8192


def _redact_url(url: str) -> str:
    """Replace ``?key=<secret>`` (and ``&key=<secret>``) in any URL with
    ``?key=***`` so error messages, logs, and stack traces never leak
    the user's Google API key. Other providers send their key in the
    Authorization header, not the URL — this only affects Google.
    """

    import re

    return re.sub(
        r"([?&])key=[^&]*", lambda m: f"{m.group(1)}key=***", url
    )


def _body_to_request_log_text(body: Mapping[str, object]) -> str:
    raw_text = body.get("raw_text")
    if isinstance(raw_text, str):
        return raw_text
    return json.dumps(body, ensure_ascii=False, default=str)


# Provider stop/finish reasons that indicate the response was cut short
# rather than completing normally. ``content_filter`` / ``safety`` means the
# provider blocked sensitive output; ``length`` / ``max_tokens`` means the
# token budget ran out mid-generation. In both cases the response is
# incomplete and should be treated as a failure, not silently accepted.
_CONTENT_FILTER_FINISH_REASONS: frozenset[str] = frozenset(
    {
        "content_filter",
        "sensitive",
        "safety",
        "prohibited_content",
        "blocklist",
        "spii",
        "recitation",
        "image_safety",
    }
)
_LENGTH_FINISH_REASONS: frozenset[str] = frozenset(
    {"length", "max_tokens", "model_context_window_exceeded"}
)
_PROBLEM_FINISH_REASONS: frozenset[str] = (
    _CONTENT_FILTER_FINISH_REASONS | _LENGTH_FINISH_REASONS
)


def _is_problem_finish_reason(reason: str) -> bool:
    return reason.lower() in _PROBLEM_FINISH_REASONS


def _finish_reason_error_code(reason: str) -> str:
    lowered = reason.lower()
    if lowered in _CONTENT_FILTER_FINISH_REASONS:
        return "llm.content_filter"
    return "llm.length_truncated"


def _zhipu_error_code(body: Mapping[str, object]) -> str:
    error = body.get("error")
    return str(error.get("code", "")) if isinstance(error, Mapping) else ""


def _http_error_code(body: Mapping[str, object], status_code: int) -> str:
    if status_code == 429:
        return "llm.rate_limited"
    # Zhipu returns safety blocks as HTTP 400 with business code 1301.
    if _zhipu_error_code(body) == "1301":
        return "llm.content_filter"
    return "llm.http_error"


def _forced_thinking_model_rejected(
    model: ModelConfig, body: Mapping[str, object]
) -> bool:
    # These rejections rarely name a field; prompt-length and safety errors keep their own cause.
    return glm_requires_thinking(model.model_id) and _zhipu_error_code(body) not in {
        "1261",
        "1301",
    }


def _record_request_response(
    request_log: RequestLogHandle | None,
    *,
    request: ChatRequest,
    status_code: int,
    response: ChatResponse,
) -> None:
    if request.detect_stream_repetition and _runaway_repetition_unit(
        response.content,
        prompt_text=_request_prompt_text(request),
    ):
        if request_log is not None:
            request_log.fail(
                error=(
                    "[llm.degenerate_output] Model output entered a runaway "
                    "repetition loop."
                ),
                status_code=status_code,
                response_text=response.content,
                response_chars=len(response.content),
                usage=response.usage,
            )
        raise LlmDegenerateOutputError(response.content, response.usage)
    if response.finish_reason and response.finish_reason.lower() == "network_error":
        detail = f"Provider reported a network error for model {request.model.id!r}."
        if request_log is not None:
            request_log.fail(
                error=f"[llm.transport_error] {detail}",
                status_code=status_code,
                response_text=response.content,
                response_chars=len(response.content),
                usage=response.usage,
            )
        raise LlmRequestError(detail, code="llm.transport_error")
    if response.finish_reason and _is_problem_finish_reason(response.finish_reason):
        detail = (
            f"Provider returned finish_reason={response.finish_reason!r} "
            f"for model {request.model.id!r}."
        )
        if request_log is not None:
            request_log.fail(
                error=f"[{_finish_reason_error_code(response.finish_reason)}] {detail}",
                status_code=status_code,
                response_text=response.content,
                response_chars=len(response.content),
                usage=response.usage,
            )
        if response.finish_reason.lower() in _LENGTH_FINISH_REASONS:
            raise LlmTruncatedResponseError(
                response.content,
                response.usage,
                finish_reason=response.finish_reason,
                model_id=request.model.id,
            )
        raise LlmFilteredResponseError(
            response.content,
            response.usage,
            finish_reason=response.finish_reason,
            model_id=request.model.id,
        )
    if request_log is None:
        return
    if not response.content.strip() and not response.tool_calls:
        request_log.fail(
            error="Empty model response.",
            status_code=status_code,
            response_text=response.content,
            response_chars=len(response.content),
        )
        return
    request_log.complete(
        status_code=status_code,
        usage=response.usage,
        response_text=response.content,
    )


def _anthropic_max_tokens(configured: int) -> int:
    """Convert a possibly-zero ``max_output_tokens`` into a value
    Anthropic will accept. Zero or negative means the user wants the
    provider default; we substitute a safe minimum because Anthropic
    has no provider default for this field."""
    if configured > 0:
        return configured
    return _ANTHROPIC_AUTO_MAX_TOKENS


def _transport_error_detail(exc: Exception) -> str:
    message = str(exc).strip()
    if message:
        return f"{type(exc).__name__}: {message}"
    return type(exc).__name__


def _request_prompt_chars(request: ChatRequest) -> int:
    return (
        len(request.system_prompt)
        + len(request.user_prompt)
        + sum(len(message.content) for message in request.history)
    )


def _request_prompt_text(request: ChatRequest) -> str:
    return "\n".join(
        (
            request.system_prompt,
            *(message.content for message in request.history),
            request.user_prompt,
        )
    )


def _prompt_text_from_payload(payload: Mapping[str, object]) -> str:
    parts: list[str] = []

    def append_text(value: object) -> None:
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, Mapping):
            for key in ("content", "text"):
                if key in value:
                    append_text(value[key])
            if "parts" in value:
                append_text(value["parts"])
        elif isinstance(value, list):
            for item in value:
                append_text(item)

    for key in ("messages", "system", "systemInstruction", "contents"):
        if key in payload:
            append_text(payload[key])
    return "\n".join(part for part in parts if part)


def _estimate_stream_usage(
    payload: Mapping[str, object], accumulated_response: str
) -> dict[str, object]:
    prompt_tokens = estimate_tokens_from_text(_prompt_text_from_payload(payload))
    output_tokens = estimate_tokens_from_text(accumulated_response)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": output_tokens,
        "input_tokens": prompt_tokens,
        "output_tokens": output_tokens,
        "transoria_estimated": True,
    }


_REPETITION_WINDOW_CHARS = 2048
_REPETITION_MIN_SPAN_CHARS = 512
_REPETITION_MAX_UNIT_CHARS = 32


def _runaway_repetition_unit(text: str, *, prompt_text: str = "") -> str:
    if len(text) < _REPETITION_MIN_SPAN_CHARS:
        return ""
    tail = text[-_REPETITION_WINDOW_CHARS:]
    for unit_length in range(1, _REPETITION_MAX_UNIT_CHARS + 1):
        unit = tail[-unit_length:]
        if not any(char.isalnum() for char in unit):
            continue
        repetitions = 1
        cursor = len(tail) - unit_length * 2
        while cursor >= 0 and tail[cursor : cursor + unit_length] == unit:
            repetitions += 1
            cursor -= unit_length
        repeated_span = repetitions * unit_length
        if repeated_span < _REPETITION_MIN_SPAN_CHARS:
            continue
        sample_repetitions = (
            _REPETITION_MIN_SPAN_CHARS + unit_length - 1
        ) // unit_length
        if unit * sample_repetitions in prompt_text:
            continue
        return unit
    return ""


def _usage_has_token_counts(usage: Mapping[str, object]) -> bool:
    return any(
        key in usage
        for key in (
            "prompt_tokens",
            "completion_tokens",
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
            "promptTokenCount",
            "candidatesTokenCount",
            "cachedContentTokenCount",
        )
    )


def _body_mentions_stream_options(body: Mapping[str, object]) -> bool:
    text = json.dumps(body, ensure_ascii=False, default=str).lower()
    return "stream_options" in text or "include_usage" in text


_PAYLOAD_FIELD_REJECTION_TERMS: tuple[str, ...] = (
    r"not\s+support(?:ed)?",
    r"unsupported",
    r"unknown\s+(?:request\s+)?(?:parameter|field|argument|name)",
    r"unrecognized\s+(?:request\s+)?(?:parameter|field|argument|name)",
    r"unexpected\s+(?:request\s+)?(?:parameter|field|argument|name)",
    r"extra\s+inputs?\s+are\s+not\s+permitted",
    r"not\s+permitted",
    r"not\s+allowed",
    r"cannot\s+be\s+disabled",
    r"不支持",
    r"不能关闭",
    r"无法关闭",
)

_THINKING_SWITCH_FIELDS: tuple[str, ...] = (
    "thinking",
    "thinkingConfig",
    "enable_thinking",
    "reasoning",
)

_OPTIONAL_COMPATIBILITY_FIELDS: tuple[str, ...] = (
    *_THINKING_SWITCH_FIELDS,
    "chat_template_kwargs",
    "reasoning_effort",
    "cache_control",
    "temperature",
    "topP",
    "presencePenalty",
    "frequencyPenalty",
    "top_p",
    "presence_penalty",
    "frequency_penalty",
)


def _body_rejects_payload_field(
    body: Mapping[str, object], field_name: str
) -> bool:
    """Return true only when an error says a named field is unsupported.

    A generic 400 that merely mentions the field must not trigger a silent
    retry. Structured ``param``/``code`` errors and close textual rejection
    phrases cover OpenAI, Pydantic, and common compatibility gateways.
    """

    error = body.get("error")
    if isinstance(error, Mapping):
        param = str(error.get("param", "")).strip("'\" ").lower()
        code = str(error.get("code", "")).lower()
        if param and not re.match(
            rf"(?:body\.)?{re.escape(field_name.lower())}(?:\.|\[|$)", param
        ):
            return False
        if param == field_name.lower() and any(
            marker in code
            for marker in ("unknown", "unsupported", "unrecognized", "unexpected")
        ):
            return True
        # Zhipu reports a rejected value as business code 1214 and names the field.
        if str(error.get("code", "")) == "1214" and re.search(
            rf"(?<![a-z0-9_]){re.escape(field_name.lower())}(?:\.[a-z0-9_]+)*"
            r"[`'\"\\]*\s*(?:is\s+invalid|参数非法)",
            str(error.get("message", "")).lower(),
        ):
            return True

    text = json.dumps(body, ensure_ascii=False, default=str).lower()
    named_rejections = re.findall(
        r"(?:unknown|unrecognized|unexpected|unsupported)\s+(?:request\s+)?"
        r"(?:parameter|field|argument|name)(?:\s+(?:supplied|provided))?"
        r"\s*:?\s*['\"`]*([a-z0-9_]+(?:\.[a-z0-9_]+)*)",
        text,
    )
    if named_rejections:
        return any(
            name.removeprefix("body.").split(".", 1)[0] == field_name.lower()
            for name in named_rejections
        )
    field_word = (
        rf"(?<![a-z0-9_]){re.escape(field_name.lower())}(?![a-z0-9_])"
        r"(?:\.[a-z0-9_]+)*"
    )
    if re.search(field_word, text) is None:
        return False
    rejection = "|".join(_PAYLOAD_FIELD_REJECTION_TERMS)
    nearby = r"[^.;\n]{0,120}"
    for pattern in (
        f"{field_word}{nearby}(?:{rejection})",
        f"(?:{rejection}){nearby}{field_word}",
    ):
        for match in re.finditer(pattern, text):
            # Mentioning an enabled option next to a rejected, different
            # option must not discard both (or remove the wrong one first).
            if not any(
                other.lower() != field_name.lower()
                and re.search(rf"(?<![a-z0-9_]){re.escape(other.lower())}(?![a-z0-9_])", match.group())
                for other in _OPTIONAL_COMPATIBILITY_FIELDS
            ):
                return True
    return False


def _body_rejects_streaming(body: Mapping[str, object]) -> bool:
    text = json.dumps(body, ensure_ascii=False, default=str).lower()
    has_stream = re.search(r"(?<![a-z0-9_])stream(?:ing)?(?![a-z0-9_])", text)
    if has_stream is None:
        return False
    rejection = "|".join(
        (
            *_PAYLOAD_FIELD_REJECTION_TERMS,
            r"invalid\s+(?:request\s+)?(?:parameter|field|argument)",
        )
    )
    stream_word = r"(?<![a-z0-9_])stream(?:ing)?(?![a-z0-9_])"
    nearby = r"[^.;\n]{0,120}"
    return bool(
        re.search(f"{stream_word}{nearby}(?:{rejection})", text)
        or re.search(f"(?:{rejection}){nearby}{stream_word}", text)
    )


def _should_retry_without_stream_options(
    payload: Mapping[str, object], result: TransportResult
) -> bool:
    if "stream_options" not in payload:
        return False
    if result.status_code not in {400, 422}:
        return False
    return any(
        _body_rejects_payload_field(result.body, name)
        for name in ("stream_options", "include_usage")
    )


def _should_retry_without_streaming(
    payload: Mapping[str, object], result: TransportResult
) -> bool:
    if "stream" not in payload:
        return False
    if result.status_code not in {400, 422}:
        return False
    if _body_mentions_stream_options(result.body):
        return False
    return _body_rejects_streaming(result.body)


def _payload_contains_field(
    payload: Mapping[str, object], field_name: str
) -> bool:
    if field_name in payload:
        return True
    generation_config = payload.get("generationConfig")
    if isinstance(generation_config, Mapping) and field_name in generation_config:
        return True
    if field_name == "cache_control":
        system = payload.get("system")
        if isinstance(system, list):
            return any(
                isinstance(block, Mapping) and field_name in block
                for block in system
            )
    return False


def _drop_payload_field(payload: dict[str, object], field_name: str) -> None:
    payload.pop(field_name, None)
    generation_config = payload.get("generationConfig")
    if isinstance(generation_config, dict):
        generation_config.pop(field_name, None)
        if not generation_config:
            payload.pop("generationConfig", None)
    if field_name == "cache_control":
        system = payload.get("system")
        if isinstance(system, list):
            for block in system:
                if isinstance(block, dict):
                    block.pop(field_name, None)


def _payload_rejection_fallback(
    payload: Mapping[str, object], result: TransportResult
) -> tuple[str, str, tuple[str, ...]] | None:
    if result.status_code not in {400, 422}:
        return None
    if _should_retry_without_stream_options(payload, result):
        return (
            "stream_options",
            "without streaming usage request",
            ("stream_options",),
        )
    for field_name in _OPTIONAL_COMPATIBILITY_FIELDS:
        if not _payload_contains_field(payload, field_name):
            continue
        if not _body_rejects_payload_field(result.body, field_name):
            continue
        return (
            field_name,
            f"without the unsupported {field_name} parameter",
            (field_name,),
        )
    if _should_retry_without_streaming(payload, result):
        return (
            "streaming",
            "without stream",
            ("stream_options", "stream"),
        )
    return None


def _payload_field_value(payload: Mapping[str, object], field_name: str) -> object:
    if field_name in payload:
        return payload[field_name]
    generation_config = payload.get("generationConfig")
    if isinstance(generation_config, Mapping) and field_name in generation_config:
        return generation_config[field_name]
    if field_name == "cache_control":
        system = payload.get("system")
        if isinstance(system, list):
            return [block[field_name] for block in system if isinstance(block, Mapping) and field_name in block]
    return None


def _response_has_thinking(body: Mapping[str, object]) -> bool:
    if body.get("_thinking_detected") is True:
        return True
    for choice in body.get("choices") or []:
        if not isinstance(choice, Mapping):
            continue
        for name in ("message", "delta"):
            message = choice.get(name)
            if isinstance(message, Mapping) and any(
                message.get(field) for field in ("reasoning_content", "reasoning")
            ):
                return True
    blocks = body.get("content") or []
    block = body.get("content_block")
    if isinstance(block, Mapping):
        blocks = [*blocks, block] if isinstance(blocks, list) else [block]
    if isinstance(blocks, list) and any(
        isinstance(block, Mapping)
        and block.get("type") in {"thinking", "redacted_thinking"}
        for block in blocks
    ):
        return True
    delta = body.get("delta")
    if isinstance(delta, Mapping) and delta.get("type") == "thinking_delta":
        return True
    for candidate in body.get("candidates") or []:
        if not isinstance(candidate, Mapping):
            continue
        content = candidate.get("content")
        if isinstance(content, Mapping) and any(
            isinstance(part, Mapping) and part.get("thought") is True
            for part in content.get("parts") or []
        ):
            return True
    usage = body.get("usage")
    if isinstance(usage, Mapping):
        details = usage.get("completion_tokens_details")
        if isinstance(details, Mapping):
            count = details.get("reasoning_tokens")
            if isinstance(count, (int, float)) and count > 0:
                return True
    usage = body.get("usageMetadata")
    if isinstance(usage, Mapping):
        count = usage.get("thoughtsTokenCount")
        if isinstance(count, (int, float)) and count > 0:
            return True
    return False


def _payload_capability_key(
    model: ModelConfig, field_name: str, payload: Mapping[str, object]
) -> tuple[str, ...]:
    return (
        model.provider_format.value,
        model.base_url.rstrip("/").lower(),
        model.model_id,
        field_name.lower(),
        json.dumps(_payload_field_value(payload, field_name), sort_keys=True),
    )


@dataclass(frozen=True)
class LlmClient:
    transport: ChatTransport
    _unsupported_payload_fields: set[tuple[str, ...]] = field(
        default_factory=set,
        init=False,
        repr=False,
        compare=False,
    )

    async def aclose(self) -> None:
        close = getattr(self.transport, "aclose", None)
        if close is not None:
            await close()

    def _drop_cached_unsupported_fields(
        self, model: ModelConfig, payload: dict[str, object]
    ) -> None:
        cached = self._unsupported_payload_fields
        for field_name in (
            *_OPTIONAL_COMPATIBILITY_FIELDS,
            "stream_options",
            "stream",
        ):
            if not model.thinking_enabled and field_name in _THINKING_SWITCH_FIELDS:
                continue
            if _payload_capability_key(model, field_name, payload) in cached:
                _drop_payload_field(payload, field_name)

    async def _execute_transport(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, object],
        timeout: float,
        request_log: RequestLogHandle | None,
        detect_stream_repetition: bool = False,
        *,
        model: ModelConfig,
        on_partial: Callable[[str], None] | None = None,
        on_reasoning_partial: Callable[[str], None] | None = None,
    ) -> TransportResult:
        check_request_stop()
        handles_rpm = getattr(self.transport, "handles_rpm", False)
        if not handles_rpm:
            await shared_rpm_limiter(model.id).acquire(model.rpm_limit)
        check_request_stop()
        observed = getattr(self.transport, "execute_observed", None)
        if callable(observed):
            extra = {"on_partial": on_partial} if on_partial and isinstance(self.transport, HttpxChatTransport) else {}
            if on_reasoning_partial and model.thinking_enabled and isinstance(self.transport, HttpxChatTransport):
                extra["on_reasoning_partial"] = on_reasoning_partial
            operation = observed(url, headers, payload, timeout, request_log, detect_stream_repetition, **extra)
        else:
            operation = self.transport.execute(url, headers, payload, timeout)
        result = await operation if handles_rpm else await asyncio.wait_for(operation, timeout=timeout)
        # Observe each physical attempt, including key rotation and compatibility retries.
        if result.status_code >= 400 and (guard := request_guard.get()) is not None:
            guard.on_http_error(result.status_code)
        return result

    async def chat(self, request: ChatRequest) -> ChatResponse:
        if request.tools and request.stream and (
            request.on_partial is None or request.model.provider_format not in {ProviderFormat.OPENAI, ProviderFormat.CUSTOM}
        ):
            # Other providers need their complete native message for tool replay.
            request = replace(request, stream=False)
        provider = request.model.provider_format
        if provider in (
            ProviderFormat.OPENAI,
            ProviderFormat.SAKURA,
            ProviderFormat.CUSTOM,
        ):
            return await self._chat_openai(request)
        if provider is ProviderFormat.ANTHROPIC:
            return await self._chat_anthropic(request)
        if provider is ProviderFormat.GOOGLE:
            return await self._chat_google(request)
        raise LlmRequestError(
            f"Unsupported provider format: {provider.value}",
            code="llm.unsupported_provider",
        )

    async def _chat_openai(self, request: ChatRequest) -> ChatResponse:
        if not request.model.api_keys:
            raise NoApiKeyError(
                f"No API keys configured for model {request.model.id!r}"
            )

        messages: list[dict[str, object]] = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        messages.extend(openai_messages(request.history))
        if request.user_prompt or not request.history:
            messages.append({"role": "user", "content": request.user_prompt})

        payload: dict[str, object] = {
            "model": request.model.model_id,
            "messages": messages,
        }
        if request.tools:
            payload["tools"] = openai_tools(request.tools)
        # Per-call temperature override (request scope) wins; otherwise the
        # model-level override applies; otherwise we omit the key entirely.
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        elif request.model.temperature is not None:
            payload["temperature"] = request.model.temperature
        if request.model.top_p is not None:
            payload["top_p"] = request.model.top_p
        if request.model.presence_penalty is not None:
            payload["presence_penalty"] = request.model.presence_penalty
        if request.model.frequency_penalty is not None:
            payload["frequency_penalty"] = request.model.frequency_penalty
        if request.max_output_tokens:
            payload["max_tokens"] = request.max_output_tokens
        if request.stream:
            payload["stream"] = True
            if request.model.provider_format in (
                ProviderFormat.OPENAI,
                ProviderFormat.CUSTOM,
            ):
                payload["stream_options"] = {"include_usage": True}
        glm_fields = glm_thinking_fields(request.model)
        if glm_fields is not None:
            payload.update(glm_fields)
        elif _on_openrouter(request.model):
            # OpenRouter ignores ``thinking``; ``reasoning`` is its switch for every hosted model.
            payload["reasoning"] = (
                {"effort": request.model.thinking_level.value}
                if request.model.thinking_enabled
                else {"enabled": False}
            )
        else:
            thinking = _thinking_payload(request.model.thinking_level)
            if thinking is not None:
                payload["thinking"] = thinking
            if request.model.thinking_enabled:
                payload["reasoning_effort"] = request.model.thinking_level.value

        url = request.model.base_url.rstrip("/") + "/chat/completions"
        custom = request.model.custom_headers_dict()
        return await self._send_with_compatibility(
            request,
            url,
            payload,
            header_factory=lambda key: {
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                **custom,
            },
            parser=_parse_openai_response,
        )

    async def _chat_anthropic(self, request: ChatRequest) -> ChatResponse:
        if not request.model.api_keys:
            raise NoApiKeyError(
                f"No API keys configured for model {request.model.id!r}"
            )

        messages = anthropic_messages(request.history)
        if request.user_prompt or not request.history:
            messages.append({"role": "user", "content": request.user_prompt})
        if request.tools:
            anthropic_cache_last_message(messages)

        payload: dict[str, object] = {
            "model": request.model.model_id,
            "messages": messages,
            "max_tokens": request.max_output_tokens
            or _anthropic_max_tokens(request.model.max_output_tokens),
        }
        if request.tools:
            payload["tools"] = anthropic_tools(request.tools)
        if request.stream:
            payload["stream"] = True
        if request.system_prompt:
            # Anthropic silently ignores cache_control below its minimum
            # cacheable token threshold; applying it to stable system text is harmless.
            payload["system"] = [
                {
                    "type": "text",
                    "text": request.system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        elif request.model.temperature is not None:
            payload["temperature"] = request.model.temperature
        if request.model.top_p is not None:
            payload["top_p"] = request.model.top_p
        glm_fields = glm_anthropic_fields(request.model, int(payload["max_tokens"]))
        if glm_fields is not None:
            payload.update(glm_fields)
        elif request.model.thinking_enabled:
            payload["thinking"] = {
                "type": "enabled",
                "budget_tokens": request.model.effective_thinking_budget(),
            }
        else:
            payload["thinking"] = {"type": "disabled"}

        url = request.model.base_url.rstrip("/") + "/v1/messages"
        custom = request.model.custom_headers_dict()
        return await self._send_with_compatibility(
            request,
            url,
            payload,
            header_factory=lambda key: {
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
                **custom,
            },
            parser=_parse_anthropic_response,
        )

    async def _chat_google(self, request: ChatRequest) -> ChatResponse:
        if not request.model.api_keys:
            raise NoApiKeyError(
                f"No API keys configured for model {request.model.id!r}"
            )

        contents = google_contents(request.history)
        if request.user_prompt or not request.history:
            contents.append({"role": "user", "parts": [{"text": request.user_prompt}]})

        payload: dict[str, object] = {"contents": contents}
        if request.tools:
            payload["tools"] = google_tools(request.tools)
        if request.system_prompt:
            payload["systemInstruction"] = {
                "role": "system",
                "parts": [{"text": request.system_prompt}],
            }
        generation_config: dict[str, object] = {}
        if request.temperature is not None:
            generation_config["temperature"] = request.temperature
        elif request.model.temperature is not None:
            generation_config["temperature"] = request.model.temperature
        for config_name, field_name in (
            ("top_p", "topP"),
            ("presence_penalty", "presencePenalty"),
            ("frequency_penalty", "frequencyPenalty"),
        ):
            value = getattr(request.model, config_name)
            if value is not None:
                generation_config[field_name] = value
        budget = request.model.effective_thinking_budget()
        # Thought summaries are shown to the user on the agent page.
        show_thoughts = bool(request.tools) and budget != 0
        generation_config["thinkingConfig"] = {
            "thinkingBudget": budget,
            **({"includeThoughts": True} if show_thoughts else {}),
        }
        if request.max_output_tokens:
            generation_config["maxOutputTokens"] = request.max_output_tokens
        if generation_config:
            payload["generationConfig"] = generation_config

        # Google uses URL-bound API keys: ?key=<key>
        url_template = (
            request.model.base_url.rstrip("/")
            + f"/v1beta/models/{request.model.model_id}:generateContent?key={{key}}"
        )
        return await self._send_with_compatibility(
            request,
            url_template,
            payload,
            header_factory=lambda _key: {"Content-Type": "application/json"},
            parser=_parse_google_response,
            url_takes_key=True,
        )

    async def _send_with_compatibility(
        self, request: ChatRequest, url: str, payload: dict[str, object], **kwargs
    ) -> ChatResponse:
        requested = {
            name: _payload_field_value(payload, name)
            for name in (*_OPTIONAL_COMPATIBILITY_FIELDS, "stream_options", "stream")
            if _payload_contains_field(payload, name)
        }
        self._drop_cached_unsupported_fields(request.model, payload)
        response = await self._send_with_rotation(request, url, payload, **kwargs)
        return replace(response, unsupported_parameters=tuple(
            f"{name}={json.dumps(value, sort_keys=True)}"
            for name, value in requested.items()
            if not _payload_contains_field(payload, name)
        ))

    async def _retry_after_payload_rejection(
        self,
        *,
        request: ChatRequest,
        url: str,
        headers: Mapping[str, str],
        payload: dict[str, object],
        rejected_result: TransportResult,
        send_start: float,
        request_log: RequestLogHandle | None,
        provider_attempt: int,
        rejected_feature: str,
        retry_action: str,
        drop_fields: tuple[str, ...],
    ) -> tuple[TransportResult, float, RequestLogHandle | None]:
        latency = time.monotonic() - send_start
        if request_log is not None:
            request_log.fail(
                error=(
                    "HTTP "
                    f"{rejected_result.status_code}: provider rejected "
                    f"{rejected_feature}; retrying {retry_action}"
                ),
                status_code=rejected_result.status_code,
                response_text=_body_to_request_log_text(rejected_result.body),
            )
        log_recv(
            request.log_label,
            request.model.id,
            latency_seconds=latency,
            status_code=rejected_result.status_code,
            body=rejected_result.body,
            input_tokens=0,
            output_tokens=0,
        )
        # Rejected payload features are endpoint-level, so later key attempts skip them.
        for field_name in drop_fields:
            _drop_payload_field(payload, field_name)
        log_send(request.log_label, request.model.id, payload)
        fallback_start = time.monotonic()
        fallback_log = begin_llm_request(
            label=request.log_label,
            model=request.model,
            provider_attempt=provider_attempt,
            prompt_chars=_request_prompt_chars(request),
        )
        try:
            result = await self._execute_transport(
                url,
                headers,
                payload,
                request.model.timeout_seconds,
                fallback_log,
                request.detect_stream_repetition,
                model=request.model,
                on_partial=request.on_partial,
                on_reasoning_partial=request.on_reasoning_partial,
            )
        except LlmDegenerateOutputError:
            raise
        except asyncio.CancelledError:
            if fallback_log is not None:
                fallback_log.cancel()
            raise
        except Exception as exc:
            latency = time.monotonic() - fallback_start
            log_error(
                request.log_label,
                request.model.id,
                latency_seconds=latency,
                error=exc,
            )
            if fallback_log is not None:
                fallback_log.fail(error=_transport_error_detail(exc))
            raise
        return result, fallback_start, fallback_log

    async def _apply_payload_compatibility_fallbacks(
        self,
        *,
        request: ChatRequest,
        url: str,
        headers: Mapping[str, str],
        payload: dict[str, object],
        result: TransportResult,
        send_start: float,
        request_log: RequestLogHandle | None,
        provider_attempt: int,
    ) -> tuple[TransportResult, float, RequestLogHandle | None]:
        """Retry a request after explicit unsupported-field responses.

        Each fallback removes at least one field, so the loop is finite while
        still handling gateways that reject extensions one at a time.
        """

        rejected_keys: set[tuple[str, ...]] = set()
        while True:
            if not request.model.thinking_enabled:
                rejected_off = result.status_code in {400, 422} and (
                    _forced_thinking_model_rejected(request.model, result.body)
                    or any(
                        _payload_contains_field(payload, name)
                        and _body_rejects_payload_field(result.body, name)
                        for name in _THINKING_SWITCH_FIELDS
                    )
                )
                ignored_off = result.status_code < 400 and _response_has_thinking(result.body)
                if rejected_off or ignored_off:
                    if rejected_off:
                        detail = (
                            f"Model '{request.model.model_id}' on this API does not support "
                            "disabling thinking with the explicit Off setting. Enable thinking "
                            "or choose a model/API that supports disabling it."
                        )
                        code = "llm.thinking_off_unsupported"
                    else:
                        detail = (
                            f"Model '{request.model.model_id}' on this API still returned "
                            "reasoning despite the explicit Off setting. Thinking was not "
                            "disabled; check the model/API's thinking controls."
                        )
                        code = "llm.thinking_off_ignored"
                    error = LlmRequestError(
                        f"HTTP {result.status_code}: {detail} No default-thinking retry was sent.",
                        code=code,
                    )
                    if request_log is not None:
                        request_log.fail(
                            error=str(error), status_code=result.status_code,
                            response_text=_body_to_request_log_text(result.body),
                        )
                    raise error
            fallback = _payload_rejection_fallback(payload, result)
            if fallback is None:
                if result.status_code < 400:
                    self._unsupported_payload_fields.update(rejected_keys)
                return result, send_start, request_log
            rejected_feature, retry_action, drop_fields = fallback
            for field_name in drop_fields:
                rejected_keys.add(
                    _payload_capability_key(request.model, field_name, payload)
                )
            result, send_start, request_log = (
                await self._retry_after_payload_rejection(
                    request=request,
                    url=url,
                    headers=headers,
                    payload=payload,
                    rejected_result=result,
                    send_start=send_start,
                    request_log=request_log,
                    provider_attempt=provider_attempt,
                    rejected_feature=rejected_feature,
                    retry_action=retry_action,
                    drop_fields=drop_fields,
                )
            )

    async def _send_with_rotation(
        self,
        request: ChatRequest,
        url_or_template: str,
        payload: dict[str, object],
        *,
        header_factory,
        parser,
        url_takes_key: bool = False,
    ) -> ChatResponse:
        if request.key_pool is not None:
            return await self._send_with_pool(
                request,
                url_or_template,
                payload,
                header_factory=header_factory,
                parser=parser,
                url_takes_key=url_takes_key,
            )

        keys = list(request.model.api_keys)
        attempts = len(keys) if request.model.rotate_keys else 1
        last_error: Exception | None = None

        for attempt in range(attempts):
            key = keys[attempt % len(keys)]
            url = url_or_template.format(key=key) if url_takes_key else url_or_template
            headers = header_factory(key)
            log_send(request.log_label, request.model.id, payload)
            send_start = time.monotonic()
            request_log = begin_llm_request(
                label=request.log_label,
                model=request.model,
                provider_attempt=attempt + 1,
                prompt_chars=_request_prompt_chars(request),
            )
            try:
                result = await self._execute_transport(
                    url,
                    headers,
                    payload,
                    request.model.timeout_seconds,
                    request_log,
                    request.detect_stream_repetition,
                    model=request.model,
                    on_partial=request.on_partial,
                    on_reasoning_partial=request.on_reasoning_partial,
                )
            except LlmDegenerateOutputError:
                raise
            except asyncio.CancelledError:
                if request_log is not None:
                    request_log.cancel()
                raise
            except Exception as exc:
                latency = time.monotonic() - send_start
                log_error(
                    request.log_label,
                    request.model.id,
                    latency_seconds=latency,
                    error=exc,
                )
                if request_log is not None:
                    request_log.fail(error=_transport_error_detail(exc))
                last_error = exc
                if attempt + 1 < attempts:
                    continue
                detail = _transport_error_detail(exc)
                raise LlmRequestError(
                    f"Transport failed for model {request.model.id!r}: {detail}",
                    code="llm.transport_error",
                ) from exc

            try:
                result, send_start, request_log = (
                    await self._apply_payload_compatibility_fallbacks(
                        request=request,
                        url=url,
                        headers=headers,
                        payload=payload,
                        result=result,
                        send_start=send_start,
                        request_log=request_log,
                        provider_attempt=attempt + 1,
                    )
                )
            except LlmRequestError:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_error = exc
                if attempt + 1 < attempts:
                    continue
                detail = _transport_error_detail(exc)
                raise LlmRequestError(
                    f"Transport failed for model {request.model.id!r}: {detail}",
                    code="llm.transport_error",
                ) from exc

            latency = time.monotonic() - send_start
            try:
                response = parser(result.body) if result.status_code < 400 else None
            except Exception as exc:
                if request_log is not None:
                    request_log.fail(
                        error=_transport_error_detail(exc),
                        status_code=result.status_code,
                        response_text=_body_to_request_log_text(result.body),
                    )
                raise
            log_recv(
                request.log_label,
                request.model.id,
                latency_seconds=latency,
                status_code=result.status_code,
                body=result.body,
                input_tokens=response.usage.input_tokens if response else 0,
                output_tokens=response.usage.output_tokens if response else 0,
            )

            if (
                result.status_code in _ROTATABLE_STATUSES
                and request.model.rotate_keys
                and attempt + 1 < attempts
            ):
                if request_log is not None:
                    request_log.fail(
                        error=f"HTTP {result.status_code}: {result.body!r}",
                        status_code=result.status_code,
                        response_text=_body_to_request_log_text(result.body),
                    )
                last_error = LlmRequestError(
                    f"HTTP {result.status_code}: {result.body!r}",
                    code=_http_error_code(result.body, result.status_code),
                )
                continue

            if result.status_code >= 400:
                if request_log is not None:
                    request_log.fail(
                        error=f"HTTP {result.status_code}: {result.body!r}",
                        status_code=result.status_code,
                        response_text=_body_to_request_log_text(result.body),
                    )
                raise LlmRequestError(
                    f"HTTP {result.status_code} from {_redact_url(url)}: {result.body!r}",
                    code=_http_error_code(result.body, result.status_code),
                )

            _record_request_response(
                request_log,
                request=request,
                status_code=result.status_code,
                response=response,  # type: ignore[arg-type]
            )
            return response  # type: ignore[return-value]

        raise LlmRequestError(
            f"All API keys failed for model {request.model.id!r}: {last_error}",
            # Every key being rate limited is still a rate limit, not a credentials problem.
            code=(
                "llm.rate_limited"
                if getattr(last_error, "code", "") == "llm.rate_limited"
                else "llm.all_keys_failed"
            ),
        )

    async def _send_with_pool(
        self,
        request: ChatRequest,
        url_or_template: str,
        payload: dict[str, object],
        *,
        header_factory,
        parser,
        url_takes_key: bool,
    ) -> ChatResponse:
        """Round-robin path. The pool picks the next key per call;
        HTTP 401/403 evicts the key permanently for this task; HTTP 429
        is treated as transient (retry without eviction); transport
        failures don't evict (could be network blip)."""

        assert request.key_pool is not None
        pool = request.key_pool
        last_error: Exception | None = None
        provider_attempt = 0

        while True:
            provider_attempt += 1
            try:
                key = await pool.acquire()
            except AllKeysFailedError as exc:
                detail = f": {last_error}" if last_error is not None else ""
                raise LlmRequestError(
                    f"All API keys failed for model {request.model.id!r}{detail}",
                    code="llm.all_keys_failed",
                ) from exc

            url = url_or_template.format(key=key) if url_takes_key else url_or_template
            headers = header_factory(key)

            log_send(request.log_label, request.model.id, payload)
            send_start = time.monotonic()
            request_log = begin_llm_request(
                label=request.log_label,
                model=request.model,
                provider_attempt=provider_attempt,
                prompt_chars=_request_prompt_chars(request),
            )
            try:
                result = await self._execute_transport(
                    url,
                    headers,
                    payload,
                    request.model.timeout_seconds,
                    request_log,
                    request.detect_stream_repetition,
                    model=request.model,
                    on_partial=request.on_partial,
                    on_reasoning_partial=request.on_reasoning_partial,
                )
            except LlmDegenerateOutputError:
                raise
            except asyncio.CancelledError:
                if request_log is not None:
                    request_log.cancel()
                raise
            except Exception as exc:
                latency = time.monotonic() - send_start
                log_error(
                    request.log_label,
                    request.model.id,
                    latency_seconds=latency,
                    error=exc,
                )
                if request_log is not None:
                    request_log.fail(error=_transport_error_detail(exc))
                # Transport / network error — don't evict; surface to
                # the runner so retry_async can decide whether to retry.
                detail = _transport_error_detail(exc)
                raise LlmRequestError(
                    f"Transport failed for model {request.model.id!r}: {detail}",
                    code="llm.transport_error",
                ) from exc

            try:
                result, send_start, request_log = (
                    await self._apply_payload_compatibility_fallbacks(
                        request=request,
                        url=url,
                        headers=headers,
                        payload=payload,
                        result=result,
                        send_start=send_start,
                        request_log=request_log,
                        provider_attempt=provider_attempt,
                    )
                )
            except LlmRequestError:
                raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                detail = _transport_error_detail(exc)
                raise LlmRequestError(
                    f"Transport failed for model {request.model.id!r}: {detail}",
                    code="llm.transport_error",
                ) from exc

            latency = time.monotonic() - send_start
            try:
                response = parser(result.body) if result.status_code < 400 else None
            except Exception as exc:
                if request_log is not None:
                    request_log.fail(
                        error=_transport_error_detail(exc),
                        status_code=result.status_code,
                        response_text=_body_to_request_log_text(result.body),
                    )
                raise
            log_recv(
                request.log_label,
                request.model.id,
                latency_seconds=latency,
                status_code=result.status_code,
                body=result.body,
                input_tokens=response.usage.input_tokens if response else 0,
                output_tokens=response.usage.output_tokens if response else 0,
            )

            if result.status_code in {401, 403}:
                if request_log is not None:
                    request_log.fail(
                        error=f"HTTP {result.status_code} (auth failure): {result.body!r}",
                        status_code=result.status_code,
                        response_text=_body_to_request_log_text(result.body),
                    )
                pool.mark_dead(key)
                last_error = LlmRequestError(
                    f"HTTP {result.status_code} (auth failure) from {_redact_url(url)}: {result.body!r}"
                )
                continue

            if result.status_code == 429:
                # Per-key rate limit — try the next key without evicting.
                if request_log is not None:
                    request_log.fail(
                        error=f"HTTP 429 (rate limited): {result.body!r}",
                        status_code=result.status_code,
                        response_text=_body_to_request_log_text(result.body),
                    )
                last_error = LlmRequestError(
                    f"HTTP 429 (rate limited) from {_redact_url(url)}: {result.body!r}"
                )
                continue

            if result.status_code >= 400:
                if request_log is not None:
                    request_log.fail(
                        error=f"HTTP {result.status_code}: {result.body!r}",
                        status_code=result.status_code,
                        response_text=_body_to_request_log_text(result.body),
                    )
                raise LlmRequestError(
                    f"HTTP {result.status_code} from {_redact_url(url)}: {result.body!r}",
                    code=_http_error_code(result.body, result.status_code),
                )

            _record_request_response(
                request_log,
                request=request,
                status_code=result.status_code,
                response=response,  # type: ignore[arg-type]
            )
            return response  # type: ignore[return-value]


def _parse_openai_response(body: Mapping[str, object]) -> ChatResponse:
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LlmRequestError(
        f"No choices in response: {body!r}",
        code="llm.malformed_response",
    )
    first = choices[0]
    if not isinstance(first, Mapping):
        raise LlmRequestError(
        f"Malformed choice: {first!r}",
        code="llm.malformed_response",
    )
    message = first.get("message")
    if not isinstance(message, Mapping):
        raise LlmRequestError(
        f"Malformed message: {first!r}",
        code="llm.malformed_response",
    )
    content = message.get("content")
    usage_block = body.get("usage")
    usage = (
        TokenUsage.from_openai_usage(usage_block)
        if isinstance(usage_block, Mapping)
        else TokenUsage()
    )
    finish_reason = first.get("finish_reason")
    tool_calls = openai_tool_calls(message)
    reasoning = message.get("reasoning_content") or message.get("reasoning")
    return ChatResponse(
        content="" if content is None else str(content),
        usage=usage,
        raw=body,
        finish_reason=str(finish_reason) if finish_reason else None,
        tool_calls=tool_calls,
        native_message=dict(message) if tool_calls else None,
        reasoning=reasoning if isinstance(reasoning, str) else "",
    )


def _parse_anthropic_response(body: Mapping[str, object]) -> ChatResponse:
    """Anthropic ``/v1/messages`` returns ``content`` as a list of blocks.

    Each block has a ``type`` (``text`` for normal output) and a ``text``
    field. We concatenate all text blocks. Anthropic reports cache
    reads/creation outside ``usage.input_tokens``; normalize to total prompt
    tokens so usage has the same semantics as OpenAI-compatible providers.
    """

    blocks = body.get("content")
    if not isinstance(blocks, list):
        raise LlmRequestError(
        f"Anthropic response missing content: {body!r}",
        code="llm.malformed_response",
    )
    text_parts: list[str] = []
    thinking_parts: list[str] = []
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        if block.get("type") == "text":
            text_parts.append(str(block.get("text", "")))
        elif block.get("type") == "thinking":
            thinking_parts.append(str(block.get("thinking", "")))
    usage_block = body.get("usage")
    usage = TokenUsage()
    if isinstance(usage_block, Mapping):
        uncached_input = int(usage_block.get("input_tokens") or 0)
        cache_read = int(usage_block.get("cache_read_input_tokens") or 0)
        cache_creation = int(
            usage_block.get("cache_creation_input_tokens") or 0
        )
        usage = TokenUsage(
            input_tokens=uncached_input + cache_read + cache_creation,
            output_tokens=int(usage_block.get("output_tokens") or 0),
            cached_input_tokens=cache_read,
            estimated=bool(
                usage_block.get("usage_estimated")
                or usage_block.get("transoria_estimated")
                or usage_block.get("estimated")
            ),
        )
    stop_reason = body.get("stop_reason")
    tool_calls = anthropic_tool_calls(blocks)
    return ChatResponse(
        content="".join(text_parts),
        usage=usage,
        raw=body,
        finish_reason=str(stop_reason) if stop_reason else None,
        tool_calls=tool_calls,
        native_message=list(blocks) if tool_calls else None,
        reasoning="\n\n".join(part for part in thinking_parts if part),
    )


def _parse_google_response(body: Mapping[str, object]) -> ChatResponse:
    """Google ``generateContent`` returns ``candidates[0].content.parts[*].text``.

    Token usage is in ``usageMetadata.{promptTokenCount, candidatesTokenCount}``.
    """

    candidates = body.get("candidates")
    feedback = body.get("promptFeedback")
    block_reason = feedback.get("blockReason") if isinstance(feedback, Mapping) else None
    if (not isinstance(candidates, list) or not candidates) and block_reason:
        raise LlmRequestError(
            f"Google blocked the prompt (blockReason={block_reason}).",
            code="llm.content_filter",
        )
    if not isinstance(candidates, list) or not candidates:
        raise LlmRequestError(
        f"Google response missing candidates: {body!r}",
        code="llm.malformed_response",
    )
    first = candidates[0]
    if not isinstance(first, Mapping):
        raise LlmRequestError(
        f"Malformed candidate: {first!r}",
        code="llm.malformed_response",
    )
    content = first.get("content")
    if not isinstance(content, Mapping):
        raise LlmRequestError(
        f"Malformed candidate content: {first!r}",
        code="llm.malformed_response",
    )
    parts = content.get("parts")
    text_parts: list[str] = []
    thought_parts: list[str] = []
    if isinstance(parts, list):
        for part in parts:
            if isinstance(part, Mapping):
                if part.get("thought"):
                    thought_parts.append(str(part.get("text", "")))
                    continue
                text_parts.append(str(part.get("text", "")))
    usage_meta = body.get("usageMetadata")
    usage = TokenUsage()
    if isinstance(usage_meta, Mapping):
        usage = TokenUsage(
            input_tokens=int(usage_meta.get("promptTokenCount", 0) or 0),
            # Gemini bills thinking as output but reports it outside candidatesTokenCount.
            output_tokens=int(usage_meta.get("candidatesTokenCount", 0) or 0)
            + int(usage_meta.get("thoughtsTokenCount", 0) or 0),
            cached_input_tokens=int(
                usage_meta.get("cachedContentTokenCount", 0) or 0
            ),
            estimated=bool(
                usage_meta.get("usageEstimated")
                or usage_meta.get("transoriaEstimated")
            ),
        )
    finish_reason = first.get("finishReason")
    tool_calls = google_tool_calls(parts) if isinstance(parts, list) else ()
    return ChatResponse(
        content="".join(text_parts),
        usage=usage,
        raw=body,
        finish_reason=str(finish_reason) if finish_reason else None,
        tool_calls=tool_calls,
        native_message=list(parts) if tool_calls else None,
        reasoning="\n\n".join(part for part in thought_parts if part),
    )


__all__ = [
    "ChatMessage",
    "ChatRequest",
    "ChatResponse",
    "ChatTransport",
    "HttpxChatTransport",
    "LlmClient",
    "LlmFilteredResponseError",
    "LlmRequestError",
    "LlmTruncatedResponseError",
    "NoApiKeyError",
    "TransportResult",
]
