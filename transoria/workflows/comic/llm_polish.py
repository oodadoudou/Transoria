from __future__ import annotations

import json
from dataclasses import dataclass, field, replace

from transoria.domain import Language, language_prompt_label, normalize_target_script
from transoria.llm.client import ChatRequest, LlmClient, LlmRequestError
from transoria.llm.config import ModelConfig
from transoria.prompts import PromptKind
from transoria.workflows.comic.guide import Guide
from transoria.workflows.comic.lines import tidy
from transoria.workflows.comic.llm_translator import ask_model, background, is_filtered, json_objects, shown
from transoria.workflows.comic.stages import ComicStageError, StoryNotes, TextLine, TightLine


# Written in the language of the result, like the task of the translator. Having to name the problem keeps the model from
# changing what has none; what it names is often wrong, so nobody is shown it.
CHECK_EN = """You are given the lines of a {source} comic with their {target} translation, in reading order. They were \
translated piece by piece. Read them through against the original and find the lines that are really wrong:
- the meaning is wrong, turned around, incomplete or added to;
- a left-out subject, "he", "she" or "you" is the wrong person;
- the tone does not fit who is speaking, how the two are related or what is happening, or it changes without reason;
- the same person or thing is called something else than before;
- a machine misread a letter of the original and the translation follows the mistake;
- a sentence that runs over several balloons does not read as one;
- nobody would say it like that in {target}.

Leave everything else alone. Another way to put it is no mistake, and neither is anything you are not sure of. \
speaker was judged by a machine: a wrong one is no mistake of the translation. Never add what the original does not say, \
such as who somebody is. \
Change only what is wrong, keep about the same length and the line breaks (\\n), and write names and terms exactly as \
listed. \
Lines without an id are only there to be read along.

Answer with one JSON object per wrong line and nothing else, one per line:
{{"id": "<id>", "problem": "<in {target}, a few words>", "translation": "<the corrected line>"}}
When nothing is wrong, answer {{}}."""

CHECK_ZH = """下面是一部{source}漫画的台词和{target}译文，按阅读顺序排列。译文是一段一段译出来的，现在对照原文从头读一遍，\
找出真正有问题的句子：
- 意思译错、译反、漏了或多了；
- 省略的主语、“他”“她”“你”指错了人；
- 语气和说话人、两人的关系或当时的情形不合，或者无缘无故变了；
- 同一个人、同一样东西，前后叫法不一样；
- 机器把原文认错了一个字，译文跟着错；
- 一句话分在几个气泡里，连起来读不通；
- {target}里没人会这么说。

其余的一律不动。换一种说法不算问题，拿不准的也不算。speaker 是机器判断的，标错了不算译文的问题。\
不要加原文没有的话，例如说明某人是谁。只改有问题的地方，长短和原来差不多，换行（\\n）照旧，名字和术语照列出的写。\
没有 id 的句子只供对照。

每个有问题的句子用一行 JSON 回答，不写别的：
{{"id": "<id>", "problem": "<用{target}写，几个字>", "translation": "<改好的译文>"}}
都没有问题就回答 {{}}。"""

JUDGE_EN = """For some lines of a {source} comic there are two {target} translations, a and b. Compare each with the \
original, word by word and in its scene, and say which one is right.
Answer "same" when both are right, when they only put it differently, or when it cannot be told from what is given. \
speaker was judged by a machine and may be wrong.

Answer with one JSON object and nothing else, holding every id once: {{"<id>": "a", "b" or "same"}}"""

JUDGE_ZH = """一部{source}漫画的几句台词各有两种{target}译文，a 和 b。把每句逐词对照原文，再放回当时的情形里看，说出哪一种译得对。
两种都对、只是说法不同，或者凭给出的内容判断不了，就答 "same"。speaker 是机器判断的，可能有错。

只用一个 JSON 对象回答，每个 id 恰好一次：{{"<id>": "a"、"b" 或 "same"}}"""

# A model cannot count the letters it writes, so it gives several versions and the program takes the longest that fits.
SHORTEN_EN = """These {target} translations of comic lines do not fit into their balloons. Put each one more briefly, in \
three versions, every one clearly shorter than the one before:
1. without what can be spared, about most characters long;
2. about three quarters of that, only the point of the line;
3. about half of that, the few words somebody would blurt out here.
most is the number of characters there is room for, spaces and punctuation included. All three keep the meaning, the tone \
and the speaker. Write names and terms exactly as listed, or leave them out where it stays clear who is meant.

Answer with one JSON object per line and nothing else: {{"<id>": ["<version 1>", "<version 2>", "<version 3>"]}}
Answer every id exactly once."""

SHORTEN_ZH = """这些漫画台词的{target}译文在气泡里放不下。把每句改短，写三个版本，一个比一个明显更短：
1. 省掉可有可无的字，大约 most 个字；
2. 大约是它的四分之三，只留这句话的重点；
3. 大约是它的一半，只剩这时候会脱口而出的几个字。
most 是放得下的字数，标点和空格都算。三个版本的意思、语气和说话的人都不变。\
名字和术语照列出的写；不写也清楚在说谁的，可以省掉。

每句用一个 JSON 对象回答，不写别的：{{"<id>": ["<版本 1>", "<版本 2>", "<版本 3>"]}}
每个 id 恰好回答一次。"""

OWN = {True: "What this translation should read like:", False: "这部漫画的翻译要求："}


def _with_translation(line: TextLine) -> str:
    number = {"id": line.id} if line.id else {}
    return shown(line, **number, kind=line.kind, text=line.text, translation=line.translation)


def _versions(value: object, target: Language) -> list[str]:
    texts = value if isinstance(value, list) else [value]
    return [normalize_target_script(tidy(text), target) for text in texts if isinstance(text, str)]


@dataclass(frozen=True)
class LlmComicPolisher:
    """Checks and shortens by the same rules the translation was made by."""

    client: LlmClient
    model: ModelConfig
    guide: Guide = field(default_factory=lambda: Guide.usual(PromptKind.COMIC_TRANSLATION))

    def release(self) -> None:
        return None

    async def check(
        self,
        lines: tuple[TextLine, ...],
        before: tuple[TextLine, ...],
        source: Language,
        target: Language,
        notes: StoryNotes,
    ) -> dict[str, str]:
        asked = [_with_translation(line) for line in lines]
        prompt = "\n".join([*background(before, notes), "Check:", *asked])
        raw = await self._ask(CHECK_EN if target is Language.ENGLISH else CHECK_ZH, prompt, source, target, "comic check")
        answers = json_objects(raw)
        if not answers:
            raise ComicStageError("the model gave no usable check")
        known = {line.id: line for line in lines if line.id}
        fixes = {
            item["id"]: normalize_target_script(tidy(item["translation"]), target)
            for item in answers
            if isinstance(item.get("id"), str) and item["id"] in known and isinstance(item.get("translation"), str)
        }
        fixes = {number: fix for number, fix in fixes.items() if fix not in ("", known[number].translation)}
        return await self._confirmed(fixes, lines, before, source, target, notes) if fixes else {}

    async def _confirmed(
        self,
        fixes: dict[str, str],
        lines: tuple[TextLine, ...],
        before: tuple[TextLine, ...],
        source: Language,
        target: Language,
        notes: StoryNotes,
    ) -> dict[str, str]:
        """Who looks for mistakes finds some that are none. Not told which one is new, the model takes back about half."""
        # The new one is not always in the same place, for the first of two is chosen more often.
        is_first = {number: index % 2 == 1 for index, number in enumerate(fixes)}
        pairs = []
        for line in lines:
            if line.id in fixes:
                texts = (fixes[line.id], line.translation)
                first, second = texts if is_first[line.id] else reversed(texts)
                pairs.append(shown(line, id=line.id, kind=line.kind, text=line.text, a=first, b=second))
        scene = [_with_translation(replace(line, id="")) for line in lines if line.id not in fixes]
        prompt = "\n".join([*background(before, notes), "The lines around them:", *scene, "", "Compare:", *pairs])
        raw = await self._ask(JUDGE_EN if target is Language.ENGLISH else JUDGE_ZH, prompt, source, target, "comic check")
        chosen = {key: value for item in json_objects(raw) for key, value in item.items()}
        return {number: fix for number, fix in fixes.items() if chosen.get(number) == ("a" if is_first[number] else "b")}

    async def shorten(
        self, lines: tuple[TightLine, ...], source: Language, target: Language, notes: StoryNotes
    ) -> dict[str, tuple[str, ...]]:
        asked = [
            json.dumps(
                {
                    "id": line.id,
                    "text": line.text,
                    "translation": line.translation,
                    "most": line.most,
                    **({"speaker": line.speaker} if line.speaker else {}),
                },
                ensure_ascii=False,
            )
            for line in lines
        ]
        prompt = "\n".join([*background((), notes), "Shorten:", *asked])
        raw = await self._ask(
            SHORTEN_EN if target is Language.ENGLISH else SHORTEN_ZH, prompt, source, target, "comic shortening"
        )
        wanted = {line.id for line in lines}
        answers = {key: value for item in json_objects(raw) for key, value in item.items() if key in wanted}
        return {key: tuple(_versions(value, target)) for key, value in answers.items()}

    async def _ask(self, task: str, prompt: str, source: Language, target: Language, label: str) -> str:
        languages = {"source": language_prompt_label(source), "target": language_prompt_label(target)}
        own = self.guide.own(source, target)
        rules = f"{task.format(**languages)}\n\n{OWN[target is Language.ENGLISH]}\n{own}" if own else task.format(**languages)
        request = ChatRequest(model=self.model, system_prompt=rules, user_prompt=prompt, log_label=label)
        try:
            return await ask_model(self.client, request)
        except LlmRequestError as exc:
            if is_filtered(exc):
                raise ComicStageError("the model refused these lines") from exc
            raise
