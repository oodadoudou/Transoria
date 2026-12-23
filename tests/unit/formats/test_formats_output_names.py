from __future__ import annotations

from pathlib import Path

import pytest

from transoria.domain import Language, translated_path

SOURCE = Path("/books/novel.epub")
TRADITIONAL = Language.CHINESE_TRADITIONAL


@pytest.mark.parametrize(
    ("options", "earlier", "current"),
    [
        ({}, "novel-zh-Hant.epub", "novel-zh-H.epub"),
        (
            {"source_language": Language.JAPANESE, "bilingual": True},
            "novel-zh-Hant-ja.epub",
            "novel-zh-H-ja.epub",
        ),
    ],
)
def test_a_translation_made_before_the_names_got_shorter_keeps_its_file(
    tmp_path: Path, options: dict[str, object], earlier: str, current: str
) -> None:
    assert translated_path(tmp_path, SOURCE, TRADITIONAL, **options).name == current

    (tmp_path / earlier).write_text("old")
    assert translated_path(tmp_path, SOURCE, TRADITIONAL, **options).name == earlier

    (tmp_path / current).write_text("new")
    assert translated_path(tmp_path, SOURCE, TRADITIONAL, **options).name == current


@pytest.mark.parametrize("language", [Language.CHINESE_SIMPLIFIED, Language.ENGLISH])
def test_other_languages_have_one_name(tmp_path: Path, language: Language) -> None:
    assert translated_path(tmp_path, SOURCE, language).name == f"novel-{language.value}.epub"
