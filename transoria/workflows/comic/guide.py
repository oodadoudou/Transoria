from __future__ import annotations

from dataclasses import dataclass

from transoria.domain import Language, language_prompt_label
from transoria.prompts import PromptContext, PromptKind, PromptPreset, build_prompt, default_preset


# What always holds comes from the program; a preset only says how to go about it.
# Written in the language of the result, which gives the more natural lines.
TASKS_EN = {
    PromptKind.COMIC_STORY: """Read a {source} comic from start to end before it is translated into {target}, so that \
the translator knows who is speaking and what is going on. Write notes, descriptions and summaries in {target}.""",
    PromptKind.COMIC_TERMS: """Find the words in the text of a {source} comic that have to be translated the same way \
throughout, and decide how each is written in {target}. Write categories and notes in {target}. Sound effects and \
interjections are never such words. Most passages hold only a few, and many hold none.""",
    PromptKind.COMIC_TRANSLATION: """You translate the {source} text of a comic into {target}. The reader takes in the \
picture and the balloon together, so each line should be what this character would really say at this moment, with the \
meaning, tone and force of the original.

Read the whole scene before writing: who is talking to whom, how they are related, what is happening. Work out from the \
context who a left-out subject, "he", "she" or "you" is. Where it cannot be told, stay as open as the original. The speaker \
was judged from the picture; when the words clearly say otherwise, follow the words. The text was \
read by a machine: when a word makes no sense, consider a mistaken letter and translate what the author wrote.

Say as much as the original says and no more: no explanations, no added motives or feelings, nothing softened, no short \
reply, repetition or filler dropped. What is only hinted at stays a hint. Negations, questions and how strongly something \
is said must not change.

When a sentence runs over several balloons, translate in each only its own part, so that together they read as one. \
A name without a given translation is still written in {target}, never half in the original. Leave no {source} text \
behind unless it belongs there, such as a brand.

Before you answer, compare with the original once more: is the meaning the same, is the right person speaking, does it \
sound like something people say in {target}?

How this translation should read; where it differs from the above, follow this:""",
}
TASKS_ZH = {
    PromptKind.COMIC_STORY: """翻译一部{source}漫画之前，先从头到尾读一遍，让译者知道谁在说话、发生了什么。\
说明、描述和概括都用{target}写。""",
    PromptKind.COMIC_TERMS: """从一部{source}漫画的文字里找出需要全书统一译法的词，并定下{target}译名。\
类别和说明都用{target}写。拟声词和叹词从来不算。多数段落里只有几个这样的词，也常常一个都没有。""",
    PromptKind.COMIC_TRANSLATION: """你是漫画译者，把{source}台词译成{target}。读者边看画面边读气泡，\
译文要像这个人物在这一刻真的会说的话，意思、语气和分寸都和原文一致。

先读完整段，弄清谁在对谁说、两人是什么关系、正在发生什么，再动笔。省略的主语、“他”“她”“你”指谁，都从上下文判断；\
判断不了，译文也照样留白，不替原文指定。说话人是看图判断的，和台词明显矛盾时以台词为准。\
文字是机器认的，有一个字读不通时，先想它是不是认错了相像的字，按作者本来写的译。

原文说了几分就译几分：不解释，不补充动机和情绪，不淡化，不漏掉短促的回应、重复和口头语。\
没说透的，译文也不说透；否定、疑问和语气的强弱不能变。

先想这句话在这里是什么意思，再用{target}里同样场合会说的话写出来。\
一句话分在几个气泡里时，每个气泡只译自己的那部分，并让连起来读是通顺的一句。\
没有给出译名的名字也要译出来，不留半个原文。不留{source}原文，除非本来就该保留，例如品牌。

交出前对照原文看一遍：意思有没有变，话是不是对的人在说，读出来像不像人话。

下面是这次翻译的具体要求，和上面不一致时以下面为准：""",
}


@dataclass(frozen=True)
class Guide:
    """A task and the part of its prompt a person can rewrite."""

    preset: PromptPreset

    @classmethod
    def usual(cls, kind: PromptKind) -> Guide:
        return cls(default_preset(kind))

    def rules(self, source: Language, target: Language) -> str:
        tasks = TASKS_EN if target is Language.ENGLISH else TASKS_ZH
        task = tasks[self.preset.kind].format(
            source=language_prompt_label(source), target=language_prompt_label(target)
        )
        return f"{task}\n\n{self.own(source, target)}".strip()

    def own(self, source: Language, target: Language) -> str:
        languages = PromptContext(
            source_language=language_prompt_label(source), target_language=language_prompt_label(target)
        )
        return build_prompt(self.preset, languages).strip()
