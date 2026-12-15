from __future__ import annotations

from transoria.workflows.translation import Glossary, GlossaryEntry


def test_glossary_match_returns_only_terms_present_in_source() -> None:
    glossary = Glossary(
        entries=(
            GlossaryEntry(src="신해범", dst="申海范", info="Male Name"),
            GlossaryEntry(src="공이", dst="孔二", info="Author"),
            GlossaryEntry(src="흑룡", dst="黑龙", info="Creature"),
        )
    )

    matches = glossary.match("신해범 walked into the room with 공이.")

    assert {entry.src for entry in matches} == {"신해범", "공이"}


def test_glossary_match_orders_results_by_descending_source_length() -> None:
    glossary = Glossary(
        entries=(
            GlossaryEntry(src="신", dst="申"),
            GlossaryEntry(src="신해범", dst="申海范"),
            GlossaryEntry(src="신해", dst="申海"),
        )
    )

    matches = glossary.match("신해범 신해 신")

    assert [entry.src for entry in matches] == ["신해범", "신해", "신"]


def test_glossary_match_case_insensitive_by_default() -> None:
    glossary = Glossary(entries=(GlossaryEntry(src="John", dst="约翰"),))

    assert len(glossary.match("john said hello")) == 1


def test_glossary_match_case_sensitive_when_flag_set() -> None:
    glossary = Glossary(
        entries=(
            GlossaryEntry(src="John", dst="约翰", case_sensitive=True),
        )
    )

    assert glossary.match("john said hello") == ()
    assert len(glossary.match("John said hello")) == 1


def test_glossary_regex_entry_matches_pattern() -> None:
    glossary = Glossary(
        entries=(
            GlossaryEntry(src=r"\d+화", dst="<chapter>", regex=True),
        )
    )

    matches = glossary.match("3화 시작")

    assert len(matches) == 1


def test_glossary_invalid_regex_is_skipped_not_raised() -> None:
    glossary = Glossary(
        entries=(GlossaryEntry(src="[invalid", dst="x", regex=True),)
    )

    assert glossary.match("anything") == ()


def test_glossary_disabled_entry_is_skipped() -> None:
    glossary = Glossary(
        entries=(
            GlossaryEntry(src="신해범", dst="申海范", enabled=False),
            GlossaryEntry(src="공이", dst="孔二"),
        )
    )

    matches = glossary.match("신해범 공이")

    assert [entry.src for entry in matches] == ["공이"]


def test_glossary_match_many_dedupes_across_segments() -> None:
    glossary = Glossary(
        entries=(
            GlossaryEntry(src="신해범", dst="申海范"),
            GlossaryEntry(src="공이", dst="孔二"),
        )
    )

    matches = glossary.match_many(["신해범 walked", "공이 said", "신해범 again"])

    assert {entry.src for entry in matches} == {"신해범", "공이"}
    assert len(matches) == 2


def test_glossary_match_many_keeps_semantic_entry_variants() -> None:
    glossary = Glossary(
        entries=(
            GlossaryEntry(src="John", dst="约翰", case_sensitive=True),
            GlossaryEntry(src="John", dst="约翰", case_sensitive=False),
            GlossaryEntry(src=r"John", dst="约翰", regex=True),
        )
    )

    matches = glossary.match_many(["John said hello", "John waved"])

    assert len(matches) == 3
    assert {
        (entry.regex, entry.case_sensitive) for entry in matches
    } == {
        (False, True),
        (False, False),
        (True, False),
    }


def test_empty_glossary_returns_empty_match() -> None:
    assert Glossary.empty().match("anything") == ()


def test_index_skips_absent_literals_but_preserves_masking_and_regex(monkeypatch) -> None:
    from transoria.workflows.translation import rules

    calls = []
    compile_pattern = rules._entry_pattern

    class Tracked:
        def __init__(self, pattern):
            self.pattern = pattern

        def search(self, text):
            calls.append(self.pattern.pattern)
            return self.pattern.search(text)

        def sub(self, *args):
            return self.pattern.sub(*args)

    def track(*args):
        pattern = compile_pattern(*args)
        return Tracked(pattern) if pattern else None

    monkeypatch.setattr(rules, "_entry_pattern", track)
    entries = (
        GlossaryEntry("김하나", "金荷娜"),
        GlossaryEntry("나", "我"),
        GlossaryEntry("김하나", "金哈娜"),
        GlossaryEntry("선생님", "老师"),
        GlossaryEntry("K", "开"),
        GlossaryEntry(r"\d+", "数字", regex=True),
        GlossaryEntry("青空", "晴空"),
    )
    glossary = Glossary(entries)
    assert glossary.match("김하나 K 3") == (entries[0], entries[2], entries[5], entries[4])
    assert "선생님" not in calls and "青空" not in calls
    assert glossary.match("青空") == (entries[6],)


def test_glossary_match_injects_only_longest_non_overlapping_terms() -> None:
    glossary = Glossary(
        entries=(
            GlossaryEntry(src="택승", dst="泽承"),
            GlossaryEntry(src="택승이", dst="泽承"),
            GlossaryEntry(src="택승아", dst="泽承啊"),
            GlossaryEntry(src="김택승 씨", dst="金泽承先生"),
            GlossaryEntry(src="파리", dst="巴黎"),
        )
    )

    assert [e.src for e in glossary.match("김택승 씨는 이파리를 봤다.")] == ["김택승 씨"]
    assert [e.src for e in glossary.match("택승아, 파리에 가자.")] == ["택승아", "파리"]
    assert [e.src for e in glossary.match("택승이 웃었다.")] == ["택승이"]
    assert [e.src for e in glossary.match("그때 택승은 웃었다.")] == ["택승"]
