from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence

from transoria.domain import Language
from transoria.llm.client import ChatResponse, LlmRequestError
from transoria.llm.config import ModelConfig, ProviderFormat
from transoria.llm.tools import ChatMessage, ToolCall
from transoria.llm.usage import TokenUsage
from transoria.prompts import PromptKind, PromptPreset, default_preset
from transoria.workflows.assistant import session as agent_session
from transoria.llm.context_window import DEFAULT_CONTEXT_WINDOW
from transoria.workflows.assistant.job import JobState, build_job, run_job
from transoria.workflows.assistant.prompt import DEFAULT_INSTRUCTIONS, build_agent_review_prompt, build_system_prompt
from transoria.workflows.assistant.session import Reviewer, Saved, TurnContext, compact_tool_results, run_turn
from transoria.workflows.assistant.workspace import BookInfo, Workspace
from transoria.workflows.translation.review import ReviewSuggestion, build_review_system_prompt
from transoria.workflows.translation.review_batch import ReviewBatchOutcome


MODEL = ModelConfig(id="m", display_name="m", provider_format=ProviderFormat.OPENAI, base_url="http://x", model_id="m")


def _index(count: int) -> Workspace:
    items = [{"segment_id": f"0:{n}", "src": f"원문 {n}", "dst": f"译文 {n}"} for n in range(count)]
    book = BookInfo("1", "book", "task", Language.KOREAN, Language.CHINESE_SIMPLIFIED)
    return Workspace.build([(book, items)])


class ScriptedClient:
    def __init__(self, *responses: ChatResponse) -> None:
        self.responses = list(responses)
        self.requests = []

    async def chat(self, request):
        self.requests.append(request)
        return self.responses.pop(0)


def _batch_call(**arguments) -> ChatResponse:
    return ChatResponse(
        content="",
        usage=TokenUsage(),
        tool_calls=(ToolCall(id="b1", name="batch_review", arguments=arguments),),
    )


def _turn(
    index: Workspace,
    client: ScriptedClient,
    reviewer: Reviewer | None,
    rejected: frozenset[str] = frozenset(),
    history: Sequence[ChatMessage] = (),
    context_tokens: int = 0,
):
    events: list[tuple[str, dict]] = []
    saved: list[str] = []
    rewritten: list[list[ChatMessage]] = []

    def save(items: Sequence[ReviewSuggestion]) -> Saved:
        saved.extend(item.segment_id for item in items if item.segment_id not in rejected)
        return Saved(pending=tuple(item for item in items if item.segment_id not in rejected),
                     skipped=tuple(item for item in items if item.segment_id in rejected))

    asyncio.run(
        run_turn(
            TurnContext(
                client=client,
                model=MODEL,
                workspace=index,
                emit=lambda kind, data: events.append((kind, dict(data))),
                save=save,
                should_stop=lambda: False,
                reviewer=reviewer,
            ),
            history=history,
            user_text="查全书",
            record=lambda message: None,
            rewrite=lambda messages: rewritten.append(list(messages)),
            context_tokens=context_tokens,
        )
    )
    return events, saved, rewritten


def test_batch_review_runs_groups_reports_progress_and_saves(monkeypatch) -> None:
    monkeypatch.setattr(agent_session, "REVIEW_GROUP", 2)
    index = _index(5)
    seen: list[list[int]] = []

    async def review(positions: Sequence[int], brief: str, on_usage, **_options) -> ReviewBatchOutcome:
        seen.append(list(positions))
        if positions[0] == 2:
            raise LlmRequestError("boom")
        segment = index.segments[positions[0]]
        on_usage(TokenUsage(input_tokens=10, output_tokens=2))
        return ReviewBatchOutcome(
            reviewed=(segment.segment_id,),
            suggestions=(ReviewSuggestion(segment.segment_id, segment.dst, "改", "typo", "错字"),),
            rejections=(),
            usage=TokenUsage(input_tokens=10, output_tokens=2),
        )

    client = ScriptedClient(
        _batch_call(start_id="1/0:0", end_id="1/0:4"),
        ChatResponse(content="查完了", usage=TokenUsage()),
    )
    events, saved, _rewritten = _turn(index, client, Reviewer(review=review, concurrency=2))

    assert sorted(seen) == [[0, 1], [2, 3], [4]]
    assert sorted(saved) == ["1/0:0", "1/0:4"]
    progress = [data for kind, data in events if kind == "doing" and "total" in data]
    assert progress[-1] == {"what": "tool", "tool": "batch_review", "call_id": "b1", "done": 2, "total": 5}
    assert sum(data["input_tokens"] for kind, data in events if kind == "usage") == 20
    tool = next(data for kind, data in events if kind == "tool")
    assert tool["summary"] == "2/5" and not tool["ok"] and tool["partial"] and tool["proposed"] == 2
    result = client.requests[1].history[-1].content
    assert "reviewed 2/5 segments (1/0:0 to 1/0:4)" in result
    assert "suggestions shown to the user: 2 (typo 2)" in result
    assert "failed requests: 1; first: 1/0:2: boom" in result


def test_steering_in_batch_preserves_completed_groups_and_updates_remaining_brief(monkeypatch):
    monkeypatch.setattr(agent_session, "REVIEW_GROUP", 1)
    workspace = _index(3)
    job = build_job(workspace, goal="校对全书")
    updates = ()
    requests = []
    saved = []
    batch = _batch_call(start_id="1/0:0", end_id="1/0:2")

    async def review(positions, brief, on_usage, **_options):
        nonlocal updates
        pos = positions[0]
        requests.append((pos, brief))
        if len(requests) == 2:
            updates = ((9, "只查性别"),)
        sid = workspace.segments[pos].segment_id
        suggestion = ReviewSuggestion(sid, "前", "后", "gender", str(len(requests)))
        return ReviewBatchOutcome((sid,), (suggestion,), (), TokenUsage())

    context = TurnContext(ScriptedClient(batch, batch, ChatResponse(content="完成", usage=TokenUsage())),
                          MODEL, workspace, lambda *_: None, lambda rows: saved.extend(rows) or Saved(pending=tuple(rows)),
                          lambda: False, Reviewer(review, 1), steering=lambda: updates)
    asyncio.run(run_job(job, context, persist_job=lambda _: None))
    assert [(pos, "只查性别" in brief) for pos, brief in requests] == [(0, False), (1, False), (1, True), (2, True)]
    assert [s.reason for s in saved] == ["1", "3", "4"]
    assert job.coverage.summary()["reviewed_total"] == 3


def test_restart_in_parallel_batch_only_reviews_unfinished_segments(monkeypatch) -> None:
    monkeypatch.setattr(agent_session, "REVIEW_GROUP", 2)
    workspace = _index(5)
    goal = "校对全书，只查人称性别，保留原来的文风。"
    job = build_job(workspace, goal=goal)
    payload = ""
    saved = []
    remaining = []
    batch = _batch_call(start_id="1/0:0", end_id="1/0:4")

    def persist(state):
        nonlocal payload
        payload = json.dumps(state.to_dict())

    async def interrupt():
        blocked = asyncio.Event()

        async def review(positions, brief, on_usage, **_options):
            if positions[0] != 0:
                blocked.set()
                await asyncio.Event().wait()
            ids = tuple(workspace.segments[pos].segment_id for pos in positions)
            return ReviewBatchOutcome(ids, (ReviewSuggestion(ids[0], "旧", "新", "typo", "错字"),), (), TokenUsage())

        context = TurnContext(ScriptedClient(batch), MODEL, workspace, lambda *_: None,
                              lambda rows: saved.extend(rows) or Saved(pending=tuple(rows)), lambda: False, Reviewer(review, 2))
        task = asyncio.create_task(run_job(job, context, persist_job=persist))
        await asyncio.wait_for(blocked.wait(), timeout=2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(interrupt())
    restarted = JobState.from_dict(json.loads(payload))
    assert restarted.recover_after_restart()
    assert restarted.coverage.reviewed_for(job.focus, "1") == {"1/0:0", "1/0:1"}
    assert len(saved) == restarted.units[0].proposals == 1

    async def review_rest(positions, brief, on_usage, **_options):
        assert f"本次用户要求：{goal}" in brief
        remaining.extend(positions)
        return ReviewBatchOutcome(tuple(workspace.segments[p].segment_id for p in positions), (), (), TokenUsage())

    # Even if the main model asks for the entire old range twice, paid review only sees the holes.
    resumed = TurnContext(ScriptedClient(batch, batch, ChatResponse(content="OK", usage=TokenUsage())), MODEL,
                          workspace, lambda *_: None, lambda _: [], lambda: False, Reviewer(review_rest))
    asyncio.run(run_job(restarted, resumed, persist_job=persist))
    assert remaining == [2, 3, 4]
    assert restarted.status == "completed" and restarted.coverage.summary()["reviewed_total"] == 5


def test_batch_review_without_review_model_is_an_error() -> None:
    client = ScriptedClient(_batch_call(start_id="1/0:0"), ChatResponse(content="好", usage=TokenUsage()))
    events, _saved, _rewritten = _turn(_index(2), client, None)

    tool = next(data for kind, data in events if kind == "tool")
    assert not tool["ok"] and "batch review is unavailable" in client.requests[1].history[-1].content


def test_compaction_stubs_oldest_results_and_keeps_recent(monkeypatch) -> None:
    monkeypatch.setattr(agent_session, "TOOL_RESULT_BUDGET", 1000)
    monkeypatch.setattr(agent_session, "KEEP_RECENT_RESULTS", 2)
    messages = [ChatMessage(role="user", content="x")] + [
        ChatMessage(role="tool", content=str(n) * 300, tool_call_id=f"c{n}", tool_name="search") for n in range(5)
    ]

    compacted = compact_tool_results(messages)

    assert [message.content == agent_session.OMITTED_RESULT for message in compacted[1:]] == [
        True, True, True, False, False,
    ]
    assert compact_tool_results(messages[:3]) == tuple(messages[:3])
    assert messages[1].content == "0" * 300


def test_instructions_replace_the_default_in_the_system_prompt() -> None:
    assert build_system_prompt(books=2, tables=1, instructions="  ").endswith(f"工作要求：\n{DEFAULT_INSTRUCTIONS}")
    custom = build_system_prompt(books=2, tables=1, instructions="민지 是女性\n")
    assert custom.endswith("工作要求：\n민지 是女性") and "2 本书、1 张表" in custom
    assert "身份：" not in custom


def test_identity_comes_after_the_core_and_before_the_instructions() -> None:
    prompt = build_system_prompt(books=1, tables=0, instructions="只看对白", identity=" 韩中译者，熟悉本作 \n")
    core, user = prompt.split("事实以文本证据为准，修改由用户决定。")
    assert "overview" in core and "韩中译者" not in core
    assert user == "\n\n身份：\n韩中译者，熟悉本作\n\n工作要求：\n只看对白"


def test_agent_scopes_review_presets_without_changing_standalone_review():
    langs = dict(source_language=Language.KOREAN, target_language=Language.CHINESE_SIMPLIFIED)
    builtin = default_preset(PromptKind.TRANSLATION_REVIEW)
    general = build_review_system_prompt(builtin, **langs)
    agent = build_agent_review_prompt(builtin, **langs)
    assert "重点检查：" in general and "重点检查：" not in agent
    assert "只指定优先项" in agent and "建议、存疑和总结都限于该专项" in agent
    preset = PromptPreset("custom", "人物", PromptKind.TRANSLATION_REVIEW, "核对 {target_language} 中的人物关系。")
    custom = build_agent_review_prompt(preset, **langs)
    assert "在当前任务范围内适用" in custom and "中的人物关系。" in custom and "{target_language}" not in custom
    assert "Output format:" in custom


def test_job_issue_scope_keeps_only_requested_kinds_from_direct_edits() -> None:
    index = _index(2)
    edits = [{"segment_id": "1/0:0", "old": "译文", "new": "她", "issue": "gender", "reason": "女性"},
             {"segment_id": "1/0:1", "old": "译文", "new": "原文", "issue": "mistranslation", "reason": "无关"}]
    client = ScriptedClient(_calls(("propose_edits", {"edits": edits})),
                            _calls(("record_uncertainty", {"segment_id": "1/0:1", "question": "?", "issue": "typo"})),
                            ChatResponse(content="完成", usage=TokenUsage()))
    saved, doubts = [], []
    context = TurnContext(client=client, model=MODEL, workspace=index, emit=lambda *_: None,
                          save=lambda items: saved.extend(items) or Saved(pending=tuple(items)), should_stop=lambda: False,
                          save_uncertainties=lambda items: doubts.extend(items) or len(items), issues=("gender", "pronoun"))
    asyncio.run(run_turn(context, history=(), user_text="只查性别", record=lambda _: None, rewrite=lambda _: None))
    assert [item.segment_id for item in saved] == ["1/0:0"] and not doubts
    assert any("Only these issue kinds are in scope: gender, pronoun" in (m.content or "") for m in client.requests[2].history)


def _calls(*calls: tuple[str, dict]) -> ChatResponse:
    return ChatResponse(
        content="",
        usage=TokenUsage(),
        tool_calls=tuple(ToolCall(id=f"c{n}", name=name, arguments=args) for n, (name, args) in enumerate(calls)),
    )


def test_ask_user_ends_the_turn_and_note_is_shown() -> None:
    client = ScriptedClient(
        _calls(
            ("propose_note", {"text": "민지 称主角为前辈"}),
            ("ask_user", {"question": "统一成哪个？", "options": ["李治雄", "李智雄", "", "x", "y"]}),
            ("batch_review", {"segment_ids": ["1/0:0"]}),
        ),
        ChatResponse(content="不该被调用", usage=TokenUsage()),
    )

    events, _saved, _rewritten = _turn(_index(2), client, None)

    assert len(client.requests) == 1
    assert ("note", {"text": "민지 称主角为前辈"}) in events
    assert ("ask", {"question": "统一成哪个？", "options": ["李治雄", "李智雄", "x"]}) in events
    assert events[-1][0] == "tool"


def test_edits_rejected_before_are_not_shown_and_the_model_is_told() -> None:
    client = ScriptedClient(
        _calls(
            (
                "propose_edits",
                {
                    "edits": [
                        {"segment_id": "1/0:0", "old": "译文", "new": "改文", "issue": "other", "reason": "x"},
                        {"segment_id": "1/0:1", "old": "译文", "new": "改文", "issue": "other", "reason": "x"},
                    ]
                },
            )
        ),
        ChatResponse(content="好", usage=TokenUsage()),
    )

    events, saved, _rewritten = _turn(_index(2), client, None, rejected=frozenset({"1/0:1"}))

    assert saved == ["1/0:0"]
    tool = next(data for kind, data in events if kind == "tool")
    assert tool["proposed"] == 1
    assert "skipped (duplicate, superseded or previously rejected): 1" in client.requests[1].history[-1].content


def test_reasoning_is_shown_before_the_answer() -> None:
    client = ScriptedClient(ChatResponse(content="<think>先查名字</think>\n好的。", usage=TokenUsage()))
    events, _saved, _rewritten = _turn(_index(1), client, None)

    assert [kind for kind, _data in events if kind in {"thinking", "assistant"}] == ["thinking", "assistant"]
    assert ("thinking", {"text": "先查名字"}) in events and ("assistant", {"text": "好的。"}) in events
    assert agent_session.split_reasoning("原生思考", "答案") == ("原生思考", "答案")


def test_plan_is_shown_and_counts_done_steps() -> None:
    client = ScriptedClient(
        _calls(("update_plan", {"steps": [{"text": "书 1", "status": "done"}, {"text": "书 2", "status": "odd"}]})),
        ChatResponse(content="好", usage=TokenUsage()),
    )

    events, _saved, _rewritten = _turn(_index(1), client, None)

    assert ("plan", {"steps": [{"text": "书 1", "status": "done"}, {"text": "书 2", "status": "pending"}]}) in events
    assert next(data for kind, data in events if kind == "tool")["summary"] == "1/2"


def _old_turn() -> list[ChatMessage]:
    return [ChatMessage(role="user", content="先查名字"), ChatMessage(role="assistant", content="查完了")]


def test_a_full_context_is_summarised_before_the_next_request() -> None:
    client = ScriptedClient(
        ChatResponse(content="摘要：名字已查完", usage=TokenUsage(input_tokens=500)),
        ChatResponse(content="继续", usage=TokenUsage(input_tokens=900)),
    )

    events, _saved, rewritten = _turn(_index(1), client, None, history=_old_turn(), context_tokens=agent_session.compact_threshold(DEFAULT_CONTEXT_WINDOW) + 1)

    assert client.requests[0].user_prompt.startswith("把到目前为止的对话压缩成一份交接摘要") and not client.requests[0].tools
    assert [message.content for message in client.requests[0].history] == ["先查名字", "查完了"]
    after = client.requests[1].history
    assert after[0].content == f"{agent_session.SUMMARY_LEAD}\n摘要：名字已查完" and after[-1].content == "查全书"
    assert [message.content for message in rewritten[0]] == [message.content for message in after]
    assert ("compacted", {"summary": "摘要：名字已查完", "tokens": agent_session.compact_threshold(DEFAULT_CONTEXT_WINDOW) + 1}) in events
    assert [data["context_tokens"] for kind, data in events if kind == "usage" and "context_tokens" in data] == [900]


def test_compaction_needs_an_earlier_turn() -> None:
    client = ScriptedClient(ChatResponse(content="好", usage=TokenUsage()))

    events, _saved, rewritten = _turn(_index(1), client, None, context_tokens=agent_session.compact_threshold(DEFAULT_CONTEXT_WINDOW) + 1)

    assert len(client.requests) == 1 and not rewritten
    assert not [kind for kind, _data in events if kind == "compacted"]


def test_summary_request_flattens_tool_traffic() -> None:
    call = ToolCall(id="c1", name="search", arguments={"query": "민지"})
    flat = agent_session._without_tool_calls(
        [
            ChatMessage(role="user", content="查"),
            ChatMessage(role="assistant", content="", tool_calls=(call,)),
            ChatMessage(role="tool", content="total 3", tool_call_id="c1", tool_name="search"),
        ]
    )

    assert [message.role for message in flat] == ["user", "assistant", "user", "assistant"]
    assert flat[1].content == '[call search] {"query": "민지"}' and flat[2].content == "[search result]\ntotal 3"


def test_resume_legacy_truncation_before_pending_range_keeps_saved_coverage():
    workspace = _index(6)
    job = build_job(workspace, goal="只查性别", issues=["gender"],
                    ranges=[{"start_id": "1/0:0", "end_id": "1/0:2"}, {"start_id": "1/0:4", "end_id": "1/0:5"}])
    job.status = "paused"
    job.units[0].status = "failed"
    job.units[0].error = "Provider returned finish_reason='length' for model 'old'."
    job.coverage.record("review", ["1/0:0", "1/0:2", "1/0:4"], job.focus)
    calls = []

    async def review(positions, brief, on_usage, **options):
        assert "只查性别" in brief and options["issues"] == ("gender",)
        calls.extend(positions)
        return ReviewBatchOutcome(tuple(workspace.segments[pos].segment_id for pos in positions), (), (), TokenUsage())

    context = TurnContext(ScriptedClient(), MODEL, workspace, lambda *_: None, lambda _: [], lambda: False, Reviewer(review))
    asyncio.run(run_job(job, context, persist_job=lambda _: None))
    assert calls == [1, 5]
    assert job.status == "completed" and job.coverage.summary()["reviewed_total"] == 5


def test_review_norms_reach_both_agents_without_naming_a_language():
    from transoria.workflows.assistant.prompt import _EVIDENCE_RULE

    agent = build_agent_review_prompt(
        default_preset(PromptKind.TRANSLATION_REVIEW), source_language=Language.JAPANESE, target_language=Language.ENGLISH)
    assert _EVIDENCE_RULE in agent and _EVIDENCE_RULE in build_system_prompt(books=1, tables=0)
    assert not any("\uac00" <= char <= "\ud7a3" or "\u3041" <= char <= "\u30ff" for char in _EVIDENCE_RULE)
    assert not any(name in _EVIDENCE_RULE for name in ("韩语", "日语", "中文", "汉语"))
