"""One conversation turn of the assistant: ask the model, run its tools, repeat."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime

from transoria.llm.client import ChatRequest, ChatResponse, LlmClient, LlmRequestError
from transoria.llm.config import ModelConfig, ThinkingLevel
from transoria.llm.context_window import DEFAULT_CONTEXT_WINDOW
from transoria.llm.usage import TokenUsage
from transoria.llm.tools import ChatMessage, ToolCall
from transoria.workflows.assistant.holds import decision_lines
from transoria.workflows.assistant.merge import hunks
from transoria.workflows.assistant.recheck import RecheckRequest
from transoria.workflows.assistant.prompt import COMPACT_PROMPT, build_system_prompt
from transoria.workflows.assistant.tools import (
    MAX_OPTIONS,
    MAX_RESULT_CHARS,
    TOOL_SPECS,
    Proposal,
    ToolOutcome,
    UncertaintyProposal,
    batch_positions,
    describe_arguments,
    generic_uncertainty_reason,
    job_ranges,
    run_tool,
)
from transoria.workflows.assistant.workspace import Workspace
from transoria.workflows.translation.review import ISSUE_TYPES, ReviewRejection, ReviewSuggestion, evidence_failure
from transoria.workflows.translation.review_batch import ReviewBatchOutcome
from transoria.workflows.translation.review_placement import Placement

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


@dataclass(frozen=True)
class Saved:
    """What the shared save layer actually did with a batch of proposals."""

    pending: tuple[Proposal, ...] = ()
    # Duplicates, superseded or previously rejected edits, and name conflicts turned into questions.
    skipped: tuple[Proposal, ...] = ()
    # Repeated renames waiting for one decision from the user.
    held: tuple[Proposal, ...] = ()
    questions: int = 0


SaveProposals = Callable[[Sequence[Proposal]], Saved]
SaveUncertainties = Callable[[Sequence[UncertaintyProposal]], int]
RecordCoverage = Callable[[str, Sequence[str], str], None]


@dataclass(frozen=True)
class TurnResult:
    budget_exceeded: bool = False
    hit_step_limit: bool = False
    asked_user: bool = False
    stopped: bool = False
    progress: int = 0
    steps: int = 0
    stalled: bool = False
    empty_reply: bool = False


@dataclass(frozen=True)
class Reviewer:
    """Runs a batch of workspace positions through the assistant model with the review prompt."""

    # review(positions, brief, on_usage, issues=(), context=0)
    review: Callable[..., Awaitable[ReviewBatchOutcome]]
    concurrency: int = 4
    save_cast: Callable[[Sequence[tuple[str, ...]]], None] | None = None
    consult: Callable[..., Awaitable[str]] | None = None
    # survey(book, on_usage): record the main characters from the whole source, once per book
    survey: Callable[[str, Callable[[TokenUsage], None]], Awaitable[None]] | None = None


Steering = tuple[tuple[int, str], ...]


@dataclass
class ReviewPool:
    gate: asyncio.Semaphore
    retries: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))
    halted: bool = False


@dataclass(frozen=True)
class RecheckHooks:
    request: Callable[[Sequence[str]], RecheckRequest]
    settle: Callable[[RecheckRequest, Sequence[str], Sequence[str], TokenUsage], None]
    dispatch: Callable[[RecheckRequest, Sequence[str]], None]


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
    on_rejections: Callable[[Sequence[ReviewRejection]], None] | None = None
    check_name: str = "proofread"
    review_brief: str = ""
    issues: tuple[str, ...] = ()
    refresh: Callable[[], None] = lambda: None
    # Successful batch receipts belong to one user turn and one set of instructions.
    receipts: dict[tuple[tuple[str, ...], str, Steering], set[str]] = field(default_factory=dict)
    start_job: Callable[[Mapping[str, object]], str] | None = None
    review_scope: set[str] | None = None
    pending_review_ids: set[str] | None = None
    review_group_limit: int = REVIEW_GROUP
    review_pool: ReviewPool | None = None
    emit_step_limit: bool = True
    budget_exhausted: Callable[[], bool] = lambda: False
    steering: Callable[[], Steering] = lambda: ()
    sample_goal: Callable[[], str] = lambda: ""
    commit_guard: AbstractContextManager = field(default_factory=nullcontext)
    steering_seen: Callable[[int], None] = lambda seq: None
    newer_instructions: Callable[[], bool] = lambda: False
    max_duplicate_calls: int = 3
    max_no_progress_steps: int = 12
    # Paragraphs a provider refused; shared with the job and never sent again as context.
    refused: set[str] = field(default_factory=set)
    on_refused: Callable[[str], None] | None = None
    on_context_unavailable: Callable[[str], None] | None = None
    # Refused paragraphs the user asked to retry. Sent alone so they cannot take neighbours down with them.
    isolated: frozenset[str] = frozenset()
    usage_phase: str = "review"
    # Scattered paragraphs share requests instead of one request per gap.
    scattered: bool = False
    # Paragraphs whose review began before a name decision the user has made since.
    on_decisions_changed: Callable[[Sequence[str], tuple[Mapping[str, object], ...]], None] | None = None
    # A name recheck: each request reads what its paragraphs owe once, and its judgments are recorded at once.
    recheck: RecheckHooks | None = None


def _relation_prompt(context: TurnContext) -> str:
    context.refresh()
    relations = [f"书 {book.id}：" + "；".join(book.core_relations)
                 for book in context.workspace.books.values() if book.role == "target" and book.core_relations]
    return "\n当前用户确认的核心关系（仅适用于对应书籍）：\n" + "\n".join(relations) if relations else ""


async def _chat(context: TurnContext, request: ChatRequest) -> ChatResponse:
    try:
        return await context.client.chat(request)
    except LlmRequestError as exc:
        usage = getattr(exc, "usage", None)
        if usage is not None:
            context.emit("usage", TurnUsage(usage.input_tokens, usage.output_tokens, usage.cached_input_tokens).to_dict())
        raise


async def run_turn(
    context: TurnContext,
    *,
    history: Sequence[ChatMessage],
    user_text: str,
    record: Callable[[ChatMessage], None],
    rewrite: Callable[[Sequence[ChatMessage]], None],
    context_tokens: int = 0,
    max_steps: int = MAX_STEPS_PER_TURN,
    delivered: set[str] | None = None,
    fragments: dict[str, int] | None = None,
    resume_history: bool = False,
    checkpoint_tools: Callable[[Sequence[ChatMessage]], None] | None = None,
) -> TurnResult:
    """``record`` receives each new message once the conversation is valid with it; ``rewrite`` replaces the history after compaction."""

    messages = [*history]

    def add(message: ChatMessage) -> None:
        messages.append(message)
        record(message)

    if not resume_history:
        add(ChatMessage(role="user", content=user_text))
    system_prompt = build_system_prompt(
        books=len(context.workspace.books), tables=len(context.workspace.tables),
        instructions=context.instructions,
        identity=context.identity,
    )
    base_context = context
    base_prompt = system_prompt
    applied: Steering | None = None
    known_user_messages = {m.content for m in messages if m.role == "user"}
    seen_calls: Counter[tuple[str, str]] = Counter()
    fragment_offsets = fragments if fragments is not None else {}
    seen_read_ids = delivered if delivered is not None else set()
    seen_scanned_books: set[str] = set()
    seen_search_hits: set[str] = set()
    total_progress = 0
    no_progress_streak = 0
    steps_run = 0

    def preview_thought(value: str) -> None:
        if value.strip() and not context.newer_instructions():
            context.emit("doing", {"what": "thinking", "text": value[:MAX_REASONING_CHARS]})

    def preview(value: str) -> None:
        if context.newer_instructions():
            return
        value = value.lstrip()
        if value.startswith("<think>") and "</think>" not in value:
            preview_thought(re.sub(r"</?[^>]*$", "", value[len("<think>"):]))
            return
        if "<think>".startswith(value):
            return
        _, visible = split_reasoning("", value)
        lines = visible.splitlines()
        if context.on_coverage and lines and "REVIEWED".startswith(lines[-1]):
            visible = "\n".join(lines[:-1])
        if visible:
            context.emit("doing", {"what": "reply", "text": visible[-4000:]})

    completed_steps = 0
    while completed_steps < max_steps or (applied is not None and base_context.steering() != applied):
        updates = base_context.steering()
        if updates != applied:
            applied = updates
            for seq, text in updates:
                content = f"[用户补充 #{seq}]\n{text}"
                if content not in known_user_messages:
                    add(ChatMessage(role="user", content=content))
                    known_user_messages.add(content)
            if updates:
                base_context.steering_seen(updates[-1][0])
                no_progress_streak = 0
                seen_calls.clear()
            context = replace(base_context, review_brief="\n".join(filter(None, [base_context.review_brief, *(t for _, t in updates)])),
                              newer_instructions=lambda: base_context.steering() != applied)
            system_prompt = base_prompt
            tools = TOOL_SPECS
            if context.review_scope is not None:
                tools = tuple(spec for spec in tools if spec.name not in {"ask_user", "update_plan", "book_export", "epub_fix", "table_edit", "review_job"})
        if context.budget_exhausted():
            return TurnResult(budget_exceeded=True, progress=total_progress, steps=steps_run)
        if context.should_stop():
            return TurnResult(stopped=True, progress=total_progress, steps=steps_run)
        if context_tokens > compact_threshold(context.context_window) and _turn_start(messages) > 1:
            messages = await _compact_in_place(context, messages, context_tokens)
            rewrite(messages)
            context_tokens = 0
            if context.budget_exhausted():
                return TurnResult(budget_exceeded=True, progress=total_progress, steps=steps_run)
        if context.newer_instructions():
            continue
        context.emit("doing", {"what": "thinking"})
        response = await _chat(
            context, ChatRequest(
                model=context.model,
                system_prompt=system_prompt + _relation_prompt(context),
                user_prompt="",
                history=compact_tool_results(messages),
                tools=tools,
                stream=True,
                on_partial=preview,
                on_reasoning_partial=preview_thought,
                max_output_tokens=None if context.review_scope is not None else (context.model.max_output_tokens or None),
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
        if context.newer_instructions():
            # The response was planned before the correction, including any proposed tool calls.
            continue
        completed_steps += 1
        reasoning, text = split_reasoning(response.reasoning, response.content)
        if reasoning:
            context.emit("thinking", {"text": reasoning[:MAX_REASONING_CHARS]})
        confirmed = bool(context.on_coverage and text.splitlines()[-1:] == ["REVIEWED"])
        if confirmed:
            text = text.removesuffix("REVIEWED").rstrip()
        if text:
            context.emit("assistant", {"text": text})
        if not response.tool_calls:
            add(response.assistant_message())
            if confirmed and context.on_coverage and seen_read_ids:
                context.on_coverage("review", sorted(seen_read_ids), context.check_name)
            return TurnResult(progress=total_progress, steps=steps_run, empty_reply=not text and not confirmed)
        results, step_progress, asked_user, handed_off = await _run_calls(
            context, response.tool_calls, seen_calls, seen_read_ids, seen_scanned_books,
            fragment_offsets, seen_search_hits, model_reply=text,
        )
        add(response.assistant_message())
        for result in results:
            add(result)
        if handed_off:
            return TurnResult(progress=total_progress + step_progress, steps=steps_run)
        if checkpoint_tools is not None:
            checkpoint_tools(messages)
        if step_progress > 0:
            total_progress += step_progress
            no_progress_streak = 0
        else:
            no_progress_streak += 1
        if context.newer_instructions():
            continue
        if asked_user:
            return TurnResult(asked_user=True, progress=total_progress, steps=steps_run)
        if context.max_no_progress_steps > 0 and no_progress_streak >= context.max_no_progress_steps:
            return TurnResult(stalled=True, progress=total_progress, steps=steps_run)
    if context.emit_step_limit:
        context.emit("step_limit", {"steps": max_steps})
    return TurnResult(hit_step_limit=True, progress=total_progress, steps=steps_run)


async def summarize_partial_turn(
    context: TurnContext, user_text: str, history: Sequence[ChatMessage], counts: Mapping[str, int],
) -> str:
    """One tool-free reply, bounded to evidence from this turn."""
    recent = history[_turn_start(history):]
    samples = [f"[{msg.tool_name}] {msg.content[:900]}" for msg in recent if msg.role == "tool"][-6:]
    response = await _chat(context, ChatRequest(
        model=context.model,
        system_prompt=build_system_prompt(
            books=len(context.workspace.books), tables=len(context.workspace.tables),
            instructions=context.instructions, identity=context.identity,
        ) + _relation_prompt(context),
        user_prompt="用用户的语言直接回复本轮要求。仅依据下列本轮记录，简述已核实的结果和未完成的部分。"
        "如果用户只是补充校对要求，直接确认其含义。搜索命中数不代表已审段数。\n"
        + user_text + "\n" + json.dumps(counts) + "\n" + "\n".join(samples),
        log_label="assistant partial result", max_output_tokens=800,
    ))
    context.emit("usage", TurnUsage(
        input_tokens=response.usage.input_tokens, output_tokens=response.usage.output_tokens,
        cached_input_tokens=response.usage.cached_input_tokens,
    ).to_dict())
    return split_reasoning(response.reasoning, response.content)[1]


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

    compacted = list(messages)
    positions: list[int] = []
    first = total = 0
    for index, message in enumerate(messages):
        if message.role != "tool":
            continue
        positions.append(index)
        total += len(message.content)
        if total <= TOOL_RESULT_BUDGET:
            continue
        while first < len(positions) - KEEP_RECENT_RESULTS and total > TOOL_RESULT_BUDGET // 2:
            position = positions[first]
            first += 1
            old = compacted[position]
            if len(old.content) > len(OMITTED_RESULT):
                total -= len(old.content) - len(OMITTED_RESULT)
                compacted[position] = replace(old, content=OMITTED_RESULT)
    return tuple(compacted)


async def _run_calls(
    context: TurnContext,
    calls: Sequence[ToolCall],
    seen_calls: Counter[tuple[str, str]],
    seen_read_ids: set[str],
    seen_scanned_books: set[str],
    fragment_offsets: dict[str, int],
    seen_search_hits: set[str],
    *, model_reply: str = "",
) -> tuple[list[ChatMessage], int, bool, bool]:
    # These lookups have no shared write effects. Preserve provider call order in history.
    independent = {"overview", "search", "read", "term_usage", "table_read", "glossary", "list_flags", "glossary_check", "scan_translation"}
    if len(calls) > 1 and all(call.name in independent and not call.arguments.get("char_offset") for call in calls):
        gate = asyncio.Semaphore(4)

        async def lookup(call: ToolCall) -> tuple[list[ChatMessage], int, bool, bool]:
            async with gate:
                return await _run_calls(context, [call], seen_calls, seen_read_ids, seen_scanned_books, fragment_offsets, seen_search_hits)

        outcomes = await asyncio.gather(*(lookup(call) for call in calls))
        return [messages[0] for messages, _, _, _ in outcomes], sum(delta for _, delta, _, _ in outcomes), False, False

    results: list[ChatMessage] = []
    clarification = next((c for c in calls if c.name == "ask_user"), None) if context.review_scope is None else None
    # Delegate before any sibling work, but preserve every provider tool ID in order.
    delegate = next((c for c in calls if c.name == "review_job"), None) if not clarification and context.start_job else None
    progress = 0
    asked_user = handed_off = False
    for call in calls:
        if delegate and call is not delegate:
            results.append(_tool_message(call, "Skipped while handing off to the background review."))
            continue
        # Every call needs a result, or the provider rejects the next request.
        if context.should_stop():
            results.append(_tool_message(call, "Cancelled by the user."))
            continue
        if context.newer_instructions():
            results.append(_tool_message(call, "Superseded by new user instructions."))
            continue
        if clarification and call is not clarification and call.name != "propose_note":
            results.append(_tool_message(call, "Wait for the user's answer before working on this request."))
            continue
        if context.issues and call.name in {"propose_edits", "replace_text", "record_uncertainty"}:
            if call.name == "propose_edits" and isinstance(call.arguments.get("edits"), list):
                edits = [e for e in call.arguments["edits"] if isinstance(e, dict) and e.get("issue") in context.issues]
                call = replace(call, arguments={**call.arguments, "edits": edits})
                in_scope = bool(edits)
            else:
                in_scope = call.arguments.get("issue") in context.issues
            if not in_scope:
                results.append(_tool_message(call, "Only these issue kinds are in scope: " + ", ".join(context.issues)))
                continue
        sig = (call.name, json.dumps(call.arguments, ensure_ascii=False, sort_keys=True))
        seen_calls[sig] += 1
        if context.max_duplicate_calls > 0 and seen_calls[sig] > context.max_duplicate_calls and call.name not in {"update_plan", "propose_edits"}:
            outcome = ToolOutcome(
                text=f"Error: duplicate call to {call.name} with the same arguments; move to the next range or summarize.",
                summary="duplicate call",
                ok=False,
            )
            context.emit(
                "tool",
                {
                    "tool": call.name,
                    "call_id": call.id,
                    "arguments": describe_arguments(call),
                    "summary": outcome.summary,
                    "ok": False,
                    "proposed": 0,
                    "rejected": [],
                },
            )
            results.append(_tool_message(call, outcome.text))
            continue
        context.emit("doing", {"what": "tool", "tool": call.name, "call_id": call.id})
        context.refresh()
        new_doubts = 0
        batch_errors: list[LlmRequestError] = []
        if call.name == "batch_review":
            outcome = await _batch_review(context, call, batch_errors)
        elif call.name == "review_job":
            with context.commit_guard:
                if context.newer_instructions() or context.should_stop():
                    results.append(_tool_message(call, "Superseded by new user instructions."))
                    continue
                outcome = _review_job(context, call)
                handed_off = outcome.ok
        elif context.review_scope is not None and call.name in {"book_export", "epub_fix", "table_edit"}:
            outcome = ToolOutcome(text="This operation is outside the current chapter review.", summary="outside scope", ok=False)
        elif context.review_scope is not None and call.name == "ask_user":
            outcome = ToolOutcome(text="Save this question with record_uncertainty at its segment and continue the review.",
                                  summary="record_uncertainty", ok=False)
        elif context.review_scope is not None and call.name == "overview":
            outcome = ToolOutcome(text="The checkpoint message names the target and reference books. Continue the current range.",
                                  summary="in checkpoint")
        elif context.review_scope is not None and call.name == "update_plan":
            outcome = ToolOutcome(text="The job tracks its chapter plan automatically. Continue the current range.",
                                  summary="job plan")
        elif call.name in _USER_TOOLS:
            with context.commit_guard:
                if context.newer_instructions() or context.should_stop():
                    results.append(_tool_message(call, "Superseded by new user instructions."))
                    continue
                outcome = _USER_TOOLS[call.name](call, context.emit)
            if call.name == "ask_user" and outcome.ok:
                asked_user = True
        else:
            outcome = await asyncio.to_thread(run_tool, context.workspace, call)
            if call.name == "read" and (context.refused.intersection(outcome.read_ids)
                                        or (outcome.fragment and outcome.fragment[0] in context.refused)):
                outcome = ToolOutcome(text="Provider-declined passage omitted. Review only the pending IDs.",
                                      summary="declined passage")
            elif call.name == "read" and _rereads_reviewed(context, outcome.read_ids):
                outcome = ToolOutcome(text=_REVIEWED_NOTE, summary="already reviewed")
            if context.review_scope is not None:
                proposals = tuple(p for p in outcome.proposals if not isinstance(p, ReviewSuggestion) or p.segment_id in context.review_scope)
                doubts = tuple(p for p in outcome.uncertainties if p.segment_id in context.review_scope)
                if proposals != outcome.proposals or doubts != outcome.uncertainties:
                    outcome = replace(outcome, proposals=proposals, uncertainties=doubts,
                                      text=outcome.text + "\nEntries outside the current unit were skipped.")
            # A user can steer while the tool is computing. Serialize only publication with
            # incoming instructions, never the slow lookup or EPUB inspection itself.
            with context.commit_guard:
                if context.newer_instructions() or context.should_stop():
                    results.append(_tool_message(call, "Superseded by new user instructions."))
                    continue
                if outcome.proposals:
                    outcome = _as_saved(outcome, context.save(outcome.proposals))
                if outcome.uncertainties and context.save_uncertainties is not None:
                    new_doubts = context.save_uncertainties(tuple(replace(item, model_reply=model_reply) for item in outcome.uncertainties))
        if call.name != "batch_review" and outcome.rejections and context.on_rejections:
            context.on_rejections(outcome.rejections)
        fragment_advanced = False
        if outcome.fragment:
            sid, start, end, total = outcome.fragment
            if start == fragment_offsets.get(sid, 0) and end > start:
                fragment_offsets[sid] = end
                fragment_advanced = True
                if end == total:
                    outcome = replace(outcome, read_ids=(sid,))
        new_reads = [sid for sid in outcome.read_ids if sid not in seen_read_ids]
        seen_read_ids.update(new_reads)
        new_scans = [bid for bid in outcome.scanned_books if bid not in seen_scanned_books]
        seen_scanned_books.update(new_scans)
        if context.on_coverage is not None:
            if outcome.scanned_books:
                context.on_coverage("scan", outcome.scanned_books, context.check_name)
            if outcome.read_ids:
                context.on_coverage("read", outcome.read_ids, context.check_name)
        new_hits = False
        if outcome.ok and call.name == "search" and context.review_scope is None:
            new_hits = any(sid not in seen_search_hits for sid in outcome.sample_ids)
            seen_search_hits.update(outcome.sample_ids)
        batch_advanced = call.name == "batch_review" and outcome.summary != "already reviewed"
        advanced = outcome.proposals or new_doubts or new_reads or new_hits or fragment_advanced or new_scans or batch_advanced
        if outcome.partial or (outcome.ok and advanced):
            progress += 1
        context.emit(
            "tool",
            {
                "tool": call.name,
                "arguments": describe_arguments(call),
                "call_id": call.id,
                **({"batch": outcome.batch} if outcome.batch else {"evidence": outcome.text[:1600]}),
                "samples": [
                    {"id": sid, "src": segment.src[:450], "dst": segment.dst[:450]}
                    for sid in (outcome.sample_ids or outcome.read_ids)[:3]
                    if (segment := context.workspace.get(sid)) is not None
                ],
                "summary": outcome.summary,
                "ok": outcome.ok,
                **({"partial": True} if outcome.partial else {}),
                "proposed": len(outcome.proposals),
                "rejected": [rejection.to_dict() for rejection in outcome.rejections[:MAX_SHOWN_REJECTIONS]],
            },
        )
        if batch_errors and (context.review_scope is not None or quota_hint(batch_errors[0])):
            # Keep the partial tool event visible before the job handles retries.
            raise batch_errors[0]
        response_text = outcome.text
        if len(response_text) > MAX_RESULT_CHARS:
            response_text = response_text[:MAX_RESULT_CHARS - 64] + "\n[truncated; request a narrower range]"
        results.append(_tool_message(call, response_text))
    return results, progress, asked_user, handed_off


async def run_batch_unit(context: TurnContext, targets: Sequence[str], call_id: str) -> TurnResult:
    """A scoped job already has its instructions and bounds. No planning round needed."""
    updates = context.steering()
    if updates:
        context.steering_seen(updates[-1][0])
    active = replace(context, review_brief="\n".join([context.review_brief, *(t for _, t in updates)]),
                     newer_instructions=lambda: context.steering() != updates)
    # An expansion can span thousands of paragraphs while targeting only a few.
    # Preserve the range notation for contiguous calls and old activity logs.
    first, last = targets[0], targets[-1]
    positions = context.workspace.position
    args = ({"start_id": first, "end_id": last} if positions[last] - positions[first] + 1 == len(targets)
            else {"segment_ids": list(targets)})
    call = ToolCall(id=call_id, name="batch_review", arguments=args)
    _, progress, _, _ = await _run_calls(active, [call], Counter(), set(), set(), {}, set())
    # No planner can revise an invalid program-generated call on a relay.
    return TurnResult(stopped=context.should_stop(), steps=1, stalled=not progress)


def recheck_focus(names: Sequence[str]) -> str:
    return (f"用户已确认译名：{'；'.join(names)}。只核对这些原文名所指人物在本段的译名：确为同一人物而译名不同时改为确认的译名；"
            "同名异人、别名、称谓、身份变化和合理省略保持原样。")


async def run_recheck(context: TurnContext, ids: Sequence[str], call_id: str) -> None:
    """Judge paragraphs again against names the user confirmed after they were reviewed."""
    updates = context.steering()
    active = replace(context, review_brief="\n".join(t for _, t in updates), issues=("name",), usage_phase="recheck",
                     scattered=True, newer_instructions=lambda: context.steering() != updates)
    call = ToolCall(id=call_id, name="batch_review", arguments={"segment_ids": list(ids)})
    await _run_calls(active, [call], Counter(), set(), set(), {}, set())


def _as_saved(outcome: ToolOutcome, saved: Saved) -> ToolOutcome:
    lines = [f"saved: {len(saved.pending)} shown to the user as edits"]
    if saved.held:
        lines.append(f"{len(saved.held)} repeated renames wait for the user's one decision "
                     f"({saved.questions} new questions); do not propose them again")
    elif saved.questions:
        lines.append(f"{saved.questions} name conflicts saved as questions")
    if saved.skipped:
        lines.append(f"skipped (duplicate, superseded or previously rejected): {len(saved.skipped)}")
    return replace(outcome, text="\n".join([outcome.text, *lines]), proposals=saved.pending)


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

_REVIEWED_NOTE = ("batch_review has already checked these paragraphs and saved its edits and questions; do not re-read them. "
                  "Check names or terms that must agree across chapters with search or term_usage, otherwise finish in one sentence.")


def _rereads_reviewed(context: TurnContext, read_ids: Sequence[str]) -> bool:
    scope, pending = context.review_scope, context.pending_review_ids
    return bool(read_ids) and scope is not None and pending is not None and all(
        sid in scope and sid not in pending for sid in read_ids
    )


def _review_job(context: TurnContext, call: ToolCall) -> ToolOutcome:
    if context.start_job is None or context.review_scope is not None:
        return ToolOutcome(text="A background review is already running. Continue the current range.",
                           summary="job running", ok=False)
    if call.invalid_arguments:
        return run_tool(context.workspace, call)
    try:
        if set(call.arguments) - {"ranges", "issues", "focus"}:
            raise ValueError("use ranges, issues and focus for review_job")
        if "ranges" in call.arguments and not isinstance(call.arguments["ranges"], list):
            raise ValueError("ranges must be a list")
        ranges = job_ranges(context.workspace, call.arguments)
        text = context.start_job({**call.arguments, "ranges": ranges, "issues": _issues(call.arguments.get("issues"))})
    except ValueError as exc:
        return ToolOutcome(text=f"Error: {exc}", summary=str(exc)[:80], ok=False)
    return ToolOutcome(text=text, summary=f"{len(ranges)} ranges" if ranges else "all target books")


def _issues(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or any(not isinstance(item, str) or item not in ISSUE_TYPES for item in value):
        raise ValueError("issues must be a list of supported issue types")
    return tuple(dict.fromkeys(value))


def review_key(issues: Sequence[str], focus: str, brief: str, steering: Steering) -> tuple[tuple[str, ...], str, Steering]:
    focus = focus.strip()
    return tuple(sorted(set(issues))), "" if focus == brief.strip() else focus, steering


_AUTH_ERROR_RE = re.compile(r"(auth|unauthorized|forbidden|invalid[_ ]?api[_ ]?key|401|403|credential)", re.IGNORECASE)


def auth_error(exc: LlmRequestError) -> bool:
    status = getattr(exc, "status_code", None)
    if status in {401, 403}:
        return True
    haystack = f"{getattr(exc, 'code', '') or ''} {exc}"
    return bool(_AUTH_ERROR_RE.search(haystack))


def quota_hint(error: LlmRequestError) -> str:
    """Distinguish a hard plan limit from a transient 429."""
    text = str(error)
    if error.code == "llm.quota_exhausted":
        return text
    if not re.search(r"AccountQuotaExceeded|insufficient_quota|exceeded the (?:daily|weekly|monthly) usage quota", text, re.I):
        return ""
    match = re.search(r"reset at (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4})", text, re.I)
    if match:
        try:
            reset = datetime.strptime(match[1], "%Y-%m-%d %H:%M:%S %z").astimezone()
            return f"模型额度已用尽，预计 {reset:%Y-%m-%d %H:%M %Z} 恢复。"
        except ValueError:
            pass
    return "模型额度已用尽，请在额度恢复或切换模型后继续。"


def _placement_questions(problems: Sequence[Placement]) -> tuple[UncertaintyProposal, ...]:
    groups: dict[tuple[str, str], list[Placement]] = {}
    for problem in problems:
        groups.setdefault((problem.sid, problem.proposal.unplaced), []).append(problem)
    return tuple(
        UncertaintyProposal(
            segment_id=sid, question=f"「{old}」应如何修改？",
            reason="；".join(dict.fromkeys(p.proposal.reason for p in group if p.proposal.reason)),
            missing_evidence="无法唯一定位译文片段，请核对后手动修改。",
            candidates=tuple(dict.fromkeys(f"{old} → {p.new}" for p in group)), base=group[0].proposal.dst,
        ) for (sid, old), group in groups.items()
    )


def _same_finding(edit: ReviewSuggestion, old: ReviewSuggestion) -> bool:
    if (edit.segment_id != old.segment_id or edit.original_dst != old.original_dst
            or not edit.quotes or not edit.reason or edit.quotes != old.quotes or edit.reason != old.reason
            or edit.issue != old.issue or edit.term != old.term or edit.term_to != old.term_to):
        return False
    return ([(a, b) for a, b, _ in hunks(edit.original_dst, edit.suggested_dst)]
            == [(a, b) for a, b, _ in hunks(old.original_dst, old.suggested_dst)])


def _followup_brief(brief: str, instruction: str, positions: Sequence[int], workspace: Workspace,
                    findings: Sequence[ReviewSuggestion]) -> str:
    ids = {workspace.segments[pos].segment_id for pos in positions}
    known = [[edit.segment_id, _change_question(edit)] for edit in findings if edit.segment_id in ids]
    if known:
        instruction += "\n以下仅为已提交的建议，未经用户确认。只补查未完成的问题，勿重复或改写这些建议：" + json.dumps(known, ensure_ascii=False)
    return f"{brief}\n{instruction}"


_FORMAT_CORRECTION = ('上一条审校回复格式无效、缺少结束行或留有未审完的段落。请按规定逐行返回 JSON 记录，仅引用待审段落 ID；'
                      '全部审完且无发现时只返回 OK，否则最后一行写 {"done": true, "unfinished": [未审完的段落 ID]}。')


async def _batch_review(context: TurnContext, call: ToolCall, errors: list[LlmRequestError]) -> ToolOutcome:
    reviewer, workspace, emit = context.reviewer, context.workspace, context.emit
    if reviewer is None:
        return ToolOutcome(
            text="Error: batch review is unavailable. Use read to inspect and assess the requested range yourself.",
            summary="batch review unavailable",
            ok=False,
        )
    if call.invalid_arguments:
        return run_tool(workspace, call)
    try:
        issues = _issues(call.arguments.get("issues"))
        if context.issues:
            issues = tuple(i for i in issues if i in context.issues) or context.issues
        key = review_key(issues, str(call.arguments.get("focus") or ""), context.review_brief, context.steering())
        receipts = context.receipts.setdefault(key, set())
        positions = batch_positions(workspace, call.arguments)
        if context.review_scope is None and receipts:
            positions = [pos for pos in positions if workspace.segments[pos].segment_id not in receipts]
            if not positions:
                return ToolOutcome(text="Already reviewed and saved for this check.", summary="already reviewed")
        if context.review_scope is not None:
            positions = [pos for pos in positions if workspace.segments[pos].segment_id in context.review_scope]
            if not positions:
                raise ValueError("requested segments are outside the current unit")
        if context.pending_review_ids is not None:
            positions = [pos for pos in positions if workspace.segments[pos].segment_id in context.pending_review_ids]
            if not positions:
                return ToolOutcome(text="All requested segments are already reviewed for this check.",
                                   summary="already reviewed")
    except ValueError as exc:
        return ToolOutcome(text=f"Error: {exc}", summary=str(exc), ok=False)
    size = min(REVIEW_GROUP, context.review_group_limit)
    if context.model.thinking_level != ThinkingLevel.OFF:
        # Bound the amount of work per reasoning call independently of its output length.
        size = min(size, 8)
    groups = _review_groups(workspace, positions, size, contiguous=context.review_scope is not None and not context.scattered,
                            isolated=context.isolated)
    pool = context.review_pool or ReviewPool(asyncio.Semaphore(max(1, reviewer.concurrency)))
    stats: Counter[str] = Counter()
    limit_hit = False
    truncations = truncated_tokens = single_limits = 0
    # One final isolated retry must preserve its evidence window and the follow-up already spent.
    truncated: tuple[int, str, int, bool, bool] | None = None
    # Keep only the search intent for the lifetime of this batch. Rebuild the
    # witnesses from the current book and exclusions even on a truncated retry.
    lookups: dict[str, str] = {}
    inquiries: dict[str, dict] = {}
    reviewed = doubts = dropped = 0
    failures: list[str] = []
    suggestions: list[ReviewSuggestion] = []
    rejections: list[ReviewRejection] = []
    repeated: list[Proposal] = []
    held: list[Proposal] = []
    unresolved: list[str] = []
    emit("doing", {"what": "tool", "tool": call.name, "call_id": call.id, "done": 0, "total": len(positions)})

    def record_usage(usage: TokenUsage) -> None:
        emit("usage", {**TurnUsage(usage.input_tokens, usage.output_tokens, usage.cached_input_tokens).to_dict(),
                       "phase": context.usage_phase})

    def interrupted() -> bool:
        return limit_hit or pool.halted or context.should_stop() or context.newer_instructions() or context.budget_exhausted()

    def record(ids: Sequence[str]) -> None:
        nonlocal reviewed
        reviewed += len(ids)
        if context.review_scope is None:
            receipts.update(ids)
        if ids and context.on_coverage is not None:
            context.on_coverage("review", ids, context.check_name)

    def save_findings(result: ReviewBatchOutcome, *, recovery: bool = False) -> None:
        nonlocal doubts
        edits = []
        for edit in result.suggestions:
            # One request chain only. Do not lose a different answer or mistake it for a second opinion.
            prior = next((old for old in suggestions if _same_finding(edit, old)), None) if recovery else None
            if (prior is not None and prior.suggested_dst != edit.suggested_dst and context.save_uncertainties):
                doubts += context.save_uncertainties((UncertaintyProposal(
                    segment_id=edit.segment_id, question=f"「{edit.quotes[0]}」应采用哪种改法？",
                    reason="同一条依据在补查时产生了不同改法，请核对后决定。",
                    candidates=(_change_question(prior), _change_question(edit)), base=edit.original_dst,
                ),))
                repeated.append(edit)
            else:
                edits.append(edit)
        saved = context.save(edits) if edits else Saved()
        repeated.extend(saved.skipped)
        held.extend(saved.held)
        doubts += saved.questions
        suggestions.extend(item for item in saved.pending if isinstance(item, ReviewSuggestion))
        rejections.extend(result.rejections)
        doubtful = [r for r in result.rejections if evidence_failure(r)]
        if doubtful and context.save_uncertainties:
            doubts += context.save_uncertainties(tuple(
                UncertaintyProposal(
                    segment_id=r.segment_id, question=_change_question(r.suggestion), reason=r.suggestion.reason,
                    missing_evidence=_EVIDENCE_GAPS[next(tag for tag in r.failed if tag in _EVIDENCE_GAPS)],
                    replacements=(r.suggestion.suggested_dst,), base=r.suggestion.original_dst,
                ) for r in doubtful
            ))

    async def attempt(
        group: Sequence[int], brief: str, depth: int = 0, wider: int = 0, reason: str = "",
        parent: str = "", bare: bool = False, recheck: RecheckRequest | None = None,
        *, followup: bool = False,
    ) -> None:
        nonlocal reviewed, doubts, dropped, limit_hit
        nonlocal single_limits, truncations, truncated_tokens, truncated
        if interrupted():
            return
        if recheck is not None and parent:
            context.refresh()
            group = [pos for pos in group if recheck.current(workspace, workspace.segments[pos].segment_id)]
            if not group:
                return
        request = uuid.uuid4().hex[:12]
        options = {"context": wider or width, "issues": issues, "reason": reason, "request": request,
                   "parent": parent, "bare": bare, "hidden": frozenset(context.refused | context.isolated)}
        if wider and not bare:
            ids = [workspace.segments[pos].segment_id for pos in group]
            if probes := {sid: inquiries[sid] for sid in ids if sid in inquiries}:
                options["probes"] = probes
            if not width and (names := {sid: lookups[sid] for sid in ids if sid in lookups}):
                options["context_names"] = names
        if followup:
            options["can_widen"] = False
        spent: list[TokenUsage] = []

        def charge(usage: TokenUsage) -> None:
            spent.append(usage)
            record_usage(usage)

        if recheck is not None and context.recheck is not None:
            context.recheck.dispatch(recheck, [workspace.segments[pos].segment_id for pos in group])
        try:
            try:
                result = await reviewer.review(group, brief, charge, **options)
            except LlmRequestError as exc:
                # An entirely empty first context response has no usable record at all.
                # Allow its one targeted repair, but never refresh it on a split or final attempt.
                if (exc.code != "review.invalid_reply" or context.review_scope is None
                        or (followup and reason != "context") or interrupted()):
                    raise
                if recheck is not None and context.recheck is not None:
                    context.refresh()
                    current = [pos for pos in group if recheck.current(workspace, workspace.segments[pos].segment_id)]
                    if not current:
                        raise
                    if len(current) != len(group):
                        context.recheck.settle(recheck, [workspace.segments[pos].segment_id for pos in group],
                                               (), sum(spent, TokenUsage()))
                        spent.clear()
                        group = current
                stats["format_retries"] += 1
                context.emit("metric", {"review_format_retries": 1, "review_format_empty": 1})
                followup = True
                request = uuid.uuid4().hex[:12]
                result = await reviewer.review(group, f"{brief}\n{_FORMAT_CORRECTION}", charge,
                                               **{**options, "reason": "format", "request": request, "can_widen": False,
                                                  "parent": options["request"]})
        except LlmRequestError as exc:
            usage = getattr(exc, "usage", None)
            if usage is not None:
                record_usage(usage)
            if recheck is not None and context.recheck is not None:
                # A failed request still spent tokens; the recheck log must add up to its metrics.
                context.recheck.settle(recheck, [workspace.segments[pos].segment_id for pos in group], (),
                                       sum([*spent, *([usage] if usage else [])], TokenUsage()))
            hint = quota_hint(exc)
            if context.review_pool and (hint or auth_error(exc)):
                pool.halted = True
            if hint:
                limit_hit = True
                exc = LlmRequestError(hint, code="llm.quota_exhausted")
            if exc.code == "llm.length_truncated":
                truncations += 1
                truncated_tokens += usage.output_tokens if usage else 0
                # Scoped jobs have receipts for each successful child.
                scoped = context.review_scope is not None
                if not interrupted() and len(group) > 1 and (scoped or depth == 0 or (depth == 1 and len(group) > 8)):
                    half = len(group) // 2
                    # Restrict recovery traffic even on profiles with high concurrency.
                    stats["length_splits"] += 1
                    async with pool.retries if depth == 0 else nullcontext():
                        for part in (group[:half], group[half:]):
                            await attempt(part, brief, depth + 1, wider, "length_split", request, bare, recheck,
                                          followup=followup)
                    return
                single_limits += 1
                if len(group) == 1:
                    truncated = (group[0], request, wider, bare, followup)
                if not scoped or (single_limits >= 2 and not reviewed):
                    limit_hit = True
            if exc.code == "llm.content_filter" and wider:
                # The paragraphs already had a normal review that asked for this wider context.
                # Without it they cannot be judged, so they become gaps instead of looping.
                if context.on_context_unavailable is not None:
                    for pos in group:
                        context.on_context_unavailable(workspace.segments[pos].segment_id)
                    return
                errors.append(exc)
                failures.append(f"{workspace.segments[group[0]].segment_id}: {str(exc)[:200]}")
                return
            if exc.code == "llm.content_filter" and getattr(exc, "sent_alone", False):
                bare = True  # A second identical request would add no evidence.
            if exc.code == "llm.content_filter" and not interrupted() and (not bare or len(group) > 1):
                # Context paragraphs can trigger a block too. Narrow without context, and only
                # attribute a refusal to a paragraph sent entirely on its own.
                stats["filter_splits"] += 1
                half = len(group) // 2
                for part in ((group[:half], group[half:]) if half else (group,)):
                    await attempt(part, brief, depth, 0, "filter_split", request, True, recheck, followup=followup)
                return
            if exc.code == "llm.content_filter" and bare and len(group) == 1:
                refused_id = workspace.segments[group[0]].segment_id
                context.refused.add(refused_id)
                if context.on_refused is not None:
                    context.on_refused(refused_id)
            errors.append(exc)
            failures.append(f"{workspace.segments[group[0]].segment_id}: {str(exc)[:200]}")
        else:
            if context.newer_instructions():
                return
            if recheck is not None:
                # A stale proposal must not become pending and suppress its own replacement request.
                context.refresh()
                stale = {workspace.segments[pos].segment_id for pos in group
                         if not recheck.current(workspace, workspace.segments[pos].segment_id)}
                if stale:
                    result = replace(
                        result, cast=(), placements=tuple(p for p in result.placements if p.sid not in stale),
                        reviewed=tuple(sid for sid in result.reviewed if sid not in stale),
                        suggestions=tuple(r for r in result.suggestions if r.segment_id not in stale),
                        questions=tuple(r for r in result.questions if r.segment_id not in stale),
                        rejections=tuple(r for r in result.rejections if r.segment_id not in stale),
                        gaps={sid: why for sid, why in result.gaps.items() if sid not in stale},
                        more_context={sid: n for sid, n in result.more_context.items() if sid not in stale},
                    )
            if result.actions and context.save_uncertainties:
                questions = []
                for sid, action in result.actions.items():
                    if sid not in result.reviewed or action["action"] not in ("ask_user", "defer"):
                        continue
                    row = workspace.get(sid)
                    ask = action["action"] == "ask_user"
                    if ask and workspace.confirmed_name(row.book, action["term"]):
                        continue
                    questions.append(UncertaintyProposal(
                        sid, action["question"], " ".join(filter(None, (action["reason"], action["impact"] if ask else ""))),
                        evidence=action["evidence"], base=row.dst,
                        consistency=ask, term=action["term"] if ask else "",
                        candidates=(action["recommendation"],) if ask else (),
                    ))
                if questions:
                    doubts += context.save_uncertainties(tuple(questions))
            if result.cast and reviewer.save_cast:
                reviewer.save_cast(result.cast)
            if result.questions and context.save_uncertainties:
                doubts += context.save_uncertainties(tuple(
                    UncertaintyProposal(segment_id=q.segment_id, question=q.question, reason=q.reason,
                                        evidence=q.evidence, context_segment_id=q.context_segment_id,
                                        context_quote=q.context_quote)
                    for q in result.questions if not generic_uncertainty_reason(q.reason)
                ))
            dropped += result.dropped
            scoped = context.review_scope is not None
            # Retry once, and only the items this reply cannot prove it read; its valid findings are kept.
            gaps = [pos for pos in group if workspace.segments[pos].segment_id in result.format_gaps]
            # A length/filter split changes the logged reason, not the item's remaining retry allowance.
            retry_gaps = bool(gaps) and scoped and not followup and not interrupted()
            if result.format_issue and scoped:
                context.emit("metric", {f"review_format_{result.format_issue}": 1,
                                        **({"review_format_retries": 1} if retry_gaps else {})})
            evidence = [pos for pos in group if result.gaps.get(workspace.segments[pos].segment_id) == "evidence"]
            retry_evidence = bool(evidence) and scoped and not followup and not interrupted()
            unresolved.extend(sid for sid in result.unresolved
                              if not (retry_gaps and sid in result.format_gaps)
                              and not (retry_evidence and result.gaps.get(sid) == "evidence"))
            if result.format_gaps and not retry_gaps:
                # Unproven items become a failed range for retry_failed rather than extra agent rounds.
                errors.append(LlmRequestError("Invalid review reply: missing completion receipt", code="review.invalid_reply"))
                failures.append(f"{result.format_gaps[0]}: invalid review reply ({result.format_issue})")
            save_findings(result, recovery=followup)
            waiting = {problem.sid for problem in result.placements}
            record([sid for sid in result.reviewed if sid not in waiting])
            if waiting:
                remaining = result.placements
                select = [p for p in remaining if p.spans]
                # The review is complete. Resolve locations only, never ask for new edits.
                try:
                    if select and not followup and recheck is None and not interrupted():
                        ids = {p.sid for p in select}
                        positions_to_locate = [pos for pos in group if workspace.segments[pos].segment_id in ids]
                        lookup = {**options, "request": uuid.uuid4().hex[:12], "reason": "placement",
                                  "parent": request, "can_widen": False, "select": select}
                        selection = await reviewer.review(positions_to_locate, brief, charge, **lookup)
                        if not context.newer_instructions():
                            save_findings(selection, recovery=True)
                            remaining = tuple(p for p in remaining if not p.spans) + selection.placements
                except LlmRequestError as exc:
                    # A blocked location lookup does not invalidate the original receipt.
                    if getattr(exc, "usage", None) is not None:
                        charge(exc.usage)
                    if quota_hint(exc) or auth_error(exc):
                        pool.halted = True
                        errors.append(exc)
                finally:
                    if not context.newer_instructions():
                        if remaining and context.save_uncertainties:
                            doubts += context.save_uncertainties(_placement_questions(remaining))
                        record([sid for sid in result.reviewed if sid in waiting])
            if recheck is not None and context.recheck is not None:
                context.recheck.settle(recheck, [workspace.segments[pos].segment_id for pos in group], result.reviewed,
                                       sum(spent, TokenUsage()))
            if retry_gaps:
                stats["format_retries"] += 1
                prompt = _followup_brief(brief, _FORMAT_CORRECTION, gaps, workspace, suggestions)
                await attempt(gaps, prompt, depth, wider, "format", request, bare, recheck, followup=True)
            if retry_evidence:
                prompt = _followup_brief(brief, "只复核未能定位的依据，逐字引用对应原文或上下文。无法核实则不要猜测。",
                                         evidence, workspace, suggestions)
                await attempt(evidence, prompt, depth, wider, "evidence", request, bare, recheck, followup=True)
            if followup and (evidence or result.more_context):
                # The allowance belongs to the paragraph, not to the current tool invocation.
                # A failed evidence check is not a review receipt. Do not silently relay it to a new round.
                remaining_ids = [workspace.segments[pos].segment_id for pos in evidence] + list(result.more_context)
                if context.save_uncertainties:
                    doubts += context.save_uncertainties(tuple(
                        UncertaintyProposal(segment_id=sid, question="这一段是否需要修改？",
                                            reason="补查后仍缺少能核实的依据，请对照原文和上下文判断。")
                        for sid in remaining_ids
                    ))
                failures.append(f"{remaining_ids[0]}: 补查后仍缺少可靠依据")
                errors.append(LlmRequestError("补查后仍缺少可靠依据，请手动核对。", code="review.evidence_unresolved"))
            elif result.more_context and not interrupted():
                extra = [pos for pos in group if workspace.segments[pos].segment_id in result.more_context]
                if extra:
                    stats["context_requests"] += 1
                    stats["context_segments"] += len(extra)
                    prompt = _followup_brief(brief, "请根据补充的前后文独立核实未决问题。", extra, workspace, suggestions)
                    lookups.update(result.context_names)
                    inquiries.update({sid: a for sid, a in result.actions.items() if sid in result.more_context})
                    await attempt(extra, prompt, depth, max(width, *result.more_context.values()), "context", request,
                                  recheck=recheck, followup=True)
        emit("doing", {"what": "tool", "tool": call.name, "call_id": call.id, "done": reviewed, "total": len(positions)})

    async def run(group: Sequence[int], *, parent: str = "", wider: int = 0, bare: bool = False,
                  followup: bool = False) -> None:
        async with pool.gate:
            if interrupted():
                return
            context.refresh()
            # Read at launch so groups queued behind the gate follow names the user has confirmed since; a name
            # another group only suggested is never passed on as fact.
            book = workspace.books[workspace.segments[group[0]].book]
            launched = workspace.decisions
            recheck = None
            if context.recheck is not None:
                # The focus and the confirmed names below come from this one reading of the decisions.
                recheck = context.recheck.request([workspace.segments[pos].segment_id for pos in group])
                group = [pos for pos in group if workspace.segments[pos].segment_id in recheck.sent]
                if not group:
                    return
            names = "；".join(decision_lines(launched, book.work))
            await attempt(group, "\n".join(filter(None, [
                base_brief, recheck and f"工具专项：{recheck_focus(recheck.names)}",
                names and f"用户确认的译名：{names}", defaults,
                _FORMAT_CORRECTION if followup and not wider else "",
            ])), reason="single_retry" if parent else "", parent=parent, wider=wider, followup=followup,
                bare=bare or (len(group) == 1 and workspace.segments[group[0]].segment_id in context.isolated),
                recheck=recheck)
            if context.on_decisions_changed is not None:
                context.refresh()
                if workspace.decisions != launched:
                    context.on_decisions_changed([workspace.segments[pos].segment_id for pos in group], launched)

    width = call.arguments.get("context")
    width = width if type(width) is int and width > 0 else 0
    base_brief = "\n".join(f"{label}：{value}" for label, value in (
        ("本次用户要求", context.review_brief), ("工具专项", call.arguments.get("focus")),
        ("只保留的问题类别", ", ".join(issues)),
    ) if value)
    defaults = "\n".join(f"{label}：{value}" for label, value in (
        ("默认工作要求", context.instructions), ("默认审阅视角", context.identity),
    ) if value)
    if context.recheck is not None:
        # Keep the attempt ledger open until all sibling requests have settled, even on a local error.
        outcomes = await asyncio.gather(*(run(group) for group in groups), return_exceptions=True)
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
    else:
        await asyncio.gather(*(run(group) for group in groups))
    # A lone truncated passage gets one final attempt after the other receipts
    # are saved. Never replay a completed sibling or loop on a provider limit.
    if (context.review_scope is not None and truncated is not None
            and reviewed == len(positions) - 1 and reviewed > 0
            and len(errors) == 1 and errors[0].code == "llm.length_truncated" and not interrupted()):
        errors.pop()
        failures.pop()
        stats["single_retries"] += 1
        pos, parent, wider, bare, followup = truncated
        await run([pos], parent=parent, wider=wider, bare=bare, followup=followup)
    # Route quota and persistent truncation to the job even if a sibling failed first.
    errors.sort(key=lambda error: (not quota_hint(error), not auth_error(error), error.code != "llm.length_truncated"))
    by_issue = Counter(suggestion.issue for suggestion in suggestions)
    lines = [
        f"reviewed {reviewed}/{len(positions)} segments "
        f"({workspace.segments[positions[0]].segment_id} to {workspace.segments[positions[-1]].segment_id})",
        f"suggestions shown to the user: {len(suggestions)}"
        + (f" ({', '.join(f'{issue} {count}' for issue, count in by_issue.most_common())})" if by_issue else ""),
        "Findings are already saved. Do not resubmit them.",
        f"rejected by checks: {len(rejections)}",
        *([f"malformed findings dropped: {dropped}"] if dropped else []),
        *([f"Recheck only these unresolved IDs: {unresolved[:20]}"] if unresolved else []),
        *([f"context questions saved: {doubts}"] if doubts else []),
        *([f"repeated renames waiting for the user's one decision: {len(held)}; do not propose them again"] if held else []),
        *([f"not shown as edits (duplicates, superseded, rejected, or saved as a question): {len(repeated)}"] if repeated else []),
    ]
    if failures:
        lines.append(f"failed requests: {len(failures)}; first: {failures[0]}")
    name_counts = Counter(
        (item.segment_id.split("/", 1)[0], item.term, item.term_to) for item in suggestions
        if item.issue == "name" and item.term and item.term_to
    )
    for suggestion in sorted(suggestions, key=lambda item: workspace.position.get(item.segment_id, 0))[:50]:
        key = (suggestion.segment_id.split("/", 1)[0], suggestion.term, suggestion.term_to)
        count = name_counts.get(key, 1) if suggestion.issue == "name" else 1
        if count == 0:
            continue
        if count > 1:
            lines.append(f"{suggestion.segment_id} [name] {suggestion.term} → {suggestion.term_to} ×{count}")
            name_counts[key] = 0
        else:
            lines.append(f"{suggestion.segment_id} [{suggestion.issue}] {suggestion.reason[:120]}")
    return ToolOutcome(
        text="\n".join(lines)[:8000],
        summary=(f"{len(suggestions)}/{reviewed}" if reviewed == len(positions) else f"{reviewed}/{len(positions)}"),
        ok=reviewed == len(positions) and not failures,
        partial=0 < reviewed < len(positions),
        batch={"reviewed": reviewed, "total": len(positions), "failed": len(failures),
               "error": str(errors[0])[:300] if errors else "",
               "truncations": truncations, "truncated_output_tokens": truncated_tokens, **stats},
        proposals=tuple(suggestions),
        rejections=tuple(rejections),
    )


_EVIDENCE_GAPS = {
    "role_unsupported": "相邻原文不足以核实动作主体或承受者，请逐处核对",
    "gender_unsupported": "无法从本段原文或人物记录核实代词或称谓所指人物的性别",
    "deletion_unsupported": "删减所依据的引文与原文不符或不完整，请核对后决定",
    "name_ambiguous": "原文片段可能是谓词的一部分，尚不能确认是人名",
    "name_unsupported": "本段原文中没有理由所依据的名字",
    "name_mismatch": "改后的译名与声明的译名不一致",
    "name_collision": "改后两个人物可能变成同一个名字",
    "number_unsupported": "新数字在原文中没有对应",
}


def failed_identity_check(reason: str) -> bool:
    # Old sessions retain the rejection description but not the original issue tag.
    if reason == "无法从本段原文或人物记录核实代词所指人物的性别":
        return True
    return any(reason == message for tag, message in _EVIDENCE_GAPS.items()
               if tag.startswith(("name_", "number_", "gender_", "deletion_", "role_")))


def _change_question(suggestion: ReviewSuggestion) -> str:
    if suggestion.term and suggestion.term_to:
        return f"{suggestion.term} → {suggestion.term_to}"
    before, after = suggestion.original_dst, suggestion.suggested_dst
    start = next((i for i, (a, b) in enumerate(zip(before, after)) if a != b), min(len(before), len(after)))
    end = 0
    while end < min(len(before), len(after)) - start and before[-1 - end] == after[-1 - end]:
        end += 1
    return f"{before[start:len(before) - end]} → {after[start:len(after) - end]}"


def _review_groups(
    workspace: Workspace, positions: Sequence[int], size: int, *, contiguous: bool, isolated: frozenset[str] = frozenset(),
) -> list[list[int]]:
    # On resume, distant gaps have different surrounding scenes. Group by actual
    # position rather than numeric IDs, which can be sparse in EPUB files.
    groups: list[list[int]] = []
    latest: dict[str, list[int]] = {}
    for position in positions:
        segment = workspace.segments[position]
        if segment.segment_id in isolated:
            groups.append([position])
            latest.pop(segment.book, None)
            continue
        group = latest.get(segment.book)
        if not group or len(group) >= size or (contiguous and (
            position != group[-1] + 1 or workspace.segments[group[-1]].chapter != segment.chapter
        )):
            group = latest[segment.book] = []
            groups.append(group)
        group.append(position)
    return groups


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
    "Saved",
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
