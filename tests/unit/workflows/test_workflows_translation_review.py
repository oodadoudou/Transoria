from __future__ import annotations

from transoria.domain import Language
from transoria.prompts import PromptKind, default_preset
from transoria.workflows.translation.review import (
    GlossaryTerm,
    ReviewItem,
    ReviewProposal,
    ReviewRejection,
    ReviewSuggestion,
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

    assert '"issue"' in system and "gender" in system
    assert user.index("[Glossary]") < user.index("[Context]") < user.index("[Review]")
    assert "민지 -> 敏智 (female)" in user
    assert '"id": "0:2"' in user


def test_reply_parsing_keeps_known_ids_and_normalises_issues() -> None:
    raw = """```jsonl
{"id": "0:2", "dst": "她笑了。", "issue": "Gender", "reason": "敏智是女性"}
{"id": "9:9", "dst": "x", "issue": "name"}
{"id": "0:3", "dst": "我走了。", "issue": "style", "reason": ""}
not json
```"""

    proposals = parse_review_reply(raw, allowed_ids={"0:2", "0:3"})

    assert [(p.segment_id, p.issue) for p in proposals] == [("0:2", "gender"), ("0:3", "other")]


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
