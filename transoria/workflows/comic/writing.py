from __future__ import annotations

import re
from functools import lru_cache

from transoria.domain import Language
from transoria.workflows.comic.project import CHINESE, ComicSettings, Region


_HAN = r"\u3400-\u4dbf\u4e00-\u9fff"
_KANA = r"\u3041-\u3096\u30a1-\u30fa"
_HANGUL = r"\u1100-\u11ff\u3130-\u318f\uac00-\ud7af"
_SCRIPTS = {Language.KOREAN: _HANGUL, Language.JAPANESE: _KANA}
_LATIN_WORD = re.compile(r"[A-Za-z]{2,}")


def is_left_over(source: str, translation: str, settings: ComicSettings) -> bool:
    """Whether part of the original writing is still in the translation."""
    if settings.source_language is not Language.ENGLISH:
        if settings.source_language is Language.CHINESE_TRADITIONAL and settings.target_language in CHINESE:
            return _converted(translation, "t2s") != translation
        # Chinese shares its characters with Japanese and with its other script.
        shared = _HAN if settings.target_language is Language.ENGLISH else ""
        script = _SCRIPTS.get(settings.source_language, "") + shared
        return bool(script) and re.search(f"[{script}]", translation) is not None
    kept = {word.casefold() for word in _LATIN_WORD.findall(translation)}
    return bool(kept & {word.casefold() for word in _LATIN_WORD.findall(source)})


def is_in_target(text: str, settings: ComicSettings) -> bool:
    """Whether a text of the comic is already written in the language it is translated into."""
    latin = len(re.findall("[A-Za-z]", text))
    if settings.target_language is Language.ENGLISH:
        return latin > 0 and re.search(f"[{_HAN}{_KANA}{_HANGUL}]", text) is None
    han = len(re.findall(f"[{_HAN}]", text))
    if han == 0 or re.search(f"[{_KANA}{_HANGUL}]", text):
        return False
    if settings.source_language in CHINESE:
        config = "s2t" if settings.target_language is Language.CHINESE_TRADITIONAL else "t2s"
        return _converted(text, config) == text
    # A single word may belong there; more of them are a part that was never translated.
    is_whole = han >= latin and len(_LATIN_WORD.findall(text)) <= 1
    # Japanese written without kana looks the same as Chinese.
    return settings.source_language is not Language.JAPANESE and is_whole


def stays_as_it_is(region: Region, settings: ComicSettings) -> bool:
    """Nothing to translate, erase or draw until a person writes something else or asks for a translation."""
    if "translation" in region.locked or not region.source_text:
        return False
    was_asked_for = region.translation is not None and region.translated_from == region.source_text
    return not was_asked_for and is_in_target(region.source_text, settings)


@lru_cache(maxsize=4096)
def _converted(text: str, config: str) -> str:
    from opencc import OpenCC

    return OpenCC(config).convert(text)
