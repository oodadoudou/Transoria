from __future__ import annotations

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
{"id": "0:3", "dst": "我走了。", "issue": "style", "reason": ""}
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
