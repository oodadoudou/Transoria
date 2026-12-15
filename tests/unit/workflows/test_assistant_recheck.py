import asyncio
import json
import threading

import pytest

from transoria.llm.usage import TokenUsage
from transoria.workflows.assistant.recheck import Rechecks, plan_recheck
from transoria.workflows.assistant.workspace import BookInfo, Workspace

DECISION = {"src": "레오넬드", "dst": "莱奥内尔德", "work": "甲", "scope": "work",
            "olds": ["莱昂内尔德"], "former": ["莱昂内尔德"]}
SCOPE = {f"{book}/0:{i}" for book in "12" for i in range(40)}


def _workspace(rows, *, core=(), source=True, aligned=True, decisions=(DECISION,), works=("甲",)):
    books = []
    for number, work in enumerate(works, 1):
        info = BookInfo(str(number), f"目标{number}", "txt", None, None, work=work, core_names=tuple(core))
        books.append((info, [{"segment_id": f"0:{i}", "src": src if source else "", "dst": dst, "alignment_reliable": aligned}
                             for i, (src, dst) in enumerate(rows)]))
    workspace = Workspace.build(books)
    workspace.decisions = tuple(decisions)
    return workspace


def _queue(path):
    return Rechecks(path / "rechecks.json", threading.Lock())


def _edit(workspace, local, dst):
    info = workspace.books["1"]
    workspace.apply_revision("1", info.content_hash, info.content_hash, {local: dst})


def _judge(queue, workspace, ids, checked=None):
    request = queue.request(workspace, ids)
    queue.settle(workspace, request, request.ids, request.ids if checked is None else checked, TokenUsage())
    return request


def test_certain_places_become_edits_and_only_real_ambiguity_needs_the_model():
    rows = [
        ("레오넬드가 웃었다.", "莱昂内尔德笑了。"),                       # one mention, a name chosen before: certain
        ("레오넬드가 웃었다.", "莱奥内尔德笑了。"),                       # already the confirmed name
        ("레오넬드와 레오넬드.", "莱昂内尔德和他。"),                     # two mentions, one written: ambiguous
        ("레오넬드가 말했다.", "莱昂内尔德对莱奥内尔德说。"),             # old and new side by side: ambiguous
        ("레오넬드스가 왔다.", "莱昂内尔德来了。"),                       # a longer source word may be someone else
        ("카일이 왔다.", "莱昂内尔德来了。"),                             # the source names someone else: ambiguous
        ("레오넬드가 갔다.", "他走了。"),                                 # reasonable omission: nothing to do
        ("레오넬드와 리안이 갔다.", "莱昂内尔德和莱昂走了。"),             # another person written with the old form
        ("레오넬드가 웃었다.", "莱昂内尔德笑了，莱昂内尔德也笑了。"),     # written twice for one mention: ambiguous
        ("레오넬드가 루시안을 보았다.", "他看着利西安。"),                 # a card's old spelling, never certain
    ]
    core = [("레오넬드스", "莱昂内尔德斯"), ("리안", "莱昂内尔德")]
    decision = {**DECISION, "olds": ["莱昂内尔德", "利西安"]}
    plan = plan_recheck(_workspace(rows, core=core, decisions=(decision,)), decision)
    assert [(e.segment_id, e.suggested_dst, e.term, e.term_to) for e in plan.edits] == [
        ("1/0:0", "莱奥内尔德笑了。", "레오넬드", "莱奥内尔德")]
    assert plan.semantic == ("1/0:2", "1/0:3", "1/0:4", "1/0:5", "1/0:7", "1/0:8", "1/0:9")
    assert plan.matched == 1


def test_a_book_without_reliable_source_never_gets_certain_renames():
    plan = plan_recheck(_workspace([("", "莱昂内尔德笑了。"), ("", "他笑了。")], source=False), DECISION)
    assert plan.edits == () and plan.semantic == ("1/0:0",)
    # An approximate source window is context, not evidence for a certain rename.
    loose = plan_recheck(_workspace([("레오넬드가 웃었다.", "莱昂内尔德笑了。")], aligned=False), DECISION)
    assert loose.edits == () and loose.semantic == ("1/0:0",)


def test_decisions_govern_only_the_books_they_apply_to():
    later = {**DECISION, "dst": "莱欧", "olds": ["莱奥内尔德"], "former": ["莱奥内尔德"]}
    workspace = _workspace([("레오넬드가 웃었다.", "莱昂内尔德笑了。")], decisions=(DECISION, later))
    assert plan_recheck(workspace, DECISION).edits == () and plan_recheck(workspace, DECISION).semantic == ()


def test_each_work_is_asked_only_about_its_own_decision(tmp_path):
    first = {**DECISION, "note": "哥哥"}
    second = {**DECISION, "work": "乙", "dst": "莱欧", "note": "只限乙，弟弟"}
    rows = [("레오넬드와 레오넬드.", "莱昂内尔德和他。")]
    workspace = _workspace(rows, decisions=(first, second), works=("甲", "乙"))
    queue = _queue(tmp_path)
    queue.decide(workspace, first, SCOPE)
    queue.decide(workspace, second, SCOPE)
    assert queue.request(workspace, ["1/0:0"]).names == ("레오넬드 → 莱奥内尔德",)
    assert queue.request(workspace, ["2/0:0"]).names == ("레오넬드 → 莱欧",)
    from transoria.workflows.assistant.holds import decision_lines
    assert decision_lines(workspace.decisions, "甲") == ["레오넬드 → 莱奥内尔德（哥哥）"]
    assert decision_lines([first, {**second, "dst": "莱奥内尔德"}], "甲") == ["레오넬드 → 莱奥内尔德（哥哥）"]


def test_queue_merges_names_skips_settled_work_and_drops_replaced_choices(tmp_path):
    rows = [("레오넬드가 바로아를 봤다.", "莱昂内尔德看着瓦卢瓦。"),
            ("레오넬드가 바로아와 바로아를 봤다.", "莱昂内尔德和莱奥内尔德看着瓦卢瓦和他。")]
    barloa = {"src": "바로아", "dst": "巴洛亚", "work": "甲", "scope": "work", "olds": ["瓦卢瓦"]}
    workspace = _workspace(rows, decisions=(DECISION, barloa))
    queue = _queue(tmp_path)
    reviewed = {"1/0:0", "1/0:1"}
    plan, queued = queue.decide(workspace, DECISION, reviewed)
    assert queued == 1 and plan.semantic == ("1/0:1",)
    assert queue.decide(workspace, barloa, reviewed)[1] == 2
    assert queue.take(workspace, SCOPE) == ("1/0:0", "1/0:1")
    request = queue.request(workspace, ["1/0:1"])
    # One request judges both names in the paragraph that has both.
    assert request.names == ("레오넬드 → 莱奥内尔德", "바로아 → 巴洛亚")
    queue.settle(workspace, request, ["1/0:1"], ["1/0:1"], TokenUsage(10, 5))
    assert queue.waiting(SCOPE) == 1
    # The same decisions on the same text are never sent again.
    assert queue.decide(workspace, DECISION, reviewed)[1] == 0
    run = queue._load()["runs"][-1]
    assert (run["segments"], run["checked"], run["input_tokens"], run["output_tokens"]) == (1, 1, 10, 5)
    # A replaced choice no longer asks the model anything.
    workspace.decisions = ({**DECISION, "dst": "莱昂内尔德", "olds": []}, barloa)
    assert queue.request(workspace, ["1/0:0"]).names == ("바로아 → 巴洛亚",)


def test_identical_translations_of_different_source_are_separate_judgments(tmp_path):
    rows = [("레오넬드와 레오넬드.", "莱昂内尔德和他。"), ("레오넬드, 레오넬드!", "莱昂内尔德和他。")]
    workspace = _workspace(rows)
    queue = _queue(tmp_path)
    queue.decide(workspace, DECISION, {"1/0:0"})
    _judge(queue, workspace, ["1/0:0"])
    assert queue.decide(workspace, DECISION, {"1/0:1"})[1] == 1 and queue.take(workspace, SCOPE) == ("1/0:1",)


def test_failed_attempts_are_bounded(tmp_path):
    workspace = _workspace([("레오넬드가 웃었다.", "莱昂内尔德和莱奥内尔德。")])
    queue = _queue(tmp_path)
    queue.decide(workspace, DECISION, {"1/0:0"})
    queue.give_up(workspace, queue.request(workspace, ["1/0:0"]).sent)
    assert queue.waiting(SCOPE) == 1
    queue.give_up(workspace, queue.request(workspace, ["1/0:0"]).sent)
    data = queue._load()
    assert queue.waiting(SCOPE) == 0 and data["dropped"] == 1 and data["attempts"] == {}


def test_reviews_in_flight_when_a_decision_lands_are_queued_once_reviewed(tmp_path):
    workspace = _workspace([("레오넬드가 웃었다.", "莱昂内尔德和莱奥内尔德。"), ("레오넬드가 웃었다.", "莱昂内尔德笑了。")])
    queue = _queue(tmp_path)
    queue.decide(workspace, DECISION, reviewed=set())
    assert queue.waiting(SCOPE) == 0
    assert queue.follow(workspace, ["1/0:0", "1/0:1"], launched=()) == 1
    assert queue.follow(workspace, ["1/0:0"], launched=(DECISION,)) == 0
    # The later plan finds the same paragraph already queued and adds nothing twice.
    queue.decide(workspace, DECISION, {"1/0:0"})
    assert queue._load()["pending"] == {"1/0:0": ["레오넬드"]}


def test_a_judgment_on_an_older_version_stays_queued(tmp_path):
    rows = [("레오넬드가 바로아와 바로아를 봤다.", "莱昂内尔德和莱奥内尔德看着瓦卢瓦和他。"),
            ("레오넬드가 웃었다.", "莱昂内尔德和莱奥内尔德。")]
    barloa = {"src": "바로아", "dst": "巴洛亚", "work": "甲", "scope": "work", "olds": ["瓦卢瓦"]}
    workspace = _workspace(rows)
    queue = _queue(tmp_path)
    queue.decide(workspace, DECISION, SCOPE)
    request = queue.request(workspace, ["1/0:0", "1/0:1"])
    # While the model works, the user confirms another name and accepts an edit in the other paragraph.
    workspace.decisions = (DECISION, barloa)
    queue.decide(workspace, barloa, SCOPE)
    _edit(workspace, "0:1", "莱昂内尔德和她。")
    queue.settle(workspace, request, ["1/0:0", "1/0:1"], ["1/0:0", "1/0:1"], TokenUsage())
    assert queue._load()["pending"] == {"1/0:0": ["바로아"], "1/0:1": ["레오넬드"]}
    assert queue.request(workspace, ["1/0:1"]).sent["1/0:1"] != request.sent["1/0:1"]
    # Once the old form is gone, nothing is left to ask.
    _edit(workspace, "0:1", "莱奥内尔德和她。")
    assert queue.take(workspace, SCOPE) == ("1/0:0",)


def test_paragraphs_outside_the_job_wait_for_a_job_that_covers_them(tmp_path):
    workspace = _workspace([("레오넬드와 레오넬드.", "莱昂内尔德和他。"), ("레오넬드와 레오넬드.", "莱昂内尔德和他。")])
    queue = _queue(tmp_path)
    queue.decide(workspace, DECISION, SCOPE)
    assert queue.waiting({"1/0:1"}) == 1 and queue.take(workspace, {"1/0:1"}) == ("1/0:1",)
    assert queue.take(workspace, SCOPE) == ("1/0:0", "1/0:1")


def test_changing_the_chosen_name_keeps_the_role_spellings_seen_before(tmp_path):
    changed = {**DECISION, "dst": "莱欧", "olds": ["莱奥内尔德", "莱昂内尔德"], "former": ["莱奥内尔德", "莱昂内尔德"]}
    workspace = _workspace([("레오넬드와 레오넬드.", "莱昂内尔德和他。")], decisions=(changed,))
    queue = _queue(tmp_path)
    queue.decide(workspace, changed, SCOPE)
    assert queue.request(workspace, ["1/0:0"]).names == ("레오넬드 → 莱欧",)


def _run_job_rechecks(tmp_path, review, *, rows=20, steering=lambda: (), queue=None, decisions=(DECISION,),
                      works=("甲",), fail=None, saved=None):
    from transoria.llm.config import ModelConfig, ProviderFormat, ThinkingLevel
    from transoria.workflows.assistant.job import build_job, run_job
    from transoria.workflows.assistant.session import Reviewer, TurnContext
    from transoria.workflows.translation.review_batch import ReviewBatchOutcome

    model = ModelConfig(id="m", display_name="m", provider_format=ProviderFormat.OPENAI, base_url="http://x",
                        model_id="m", thinking_level=ThinkingLevel.MEDIUM)
    workspace = _workspace([("레오넬드와 레오넬드.", "莱昂内尔德和他。")] * rows, decisions=(), works=works)
    job = build_job(workspace, goal="g", issues=["name"])

    # Decisions live in the store; the job's workspace only sees them when it refreshes, as in the app.
    store = {"decisions": ()}

    def refresh():
        workspace.decisions = tuple(store["decisions"])

    def context(handler):
        async def reviewer(group, brief, on_usage, **options):
            ids = [workspace.segments[i].segment_id for i in group]
            suggestions = await handler(ids, brief)
            on_usage(TokenUsage(10, 1))
            if fail is not None and (error := fail(ids)) is not None:
                raise error
            return ReviewBatchOutcome(tuple(ids), suggestions or (), (), TokenUsage())

        def save(items):
            from transoria.workflows.assistant.session import Saved

            if saved is not None:
                saved.extend(items)
            return Saved(pending=tuple(items))

        return TurnContext(None, model, workspace, lambda *_: None, save, lambda: False,
                           Reviewer(reviewer, 1), steering=steering, refresh=refresh)

    async def quiet(ids, brief):
        return None

    asyncio.run(run_job(job, context(quiet), persist_job=lambda _: None))
    store["decisions"] = tuple(decisions)
    refresh()
    if queue is None:
        queue = _queue(tmp_path)
        for decision in decisions:
            queue.decide(workspace, decision, {s.segment_id for s in workspace.segments})
    seen = []

    async def handler(ids, brief):
        seen.append((ids, brief))
        return await review(len(seen), workspace, queue, store)

    asyncio.run(run_job(job, context(handler), persist_job=lambda _: None, rechecks=queue))
    return job, queue, seen


def test_each_request_is_recorded_when_it_returns_and_a_resume_sends_only_the_rest(tmp_path):
    states = {}

    async def review(n, workspace, queue, store):
        states[n] = queue.path.read_text(encoding="utf-8")

    _, _, seen = _run_job_rechecks(tmp_path / "a", review, rows=18)
    assert [len(ids) for ids, _ in seen] == [8, 8, 2]
    before_third = json.loads(states[3])
    assert sorted(before_third["pending"]) == ["1/0:16", "1/0:17"] and len(before_third["runs"]) == 2

    resumed = tmp_path / "b"
    resumed.mkdir()
    (resumed / "rechecks.json").write_text(states[3], encoding="utf-8")
    _, _, again = _run_job_rechecks(resumed, lambda *_: asyncio.sleep(0), rows=18, queue=_queue(resumed))
    assert [ids for ids, _ in again] == [["1/0:16", "1/0:17"]]


def test_a_decision_changed_mid_run_is_used_by_every_later_request(tmp_path):
    changed = {**DECISION, "dst": "莱欧", "olds": ["莱奥内尔德", "莱昂内尔德"], "former": ["莱奥内尔德", "莱昂内尔德"]}

    async def review(n, workspace, queue, store):
        if n == 1:
            # The user decides in the app: the store changes, the job's workspace does not until it refreshes.
            store["decisions"] = (changed,)
            queue.decide(_workspace([("레오넬드와 레오넬드.", "莱昂内尔德和他。")] * 18, decisions=(changed,)), changed,
                         {s.segment_id for s in workspace.segments})

    _job, queue, seen = _run_job_rechecks(tmp_path, review, rows=18)
    assert [len(ids) for ids, _ in seen] == [8, 8, 2, 8]
    for ids, brief in seen:
        focus = next(line for line in brief.splitlines() if line.startswith("工具专项"))
        names = next(line for line in brief.splitlines() if line.startswith("用户确认的译名"))
        chosen = "莱奥内尔德" if ids is seen[0][0] else "莱欧"
        assert f"레오넬드 → {chosen}" in focus and names.startswith(f"用户确认的译名：레오넬드 → {chosen}")
    assert seen[3][0] == seen[0][0] and queue.waiting(SCOPE) == 0


def test_a_quota_stop_mid_recheck_keeps_what_was_already_judged(tmp_path):
    from transoria.llm.client import LlmRequestError

    async def review(n, *_):
        if n == 2:
            raise LlmRequestError("insufficient_quota")

    job, queue, seen = _run_job_rechecks(tmp_path, review)
    data = queue._load()
    assert (job.status, job.pause_reason) == ("paused", "quota_exhausted")
    assert len(seen) == 2 and len(data["pending"]) == 20 - len(seen[0][0]) and data["attempts"] == {}
    assert not any(sid in data["pending"] for sid in seen[0][0])


def test_new_instructions_during_a_recheck_do_not_spend_attempts(tmp_path):
    steer = []

    async def review(n, *_):
        if n == 1:
            steer.append((1, "也看称呼"))

    job, queue, _seen = _run_job_rechecks(tmp_path, review, steering=lambda: tuple(steer))
    data = queue._load()
    # The reply that arrived after the new instruction is discarded, uncharged, and the next run judges all 20.
    assert job.status == "completed" and data["pending"] == {} and data["attempts"] == {} and data["dropped"] == 0
    assert sum(run["checked"] for run in data["runs"]) == 20


@pytest.mark.parametrize("outcome", ["broken", "cancelled"])
def test_a_broken_recheck_never_fails_the_job_and_a_cancel_costs_nothing(tmp_path, outcome):
    async def broken(*_):
        raise RuntimeError("index out of date")

    async def cancelled(*_):
        raise asyncio.CancelledError

    if outcome == "broken":
        job, queue, seen = _run_job_rechecks(tmp_path, broken)
        # Bounded: two failed attempts, then the paragraphs leave the queue; the job itself completes.
        assert job.status == "completed" and len(seen) == 2 * 3 and queue._load()["pending"] == {}
        return
    with pytest.raises(asyncio.CancelledError):
        _run_job_rechecks(tmp_path, cancelled)
    data = _queue(tmp_path)._load()
    assert len(data["pending"]) == 20 and data["attempts"] == {}


def test_a_job_asks_each_works_paragraphs_only_about_that_works_decision(tmp_path):
    second = {**DECISION, "work": "乙", "dst": "莱欧"}

    async def review(*_):
        return None

    _job, queue, seen = _run_job_rechecks(tmp_path, review, rows=3, decisions=(DECISION, second), works=("甲", "乙"))
    asked = {ids[0][0]: [line for line in brief.splitlines() if "레오넬드 →" in line] for ids, brief in seen}
    assert sorted(asked) == ["1", "2"] and queue.waiting(SCOPE) == 0
    assert all("莱欧" not in line for line in asked["1"]) and all("莱奥内尔德" not in line for line in asked["2"])


@pytest.mark.parametrize("code", ["llm.length_truncated", "llm.content_filter"])
def test_halves_of_a_split_request_are_each_recorded_once(tmp_path, code):
    from transoria.llm.client import LlmRequestError

    def fail(ids):
        return LlmRequestError("cut", code=code) if len(ids) > 2 else None

    _job, queue, seen = _run_job_rechecks(tmp_path, lambda *_: asyncio.sleep(0), rows=4, fail=fail)
    data = queue._load()
    assert [len(ids) for ids, _ in seen] == [4, 2, 2] and data["pending"] == {} and data["dropped"] == 0
    # The failed parent is logged with what it spent, so the log adds up to every recheck token charged.
    assert [(r["segments"], r["checked"]) for r in data["runs"]] == [(4, 0), (2, 2), (2, 2)]
    assert sum(r["input_tokens"] for r in data["runs"]) == 30


def test_a_cards_old_spelling_is_only_checked_where_the_source_names_the_word(tmp_path):
    card = {**DECISION, "olds": ["利西安"], "former": []}
    rows = [("레오넬드가 루시안을 보았다.", "他看着利西安。"), ("루시안이 웃었다.", "利西安笑了。"), ("", "利西安走了。")]
    workspace = _workspace(rows, decisions=(card,))
    plan = plan_recheck(workspace, card)
    assert plan.edits == () and plan.semantic == ("1/0:0", "1/0:2")
    blind = _workspace([("", "利西安走了。")], source=False, decisions=(card,))
    assert plan_recheck(blind, card).semantic == ("1/0:0",)


def test_learning_another_old_spelling_does_not_resend_a_judged_paragraph(tmp_path):
    rows = [("레오넬드와 레오넬드.", "莱昂内尔德和他。")]
    workspace = _workspace(rows)
    queue = _queue(tmp_path)
    queue.decide(workspace, DECISION, SCOPE)
    _judge(queue, workspace, ["1/0:0"])
    grown = {**DECISION, "olds": ["莱昂内尔德", "利西安"]}
    workspace.decisions = (grown,)
    assert queue.decide(workspace, grown, SCOPE)[1] == 0


def test_a_format_retry_records_the_tokens_of_both_replies(tmp_path):
    from transoria.llm.client import LlmRequestError

    calls = []

    def fail(ids):
        calls.append(ids)
        # The first call is the job's own review; the next is the recheck.
        return LlmRequestError("empty", code="review.invalid_reply") if len(calls) == 2 else None

    _job, queue, seen = _run_job_rechecks(tmp_path, lambda *_: asyncio.sleep(0), rows=2, fail=fail)
    runs = queue._load()["runs"]
    assert len(seen) == 2 and [(r["segments"], r["checked"], r["input_tokens"]) for r in runs] == [(2, 2, 20)]


@pytest.mark.parametrize("vouched", [False, True])
def test_a_vouched_old_spelling_is_checked_in_context_and_never_rewritten_by_the_program(vouched):
    decision = {"src": "헤이드", "dst": "哈罗德", "work": "甲", "scope": "work", "olds": ["海德"], "former": [],
                "aliases": ["海德"] if vouched else []}
    workspace = _workspace([("헤이드가 카일을 봤다.", "他看着海德。"), ("카일이 왔다.", "海德来了。")], decisions=(decision,))
    plan = plan_recheck(workspace, decision)
    assert plan.edits == () and plan.semantic == ("1/0:0",)


def test_longer_unlisted_words_are_not_certain_name_matches():
    choice = {"src": "아리", "dst": "亚莉", "work": "甲", "scope": "work", "olds": ["阿里"], "former": ["阿里"]}
    rows = [("아리사가 도착했다.", "阿里莎到了。"), ("마아리가 말했다.", "玛阿里说。"), ("아리가 왔다.", "阿里来了。")]
    plan = plan_recheck(_workspace(rows, decisions=(choice,)), choice)
    assert [e.suggested_dst for e in plan.edits] == ["亚莉来了。"]
    assert plan.semantic == ("1/0:0", "1/0:1")


def test_failed_old_decision_does_not_spend_a_new_decisions_attempts(tmp_path):
    from transoria.llm.client import LlmRequestError

    async def review(n, workspace, queue, store):
        if n == 2:
            changed = {**DECISION, "dst": "莱欧"}
            store["decisions"] = (changed,)
            workspace.decisions = (changed,)
            queue.decide(workspace, changed, SCOPE)
        if n <= 3:
            raise LlmRequestError("failed")

    _, queue, seen = _run_job_rechecks(tmp_path, review, rows=1)
    assert len(seen) == 4 and all("莱欧" in brief for _, brief in seen[2:])
    assert not queue.pending() and queue._load()["dropped"] == 0


def test_two_terms_do_not_share_failures_and_unsent_terms_get_both_attempts(tmp_path):
    second = {"src": "바로아", "dst": "巴洛亚", "work": "甲", "scope": "work", "olds": ["瓦卢瓦"]}
    workspace = _workspace([("레오넬드와 레오넬드. 바로아.", "莱昂内尔德和他。瓦卢瓦。")], decisions=(DECISION, second))
    queue = _queue(tmp_path)
    queue.decide(workspace, DECISION, SCOPE)
    sent = queue.request(workspace, ["1/0:0"]).sent
    queue.give_up(workspace, sent)
    queue.decide(workspace, second, SCOPE)
    queue.give_up(workspace, sent)
    assert queue._load()["pending"] == {"1/0:0": ["바로아"]}
    queue = _queue(tmp_path)
    second_sent = queue.request(workspace, ["1/0:0"]).sent
    queue.give_up(workspace, second_sent)
    assert queue.pending() == ("1/0:0",)
    queue.give_up(workspace, second_sent)
    assert not queue.pending() and queue._load()["dropped"] == 1


def test_a_late_answer_cannot_propose_an_outdated_decision(tmp_path):
    from transoria.workflows.translation.review import ReviewSuggestion

    saved = []

    async def review(n, workspace, queue, store):
        if n == 1:
            store["decisions"] = ({**DECISION, "dst": "莱欧"},)
            return (ReviewSuggestion(segment_id="1/0:0", original_dst="莱昂内尔德和他。", suggested_dst="莱奥内尔德和他。",
                                     issue="name", reason="旧决定", term="레오넬드", term_to="莱奥内尔德"),)
        return ()

    _, queue, seen = _run_job_rechecks(tmp_path, review, rows=1, saved=saved)
    assert not saved and len(seen) == 2 and "莱欧" in seen[1][1]
    assert [r["checked"] for r in queue._load()["runs"]] == [0, 1]


def test_stale_format_retry_yields_to_the_new_decision(tmp_path):
    from transoria.llm.client import LlmRequestError

    async def review(n, workspace, queue, store):
        if n == 1:
            store["decisions"] = ({**DECISION, "dst": "莱欧"},)
            raise LlmRequestError("empty", code="review.invalid_reply")

    _, queue, seen = _run_job_rechecks(tmp_path, review, rows=1)
    assert len(seen) == 2 and "莱欧" in seen[1][1] and not queue.pending()
