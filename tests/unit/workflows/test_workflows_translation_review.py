from __future__ import annotations

import json

import pytest

from transoria.domain import Language
from transoria.prompts import PromptKind, default_preset
from transoria.workflows.translation.review import (
    GlossaryTerm,
    ReviewItem,
    ReviewProposal,
    ReviewRejection,
    ReviewSuggestion,
    apply_fragment,
    build_review_system_prompt,
    build_review_user_prompt,
    gate_proposal,
    parse_review_reply,
)
from transoria.workflows.translation.rules import Glossary, GlossaryEntry

_KO, _ZH = Language.KOREAN, Language.CHINESE_SIMPLIFIED


def _gate(proposal: ReviewProposal, item: ReviewItem, glossary: list[GlossaryTerm] | None = None):
    return gate_proposal(proposal, item, glossary=glossary or [], source_language=_KO, target_language=_ZH)


def test_prompts_carry_the_format_glossary_and_read_only_context() -> None:
    system = build_review_system_prompt(
        default_preset(PromptKind.TRANSLATION_REVIEW), source_language=_KO, target_language=_ZH
    )
    user = build_review_user_prompt(
        [ReviewItem("0:2", "그녀가 웃었다.", "他笑了。")],
        context=[ReviewItem("0:1", "민지가 들어왔다.", "敏智进来了。")],
        glossary=[GlossaryTerm("민지", "敏智", "female")],
    )

    assert '"issue"' in system and "gender" in system and '"old"' in system
    assert user.index("[Glossary]") < user.index("[Context]") < user.index("[Review]")
    assert "민지 -> 敏智 (female)" in user
    assert '"id": "0:2"' in user


def test_reply_parsing_keeps_known_ids_and_normalises_issues() -> None:
    raw = """```jsonl
{"id": "0:2", "old": "他", "new": "她", "issue": "Gender", "reason": "敏智是女性"}
{"id": "9:9", "old": "x", "new": "y", "issue": "name"}
{"id": "0:3", "dst": "我走了。", "issue": "tone", "reason": ""}
not json
```"""

    proposals = parse_review_reply(raw, items={"0:2": "他笑了。", "0:3": "你走了。"})

    assert [(p.segment_id, p.dst, p.issue) for p in proposals] == [
        ("0:2", "她笑了。", "gender"),
        ("0:3", "我走了。", "other"),
    ]


def test_reply_fragments_combine_and_unplaced_ones_are_rejected() -> None:
    raw = "\n".join(
        [
            '{"id": "0:2", "old": "他笑", "new": "她笑", "issue": "gender", "reason": "女性"}',
            '{"id": "0:2", "old": "走了", "new": "离开了", "issue": "other", "reason": "原文"}',
            '{"id": "0:3", "old": "不存在", "new": "x", "issue": "name", "reason": ""}',
            '{"id": "0:4", "old": "他", "new": "她", "issue": "gender", "reason": ""}',
        ]
    )
    items = {"0:2": "他笑着走了。", "0:3": "你走了。", "0:4": "他看着他。"}

    proposals = {p.segment_id: p for p in parse_review_reply(raw, items=items)}

    assert proposals["0:2"].dst == "她笑着离开了。" and proposals["0:2"].reason == "女性；原文"
    assert proposals["0:3"].unplaced == "不存在" and proposals["0:4"].unplaced == "他"
    outcome = _gate(proposals["0:4"], ReviewItem("0:4", "그녀가 그를 봤다.", "他看着他。"))
    assert isinstance(outcome, ReviewRejection) and outcome.failed == ("fragment_not_found",)


def test_apply_fragment_needs_exactly_one_match() -> None:
    assert apply_fragment("他看着她。", "她", "他") == "他看着他。"
    with pytest.raises(ValueError, match="fragment_ambiguous"):
        apply_fragment("他看着他。", "他", "她")
    with pytest.raises(ValueError, match="fragment_not_found"):
        apply_fragment("他看着他。", "", "她")


def test_gate_accepts_a_clean_fix() -> None:
    item = ReviewItem("0:2", "그녀가 웃었다.", "他笑了。")

    outcome = _gate(ReviewProposal("0:2", "她笑了。", "gender", "敏智是女性"), item)

    assert outcome == ReviewSuggestion("0:2", "他笑了。", "她笑了。", "gender", "敏智是女性")


def test_gate_drops_unchanged_and_rejects_unsafe_fixes() -> None:
    item = ReviewItem("0:2", "그녀가 웃었다.", "他笑了。")
    two_lines = ReviewItem("0:4", "첫 줄\n둘째 줄", "第一行\n第二行")
    named = ReviewItem("0:5", "민지가 웃었다.", "敏智笑了。")

    assert _gate(ReviewProposal("0:2", "他笑了。 ", "other", ""), item) is None
    residue = _gate(ReviewProposal("0:2", "그녀가 笑了。", "residue", "主语"), item)
    assert residue == ReviewRejection(
        ReviewSuggestion("0:2", "他笑了。", "그녀가 笑了。", "residue", "主语"), ("source_residue",)
    )
    split = _gate(ReviewProposal("0:4", "第一行第二行", "other", ""), two_lines)
    assert isinstance(split, ReviewRejection) and split.failed == ("line_count",)
    dropped = _gate(ReviewProposal("0:5", "民智笑了。", "name", ""), named, [GlossaryTerm("민지", "敏智")])
    assert isinstance(dropped, ReviewRejection)
    assert dropped.failed == ("glossary_dropped",) and dropped.dropped_term == "敏智"
    assert dropped.to_dict()["suggested_dst"] == "民智笑了。"


def test_review_does_not_add_a_second_translation_of_the_same_sentence() -> None:
    original = "她推开了门。小林看着陈明手中的车票，终于明白了他为什么要走。"
    repeated = "小林看着明手中的车票，终于明白了他为什么要走。"
    source = "그녀가 문을 열었다. 차표를 보고서야 떠나는 이유를 알았다."
    item = ReviewItem("0:5", source, original)
    for extra in (original.split("。")[1] + "。", repeated, repeated.replace("，", "、")):
        result = _gate(ReviewProposal(item.segment_id, original + extra, "omission", "遗漏动作"), item)
        assert isinstance(result, ReviewRejection) and result.failed == ("duplicate_translation",)


def test_review_keeps_genuine_omissions_refrains_and_edits_to_existing_repetition() -> None:
    line = "她再次举起了手中的那张车票。"
    for src, old, new in [
        ("그녀는 차표를 들었다. 그리고 창밖을 봤다.", line, line + "她随后望向窗外。"),
        ("그녀는 다시 차표를 들었다. 그녀는 다시 차표를 들었다.", line, line * 2),
        ("이미 말했는데 아직도 믿지 않았다.", line * 2, line * 2 + "对方仍然没有相信。"),
        ("그녀가 차표를 들었다.", line, line.replace("她再次", "她终于")),
    ]:
        result = _gate(ReviewProposal("0:5", new, "omission", "对照原文"), ReviewItem("0:5", src, old))
        assert isinstance(result, ReviewSuggestion)


def _name(dst: str, suggested: str, term: str, term_to: str) -> ReviewProposal:
    return ReviewProposal("0:1", suggested, "name", "译名", term=term, term_to=term_to)


@pytest.mark.parametrize(
    ("src", "dst", "suggested", "term", "term_to", "failed"),
    [
        # The cited spelling is not in this paragraph's source.
        ("헤이드가 말했다.", "海德说。", "哈罗德说。", "헤럴드", "哈罗德", ("name_unsupported",)),
        # Without a source, a source-script name cannot be verified.
        ("", "海德说。", "哈罗德说。", "헤럴드", "哈罗德", ("name_unsupported",)),
        # Both people are named; the edit merges them into one.
        ("헤럴드가 떠나고 헤이드가 왔다.", "哈罗德走了，海德来了。", "哈罗德走了，哈罗德来了。", "헤럴드", "哈罗德",
         ("name_collision",)),
        ("", "哈罗德走了，海德来了。", "哈罗德走了，哈罗德来了。", "海德", "哈罗德", ("name_collision",)),
    ],
)
def test_name_fix_requires_its_own_source_mention(src, dst, suggested, term, term_to, failed) -> None:
    outcome = _gate(_name(dst, suggested, term, term_to), ReviewItem("0:1", src, dst))

    assert isinstance(outcome, ReviewRejection)
    assert outcome.failed == failed


@pytest.mark.parametrize(
    ("src", "dst", "suggested", "term", "term_to"),
    [
        ("헤럴드가 말했다.", "海德说。", "哈罗德说。", "헤럴드", "哈罗德"),
        ("선… 생, 님!", "老… 师！", "先… 生！", "선생님", "先生"),
        ("", "海德说。", "哈罗德说。", "海德", "哈罗德"),
        ("헤럴드가 떠나고 헤럴드가 왔다.", "哈罗德走了，海德来了。", "哈罗德走了，哈罗德来了。", "헤럴드", "哈罗德"),
    ],
)
def test_name_fix_with_matching_evidence_passes(src, dst, suggested, term, term_to) -> None:
    outcome = _gate(_name(dst, suggested, term, term_to), ReviewItem("0:1", src, dst))

    assert isinstance(outcome, ReviewSuggestion)


@pytest.mark.parametrize(
    ("src", "dst", "suggested", "failed"),
    [
        ("체력: ■■■", "体力：■■■", "体力：所剩无几", ("placeholder_filled",)),
        ("체력: ��", "体力：��", "体力：很低", ("placeholder_filled",)),
        ("세 명이 왔다.", "来了三个人。", "来了30个人。", ("number_unsupported",)),
        ("", "来了三个人。", "来了3个人。", ("number_unsupported",)),
    ],
)
def test_edits_cannot_invent_values(src, dst, suggested, failed) -> None:
    outcome = _gate(ReviewProposal("0:1", suggested, "mistranslation", "补全"), ReviewItem("0:1", src, dst))

    assert isinstance(outcome, ReviewRejection)
    assert outcome.failed == failed


@pytest.mark.parametrize(
    ("src", "dst", "suggested"),
    [
        ("30분 뒤에 왔다.", "三分钟后来了。", "30分钟后来了。"),
        ("세 명이 왔다.", "来了两个人。", "来了三个人。"),
        ("○○ 씨가 왔다.", "○○来了。", "○○先生来了。"),
        ("3층에서 그녀와 만났다.", "在3楼和他见面。", "在3楼和她见面。"),
    ],
)
def test_supported_numbers_and_kept_placeholders_pass(src, dst, suggested) -> None:
    outcome = _gate(ReviewProposal("0:1", suggested, "mistranslation", "原文"), ReviewItem("0:1", src, dst))

    assert isinstance(outcome, ReviewSuggestion)


def test_reasoning_tokens_are_unknown_unless_reported() -> None:
    from transoria.llm.usage import reasoning_tokens

    assert reasoning_tokens({"usage": {"completion_tokens": 9, "completion_tokens_details": {"reasoning_tokens": 7}}}) == 7
    assert reasoning_tokens({"usageMetadata": {"thoughtsTokenCount": 0}}) == 0
    assert reasoning_tokens({"usage": {"completion_tokens": 9}}) is None
    assert reasoning_tokens(None) is None


@pytest.mark.parametrize(
    ("src", "dst", "suggested", "term", "term_to", "failed"),
    [
        # A source exists, so the old translation cannot stand in for it.
        ("헤이드가 말했다.", "海德说。", "哈罗德说。", "海德", "哈罗德", ("name_unsupported",)),
        # The declared name is not what the edit writes.
        ("헤럴드가 말했다.", "海德说。", "哈罗德说。", "헤럴드", "哈洛德", ("name_mismatch",)),
    ],
)
def test_name_fix_must_match_its_declared_evidence(src, dst, suggested, term, term_to, failed) -> None:
    outcome = _gate(_name(dst, suggested, term, term_to), ReviewItem("0:1", src, dst))

    assert isinstance(outcome, ReviewRejection) and outcome.failed == failed


def test_a_number_from_the_source_cannot_be_reused_for_another_value() -> None:
    item = ReviewItem("0:1", "30분 뒤 세 명이 왔다.", "30分钟后来了三个人。")
    outcome = _gate(ReviewProposal("0:1", "30分钟后来了30个人。", "mistranslation", "人数"), item)

    assert isinstance(outcome, ReviewRejection) and outcome.failed == ("number_unsupported",)


def _strict_reply(book, reply):
    import asyncio
    import json
    from unittest.mock import AsyncMock

    from transoria.llm.client import ChatResponse
    from transoria.llm.config import ModelConfig, ProviderFormat
    from transoria.llm.usage import TokenUsage
    from transoria.workflows.translation.review_batch import review_positions

    client = AsyncMock()
    client.chat.return_value = ChatResponse(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in [*reply, {"done": True, "unfinished": []}]), TokenUsage())
    model = ModelConfig(id="m", display_name="m", provider_format=ProviderFormat.OPENAI, base_url="", model_id="m")
    return asyncio.run(review_positions(
        client=client, model=model, system_prompt="", book=book, positions=list(range(len(book))), glossary=None,
        source_language=_KO, target_language=_ZH, strict_reply=True,
    ))


def test_batch_name_fix_without_its_source_name_is_rejected() -> None:
    book = [ReviewItem("1/0:0", "헤이드가 말했다.", "海德说。")]
    result = _strict_reply(book, [{"id": "1/0:0", "old": "海德", "new": "哈罗德", "issue": "name", "reason": "译名"}])

    assert not result.suggestions and result.rejections[0].failed == ("name_unsupported",)


def test_grouped_name_fix_accepts_a_paused_source_name() -> None:
    book = [ReviewItem("1/0:0", "선… 생, 님!", "老师！"), ReviewItem("1/0:1", "선생님이 왔다.", "老师来了。")]
    reply = [{"ids": ["1/0:0", "1/0:1"], "issue": "name", "old": "老师", "new": "先生", "term": "선생님", "term_to": "先生",
                  "reason": "敬称"}]
    result = _strict_reply(book, reply)

    assert [s.segment_id for s in result.suggestions] == ["1/0:0", "1/0:1"] and not result.unresolved


def _raw_reply(book, text, *, positions=None, capture=None, **options):
    import asyncio
    from unittest.mock import AsyncMock

    from transoria.llm.client import ChatResponse
    from transoria.llm.config import ModelConfig, ProviderFormat
    from transoria.llm.usage import TokenUsage
    from transoria.workflows.translation.review_batch import review_positions

    client = AsyncMock()
    client.chat.return_value = ChatResponse(text, TokenUsage())
    model = ModelConfig(id="m", display_name="m", provider_format=ProviderFormat.OPENAI, base_url="", model_id="m")
    result = asyncio.run(review_positions(
        client=client, model=model, system_prompt="", book=book, glossary=None,
        positions=list(range(len(book))) if positions is None else positions,
        source_language=_KO, target_language=_ZH, strict_reply=True, **options,
    ))
    if capture is not None:
        capture.append(client.chat.call_args.args[0])
    return result


_RECEIPT_BOOK = [ReviewItem("1/0:0", "그가 왔다.", "她来了。"), ReviewItem("1/0:1", "그가 갔다.", "他走了。"),
                 ReviewItem("1/0:2", "비가 왔다.", "下雨了。")]
_FIX = '{"id": "1/0:0", "old": "她", "new": "他", "issue": "gender", "reason": "男性"}'


_CLOSED = '{"done": true, "unfinished": []}'


def test_a_reply_counts_as_complete_only_with_a_closing_line_that_lists_what_was_left() -> None:
    complete = _raw_reply(_RECEIPT_BOOK, f"{_FIX}\n{_CLOSED}")
    assert complete.reviewed == ("1/0:0", "1/0:1", "1/0:2") and not complete.format_issue
    assert _raw_reply(_RECEIPT_BOOK, "OK").reviewed == ("1/0:0", "1/0:1", "1/0:2")
    for spelling in ("ok", "OK.", '"OK"'):
        assert _raw_reply(_RECEIPT_BOOK, spelling).reviewed == ("1/0:0", "1/0:1", "1/0:2"), spelling
    # The marker must say the review is done, be the last line, and carry the list; an OK must stand alone.
    unfinished = '{"done": true, "unfinished": ["1/0:2"]}'
    open_ended = [_FIX, _FIX + '\n{"done": 3}', _FIX + '\n{"done": true}', f"OK\n{_FIX}", f"{_FIX}\nOK",
                  f"{_CLOSED}\n{_FIX}", _FIX + '\n{"done": true, "unfinished": "none"}',
                  _FIX + '\n{"done": false, "unfinished": []}', _FIX + '\n{"done": "no", "unfinished": []}',
                  _FIX + '\n{"done": null, "unfinished": []}', _FIX + '\n{"done": 7, "unfinished": []}',
                  f"{_FIX}\n{_CLOSED}\nOK", f"{_FIX}\n{unfinished}\nOK"]
    for cut in open_ended:
        result = _raw_reply(_RECEIPT_BOOK, cut)
        # The verified finding stays, but nothing proves any paragraph was finished: the reply may have broken
        # off inside the one it was writing about.
        assert [s.segment_id for s in result.suggestions] == ["1/0:0"], cut
        assert result.reviewed == () and set(result.gaps) == {"1/0:0", "1/0:1", "1/0:2"}, cut
    for silent in ('{"done": 3}', '{"done": true}', '{"done": false, "unfinished": []}', f"{unfinished}\nOK"):
        assert _raw_reply(_RECEIPT_BOOK, silent).reviewed == (), silent
    # Paragraphs with findings before the last one written about were finished; the rest are asked again.
    second = _FIX.replace("1/0:0", "1/0:1").replace('"她"', '"他"').replace('"new": "他"', '"new": "她"')
    two = _raw_reply(_RECEIPT_BOOK, f"{_FIX}\n{second}")
    assert two.reviewed == ("1/0:0",) and two.gaps == {"1/0:1": "no_receipt", "1/0:2": "no_receipt"}
    # A list given in an earlier closing line is not dropped by a later one.
    twice = _raw_reply(_RECEIPT_BOOK, f"{unfinished}\n{_FIX}\n{_CLOSED}")
    assert twice.reviewed == ("1/0:0", "1/0:1") and twice.gaps == {"1/0:2": "unfinished"}


def test_a_record_cut_off_at_the_end_of_a_reply_is_not_repaired_into_a_finding() -> None:
    book = [ReviewItem("1/0:0", "그가 왔다.", "她来了。"), ReviewItem("1/0:1", "그는 천천히 웃었다.", "她慢慢地笑了。")]
    cut = _FIX + '\n{"id":"1/0:1","issue":"gender","reason":"男性","old":"她慢慢地笑了","new":"他'
    result = _raw_reply(book, cut)
    assert [(s.segment_id, s.suggested_dst) for s in result.suggestions] == [("1/0:0", "他来了。")]
    assert result.reviewed == ("1/0:0",) and result.gaps == {"1/0:1": "syntax"}
    # The same fragment inside a closed reply is still no finding: its paragraph is asked again.
    inside = _raw_reply(book, f"{cut}\n{_CLOSED}")
    assert [s.segment_id for s in inside.suggestions] == ["1/0:0"] and inside.gaps == {"1/0:1": "syntax"}
    # A second finding cut off after a complete first one: the paragraph is asked again.
    again = _raw_reply(book, _FIX + '\n{"id":"1/0:0","issue":"gender","reason":"男')
    assert again.reviewed == () and again.gaps["1/0:0"] == "syntax"


def test_the_closing_line_names_the_paragraphs_the_model_left_unfinished() -> None:
    left = _raw_reply(_RECEIPT_BOOK, _FIX + '\n{"done": true, "unfinished": ["1/0:1"]}')
    assert left.reviewed == ("1/0:0", "1/0:2") and left.gaps == {"1/0:1": "unfinished"}
    assert left.format_gaps == ("1/0:1",) and left.format_issue == "unfinished"
    # Its own finding is kept, but a paragraph it calls unfinished is not counted as reviewed.
    own = _raw_reply(_RECEIPT_BOOK, _FIX + '\n{"done": true, "unfinished": ["1/0:0"]}')
    assert [s.segment_id for s in own.suggestions] == ["1/0:0"] and own.reviewed == ("1/0:1", "1/0:2")
    # A closing line about paragraphs that were never sent says nothing reliable about the ones that were.
    unknown = _raw_reply(_RECEIPT_BOOK, _FIX + '\n{"done": true, "unfinished": ["9/9:9"]}')
    assert unknown.reviewed == ("1/0:0",) and unknown.format_issue == "receipt_conflict"
    assert unknown.gaps == {"1/0:1": "receipt_conflict", "1/0:2": "receipt_conflict"}


def test_a_bad_line_only_reopens_the_item_it_names() -> None:
    located = _raw_reply(_RECEIPT_BOOK, _FIX + '\n{"id": "1/0:1", "old": "他"\n{"done": true, "unfinished": []}')
    assert [s.segment_id for s in located.suggestions] == ["1/0:0"]
    assert located.reviewed == ("1/0:0", "1/0:2") and located.format_gaps == ("1/0:1",)
    assert located.format_issue == "syntax"
    # A readable record that lacks fields is a format gap too, not a failed check.
    missing = _raw_reply(_RECEIPT_BOOK, _FIX + '\n{"id": "1/0:1", "old": "他"}\n{"done": true, "unfinished": []}')
    assert missing.gaps == {"1/0:1": "missing_fields"} and missing.reviewed == ("1/0:0", "1/0:2")
    stray = _raw_reply(_RECEIPT_BOOK, _FIX + '\nI think the third one is fine\n{"done": true, "unfinished": []}')
    assert [s.segment_id for s in stray.suggestions] == ["1/0:0"]
    # The line may hide a finding for either paragraph the reply never names; the one it does name was read.
    assert stray.reviewed == ("1/0:0",) and stray.format_issue == "unplaced_line"
    assert stray.format_gaps == ("1/0:1", "1/0:2")


def test_a_paragraph_asking_for_context_is_followed_up_only_with_context() -> None:
    ask = '{"id": "1/0:1", "more_context": 5}'
    alone = _raw_reply(_RECEIPT_BOOK, ask, defer_widen=True)
    assert dict(alone.more_context) == {"1/0:1": 5} and alone.gaps == {"1/0:0": "no_receipt", "1/0:2": "no_receipt"}
    with_receipt = _raw_reply(_RECEIPT_BOOK, ask + '\n{"done": true, "unfinished": []}', defer_widen=True)
    assert dict(with_receipt.more_context) == {"1/0:1": 5} and with_receipt.gaps == {}
    assert with_receipt.reviewed == ("1/0:0", "1/0:2")
    broken = _raw_reply(_RECEIPT_BOOK, ask + '\n{"id": "1/0:1", "old": \n{"done": true, "unfinished": []}', defer_widen=True)
    assert dict(broken.more_context) == {"1/0:1": 5} and broken.gaps == {}


def test_a_group_member_without_the_source_word_is_an_evidence_gap_not_a_format_fault() -> None:
    book = [ReviewItem("1/0:0", "레오넬드가 왔다.", "莱昂内尔德来了。"), ReviewItem("1/0:1", "루시안이 갔다.", "莱昂内尔德走了。"),
            ReviewItem("1/0:2", "비가 왔다.", "下雨了。")]
    group = ('{"ids": ["1/0:0", "1/0:1"], "old": "莱昂内尔德", "new": "莱奥内尔德", "issue": "name", "term": "레오넬드", '
             '"term_to": "莱奥内尔德", "reason": "统一"}')
    result = _raw_reply(book, group + '\n{"done": true, "unfinished": []}')
    assert result.gaps == {"1/0:1": "evidence"} and not result.format_issue and result.reviewed == ("1/0:0", "1/0:2")


def test_a_closing_line_cut_short_never_closes_the_reply() -> None:
    for cut in ('{"done": true, "unfinished": [', '{"done": true, "unfinished": ["1/0:1",', '{"done": true, "unfin'):
        result = _raw_reply(_RECEIPT_BOOK, f"{_FIX}\n{cut}")
        # The finding stands, but nothing proves where the review stopped.
        assert [s.segment_id for s in result.suggestions] == ["1/0:0"], cut
        assert result.reviewed == () and set(result.gaps) == {"1/0:0", "1/0:1", "1/0:2"}, cut


def test_an_unclosed_reply_proves_none_of_the_paragraphs_its_last_record_names() -> None:
    from transoria.workflows.translation.review_batch import ReviewPick

    book = [ReviewItem(f"1/0:{i}", "", text) for i, text in enumerate(["阿利安笑了。", "阿利安走了。", "下雨了。"])]
    picks = [ReviewPick(f"1/0:{i}", "阿利安", "艾利安", "name") for i in range(2)]
    group = '{"pick": [1, 2], "reason": "同一人"}'
    unclosed = _raw_reply(book, group, picks=picks)
    assert [s.segment_id for s in unclosed.suggestions] == ["1/0:0", "1/0:1"]
    assert unclosed.reviewed == ()
    assert _raw_reply(book, f"{group}\n{_CLOSED}", picks=picks).reviewed == ("1/0:0", "1/0:1", "1/0:2")
    # A record cut short is no record, even when the cut falls just after a brace inside its text.
    braced = _raw_reply(_RECEIPT_BOOK, _FIX + '\n{"id": "1/0:1", "old": "他", "new": "他}')
    assert [s.segment_id for s in braced.suggestions] == ["1/0:0"]
    assert braced.reviewed == ("1/0:0",) and braced.gaps["1/0:1"] == "syntax"


def test_harmless_extras_in_a_closed_reply_are_not_reasons_to_ask_again() -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from transoria.llm.client import ChatResponse
    from transoria.llm.config import ModelConfig, ProviderFormat
    from transoria.llm.usage import TokenUsage
    from transoria.workflows.translation.review_batch import review_positions

    def reply(text):
        book = [ReviewItem("1/0:9", "그는 웃었다.", "他笑了。"), *_RECEIPT_BOOK]
        client = AsyncMock()
        client.chat.return_value = ChatResponse(text, TokenUsage())
        model = ModelConfig(id="m", display_name="m", provider_format=ProviderFormat.OPENAI, base_url="", model_id="m")
        return asyncio.run(review_positions(
            client=client, model=model, system_prompt="", book=book, positions=[1, 2, 3], glossary=None,
            source_language=_KO, target_language=_ZH, strict_reply=True, context_size=1))

    context_edit = '{"id": "1/0:9", "old": "他", "new": "她", "issue": "gender", "reason": "r"}'
    for text in (
        f"{_FIX}\n{context_edit}\n{_CLOSED}",                        # an edit of a read-only context paragraph
        f'{_FIX}\n{{"done": true, "unfinished": ["1/0:9"]}}',          # a context paragraph called unfinished
        f"以下是审校结果：\n{_FIX}\n{_CLOSED}",                        # a lead-in before the records
        f"说明：\n```jsonl\n{_FIX}\n{_CLOSED}\n```",                    # prose before a fence
        f"{_FIX}\n{_CLOSED}\n```",                                     # a stray fence after the closing line
        f"结果如下：\n{json.dumps(json.loads(_FIX), ensure_ascii=False, indent=2)}\n{_CLOSED}",  # a lead-in, then pretty-printed
        f"结果：\n{_FIX}\n{json.dumps(json.loads(_CLOSED), indent=2)}",   # a pretty-printed closing line
        f'关于 "1/0:1" 的结论如下：\n{_FIX}\n{_CLOSED}',                # a lead-in naming a paragraph
    ):
        result = reply(text)
        assert result.reviewed == ("1/0:0", "1/0:1", "1/0:2") and not result.gaps, text
    # A record broken over two lines only reopens its own paragraph.
    split = _raw_reply(_RECEIPT_BOOK, _FIX + '\n{"id": "1/0:1", "old": "他\n走了", "new": "她走了", "issue": "gender", "reason": "r"}\n'
                       + _CLOSED)
    assert split.reviewed == ("1/0:0", "1/0:2") and split.gaps == {"1/0:1": "syntax"}
    # A remark after the closing line may take it back: everything unproven is asked again.
    hedged = _raw_reply(_RECEIPT_BOOK, f"{_FIX}\n{_CLOSED}\n第三段我没看完")
    assert hedged.reviewed == () and hedged.format_issue == "no_receipt"
    assert [s.segment_id for s in hedged.suggestions] == ["1/0:0"]


def test_every_fragment_a_record_quotes_is_kept_with_its_edit() -> None:
    from transoria.workflows.translation.review import parse_review_reply

    reply = ('{"id": "1/0:0", "old": "莱昂内尔德说", "new": "莱奥内尔德说", "issue": "name", "reason": "r"}\n'
             '{"id": "1/0:0", "old": "莱昂内尔德", "new": "莱奥内尔德", "issue": "name", "reason": "r"}')
    [proposal] = parse_review_reply(reply, items={"1/0:0": "莱昂内尔德说她见过莱昂内尔德。"})
    assert proposal.dst == "莱奥内尔德说她见过莱奥内尔德。" and proposal.quotes == ("莱昂内尔德说", "莱昂内尔德")


@pytest.mark.parametrize("reply", [
    "第三段还没审完\nOK", "OK\nOK",
    '{"done": false, "done": true, "unfinished": []}',
    '{"done": true, "unfinished": ["1/0:1"], "unfinished": []}',
])
def test_an_ambiguous_all_clear_does_not_close_the_batch(reply):
    result = _raw_reply(_RECEIPT_BOOK, reply)
    assert not result.reviewed
    assert set(result.format_gaps) == {item.segment_id for item in _RECEIPT_BOOK}


def test_explicit_gaps_survive_a_later_closing_line_even_if_first_receipt_says_not_done():
    result = _raw_reply(_RECEIPT_BOOK, '{"done": false, "unfinished": ["1/0:1"]}\n' + _CLOSED)
    assert result.reviewed == ("1/0:0", "1/0:2")
    assert result.gaps == {"1/0:1": "unfinished"}


@pytest.mark.parametrize("mode", ["fragment", "full", "punctuation"])
def test_deleting_a_sentence_is_blocked_without_losing_a_valid_sibling(mode):
    removed = "他们就这样走过了漫长的夏天"
    book = [ReviewItem("1/0:0", "", "雨停了。" + removed + "。"), ReviewItem("1/0:1", "그가 왔다.", "她来了。")]
    deletion = {"id": "1/0:0", "old": removed, "new": "", "issue": "other", "reason": "译文准确"}
    if mode == "full":
        deletion = {"id": "1/0:0", "dst": "雨停了。", "issue": "other", "reason": "待核"}
    elif mode == "punctuation":
        deletion.update(old=removed + "。", new="。")
    fix = _FIX.replace("1/0:0", "1/0:1")
    result = _raw_reply(book, "\n".join((json.dumps(deletion), fix, _CLOSED)))
    assert [s.segment_id for s in result.suggestions] == ["1/0:1"]
    assert result.rejections[0].failed == ("passage_removed",)
    assert result.reviewed == ("1/0:0", "1/0:1")


def test_deletion_exception_requires_an_adjacent_duplicate():
    from transoria.workflows.translation.review_evidence import removes_passage

    assert not removes_passage("风吹过草地。风。吹过草地。", "风。吹过草地。")
    assert removes_passage("风吹过草地。雨停了。风吹过草地。", "风吹过草地。雨停了。")
    assert removes_passage("雨停了。 天黑了。", "雨停了。")


def test_inline_records_are_split_only_if_the_whole_line_decodes():
    change = json.loads(_FIX)
    change["reason"] = '引号内的 }{ 和 "done" 不是回执'
    for separator in ("", " ", ", "):
        result = _raw_reply(_RECEIPT_BOOK, json.dumps(change) + separator + _CLOSED)
        assert not result.gaps and len(result.reviewed) == 3
        assert [x.reason for x in result.suggestions] == [change["reason"]]
    result = _raw_reply(_RECEIPT_BOOK, _FIX + '{"done":true,"unfinished":["1/0:2"]}')
    assert result.gaps == {"1/0:2": "unfinished"}
    for suffix in ('{"done":true,"unfinished":[', _CLOSED + " 第三段待定"):
        assert not _raw_reply(_RECEIPT_BOOK, _FIX + suffix).reviewed


def test_missing_id_is_not_guessed_but_a_unique_fragment_only_retries_its_owner():
    missing = '{"old":"下雨了","new":"下雪了","issue":"mistranslation","reason":"天气"}'
    result = _raw_reply(_RECEIPT_BOOK, f"{_FIX}\n{missing}\n{_CLOSED}")
    assert result.format_gaps == ("1/0:2",)
    assert [s.segment_id for s in result.suggestions] == ["1/0:0"]
    for ambiguous in (missing.replace("下雨了", "了"), missing.replace("下雨了", "不存在")):
        result = _raw_reply(_RECEIPT_BOOK, ambiguous + "\n" + _CLOSED)
        assert not result.reviewed and not result.suggestions
    assert not _raw_reply(_RECEIPT_BOOK, missing).reviewed


@pytest.mark.parametrize("issue", ["pronoun", "mistranslation", "omission"])
def test_expanding_a_pronoun_needs_an_unused_source_name_not_just_a_known_identity(issue):
    change = {"id": "1/0:0", "old": "他离开", "new": "陈明离开", "issue": issue, "who": "진명", "reason": "承接上句"}

    def check(src, record):
        return _raw_reply([ReviewItem("1/0:0", src, "陈明犹豫了。他离开了。")],
                          json.dumps(record) + "\n" + _CLOSED, identities=[("진명", "陈明")])
    for record in (change, dict(change, term="그", term_to="陈明"),
                   {"id": "1/0:0", "dst": "陈明犹豫了。陈明离开了。", "issue": issue, "reason": "更清楚"}):
        result = check("진명은 망설였다. 그가 떠났다.", record)
        assert not result.suggestions and result.reviewed == ("1/0:0",)
        assert result.rejections[0].failed == ("pronoun_expansion",)
    assert check("진명은 망설였다. 진명이 떠났다.", change).suggestions
    assert check("", change).suggestions
    assert check("진명은 망설였다. 그녀가 떠났다.", dict(change, new="她离开")).suggestions


def test_scoped_cast_records_use_local_evidence_and_never_consume_review_coverage():
    src = "린은 민과 윤의 언니다. 린은 수의 동료다."
    items = [ReviewItem("1/0:0", src, "琳是敏和允的姐姐。琳是秀的同事。")]

    def fact(relation, related, quote, scope="book"):
        return json.dumps({"scope": scope, "cast": ["1/0:0", "린", "琳", relation, related, quote]})
    lines = [fact("同伴", "민", src, "scene"), fact("妹妹", "윤", "无此内容"),
             fact("姐姐", "민", src), fact("姐姐", "윤", src), fact("同事", "수", src)]
    result = _raw_reply(items, "\n".join([*lines, _CLOSED]), collect_cast=True)
    assert result.reviewed == ("1/0:0",)
    assert [(row[3], row[4]) for row in result.cast] == [("姐姐", "민"), ("姐姐", "윤"), ("同事", "수")]
    translated = [ReviewItem("1/0:0", "", "琳是秀的同事。")]
    text = json.dumps({"scope": "book", "cast": ["1/0:0", "琳", "琳", "同事", "秀", translated[0].dst]})
    assert _raw_reply(translated, text + "\n" + _CLOSED, collect_cast=True).cast


def test_translation_only_named_lookup_keeps_dialogue_and_matches_distant_translations():
    from transoria.workflows.translation.review_batch import context_items

    target = ReviewItem("1/0:0", "", "江雨回来了。")
    reply = '{"id":"1/0:0","more_context":60,"context_name":"江雨"}\n' + _CLOSED
    outcome = _raw_reply([target], reply, defer_widen=True)
    assert outcome.context_names == {target.segment_id: "江雨"}
    book = [target, *[ReviewItem(f"1/0:{i}", "", "风停了。") for i in range(1, 50)]]
    book[40] = ReviewItem("1/0:40", "Jiang Yu.", "江雨是她的姐姐。")
    rows = context_items(book, [0], {target.segment_id}, 60, names=outcome.context_names)
    assert [r.segment_id for r in rows] == [f"1/0:{i}" for i in (*range(1, 21), *range(38, 43))]
    assert not _raw_reply([target], reply.replace("江雨", "江月"), defer_widen=True).context_names


def test_reordered_pronoun_expansion_needs_evidence_but_pronouns_are_not_names():
    def review(src, before, after):
        edit = {"id": "1/0:0", "dst": after, "issue": "mistranslation", "who": "린", "reason": "核实所指"}
        return _raw_reply([ReviewItem("1/0:0", src, before)], json.dumps(edit) + "\n" + _CLOSED,
                          identities=[("린", "林安"), ("나", "我")])

    before = "他拉过自己。林安回过头。"
    after = "他把林安拉向自己。林安回过头。"
    assert review("그가 저를 당겼다. 린이 돌아봤다.", before, after).rejections[0].failed == ("pronoun_expansion",)
    assert review("그가 린을 당겼다. 린이 돌아봤다.", before, after).suggestions
    assert review("", before, after).suggestions
    assert review("그가 저를 보았다. 내가 말했다.", "他看着自己。我开口了。", "他看着我。我开口了。").suggestions
    assert review("그가 너를 보았다.", "你抬头，他看着自己。", "你抬头，他看着你。").suggestions


@pytest.mark.parametrize("source", ["그가 저를 보았다.", ""])
def test_person_switch_checks_the_narrative_frame_without_forcing_an_original(source):
    items = [ReviewItem("1/0:0", source, "他看着自己。"), ReviewItem("1/0:1", "", "我抬起头。")]
    edit = {"id": "1/0:0", "old": "自己", "new": "我", "issue": "mistranslation", "reason": "指代"}

    def assess(**values):
        return _raw_reply(items, json.dumps({**edit, **values}) + "\n" + _CLOSED,
                          adaptive=True, defer_widen=True)

    for result in (assess(), assess(view=["1/0:1", "虚构的引文"])):
        assert result.reviewed == ("1/0:1",) and not result.suggestions
        assert result.actions["1/0:0"]["action"] == "verify"
    second = _raw_reply(items, json.dumps(edit) + "\n" + _CLOSED, adaptive=True, defer_widen=True,
                        can_widen=False, probes=assess().actions)
    assert not second.suggestions and not second.more_context
    assert second.actions["1/0:0"]["action"] == "defer"
    assert assess(view=["1/0:1", "我抬起头"]).suggestions
    assert assess(new="她").suggestions


@pytest.mark.parametrize("source", ["민준은 제게 한 말을 떠올렸다.", ""])
def test_narration_requires_distinct_evidence_but_direct_speech_can_cite_itself(source):
    items = [ReviewItem("1/0:0", source, "敏俊想起了母亲对敏俊说的话。"), ReviewItem("1/0:1", "", "敏俊低下了头。")]

    def assess(quote, mode):
        edit = {"id": "1/0:0", "old": "对敏俊", "new": "对我", "issue": "mistranslation", "reason": "人称",
                "view": ["1/0:0", quote, mode]}
        return _raw_reply(items, json.dumps(edit) + "\n" + _CLOSED, adaptive=True, defer_widen=True)

    result = assess("제게" if source else "对敏俊", "narration")
    assert result.actions["1/0:0"]["view_check"] and not result.suggestions
    items[0] = ReviewItem("1/0:0", "“내게 한 말이야.”" if source else "", "“这是对敏俊说的话。”")
    assert assess("내게" if source else "这是对敏俊说的话", "dialogue").suggestions


def test_narration_in_translation_only_batches_is_not_a_receipt():
    from transoria.llm.client import LlmRequestError

    items = [ReviewItem("1/0:0", "", "我走出房间。")]
    fields = ["1/0:0", "book", "自述", "我走出房间"]
    note = json.dumps({"narration": fields})
    with pytest.raises(LlmRequestError, match="Invalid review reply"):
        _raw_reply(items, note, adaptive=True)
    outcome = _raw_reply(items, note + "\n" + _CLOSED, adaptive=True)
    assert outcome.narration == (tuple(fields),) and outcome.reviewed == ("1/0:0",)


def test_narration_check_also_applies_after_a_plain_context_or_format_retry():
    items = [ReviewItem("1/0:0", "", "她想起了自己。"), ReviewItem("1/0:1", "", "她叹了口气。")]
    edit = {"id": "1/0:0", "old": "自己", "new": "我", "issue": "mistranslation", "reason": "视角"}
    outcome = _raw_reply(items, json.dumps(edit) + "\n" + _CLOSED, adaptive=True, defer_widen=True, can_widen=False)
    assert not outcome.suggestions and not outcome.more_context
    assert outcome.actions["1/0:0"]["action"] == "defer"


def test_replacing_a_misplaced_identity_gets_one_contextual_check_without_expanding_a_pronoun():
    items = [ReviewItem("1/0:0", "그는 집에 왔다.", "他回来了。"),
             ReviewItem("1/0:1", "자기 일이라 린은 그를 막지 못했다.", "因为是明宇的事，林安没能拦住他。")]

    def assess(old, new, **options):
        record = {"id": "1/0:1", "old": old, "new": new, "issue": "mistranslation", "reason": "所指人物"}
        return _raw_reply(items, json.dumps(record) + "\n" + _CLOSED, adaptive=True, defer_widen=True,
                          identities=[("린", "林安"), ("명우", "明宇")], **options)

    first = assess("明宇", "林安")
    assert first.reviewed == ("1/0:0",) and not first.suggestions
    assert first.actions["1/0:1"]["action"] == "verify"
    second = assess("明宇", "自己", can_widen=False, probes=first.actions)
    assert second.suggestions[0].suggested_dst == "因为是自己的事，林安没能拦住他。"
    unclear = assess("明宇", "林安", can_widen=False, probes=first.actions)
    assert not unclear.suggestions and not unclear.more_context
    assert unclear.actions["1/0:1"]["action"] == "defer"
    assert assess("他", "林安").rejections[0].failed == ("pronoun_expansion",)


@pytest.mark.parametrize("source", ["민준은 제 사진을 보리라 생각했다.", ""])
def test_isolated_review_keeps_person_evidence_and_respects_local_dialogue(source):
    sid = "1/0:0"
    row = ReviewItem(sid, source, "敏俊想他会看到自己的照片。")
    edit = {"id": sid, "old": "自己", "new": "我", "issue": "mistranslation", "reason": "人称"}

    def assess(item, **extra):
        return _raw_reply([item], json.dumps({**edit, **extra}) + "\n" + _CLOSED,
                          adaptive=True, bare=True, defer_widen=True)

    for result in (assess(row), assess(row, view=[sid, "自己的照片", "narration"]),
                   assess(row, view=["1/0:1", "我听到了", "narration"])):
        assert result.reviewed == (sid,) and not result.suggestions and not result.more_context
        assert result.actions[sid]["action"] == "defer"
    dialogue = ReviewItem(sid, "“내 사진이야.”" if source else "", "“这是自己的照片。”")
    result = assess(dialogue, view=[sid, "내 사진" if source else "自己的照片", "dialogue"])
    assert result.suggestions[0].suggested_dst == "“这是我的照片。”"


def test_isolated_review_never_widens_or_promotes_unseen_observations():
    sid = "1/0:0"
    row = ReviewItem(sid, "", "他来了。", (("other", "隔离的原文"),))
    note = json.dumps({"narration": [sid, "book", "旁白", "他来了"]})
    request = json.dumps({"id": sid, "more_context": 6})
    result = _raw_reply([row], note + "\n" + request + "\n" + _CLOSED, adaptive=True, bare=True, defer_widen=True)
    assert not result.more_context and not result.narration
    assert result.unresolved == (sid,) and not result.reviewed


def test_isolated_review_ignores_external_witnesses_but_checks_the_remaining_targets():
    first = ReviewItem("a", "", "她看见他。", (("other", "窗口原文"),))
    second = ReviewItem("b", "", "我望向远处。")
    other = ReviewItem("c", "", "远处的邻段。")
    record = {"id": "a", "old": "她", "new": "我", "issue": "pronoun", "reason": "人称",
              "view": ["b", "我望向远处", "narration"]}
    sent = []
    outcome = _raw_reply([first, second, other], json.dumps(record) + "\n" + _CLOSED,
                         positions=[0, 1], adaptive=True, bare=True, defer_widen=True, capture=sent,
                         probes={"a": {"query": "远处", "question": "未确认假设"}})
    [request] = sent
    assert all(text not in request.user_prompt for text in ("窗口原文", "远处的邻段", "未确认假设"))
    assert outcome.suggestions[0].suggested_dst == "我看见他。"
    assert outcome.reviewed == ("a", "b") and not outcome.more_context


def test_isolated_placement_cannot_introduce_an_ungrounded_viewpoint():
    from transoria.workflows.translation.review_placement import locate

    row = ReviewItem("1/0:0", "", "她看见了她。")
    proposal = ReviewProposal(row.segment_id, row.dst, "pronoun", "人称", unplaced="她")
    result = _raw_reply([row], '{"1":2}', adaptive=True, bare=True, select=[locate(proposal, "我", "")])
    assert not result.suggestions and result.placements


def test_scattered_inquiry_preserves_only_the_contiguous_scene_of_its_target():
    rows = [ReviewItem(f"1/0:{i}", "비.", f"下雨了{i}。") for i in range(160)]
    rows[125] = ReviewItem("1/0:125", "우산이 있다.", "这里有伞。")
    record = {"id": "1/0:0", "action": "investigate", "issue": "mistranslation",
              "query": "우산", "question": "伞在哪里？"}
    result = _raw_reply(rows, json.dumps(record) + "\n" + _CLOSED, positions=[0, 1, 140],
                        adaptive=True, defer_widen=True)
    capture = []
    _raw_reply(rows, "OK", positions=[0], adaptive=True, can_widen=False, probes=result.actions,
               context_size=result.more_context["1/0:0"], capture=capture)
    prompt = capture[0].user_prompt
    assert "1/0:125" in prompt and "1/0:4" in prompt and "1/0:60" not in prompt


def test_small_context_request_inside_a_batch_adds_evidence_instead_of_losing_the_scene():
    rows = [ReviewItem(f"1/0:{i}", "", f"第{i}句") for i in range(60)]
    record = {"id": "1/0:21", "more_context": 2}
    result = _raw_reply(rows, json.dumps(record) + "\n" + _CLOSED, positions=list(range(20, 28)),
                        adaptive=True, defer_widen=True)
    capture = []
    _raw_reply(rows, "OK", positions=[21], adaptive=True, can_widen=False,
               context_size=result.more_context["1/0:21"], capture=capture)
    prompt = capture[0].user_prompt
    assert "1/0:12" in prompt and "1/0:30" in prompt
    assert "1/0:11" in prompt or "1/0:31" in prompt


@pytest.mark.parametrize(("glossary", "is_taken"), [([], False), ([GlossaryTerm("榊太郎", "榊太郎")], True)])
def test_gate_takes_a_name_as_the_glossary_writes_it(glossary: list[GlossaryTerm], is_taken: bool) -> None:
    outcome = gate_proposal(
        ReviewProposal("0:1", "榊笑了。", "omission", ""), ReviewItem("0:1", "榊が笑った。", "笑了。"),
        glossary=glossary, source_language=Language.JAPANESE, target_language=_ZH,
    )
    assert isinstance(outcome, ReviewSuggestion) is is_taken


def test_gate_knows_characters_of_terms_that_are_not_in_the_paragraph() -> None:
    outcome = gate_proposal(
        ReviewProposal("0:1", "榊笑了。", "omission", ""), ReviewItem("0:1", "榊が笑った。", "笑了。"),
        glossary=[], source_language=Language.JAPANESE, target_language=_ZH,
        whole_glossary=Glossary(entries=(GlossaryEntry(src="榊原", dst="榊原"),)),
    )
    assert isinstance(outcome, ReviewSuggestion)
