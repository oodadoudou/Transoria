"""One conversation turn of the proofreading agent: ask the model, run its tools, repeat."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from transoria.domain import language_prompt_label
from transoria.llm.client import ChatRequest, LlmClient, LlmRequestError
from transoria.llm.config import ModelConfig
from transoria.llm.tools import ChatMessage, ToolCall
from transoria.workflows.translation.agent_tools import (
    MAX_OPTIONS,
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
MAX_REASONING_CHARS = 20_000
OMITTED_RESULT = "[earlier result omitted to save space; call the tool again if you need it]"

_SYSTEM_PROMPT = """\
你是小说译文的校对助手。这本书从{source}译为{target}，共 {segments} 段。全文不在对话中，只能通过工具查看。

做法：
- 先弄清用户要查什么，再用 search、term_usage、list_flags 缩小范围，用 read 对照原文、译文和上下文，确认有错再改。
- 只改确实有错的地方；不要为润色而改；人物故意的口吃、粗话、语病不要改顺。依据不足、无法确定时不要改，在回答里列为存疑，写明缺什么依据。
- 术语表命中只是候选，按条目备注和上下文判断是否适用。译文里没有译名，可能只是用了代词或省略，不算错；用了另一种写法（near variants）或留着原文才要核对。
- 发现一处错误后，想想同类错误还会出现在哪里（同一个词、同一个名字的其他写法、受它影响的上下文），用 search 找出来一起处理。
- 同一处错误在多段重复出现（如名字写错）时，用 replace_text 一次处理全书，不要逐段提交；先用 preview 确认命中的都该改，范围过宽时用 src_contains 或 segment_ids 限定。
- 零散的错误用 propose_edits 提交：old 是当前译文里出错的那几个字，new 是改正后的文字，只动出错的部分。专有名词用术语表或上下文中的译名，不得改回原文写法；不要改变行数。没通过检查的修改会返回原因，可以据此重新提交。
- 要检查大段或全书时：先用 glossary_check 查术语，再用 batch_review 让审校模型分段检查（每次最多 1000 段），根据它返回的问题汇总决定下一步。
- 只有用户能决定的事（例如同一个名字有两种写法，统一成哪个），先把证据查清，再用 ask_user 给出最多 3 个选项。
- 发现今后都适用的规律（例如某角色怎么称呼主角），或用户多次拒绝同一类修改时，用 propose_note 提议写进校对要求。
- 修改只是建议，由用户决定是否采用；用户拒绝过的修改不会再显示。
- 用用户使用的语言回答，简短说明：程序检查了多少段、实际读了多少段、提交了几处修改、哪些存疑。"""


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
# Returns the suggestions not shown because the user rejected the same edit before.
SaveSuggestions = Callable[[Sequence[ReviewSuggestion]], Sequence[ReviewSuggestion]]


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
    save_suggestions: SaveSuggestions,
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
        reasoning, text = split_reasoning(response.reasoning, response.content)
        if reasoning:
            emit("thinking", {"text": reasoning[:MAX_REASONING_CHARS]})
        if text:
            emit("assistant", {"text": text})
        if not response.tool_calls:
            add(response.assistant_message())
            return
        results = await _run_calls(response.tool_calls, index, emit, save_suggestions, should_stop, reviewer)
        add(response.assistant_message())
        for result in results:
            add(result)
        if any(call.name == "ask_user" for call in response.tool_calls):
            return
    emit("step_limit", {"steps": max_steps})


_THINK_TAG = re.compile(r"^\s*<think>(.*?)</think>\s*", re.DOTALL)


def split_reasoning(reasoning: str, content: str) -> tuple[str, str]:
    """Some compatible endpoints put the reasoning inside ``<think>`` tags at the start of the answer."""

    match = _THINK_TAG.match(content)
    if match is None:
        return reasoning.strip(), content.strip()
    return (reasoning.strip() or match.group(1).strip()), content[match.end():].strip()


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
    save_suggestions: SaveSuggestions,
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
        elif call.name in _USER_TOOLS:
            outcome = _USER_TOOLS[call.name](call, emit)
        else:
            outcome = run_tool(index, call)
            if outcome.suggestions:
                outcome = _without_rejected(outcome, save_suggestions(outcome.suggestions))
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


def _without_rejected(outcome: ToolOutcome, skipped: Sequence[ReviewSuggestion]) -> ToolOutcome:
    if not skipped:
        return outcome
    ids = ", ".join(suggestion.segment_id for suggestion in skipped[:20])
    return replace(
        outcome,
        text=f"{outcome.text}\nnot shown, the user rejected a similar edit of these segments before: {ids}",
        suggestions=tuple(suggestion for suggestion in outcome.suggestions if suggestion not in skipped),
    )


def _ask_user(call: ToolCall, emit: Emit) -> ToolOutcome:
    question = str(call.arguments.get("question", "")).strip()
    raw = call.arguments.get("options")
    options = [str(item).strip() for item in raw if str(item).strip()][:MAX_OPTIONS] if isinstance(raw, list) else []
    if not question or not options:
        return ToolOutcome(text="Error: give a question and 1 to 3 options.", summary="invalid", ok=False)
    emit("ask", {"question": question, "options": options})
    return ToolOutcome(text="Shown to the user. Their answer comes as the next message.", summary=question[:60])


def _propose_note(call: ToolCall, emit: Emit) -> ToolOutcome:
    text = str(call.arguments.get("text", "")).strip()
    if not text:
        return ToolOutcome(text="Error: text is empty.", summary="invalid", ok=False)
    emit("note", {"text": text})
    return ToolOutcome(text="Shown to the user, who decides whether to add it to the notes.", summary=text[:60])


_USER_TOOLS: dict[str, Callable[[ToolCall, Emit], ToolOutcome]] = {
    "ask_user": _ask_user,
    "propose_note": _propose_note,
}


async def _batch_review(
    index: BookIndex,
    call: ToolCall,
    reviewer: Reviewer | None,
    emit: Emit,
    save_suggestions: SaveSuggestions,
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
    repeated: list[ReviewSuggestion] = []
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
                skipped = save_suggestions(result.suggestions) if result.suggestions else ()
                repeated.extend(skipped)
                suggestions.extend(item for item in result.suggestions if item not in skipped)
                rejections.extend(result.rejections)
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
        *([f"not shown, rejected by the user before: {len(repeated)}"] if repeated else []),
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
    "split_reasoning",
]
