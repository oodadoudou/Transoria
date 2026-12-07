"""One conversation turn of the assistant: ask the model, run its tools, repeat."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from transoria.llm.client import ChatRequest, LlmClient, LlmRequestError
from transoria.llm.config import ModelConfig
from transoria.llm.context_window import DEFAULT_CONTEXT_WINDOW
from transoria.llm.tools import ChatMessage, ToolCall
from transoria.workflows.assistant.prompt import COMPACT_PROMPT, build_system_prompt
from transoria.workflows.assistant.tools import (
    MAX_OPTIONS,
    TOOL_SPECS,
    Proposal,
    ToolOutcome,
    UncertaintyProposal,
    batch_positions,
    describe_arguments,
    run_tool,
)
from transoria.workflows.assistant.workspace import Workspace
from transoria.workflows.translation.review import ReviewRejection, ReviewSuggestion
from transoria.workflows.translation.review_batch import ReviewBatchOutcome

MAX_STEPS_PER_TURN = 200
REVIEW_GROUP = 20
TOOL_RESULT_BUDGET = 120_000
KEEP_RECENT_RESULTS = 6
MAX_SHOWN_REJECTIONS = 50
MAX_REASONING_CHARS = 20_000
MAX_PLAN_STEPS = 30
SUMMARY_LEAD = "[之前对话的摘要]"
OMITTED_RESULT = "[earlier result omitted to save space; call the tool again if you need it]"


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
# Returns the proposals not shown because the user rejected the same change before.
SaveProposals = Callable[[Sequence[Proposal]], Sequence[Proposal]]
SaveUncertainties = Callable[[Sequence[UncertaintyProposal]], int]
RecordCoverage = Callable[[str, Sequence[str], str], None]


@dataclass(frozen=True)
class TurnResult:
    hit_step_limit: bool = False
    asked_user: bool = False
    stopped: bool = False
    progress: int = 0
    steps: int = 0
    stalled: bool = False


@dataclass(frozen=True)
class Reviewer:
    """Runs the review model over a few workspace positions; the handler binds model, prompt and client."""

    review: Callable[[Sequence[int]], Awaitable[ReviewBatchOutcome]]
    concurrency: int = 4


@dataclass(frozen=True)
class TurnContext:
    client: LlmClient
    model: ModelConfig
    workspace: Workspace
    emit: Emit
    save: SaveProposals
    should_stop: Callable[[], bool]
    reviewer: Reviewer | None = None
    instructions: str = ""
    identity: str = ""
    context_window: int = DEFAULT_CONTEXT_WINDOW
    save_uncertainties: SaveUncertainties | None = None
    on_coverage: RecordCoverage | None = None
    check_name: str = "proofread"
    emit_step_limit: bool = True
    max_duplicate_calls: int = 3
    max_no_progress_steps: int = 12


async def run_turn(
    context: TurnContext,
    *,
    history: Sequence[ChatMessage],
    user_text: str,
    record: Callable[[ChatMessage], None],
    rewrite: Callable[[Sequence[ChatMessage]], None],
    context_tokens: int = 0,
    max_steps: int = MAX_STEPS_PER_TURN,
) -> TurnResult:
    """``record`` receives each new message once the conversation is valid with it; ``rewrite`` replaces the history after compaction."""

    messages = [*history]

    def add(message: ChatMessage) -> None:
        messages.append(message)
        record(message)

    add(ChatMessage(role="user", content=user_text))
    system_prompt = build_system_prompt(
        books=len(context.workspace.books), tables=len(context.workspace.tables),
        instructions=context.instructions,
        identity=context.identity,
    )
    seen_calls: Counter[tuple[str, str]] = Counter()
    seen_read_ids: set[str] = set()
    seen_scanned_books: set[str] = set()
    total_progress = 0
    no_progress_streak = 0
    steps_run = 0
    for _step in range(max_steps):
        if context.should_stop():
            return TurnResult(stopped=True, progress=total_progress, steps=steps_run)
        if context_tokens > compact_threshold(context.context_window) and _turn_start(messages) > 1:
            messages = await _compact_in_place(context, messages, context_tokens)
            rewrite(messages)
            context_tokens = 0
        context.emit("doing", {"what": "thinking"})
        response = await context.client.chat(
            ChatRequest(
                model=context.model,
                system_prompt=system_prompt,
                user_prompt="",
                history=compact_tool_results(messages),
                tools=TOOL_SPECS,
                log_label="assistant",
            )
        )
        steps_run += 1
        context_tokens = response.usage.input_tokens
        context.emit(
            "usage",
            {
                **TurnUsage(
                    input_tokens=response.usage.input_tokens,
                    output_tokens=response.usage.output_tokens,
                    cached_input_tokens=response.usage.cached_input_tokens,
                ).to_dict(),
                "context_tokens": context_tokens,
            },
        )
        reasoning, text = split_reasoning(response.reasoning, response.content)
        if reasoning:
            context.emit("thinking", {"text": reasoning[:MAX_REASONING_CHARS]})
        if text:
            context.emit("assistant", {"text": text})
        if not response.tool_calls:
            add(response.assistant_message())
            return TurnResult(progress=total_progress, steps=steps_run)
        results, step_progress = await _run_calls(context, response.tool_calls, seen_calls, seen_read_ids, seen_scanned_books)
        add(response.assistant_message())
        for result in results:
            add(result)
        if step_progress > 0:
            total_progress += step_progress
            no_progress_streak = 0
        else:
            no_progress_streak += 1
        if any(call.name == "ask_user" for call in response.tool_calls):
            return TurnResult(asked_user=True, progress=total_progress, steps=steps_run)
        if context.max_no_progress_steps > 0 and no_progress_streak >= context.max_no_progress_steps:
            return TurnResult(stalled=True, progress=total_progress, steps=steps_run)
    if context.emit_step_limit:
        context.emit("step_limit", {"steps": max_steps})
    return TurnResult(hit_step_limit=True, progress=total_progress, steps=steps_run)


def compact_threshold(context_window: int) -> int:
    """Leaves a quarter of the window for the next reply and its tool results."""

    return context_window * 3 // 4


def _turn_start(messages: Sequence[ChatMessage]) -> int:
    """Position of the user message that opened the current turn."""

    for position in range(len(messages) - 1, -1, -1):
        if messages[position].role == "user" and not messages[position].tool_call_id:
            return position
    return 0


async def compact_messages(
    client: LlmClient, model: ModelConfig, messages: Sequence[ChatMessage]
) -> tuple[str, TurnUsage]:
    """Summarises a conversation so a later request can start from the summary alone."""

    response = await client.chat(
        ChatRequest(
            model=model,
            system_prompt="你负责把小说翻译助手的工作对话压缩成交接摘要。",
            user_prompt=COMPACT_PROMPT,
            history=_without_tool_calls(compact_tool_results(messages)),
            log_label="assistant compact",
        )
    )
    _reasoning, text = split_reasoning(response.reasoning, response.content)
    usage = TurnUsage(
        input_tokens=response.usage.input_tokens,
        output_tokens=response.usage.output_tokens,
        cached_input_tokens=response.usage.cached_input_tokens,
    )
    return text, usage


def summary_history(summary: str, rest: Sequence[ChatMessage] = ()) -> list[ChatMessage]:
    return [
        ChatMessage(role="user", content=f"{SUMMARY_LEAD}\n{summary}"),
        ChatMessage(role="assistant", content="已读取摘要，接着做。"),
        *rest,
    ]


async def _compact_in_place(context: TurnContext, messages: list[ChatMessage], tokens: int) -> list[ChatMessage]:
    start = _turn_start(messages)
    context.emit("doing", {"what": "compacting"})
    summary, usage = await compact_messages(context.client, context.model, messages[:start])
    context.emit("usage", usage.to_dict())
    context.emit("compacted", {"summary": summary, "tokens": tokens})
    return summary_history(summary, messages[start:])


def _without_tool_calls(messages: Sequence[ChatMessage]) -> list[ChatMessage]:
    """The summary request carries no tools, so tool traffic is flattened into plain text."""

    flat: list[ChatMessage] = []
    for message in messages:
        if message.role == "tool":
            text = f"[{message.tool_name} result]\n{message.content}"
            role = "user"
        elif message.tool_calls:
            calls = "\n".join(f"[call {call.name}] {describe_arguments(call)}" for call in message.tool_calls)
            text = f"{message.content}\n{calls}".strip()
            role = "assistant"
        else:
            text, role = message.content, message.role
        if flat and flat[-1].role == role:
            flat[-1] = ChatMessage(role=role, content=f"{flat[-1].content}\n\n{text}")
        else:
            flat.append(ChatMessage(role=role, content=text))
    if flat and flat[-1].role == "user":
        flat.append(ChatMessage(role="assistant", content="（对话到此）"))
    return flat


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
    context: TurnContext,
    calls: Sequence[ToolCall],
    seen_calls: Counter[tuple[str, str]],
    seen_read_ids: set[str],
    seen_scanned_books: set[str],
) -> tuple[list[ChatMessage], int]:
    results: list[ChatMessage] = []
    progress = 0
    for call in calls:
        # Every call needs a result, or the provider rejects the next request.
        if context.should_stop():
            results.append(_tool_message(call, "Cancelled by the user."))
            continue
        sig = (call.name, describe_arguments(call))
        seen_calls[sig] += 1
        if context.max_duplicate_calls > 0 and seen_calls[sig] > context.max_duplicate_calls and call.name not in {"update_plan", "propose_edits", "batch_review"}:
            outcome = ToolOutcome(
                text=f"Error: duplicate call to {call.name} with the same arguments; move to the next range or summarize.",
                summary="duplicate call",
                ok=False,
            )
            context.emit(
                "tool",
                {
                    "tool": call.name,
                    "arguments": describe_arguments(call),
                    "summary": outcome.summary,
                    "ok": False,
                    "proposed": 0,
                    "rejected": [],
                },
            )
            results.append(_tool_message(call, outcome.text))
            continue
        context.emit("doing", {"what": "tool", "tool": call.name})
        if call.name == "batch_review":
            outcome = await _batch_review(context, call)
        elif call.name in _USER_TOOLS:
            outcome = _USER_TOOLS[call.name](call, context.emit)
        else:
            outcome = await asyncio.to_thread(run_tool, context.workspace, call)
            if outcome.proposals:
                outcome = _without_rejected(outcome, context.save(outcome.proposals))
            if outcome.uncertainties and context.save_uncertainties is not None:
                context.save_uncertainties(outcome.uncertainties)
        new_reads = [sid for sid in outcome.read_ids if sid not in seen_read_ids]
        seen_read_ids.update(new_reads)
        new_scans = [bid for bid in outcome.scanned_books if bid not in seen_scanned_books]
        seen_scanned_books.update(new_scans)
        if context.on_coverage is not None:
            if outcome.scanned_books:
                context.on_coverage("scan", outcome.scanned_books, context.check_name)
            if outcome.read_ids:
                context.on_coverage("read", outcome.read_ids, context.check_name)
        if outcome.ok and (outcome.proposals or outcome.uncertainties or new_reads or new_scans or call.name == "batch_review"):
            progress += 1
        context.emit(
            "tool",
            {
                "tool": call.name,
                "arguments": describe_arguments(call),
                "summary": outcome.summary,
                "ok": outcome.ok,
                "proposed": len(outcome.proposals),
                "rejected": [rejection.to_dict() for rejection in outcome.rejections[:MAX_SHOWN_REJECTIONS]],
            },
        )
        results.append(_tool_message(call, outcome.text))
    return results, progress


def _without_rejected(outcome: ToolOutcome, skipped: Sequence[Proposal]) -> ToolOutcome:
    if not skipped:
        return outcome
    return replace(
        outcome,
        text=f"{outcome.text}\nnot shown, the user rejected the same change before: {len(skipped)}",
        proposals=tuple(item for item in outcome.proposals if item not in skipped),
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
    return ToolOutcome(text="Shown to the user, who decides whether to add it to the instructions.", summary=text[:60])


def _update_plan(call: ToolCall, emit: Emit) -> ToolOutcome:
    raw = call.arguments.get("steps")
    steps = [
        {"text": str(item.get("text", "")).strip()[:200], "status": str(item.get("status", "pending"))}
        for item in raw[:MAX_PLAN_STEPS]
        if isinstance(item, Mapping) and str(item.get("text", "")).strip()
    ] if isinstance(raw, list) else []
    steps = [{**step, "status": step["status"] if step["status"] in {"pending", "doing", "done"} else "pending"} for step in steps]
    if not steps:
        return ToolOutcome(text="Error: give at least one step.", summary="invalid", ok=False)
    emit("plan", {"steps": steps})
    done = sum(step["status"] == "done" for step in steps)
    return ToolOutcome(text="Plan shown to the user.", summary=f"{done}/{len(steps)}")


_USER_TOOLS: dict[str, Callable[[ToolCall, Emit], ToolOutcome]] = {
    "ask_user": _ask_user,
    "propose_note": _propose_note,
    "update_plan": _update_plan,
}


async def _batch_review(context: TurnContext, call: ToolCall) -> ToolOutcome:
    reviewer, workspace, emit = context.reviewer, context.workspace, context.emit
    if reviewer is None:
        return ToolOutcome(
            text="Error: no review model is selected. Ask the user to choose one in the assistant's model menu.",
            summary="no review model",
            ok=False,
        )
    if call.invalid_arguments:
        return run_tool(workspace, call)
    try:
        positions = batch_positions(workspace, call.arguments)
    except ValueError as exc:
        return ToolOutcome(text=f"Error: {exc}", summary=str(exc), ok=False)
    groups = [
        group[start : start + REVIEW_GROUP]
        for group in _by_book(workspace, positions)
        for start in range(0, len(group), REVIEW_GROUP)
    ]
    gate = asyncio.Semaphore(max(1, reviewer.concurrency))
    done = reviewed = 0
    failures: list[str] = []
    suggestions: list[ReviewSuggestion] = []
    rejections: list[ReviewRejection] = []
    repeated: list[Proposal] = []
    emit("doing", {"what": "tool", "tool": call.name, "done": 0, "total": len(positions)})

    reviewed_ids: list[str] = []

    async def run(group: Sequence[int]) -> None:
        nonlocal done, reviewed
        async with gate:
            if context.should_stop():
                return
            try:
                result = await reviewer.review(group)
            except LlmRequestError as exc:
                failures.append(f"{workspace.segments[group[0]].segment_id}: {str(exc)[:200]}")
            else:
                reviewed += len(group)
                reviewed_ids.extend(workspace.segments[pos].segment_id for pos in group)
                skipped = context.save(result.suggestions) if result.suggestions else ()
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
    if context.on_coverage is not None and reviewed_ids:
        context.on_coverage("review", reviewed_ids, context.check_name)
    by_issue = Counter(suggestion.issue for suggestion in suggestions)
    lines = [
        f"reviewed {reviewed}/{len(positions)} segments "
        f"({workspace.segments[positions[0]].segment_id} to {workspace.segments[positions[-1]].segment_id})",
        f"suggestions shown to the user: {len(suggestions)}"
        + (f" ({', '.join(f'{issue} {count}' for issue, count in by_issue.most_common())})" if by_issue else ""),
        f"rejected by checks: {len(rejections)}",
        *([f"not shown, rejected by the user before: {len(repeated)}"] if repeated else []),
    ]
    if failures:
        lines.append(f"failed requests: {len(failures)}; first: {failures[0]}")
    lines.extend(
        f"{suggestion.segment_id} [{suggestion.issue}] {suggestion.reason[:120]}"
        for suggestion in sorted(suggestions, key=lambda item: workspace.position.get(item.segment_id, 0))[:50]
    )
    return ToolOutcome(
        text="\n".join(lines)[:8000],
        summary=f"{len(suggestions)}/{reviewed}",
        ok=reviewed > 0 or not failures,
        proposals=tuple(suggestions),
        rejections=tuple(rejections),
    )


def _by_book(workspace: Workspace, positions: Sequence[int]) -> list[list[int]]:
    groups: dict[str, list[int]] = {}
    for position in positions:
        groups.setdefault(workspace.segments[position].book, []).append(position)
    return list(groups.values())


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
    "RecordCoverage",
    "Reviewer",
    "SaveProposals",
    "SaveUncertainties",
    "TurnContext",
    "TurnResult",
    "TurnUsage",
    "compact_messages",
    "compact_threshold",
    "compact_tool_results",
    "message_from_dict",
    "message_to_dict",
    "run_turn",
    "split_reasoning",
    "summary_history",
]
