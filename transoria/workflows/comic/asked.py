from __future__ import annotations

from dataclasses import dataclass

from transoria.workflows.comic.project import ComicProject, Region
from transoria.workflows.comic.writing import stays_as_it_is


@dataclass(frozen=True)
class Only:
    """The texts a person asked for, and what is to be made again of them although it is there."""

    regions: frozenset[tuple[str, str]] = frozenset()
    again: str = ""

    def __bool__(self) -> bool:
        return bool(self.regions)

    def replaces(self, region: Region, result: str) -> str | None:
        """What a person typed there and now wants to have replaced."""
        return getattr(region, result) if self.again == result and result in region.locked else None


def is_meant(canvas_id: str, region: Region, only: Only) -> bool:
    return not only or (canvas_id, region.id) in only.regions


def needs(project: ComicProject, region: Region, result: str, only: Only) -> bool:
    is_again = only.again == result
    if region.keep_original or region.removed or (result in region.locked and not is_again):
        return False
    is_wanted = result == "source_text" or (result == "translation" and is_again)
    if not is_wanted and stays_as_it_is(region, project.settings):
        return False
    if result == "patch":
        return bool(region.translation) and (is_again or project.patch_path(region) is None)
    return (is_again or not region.is_current(result)) and (result != "translation" or bool(region.source_text))
