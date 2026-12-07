"""One conversation turn of the proofreading agent: ask the model, run its tools, repeat."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from transoria.domain import language_prompt_label
from transoria.llm.client import ChatRequest, LlmClient, LlmRequestError
from transoria.llm.config import ModelConfig
from transoria.llm.tools import ChatMessage, ToolCall
from transoria.workflows.translation.agent_tools import (
    TOOL_SPECS,
    BookIndex,
    ToolOutcome,
    batch_positions,
    describe_arguments,
    run_tool,
)
from transoria.workflows.translation.review import ReviewRejection, ReviewSuggestion
from transoria.workflows.translation.review_batch import ReviewBatchOutcome

MAX_STEPS_PER_TURN = 40
REVIEW_GROUP = 20
TOOL_RESULT_BUDGET = 120_000
KEEP_RECENT_RESULTS = 6
MAX_SHOWN_REJECTIONS = 50
OMITTED_RESULT = "[earlier result omitted to save space; call the tool again if you need it]"

_SYSTEM_PROMPT = """\
你是小说译文的校对助手。这本书从{source}译为{target}，共 {segments} 段。全文不在对话中，只能通过工具查看。

做法：
- 先弄清用户要查什么，再用 search、term_usage、list_flags 缩小范围，用 read 对照原文、译文和上下文，确认有错再改。
- 只改确实有错的地方；依据不足、无法确定时不要改；不要为润色而改。
- 要检查大段或全书时：先用 glossary_check 查术语是否一致，再用 batch_review 让审校模型分段检查（每次最多 1000 段），根据它返回的问题汇总决定下一步。
- 用 propose_edits 提交修改：给出改好的整段译文，只动出错的部分，其余字句和标点保持原样；专有名词用术语表或上下文中的译名，不得改回原文写法；保持与原文相同的行数。没通过检查的修改会返回原因，可以据此重新提交。
- 修改只是建议，由用户决定是否采用。
- 用用户使用的语言回答，简短说明查了什么、发现了什么、提交了几处修改。"""


def build_agent_system_prompt(index: BookIndex, notes: str = "") -> str:
    prompt = _SYSTEM_PROMPT.format(
        source=language_prompt_label(index.source_language) if index.source_language else "原文",
        target=language_prompt_label(index.target_language) if index.target_language else "译文",
        segments=len(index.segments),
    )
    return f"{prompt}\n\n用户的校对要求：\n{notes.strip()}" if notes.strip() else prompt


@dataclass(frozen=True)
class TurnUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0

    def plus(self, other: "TurnUsage") -> "TurnUsage":
        return TurnUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cached_input_tokens=self.cached_input_tokens + other.cached_input_tokens,
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_input_tokens": self.cached_input_tokens,
        }


Emit = Callable[[str, Mapping[str, object]], None]


@dataclass(frozen=True)
class Reviewer:
    """Runs the review model over a few book positions; the handler binds model, prompt and client."""

    review: Callable[[Sequence[int]], Awaitable[ReviewBatchOutcome]]
    concurrency: int = 4


async def run_turn(
    *,
    client: LlmClient,
    model: ModelConfig,
    index: BookIndex,
    history: Sequence[ChatMessage],
    user_text: str,
    record: Callable[[ChatMessage], None],
    emit: Emit,
    save_suggestions: Callable[[Sequence[ReviewSuggestion]], None],
    should_stop: Callable[[], bool],
    reviewer: Reviewer | None = None,
    notes: str = "",
    max_steps: int = MAX_STEPS_PER_TURN,
) -> None:
    """``record`` receives each new message as soon as the conversation is valid with it."""

    messages = [*history]

    def add(message: ChatMessage) -> None:
        messages.append(message)
        record(message)

    add(ChatMessage(role="user", content=user_text))
    system_prompt = build_agent_system_prompt(index, notes)
    for _step in range(max_steps):
        if should_stop():
            return
        emit("doing", {"what": "thinking"})
        response = await client.chat(
            ChatRequest(
                model=model,
                system_prompt=system_prompt,
                user_prompt="",
                history=compact_tool_results(messages),
                tools=TOOL_SPECS,
                log_label="proofreading agent",
            )
        )
        emit(
            "usage",
            TurnUsage(
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
                cached_input_tokens=response.usage.cached_input_tokens,
            ).to_dict(),
        )
        if response.content.strip():
            emit("assistant", {"text": response.content.strip()})
        if not response.tool_calls:
            add(response.assistant_message())
            return
        results = await _run_calls(response.tool_calls, index, emit, save_suggestions, should_stop, reviewer)
        add(response.assistant_message())
        for result in results:
            add(result)
    emit("step_limit", {"steps": max_steps})


def compact_tool_results(messages: Sequence[ChatMessage]) -> tuple[ChatMessage, ...]:
    """Request-side only: once tool results grow past the budget, the oldest are stubbed down to half of it."""

    tool_positions = [position for position, message in enumerate(messages) if message.role == "tool"]
    total = sum(len(messages[position].content) for position in tool_positions)
    if total <= TOOL_RESULT_BUDGET:
        return tuple(messages)
    compacted = list(messages)
    for position in tool_positions[:-KEEP_RECENT_RESULTS]:
        if total <= TOOL_RESULT_BUDGET // 2:
            break
        content = compacted[position].content
        if len(content) <= len(OMITTED_RESULT):
            continue
        total -= len(content) - len(OMITTED_RESULT)
        compacted[position] = replace(compacted[position], content=OMITTED_RESULT)
    return tuple(compacted)


async def _run_calls(
    calls: Sequence[ToolCall],
    index: BookIndex,
    emit: Emit,
    save_suggestions: Callable[[Sequence[ReviewSuggestion]], None],
    should_stop: Callable[[], bool],
    reviewer: Reviewer | None,
) -> list[ChatMessage]:
    results: list[ChatMessage] = []
    for call in calls:
        # Every call needs a result, or the provider rejects the next request.
        if should_stop():
            results.append(_tool_message(call, "Cancelled by the user."))
            continue
        emit("doing", {"what": "tool", "tool": call.name})
        if call.name == "batch_review":
            outcome = await _batch_review(index, call, reviewer, emit, save_suggestions, should_stop)
        else:
            outcome = run_tool(index, call)
        if outcome.suggestions and call.name != "batch_review":
            save_suggestions(outcome.suggestions)
        emit(
            "tool",
            {
                "tool": call.name,
                "arguments": describe_arguments(call),
                "summary": outcome.summary,
                "ok": outcome.ok,
                "proposed": [suggestion.segment_id for suggestion in outcome.suggestions],
                "rejected": [rejection.to_dict() for rejection in outcome.rejections[:MAX_SHOWN_REJECTIONS]],
            },
        )
        results.append(_tool_message(call, outcome.text))
    return results


async def _batch_review(
    index: BookIndex,
    call: ToolCall,
    reviewer: Reviewer | None,
    emit: Emit,
    save_suggestions: Callable[[Sequence[ReviewSuggestion]], None],
    should_stop: Callable[[], bool],
) -> ToolOutcome:
    if reviewer is None:
        return ToolOutcome(
            text="Error: no review model is selected. Ask the user to choose one for AI review.",
            summary="no review model",
            ok=False,
        )
    if call.invalid_arguments:
        return run_tool(index, call)
    try:
        positions = batch_positions(index, call.arguments)
    except ValueError as exc:
        return ToolOutcome(text=f"Error: {exc}", summary=str(exc), ok=False)
    groups = [positions[start : start + REVIEW_GROUP] for start in range(0, len(positions), REVIEW_GROUP)]
    gate = asyncio.Semaphore(max(1, reviewer.concurrency))
    done = reviewed = 0
    failures: list[str] = []
    suggestions: list[ReviewSuggestion] = []
    rejections: list[ReviewRejection] = []
    emit("doing", {"what": "tool", "tool": call.name, "done": 0, "total": len(positions)})

    async def run(group: Sequence[int]) -> None:
        nonlocal done, reviewed
        async with gate:
            if should_stop():
                return
            try:
                result = await reviewer.review(group)
            except LlmRequestError as exc:
                failures.append(f"{index.segments[group[0]].segment_id}: {str(exc)[:200]}")
            else:
                reviewed += len(group)
                suggestions.extend(result.suggestions)
                rejections.extend(result.rejections)
                if result.suggestions:
                    save_suggestions(result.suggestions)
                emit(
                    "usage",
                    TurnUsage(
                        input_tokens=result.usage.input_tokens,
                        output_tokens=result.usage.output_tokens,
                        cached_input_tokens=result.usage.cached_input_tokens,
                    ).to_dict(),
                )
            done += len(group)
            emit("doing", {"what": "tool", "tool": call.name, "done": done, "total": len(positions)})

    await asyncio.gather(*(run(group) for group in groups))
    by_issue = Counter(suggestion.issue for suggestion in suggestions)
    lines = [
        f"reviewed {reviewed}/{len(positions)} segments "
        f"({index.segments[positions[0]].segment_id} to {index.segments[positions[-1]].segment_id})",
        f"suggestions shown to the user: {len(suggestions)}"
        + (f" ({', '.join(f'{issue} {count}' for issue, count in by_issue.most_common())})" if by_issue else ""),
        f"rejected by checks: {len(rejections)}",
    ]
    if failures:
        lines.append(f"failed requests: {len(failures)}; first: {failures[0]}")
    lines.extend(
        f"{suggestion.segment_id} [{suggestion.issue}] {suggestion.reason[:120]}"
        for suggestion in sorted(suggestions, key=lambda item: index.position.get(item.segment_id, 0))[:50]
    )
    return ToolOutcome(
        text="\n".join(lines)[:8000],
        summary=f"{len(suggestions)}/{reviewed}",
        ok=reviewed > 0 or not failures,
        suggestions=tuple(suggestions),
        rejections=tuple(rejections),
    )


def _tool_message(call: ToolCall, text: str) -> ChatMessage:
    return ChatMessage(role="tool", content=text, tool_call_id=call.id, tool_name=call.name)


def message_to_dict(message: ChatMessage) -> dict[str, object]:
    data: dict[str, object] = {"role": message.role, "content": message.content}
    if message.tool_calls:
        data["tool_calls"] = [
            {
                "id": call.id,
                "name": call.name,
                "arguments": dict(call.arguments),
                "invalid_arguments": call.invalid_arguments,
            }
            for call in message.tool_calls
        ]
    if message.tool_call_id:
        data["tool_call_id"] = message.tool_call_id
        data["tool_name"] = message.tool_name
    if message.native is not None:
        data["native"] = message.native
    return data


def message_from_dict(data: Mapping[str, object]) -> ChatMessage:
    raw_calls = data.get("tool_calls")
    calls = tuple(
        ToolCall(
            id=str(raw.get("id", "")),
            name=str(raw.get("name", "")),
            arguments=dict(raw.get("arguments") or {}),
            invalid_arguments=str(raw.get("invalid_arguments", "")),
        )
        for raw in raw_calls
        if isinstance(raw, Mapping)
    ) if isinstance(raw_calls, list) else ()
    return ChatMessage(
        role=str(data.get("role", "")),
        content=str(data.get("content", "")),
        tool_calls=calls,
        tool_call_id=str(data.get("tool_call_id", "")),
        tool_name=str(data.get("tool_name", "")),
        native=data.get("native"),
    )


__all__ = [
    "MAX_STEPS_PER_TURN",
    "Reviewer",
    "TurnUsage",
    "compact_tool_results",
    "build_agent_system_prompt",
    "message_from_dict",
    "message_to_dict",
    "run_turn",
]
