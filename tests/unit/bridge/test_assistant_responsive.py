"""A long book must not stall the app: reads wait outside the bridge lock and skip unchanged files."""

from __future__ import annotations

import threading

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_call_lock import _post
from tests.unit.bridge.test_bridge_handlers_assistant import TASK_SOURCE, _env, _text_reply
from transoria.bridge.handlers import assistant, assistant_apply
from transoria.bridge.handlers.assistant_store import SessionStore
from transoria.bridge.http_server import serve


@pytest.fixture
def env(tmp_path):
    return _env(tmp_path, QueuedTransport([_text_reply("好的")]))


@pytest.mark.parametrize("method", ["poll", "proposals", "uncertainties"])
def test_other_pages_answer_while_a_read_waits_for_the_session(env, monkeypatch, method):
    sid = env.send("你好", sources=[TASK_SOURCE])
    live: list = []
    load = SessionStore.load
    reading = threading.Event()

    def spy(self, session_id):
        live.append(load(self, session_id))
        reading.set()
        return live[-1]

    monkeypatch.setattr(SessionStore, "load", spy)
    env.call("poll", {"session_id": sid})
    reading.clear()
    env.router.register("test.other_page", lambda _payload: {"ok": True})
    env.router.register("test.read", lambda _payload: env.call(method, {"session_id": sid}))
    server = serve(port=0, router_factory=lambda: env.router)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    answers: dict[str, dict] = {}
    read = threading.Thread(target=lambda: answers.update(read=_post(port, "test.read")), daemon=True)
    other = threading.Thread(target=lambda: answers.update(other=_post(port, "test.other_page")), daemon=True)
    try:
        # What a worker does while it loads a whole book.
        with live[0].store_lock:
            read.start()
            assert reading.wait(5)
            other.start()
            other.join(2)
            assert answers == {"other": {"ok": True}}
        read.join(5)
        assert answers["read"]
    finally:
        server.shutdown()
        server.server_close()


def test_resolving_files_runs_outside_the_bridge_lock(env, monkeypatch, tmp_path):
    depth: list[bool] = []
    inside = False

    class Spy:
        def __enter__(self):
            nonlocal inside
            inside = True

        def __exit__(self, *_exc):
            nonlocal inside
            inside = False

    monkeypatch.setattr(assistant, "released", Spy)
    monkeypatch.setattr(assistant, "resolve_paths", lambda _paths: (depth.append(inside), ([], []))[1])
    env.call("resolve_sources", {"paths": [str(tmp_path / "book.epub")]})
    assert depth == [True]


def test_polling_reads_review_files_only_after_they_change(env, monkeypatch):
    sid = env.send("你好", sources=[TASK_SOURCE])
    stores: list[SessionStore] = []
    reads: list[str] = []
    read = SessionStore.read_proposals

    def spy(self, session):
        stores.append(self)
        reads.append(session.id)
        return read(self, session)

    monkeypatch.setattr(SessionStore, "read_proposals", spy)
    env.call("proposals", {"session_id": sid})
    store, session = stores[0], stores[0].load(sid)
    row = {"kind": "text", "status": "pending", "source": "1", "original_dst": "他笑了。", "suggested_dst": "她笑了。"}
    store.write_proposals(session, [{**row, "id": "a"}, {**row, "id": "b"}], [])
    reads.clear()
    assert [env.call("poll", {"session_id": sid})["pending_proposals"] for _ in range(4)] == [2] * 4
    assert len(reads) == 1

    store.write_proposals(session, [{**row, "id": "a"}, {**row, "id": "b", "status": "accepted"}], [])
    assert env.call("poll", {"session_id": sid})["pending_proposals"] == 1
    decision = {"work": "", "term": "민지", "dst": "敏智"}
    question = {"id": "q", "status": "open", "segment_id": "1/0:0", "dst": "他笑了。", "question": "他是谁？",
                "reason": "原文主语是敏智，译文写成了他。"}
    store.write_uncertainties(session, [question], [decision])
    state = env.call("poll", {"session_id": sid})
    assert (state["uncertainty_count"], state["term_decisions"]) == (1, [decision])
    (session.directory / "proposals.json").unlink()
    assert env.call("poll", {"session_id": sid})["pending_proposals"] == 0


@pytest.mark.parametrize("mode", ["chat", "proofread"])
def test_books_are_parsed_before_the_session_is_locked(tmp_path, monkeypatch, mode):
    env = _env(tmp_path, QueuedTransport([_text_reply("OK") for _ in range(6)]))
    book = tmp_path / "book.txt"
    book.write_text("민지가 들어왔다.\n敏智进来了。\n", encoding="utf-8")
    sessions: dict = {}
    load = SessionStore.load
    monkeypatch.setattr(SessionStore, "load", lambda self, sid: sessions.setdefault(sid, load(self, sid)))
    create = SessionStore.create
    monkeypatch.setattr(SessionStore, "create",
                        lambda self, sid, title: sessions.setdefault(sid, create(self, sid, title)))
    locked: list[bool] = []
    parse = assistant_apply.load_book

    def spy(path):
        locked.append(any(session.store_lock._is_owned() for session in sessions.values()))
        return parse(path)

    monkeypatch.setattr(assistant_apply, "load_book", spy)
    env.send_with("校对", mode=mode, sources=[{"kind": "txt", "path": str(book), "label": "book.txt", "role": "target"}])
    assert sessions and locked[0] is False and True in locked


def test_an_unreadable_book_is_still_reported(tmp_path):
    broken = tmp_path / "broken.epub"
    broken.write_bytes(b"not a zip")
    assistant_apply.warm_books([{"kind": "epub", "path": str(broken)}, {"kind": "txt", "path": str(tmp_path / "gone.txt")}, {"kind": "task"}])
