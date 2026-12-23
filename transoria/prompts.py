"""Prompt preset library for Translation and Glossary Extraction.

Translation and Glossary Extraction each have their own preset library, stored
as ``prompts.translation.json`` and ``prompts.glossary.json``. The seeded
defaults are frozen into this module so the package is self-contained at
runtime.

If the user has not selected a preset (or the selected id is missing/disabled),
the active preset falls back to the primary seeded default of the matching kind.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Mapping, Sequence

from transoria import comic_guides as guides


class PromptKind(str, Enum):
    TRANSLATION = "translation"
    GLOSSARY = "glossary"
    GLOSSARY_REVIEW = "glossary_review"
    TRANSLATION_REVIEW = "translation_review"
    COMIC_STORY = "comic_story"
    COMIC_TERMS = "comic_terms"
    COMIC_TRANSLATION = "comic_translation"


@dataclass(frozen=True)
class PromptPreset:
    id: str
    name: str
    kind: PromptKind
    system_prompt: str
    suffix_prompt: str = ""
    thinking_prompt: str = ""
    description: str = ""
    enabled: bool = True
    # Seeded presets (the built-in language-agnostic defaults) carry
    # ``is_system=True`` and are immutable: the bridge rejects updates
    # and deletes, and the UI shows them in view-only mode.
    is_system: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind.value,
            "system_prompt": self.system_prompt,
            "suffix_prompt": self.suffix_prompt,
            "thinking_prompt": self.thinking_prompt,
            "description": self.description,
            "enabled": self.enabled,
            "is_system": self.is_system,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> PromptPreset:
        try:
            kind = PromptKind(str(data["kind"]))
        except (KeyError, ValueError) as exc:
            raise ValueError(f"Invalid prompt preset kind: {data!r}") from exc
        return cls(
            id=str(data["id"]),
            name=str(data["name"]),
            kind=kind,
            system_prompt=str(data.get("system_prompt", "")),
            suffix_prompt=str(data.get("suffix_prompt", "")),
            thinking_prompt=str(data.get("thinking_prompt", "")),
            description=str(data.get("description", "")),
            enabled=bool(data.get("enabled", True)),
            is_system=bool(data.get("is_system", False)),
        )


@dataclass(frozen=True)
class PromptContext:
    source_language: str = ""
    target_language: str = ""
    glossary: str = ""
    context: str = ""
    input: str = ""

    def as_mapping(self) -> dict[str, str]:
        return {
            "source_language": self.source_language,
            "target_language": self.target_language,
            "glossary": self.glossary,
            "context": self.context,
            "input": self.input,
        }


_PLACEHOLDER_NAMES: tuple[str, ...] = (
    "source_language",
    "target_language",
    "glossary",
    "context",
    "input",
)
_PLACEHOLDER_PATTERN = re.compile(r"\{(" + "|".join(_PLACEHOLDER_NAMES) + r")\}")


def build_prompt(
    preset: PromptPreset,
    context: PromptContext,
    *,
    thinking: bool = False,
) -> str:
    """Assemble the preset into a single prompt string.

    Order: ``system_prompt`` → system-level thinking guidance (only when
    ``thinking`` is ``True``) → read-only system ``suffix_prompt``.
    Only the named placeholders in ``_PLACEHOLDER_NAMES`` are substituted, so
    literal braces in JSONL examples (e.g.
    ``{"<INDEX>":"<Translated Text>"}``) survive untouched.
    """

    parts: list[str] = [preset.system_prompt]
    if thinking:
        parts.append(_system_thinking_prompt(preset.kind))
    if preset.is_system and preset.suffix_prompt:
        parts.append(preset.suffix_prompt)
    raw = "\n\n".join(part for part in parts if part)
    values = context.as_mapping()
    return _PLACEHOLDER_PATTERN.sub(lambda match: values[match.group(1)], raw)


def _system_thinking_prompt(kind: PromptKind) -> str:
    if kind is PromptKind.GLOSSARY:
        return (
            "Before answering, internally check candidate terms, category "
            "language, and output format. Output only the requested result."
        )
    if kind is PromptKind.GLOSSARY_REVIEW:
        return (
            "Before answering, internally check term consistency, reference "
            "evidence, category, and output format. Output only the requested result."
        )
    if kind is PromptKind.TRANSLATION_REVIEW:
        return (
            "Before answering, internally check each translation against its source, "
            "context, and glossary. Output only the requested result."
        )
    return (
        "Before answering, internally check meaning, context, terminology, "
        "protected text, and output format. Output only the requested result."
    )

DEFAULT_TRANSLATION_PRESET_ID = "default-translation-zh"
DEFAULT_GLOSSARY_PRESET_ID = "default-glossary-zh"
DEFAULT_GLOSSARY_REVIEW_PRESET_ID = "default-glossary-review-zh"
DEFAULT_TRANSLATION_EN_ID = "default-translation-en"
DEFAULT_GLOSSARY_EN_ID = "default-glossary-en"
DEFAULT_GLOSSARY_REVIEW_EN_ID = "default-glossary-review-en"
DEFAULT_TRANSLATION_REVIEW_PRESET_ID = "default-translation-review-zh"
DEFAULT_TRANSLATION_REVIEW_EN_ID = "default-translation-review-en"


_TRANSLATION_SYSTEM_ZH = """\
任务：将原文翻译为 {target_language}。

要求：
- 原文与译文的行数必须严格一致，每个输入索引对应且仅对应一条译文，严禁合并行、拆分行、复用相邻索引的译文。
- 保持原文含义、信息与可见结构。
- 保留变量、占位符、转义、HTML/XML 标签、ID、URL、文件路径、代码片段等不可译内容。
- 标点忠实原文：保留原引号/括号家族，不替换。
- 遵循当前预设中的用户指令；不要添加当前预设未要求的风格、解释或评价。"""

_TRANSLATION_SYSTEM_EN = """\
Task: translate the source text into {target_language}.

Requirements:
- The line count of the translation must strictly match the source: each input index maps to exactly one translation, and merging lines, splitting lines, or reusing the translation of an adjacent index are all forbidden.
- Preserve the source meaning, information, and visible structure.
- Preserve non-translatable content verbatim, including variables, placeholders, escapes, HTML/XML tags, IDs, URLs, file paths, and code fragments.
- Preserve source punctuation: keep its quote/bracket family; do not substitute.
- Follow the active preset's user instructions; do not add style, explanation, or judgment that the active preset did not request."""

_TRANSLATION_SUFFIX_ZH = """\
然后用 JSONLINE 格式输出译文，不要任何额外解释或说明：
```jsonline
{"<INDEX>":"<译文>"}
```"""

_TRANSLATION_SUFFIX_EN = """\
Then use JSONLINE to output translation results, without extra explanation or clarification:
```jsonline
{"<INDEX>":"<Translated Text>"}
```"""

_TRANSLATION_THINKING_ZH = ""

_TRANSLATION_THINKING_EN = ""


_GLOSSARY_SYSTEM_ZH = """\
任务：从 {source_language} 文本中提取当前预设要求的术语，并译为 {target_language}。

要求：
- 遵循当前预设中关于提取范围、命名和分类的用户指令。
- 不添加当前预设未要求的筛选偏好或分类体系。
- `type` 字段必须使用 {target_language}。"""

_GLOSSARY_SYSTEM_EN = """\
Task: extract terms requested by the active preset from {source_language} text and translate them into {target_language}.

Requirements:
- Follow the active preset's user instructions for extraction scope, naming, and categorization.
- Do not add filtering preferences or a taxonomy that the active preset did not request.
- The `type` field must be written in {target_language}."""

_GLOSSARY_SUFFIX_ZH = """\
只输出 JSONLINE，每行一个独立 JSON 对象。
严禁 Markdown 表格、代码块、标题、解释、前缀、后缀。
第一个非空字符必须是 `{`。
{"src":"<原文>","dst":"<译文>","type":"<分类>"}
"""

_GLOSSARY_SUFFIX_EN = """\
Output JSONLINE only: one independent JSON object per line.
No Markdown tables, no code fences, no headings, no explanations, no prefix, no suffix.
The first non-whitespace character must be `{`.
{"src":"<Source Text>","dst":"<Translated Text>","type":"<Category>"}
"""

_GLOSSARY_THINKING_ZH = ""

_GLOSSARY_THINKING_EN = ""


_GLOSSARY_REVIEW_SYSTEM_ZH = """\
任务：审查小说术语表，结合参考文本判断每个术语是否需要保留、修改译文、修改分类或删除。

要求：
- 只依据术语本身、已有译文、分类、出现频率、参考文本和小说背景判断。
- 保留合理且无需修改的术语。
- 译文明显错误、含义不完整或命名不稳定时，给出更合适的 {target_language} 译文。
- 分类不准确时，给出更合适的 {target_language} 分类。
- 非术语、噪音、乱码、普通语气词或不应进入术语表的条目应标记删除。
- 理由必须简短、具体。"""

_GLOSSARY_REVIEW_SYSTEM_EN = """\
Task: review a novel glossary against reference text and decide whether each term should be kept, have its translation changed, have its category changed, or be removed.

Requirements:
- Judge only from the term, current translation, category, frequency, reference text, and novel background.
- Keep entries that are reasonable and need no change.
- Suggest a better {target_language} translation when the current translation is wrong, incomplete, or inconsistent.
- Suggest a better {target_language} category when the category is inaccurate.
- Mark non-terms, noise, corrupt text, generic particles, or entries that should not be in a glossary for deletion.
- Reasons must be short and specific."""

_TRANSLATION_REVIEW_SYSTEM_ZH = """\
任务：校对从 {source_language} 译为 {target_language} 的小说译文。对照原文、上下文和术语表，找出 [Review] 中译文的错误并给出修改。

重点检查：
- 专有名词：人名、地名等与术语表一致；术语表没有的，与上下文中已用的译名一致。术语表条目有备注时，按备注判断是否适用。
- 角色性别：他/她、称谓符合人物性别，以术语表备注和上下文为依据。
- 人称与指代：说话人、动作主体、对谁说话、你/我/他与原文一致；敬语和称呼体现的关系与原文一致。
- 漏译、多译、误译：不增删信息；否定、程度、因果、修饰对象与原文一致。
- 原文残留：译文中不应出现原文文字。

要求：
- 只改确实有错的地方；依据不足、无法确定时不要改；不要为润色而改。
- 人物故意的口吃、粗话、语病是原文的一部分，不要改顺。
- 只改出错的那部分文字，其余字句和标点保持原样。
- 修改后的译文必须全部是 {target_language}；专有名词用术语表或上下文中的译名，不得改回原文写法。
- 保持与原文相同的行数和可见格式，保留原有的引号和括号。
- 理由简短具体，写明错在哪里、依据是什么。"""

_TRANSLATION_REVIEW_SYSTEM_EN = """\
Task: proofread a novel translated from {source_language} into {target_language}. Compare each translation in [Review] with its source, the context, and the glossary, find errors, and correct them.

Check in particular:
- Proper nouns: names of people, places, and things match the glossary; names not in the glossary match the translation already used in the context. When a glossary entry has a note, use it to decide whether the entry applies.
- Character gender: he/she and forms of address match the character's gender, based on glossary notes and the context.
- Person and reference: the speaker, who does what, who is addressed, and you/I/he match the source; honorifics and forms of address keep the relationship shown in the source.
- Omissions, additions, and mistranslations: no information is added or dropped; negation, degree, causality, and what a modifier applies to match the source.
- Source-language residue: no source-language text appears in the translation.

Requirements:
- Only change what is actually wrong. If the evidence is insufficient or you are unsure, do not change it. Do not edit for style.
- A character's deliberate stutter, crude speech, or broken grammar belongs to the source; do not smooth it.
- Change only the wrong words, keeping all other wording and punctuation as is.
- The corrected translation must be entirely in {target_language}. Use the glossary or context translation for proper nouns; never revert them to the source spelling.
- Keep the source's line count and visible formatting, and keep the original quotes and brackets.
- Reasons must be short and specific: what is wrong and what the evidence is."""

_GLOSSARY_REVIEW_SUFFIX_ZH = ""

_GLOSSARY_REVIEW_SUFFIX_EN = ""

_GLOSSARY_REVIEW_THINKING_ZH = ""

_GLOSSARY_REVIEW_THINKING_EN = ""


def _seeded_translation_zh() -> PromptPreset:
    return PromptPreset(
        id=DEFAULT_TRANSLATION_PRESET_ID,
        name="默认",
        kind=PromptKind.TRANSLATION,
        system_prompt=_TRANSLATION_SYSTEM_ZH,
        suffix_prompt=_TRANSLATION_SUFFIX_ZH,
        thinking_prompt=_TRANSLATION_THINKING_ZH,
        description="默认翻译预设。",
        enabled=True,
        is_system=True,
    )


def _seeded_translation_en() -> PromptPreset:
    return PromptPreset(
        id=DEFAULT_TRANSLATION_EN_ID,
        name="Default",
        kind=PromptKind.TRANSLATION,
        system_prompt=_TRANSLATION_SYSTEM_EN,
        suffix_prompt=_TRANSLATION_SUFFIX_EN,
        thinking_prompt=_TRANSLATION_THINKING_EN,
        description="Default translation preset.",
        enabled=True,
        is_system=True,
    )


def _seeded_glossary_zh() -> PromptPreset:
    return PromptPreset(
        id=DEFAULT_GLOSSARY_PRESET_ID,
        name="默认",
        kind=PromptKind.GLOSSARY,
        system_prompt=_GLOSSARY_SYSTEM_ZH,
        suffix_prompt=_GLOSSARY_SUFFIX_ZH,
        thinking_prompt=_GLOSSARY_THINKING_ZH,
        description="默认术语提取预设。",
        enabled=True,
        is_system=True,
    )


def _seeded_glossary_en() -> PromptPreset:
    return PromptPreset(
        id=DEFAULT_GLOSSARY_EN_ID,
        name="Default",
        kind=PromptKind.GLOSSARY,
        system_prompt=_GLOSSARY_SYSTEM_EN,
        suffix_prompt=_GLOSSARY_SUFFIX_EN,
        thinking_prompt=_GLOSSARY_THINKING_EN,
        description="Default glossary extraction preset.",
        enabled=True,
        is_system=True,
    )


def _seeded_glossary_review_zh() -> PromptPreset:
    return PromptPreset(
        id=DEFAULT_GLOSSARY_REVIEW_PRESET_ID,
        name="默认",
        kind=PromptKind.GLOSSARY_REVIEW,
        system_prompt=_GLOSSARY_REVIEW_SYSTEM_ZH,
        suffix_prompt=_GLOSSARY_REVIEW_SUFFIX_ZH,
        thinking_prompt=_GLOSSARY_REVIEW_THINKING_ZH,
        description="默认术语审查预设。",
        enabled=True,
        is_system=True,
    )


def _seeded_glossary_review_en() -> PromptPreset:
    return PromptPreset(
        id=DEFAULT_GLOSSARY_REVIEW_EN_ID,
        name="Default",
        kind=PromptKind.GLOSSARY_REVIEW,
        system_prompt=_GLOSSARY_REVIEW_SYSTEM_EN,
        suffix_prompt=_GLOSSARY_REVIEW_SUFFIX_EN,
        thinking_prompt=_GLOSSARY_REVIEW_THINKING_EN,
        description="Default glossary review preset.",
        enabled=True,
        is_system=True,
    )


def _seeded_translation_review_zh() -> PromptPreset:
    return PromptPreset(
        id=DEFAULT_TRANSLATION_REVIEW_PRESET_ID,
        name="默认",
        kind=PromptKind.TRANSLATION_REVIEW,
        system_prompt=_TRANSLATION_REVIEW_SYSTEM_ZH,
        description="默认译文复核预设。",
        is_system=True,
    )


def _seeded_translation_review_en() -> PromptPreset:
    return PromptPreset(
        id=DEFAULT_TRANSLATION_REVIEW_EN_ID,
        name="Default",
        kind=PromptKind.TRANSLATION_REVIEW,
        system_prompt=_TRANSLATION_REVIEW_SYSTEM_EN,
        description="Default translation review preset.",
        is_system=True,
    )


_COMIC_GUIDES = {
    PromptKind.COMIC_STORY: (guides.STORY_ZH, guides.STORY_EN),
    PromptKind.COMIC_TERMS: (guides.TERMS_ZH, guides.TERMS_EN),
    PromptKind.COMIC_TRANSLATION: (guides.TRANSLATION_ZH, guides.TRANSLATION_EN),
}


def _seeded_comic(kind: PromptKind) -> tuple[PromptPreset, ...]:
    chinese, english = _COMIC_GUIDES[kind]
    slug = kind.value.replace("_", "-")
    return (
        PromptPreset(id=f"default-{slug}-zh", name="默认", kind=kind, system_prompt=chinese, is_system=True),
        PromptPreset(id=f"default-{slug}-en", name="Default", kind=kind, system_prompt=english, is_system=True),
    )


def usual_comic_prompt(kind: PromptKind, language: str) -> PromptPreset:
    chinese, english = _seeded_comic(kind)
    return english if language == "en" else chinese


def seeded_presets(kind: PromptKind) -> tuple[PromptPreset, ...]:
    """Return all presets seeded into a fresh prompts.<kind>.json."""
    if kind in _COMIC_GUIDES:
        return _seeded_comic(kind)
    if kind is PromptKind.TRANSLATION:
        return (_seeded_translation_zh(), _seeded_translation_en())
    if kind is PromptKind.GLOSSARY:
        return (_seeded_glossary_zh(), _seeded_glossary_en())
    if kind is PromptKind.TRANSLATION_REVIEW:
        return (_seeded_translation_review_zh(), _seeded_translation_review_en())
    return (_seeded_glossary_review_zh(), _seeded_glossary_review_en())


def default_preset(kind: PromptKind) -> PromptPreset:
    """Return the primary default preset (used when nothing is selected)."""
    return seeded_presets(kind)[0]


def _default_preset_id(kind: PromptKind) -> str:
    if kind is PromptKind.TRANSLATION:
        return DEFAULT_TRANSLATION_PRESET_ID
    if kind is PromptKind.GLOSSARY:
        return DEFAULT_GLOSSARY_PRESET_ID
    if kind is PromptKind.TRANSLATION_REVIEW:
        return DEFAULT_TRANSLATION_REVIEW_PRESET_ID
    if kind in _COMIC_GUIDES:
        return _seeded_comic(kind)[0].id
    return DEFAULT_GLOSSARY_REVIEW_PRESET_ID

@dataclass(frozen=True)
class PromptPresetStore:
    """JSON-backed library of presets for one prompt kind.

    On a missing or empty file the store returns the full seeded library
    (currently a Chinese-instruction primary plus an English-instruction
    sibling). Once a file exists, only the primary default is re-injected
    if the user explicitly removed it; other seeded variants are left as
    the user shaped them.
    """

    path: Path
    kind: PromptKind

    def load(self) -> tuple[PromptPreset, ...]:
        if not self.path.exists():
            return seeded_presets(self.kind)
        try:
            raw = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise OSError(f"Cannot read prompt preset file: {self.path}") from exc
        if not raw.strip():
            return seeded_presets(self.kind)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Prompt preset file is not valid JSON: {self.path}"
            ) from exc
        if not isinstance(payload, list):
            raise ValueError(
                f"Prompt preset file must contain a JSON array: {self.path}"
            )
        stored = [PromptPreset.from_dict(item) for item in payload]
        wrong_kind = [p.id for p in stored if p.kind is not self.kind]
        if wrong_kind:
            raise ValueError(
                f"Preset kind mismatch in {self.path}: {wrong_kind!r} != {self.kind.value}"
            )
        # System presets (the seeded ZH/EN defaults) are sourced from
        # code, not disk: any time the source-tree prompts are edited
        # we want users to see the new copy immediately. The on-disk
        # version is fully ignored for system ids — including
        # ``enabled`` — so users can neither break a system preset by
        # toggling it off nor freeze its content at an old revision.
        # Custom presets pass through unchanged.
        seeded_by_id = {preset.id: preset for preset in seeded_presets(self.kind)}
        merged: list[PromptPreset] = []
        seen_seeded: set[str] = set()
        for preset in stored:
            if preset.id in seeded_by_id:
                merged.append(seeded_by_id[preset.id])
                seen_seeded.add(preset.id)
            else:
                merged.append(preset)
        # Re-inject any seeded presets that the user removed (or that
        # never made it into the on-disk store), preserving their
        # canonical order at the front.
        missing = [sp for sid, sp in seeded_by_id.items() if sid not in seen_seeded]
        if missing:
            merged = [*missing, *merged]
        return tuple(merged)

    def save(self, presets: Sequence[PromptPreset]) -> None:
        wrong_kind = [p.id for p in presets if p.kind is not self.kind]
        if wrong_kind:
            raise ValueError(
                f"Preset kind mismatch when saving: {wrong_kind!r} != {self.kind.value}"
            )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = [preset.to_dict() for preset in presets]
        import os

        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self.path)

    def get_active(self, selected_id: str | None) -> PromptPreset:
        """Resolve the active preset.

        The selected preset is used if it exists in the store and is enabled.
        Otherwise the primary seeded default for this kind is returned.
        """

        presets = self.load()
        if selected_id:
            for preset in presets:
                if preset.id == selected_id and preset.enabled:
                    return preset
        for preset in presets:
            if preset.id == _default_preset_id(self.kind):
                return preset
        return default_preset(self.kind)


__all__ = [
    "PromptKind",
    "PromptPreset",
    "PromptContext",
    "PromptPresetStore",
    "build_prompt",
    "default_preset",
    "seeded_presets",
    "usual_comic_prompt",
    "DEFAULT_TRANSLATION_PRESET_ID",
    "DEFAULT_GLOSSARY_PRESET_ID",
    "DEFAULT_GLOSSARY_REVIEW_PRESET_ID",
    "DEFAULT_TRANSLATION_EN_ID",
    "DEFAULT_GLOSSARY_EN_ID",
    "DEFAULT_GLOSSARY_REVIEW_EN_ID",
    "DEFAULT_TRANSLATION_REVIEW_EN_ID",
    "DEFAULT_TRANSLATION_REVIEW_PRESET_ID",
]
