"""``comic.*`` bridge handlers."""

from __future__ import annotations

from collections.abc import Mapping

from transoria.bridge.comic_service import ComicService
from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers._utils import expect_string
from transoria.bridge.router import BridgeRouter

Payload = Mapping[str, object]
RESULTS = ("source_text", "translation", "patch")


def register(router: BridgeRouter, *, service: ComicService) -> None:
    def on_task(method):
        return lambda payload: method(expect_string(payload, "task_id"))

    def install_component(payload: Payload) -> Mapping[str, object]:
        path = payload.get("path") or ""
        if not isinstance(path, str):
            raise BridgeError.invalid_argument("path must be a string.", field="path")
        return service.install_component(path)

    def configure(payload: Payload) -> Mapping[str, object]:
        return service.configure(expect_string(payload, "task_id"), _mapping(payload, "settings"))

    def plan(payload: Payload) -> Mapping[str, object]:
        preset_id = expect_string(payload, "preset_id") if payload.get("preset_id") else ""
        return service.plan(expect_string(payload, "task_id"), _mapping(payload, "plan"), preset_id)

    def save_preset(payload: Payload) -> Mapping[str, object]:
        return service.save_preset(expect_string(payload, "id", allow_empty=True), _mapping(payload, "preset"))

    def export(payload: Payload) -> Mapping[str, object]:
        folder = payload.get("folder") or ""
        if not isinstance(folder, str):
            raise BridgeError.invalid_argument("folder must be a string.", field="folder")
        books = _texts(payload, "books") if payload.get("books") is not None else None
        return service.export(expect_string(payload, "task_id"), folder, books)

    def open_comic(payload: Payload) -> Mapping[str, object]:
        return service.open(_texts(payload, "paths") if "paths" in payload else [expect_string(payload, "path")])

    def start(payload: Payload) -> Mapping[str, object]:
        return service.start(expect_string(payload, "task_id"), payload.get("trial") is True)

    def choose_books(payload: Payload) -> Mapping[str, object]:
        return service.choose_books(expect_string(payload, "task_id"), _texts(payload, "books"))

    def skip_pages(payload: Payload) -> Mapping[str, object]:
        task_id, state = expect_string(payload, "task_id"), expect_string(payload, "state")
        return service.skip_pages(task_id, _texts(payload, "paths"), state)

    def book_pages(payload: Payload) -> Mapping[str, object]:
        return service.book_pages(expect_string(payload, "task_id"), expect_string(payload, "book"))

    def in_book(method):
        return lambda payload: method(expect_string(payload, "task_id"), _book(payload))

    def page(payload: Payload) -> Mapping[str, object]:
        return service.page(expect_string(payload, "task_id"), expect_string(payload, "path"))

    def picture(payload: Payload) -> Mapping[str, object]:
        task_id, path = expect_string(payload, "task_id"), expect_string(payload, "path")
        return service.picture(task_id, path, payload.get("result") is True, _width(payload))

    def refused_picture(payload: Payload) -> Mapping[str, object]:
        (region,) = _regions({"regions": [payload.get("region")]})
        return service.refused_picture(expect_string(payload, "task_id"), *region, _width(payload))

    def use_refused(payload: Payload) -> Mapping[str, object]:
        (region,) = _regions({"regions": [payload.get("region")]})
        return service.use_refused(expect_string(payload, "task_id"), *region)

    def edit(payload: Payload) -> Mapping[str, object]:
        return service.edit(expect_string(payload, "task_id"), _regions(payload), _mapping(payload, "changes"))

    def replace_texts(payload: Payload) -> Mapping[str, object]:
        result = expect_string(payload, "result")
        if result not in ("source_text", "translation"):
            raise BridgeError.invalid_argument(f"Unknown result: {result}", field="result")
        old, new = expect_string(payload, "old"), expect_string(payload, "new", allow_empty=True)
        with_terms = payload.get("with_terms") is True and result == "translation"
        return service.replace_texts(expect_string(payload, "task_id"), _regions(payload), result, old, new, with_terms)

    def redo(payload: Payload) -> Mapping[str, object]:
        result, wish = expect_string(payload, "result"), payload.get("wish")
        if result not in RESULTS:
            raise BridgeError.invalid_argument(f"Unknown result: {result}", field="result")
        if wish is not None and not isinstance(wish, str):
            raise BridgeError.invalid_argument("wish must be a text.", field="wish")
        return service.redo(expect_string(payload, "task_id"), _regions(payload), result, wish)

    def add_box(payload: Payload) -> Mapping[str, object]:
        box = _box(payload, "box")
        if box is None:
            raise BridgeError.invalid_argument("box is required.", field="box")
        return service.add_box(expect_string(payload, "task_id"), expect_string(payload, "path"), box)

    def move_box(payload: Payload) -> Mapping[str, object]:
        task_id, path = expect_string(payload, "task_id"), expect_string(payload, "path")
        (region,) = _regions({"regions": [payload.get("region")]})
        return service.move_box(task_id, region, path, _box(payload, "box"), _box(payload, "area"))

    def remove_boxes(payload: Payload) -> Mapping[str, object]:
        is_removed = payload.get("removed") is not False
        return service.remove_boxes(expect_string(payload, "task_id"), _regions(payload), is_removed)

    def add_person(payload: Payload) -> Mapping[str, object]:
        return service.add_person(expect_string(payload, "task_id"), expect_string(payload, "name"))

    def set_terms(payload: Payload) -> Mapping[str, object]:
        is_decided = payload.get("decided") is not False
        return service.set_terms(expect_string(payload, "task_id"), _entries(payload), is_decided)

    def adopt_terms(payload: Payload) -> Mapping[str, object]:
        return service.adopt_terms(expect_string(payload, "task_id"), _entries(payload))

    def drop_terms(payload: Payload) -> Mapping[str, object]:
        return service.drop_terms(expect_string(payload, "task_id"), _texts(payload, "names"))

    def with_path(method):
        return lambda payload: method(expect_string(payload, "task_id"), expect_string(payload, "path"))

    def request_log(payload: Payload) -> Mapping[str, object]:
        limit, offset, status = payload.get("limit"), payload.get("offset", 0), payload.get("status") or ""
        if type(offset) is not int or (limit is not None and type(limit) is not int) or not isinstance(status, str):
            raise BridgeError.invalid_argument("limit and offset must be numbers.", field="limit")
        return service.request_log(expect_string(payload, "task_id"), limit, offset, "" if status == "all" else status)

    router.register("comic.environment", lambda payload: service.environment())
    router.register("comic.component_install", install_component)
    router.register("comic.component_cancel", lambda payload: service.cancel_component())
    router.register("comic.open", open_comic)
    router.register("comic.made_from", lambda payload: service.made_from(_texts(payload, "paths")))
    router.register("comic.choose_books", choose_books)
    router.register("comic.skip_pages", skip_pages)
    router.register("comic.book_pages", book_pages)
    router.register("comic.list", lambda payload: service.list_jobs())
    router.register("comic.configure", configure)
    router.register("comic.presets", lambda payload: service.presets())
    router.register("comic.save_preset", save_preset)
    router.register("comic.delete_preset", lambda payload: service.delete_preset(expect_string(payload, "id")))
    router.register("comic.plan", plan)
    router.register(
        "comic.remember", lambda payload: service.remember(expect_string(payload, "task_id"), _mapping(payload, "place"))
    )
    router.register("comic.start", start)
    router.register("comic.stop", on_task(service.stop))
    router.register("comic.delete", on_task(service.delete))
    router.register("comic.export", export)
    router.register("comic.snapshot", on_task(service.snapshot))
    router.register("comic.texts", in_book(service.texts))
    router.register("comic.export_texts", with_path(service.export_texts))
    router.register("comic.import_texts", with_path(service.import_texts))
    router.register("comic.terms", on_task(service.terms))
    router.register("comic.extract_terms", on_task(service.extract_terms))
    router.register("comic.set_terms", set_terms)
    router.register("comic.adopt_terms", adopt_terms)
    router.register("comic.drop_terms", drop_terms)
    router.register("comic.read_request_events", request_log)
    router.register("comic.page", page)
    router.register("comic.picture", picture)
    router.register("comic.refused_picture", refused_picture)
    router.register("comic.use_refused", use_refused)
    router.register("comic.edit", edit)
    router.register("comic.replace_texts", replace_texts)
    router.register("comic.undo_replace", on_task(service.undo_replace))
    router.register("comic.redo", redo)
    router.register("comic.add_box", add_box)
    router.register("comic.move_box", move_box)
    router.register("comic.remove_boxes", remove_boxes)
    router.register("comic.add_person", add_person)
    router.register("comic.keep_originals", in_book(service.keep_originals))


def _regions(payload: Payload) -> list[tuple[str, str]]:
    regions = payload.get("regions")
    if not isinstance(regions, list) or not regions:
        raise BridgeError.invalid_argument("regions is required.", field="regions")
    if not all(isinstance(region, Mapping) for region in regions):
        raise BridgeError.invalid_argument("regions must be a list of regions.", field="regions")
    return [(expect_string(region, "canvas_id", allow_empty=True), expect_string(region, "region_id")) for region in regions]


def _width(payload: Payload) -> int:
    width = payload.get("width", 1200)
    if type(width) is not int:
        raise BridgeError.invalid_argument("width must be a number.", field="width")
    return width


def _entries(payload: Payload) -> list[Mapping[str, object]]:
    entries = payload.get("entries")
    if not isinstance(entries, list) or not all(isinstance(entry, Mapping) for entry in entries):
        raise BridgeError.invalid_argument("entries must be a list.", field="entries")
    return entries


def _box(payload: Payload, key: str) -> tuple[int, int, int, int] | None:
    box = payload.get(key)
    if box is None:
        return None
    if not isinstance(box, list) or len(box) != 4 or not all(type(side) is int for side in box):
        raise BridgeError.invalid_argument(f"{key} must be four whole numbers.", field=key)
    return (box[0], box[1], box[2], box[3])


def _texts(payload: Payload, key: str) -> list[str]:
    texts = payload.get(key)
    if not isinstance(texts, list) or not all(isinstance(text, str) for text in texts):
        raise BridgeError.invalid_argument(f"{key} must be a list of texts.", field=key)
    return texts


def _book(payload: Payload) -> str | None:
    book = payload.get("book")
    if book is not None and not isinstance(book, str):
        raise BridgeError.invalid_argument("book must be a text.", field="book")
    return book


def _mapping(payload: Payload, key: str) -> Mapping[str, object]:
    value = payload.get(key)
    if not isinstance(value, Mapping):
        raise BridgeError.invalid_argument(f"{key} is required.", field=key)
    return value
