from __future__ import annotations

import json
from dataclasses import dataclass, field

from transoria.domain import Language, normalize_target_script
from transoria.llm.client import (
    ChatRequest,
    LlmClient,
    LlmRequestError,
    LlmTruncatedResponseError,
)
from transoria.llm.config import ModelConfig
from transoria.llm.retry import is_transient_llm_error, retry_async
from transoria.prompts import PromptKind
from transoria.workflows.comic.guide import Guide
from transoria.workflows.comic.stages import ComicStageError, StoryNotes, TextLine


# Rate limits are counted per minute; six waits add up to about one.
TRANSPORT_RETRIES = 6
ASKS_PER_BATCH = 2
FILTER_SIGNS = ("content_filter", "content exists risk", "sensitivecontent")

ANSWER_FORM = """About the lines you are given:
- They were read from the pictures by a machine, in reading order, and may contain misread letters: \
translate what the author evidently wrote.
- kind "sfx" is a sound effect. "sign" is writing inside the scene. "aside" is small text outside balloons: \
a remark, sign or sound.
- speaker is who says or thinks the line. When none is given, do not invent one. A sound effect without a speaker is \
the noise or the movement itself: write it as a sound effect, not as words somebody says.
- Write names and terms exactly as listed.
- before is a translation the person wants replaced by a better one, and wish is what they want of the new one.

Answer with one JSON object per line and nothing else: {"<id>": "<translation>"}
Answer every id exactly once."""


@dataclass(frozen=True)
class LlmComicTranslator:
    client: LlmClient
    model: ModelConfig
    guide: Guide = field(default_factory=lambda: Guide.usual(PromptKind.COMIC_TRANSLATION))

    async def translate(
        self,
        lines: tuple[TextLine, ...],
        before: tuple[TextLine, ...],
        source: Language,
        target: Language,
        notes: StoryNotes = StoryNotes(),
    ) -> dict[str, str]:
        prompt = f"{self.guide.rules(source, target)}\n\n{ANSWER_FORM}"
        answers = await self._answers(prompt, lines, before, notes)
        if not answers:
            raise ComicStageError("the model gave no usable translation")
        return {line_id: normalize_target_script(text, target) for line_id, text in answers.items()}

    def release(self) -> None:
        return None

    async def _answers(
        self, prompt: str, lines: tuple[TextLine, ...], before: tuple[TextLine, ...], notes: StoryNotes
    ) -> dict[str, str]:
        answers: dict[str, str] = {}
        rest = lines
        try:
            for _ in range(ASKS_PER_BATCH):
                answers = {**answers, **read_answers(await self._ask(prompt, rest, before, notes), rest)}
                rest = _unanswered(lines, answers)
                if not rest:
                    break
            return answers
        except LlmRequestError as exc:
            if not is_filtered(exc):
                raise
            answers = {**answers, **read_answers(getattr(exc, "partial_response", ""), rest)}
        # One refused sentence must not take the others with it, so narrow down to it.
        rest = _unanswered(lines, answers)
        if before and rest:
            return {**answers, **await self._answers(prompt, rest, (), StoryNotes(names=notes.names))}
        if len(rest) > 1:
            half = len(rest) // 2
            for part in (rest[:half], rest[half:]):
                answers = {**answers, **await self._answers(prompt, part, (), StoryNotes(names=notes.names))}
        return answers

    async def _ask(
        self, prompt: str, lines: tuple[TextLine, ...], before: tuple[TextLine, ...], notes: StoryNotes
    ) -> str:
        request = ChatRequest(
            model=self.model,
            system_prompt=prompt,
            user_prompt=user_prompt(lines, before, notes),
            log_label="comic translation",
        )
        return await ask_model(self.client, request)


async def ask_model(client: LlmClient, request: ChatRequest) -> str:
    try:
        response = await retry_async(
            lambda: client.chat(request),
            transport_retry_attempts=TRANSPORT_RETRIES,
            should_retry=lambda exc: is_transient_llm_error(exc) or getattr(exc, "code", "") == "llm.rate_limited",
        )
    except LlmTruncatedResponseError as exc:
        return exc.partial_response
    return response.content


def read_answers(raw: str, lines: tuple[TextLine, ...]) -> dict[str, str]:
    """Only complete answers under ids that were asked for: a repaired or shifted one looks just as good."""
    wanted = {line.id for line in lines}
    answers: dict[str, str] = {}
    for item in json_objects(raw):
        if not wanted.issuperset(item) or not answers.keys().isdisjoint(item):
            return {}
        texts = {key: value for key, value in item.items() if isinstance(value, str) and value.strip()}
        answers = {**answers, **texts}
    return answers


def json_objects(raw: str) -> list[dict[str, object]]:
    objects = []
    for piece in (raw.strip(), *raw.splitlines()):
        try:
            value = json.loads(piece.strip().rstrip(","), object_pairs_hook=_without_repeats)
        except ValueError:
            continue
        if isinstance(value, dict):
            objects.append(value)
            if piece == raw.strip():
                break
    return objects


def _without_repeats(pairs: list[tuple[str, object]]) -> dict[str, object]:
    if len(dict(pairs)) != len(pairs):
        raise ValueError("repeated id")
    return dict(pairs)


def _unanswered(lines: tuple[TextLine, ...], answers: dict[str, str]) -> tuple[TextLine, ...]:
    return tuple(line for line in lines if line.id not in answers)


def is_filtered(exc: LlmRequestError) -> bool:
    message = str(exc).casefold()
    return exc.code == "llm.content_filter" or ("http 400" in message and any(sign in message for sign in FILTER_SIGNS))


def user_prompt(lines: tuple[TextLine, ...], before: tuple[TextLine, ...], notes: StoryNotes = StoryNotes()) -> str:
    wanted = [shown(line, id=line.id, kind=line.kind, text=line.text, **_wish(line)) for line in lines]
    return "\n".join([*background(before, notes), "Translate:", *wanted])


def background(before: tuple[TextLine, ...], notes: StoryNotes) -> list[str]:
    scene = ["What happens here:", *notes.scenes, ""] if notes.scenes else []
    people = [json.dumps({"name": who.name, "about": who.about}, ensure_ascii=False) for who in notes.people]
    names = [json.dumps({name: written}, ensure_ascii=False) for name, written in notes.names]
    earlier = [shown(line, text=line.text, translation=line.translation) for line in before]
    return [
        *scene,
        *(["People:", *people, ""] if people else []),
        *(["Names and terms, always written like this:", *names, ""] if names else []),
        *(["Earlier lines, for context only:", *earlier, ""] if earlier else []),
    ]


def _wish(line: TextLine) -> dict[str, str]:
    return {key: value for key, value in (("before", line.translation), ("wish", line.wish)) if value}


def shown(line: TextLine, **parts: str) -> str:
    return json.dumps({**parts, **({"speaker": line.speaker} if line.speaker else {})}, ensure_ascii=False)
