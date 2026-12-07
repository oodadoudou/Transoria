from __future__ import annotations

import asyncio
from collections.abc import Sequence

from transoria.domain import Language
from transoria.llm.client import ChatResponse, LlmRequestError
from transoria.llm.config import ModelConfig, ProviderFormat
from transoria.llm.tools import ChatMessage, ToolCall
from transoria.llm.usage import TokenUsage
from transoria.workflows.translation import agent_session
from transoria.workflows.translation.agent_session import Reviewer, compact_tool_results, run_turn
from transoria.workflows.translation.agent_tools import BookIndex
from transoria.workflows.translation.review import ReviewSuggestion
from transoria.workflows.translation.review_batch import ReviewBatchOutcome


def _index(count: int) -> BookIndex:
    items = [{"segment_id": f"0:{n}", "src": f"원문 {n}", "dst": f"译文 {n}"} for n in range(count)]
    return BookIndex.from_snapshot(
        items, [], source_language=Language.KOREAN, target_language=Language.CHINESE_SIMPLIFIED
    )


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


def _turn(index: BookIndex, client: ScriptedClient, reviewer: Reviewer | None, rejected: frozenset[str] = frozenset()):
    events: list[tuple[str, dict]] = []
    saved: list[str] = []

    def save(items: Sequence[ReviewSuggestion]) -> list[ReviewSuggestion]:
        saved.extend(item.segment_id for item in items if item.segment_id not in rejected)
        return [item for item in items if item.segment_id in rejected]

    asyncio.run(
        run_turn(
            client=client,
            model=ModelConfig(
                id="m", display_name="m", provider_format=ProviderFormat.OPENAI, base_url="http://x", model_id="m"
            ),
            index=index,
            history=(),
            user_text="查全书",
            record=lambda message: None,
            emit=lambda kind, data: events.append((kind, dict(data))),
            save_suggestions=save,
            should_stop=lambda: False,
            reviewer=reviewer,
        )
    )
    return events, saved


def test_batch_review_runs_groups_reports_progress_and_saves(monkeypatch) -> None:
    monkeypatch.setattr(agent_session, "REVIEW_GROUP", 2)
    index = _index(5)
    seen: list[list[int]] = []

    async def review(positions: Sequence[int]) -> ReviewBatchOutcome:
        seen.append(list(positions))
        if positions[0] == 2:
            raise LlmRequestError("boom")
        segment = index.segments[positions[0]]
        return ReviewBatchOutcome(
            reviewed=(segment.segment_id,),
            suggestions=(ReviewSuggestion(segment.segment_id, segment.dst, "改", "typo", "错字"),),
            rejections=(),
            usage=TokenUsage(input_tokens=10, output_tokens=2),
        )

    client = ScriptedClient(
        _batch_call(start_id="0:0", end_id="0:4"),
        ChatResponse(content="查完了", usage=TokenUsage()),
    )
    events, saved = _turn(index, client, Reviewer(review=review, concurrency=2))

    assert sorted(seen) == [[0, 1], [2, 3], [4]]
    assert sorted(saved) == ["0:0", "0:4"]
    progress = [data for kind, data in events if kind == "doing" and "total" in data]
    assert progress[-1] == {"what": "tool", "tool": "batch_review", "done": 5, "total": 5}
    assert sum(data["input_tokens"] for kind, data in events if kind == "usage") == 20
    tool = next(data for kind, data in events if kind == "tool")
    assert tool["summary"] == "2/3" and tool["ok"] and sorted(tool["proposed"]) == ["0:0", "0:4"]
    result = client.requests[1].history[-1].content
    assert "reviewed 3/5 segments (0:0 to 0:4)" in result
    assert "suggestions shown to the user: 2 (typo 2)" in result
    assert "failed requests: 1; first: 0:2: boom" in result


def test_batch_review_without_review_model_is_an_error() -> None:
    client = ScriptedClient(_batch_call(start_id="0:0"), ChatResponse(content="好", usage=TokenUsage()))
    events, _saved = _turn(_index(2), client, None)

    tool = next(data for kind, data in events if kind == "tool")
    assert not tool["ok"] and "no review model" in client.requests[1].history[-1].content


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


def test_user_notes_are_added_to_the_system_prompt() -> None:
    index = _index(3)

    assert "用户的校对要求" not in agent_session.build_agent_system_prompt(index, "  ")
    assert agent_session.build_agent_system_prompt(index, "민지 是女性\n").endswith("用户的校对要求：\n민지 是女性")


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
        ),
        ChatResponse(content="不该被调用", usage=TokenUsage()),
    )

    events, _saved = _turn(_index(2), client, None)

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
                        {"segment_id": "0:0", "old": "译文", "new": "改文", "issue": "other", "reason": "x"},
                        {"segment_id": "0:1", "old": "译文", "new": "改文", "issue": "other", "reason": "x"},
                    ]
                },
            )
        ),
        ChatResponse(content="好", usage=TokenUsage()),
    )

    events, saved = _turn(_index(2), client, None, rejected=frozenset({"0:1"}))

    assert saved == ["0:0"]
    tool = next(data for kind, data in events if kind == "tool")
    assert tool["proposed"] == ["0:0"]
    assert "rejected a similar edit of these segments before: 0:1" in client.requests[1].history[-1].content


def test_reasoning_is_shown_before_the_answer() -> None:
    client = ScriptedClient(ChatResponse(content="<think>先查名字</think>\n好的。", usage=TokenUsage()))
    events, _saved = _turn(_index(1), client, None)

    assert [kind for kind, _data in events if kind in {"thinking", "assistant"}] == ["thinking", "assistant"]
    assert ("thinking", {"text": "先查名字"}) in events and ("assistant", {"text": "好的。"}) in events
    assert agent_session.split_reasoning("原生思考", "答案") == ("原生思考", "答案")
