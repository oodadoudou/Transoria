from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field

from transoria.domain import Language, language_prompt_label, normalize_target_script
from transoria.llm.client import ChatRequest, LlmClient, LlmRequestError
from transoria.llm.config import ModelConfig
from transoria.prompts import PromptKind
from transoria.workflows.comic.guide import Guide
from transoria.workflows.comic.llm_picture_reader import data_url, require_pictures
from transoria.workflows.comic.llm_translator import ask_model, is_filtered, json_objects
from transoria.workflows.comic.project import Character, Term
from transoria.workflows.comic.stages import ComicStageError, SceneRead, SceneRefused, SceneView, StoryReview, TextLine


# The texts go along as text; the picture only has to show who is who, and small ones upload much faster.
SCENE_QUALITY = 70
# What a reader of the words alone could take for something that is said.
UNSPOKEN_KINDS = ("sfx", "sign")
STORY_LABEL = "comic story"
TERMS_LABEL = "comic terms"

UNSPOKEN = """The sound of a thing, a step, a movement, a touch, the surroundings or a mood is uttered by nobody, even when \
somebody causes it or stands beside it; nor is writing in the picture. What comes out of a mouth or goes through a mind \
does have a speaker, however short and however it is drawn: words, a groan, a gasp, a sob, a laugh, a speechless "..."."""

SCENE_FORM = """The pictures come in reading order. A red number stands next to each text that has to be translated; \
the same numbers are listed under the picture.

Answer with one JSON object and nothing else:
{{"speakers": {{"<number>": "<character id>"}}, "characters": [{{"id": "c1", "name": "", "about": ""}}], \
"names": [], "corrections": {{}}, "outside": {{}}, "summary": ""}}

speakers: who says or thinks each text. "" when nobody utters it, and when it cannot be told. {unspoken}
characters: people who are new here, or about whom you now know more. The same person keeps their id; \
new people get the next free id. \
name: exactly as the {source} text writes it, or the few words in {target}; never empty. \
about: repeat what is still true, because it replaces the earlier note.
names: exactly as written in these texts.
corrections: the number and the right text, only where the listing is wrong.
outside: marks that somebody who scanned, translated or shares the comic stamped on its pages to name themselves, \
such as a scanlation group or a website: the number and the name of that group or website as it stands there. \
Titles, credits, writing in the scene and everything else that came with the comic from its author, studio or publisher \
belong to the comic. Usually there are none.{novel}"""

REVIEW_PROMPT = """You have read a whole {source} comic scene by scene, and noted who says each text. \
Some of it was guessed before the story was known. Go through all of it again and correct it, \
so that it can be translated into {target}.
Look for: one person noted as two; a name or nickname given to the wrong person (a name that is called out \
belongs to the person spoken to); a narrator who turns out to be one of the characters; answers and questions \
given to the same person; one name spelled in several ways because a machine misread similar letters; an ordinary word taken for a name.

Answer with one JSON object and nothing else:
{{"characters": [{{"id": "c1", "name": "", "about": ""}}], "speakers": {{"<number>": "<character id>"}}, \
"spelling": {{"<number>": {{"<misread name>": "<right name>"}}}}}}

characters: the people whose note has to change. name: the full name as the {source} text writes it, or a few \
words in {target} for somebody who is never called by name. \
about: in {target}, at most two sentences: sex, looks, other names and nicknames, how they are related to the others, \
how they talk and to whom politely or casually.
speakers: only the numbers whose speaker was wrong, or missing from words that somebody says; "" when it cannot be told. \
{unspoken} The kind was judged from the picture and can be wrong.
spelling: every text in which a name was misread, with that name as it stands there and its right spelling. \
Leave out texts where the same letters are an ordinary word.{novel}{own}"""

NOVEL_NOTE = """

The comic belongs to a novel that is already translated. These are its people:
"""

CAST_PROMPT = """These are passages from a novel in {target}. A comic that belongs to it is about to be translated. \
List the people who matter, one per line, in {target}: name; other names and nicknames, and who uses them; sex; looks; \
who they are to each other; how they talk and to whom politely or casually. Only what the passages say. \
At most twelve people and one or two sentences for each. Answer with the list and nothing else."""

NAMES_PROMPT = """Decide how the names in a {source} comic are written in {target}. They will be written that way \
from the first page to the last.
{novel}Use the usual way to write such names in {target}. Different forms of one person's name must \
fit together, and a nickname should keep its joke. A name without a usual way to write it goes by its sound. \
Copying the {source} letters is no translation.

Answer with one JSON object and nothing else, holding every name exactly once: {{"<name>": "<{target}>"}}{own}"""

TERMS_FORM = """You are given some of the lines, and the words already decided. List a decided word again only to \
say what it is, with the same translation.

Answer with one JSON object per word and nothing else, one per line:
{{"src": "<as in the lines>", "dst": "<{target}>", "type": "<category>", "note": "<note>"}}
dst is the word in {target}: one that has no usual translation goes by its sound or its meaning. Copying the {source} \
letters is no translation.
When there is nothing to list, answer {{}}."""

WORDS_PROMPT = """While a {source} comic was read, these words were noted as names, some of them by mistake. \
Each comes with lines it is used in. Say for each what it is there.

"name": a person, animal, place, group or thing is called this, also by a nickname that is an ordinary word otherwise. \
Somebody is addressed with it, or it is spoken about as somebody or something of that name.
"word": the lines only use its ordinary meaning, for example to describe something or to react to it. \
Capitals prove nothing, because comics are often lettered in them.
When it is a name in one line, or could well be one, answer "name".

Answer with one JSON object and nothing else, holding every word exactly once: {{"<word>": "name" or "word"}}"""

NOVEL_RULE = """The comic belongs to a novel that is already translated. Passages from it are given: \
a name that appears there must be written the way the novel writes it.
"""


@dataclass(frozen=True)
class LlmStoryReader:
    client: LlmClient
    model: ModelConfig
    guide: Guide = field(default_factory=lambda: Guide.usual(PromptKind.COMIC_STORY))

    def __post_init__(self) -> None:
        require_pictures(self.model)

    def release(self) -> None:
        return None

    async def meet_cast(self, novel: str, target: Language) -> str:
        instructions = CAST_PROMPT.format(target=language_prompt_label(target))
        return (await _ask(self.client, self.model, STORY_LABEL, instructions, novel)).strip()

    async def read_scene(
        self,
        views: tuple[SceneView, ...],
        known: tuple[Character, ...],
        earlier: tuple[str, ...],
        cast: str,
        source: Language,
        target: Language,
    ) -> SceneRead:
        parts: list[dict[str, object]] = [{"type": "text", "text": _known(known, earlier)}]
        for number, view in enumerate(views, 1):
            texts = [json.dumps({"number": line.id, "text": line.text}, ensure_ascii=False) for line in view.lines]
            parts.append({"type": "text", "text": f"Picture {number}:"})
            parts.append({"type": "image_url", "image_url": {"url": data_url(view.picture, quality=SCENE_QUALITY)}})
            parts.append({"type": "text", "text": "\n".join(texts) or "(no text)"})
        form = SCENE_FORM.format(**_labels(source, target), novel=_note(cast))
        rules = self.guide.rules(source, target)
        return _scene(_one(await _ask(self.client, self.model, STORY_LABEL, f"{rules}\n\n{form}", parts)))

    async def review(
        self,
        lines: tuple[TextLine, ...],
        people: tuple[Character, ...],
        scenes: tuple[str, ...],
        cast: str,
        source: Language,
        target: Language,
    ) -> StoryReview:
        texts = [
            json.dumps(
                {
                    "number": line.id,
                    "speaker": line.speaker,
                    **({"kind": line.kind} if line.kind in UNSPOKEN_KINDS else {}),
                    "text": line.text,
                },
                ensure_ascii=False,
            )
            for line in lines
        ]
        prompt = "\n".join([_known(people, scenes), "Texts:", *texts])
        instructions = REVIEW_PROMPT.format(
            **_labels(source, target), novel=_note(cast), own=_own_rules(self.guide, source, target)
        )
        answer = _one(await _ask(self.client, self.model, STORY_LABEL, instructions, prompt))
        return StoryReview(_people(answer), _texts(answer, "speakers"), _spelling(answer))


@dataclass(frozen=True)
class LlmTermReader:
    client: LlmClient
    model: ModelConfig
    guide: Guide = field(default_factory=lambda: Guide.usual(PromptKind.COMIC_TERMS))

    def release(self) -> None:
        return None

    async def ordinary_words(self, names: Mapping[str, tuple[str, ...]], source: Language) -> set[str]:
        # Asked without the notes on people: a word already noted as somebody's name is believed to be one.
        prompt = "\n".join(json.dumps({"word": name, "lines": lines}, ensure_ascii=False) for name, lines in names.items())
        instructions = WORDS_PROMPT.format(source=language_prompt_label(source))
        answer = _one(await _ask(self.client, self.model, TERMS_LABEL, instructions, prompt))
        return {name for name, kind in answer.items() if name in names and kind == "word"}

    async def choose_names(
        self,
        names: Mapping[str, tuple[str, ...]],
        people: tuple[Character, ...],
        novel: str,
        source: Language,
        target: Language,
    ) -> dict[str, str]:
        wanted = [json.dumps({"name": name, "used in": lines}, ensure_ascii=False) for name, lines in names.items()]
        passages = ["Passages from the translated novel:", novel, ""] if novel else []
        prompt = "\n".join([_known(people, ()), *passages, "Names:", *wanted])
        instructions = NAMES_PROMPT.format(
            **_labels(source, target), novel=NOVEL_RULE if novel else "", own=_own_rules(self.guide, source, target)
        )
        answer = _one(await _ask(self.client, self.model, TERMS_LABEL, instructions, prompt))
        return {
            name: normalize_target_script(written, target)
            for name, written in answer.items()
            if name in names and isinstance(written, str)
        }

    async def find_terms(
        self, lines: tuple[str, ...], known: Mapping[str, str], novel: str, source: Language, target: Language
    ) -> dict[str, Term]:
        decided = [json.dumps({name: written}, ensure_ascii=False) for name, written in known.items()]
        passages = ["Passages from the translated novel:", novel, ""] if novel else []
        prompt = "\n".join([*passages, "Already decided:", *(decided or ["(none)"]), "", "Lines:", *lines])
        form = TERMS_FORM.format(**_labels(source, target))
        rules = "\n\n".join(part for part in (self.guide.rules(source, target), NOVEL_RULE if novel else "", form) if part)
        answers = json_objects(_without_fence(await _ask(self.client, self.model, TERMS_LABEL, rules, prompt)))
        if not answers:
            raise ComicStageError("the model gave no usable list of terms")
        return {
            item["src"]: Term(
                normalize_target_script(item["dst"].strip(), target), _text(item, "type", target), _text(item, "note", target)
            )
            for item in answers
            if isinstance(item.get("src"), str) and isinstance(item.get("dst"), str)
        }


async def _ask(client: LlmClient, model: ModelConfig, label: str, instructions: str, content: object) -> str:
    request = ChatRequest(
        model=model,
        system_prompt=instructions,
        user_prompt=content,  # type: ignore[arg-type]
        log_label=label,
    )
    try:
        return await ask_model(client, request)
    except LlmRequestError as exc:
        if is_filtered(exc):
            raise SceneRefused("the model refused this scene") from exc
        raise


def _one(raw: str) -> dict[str, object]:
    found = json_objects(_without_fence(raw))
    if len(found) != 1:
        raise ComicStageError("the model gave no usable notes on this scene")
    return found[0]


def _labels(source: Language, target: Language) -> dict[str, str]:
    labels = {"source": language_prompt_label(source), "target": language_prompt_label(target)}
    return {**labels, "unspoken": UNSPOKEN}


def _own_rules(guide: Guide, source: Language, target: Language) -> str:
    """Only what a person wrote themselves; the usual rules are in the prompt already."""
    own = "" if guide.preset.is_system else guide.own(source, target)
    return f"\n\nWhat the person who ordered this translation wants:\n{own}" if own else ""


def _text(item: Mapping[str, object], key: str, target: Language) -> str:
    value = item.get(key)
    return normalize_target_script(" ".join(value.split()), target) if isinstance(value, str) else ""


def _known(people: tuple[Character, ...], earlier: tuple[str, ...]) -> str:
    cast = [json.dumps({"id": who.id, "name": who.name, "about": who.about}, ensure_ascii=False) for who in people]
    return "\n".join(["Characters so far:", *(cast or ["(none)"]), "What happened before:", *(earlier or ("(start)",))])


def _without_fence(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```") and text.endswith("```"):
        return text.partition("\n")[2][:-3].strip()
    return text


def _note(cast: str) -> str:
    return NOVEL_NOTE + cast if cast else ""


def _scene(answer: dict[str, object]) -> SceneRead:
    if not isinstance(answer.get("speakers"), dict):
        raise ComicStageError("the model did not say who is speaking")
    names = answer.get("names")
    return SceneRead(
        summary=str(answer.get("summary") or ""),
        characters=_people(answer),
        names=tuple(name for name in (names if isinstance(names, list) else []) if isinstance(name, str)),
        speakers=_texts(answer, "speakers"),
        corrections=_texts(answer, "corrections"),
        outside=_texts(answer, "outside"),
    )


def _people(answer: dict[str, object]) -> tuple[Character, ...]:
    people = answer.get("characters")
    return tuple(
        Character(str(who.get("id") or ""), str(who.get("name") or ""), str(who.get("about") or ""))
        for who in (people if isinstance(people, list) else [])
        if isinstance(who, dict)
    )


def _spelling(answer: dict[str, object]) -> dict[str, dict[str, str]]:
    value = answer.get("spelling")
    return {str(number): _texts(value, number) for number in value} if isinstance(value, dict) else {}


def _texts(answer: dict[str, object], key: str) -> dict[str, str]:
    value = answer.get(key)
    return {str(name): str(text or "") for name, text in value.items()} if isinstance(value, dict) else {}
