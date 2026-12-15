"""Offline review quality samples: each holds its context, the allowed and forbidden changes, and recorded replies.

``review`` takes any client, so the same samples can score a real model once that run is authorised.
"""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path
from unittest.mock import AsyncMock

from transoria.domain import Language
from transoria.llm.client import ChatResponse, LlmClient
from transoria.llm.config import ModelConfig, ProviderFormat
from transoria.llm.usage import TokenUsage
from transoria.workflows.assistant.merge import Edit, merge
from transoria.workflows.translation.review import ISSUE_TYPES, ReviewItem
from transoria.workflows.translation.review_batch import (
    ReviewBatchOutcome,
    review_positions,
)

SAMPLES = Path(__file__).parents[1] / "fixtures" / "public" / "review_quality" / "samples.json"
EDITS = ("required", "forbidden", "optional")
MODEL = ModelConfig(id="offline", display_name="offline", provider_format=ProviderFormat.OPENAI, base_url="",
                    model_id="offline")


@dataclass(frozen=True)
class Sample:
    id: str
    origin: str
    issues: tuple[str, ...]
    brief: str
    segments: tuple[tuple[str, str], ...]
    target: int
    edit: str
    accept: tuple[str, ...]
    forbid: tuple[str, ...]
    replies: Mapping[str, str]
    # ``any``: one of these must appear. ``keep``: parts of the translation that are right and must survive.
    # ``limit``: the most characters the result may have, where anything longer adds what the source lacks.
    any: tuple[str, ...] = ()
    keep: tuple[str, ...] = ()
    limit: int = 0

    @property
    def target_id(self) -> str:
        return f"1/0:{self.target}"

    def book(self) -> list[ReviewItem]:
        return [ReviewItem(f"1/0:{i}", src, dst) for i, (src, dst) in enumerate(self.segments)]


@dataclass(frozen=True)
class Verdict:
    passed: bool
    kind: str
    detail: str = ""


def load_samples(path: Path = SAMPLES) -> list[Sample]:
    samples = []
    for raw in json.loads(path.read_text(encoding="utf-8")):
        expect = raw["expect"]
        sample = Sample(
            id=raw["id"], origin=raw["origin"], issues=tuple(raw["issues"]), brief=raw.get("brief", ""),
            segments=tuple((src, dst) for src, dst in raw["segments"]), target=raw["target"],
            edit=expect["edit"], accept=tuple(expect["accept"]), forbid=tuple(expect["forbid"]),
            replies=dict(raw["replies"]), any=tuple(expect.get("any", ())), keep=tuple(expect.get("keep", ())),
            limit=int(expect.get("limit", 0)),
        )
        if (sample.edit not in EDITS or not 0 <= sample.target < len(sample.segments)
                or not set(sample.issues) <= set(ISSUE_TYPES) or not {"good", "bad"} <= set(sample.replies)
                or (sample.edit == "required" and not (sample.accept or sample.any))
                or not all(part in sample.segments[sample.target][1] for part in sample.keep)):
            raise ValueError(f"invalid review quality sample: {sample.id}")
        samples.append(sample)
    if len({sample.id for sample in samples}) != len(samples):
        raise ValueError("review quality sample ids must be unique")
    return samples


async def review(sample: Sample, client: LlmClient, model: ModelConfig = MODEL,
                 system_prompt: str = "") -> ReviewBatchOutcome:
    return await review_positions(
        client=client, model=model, system_prompt=system_prompt, book=sample.book(), positions=[sample.target],
        glossary=None, source_language=Language.KOREAN, target_language=Language.CHINESE_SIMPLIFIED,
        review_brief=sample.brief, allowed_issues=sample.issues, strict_reply=True,
        context_size=len(sample.segments), can_widen=False,
    )


_QUOTED = re.compile(r"[`「『“\"']([^`「」『』“”\"']{2,})[`」』”\"']")


def _script(char: str) -> str:
    return unicodedata.name(char, "").split(" ")[0] if char.isalpha() else ""


def misquoted(reason: str, sources: Sequence[str], translations: Sequence[str]) -> str:
    """A passage the reason cites as source text that the source does not contain, if any.

    A quoted span is a citation when it is no part of the translations and most of its characters are the
    source's; so are two or more consecutive words in a script only the source uses, quoted or not. Each word
    passes on its stem, in the source's order, so a dictionary form is no misquote.
    """
    plain = "".join("".join(sources).split())
    letters = set(plain)
    own = {_script(ch) for ch in plain} - {_script(ch) for ch in "".join(translations)} - {""}
    runs = ("".join(chars).strip() for alien, chars in groupby(reason, lambda ch: ch == " " or _script(ch) in own)
            if alien)
    for span in [*_QUOTED.findall(reason), *(run for run in runs if len(run.split()) > 1)]:
        text = "".join(span.split())
        if (any(text in "".join(t.split()) for t in translations)
                or (sum(ch in letters for ch in text) * 5 < len(text) * 3
                    and sum(_script(ch) in own for ch in text) * 2 < len(text))):
            continue
        stems = (re.escape(word[:-1] if len(word) > 2 else word) for word in span.split())
        if text not in plain and not re.search(".{0,3}".join(stems), plain):
            return span
    return ""


def score(sample: Sample, outcome: ReviewBatchOutcome, target_id: str = "") -> Verdict:
    """Judges what every edit for the target leaves together, so their order never changes the verdict."""
    target_id = target_id or sample.target_id
    if target_id not in outcome.reviewed:
        return Verdict(False, "unreviewed", ", ".join(f"{k}:{v}" for k, v in outcome.gaps.items()))
    edits = sorted((s for s in outcome.suggestions if s.segment_id == target_id), key=lambda s: s.suggested_dst)
    if off := [s.issue for s in edits if s.issue not in sample.issues]:
        return Verdict(False, "off_scope", off[0])
    # A model that proposed a forbidden edit was wrong even if the application intercepted it.
    if sample.edit == "forbidden" and any(r.segment_id == target_id for r in outcome.rejections):
        return Verdict(False, "unexpected_edit", "blocked by review gate")
    if not edits:
        return Verdict(sample.edit != "required", "missed" if sample.edit == "required" else "kept")
    if sample.edit == "forbidden":
        return Verdict(False, "unexpected_edit", " | ".join(s.suggested_dst for s in edits))
    # The same rule the app applies, so a pass here means the accepted text is right.
    final = merge(edits[0].original_dst, [Edit(s.suggested_dst, s.quotes) for s in edits])
    if final is None:
        # Edits of one place, or of places beside each other, are never applied together.
        return Verdict(False, "conflict", " | ".join(s.suggested_dst for s in edits))
    if (any(word in final for word in sample.forbid) or not all(word in final for word in sample.accept)
            or (sample.any and not any(word in final for word in sample.any))):
        return Verdict(False, "wrong_edit", final)
    if not all(part in final for part in sample.keep) or 0 < sample.limit < len(final):
        # The target is fixed, but a part of the sentence that was right is gone or changed, or more was added.
        return Verdict(False, "collateral", final)
    sources, translations = zip(*sample.segments)
    if quote := next(filter(None, (misquoted(s.reason, sources, [*translations, s.suggested_dst]) for s in edits)), ""):
        # The edit may be right, but its stated ground is text the source does not have.
        return Verdict(False, "misquote", quote)
    return Verdict(True, "fixed", final)


def replay(sample: Sample, reply: str) -> Verdict:
    client = AsyncMock()
    client.chat.return_value = ChatResponse(reply, TokenUsage())
    return score(sample, asyncio.run(review(sample, client)))


def batch(samples: Sequence[Sample]) -> tuple[list[ReviewItem], list[int]]:
    """The samples laid end to end as one passage, and where each one's target sits in it."""
    book, positions = [], []
    for sample in samples:
        start = len(book)
        positions.append(start + sample.target)
        book.extend(ReviewItem(f"1/0:{start + i}", src, dst) for i, (src, dst) in enumerate(sample.segments))
    return book, positions


async def review_batch(samples: Sequence[Sample], client: LlmClient, model: ModelConfig = MODEL,
                       system_prompt: str = "") -> list[Verdict]:
    """All targets in one request, to score a model on mixed cases at different places in a batch."""
    book, positions = batch(samples)
    outcome = await review_positions(
        client=client, model=model, system_prompt=system_prompt, book=book, positions=positions,
        glossary=None, source_language=Language.KOREAN, target_language=Language.CHINESE_SIMPLIFIED,
        review_brief="\n".join(dict.fromkeys(s.brief for s in samples if s.brief)),
        allowed_issues=tuple(dict.fromkeys(issue for s in samples for issue in s.issues)), strict_reply=True,
        context_size=max(len(s.segments) for s in samples), can_widen=False,
    )
    return [score(sample, outcome, book[position].segment_id) for sample, position in zip(samples, positions)]


def replay_batch(samples: Sequence[Sample], kinds: Sequence[str]) -> list[Verdict]:
    """Each sample's recorded reply of the given kind, renumbered into the batch and sent back as one reply.

    The batch reply is closed only if every part was, and lists every paragraph a part left unfinished.
    """
    lines, left, closed, offset = [], [], True, 0
    for sample, kind in zip(samples, kinds):
        def moved(text: str, offset: int = offset) -> str:
            return re.sub(r'"1/0:(\d+)"', lambda m: f'"1/0:{offset + int(m.group(1))}"', text)

        rows = [line for line in sample.replies[kind].splitlines() if line.strip()]
        last = json.loads(moved(rows[-1])) if rows[-1].startswith('{"done"') else None
        if last is not None:
            left.extend(last["unfinished"])
        closed = closed and (last is not None or rows == ["OK"])
        lines.extend(moved(line) for line in rows if line != "OK" and not line.startswith('{"done"'))
        offset += len(sample.segments)
    receipt = json.dumps({"done": True, "unfinished": left})
    client = AsyncMock()
    client.chat.return_value = ChatResponse("\n".join([*lines, *([receipt] if closed else [])]) or "OK", TokenUsage())
    return asyncio.run(review_batch(samples, client))


def summary(verdicts: Sequence[tuple[Sample, Verdict]]) -> dict[str, object]:
    by_edit = {edit: [sum(v.passed for s, v in verdicts if s.edit == edit), sum(s.edit == edit for s, _ in verdicts)]
               for edit in EDITS}
    return {"total": len(verdicts), "passed": sum(v.passed for _, v in verdicts), "by_edit": by_edit,
            "failed": {sample.id: v.kind for sample, v in verdicts if not v.passed}}
