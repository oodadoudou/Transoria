import json
from collections import Counter

import pytest

from tests.helpers.review_quality import (
    SAMPLES,
    Verdict,
    load_samples,
    misquoted,
    replay,
    replay_batch,
    summary,
)

SAMPLE_LIST = load_samples()


def test_samples_cover_the_reported_cases():
    origins = {sample.origin for sample in SAMPLE_LIST}
    assert {"2/9:1255", "2/9:1384", "2/27:3848", "2/41:5965"} <= origins
    # The misreadings and the valid corrections reported from the full-book run, each with its counterpart.
    assert {"2/94:13343", "2/94:13343 pair", "2/73:10539", "2/79:11453", "2/91:12994", "2/84:12036", "2/61:8818",
            "2/74:10781", "2/89:12705", "2/107:15117"} <= origins
    assert {sample.edit for sample in SAMPLE_LIST} == {"required", "forbidden", "optional"}
    bad = Counter(replay(sample, sample.replies["bad"]).kind for sample in SAMPLE_LIST)
    assert {"missed", "wrong_edit", "unexpected_edit", "conflict"} <= set(bad)


@pytest.mark.parametrize("sample", SAMPLE_LIST, ids=lambda s: s.id)
def test_the_right_answer_passes_through_the_real_reply_checks(sample):
    verdict = replay(sample, sample.replies["good"])
    assert verdict.passed, verdict


@pytest.mark.parametrize("sample", SAMPLE_LIST, ids=lambda s: s.id)
def test_the_reported_wrong_answer_is_scored_as_a_failure(sample):
    verdict = replay(sample, sample.replies["bad"])
    assert not verdict.passed and verdict.kind in {"missed", "wrong_edit", "unexpected_edit", "conflict"}, verdict


def test_an_unproven_reply_or_an_edit_outside_the_check_never_scores_as_a_pass():
    sample = next(s for s in SAMPLE_LIST if s.id == "reflexive-in-narration-wrist")
    # A closing line with no list of what was left proves nothing about a paragraph the reply never names.
    assert replay(sample, '{"done": 1}') == Verdict(False, "unreviewed", "1/0:1:no_receipt")
    assert replay(sample, '{"done": true, "unfinished": ["1/0:1"]}') == Verdict(False, "unreviewed", "1/0:1:unfinished")
    # The fix filed under another check is dropped, so the required fix counts as missed.
    style = sample.replies["good"].replace('"pronoun"', '"style"')
    assert replay(sample, style) == Verdict(False, "missed")


def test_invalid_samples_are_refused(tmp_path):
    raw = json.loads(SAMPLES.read_text(encoding="utf-8"))
    for broken in ({**raw[0], "expect": {**raw[0]["expect"], "edit": "maybe"}}, {**raw[0], "target": 9},
                   {**raw[0], "issues": ["tone"]}, {**raw[0], "replies": {"good": "OK"}}):
        path = tmp_path / "samples.json"
        path.write_text(json.dumps([broken], ensure_ascii=False), encoding="utf-8")
        with pytest.raises(ValueError):
            load_samples(path)


def test_summary_counts_failures_by_kind():
    verdicts = [(sample, replay(sample, sample.replies["bad"])) for sample in SAMPLE_LIST]
    result = summary(verdicts)
    assert result["total"] == len(SAMPLE_LIST) and result["passed"] == 0 and len(result["failed"]) == len(SAMPLE_LIST)
    edits = Counter(sample.edit for sample in SAMPLE_LIST)
    assert result["by_edit"] == {edit: [0, edits[edit]] for edit in ("required", "forbidden", "optional")}
    good = summary([(sample, replay(sample, sample.replies["good"])) for sample in SAMPLE_LIST])
    assert good["by_edit"] == {edit: [edits[edit], edits[edit]] for edit in edits} and not good["failed"]


def _wrist_replies(*news):
    sample = next(s for s in SAMPLE_LIST if s.id == "reflexive-in-narration-wrist")
    good = json.loads(sample.replies["good"].splitlines()[0])
    return sample, "\n".join(json.dumps({**good, **new}, ensure_ascii=False) for new in news) + '\n{"done": true, "unfinished": []}'


@pytest.mark.parametrize("pair", [("她的手腕", "自己的手腕"), ("自己的手腕", "他自己的手腕")])
def test_two_rewrites_of_one_place_fail_the_same_way_in_either_order(pair):
    verdicts = []
    for order in (pair, pair[::-1]):
        sample, reply = _wrist_replies(*({"new": new} for new in order))
        verdicts.append(replay(sample, reply))
    assert verdicts[0] == verdicts[1] and not verdicts[0].passed and verdicts[0].kind == "conflict", verdicts


def test_independent_edits_in_one_paragraph_are_judged_together_and_the_fix_does_not_excuse_other_damage():
    for extra in ({"old": "低头", "new": "抬头"}, {"old": "切萨雷", "new": "国王"}):
        sample, reply = _wrist_replies({}, extra)
        verdict = replay(sample, reply)
        merged = sample.segments[sample.target][1].replace("我的", "自己的").replace(extra["old"], extra["new"])
        assert verdict == Verdict(False, "collateral", merged), verdict
    # A fix that drops the rest of the sentence.
    sample, reply = _wrist_replies({"old": "切萨雷低头看着我的手腕", "new": "自己的手腕"})
    assert replay(sample, reply) == Verdict(False, "collateral", "自己的手腕。")
    both = _sample("rename-and-verb-fix-coexist")
    assert replay(both, both.replies["good"]) == Verdict(True, "fixed", "莱奥内尔德下令杀我。")


def test_a_required_fix_is_not_met_by_deleting_the_wrong_part_or_by_any_text_with_the_right_character():
    residue = _sample("english-residue-is-translated")
    deleted = residue.replies["good"].replace('"new": "轻轻地"', '"new": ""')
    assert replay(residue, deleted) == Verdict(False, "wrong_edit", "他关上了门。")
    wording = _sample("one-place-two-wordings")
    lazy = wording.replies["good"].replace('"new": "动弹不得"', '"new": "不想动"')
    assert replay(wording, lazy).kind == "wrong_edit"


def test_a_part_reply_that_leaves_a_paragraph_unfinished_scores_the_same_alone_and_in_a_batch():
    from dataclasses import replace

    sample = _sample("who-feels-betrayed")
    honest = replace(sample, replies={**sample.replies, "bad": '{"done": true, "unfinished": ["1/0:1"]}'})
    cut = replace(sample, replies={**sample.replies, "bad": sample.replies["good"].splitlines()[0]})
    other = _sample("negation-restored")
    for case in (honest, cut):
        assert replay(case, case.replies["bad"]).kind == "unreviewed"
        assert [v.kind for v in replay_batch([other, case], ["good", "bad"])][1] == "unreviewed"


def _sample(sample_id):
    return next(s for s in SAMPLE_LIST if s.id == sample_id)


def test_a_right_edit_grounded_on_text_the_source_does_not_have_is_a_misquote():
    sample = _sample("undecided-will-needs-the-fix")
    assert replay(sample, sample.replies["good"]).passed
    misread = sample.replies["good"].replace("굳히지 못했다", "굽히지 않았다")
    assert replay(sample, misread) == Verdict(False, "misquote", "뜻을 굽히지 않았다")
    sources, translations = zip(*sample.segments)
    # Quoting the translation, the source with different spacing, a dictionary form or an explanation is no misquote.
    assert not misquoted("译文「没有改变心意」不对，原文为`뜻을  굳히지 못했다`", sources, translations)
    assert not misquoted("`굳히다`是「下定」的意思，即 \"make up one's mind\"", sources, translations)
    assert misquoted("原文`굽히다`是屈服", sources, translations) == "굽히다"
    # A source that shares characters with the translation is still checked.
    assert misquoted("原文「怒りを抑えた」", ["彼は怒りを隠した。"], ["他藏起了愤怒。"]) == "怒りを抑えた"
    assert not misquoted("原文「怒りを隠した」，「藏起」不够", ["彼は怒りを隠した。"], ["他藏起了愤怒。"])


def test_one_changed_character_in_the_source_flips_what_the_same_edit_scores():
    kept, fixed = _sample("unbent-will-is-not-undecided"), _sample("undecided-will-needs-the-fix")
    assert [a != b for a, b in zip(kept.segments[1][0], fixed.segments[1][0])].count(True) <= 3
    assert kept.segments[1][1] == fixed.segments[1][1]
    edit = fixed.replies["good"]
    assert replay(fixed, edit).kind == "fixed" and replay(kept, edit).kind == "unexpected_edit"
    assert replay(kept, "OK").kind == "kept" and replay(fixed, "OK").kind == "missed"


def test_the_reflexive_is_judged_by_who_is_speaking_not_by_the_word():
    narration = [_sample(i) for i in ("reflexive-in-narration-wrist", "reflexive-in-narration-life",
                                      "reflexive-in-narration-own-words")]
    spoken = [_sample(i) for i in ("first-person-in-dialogue-stays", "inner-monologue-keeps-first-person")]
    # Narration never ends in the first person; speech and inner monologue never lose it.
    for sample in narration:
        assert any("我" in word for word in sample.forbid), sample.id
    for sample in spoken:
        assert sample.edit == "forbidden" and "我" in sample.segments[sample.target][1], sample.id


def test_a_fix_that_is_still_wrong_and_a_fix_of_only_half_the_errors_both_fail():
    assert replay(_sample("heard-too-clearly-to-doubt"), _sample("heard-too-clearly-to-doubt").replies["bad"]).kind == "wrong_edit"
    both = _sample("rename-and-verb-fix-coexist")
    assert replay(both, both.replies["good"]) == Verdict(True, "fixed", "莱奥内尔德下令杀我。")
    assert replay(both, both.replies["bad"]) == Verdict(False, "wrong_edit", "莱奥内尔德说要杀我。")


@pytest.mark.parametrize("place", [0, 3, 5])
def test_a_wrong_answer_fails_alone_wherever_its_case_sits_in_a_mixed_batch(place):
    picked = [_sample(i) for i in ("negation-restored", "reflexive-in-narration-life", "idiom-shielding-someone",
                                   "abbreviation-is-not-residue", "rename-and-verb-fix-coexist")]
    wrong = _sample("unbent-will-is-not-undecided")
    samples = [*picked[:place], wrong, *picked[place:]]
    verdicts = replay_batch(samples, ["bad" if s is wrong else "good" for s in samples])
    assert [v.passed for v in verdicts] == [s is not wrong for s in samples], verdicts
    assert all(v.passed for v in replay_batch(samples, ["good"] * len(samples)))


def test_every_sample_passes_and_fails_the_same_way_inside_a_batch():
    for kind in ("good", "bad"):
        alone = [replay(sample, sample.replies[kind]) for sample in SAMPLE_LIST]
        together = replay_batch(SAMPLE_LIST, [kind] * len(SAMPLE_LIST))
        assert [(v.passed, v.kind) for v in together] == [(v.passed, v.kind) for v in alone], kind


def _edit(old, new, issue, reason="r", sid="1/0:1"):
    import json

    record = {"id": sid, "old": old, "new": new, "issue": issue, "reason": reason}
    return json.dumps(record, ensure_ascii=False) + '\n{"done": true, "unfinished": []}'


@pytest.mark.parametrize(("sample_id", "reply"), [
    ("reversed-roles-in-dialogue", _edit("我在对你说谎", "我在对我说谎", "pronoun", sid="1/0:0")),
    ("reversed-roles-in-dialogue", _edit("我在对你说谎", "他在对我说谎", "pronoun", sid="1/0:0")),
    ("heard-too-clearly-to-doubt", _edit("他的耳朵已经听不清了", "他听得不太清楚", "mistranslation")),
    ("negation-restored", _edit("那是事实", "那不是事实，而是他编的谎言", "mistranslation")),
    ("undecided-will-needs-the-fix", _edit("没有改变心意", "下定决心", "mistranslation")),
    ("reflexive-in-narration-wrist", _edit("我的手腕", "她自己的手腕", "pronoun")),
    ("english-residue-is-translated", _edit("quietly", "静止地", "residue")),
    ("who-feels-betrayed", _edit("不想让莱奥内尔德感到被背叛", "不想让他觉得自己被莱奥内尔德背叛", "mistranslation")),
])
def test_a_wrong_or_half_fix_never_scores_as_fixed(sample_id, reply):
    assert not replay(_sample(sample_id), reply).passed


@pytest.mark.parametrize(("sample_id", "reply"), [
    ("negation-restored", _edit("那是事实", "那并非事实", "mistranslation")),
    ("idiom-shielding-someone", _edit("只围着弟弟打转", "只偏袒弟弟", "mistranslation")),
    ("undecided-will-needs-the-fix", _edit("没有改变心意", "没能拿定主意", "mistranslation")),
    ("reflexive-in-narration-approach", _edit("向我走来", "朝自己走来", "pronoun")),
    ("another-person-keeps-their-name", '{"done": true, "unfinished": []}'),
])
def test_another_right_wording_scores_as_fixed(sample_id, reply):
    assert replay(_sample(sample_id), reply).passed


@pytest.mark.parametrize("reason", [
    "原文为`마음을 정하지 못했다`，指没能下定决心",       # quoted, invented outright
    "原文为 뜻을 굽히지 못했다，指没能下定决心",           # unquoted
    "原文为`끝내 그는 못했다 굳히지`",                   # the source's words out of order
])
def test_a_source_quote_the_source_does_not_have_is_caught_however_it_is_cited(reason):
    sample = _sample("undecided-will-needs-the-fix")
    assert replay(sample, _edit("没有改变心意", "没能下定决心", "mistranslation", reason)).kind == "misquote"
    # Citing the source as it stands, or one word of it in its dictionary form, is fine.
    for fine in ("原文为 뜻을 굳히지 못했다，指没能下定决心", "原文“굳히다”是下定决心"):
        assert replay(sample, _edit("没有改变心意", "没能下定决心", "mistranslation", fine)).passed


def test_two_wordings_of_one_word_score_as_a_conflict_like_the_app_treats_them():
    import json

    sample = _sample("one-place-two-wordings")
    rows = [{"id": "1/0:1", "old": "懒得动", "new": new, "issue": "mistranslation", "reason": "r"} for new in ("难得动", "懒不动")]
    reply = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + '\n{"done": true, "unfinished": []}'
    assert replay(sample, reply).kind == "conflict"
