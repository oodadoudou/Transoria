"""What was made for one language is put aside when another is chosen, and comes back with it."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


Record = dict[str, object]


@dataclass(frozen=True)
class Part:
    result: str
    of_region: tuple[str, ...]
    of_story: tuple[str, ...]


READ = Part(
    "source_text",
    ("source_text", "source_lines", "source_basis", "confidence"),
    ("scenes", "read", "refused", "reviewed", "found_names"),
)
WRITTEN = Part(
    "translation",
    (
        "translation",
        "translation_basis",
        "translated_from",
        "translated_terms",
        "terms_differ",
        "history",
        "checked",
        "note",
        "too_small",
    ),
    ("names", "kinds", "term_notes", "renamed", "searched", "stale", "novel_cast"),
)


def exchange(
    part: Part,
    regions: Mapping[str, Record],
    story: Record,
    earlier: Mapping[str, Mapping[str, Record]],
    new_region: Record,
    new_story: Record,
) -> tuple[dict[str, Record], Record, Record]:
    """The regions and the story as they are for the other language, and what to put aside."""
    # What a person read off the picture is right in any language.
    own = {key for key, region in regions.items() if part is READ and part.result in _locked(region)}
    known = earlier.get("regions", {})
    blank = _taken(part, new_region)
    changed = {
        key: region if key in own else _with(part, {**region, **blank["values"]}, known.get(key, blank))  # type: ignore[dict-item]
        for key, region in regions.items()
    }
    aside: Record = {
        "regions": {key: _taken(part, region) for key, region in regions.items() if key not in own},
        "story": {name: story[name] for name in part.of_story},
    }
    return changed, {**story, **{name: new_story[name] for name in part.of_story}, **earlier.get("story", {})}, aside


def _locked(region: Record) -> tuple[str, ...]:
    return tuple(region["locked"])  # type: ignore[arg-type]


def _errors(region: Record) -> dict[str, str]:
    return dict(region["errors"])  # type: ignore[call-overload]


def _taken(part: Part, region: Record) -> Record:
    values = {name: region[name] for name in part.of_region}
    return {
        "values": values,
        "is_locked": part.result in _locked(region),
        "error": _errors(region).get(part.result, ""),
    }


def _with(part: Part, region: Record, taken: Record) -> Record:
    errors = {name: text for name, text in _errors(region).items() if name != part.result}
    locked = {name for name in _locked(region) if name != part.result}
    return {
        **region,
        **taken["values"],  # type: ignore[dict-item]
        "locked": sorted(locked | ({part.result} if taken["is_locked"] else set())),
        "errors": errors | ({part.result: taken["error"]} if taken["error"] else {}),
    }
