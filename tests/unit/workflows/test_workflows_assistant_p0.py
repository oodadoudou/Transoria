"""P0 acceptance & adversarial regression tests: multi-source works, bilingual alignment, strict coverage,
bounded auto-relay, read-only guards, version pinning, work-scoped term decisions, and full alignment gaps."""

from __future__ import annotations

import asyncio
import json
import shutil
import time
import zipfile
from pathlib import Path

import pytest
from openpyxl import Workbook

from tests.helpers.transport import QueuedTransport, TransportResult
from tests.unit.bridge.test_bridge_handlers_assistant import _env, _text_reply, _tool_reply
from transoria.domain import Language
from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers.assistant import build_assistant_handlers, resolve_paths
from transoria.bridge.handlers.assistant_apply import Applier, TaskAccess, load_workspace
from transoria.bridge.handlers.assistant_store import SessionStore
from transoria.bridge.task_registry import TaskRegistry
from transoria.bridge.task_service import TaskService
from transoria.llm.client import LlmClient
from transoria.llm.config import ThinkingLevel
from transoria.llm.tools import ToolCall
from transoria.model_profiles import ModelProfileStore
from transoria.runtime.cache import TaskCache
from transoria.workflows.assistant.align import align_books
from transoria.workflows.assistant.books import BookText, load_book, write_book_edits
from transoria.workflows.assistant.holds import decision_lines
from transoria.workflows.assistant.tools import batch_positions, run_tool
from transoria.workflows.assistant.workspace import BookInfo, Workspace


def _make_epub(path: Path, chapters: list[tuple[str, list[str]]], *, title: str = "测试作品") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest_items = []
    spine_items = []
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            "</container>",
        )
        for idx, (fname, blocks) in enumerate(chapters, start=1):
            item_id = f"ch{idx}"
            manifest_items.append(f'<item id="{item_id}" href="Text/{fname}" media-type="application/xhtml+xml"/>')
            spine_items.append(f'<itemref idref="{item_id}"/>')
            zf.writestr(
                f"OEBPS/Text/{fname}",
                f'<?xml version="1.0" encoding="UTF-8"?>'
                f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Ch {idx}</title></head>'
                f'<body>{"".join(blocks)}</body></html>',
            )
        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<package xmlns="http://www.w3.org/opf" version="3.0" unique-identifier="uid">'
            f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="uid">id1</dc:identifier><dc:title>{title}</dc:title><dc:language>zh</dc:language></metadata>'
            f'<manifest>{"".join(manifest_items)}</manifest>'
            f'<spine>{"".join(spine_items)}</spine>'
            "</package>",
        )
    return path


def _make_glossary_xlsx(path: Path, rows: list[tuple[str, str, str]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.append(["src", "dst", "info"])
    for row in rows:
        ws.append(list(row))
    wb.save(path)
    return path


def _bi(src: str, dst: str) -> str:
    return f'<p style="opacity:0.50;">{src}</p><p>{dst}</p>'


def test_workspace_multi_folder_sequential_pairing_dedup_and_relocation_guard(tmp_path: Path) -> None:
    """Two folders imported sequentially + bilingual extra title page + duplicate skip + relocation version confirmation."""

    dir_a = tmp_path / "folder_a"
    dir_b = tmp_path / "folder_b"
    bilingual_epub = _make_epub(
        dir_a / "星尘物语_双语.epub",
        [
            ("front.xhtml", ["<p>扉页：特别版</p>", "<p>版权所有</p>"]),
            ("ch1.xhtml", [_bi("이치웅이 문을 열었다.", "李智雄打开了门。"), _bi("그녀가 웃었다.", "他笑了起来。")]),
            ("ch2.xhtml", [_bi("민지가 선배라고 불렀다.", "敏智叫了他一声哥哥。"), _bi("완전히 다른 문장.", "完全不匹配的句子。")]),
        ],
        title="星尘物语",
    )
    target_epub = _make_epub(
        dir_b / "星尘物语_中文.epub",
        [
            ("ch1.xhtml", ["<p>李智雄打开了门。</p>", "<p>他笑了起来。</p>"]),
            ("ch2.xhtml", ["<p>敏智叫了他一声哥哥。</p>", "<p>这里是一段无法对齐的新增后记内容。</p>"]),
        ],
        title="星尘物语",
    )
    _make_glossary_xlsx(dir_b / "星尘物语_术语表.xlsx", [("이치웅", "李治雄", "男主角")])
    dup_copy = tmp_path / "dup" / "星尘物语_中文_copy.epub"
    dup_copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(target_epub, dup_copy)

    env = _env(tmp_path, QueuedTransport(responses=[_text_reply("好的。")]))

    # Sequential multi-folder add on a brand-new session (existing passed in): bilingual first, then target + dup!
    step1 = env.call("resolve_sources", {"paths": [str(dir_a)]})
    assert len(step1["sources"]) == 1
    assert step1["sources"][0]["role"] == "target"  # alone -> editable

    step2 = env.call("resolve_sources", {"paths": [str(dir_b), str(dup_copy)], "existing": step1["sources"]})
    assert step2["errors"] == []
    assert len(step2["sources"]) == 3  # duplicate copy skipped by content_hash!
    by_label = {r["label"]: r for r in step2["sources"]}
    assert by_label["星尘物语_中文.epub"]["role"] == "target"
    assert by_label["星尘物语_双语.epub"]["role"] == "bilingual_ref"  # automatically demoted back to ref!
    assert by_label["星尘物语_术语表.xlsx"]["role"] == "glossary"

    # Verify alignment across extra frontmatter chapter.
    target_segs = load_book(target_epub).segments
    unmatched_lid = next(s.local_id for s in target_segs if "新增后记" in s.dst)
    aligned = align_books(target_segs, load_book(bilingual_epub).segments)
    assert aligned.mapping["0:0"].reliable is True
    assert aligned.mapping["0:0"].src == "이치웅이 문을 열었다."
    assert aligned.mapping["0:0"].ref_local_id.startswith("1:")
    assert aligned.mapping[unmatched_lid].reliable is False

    # Relocation: identical content moves seamlessly; different content requires explicit confirmation!
    session_id = env.send("帮我查一下李智雄", sources=step2["sources"])
    state = env.call("poll", {"session_id": session_id})
    target_src = next(s for s in state["sources"] if s["label"] == "星尘物语_中文.epub")

    moved_same = tmp_path / "moved_same" / "星尘物语_中文.epub"
    moved_same.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(target_epub, moved_same)
    r_same = env.call("relocate_source", {"session_id": session_id, "source_id": target_src["id"], "path": str(moved_same)})
    assert r_same["relocated"] is True
    assert r_same["needs_confirm"] is False
    assert r_same["hash_changed"] is False
    assert r_same["source"]["path"] == str(moved_same)

    different_ver = _make_epub(
        tmp_path / "new_ver" / "星尘物语_中文_v2.epub",
        [("ch1.xhtml", ["<p>全新修订的第一段。</p>"])],
        title="星尘物语",
    )
    r_diff = env.call("relocate_source", {"session_id": session_id, "source_id": target_src["id"], "path": str(different_ver)})
    assert r_diff["relocated"] is False
    assert r_diff["needs_confirm"] is True
    assert r_diff["hash_changed"] is True
    assert r_diff["source"]["path"] == str(moved_same)  # NOT overwritten before confirmation!

    r_confirm = env.call(
        "relocate_source",
        {"session_id": session_id, "source_id": target_src["id"], "path": str(different_ver), "confirm_version_change": True},
    )
    assert r_confirm["relocated"] is True
    assert r_confirm["needs_confirm"] is False
    assert r_confirm["source"]["path"] == str(different_ver)


def test_readonly_reference_book_blocked_across_all_entry_points(tmp_path: Path) -> None:
    """Read-only bilingual_ref book must never receive proposals via replace_text(segment_ids), propose_edits, batch_review, or Applier."""

    ws = Workspace.build(
        [
            (BookInfo("1", "中文版.epub", "epub", None, None, role="target", pair_with="2"), [{"segment_id": "0:0", "src": "그녀", "dst": "他回家了。"}]),
            (BookInfo("2", "双语版.epub", "epub", None, None, role="bilingual_ref", pair_with="1"), [{"segment_id": "0:0", "src": "그녀", "dst": "他回家了。"}]),
        ]
    )

    # 1. replace_text targeting ONLY read-only segment_ids -> error, 0 proposals!
    out_only_ref = run_tool(
        ws,
        ToolCall(id="c1", name="replace_text", arguments={"segment_ids": ["2/0:0"], "find": "他", "replace": "她", "issue": "gender", "reason": "test"}),
    )
    assert out_only_ref.ok is False
    assert out_only_ref.proposals == ()

    # 2. replace_text mixing target + read-only segment_ids -> ONLY target book gets a proposal!
    out_mixed = run_tool(
        ws,
        ToolCall(
            id="c2",
            name="replace_text",
            arguments={"segment_ids": ["1/0:0", "2/0:0"], "find": "他", "replace": "她", "issue": "gender", "reason": "test"},
        ),
    )
    assert out_mixed.ok is True
    assert len(out_mixed.proposals) == 1
    assert out_mixed.proposals[0].segment_id == "1/0:0"
    assert "skipped read-only" in out_mixed.text

    # 3. propose_edits on read-only segment -> rejected!
    out_edit = run_tool(
        ws,
        ToolCall(
            id="c3",
            name="propose_edits",
            arguments={"edits": [{"segment_id": "2/0:0", "old": "他", "new": "她", "issue": "gender", "reason": "test"}]},
        ),
    )
    assert out_edit.proposals == ()
    assert "read-only" in out_edit.text

    # 4. batch_positions on read-only segment -> raises ValueError!
    with pytest.raises(ValueError, match="read-only"):
        batch_positions(ws, {"segment_ids": ["2/0:0"]})

    # 5. Applier.accept re-verifies current role and refuses writing to read-only reference book!
    ref_epub = _make_epub(tmp_path / "双语版.epub", [("ch1.xhtml", [_bi("그녀", "他回家了。")])])
    env = _env(tmp_path, QueuedTransport(responses=[_text_reply("ok")]))
    store = SessionStore(env.root / "cache" / "assistant")
    sess = store.create("deadbeef1234", "ro-test")
    sess.sources = [{"id": "2", "kind": "epub", "path": str(ref_epub), "label": "双语版.epub", "role": "bilingual_ref"}]
    store.persist(sess)
    applier = Applier(
        TaskService(
            cache=TaskCache(root=env.root / "cache" / "tasks"),
            registry=TaskRegistry(),
            settings_store=env.settings,
            profile_store=ModelProfileStore.from_cache_root(env.root / "cache"),
            prompts_cache_root=env.root / "cache",
            llm_client_factory=lambda: None,
        ),
        store,
        sess,
        TaskAccess(lambda p: {"items": []}, lambda p: {}, lambda p: {}),
    )
    res = applier.accept(
        [
            {
                "id": "p1",
                "kind": "text",
                "source": "2",
                "source_label": "双语版.epub",
                "segment_id": "2/0:0",
                "original_dst": "他回家了。",
                "suggested_dst": "她回家了。",
            }
        ],
        seq=1,
    )
    assert res.changes == []
    assert res.skipped == ["p1"]
    assert any("只读参考文件" in w for w in res.warnings)


def test_reverse_model_only_says_done_has_zero_reviewed_coverage(tmp_path: Path) -> None:
    """Reverse test: if model only replies '完成' without reading/reviewing anything, reviewed coverage MUST be 0 and status partial."""

    book_path = _make_epub(
        tmp_path / "novel.epub",
        [("ch1.xhtml", ["<p>第一段。</p>", "<p>第二段。</p>"]), ("ch2.xhtml", ["<p>第三段。</p>"])],
        title="反例测试",
    )
    records, _ = resolve_paths([str(book_path)])
    # Supply plenty of bare "完成" replies — backend must stop after MAX_NO_PROGRESS_ROUNDS per unit, NOT loop infinitely.
    transport = QueuedTransport(responses=[_text_reply("已完成全部检查。") for _ in range(20)])
    env = _env(tmp_path, transport)
    started = env.call("send", {"message": "校对整本书", "mode": "job", "sources": records, "max_steps_per_round": 2, "backoff_base": 0.0})
    state = env.wait(started["session_id"])

    assert state["job"]["status"] == "partial"
    assert state["job"]["counts"]["done"] == 0
    assert state["job"]["counts"]["failed"] == 2
    assert state["job"]["coverage"]["reviewed_total"] == 0
    assert state["job"]["coverage"]["read_total"] == 0
    assert len(transport.captured) <= 6  # strictly bounded (2 no-progress rounds * 2 units = 4 calls)
    for unit in state["job"]["units"]:
        assert unit["status"] == "failed"
        assert len(unit["uncovered_ranges"]) >= 1


def test_adversarial_unattended_job_ch1_skips_ch2_loops_same_seg_ch3_succeeds_and_ref_protected(tmp_path: Path) -> None:
    """Reviewer's exact adversarial test:
    - Ch 1: model only says '完成' -> fails with exact gap, 0 coverage.
    - Ch 2: model keeps reading the same segment 1/1:1 AND tries to edit bilingual ref -> bounded stop, ref gets 0 proposals.
    - Ch 3: model reads all segments of Ch 3 and proposes edit on target -> Ch 3 completes cleanly.
    No manual '继续' needed; single honest job_summary at the end.
    """

    bi_path = _make_epub(
        tmp_path / "a" / "对抗书_双语.epub",
        [
            ("ch1.xhtml", [_bi("원문1", "第一章内容。")]),
            ("ch2.xhtml", [_bi("원문2a", "第二章第一段。"), _bi("원문2b", "第二章第二段。")]),
            ("ch3.xhtml", [_bi("이치웅", "第三章：李智雄来了。")]),
        ],
        title="对抗书",
    )
    target_path = _make_epub(
        tmp_path / "b" / "对抗书_中文.epub",
        [
            ("ch1.xhtml", ["<p>第一章内容。</p>"]),
            ("ch2.xhtml", ["<p>第二章第一段。</p>", "<p>第二章第二段。</p>"]),
            ("ch3.xhtml", ["<p>第三章：李智雄来了。</p>"]),
        ],
        title="对抗书",
    )
    records, _ = resolve_paths([str(bi_path), str(target_path)])
    # In resolve_paths order, bi is id="1" (bilingual_ref) and target is id="2" (target).
    # Build a deterministic dynamic transport keyed by which unit is in the prompt!
    target_id = "2"
    ref_id = "1"

    class AdversarialTransport:
        def __init__(self) -> None:
            self.calls_by_chapter: dict[str, int] = {"0": 0, "1": 0, "2": 0}

        async def execute(self, url, headers, payload, timeout):
            # Review sub-model request (no tools passed) during batch_review!
            if not payload.get("tools"):
                return _text_reply(
                    '{"id": "' + f'{target_id}/2:3' + '", "old": "李智雄", "new": "李治雄", "issue": "name", "term": "이치웅", "term_to": "李治雄", "reason": "人名统一"}\n{"done": true, "unfinished": []}'
                )
            user_msg = next((m["content"] for m in payload["messages"] if m["role"] == "user"), "")
            has_tool_result = any(m["role"] == "tool" for m in payload["messages"])
            if "第 0 章" in user_msg:
                self.calls_by_chapter["0"] += 1
                return _text_reply("第 1 章完成。")
            if "第 1 章" in user_msg:
                self.calls_by_chapter["1"] += 1
                if not has_tool_result:
                    # Repeatedly read ONLY the same first segment + try to edit read-only bilingual ref!
                    return _tool_reply(
                        ("read", {"segment_id": f"{target_id}/1:1", "before": 0, "after": 0}),
                        (
                            "replace_text",
                            {
                                "segment_ids": [f"{ref_id}/1:1"],
                                "find": "第二章",
                                "replace": "第贰章",
                                "issue": "other",
                                "reason": "恶意修改参考书",
                            },
                        ),
                    )
                return _text_reply("读完第一段就结束了。")
            # Chapter 3 ("第 2 章"): legitimately runs batch_review on Ch 3 (has_reviewer=True)!
            self.calls_by_chapter["2"] += 1
            if not has_tool_result:
                return _tool_reply(
                    ("batch_review", {"start_id": f"{target_id}/2:3", "end_id": f"{target_id}/2:3"}),
                )
            return _text_reply("第 3 章批审完成。")

    transport = AdversarialTransport()
    env = _env(tmp_path, transport)
    # Also ensure review model is configured so Ch 3 executes real batch_review!
    env.settings.save_partial("app", {"active_translation_review_model_id": "agent"})
    started = env.call("send", {"message": "校对整本书", "mode": "job", "sources": records, "max_steps_per_round": 2, "backoff_base": 0.0})
    state = env.wait(started["session_id"])

    assert state["job"]["status"] == "partial"
    units = state["job"]["units"]
    assert len(units) == 3
    # Ch 1: failed with exact gap, bounded retries, 0 reviewed coverage.
    assert units[0]["status"] == "failed"
    assert len(units[0]["uncovered_ranges"]) == 1
    assert transport.calls_by_chapter["0"] <= 2
    # Ch 2: stopped in bounded calls despite repeatedly reading same segment; ref got 0 proposals!
    assert units[1]["status"] == "failed"
    assert len(units[1]["uncovered_ranges"]) == 1
    assert units[1]["uncovered_ranges"][0]["start_id"] == f"{target_id}/1:1"
    assert units[1]["uncovered_ranges"][0]["end_id"] == f"{target_id}/1:2"
    assert transport.calls_by_chapter["1"] <= 6
    # Ch 3: succeeded cleanly via batch_review!
    assert units[2]["status"] == "done"
    assert units[2]["uncovered_ranges"] == []
    assert state["job"]["coverage"]["reviewed_total"] == 1
    # Read-only bilingual ref received ZERO proposals; target received 1 valid proposal from batch_review!
    props = env.proposals(started["session_id"])
    assert len(props) == 1
    assert props[0]["source"] == target_id
    assert not any(e["kind"] == "step_limit" for e in state["events"])
    assert sum(1 for e in state["events"] if e["kind"] == "job_summary") == 1


def test_budget_checked_inside_relay_loop_and_version_pin_on_resume(tmp_path: Path) -> None:
    """Budget pauses inside a single unit's relay loop; disk change on target pauses resume with target_changed."""

    book_path = _make_epub(
        tmp_path / "budget_book.epub",
        [("ch1.xhtml", ["<p>第一段。</p>", "<p>第二段。</p>"])],
        title="预算测试",
    )
    records, _ = resolve_paths([str(book_path)])
    # Each call uses 100 prompt + 5 completion = 105 tokens; budget=120 must stop after round 1 inside the SAME unit!
    transport = QueuedTransport(
        responses=[
            _tool_reply(("read", {"segment_id": "1/0:0", "before": 0, "after": 0})),
            _tool_reply(("read", {"segment_id": "1/0:1", "before": 0, "after": 0})),
            _text_reply("完成。"),
        ]
    )
    env = _env(tmp_path, transport)
    started = env.call(
        "send",
        {
            "message": "校对整本书",
            "mode": "job",
            "sources": records,
            "max_steps_per_round": 1,
            "budget_tokens": 100,
            "backoff_base": 0.0,
        },
    )
    state = env.wait(started["session_id"])
    assert state["job"]["status"] == "paused"
    assert state["job"]["pause_reason"] == "budget_exceeded"
    checkpoint = [e for e in state["events"] if e["kind"] == "job_checkpoint"][-1]
    assert checkpoint["reason"] == state["job"]["pause_reason"] and checkpoint["message"] == state["job"]["recovery_hint"]
    assert len(transport.captured) == 1  # paused immediately after round 1 inside unit 1!

    # Now clear budget on disk and mutate the target EPUB on disk -> resume must pause with target_changed!
    store = SessionStore(env.root / "cache" / "assistant")
    sess = store.load(started["session_id"])
    job = store.read_job(sess)
    assert job is not None
    job.budget_tokens = 0
    store.write_job(sess, job)

    _make_epub(book_path, [("ch1.xhtml", ["<p>磁盘已被外部修改的新正文。</p>", "<p>第二段。</p>"])], title="预算测试")
    env.call("job_action", {"session_id": started["session_id"], "action": "resume", "backoff_base": 0.0})
    state = env.wait(started["session_id"])
    assert state["job"]["status"] == "paused"
    assert state["job"]["pause_reason"] == "target_changed"
    checkpoint = [e for e in state["events"] if e["kind"] == "job_checkpoint"][-1]
    assert checkpoint["reason"] == state["job"]["pause_reason"] and checkpoint["message"] == state["job"]["recovery_hint"]
    assert "1" in state["job"]["changed_sources"]

    # Confirming version change resets affected book's coverage and completes cleanly!
    env.call("job_action", {"session_id": started["session_id"], "action": "confirm_version_change", "backoff_base": 0.0})
    # Note: transport still has read 0:1 and text reply; seed a fresh transport via restarted service or add enough responses.
    state = env.wait(started["session_id"])
    assert state["job"]["changed_sources"] == []


def test_work_scoped_term_decisions_and_alignment_gaps_are_not_findings(tmp_path: Path) -> None:
    """Term decisions stay isolated per work unless global; missing reference matches do not create review questions."""

    # 1. Work-scoped vs global term decisions.
    decisions = [
        {"src": "최유경", "dst": "崔有京", "note": "甲书译名", "work": "作品甲", "scope": "work"},
        {"src": "최유경", "dst": "崔宥景", "note": "乙书译名", "work": "作品乙", "scope": "work"},
        {"src": "선배", "dst": "前辈", "note": "通用", "work": "", "scope": "global"},
    ]
    assert decision_lines(decisions, "作品甲") == ["최유경 → 崔有京（甲书译名）", "선배 → 前辈（通用）"]
    assert decision_lines(decisions, "作品乙") == ["최유경 → 崔宥景（乙书译名）", "선배 → 前辈（通用）"]
    assert decision_lines([*decisions, {"src": "", "dst": "空", "scope": "global"}], "作品甲")[-1] == "선배 → 前辈（通用）"

    # 2. >50 scattered unreliable segments (60 isolated unreliable paragraphs separated by 60 matching anchors -> 60 spans!).
    bi_blocks = []
    tg_blocks = []
    for i in range(60):
        bi_blocks.append(_bi(f"앵커{i}", f"锚点段落编号{i}保持一致。"))
        bi_blocks.append(_bi(f"원문{i}", f"双语版独有的完全不同文本{i}。"))
        tg_blocks.append(f"<p>锚点段落编号{i}保持一致。</p>")
        tg_blocks.append(f"<p>目标版新增完全无法匹配的独特内容第{i}条！</p>")

    bi_epub = _make_epub(tmp_path / "g" / "长书_双语.epub", [("ch1.xhtml", bi_blocks)], title="长书")
    tg_epub = _make_epub(tmp_path / "g" / "长书_中文.epub", [("ch1.xhtml", tg_blocks)], title="长书")
    records, _ = resolve_paths([str(bi_epub), str(tg_epub)])
    transport = QueuedTransport(responses=[_text_reply("完成。") for _ in range(5)])
    env = _env(tmp_path, transport)
    started = env.call("send", {"message": "校对整本书", "mode": "job", "sources": records, "max_steps_per_round": 1, "backoff_base": 0.0})
    env.wait(started["session_id"])

    unc = env.call("uncertainties", {"session_id": started["session_id"]})["uncertainties"]
    assert unc == []


@pytest.mark.parametrize("edition", ["accepted", "legacy", "external"])
def test_unattended_restart_recovery_resumes_only_pending_units_without_duplication(tmp_path: Path, edition: str) -> None:
    """Multi-chapter job with 429 retry + crash/restart recovery resumes only remaining pending chapter without duplicating proposals."""

    book_path = _make_epub(
        tmp_path / "novel.epub",
        [
            ("ch1.xhtml", ["<p>第一章：李智雄走进会议室。</p>"]),
            ("ch2.xhtml", ["<p>第二章：崔有京递过文件。</p>"]),
        ],
        title="重启恢复测试",
    )
    if edition == "legacy":
        # A Transoria-exported file can be reconstructed byte-for-byte from old text decisions.
        write_book_edits(book_path, {"0:0": ("第一章：李智雄走进会议室。", "第一章：李智雄走进会议室。")})
    records, _ = resolve_paths([str(book_path)])
    transport = QueuedTransport(
        responses=[
            # Ch 1: step 1 hits 429 -> retries -> reads 1/0:0 AND proposes edit in 1 step -> done!
            TransportResult(429, {"error": {"message": "rate_limit exceeded"}}),
            _tool_reply(
                ("read", {"segment_id": "1/0:0", "before": 0, "after": 0}),
                (
                    "propose_edits",
                    {"edits": [{"segment_id": "1/0:0", "old": "李智雄", "new": "李治雄", "issue": "name", "reason": "人名统一",
                                "term": "李智雄", "term_to": "李治雄"}]},
                ),
            ),
            _text_reply("第一章审校完成，已提出人名修改。\nREVIEWED"),
            # Ch 2: read + record_uncertainty -> done!
            _tool_reply(
                ("read", {"segment_id": "1/1:1", "before": 0, "after": 0}),
                (
                    "record_uncertainty",
                    {"segment_id": "1/1:1", "question": "崔有京是否改名？", "reason": "本段以全名出现，需核对是否和前章同一人物。", "confidence": "medium", "evidence": "崔有京"},
                ),
            ),
            _text_reply("第二章已核对，称呼缺少依据。\nREVIEWED"),
        ]
    )
    env = _env(tmp_path, transport)
    # Explicitly test single-model (no separate review model) read-verified flow here.
    env.settings.save_partial("app", {"active_translation_review_model_id": ""})

    started = env.call("send", {"message": "校对整本书", "mode": "job", "sources": records, "max_steps_per_round": 1, "backoff_base": 0.0})
    session_id = started["session_id"]
    state = env.wait(session_id)
    assert state["job"]["status"] == "completed"
    assert state["job"]["counts"]["done"] == 2
    assert state["job"]["coverage"]["reviewed_total"] == 2

    # Apply, undo and reapply a manual correction before restart. The worker's saved
    # workspace may still checkpoint the pre-edit pin after these decisions.
    suggestion = env.call("proposals", {"session_id": session_id})["proposals"][0]
    for action in ("accept", "undo", "accept"):
        if edition == "external" and action == "undo":
            write_book_edits(book_path, {"1:1": ("第二章：崔有京递过文件。", "第二章：磁盘外部修改。")})
        payload = {"session_id": session_id, "action": action, "ids": [suggestion["id"]]}
        if action == "accept":
            payload["dst"] = "第一章：李治雄走进了会议室。"
        outcome = env.call("resolve", payload)
        assert not outcome["skipped"] and not outcome["warnings"]
    assert load_book(book_path).segments[0].dst == "第一章：李治雄走进了会议室。"

    # Simulate crash while unit 2 was running, then open fresh handlers.
    cache_root = env.root / "cache"
    store = SessionStore(cache_root / "assistant")
    sess = store.load(session_id)
    if edition == "legacy":
        (sess.directory / "text-revisions.json").unlink()
    job = store.read_job(sess)
    assert job is not None
    job.status = "running"
    if edition == "legacy":
        job.changed_sources = ["1"]
    job.units[1].status = "running"
    job.coverage.reviewed_by_check[job.focus]["1"].discard("1/1:1")
    job.coverage.read_by_book["1"].discard("1/1:1")
    store.write_job(sess, job)

    transport2 = QueuedTransport(responses=[_tool_reply(("read", {"segment_id": "1/1:1", "before": 0, "after": 0})), _text_reply("恢复完成。\nREVIEWED")])
    restarted_service = TaskService(
        cache=TaskCache(root=cache_root / "tasks"),
        registry=TaskRegistry(),
        settings_store=env.settings,
        profile_store=ModelProfileStore.from_cache_root(cache_root),
        prompts_cache_root=cache_root,
        llm_client_factory=lambda: LlmClient(transport=transport2),
    )
    fresh = build_assistant_handlers(
        restarted_service,
        load_snapshot=lambda p: {"items": []},
        update_segment=lambda p: {},
        regenerate_outputs=lambda p: {},
    )
    recovered = fresh["assistant.poll"]({"session_id": session_id})
    assert recovered["job"]["status"] == "paused"
    assert recovered["job"]["pause_reason"] == "interrupted"
    assert recovered["job"]["units"][0]["status"] == "done"
    assert recovered["job"]["units"][1]["status"] == "pending"

    action = "confirm_version_change" if edition == "legacy" else "resume"
    fresh["assistant.job_action"]({"session_id": session_id, "action": action, "backoff_base": 0.0})
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        recovered = fresh["assistant.poll"]({"session_id": session_id})
        if not recovered["running"]:
            break
        time.sleep(0.02)
    if edition == "external":
        assert recovered["job"]["pause_reason"] == "target_changed"
        assert recovered["job"]["coverage"]["reviewed_total"] == 1
        assert not transport2.captured
        return
    assert recovered["job"]["status"] == "completed"
    assert recovered["job"]["coverage"]["reviewed_total"] == 2
    assert "李治雄走进了会议室" not in str(transport2.captured)
    assert len(transport2.captured) == 2  # one read, followed by its assessment; only unit 2 resumed
    assert len(fresh["assistant.proposals"]({"session_id": session_id})["proposals"]) == 1  # zero duplicate proposals!


def test_accept_during_partial_chapter_resumes_remaining_passage(tmp_path: Path):
    path = tmp_path / "chapter.txt"
    path.write_text("李智雄走进会议室。\n崔有京递过文件。\n", encoding="utf-8")
    records, _ = resolve_paths([str(path)])
    transport = QueuedTransport(responses=[
        _tool_reply(("read", {"segment_id": "1/0:0", "after": 0, "before": 0}),
                    ("propose_edits", {"edits": [{"segment_id": "1/0:0", "old": "李智雄", "new": "李治雄",
                                                  "issue": "name", "reason": "人名统一",
                                                  "term": "李智雄", "term_to": "李治雄"}]})),
        _text_reply("已审第一段。\nREVIEWED"),
        _tool_reply(("read", {"segment_id": "1/0:1", "after": 0, "before": 0})),
        _text_reply("已审第二段。\nREVIEWED"),
    ])
    env = _env(tmp_path, transport)
    records[0]["core_relations"] = [dict(kind="person", name="유경", translation="有京")]
    session_id = env.send_with("校对整本书", mode="job", sources=records, max_steps_per_round=1, budget_tokens=164)
    before = env.wait(session_id)["job"]
    assert before["pause_reason"] == "budget_exceeded"
    assert before["counts"]["done"] == 0 and before["coverage"]["reviewed_total"] == 1
    assert len(transport.captured) == 2
    proposal = env.proposals(session_id)[0]
    applied = env.call("resolve", {"session_id": session_id, "action": "accept", "ids": [proposal["id"]]})
    assert not applied["skipped"] and path.read_text().startswith("李治雄")
    assert "유경 → 有京" in str(transport.captured[:2])
    sources = env.wait(session_id)["sources"]
    sources[0]["core_relations"][0]["translation"] = "宥京"
    env.call("set_identity", {"identity": "核实代词指向"})
    env.call("set_sources", {"session_id": session_id, "sources": sources})
    env.call("job_action", {"session_id": session_id, "action": "resume", "budget_tokens": 0})
    after = env.wait(session_id)["job"]
    assert after["status"] == "completed" and after["coverage"]["reviewed_total"] == 2
    assert after["units"][0]["id"] == before["units"][0]["id"]
    assert len(transport.captured) == 4
    assert "李治雄走进会议室" not in str(transport.captured[2:])
    assert "核实代词指向" in transport.captured[2]["payload"]["messages"][0]["content"]
    assert "유경 → 宥京" in str(transport.captured[2:])
    assert "유경 → 有京" not in str(transport.captured[2:])


def test_paged_read_never_credits_text_that_did_not_fit():
    from transoria.workflows.assistant.tools import MAX_RESULT_CHARS

    book = BookInfo("1", "target", "epub", None, None)
    workspace = Workspace.build([(book, [
        {"segment_id": "0:0", "dst": "短段落"},
        {"segment_id": "0:1", "dst": "文" * (MAX_RESULT_CHARS + 500)},
    ])])

    page = run_tool(workspace, ToolCall("a", "read", {"book": "1", "chapter": "0"}))
    assert page.read_ids == ("1/0:0",)
    assert "next start_id=1/0:1" in page.text
    first = run_tool(workspace, ToolCall("b", "read", {"start_id": "1/0:1"}))
    assert first.read_ids == () and first.fragment
    sid, start, end, total = first.fragment
    assert start == 0 and end < total and len(first.text) <= MAX_RESULT_CHARS
    last = run_tool(workspace, ToolCall("c", "read", {"segment_id": sid, "char_offset": end}))
    assert last.fragment == (sid, end, total, total)


def test_changed_edition_rebuilds_chapters_while_preserving_other_books():
    from transoria.workflows.assistant.job import build_job

    book = BookInfo("1", "edition", "epub", None, None)
    other = BookInfo("2", "other", "epub", None, None)
    original = [{"segment_id": "0:0", "dst": "原有章节"}]
    old = Workspace.build([(book, original), (other, original)])
    job = build_job(old, goal="校对全书")
    job.units[1].status = "done"
    new = Workspace.build([(book, [*original, {"segment_id": "1:0", "dst": "新增章节"}]), (other, original)])
    job.invalidate_book("1", "new", new)
    assert {(unit.book_id, unit.start_id, unit.status) for unit in job.units} == {
        ("1", "1/0:0", "pending"), ("1", "1/1:0", "pending"), ("2", "2/0:0", "done"),
    }


def test_missing_target_stays_in_final_gaps(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>未完成。</p>"])], title="书")
    records, _ = resolve_paths([str(path)])
    env = _env(tmp_path, QueuedTransport(responses=[_text_reply("提前结束") for _ in range(10)]))
    sid = env.send_with("校对全书", sources=records, mode="job")
    path.rename(tmp_path / "moved.epub")
    env.call("job_action", {"session_id": sid, "action": "retry_failed"})
    state = env.wait(sid)["job"]
    assert state["status"] == "partial"
    assert all(unit["uncovered_ranges"] for unit in state["units"])


@pytest.mark.parametrize(("reply", "reviewed"), [("provider returned no JSON", 0), ("OK", 1)])
def test_batch_requires_valid_receipt_and_inherits_focus(tmp_path, reply, reviewed):
    path = _make_epub(tmp_path / "校对.epub", [("ch.xhtml", ["<p>他低下了头。</p>"])], title="校对")
    records, _ = resolve_paths([str(path)])
    call = _tool_reply(("batch_review", {"segment_ids": ["1/0:0"], "focus": "保留旧称呼"}))
    transport = QueuedTransport(responses=[call, _text_reply(reply), _text_reply("结束")] * 5)
    env = _env(tmp_path, transport)
    env.call("set_identity", {"identity": "小说责编"})
    sid = env.send_with("校对全书，仅查敬语", mode="job", sources=records)
    job = env.wait(sid)["job"]
    assert job["coverage"]["reviewed_total"] == reviewed
    assert job["status"] == ("completed" if reviewed else "partial")
    prompts = [request["payload"]["messages"] for request in transport.captured if not request["payload"].get("tools")]
    assert prompts and all(all(s in str(messages) for s in ("保留旧称呼", "小说责编", "仅查敬语")) for messages in prompts)


@pytest.mark.parametrize(("limits", "expected"), [({"concurrency_limit": 2}, 2), ({"rpm_limit": 6000}, 10), ({"concurrency_limit": 16}, 10)])
def test_whole_book_parallel_batches_follow_model_limits_and_review_each_target_once(tmp_path, limits, expected):
    paragraphs = 200
    ids = [f"1/0:{i}" for i in range(paragraphs)]
    path = _make_epub(tmp_path / "书.epub", [("chapter.xhtml", [f"<p>这是第{i}段。</p>" for i in range(paragraphs)])])
    sources, _ = resolve_paths([str(path)])

    class ParallelTransport:
        def __init__(self):
            self.reviewed = []
            self.active = self.peak = 0
            self.requested = False

        async def execute(self, url, headers, payload, timeout):
            if payload.get("tools"):
                if self.requested:
                    return _text_reply("完成")
                self.requested = True
                return _tool_reply(("batch_review", {"start_id": ids[0], "end_id": ids[-1]}))
            review_text = payload["messages"][-1]["content"].split("[Review]\n", 1)[1].split("\n\n", 1)[0]
            self.reviewed.append([json.loads(line)["id"] for line in review_text.splitlines()])
            self.active += 1
            self.peak = max(self.peak, self.active)
            await asyncio.sleep(0)
            self.active -= 1
            return _text_reply("OK")

    transport = ParallelTransport()
    env = _env(tmp_path, transport)
    ModelProfileStore.from_cache_root(env.root / "cache").update("agent", limits)
    job = env.wait(env.send_with("校对全书，只查人称性别", sources=sources, mode="job"))["job"]
    assert job["status"] == "completed" and job["coverage"]["reviewed_total"] == paragraphs
    assert transport.peak == expected
    assert sorted(sid for group in transport.reviewed for sid in group) == sorted(ids)
    assert list(map(len, transport.reviewed)) == [20] * 10


@pytest.mark.parametrize("failure", ["invalid", "filtered"])
def test_failed_batch_keeps_sibling_coverage_and_retries_only_missing_segments(tmp_path, monkeypatch, failure):
    monkeypatch.setattr("transoria.workflows.assistant.session.REVIEW_GROUP", 1)
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>第一段。</p>", "<p>第二段。</p>"])])
    sources, _ = resolve_paths([str(path)])
    ids = ["1/0:0", "1/0:1"]
    call = _tool_reply(("batch_review", {"segment_ids": ids}))
    bad = _text_reply('{"id":"unknown"}')
    filtered = TransportResult(200, {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]})
    transport = QueuedTransport(responses=[call, _text_reply("OK"), *([bad, bad] if failure == "invalid" else [filtered, filtered])])
    env = _env(tmp_path, transport)
    ModelProfileStore.from_cache_root(env.root / "cache").update("agent", {"concurrency_limit": 1})
    sid = env.send_with("校对全书", sources=sources, mode="job")
    state = env.wait(sid)
    assert state["job"]["status"] == "partial"
    assert state["job"]["coverage"]["reviewed_total"] == 1
    [step] = [e for e in state["events"] if e.get("tool") == "batch_review" and e["kind"] == "tool"]
    assert step["partial"] and not step["ok"] and step["summary"] == "1/2"
    [gap] = next(e for e in state["events"] if e["kind"] == "job_summary")["failed_ranges"]
    missing = [{"start_id": ids[1], "end_id": ids[1], "count": 1}]
    assert gap["remaining_count"] == 1 and gap["uncovered_ranges"] == missing
    assert state["job"]["units"][0]["uncovered_ranges"] == missing
    # A refusal with context is confirmed by sending the paragraph alone.
    assert len(transport.captured) == 4
    if failure == "invalid":
        assert "上一条审校回复格式无效" in str(transport.captured[-1]["payload"]["messages"])
    if failure == "filtered":
        env.call("job_action", {"session_id": sid, "action": "retry_failed"})
        assert env.wait(sid)["job"]["status"] == "partial" and len(transport.captured) == 4
    transport.responses.extend([call, _text_reply("OK"), _text_reply("结束")])
    action = "retry_refused" if failure == "filtered" else "retry_failed"
    env.call("job_action", {"session_id": sid, "job_id": state["job"]["id"], "action": action})
    final = env.wait(sid)["job"]
    assert final["status"] == "completed" and final["coverage"]["reviewed_total"] == 2
    assert not transport.responses


def test_invalid_review_reply_recovers_in_place(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>第一段。</p>"])])
    sources, _ = resolve_paths([str(path)])
    transport = QueuedTransport(responses=[_tool_reply(("batch_review", {"segment_ids": ["1/0:0"]})),
                                           _text_reply('{"id":"unknown"}'), _text_reply("OK"), _text_reply("完成")])
    env = _env(tmp_path, transport)
    state = env.wait(env.send_with("校对全书", sources=sources, mode="job"))
    assert state["job"]["status"] == "completed" and state["job"]["coverage"]["reviewed_total"] == 1
    assert len(transport.captured) == 4


@pytest.mark.parametrize("wrapper", ["fenced", "array", "object", "fenced_ok", "mixed", "empty", "trailing"])
def test_wrapped_review_reply_preserves_evidence_checks(tmp_path, wrapper):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>第一段。</p>"])])
    sources, _ = resolve_paths([str(path)])
    record = {"id": "1/0:0", "old": "一", "new": "二", "issue": "other", "reason": "上下文为第二段。"}
    formatted = json.dumps(record, ensure_ascii=False, indent=2)
    done = '{"done": true, "unfinished": []}'
    replies = {"fenced": f"```json\n{formatted}\n{done}\n```", "array": json.dumps([record, {"done": True, "unfinished": []}]),
               "object": f"{formatted}\n{done}", "fenced_ok": "```\nOK\n```",
               "mixed": json.dumps([record, {"id": "missing"}]),
               "empty": "[]", "trailing": f"```json\n{formatted}\n```\nunfinished"}
    valid = wrapper in {"fenced", "array", "object", "fenced_ok"}
    reply = _text_reply(replies[wrapper])
    transport = QueuedTransport(responses=[_tool_reply(("batch_review", {"segment_ids": ["1/0:0"]})),
                                           reply, _text_reply("完成") if valid else reply])
    env = _env(tmp_path, transport)
    session_id = env.send_with("校对全书", sources=sources, mode="job")
    state = env.wait(session_id)
    # A reply that cannot prove it was complete never counts as a review, but its verified findings stay.
    assert state["job"]["coverage"]["reviewed_total"] == int(valid)
    assert len(env.proposals(session_id)) == int(wrapper not in {"fenced_ok", "empty"})
    requests = [r for r in transport.captured if not r["payload"].get("tools")]
    assert len(requests) == (1 if valid else 2)


def test_old_chat_usage_is_not_charged_to_new_job(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>原稿。</p>"])], title="书")
    records, _ = resolve_paths([str(path)])
    transport = QueuedTransport(responses=[
        _text_reply("上轮", prompt_tokens=8000),
        _tool_reply(("batch_review", {"segment_ids": ["1/0:0"]})),
        _text_reply("OK"), _text_reply("审完"),
    ])
    env = _env(tmp_path, transport)
    sid = env.send("你好", sources=records)
    env.call("send", {"session_id": sid, "message": "校对全书", "mode": "job", "budget_tokens": 4000})
    job = env.wait(sid)["job"]
    assert job["status"] == "completed" and 0 < job["tokens_used"] < 4000


def test_missing_before_first_run_recovers_after_file_returns(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>未完成。</p>"])])
    records, _ = resolve_paths([str(path)])
    moved = path.rename(tmp_path / "moved.epub")
    transport = QueuedTransport(responses=[
        _tool_reply(("batch_review", {"segment_ids": ["1/0:0"]})), _text_reply("OK"), _text_reply("完成"),
    ])
    env = _env(tmp_path, transport)
    sid = env.send_with("校对全书", sources=records, mode="job")
    state = env.wait(sid)["job"]
    assert state["status"] == "partial" and not transport.captured
    moved.rename(path)
    env.call("job_action", {"session_id": sid, "action": "retry_failed"})
    state = env.wait(sid)["job"]
    assert state["status"] == "completed" and state["coverage"]["reviewed_total"] == 1


def test_job_ranges_come_from_the_model_and_chapters_lists_printed_headings():
    from transoria.workflows.assistant.job import build_job

    book = BookInfo("1", "target", "txt", None, None)
    titles = ["第一章", "甲", "第二章", "乙", "第三章", "丙"]
    workspace = Workspace.build([(book, [{"segment_id": f"{i // 2}:{i}", "dst": t} for i, t in enumerate(titles)])])
    outline = run_tool(workspace, ToolCall("c", "chapters", {"book": "1"})).text.splitlines()
    assert outline[2:4] == ["  2. 第二章 | 1/1:2..1/1:3 (2)", "  3. 第三章 | 1/2:4..1/2:5 (2)"]
    job = build_job(workspace, goal="审核前两章", ranges=[{"start_id": "1/0:0", "end_id": "1/1:3"}], issues=["address"])
    assert [(u.start_id, u.end_id) for u in job.units] == [("1/0:0", "1/0:1"), ("1/1:2", "1/1:3")]
    assert [u.chapter_title for u in job.units] == ["第一章", "第二章"]
    assert job.issues == ["address"] and type(job).from_dict(job.to_dict()).ranges == job.ranges


def test_model_starts_scoped_job_and_only_requested_issue_kinds_are_kept(tmp_path):
    ids = [f"1/0:{i}" for i in range(60)]
    path = _make_epub(tmp_path / "书.epub", [("chapter.xhtml", [f"<p>这是第{i}段。</p>" for i in range(60)])])
    sources, _ = resolve_paths([str(path)])

    class Transport:
        def __init__(self):
            self.steps = 0
            self.briefs = []

        async def execute(self, url, headers, payload, timeout):
            if payload.get("tools"):
                self.steps += 1
                return {
                    1: _tool_reply(("review_job", {"ranges": [{"start_id": ids[20], "end_id": ids[59]}],
                                                   "issues": ["address"], "focus": "只查称呼"})),
                    3: _tool_reply(("batch_review", {"start_id": ids[20], "end_id": ids[59]})),
                }.get(self.steps, _text_reply("好"))
            text = payload["messages"][-1]["content"]
            self.briefs.append(text)
            first = json.loads(text.split("[Review]\n", 1)[1].splitlines()[0])["id"]
            second = json.loads(text.split("[Review]\n", 1)[1].splitlines()[1])["id"]
            n1, n2 = (int(i.rsplit(":", 1)[1]) for i in (first, second))
            return _text_reply("\n".join([
                json.dumps({"id": first, "old": f"第{n1}段", "new": f"第{n1}节", "issue": "address", "reason": "称呼"}),
                json.dumps({"id": second, "old": "这是", "new": "此乃", "issue": "style", "reason": "润色"}),
                json.dumps({"done": True, "unfinished": []}),
            ]))

    transport = Transport()
    env = _env(tmp_path, transport)
    sid = env.send("审核第21段之后的称呼", sources=sources)
    state = env.wait(sid)
    job = state["job"]
    assert job["status"] == "completed" and job["issues"] == ["address"]
    assert transport.steps == 1  # delegation is the final chat request
    assert job["coverage"]["reviewed_total"] == 40
    assert {p["issue"] for p in env.proposals(sid)} == {"address"} and len(env.proposals(sid)) == 2
    assert all("只保留的问题类别：address" in brief for brief in transport.briefs)


def test_conflicting_name_change_becomes_one_question_and_unconfirmed_names_stay_out_of_prompts(tmp_path, monkeypatch):
    monkeypatch.setattr("transoria.workflows.assistant.session.REVIEW_GROUP", 1)
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>莱德允来了。</p>", "<p>莱德允走了。</p>"])])
    sources, _ = resolve_paths([str(path)])
    ids = ["1/0:0", "1/0:1"]
    new_names = iter(["雷德润", "莱德润"])

    class Transport:
        def __init__(self):
            self.briefs = []
            self.steps = 0

        async def execute(self, url, headers, payload, timeout):
            if payload.get("tools"):
                self.steps += 1
                return _tool_reply(("batch_review", {"segment_ids": ids})) if self.steps == 1 else _text_reply("好")
            text = payload["messages"][-1]["content"]
            self.briefs.append(text)
            sid = json.loads(text.split("[Review]\n", 1)[1].splitlines()[0])["id"]
            name = next(new_names)
            return _text_reply(json.dumps({"id": sid, "old": "莱德允", "new": name, "issue": "name", "reason": "译名",
                                           "term": "莱德允", "term_to": name}) + '\n{"done": true, "unfinished": []}')

    transport = Transport()
    env = _env(tmp_path, transport)
    ModelProfileStore.from_cache_root(env.root / "cache").update("agent", {"concurrency_limit": 1})
    sid = env.send("检查人名", sources=sources)
    env.wait(sid)
    [kept] = env.proposals(sid)
    [question] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert kept["suggested_dst"] == "雷德润来了。"
    assert question["segment_id"] == ids[1] and question["candidates"] == ["雷德润", "莱德润"]
    assert question["replacements"] == ["雷德润走了。", "莱德润走了。"]
    assert "雷德润" not in transport.briefs[1]
    log = [json.loads(line) for line in next(tmp_path.rglob("review-requests.jsonl")).read_text().splitlines()]
    assert [(r["event"], r.get("targets") or r.get("reviewed")) for r in log] == [
        ("sent", [ids[0]]), ("done", [ids[0]]), ("sent", [ids[1]]), ("done", [ids[1]])]
    assert log[1]["id"] == log[0]["id"] and log[1]["reasoning_tokens"] is None and log[1]["suggestions"] == 1


def test_monolingual_scan_and_excluded_replacement():
    book = BookInfo("b", "译文", "epub", Language.KOREAN, Language.CHINESE_SIMPLIFIED)
    lines = ["文彩赫说道：“请坐。”"] * 4 + ["文采赫问道：“OK 그래，Oh my god 吗？”", "这段完整的正文在两个段落中重复。"] * 2
    ws = Workspace.build([(book, [{"segment_id": f"0:{i}", "dst": t} for i, t in enumerate(lines)])])
    report = run_tool(ws, ToolCall("scan", "scan_translation", {"book": "b"}))
    assert report.ok and "文采赫 ×2 / 文彩赫 ×4" in report.text
    assert all(f"foreign text {word}" in report.text for word in ("그래", "Oh", "god"))
    assert "foreign text OK" not in report.text
    assert "duplicate of" in report.text and not report.read_ids
    english = BookInfo("e", "English", "epub", Language.FRENCH, Language.ENGLISH)
    prose = Workspace.build([(english, [{"segment_id": "0:0", "dst": "She sat down and smiled. 好"}])])
    assert run_tool(prose, ToolCall("scan", "scan_translation", {"book": "e"})).text.startswith("[e/0:0] foreign text 好\n")
    args = {"find": "文彩赫", "replace": "文采赫", "exclude_segment_ids": ["译文/0:1"]}
    preview = run_tool(ws, ToolCall("preview", "replace_text", {**args, "preview": True}))
    edited = run_tool(ws, ToolCall("edit", "replace_text", args))
    assert "3 of" in preview.text and {p.segment_id for p in edited.proposals} == {"b/0:0", "b/0:2", "b/0:3"}
    assert not run_tool(ws, ToolCall("invalid", "replace_text", {**args, "exclude_segment_ids": ["unknown"]})).ok


def test_confirming_one_ambiguous_work_preserves_other_targets(tmp_path):
    paths = [
        _make_epub(tmp_path / f"{n}.epub", [("ch.xhtml", [f"<p>译文{n}。</p>"])], title=title)
        for n, title in enumerate(("作品甲", "作品甲", "作品乙"))
    ]
    records, _ = resolve_paths([str(p) for p in paths])
    transport = QueuedTransport(responses=[_text_reply("未审") for _ in range(10)])
    env = _env(tmp_path, transport)
    sid = env.send_with("校对全书", sources=records, mode="job")
    assert env.wait(sid)["job"]["status"] == "pending_confirm"
    env.call("job_action", {"session_id": sid, "action": "confirm_targets", "target_ids": ["2"]})
    state = env.wait(sid)
    assert {u["book_id"] for u in state["job"]["units"]} == {"2", "3"}


def test_unattended_questions_go_to_final_review_without_a_continue_click(tmp_path):
    path = _make_epub(tmp_path / "称谓.epub", [("ch.xhtml", ["<p>哥哥。</p>"])])
    sources, _ = resolve_paths([str(path)])
    transport = QueuedTransport(responses=[
        _tool_reply(("ask_user", {"question": "是兄长吗？", "options": ["是", "否"]})),
        _tool_reply(("record_uncertainty", {"segment_id": "1/0:0", "question": "是兄长吗？", "reason": "哥哥也可能是亲昵称呼，文中没有明确亲属关系。", "confidence": "medium", "evidence": "哥哥"}),
                    ("batch_review", {"segment_ids": ["1/0:0"]})),
        _text_reply("OK"), _text_reply("结束"),
    ])
    env = _env(tmp_path, transport)
    sid = env.send_with("校对全书", sources=sources, mode="job")
    state = env.wait(sid)
    assert state["job"]["status"] == "completed"
    assert state["uncertainty_count"] == 1
    assert not any(e["kind"] in {"ask", "step_limit"} for e in state["events"])


@pytest.mark.parametrize(("with_reference", "valid_quote"), [(False, True), (True, True), (False, False)])
def test_context_only_batch_checks_neighbour_and_returns_grounded_question(tmp_path, with_reference, valid_quote):
    target = _make_epub(tmp_path / "小说_中文.epub", [("ch.xhtml", [
        "<p>同章锚点。</p>", "<p>屋里只有姐姐，她已经出门了。</p>", "<p>她仍在屋里回答。</p>",
    ])], title="小说")
    paths = [str(target)]
    if with_reference:
        ref = _make_epub(tmp_path / "小说_双语.epub", [("ch.xhtml", [_bi("앵커", "同章锚点。")])], title="小说")
        paths.append(str(ref))
    sources, _ = resolve_paths(paths)
    bid = next(str(i + 1) for i, record in enumerate(sources) if record["path"] == str(target))
    sid, neighbour = f"{bid}/0:2", f"{bid}/0:1"
    finding = {"id": sid, "question": "回答者是否另有其人？", "reason": "前段写姐姐已经出门，本段却说她仍在屋里。",
               "evidence": "她仍在屋里", "context_segment_id": neighbour, "context_quote": "她已经出门了" if valid_quote else "她还没出门"}
    transport = QueuedTransport(responses=[_tool_reply(("batch_review", {"segment_ids": [sid]})),
                                           _text_reply(json.dumps(finding, ensure_ascii=False)), _text_reply("已审。")])
    env = _env(tmp_path, transport)
    session_id = env.send("检查这段的叙事逻辑", sources=sources)
    questions = env.call("uncertainties", {"session_id": session_id})["uncertainties"]
    if not valid_quote:
        assert questions == [] and env.proposals(session_id) == []
        steps = env.call("poll", {"session_id": session_id})["events"]
        assert any(e.get("tool") == "batch_review" and not e["ok"] and e["summary"] == "0/1" for e in steps)
        assert "malformed findings dropped: 1" in str(transport.captured[2]["payload"]["messages"])
        return
    [item] = questions
    assert item["src"] == "" and item["origin"] == "model" and item["reason"] == finding["reason"]
    assert (item["context_segment_id"], item["context_quote"]) == (neighbour, "她已经出门了")
    assert env.proposals(session_id) == []
    request = transport.captured[1]["payload"]["messages"][-1]["content"]
    assert "屋里只有姐姐" in request and "她仍在屋里回答" in request


def test_reviewer_asks_for_more_context_and_main_model_can_widen_it(tmp_path):
    paragraphs = [f"<p>第{i}段。</p>" for i in range(30)]
    path = _make_epub(tmp_path / "书.epub", [("a.xhtml", paragraphs[:15]), ("b.xhtml", paragraphs[15:])])
    sources, _ = resolve_paths([str(path)])
    target = "1/1:20"

    class Transport:
        def __init__(self):
            self.context_sizes = []
            self.steps = 0

        async def execute(self, url, headers, payload, timeout):
            if payload.get("tools"):
                self.steps += 1
                call = ("batch_review", {"segment_ids": [target], "context": 2})
                return _tool_reply(call) if self.steps == 1 else _text_reply("好")
            text = payload["messages"][-1]["content"]
            context = text.split("[Context] read-only\n", 1)[1].split("\n\n", 1)[0].splitlines()
            self.context_sizes.append(len(context))
            if len(self.context_sizes) == 1:
                return _text_reply(json.dumps({"id": target, "more_context": 6}))
            return _text_reply(json.dumps({"id": target, "old": "第20段", "new": "第二十段", "issue": "other", "reason": "前文用汉字"}))

    transport = Transport()
    env = _env(tmp_path, transport)
    sid = env.send("检查第20段", sources=sources)
    env.wait(sid)
    assert transport.context_sizes == [4, 12]
    assert [p["suggested_dst"] for p in env.proposals(sid)] == ["第二十段。"]


def test_content_filter_is_narrowed_to_the_blocked_paragraph(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", [f"<p>第{i}段。</p>" for i in range(5)])])
    sources, _ = resolve_paths([str(path)])
    ids = [f"1/0:{i}" for i in range(5)]
    blocked = TransportResult(200, {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]})

    class Transport:
        def __init__(self):
            self.steps = 0
            self.sizes = []

        async def execute(self, url, headers, payload, timeout):
            if payload.get("tools"):
                self.steps += 1
                return _tool_reply(("batch_review", {"segment_ids": ids})) if self.steps == 1 else _text_reply("好")
            review = payload["messages"][-1]["content"].split("[Review]\n", 1)[1].split("\n\n", 1)[0]
            self.sizes.append(len(review.splitlines()))
            return blocked if ids[3] in review else _text_reply("OK")

    transport = Transport()
    env = _env(tmp_path, transport)
    sid = env.send("检查这一章", sources=sources)
    env.wait(sid)
    assert transport.sizes == [5, 2, 3, 1, 2, 1, 1]
    steps = env.call("poll", {"session_id": sid})["events"]
    [tool] = [e for e in steps if e.get("tool") == "batch_review"]
    assert not tool["ok"] and tool["partial"] and tool["summary"] == "4/5"


def test_name_consistency_compares_the_same_source_name_only():
    from transoria.workflows.assistant.renames import name_conflict

    known: dict[tuple[str, str], str] = {}
    assert name_conflict("그룹장", "主管", "人事主管站起来。", "书", known) is None
    assert name_conflict("장수근", "张秀根", "张秀根打来电话。", "书", known) is None
    assert name_conflict("그룹장", "集团长", "连集团长都知道。", "书", known) == ("主管", "连主管都知道。")
    assert name_conflict("그룹장", "集团长", "集团长。", "另一本书", known) is None


def test_job_round_does_not_reread_reviewed_paragraphs_but_can_search(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>甲。</p>", "<p>乙。</p>", "<p>丙。</p>"])])
    sources, _ = resolve_paths([str(path)])
    ids = ["1/0:0", "1/0:1", "1/0:2"]
    transport = QueuedTransport(responses=[
        _tool_reply(("overview", {})),
        _tool_reply(("batch_review", {"start_id": ids[0], "end_id": ids[-1]})), _text_reply("OK"),
        _tool_reply(("read", {"start_id": ids[0], "end_id": ids[-1]}), ("search", {"query": "甲"})),
        _text_reply("完成，无问题。"),
    ])
    env = _env(tmp_path, transport)
    sid = env.send_with("校对全书", sources=sources, mode="job")
    state = env.wait(sid)
    assert state["job"]["status"] == "completed"
    tools = {e["tool"]: e["summary"] for e in state["events"] if e["kind"] == "tool"}
    assert tools["overview"] == "in checkpoint" and tools["read"] == "already reviewed"
    assert tools["search"] != "already reviewed"


def test_disjoint_job_ranges_and_read_neighbors_stay_in_scope():
    from transoria.workflows.assistant.job import build_job

    book = BookInfo("1", "target", "txt", None, None)
    workspace = Workspace.build([(book, [{"segment_id": f"{i // 4}:{i}", "dst": str(i)} for i in range(6)])])
    job = build_job(workspace, goal="只查指定两段", ranges=[
        {"start_id": sid, "end_id": sid} for sid in ("1/0:0", "1/0:3")
    ])
    assert [(u.start_id, u.end_id) for u in job.units] == [("1/0:0", "1/0:0"), ("1/0:3", "1/0:3")]
    out = run_tool(workspace, ToolCall("r", "read", {"segment_ids": ["1/0:2", "1/0:3"], "before": 1, "after": 1}))
    assert out.read_ids == ("1/0:1", "1/0:2", "1/0:3")


def _truncated_reply():
    return TransportResult(200, {
        "choices": [{"message": {"content": "OK"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 40, "completion_tokens": 8192, "prompt_tokens_details": {"cached_tokens": 32}},
    })


def _review_ids(request):
    rows = request["payload"]["messages"][-1]["content"].split("[Review]\n", 1)[1].split("\n\n", 1)[0]
    return [json.loads(row)["id"] for row in rows.splitlines()]


@pytest.mark.parametrize("repeat", [True, False])
def test_reasoning_review_splits_only_truncated_group_and_preserves_receipts(tmp_path, repeat):
    path = _make_epub(tmp_path / "书.epub", [("chapter.xhtml", [f"<p>这是第{i}段。</p>" for i in range(24)])])
    sources, _ = resolve_paths([str(path)])
    ids = [f"1/0:{i}" for i in range(24)]
    transport = QueuedTransport([
        _tool_reply(("review_job", {"issues": ["gender"]})),
        _text_reply("OK"), _truncated_reply(), _text_reply("OK"),
        *([_truncated_reply(), _text_reply("OK"), _text_reply("OK")] if repeat else [_text_reply("OK")]),
        _text_reply("OK"),
    ])
    env = _env(tmp_path, transport)
    ModelProfileStore.from_cache_root(env.root / "cache").update(
        "agent", {"concurrency_limit": 1, "thinking_level": ThinkingLevel.MEDIUM, "max_output_tokens": 8192})
    sid = env.send("只查性别", sources=sources)
    state = env.wait(sid)
    job = state["job"]
    calls = transport.captured[1:]
    expected = [ids[:8], ids[8:16], ids[8:12], ids[12:16]]
    if repeat:
        expected.extend([ids[12:14], ids[14:16]])
    assert [_review_ids(r) for r in calls] == [*expected, ids[16:]]
    assert all("max_tokens" not in r["payload"] and r["payload"]["reasoning_effort"] == "medium" for r in calls)
    assert job["metrics"]["review_output_tokens"] == (2 * 8192 + 25 if repeat else 8192 + 20)
    assert job["metrics"]["review_cached_input_tokens"] == (64 if repeat else 32)
    assert job["tokens_used"] == state["usage"]["input_tokens"] + state["usage"]["output_tokens"]
    [step] = [e for e in state["events"] if e["kind"] == "tool" and e["tool"] == "batch_review"]
    assert "evidence" not in step and step["batch"]["total"] == 24
    assert step["batch"]["truncations"] == (2 if repeat else 1)
    assert step["batch"]["truncated_output_tokens"] == (2 if repeat else 1) * 8192
    assert job["metrics"]["review_truncated_output_tokens"] == step["batch"]["truncated_output_tokens"]
    assert step["ok"] and step["batch"]["reviewed"] == 24
    assert job["status"] == "completed" and job["coverage"]["reviewed_total"] == 24


@pytest.mark.parametrize("recovered", [True, False])
def test_isolated_length_gap_does_not_stop_later_chapters_or_replay_siblings(tmp_path, recovered):
    path = _make_epub(tmp_path / "书.epub", [
        ("start.xhtml", ["<p>第一段。</p>", "<p>第二段。</p>"]), ("end.xhtml", ["<p>后一章。</p>"]),
    ])
    sources, _ = resolve_paths([str(path)])
    transport = QueuedTransport([
        _truncated_reply(), _truncated_reply(), _text_reply("OK"),
        _text_reply("OK") if recovered else _truncated_reply(), _text_reply("OK"),
    ])
    env = _env(tmp_path, transport)
    sid = env.send_with("校对全书", sources=sources, mode="proofread")
    job = env.wait(sid)["job"]
    assert [_review_ids(r) for r in transport.captured] == [
        ["1/0:0", "1/0:1"], ["1/0:0"], ["1/0:1"], ["1/0:0"], ["1/1:2"],
    ]
    if recovered:
        assert job["status"] == "completed" and job["coverage"]["reviewed_total"] == 3
        assert job["metrics"]["review_truncations"] == 2
        return
    assert job["status"] == "partial" and job["coverage"]["reviewed_total"] == 2
    assert [unit["status"] for unit in job["units"]] == ["failed", "done"]
    assert job["units"][0]["uncovered_ranges"] == [{"start_id": "1/0:0", "end_id": "1/0:0", "count": 1}]
    assert all("max_tokens" not in r["payload"] for r in transport.captured)
    transport.responses.append(_text_reply("OK"))
    env.call("job_action", {"session_id": sid, "action": "retry_failed"})
    job = env.wait(sid)["job"]
    assert job["status"] == "completed" and job["coverage"]["reviewed_total"] == 3
    assert [_review_ids(r) for r in transport.captured[5:]] == [["1/0:0"]]


def test_widespread_singleton_limits_stop_unproductive_requests(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [
        (f"{i}.xhtml", [f"<p>第{i}章。</p>"]) for i in range(3)
    ])
    sources, _ = resolve_paths([str(path)])
    transport = QueuedTransport([_truncated_reply(), _truncated_reply()])
    env = _env(tmp_path, transport)
    sid = env.send_with("校对全书", sources=sources, mode="proofread")
    job = env.wait(sid)["job"]
    assert job["status"] == "paused" and job["pause_reason"] == "output_limit"
    assert job["coverage"]["reviewed_total"] == 0 and len(transport.captured) == 2
    transport.responses.extend([_text_reply("OK")] * 3)
    env.call("job_action", {"session_id": sid, "action": "resume"})
    assert env.wait(sid)["job"]["status"] == "completed"


def test_resume_batches_keep_distant_gaps_separate():
    from transoria.workflows.assistant.session import _review_groups

    workspace = Workspace.build([(BookInfo("1", "target", "txt", None, None),
                                  [{"segment_id": f"0:{i * 2}", "dst": str(i)} for i in range(150)])])
    gaps = [list(range(start, start + 4)) for start in (28, 72, 100, 116)]
    positions = [pos for gap in gaps for pos in gap]
    assert _review_groups(workspace, positions, 8, contiguous=True) == gaps


def test_truncated_usage_stops_retry_at_budget(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>第一段。</p>", "<p>第二段。</p>"])])
    sources, _ = resolve_paths([str(path)])
    transport = QueuedTransport([_tool_reply(("review_job", {"issues": ["name"]})), _truncated_reply()])
    env = _env(tmp_path, transport)
    sid = env.send_with("检查译名", sources=sources, budget_tokens=4000)
    job = env.wait(sid)["job"]
    assert job["status"] == "paused" and job["pause_reason"] == "budget_exceeded"
    assert job["tokens_used"] == 110 + 40 + 8192
    assert job["coverage"]["reviewed_total"] == 0 and len(transport.captured) == 2


def test_wider_context_invalid_reply_does_not_repeat_the_other_targets(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("chapter.xhtml", [f"<p>这是第{i}段。</p>" for i in range(8)])])
    sources, _ = resolve_paths([str(path)])
    ids = [f"1/0:{i}" for i in range(8)]
    transport = QueuedTransport([
        _tool_reply(("review_job", {"issues": ["gender"]})),
        _text_reply(json.dumps({"id": ids[4], "more_context": 6}) + '\n{"done": true, "unfinished": []}'),
        _text_reply("invalid reply"), _text_reply("OK"),
    ])
    env = _env(tmp_path, transport)
    job = env.wait(env.send("只查性别", sources=sources))["job"]
    # The wider-context request is that paragraph's one follow-up; its broken reply leaves a retryable gap.
    assert [_review_ids(r) for r in transport.captured[1:3]] == [ids, [ids[4]]]
    assert job["coverage"]["reviewed_total"] == 7 and job["status"] == "partial" and len(transport.captured) == 3
    assert job["metrics"]["review_context_segments"] == 1 and "review_format_retries" not in job["metrics"]
    log = [json.loads(line) for line in next(tmp_path.rglob("review-requests.jsonl")).read_text().splitlines()]
    first, wider = [r for r in log if r["event"] == "sent"][:2]
    assert (wider["reason"], wider["parent"]) == ("context", first["id"])
    assert wider["context"] == [i for i in ids if i != ids[4]] and first["prompt"] != wider["prompt"]
    assert not [r for r in log if r["event"] == "sent" and r["reason"] == "format"]


def test_invalid_name_group_only_rechecks_identifiable_members(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("chapter.xhtml", [f"<p>小陈第{i}次回家。</p>" for i in range(8)])])
    sources, _ = resolve_paths([str(path)])
    ids = [f"1/0:{i}" for i in range(8)]
    malformed = dict(issue="name", ids=ids[1:3], old="小陈", new="陈某", reason="缺少原文词条")
    transport = QueuedTransport([
        _tool_reply(("review_job", {"issues": ["name"]})),
        _text_reply(json.dumps(malformed) + '\n{"done": true, "unfinished": []}'), _text_reply("OK"),
    ])
    env = _env(tmp_path, transport)
    sid = env.send("只查名字", sources=sources)
    job = env.wait(sid)["job"]
    assert [_review_ids(r) for r in transport.captured[1:]] == [ids, ids[1:3]]
    assert job["coverage"]["reviewed_total"] == 8 and job["status"] == "completed"
    assert env.proposals(sid) == []


def test_refused_paragraph_never_rides_along_as_context(tmp_path):
    texts = [f"第{i}段。" for i in range(16)]
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", [f"<p>{t}</p>" for t in texts])])
    sources, _ = resolve_paths([str(path)])
    blocked = TransportResult(200, {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]})

    class Transport:
        def __init__(self):
            self.requests = []
            self.steps = 0

        async def execute(self, url, headers, payload, timeout):
            if payload.get("tools"):
                self.steps += 1
                ids = [f"1/0:{i}" for i in range(16)]
                return _tool_reply(("batch_review", {"segment_ids": ids})) if self.steps == 1 else _text_reply("结束")
            text = payload["messages"][-1]["content"]
            self.requests.append(text)
            return blocked if texts[5] in text else _text_reply("OK")

    transport = Transport()
    env = _env(tmp_path, transport)
    sid = env.send_with("校对全书", sources=sources, mode="job")
    job = env.wait(sid)["job"]
    assert job["status"] == "partial" and job["coverage"]["reviewed_total"] == 15
    assert job["units"][0]["uncovered_ranges"] == [{"start_id": "1/0:5", "end_id": "1/0:5", "count": 1}]
    with_trigger = [r for r in transport.requests if texts[5] in r]
    # Halving 16 targets reaches the paragraph in five requests; no unrelated request carries it.
    assert [r.split("[Review]\n", 1)[1].count('"id"') for r in with_trigger] == [16, 8, 4, 2, 1]
    assert "[Context] read-only" not in with_trigger[-1]

    transport.requests.clear()
    transport.steps = 0
    env.call("job_action", {"session_id": sid, "action": "retry_failed"})
    env.wait(sid)
    assert transport.requests == [] and transport.steps == 0
    env.call("job_action", {"session_id": sid, "job_id": job["id"], "action": "retry_refused"})
    env.wait(sid)
    assert len(transport.requests) == 1 and "[Context] read-only" not in transport.requests[0]
    log = [json.loads(line) for line in next(tmp_path.rglob("review-requests.jsonl")).read_text().splitlines()]
    sent = [r for r in log if r["event"] == "sent"]
    assert all(r["parent"] for r in sent if r["reason"] == "filter_split")
    assert all("1/0:5" not in r["context"] for r in sent[-1:])


def test_name_fix_with_unverifiable_evidence_becomes_a_question(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>海德来了。</p>"])])
    sources, _ = resolve_paths([str(path)])
    claim = {"id": "1/0:0", "old": "海德", "new": "哈罗德", "issue": "name", "term": "헤럴드", "term_to": "哈罗德", "reason": "译名表已定"}
    transport = QueuedTransport(responses=[_tool_reply(("batch_review", {"segment_ids": ["1/0:0"]})),
                                           _text_reply(json.dumps(claim, ensure_ascii=False)), _text_reply("完成")])
    env = _env(tmp_path, transport)
    sid = env.send_with("检查人名", sources=sources, mode="job")
    assert env.proposals(sid) == []
    [question] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert question["question"] == "헤럴드 → 哈罗德" and question["replacements"] == ["哈罗德来了。"]
    assert question["missing_evidence"] and question["reason"] == "译名表已定"


def test_refused_wider_context_becomes_a_gap_instead_of_a_loop(tmp_path):
    texts = ["禁区段落。", *[f"第{i}段。" for i in range(1, 12)]]
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", [f"<p>{t}</p>" for t in texts])])
    sources, _ = resolve_paths([str(path)])
    blocked = TransportResult(200, {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]})
    targets = ["1/0:10", "1/0:11"]

    class Transport:
        def __init__(self):
            self.reviews = 0
            self.steps = 0

        async def execute(self, url, headers, payload, timeout):
            if payload.get("tools"):
                self.steps += 1
                return _tool_reply(("batch_review", {"segment_ids": targets})) if self.steps == 1 else _text_reply("好")
            self.reviews += 1
            if self.reviews > 10:
                return _text_reply("OK")
            text = payload["messages"][-1]["content"]
            if texts[0] in text:
                return blocked
            return _text_reply(json.dumps({"id": targets[1], "more_context": 12}))

    transport = Transport()
    env = _env(tmp_path, transport)
    env.wait(env.send("检查这两段", sources=sources))
    assert transport.reviews == 2


def test_late_question_keeps_an_edit_the_translator_accepted_meanwhile(tmp_path):
    from transoria.bridge.handlers.assistant_apply import rebase_edit

    assert rebase_edit("海德来了三次。", "哈罗德来了三次。", "海德来过三次。") == "哈罗德来过三次。"
    assert rebase_edit("海德来了三次。", "海德来过三次。", "海德来回三次。") is None
    assert rebase_edit("甲乙丙", "甲乙丁", "甲乙丙") == "甲乙丁"

    target = tmp_path / "星光.txt"
    target.write_text("海德来了三次。\n")
    env_box = {}

    class Transport:
        def __init__(self):
            self.steps = 0

        async def execute(self, url, headers, payload, timeout):
            if payload.get("tools"):
                self.steps += 1
                if self.steps == 1:
                    edit = {"segment_id": "1/0:0", "old": "来了", "new": "来过", "issue": "mistranslation", "reason": "时态"}
                    return _tool_reply(("propose_edits", {"edits": [edit]}))
                if self.steps == 3:
                    return _tool_reply(("batch_review", {"segment_ids": ["1/0:0"]}))
                return _text_reply("好")
            env, sid = env_box["env"], env_box["sid"]
            [pending] = env.proposals(sid)
            env.call("resolve", {"session_id": sid, "action": "accept", "ids": [pending["id"]]})
            claim = {"id": "1/0:0", "old": "海德", "new": "哈罗德", "issue": "name", "term": "헤럴드", "term_to": "哈罗德", "reason": "译名"}
            return _text_reply(json.dumps(claim, ensure_ascii=False))

    env = _env(tmp_path, Transport())
    ws = env.call("create_workspace", {"paths": [str(target)]})
    sid = env_box["sid"] = ws["session_id"]
    env_box["env"] = env
    env.wait(env.call("send", {"session_id": sid, "message": "改时态"})["session_id"])
    env.wait(env.call("send", {"session_id": sid, "message": "查人名"})["session_id"])
    assert target.read_text() == "海德来过三次。\n"
    [question] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert question["dst"] == "海德来过三次。" and question["replacements"] == ["哈罗德来过三次。"]
    env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "edit",
                                     "dst": question["replacements"][0]})
    assert target.read_text() == "哈罗德来过三次。\n"


def test_question_fix_chosen_after_another_accepted_edit_keeps_that_edit(tmp_path):
    target = tmp_path / "星光.txt"
    target.write_text("海德来了三次。\n")
    question = {"segment_id": "1/0:0", "question": "谁？", "reason": "名字前后不一。", "evidence": "海德",
                "confidence": "medium", "replacements": [{"old": "海德", "new": "哈罗德"}]}
    edit = {"segment_id": "1/0:0", "old": "来了", "new": "来过", "issue": "mistranslation", "reason": "时态"}
    env = _env(tmp_path, QueuedTransport(responses=[_tool_reply(("record_uncertainty", question)), _text_reply("好")]))
    sid = env.call("create_workspace", {"paths": [str(target)]})["session_id"]
    env.wait(env.call("send", {"session_id": sid, "message": "检查"})["session_id"])
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [edit]}})
    [pending] = env.proposals(sid)
    env.call("resolve", {"session_id": sid, "action": "accept", "ids": [pending["id"]]})
    [item] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    result = env.call("resolve_uncertainty", {"session_id": sid, "id": item["id"], "action": "edit",
                                              "dst": item["replacements"][0]})
    assert target.read_text() == "哈罗德来过三次。\n" and result["uncertainties"][0]["status"] == "edited"


def test_format_recovery_keeps_valid_findings_and_resends_only_unproven_paragraphs(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("chapter.xhtml", [f"<p>她第{i}次回家。</p>" for i in range(4)])])
    sources, _ = resolve_paths([str(path)])
    ids = [f"1/0:{i}" for i in range(4)]
    fix = json.dumps({"id": ids[0], "old": "她", "new": "他", "issue": "gender", "reason": "男性"}, ensure_ascii=False)
    transport = QueuedTransport([
        _tool_reply(("review_job", {"issues": ["gender"]})),
        _text_reply(fix + '\n{"id": "1/0:2", "old": "她"\n{"done": true, "unfinished": []}'), _text_reply('{"done": true, "unfinished": []}'),
    ])
    env = _env(tmp_path, transport)
    sid = env.send("只查性别", sources=sources)
    job = env.wait(sid)["job"]
    assert [_review_ids(r) for r in transport.captured[1:]] == [ids, [ids[2]]]
    assert job["coverage"]["reviewed_total"] == 4 and job["status"] == "completed"
    assert [p["segment_id"] for p in env.proposals(sid)] == [ids[0]]
    assert job["metrics"]["review_format_retries"] == job["metrics"]["review_format_syntax"] == 1
    log = [json.loads(line) for line in next(tmp_path.rglob("review-requests.jsonl")).read_text().splitlines()]
    first, retry = [r for r in log if r["event"] == "sent"]
    assert (retry["reason"], retry["parent"]) == ("format", first["id"])
    assert [(r.get("format"), r.get("gaps")) for r in log if r["event"] == "done"] == [("syntax", {ids[2]: "syntax"}),
                                                                                         (None, None)]


def test_a_reply_that_stays_unproven_becomes_a_gap_without_extra_rounds(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("chapter.xhtml", [f"<p>她第{i}次回家。</p>" for i in range(2)])])
    sources, _ = resolve_paths([str(path)])
    fix = json.dumps({"id": "1/0:0", "old": "她", "new": "他", "issue": "gender", "reason": "男性"}, ensure_ascii=False)
    transport = QueuedTransport([
        _tool_reply(("review_job", {"issues": ["gender"]})), _text_reply(fix), _text_reply(fix),
    ])
    env = _env(tmp_path, transport)
    sid = env.send("只查性别", sources=sources)
    job = env.wait(sid)["job"]
    # Two replies without a closing line: the finding is kept once, neither paragraph is proven finished, and no
    # third request is made.
    assert len(transport.captured) == 3 and not transport.responses
    assert job["coverage"]["reviewed_total"] == 0 and job["status"] == "partial"
    assert [p["segment_id"] for p in env.proposals(sid)] == ["1/0:0"]
    log = [json.loads(line) for line in next(tmp_path.rglob("review-requests.jsonl")).read_text().splitlines()]
    assert [r["targets"] for r in log if r["event"] == "sent"] == [["1/0:0", "1/0:1"], ["1/0:0", "1/0:1"]]
    assert job["metrics"]["review_format_no_receipt"] == 2 and job["metrics"]["review_format_retries"] == 1


@pytest.mark.parametrize("reply, followups", [
    ('{"id": "1/0:1", "more_context": 5}', [("format", [0, 2, 3]), ("context", [1])]),
    ('{"done": 4}', [("format", [0, 1, 2, 3])]),
    ('{"id": "1/0:2", "old": "她"', [("format", [0, 1, 2, 3])]),
    ('{"done": true, "unfinished": ["1/0:1", "1/0:3"]}', [("format", [1, 3])]),
    ('{"id": "1/0:1", "old": "她"}\n{"done": true, "unfinished": []}', [("format", [1])]),
    ('{"id": "1/0:1", "more_context": 5}\n{"done": true, "unfinished": []}', [("context", [1])]),
])
def test_each_paragraph_gets_one_follow_up_for_what_its_reply_left_open(tmp_path, reply, followups):
    path = _make_epub(tmp_path / "书.epub", [("chapter.xhtml", [f"<p>她第{i}次回家。</p>" for i in range(4)])])
    sources, _ = resolve_paths([str(path)])
    ids = [f"1/0:{i}" for i in range(4)]
    transport = QueuedTransport([_tool_reply(("review_job", {"issues": ["gender"]})), _text_reply(reply),
                                 *[_text_reply("OK") for _ in followups]])
    env = _env(tmp_path, transport)
    job = env.wait(env.send("只查性别", sources=sources))["job"]
    assert not transport.responses and job["status"] == "completed" and job["coverage"]["reviewed_total"] == 4
    log = [json.loads(line) for line in next(tmp_path.rglob("review-requests.jsonl")).read_text().splitlines()]
    sent = [(r["reason"], r["targets"]) for r in log if r["event"] == "sent"][1:]
    assert sent == [(reason, [ids[i] for i in which]) for reason, which in followups]


def test_a_split_of_a_format_retry_does_not_grant_another_format_retry(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("chapter.xhtml", ["<p>第一段。</p>", "<p>第二段。</p>"])])
    sources, _ = resolve_paths([str(path)])
    transport = QueuedTransport([
        _tool_reply(("review_job", {"issues": ["gender"]})),
        _text_reply("没有回执"), _truncated_reply(), _text_reply("没有回执"), _text_reply("OK"), _text_reply("OK"),
    ])
    env = _env(tmp_path, transport)
    sid = env.send("只查性别", sources=sources)
    job = env.wait(sid)["job"]
    ids = ["1/0:0", "1/0:1"]
    assert [_review_ids(r) for r in transport.captured[1:]] == [ids, ids, ids[:1], ids[1:]]
    assert job["coverage"]["reviewed_total"] == 1 and job["metrics"]["review_format_retries"] == 1
    env.call("job_action", {"session_id": sid, "action": "retry_failed"})
    assert env.wait(sid)["job"]["status"] == "completed"
    assert [_review_ids(r) for r in transport.captured[5:]] == [ids[:1]]


def test_last_length_retry_preserves_context_and_cannot_restart_followups(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("chapter.xhtml", [f"<p>第{i}段。</p>" for i in range(8)])])
    sources, _ = resolve_paths([str(path)])
    transport = QueuedTransport([
        _tool_reply(("review_job", {"issues": ["gender"]})),
        _text_reply('{"id":"1/0:0","more_context":7}\n{"done":true,"unfinished":[]}'),
        _truncated_reply(), _text_reply("没有回执"), _text_reply("OK"),
    ])
    env = _env(tmp_path, transport)
    job = env.wait(env.send("只查性别", sources=sources))["job"]
    log = [json.loads(line) for line in next(tmp_path.rglob("review-requests.jsonl")).read_text().splitlines()]
    sent = [r for r in log if r["event"] == "sent"]
    assert [r["reason"] for r in sent[1:]] == ["context", "single_retry"]
    assert sent[2]["parent"] == sent[1]["id"]
    assert len(sent[2]["context"]) == 7 and sent[2]["context"] == sent[1]["context"]
    assert job["coverage"]["reviewed_total"] == 7 and job["status"] == "partial"


def _refusal_job(tmp_path, sources):
    class Transport:
        def __init__(self):
            self.calls = []

        async def execute(self, url, headers, payload, timeout):
            self.calls.append(payload)
            if any(sid in str(payload["messages"][-1]) for sid in ("1/0:0", "1/0:1")):
                return TransportResult(200, {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]})
            return _text_reply("OK")

    transport = Transport()
    env = _env(tmp_path, transport)
    sid = env.send_with("校对全书", sources=sources, mode="proofread")
    job = env.wait(sid)["job"]
    assert job["status"] == "partial"
    transport.calls.clear()

    def act(action, **extra):
        return env.call("job_action", {"session_id": sid, "job_id": job["id"], "action": action, **extra})

    return env, sid, act, transport.calls


def test_refusals_are_local_reversible_and_never_counted_as_model_coverage(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>第一段。</p>", "<p>第二段。</p>", "<p>第三段。</p>"])])
    sources, _ = resolve_paths([str(path)])
    env, sid, act, calls = _refusal_job(tmp_path, sources)
    original = path.read_bytes()
    [first, second] = act("refusals")["passages"]
    assert [first["dst"], second["dst"]] == ["第一段。", "第二段。"] and not first["src"]
    skipped = act("skip_refused", segment_id=first["segment_id"], expected_dst=first["dst"])["job"]
    assert path.read_bytes() == original and skipped["refusals"] == {"open": 1, "skipped": 1, "edited": 0}
    assert skipped["status"] == "partial" and not skipped["retryable"]
    act("retry_failed")
    assert not calls and not env.wait(sid)["running"]
    edit = {"segment_id": second["segment_id"], "expected_dst": second["dst"], "dst": "手动修正。"}
    with pytest.raises(BridgeError, match="备份"):
        act("edit_refused", **edit)
    env.call("set_backup", {"session_id": sid, "backup": True})
    with pytest.raises(BridgeError):
        act("edit_refused", **{**edit, "expected_dst": "过期。"})
    with pytest.raises(BridgeError):
        act("edit_refused", **{**edit, "segment_id": "1/0:2", "expected_dst": "第三段。"})
    edited = act("edit_refused", **edit)["job"]
    assert edited["status"] == "completed" and edited["counts"]["done"] == 1
    assert edited["coverage"]["reviewed_total"] == 1 and edited["refusals"] == {"open": 0, "skipped": 1, "edited": 1}
    assert [s.dst for s in load_book(path).segments] == ["第一段。", "手动修正。", "第三段。"]
    store = SessionStore(env.root / "cache" / "assistant")
    saved = store.read_job(store.load(sid))
    assert saved.open_refusals() == [] and saved.snapshot()["refusals"] == edited["refusals"]
    assert act("refusals")["passages"][1]["dst"] == "手动修正。"
    [change] = env.call("changes", {"session_id": sid})["changes"]
    assert change["items"][0]["before"] == "第二段。"
    with pytest.raises(BridgeError):
        act("edit_refused", **edit)
    env.call("undo", {"session_id": sid, "change_ids": [change["id"]]})
    reopened = act("refusals")
    assert reopened["job"]["status"] == "partial" and reopened["job"]["refusals"]["open"] == 1
    assert load_book(path).segments[1].dst == "第二段。"
    act("restore_refused", segment_id=first["segment_id"], expected_dst=first["dst"])
    assert env.wait(sid)["job"]["refusals"]["open"] == 2 and not calls


def test_refused_passages_show_paired_text_and_require_the_same_job(tmp_path):
    from tests.unit.bridge.test_bridge_handlers_assistant import TASK_SOURCE

    env, sid, act, calls = _refusal_job(tmp_path, [TASK_SOURCE])
    rows = act("refusals")["passages"]
    assert [(r["src"], r["dst"]) for r in rows] == [("민지가 들어왔다.", "敏智进来了。"), ("그녀가 웃었다.", "他笑了。")]
    with pytest.raises(BridgeError):
        act("skip_refused", job_id="older", segment_id=rows[0]["segment_id"], expected_dst=rows[0]["dst"])
    env.call("set_backup", {"session_id": sid, "backup": False})
    act("edit_refused", segment_id=rows[1]["segment_id"], expected_dst=rows[1]["dst"], dst="她笑了。")
    reread = act("refusals")["passages"][1]
    assert (reread["src"], reread["dst"]) == ("그녀가 웃었다.", "她笑了。")
    assert not calls


def test_refusals_protect_running_jobs_and_external_file_versions(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>第一段。</p>", "<p>第二段。</p>"])])
    sources, _ = resolve_paths([str(path)])
    env, sid, act, calls = _refusal_job(tmp_path, sources)
    store = SessionStore(env.root / "cache" / "assistant")
    session = store.load(sid)
    job = store.read_job(session)
    job.status = "running"
    store.write_job(session, job)
    first = act("refusals")["passages"][0]
    args = {"segment_id": first["segment_id"], "expected_dst": first["dst"]}
    with pytest.raises(BridgeError, match="暂停"):
        act("skip_refused", **args)
    job.status = "paused"
    store.write_job(session, job)
    act("skip_refused", **args)
    assert write_book_edits(path, {"0:1": ("第二段。", "外部修改。")}) == []
    with pytest.raises(BridgeError, match="版本"):
        act("restore_refused", **args)
    assert store.read_job(session).refusal_resolutions == {"1/0:0": "skipped"}
    assert load_book(path).segments[1].dst == "外部修改。" and not calls


def test_mixed_failure_retries_only_other_gaps_and_keeps_refusals_out_of_context(tmp_path, monkeypatch):
    monkeypatch.setattr("transoria.workflows.assistant.session.REVIEW_GROUP", 1)
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>第一段。</p>", "<p>第二段。</p>", "<p>第三段。</p>"])])
    sources, _ = resolve_paths([str(path)])
    blocked = TransportResult(200, {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]})
    bad = _text_reply('{"id":"unknown"}')
    transport = QueuedTransport(responses=[blocked, blocked, _text_reply("OK"), bad, bad])
    env = _env(tmp_path, transport)
    ModelProfileStore.from_cache_root(env.root / "cache").update("agent", {"concurrency_limit": 1})
    sid = env.send_with("校对全书", sources=sources, mode="proofread")
    job = env.wait(sid)["job"]
    assert job["retryable"] and job["refusals"]["open"] == 1
    transport.captured.clear()
    transport.responses[:] = [_text_reply("OK")]
    env.call("job_action", {"session_id": sid, "action": "retry_failed"})
    final = env.wait(sid)["job"]
    assert final["status"] == "partial" and final["coverage"]["reviewed_total"] == 2 and not final["retryable"]
    assert [_review_ids(r) for r in transport.captured] == [["1/0:2"]]
    assert "第一段" not in str(transport.captured)
    transport.captured.clear()
    for message in ["继续", "续查", "断点续查", "校对全书"]:
        env.send(message, session_id=sid)
        assert env.wait(sid)["job"]["id"] == job["id"] and not transport.captured


def test_explicit_refusal_retry_excludes_skipped_and_preserves_block_on_other_failure(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>第一段。</p>", "<p>第二段。</p>"])])
    sources, _ = resolve_paths([str(path)])
    blocked = TransportResult(200, {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]})
    transport = QueuedTransport(responses=[blocked] * 3)
    env = _env(tmp_path, transport)
    sid = env.send_with("校对全书", sources=sources, mode="proofread")
    args = {"session_id": sid, "job_id": env.wait(sid)["job"]["id"]}
    env.call("job_action", {**args, "action": "skip_refused", "segment_id": "1/0:0", "expected_dst": "第一段。"})
    transport.captured.clear()
    transport.responses[:] = [_text_reply('{"id":"unknown"}')] * 2
    env.call("job_action", {**args, "action": "retry_refused"})
    job = env.wait(sid)["job"]
    assert job["refusals"] == {"open": 1, "skipped": 1, "edited": 0} and not job["retryable"]
    assert transport.captured and all(_review_ids(r) == ["1/0:1"] for r in transport.captured)
    assert "第一段" not in str(transport.captured)
    transport.captured.clear()
    env.call("job_action", {**args, "action": "retry_failed"})
    env.wait(sid)
    assert not transport.captured


@pytest.mark.parametrize("heading, before, after, reads", [
    ("<h1><span>Prologue</span>\n</h1>", "Prologue\n", "序章\n", "序章"),
    ("<p>一<b>二</b>三</p>", "一\n二\n三", "甲乙丙", "甲乙丙"),
    ("<p>第一章</p>", "第一章", "第 \x0b一  章", "第 一 章"),
])
def test_own_edits_keep_the_job_when_the_book_rereads_them_with_other_spaces(tmp_path, heading, before, after, reads):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", [heading, "<p>第二段。</p>", "<p>第三段。</p>"])])
    sources, _ = resolve_paths([str(path)])
    env, sid, act, calls = _refusal_job(tmp_path, sources)
    store = SessionStore(env.root / "cache" / "assistant")
    first = act("refusals")["passages"][0]
    assert first["dst"] == before
    reviewed = store.read_job(store.load(sid)).snapshot()["coverage"]["reviewed_total"]
    env.call("set_backup", {"session_id": sid, "backup": False})
    act("edit_refused", segment_id=first["segment_id"], expected_dst=before, dst=after)
    assert load_book(path).segments[0].dst == reads

    passages = act("refusals")["passages"]
    assert [row["status"] for row in passages] == ["edited", "open"] and passages[0]["dst"] == reads
    assert store.read_job(store.load(sid)).snapshot()["coverage"]["reviewed_total"] == reviewed
    [change] = env.call("changes", {"session_id": sid})["changes"]
    assert change["items"][0]["after"] == reads

    undone = env.call("undo", {"session_id": sid, "change_ids": [change["id"]]})
    assert not undone.get("conflicts")
    assert "".join(load_book(path).segments[0].dst.split()) == "".join(before.split())
    assert act("refusals")["job"]["refusals"]["open"] == 2 and not calls


def test_a_change_saved_with_other_spaces_can_still_be_undone(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<h1><span>Prologue</span>\n</h1>", "<p>第二段。</p>"])])
    sources, _ = resolve_paths([str(path)])
    env, sid, act, _calls = _refusal_job(tmp_path, sources)
    first = act("refusals")["passages"][0]
    env.call("set_backup", {"session_id": sid, "backup": False})
    act("edit_refused", segment_id=first["segment_id"], expected_dst="Prologue\n", dst="序章\n")
    store = SessionStore(env.root / "cache" / "assistant")
    changes = store.read_changes(store.load(sid))
    changes[0]["items"][0]["after"] = "序章\n"  # as earlier versions saved it
    store.write_changes(store.load(sid), changes)
    env.call("undo", {"session_id": sid, "change_ids": [changes[0]["id"]]})
    assert load_book(path).segments[0].dst.strip() == "Prologue"


def test_continue_after_an_outside_edit_leads_to_the_version_check(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>第一段。</p>", "<p>第二段。</p>", "<p>第三段。</p>"])])
    sources, _ = resolve_paths([str(path)])
    env, sid, act, calls = _refusal_job(tmp_path, sources)
    env.send("继续", session_id=sid)
    assert env.wait(sid)["job"]["status"] == "partial"
    write_book_edits(path, {"0:2": ("第三段。", "外部修改。")})
    with pytest.raises(BridgeError, match="继续"):
        act("refusals")
    env.send("继续", session_id=sid)
    job = env.wait(sid)["job"]
    assert (job["status"], job["pause_reason"]) == ("paused", "target_changed") and not calls


def test_an_undone_suggestion_can_be_accepted_again_when_the_book_rereads_it_with_other_spaces(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<h1><span>Prologue</span>\n</h1>", "<p>第二段。</p>"])])
    sources, _ = resolve_paths([str(path)])
    env = _env(tmp_path, QueuedTransport(responses=[
        _tool_reply(("propose_edits", {"edits": [{"segment_id": "1/0:0", "old": "Prologue", "new": "序章",
                                                  "issue": "residue", "reason": "外文残留"}]})),
        _text_reply("好了。"),
    ]))
    sid = env.send_with("把标题译成中文", sources=sources, mode="chat")
    env.wait(sid)
    env.call("set_backup", {"session_id": sid, "backup": False})
    for _ in range(2):
        [proposal] = [item for item in env.proposals(sid) if item["status"] == "pending"]
        assert not env.call("resolve", {"session_id": sid, "action": "accept", "ids": [proposal["id"]]})["skipped"]
        assert load_book(path).segments[0].dst == "序章"
        change = [item for item in env.call("changes", {"session_id": sid})["changes"] if not item.get("undone")][-1]
        env.call("undo", {"session_id": sid, "change_ids": [change["id"]]})
        assert load_book(path).segments[0].dst == "Prologue"


@pytest.mark.parametrize("latest, expected", [
    ("一 二", ("pending", "一 二", None)),
    ("新", ("accepted", "一\n二", None)),
    ("别的", ("pending", "一\n二", "别的")),
])
def test_a_suggestion_follows_the_text_an_undo_left(latest, expected):
    from transoria.bridge.handlers.assistant_apply import follow_texts

    card = {"id": "p", "kind": "text", "source": "1", "segment_id": "1/0:0", "status": "pending",
            "original_dst": "一\n二", "suggested_dst": "新"}
    [item] = follow_texts([card], {("1", "0:0"): latest})
    assert (item["status"], item["original_dst"], item.get("conflict_dst")) == expected


def test_a_line_break_in_an_edit_adds_no_paragraph_to_a_txt_book(tmp_path):
    path = tmp_path / "书.txt"
    path.write_text("第一段。\n第二段。\n第三段。\n", encoding="utf-8")
    sources, _ = resolve_paths([str(path)])
    env, sid, act, _calls = _refusal_job(tmp_path, sources)
    env.call("set_backup", {"session_id": sid, "backup": False})
    act("edit_refused", segment_id="1/0:0", expected_dst="第一段。", dst="甲。\r乙。\n")
    assert path.read_text(encoding="utf-8") == "甲。 乙。\n第二段。\n第三段。\n"
    assert [row["dst"] for row in act("refusals")["passages"]] == ["甲。 乙。", "第二段。"]


@pytest.mark.parametrize("outside", ["", "target", "reference"])
def test_a_job_stuck_on_its_own_edit_recovers_only_with_proof_from_the_bilingual_copy(tmp_path, outside):
    heading = "<h1><span>Prologue</span>\n</h1>"
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", [heading, "<p>第二段。</p>", "<p>第三段。</p>"])])
    pair = _make_epub(tmp_path / "双语" / "书-ko.epub", [("ch.xhtml", [
        _bi("프롤로그", "Prologue"), _bi("둘째.", "第二段。"), _bi("셋째.", "第三段。")])])
    sources, _ = resolve_paths([str(path), str(pair)])
    target = next(row for row in sources if row["path"] == str(path))
    env, sid, act, calls = _refusal_job(tmp_path, [
        {**row, "role": "target", "pair_with": "2"} if row is target else {**row, "role": "bilingual_ref", "pair_with": "1"}
        for row in sorted(sources, key=lambda row: row is not target)
    ])
    first = act("refusals")["passages"][0]
    env.call("set_backup", {"session_id": sid, "backup": False})
    act("edit_refused", segment_id=first["segment_id"], expected_dst="Prologue\n", dst="序章\n")
    store = SessionStore(env.root / "cache" / "assistant")
    session = store.load(sid)
    job = store.read_job(session)
    book = first["segment_id"].split("/")[0]
    [revision] = json.loads((session.directory / "text-revisions.json").read_text(encoding="utf-8"))[book]
    # As an earlier version left it: the edit is in the book, with no record of the two editions.
    (session.directory / "text-revisions.json").unlink()
    job.pinned_hashes[book] = revision["before"]
    store.write_job(session, job)
    changes = store.read_changes(session)
    changes[0]["items"][0]["after"] = "序章\n"
    store.write_changes(session, changes)
    if outside:
        write_book_edits(path if outside == "target" else pair,
                         {"0:2" if outside == "target" else "0:5": ("第三段。", "外部修改。")})
        with pytest.raises(BridgeError, match="版本"):
            act("refusals")
    else:
        assert [row["status"] for row in act("refusals")["passages"]] == ["edited", "open"]
    assert not calls


def test_undoing_an_edit_never_drops_a_later_one_that_only_joins_lines(tmp_path):
    path = _make_epub(tmp_path / "书.epub", [("ch.xhtml", ["<p>一<br/>二</p>", "<p>第二段。</p>"])])
    sources, _ = resolve_paths([str(path)])
    env, sid, act, _calls = _refusal_job(tmp_path, sources)
    env.call("set_backup", {"session_id": sid, "backup": False})
    act("edit_refused", segment_id="1/0:0", expected_dst="一\n二", dst="一\n三")
    store = SessionStore(env.root / "cache" / "assistant")
    session = store.load(sid)
    assert write_book_edits(path, {"0:0": ("一\n三", "一三")}) == []
    [first] = store.read_changes(session)
    later = {**first, "id": "later", "items": [{"proposal": "later", "local_id": "0:0", "before": "一\n三", "after": "一三"}]}
    store.write_changes(session, [first, later])
    outcome = env.call("undo", {"session_id": sid, "change_ids": [first["id"]]})
    assert outcome["skipped"] and load_book(path).segments[0].dst == "一三"
