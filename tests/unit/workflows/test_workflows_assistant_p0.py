"""P0 acceptance and unit tests: multi-source works, bilingual alignment, persistent jobs, auto-relay, recovery, uncertainties."""

from __future__ import annotations

import shutil
import time
import zipfile
from pathlib import Path

from openpyxl import Workbook

from tests.unit.bridge.test_bridge_handlers_assistant import (
    _env,
    _text_reply,
    _tool_reply,
)
from tests.helpers.transport import QueuedTransport, TransportResult
from transoria.bridge.handlers.assistant import build_assistant_handlers, resolve_paths
from transoria.bridge.handlers.assistant_apply import TaskAccess, load_workspace
from transoria.bridge.handlers.assistant_store import SessionStore
from transoria.llm.client import LlmRequestError
from transoria.workflows.assistant.align import align_books, suggest_workspace_roles
from transoria.workflows.assistant.books import BookText, load_book
from transoria.workflows.assistant.job import build_job, should_create_job


def _make_epub(path: Path, chapters: list[tuple[str, list[str]]], *, title: str = "测试作品") -> Path:
    """Creates a minimal valid EPUB 3 archive with given chapters ``[(filename, paragraphs_html)]``."""

    path.parent.mkdir(parents=True, exist_ok=True)
    manifest_items = []
    spine_items = []
    nav_items = []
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
            nav_items.append(f'<li><a href="Text/{fname}">Chapter {idx}</a></li>')
            body = "\n".join(blocks)
            zf.writestr(
                f"OEBPS/Text/{fname}",
                f'<?xml version="1.0" encoding="UTF-8"?>'
                f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Ch {idx}</title></head>'
                f"<body>{body}</body></html>",
            )
        zf.writestr(
            "OEBPS/nav.xhtml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            f'<body><nav epub:type="toc"><ol>{"".join(nav_items)}</ol></nav></body></html>',
        )
        manifest_items.append('<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>')
        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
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


def _bilingual_block(src: str, dst: str) -> str:
    return f'<p style="opacity:0.50;">{src}</p><p>{dst}</p>'


def test_workspace_acceptance_multi_folder_bilingual_alignment_and_dedup(tmp_path: Path) -> None:
    """Two folders + bilingual EPUB with extra title page + Chinese target EPUB + glossary + duplicate copy."""

    dir_a = tmp_path / "folder_a"
    dir_b = tmp_path / "folder_b"
    bilingual_epub = _make_epub(
        dir_a / "星尘物语_双语.epub",
        [
            ("front.xhtml", ["<p>扉页：特别版</p>", "<p>版权所有</p>"]),
            (
                "ch1.xhtml",
                [
                    _bilingual_block("이치웅이 문을 열었다.", "李智雄打开了门。"),
                    _bilingual_block("그녀가 웃었다.", "他笑了起来。"),
                ],
            ),
            (
                "ch2.xhtml",
                [
                    _bilingual_block("민지가 선배라고 불렀다.", "敏智叫了他一声哥哥。"),
                    _bilingual_block("완전히 다른 문장.", "完全不匹配的句子。"),
                ],
            ),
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
    # Exact duplicate copy dragged in from another directory should be skipped.
    dup_copy = tmp_path / "dup" / "星尘物语_中文_copy.epub"
    dup_copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(target_epub, dup_copy)

    records, errors = resolve_paths([str(dir_a), str(dir_b), str(dup_copy)])
    assert errors == []
    assert len(records) == 3  # bilingual, target, glossary; duplicate skipped by content_hash
    by_label = {r["label"]: r for r in records}
    assert by_label["星尘物语_中文.epub"]["role"] == "target"
    assert by_label["星尘物语_双语.epub"]["role"] == "bilingual_ref"
    assert by_label["星尘物语_术语表.xlsx"]["role"] == "glossary"
    assert by_label["星尘物语_中文.epub"]["work"] == by_label["星尘物语_双语.epub"]["work"]

    # Wire into assistant env and verify alignment survives the extra frontmatter chapter.
    transport = QueuedTransport(
        responses=[
            # First try editing the read-only bilingual ref -> must be rejected, then edit target -> succeeds.
            _tool_reply(
                (
                    "propose_edits",
                    {
                        "edits": [
                            {
                                "segment_id": "1/1:0",
                                "old": "李智雄",
                                "new": "李治雄",
                                "issue": "name",
                                "reason": "术语表为李治雄",
                            }
                        ]
                    },
                )
            ),
            _tool_reply(
                (
                    "propose_edits",
                    {
                        "edits": [
                            {
                                "segment_id": "2/0:0",
                                "old": "李智雄",
                                "new": "李治雄",
                                "issue": "name",
                                "reason": "术语表为李治雄",
                            }
                        ]
                    },
                )
            ),
            _text_reply("已提交对中文版的修改。"),
        ]
    )
    env = _env(tmp_path, transport)
    session_id = env.send("帮我查一下李智雄", sources=records)
    state = env.call("poll", {"session_id": session_id})
    sources = state["sources"]
    target_src = next(s for s in sources if s["label"] == "星尘物语_中文.epub")
    ref_src = next(s for s in sources if s["label"] == "星尘物语_双语.epub")
    assert target_src["role"] == "target"
    assert ref_src["role"] == "bilingual_ref"
    assert target_src["pair_with"] == ref_src["id"]

    # Check aligned workspace directly via align_books + load_book.
    target_segs = load_book(target_epub).segments
    unmatched_lid = next(s.local_id for s in target_segs if "新增后记" in s.dst)
    aligned = align_books(target_segs, load_book(bilingual_epub).segments)
    assert aligned.mapping["0:0"].reliable is True
    assert aligned.mapping["0:0"].src == "이치웅이 문을 열었다."
    assert aligned.mapping["0:0"].ref_local_id.startswith("1:")
    assert aligned.mapping[unmatched_lid].reliable is False

    # Verify proposal carries both target_segment_id and ref_segment_id, and accepting edits ONLY target_epub.
    props = env.call("proposals", {"session_id": session_id})["proposals"]
    assert len(props) == 1
    assert props[0]["source"] == target_src["id"]
    assert props[0]["target_segment_id"] == f"{target_src['id']}/0:0"
    assert props[0]["ref_segment_id"].startswith(f"{ref_src['id']}/1:")
    env.call("resolve", {"session_id": session_id, "action": "accept", "ids": [props[0]["id"]]})
    assert "李治雄打开了门。" in [s.dst for s in load_book(target_epub).segments]
    assert "李智雄打开了门。" in [s.dst for s in load_book(bilingual_epub).segments]

    # Relocate target file and verify identity check.
    moved = tmp_path / "moved" / "星尘物语_中文.epub"
    moved.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(target_epub), str(moved))
    reloc = env.call("relocate_source", {"session_id": session_id, "source_id": target_src["id"], "path": str(moved)})
    assert reloc["source"]["path"] == str(moved)
    assert reloc["hash_changed"] is True  # changed because we accepted an edit into it!


def test_align_books_handles_split_and_merged_paragraphs() -> None:
    target = [
        BookText("0:0", "", "第一段保持完全一致用于定位锚点。"),
        BookText("0:1", "", "合并后的前半句加上后半句的内容。"),
        BookText("0:2", "", "末尾段保持完全一致用于定位锚点。"),
    ]
    ref = [
        BookText("1:0", "서문", "额外扉页"),
        BookText("2:0", "원문1", "第一段保持完全一致用于定位锚点。"),
        BookText("2:1", "원문2a", "合并后的前半句"),
        BookText("2:2", "원문2b", "加上后半句的内容。"),
        BookText("2:3", "원문3", "末尾段保持完全一致用于定位锚点。"),
    ]
    aligned = align_books(target, ref)
    assert aligned.matched == 3
    assert aligned.mapping["0:1"].reliable is True
    assert "원문2a" in aligned.mapping["0:1"].src
    assert "원문2b" in aligned.mapping["0:1"].src


def test_ambiguous_targets_require_confirmation_before_job_starts(tmp_path: Path) -> None:
    v1 = _make_epub(tmp_path / "a" / "办公室恋情_v1.epub", [("ch1.xhtml", ["<p>第一版正文。</p>"])], title="办公室恋情")
    v2 = _make_epub(tmp_path / "b" / "办公室恋情_v2.epub", [("ch1.xhtml", ["<p>第二版正文不同。</p>"])], title="办公室恋情")
    records, errors = resolve_paths([str(v1), str(v2)])
    assert errors == []
    assert len(records) == 2

    transport = QueuedTransport(responses=[_text_reply("第 1 章已查完。"), _text_reply("目录已查完。")])
    env = _env(tmp_path, transport)
    session_id = env.send("校对整本书", sources=records)
    state = env.call("poll", {"session_id": session_id})
    assert state["job"]["status"] == "pending_confirm"
    assert state["job"]["pause_reason"] == "ambiguous_targets"
    assert len(state["ambiguous_works"]) == 1
    assert len(transport.captured) == 0  # did NOT start burning tokens before confirmation

    chosen_id = state["sources"][0]["id"]
    env.call("job_action", {"session_id": session_id, "action": "confirm_targets", "target_ids": [chosen_id], "backoff_base": 0.0})
    state = env.wait(session_id)
    assert state["job"]["status"] == "completed"
    assert all(unit["book_id"] == chosen_id for unit in state["job"]["units"])


def test_unattended_job_auto_relays_retries_rate_limit_records_uncertainty_and_recovers_after_restart(tmp_path: Path) -> None:
    """Whole-book job across 3 chapters with max_steps_per_round=1 (forces >=3 relays), 429 retry, uncertainty, and restart recovery."""

    book_path = _make_epub(
        tmp_path / "novel.epub",
        [
            ("ch1.xhtml", ["<p>第一章：李智雄走进会议室。</p>"]),
            ("ch2.xhtml", ["<p>第二章：崔有京递过文件。</p>"]),
            ("ch3.xhtml", ["<p>第三章：承浩点了点头。</p>"]),
        ],
        title="测试长篇",
    )
    records, _ = resolve_paths([str(book_path)])

    transport = QueuedTransport(
        responses=[
            # Chapter 1: step 1 hits max_steps_per_round=1 -> auto-relays to round 2 -> hits 429 -> retries -> completes ch1!
            _tool_reply(("read", {"segment_id": "1/0:0"})),
            TransportResult(429, {"error": {"message": "rate_limit exceeded"}}),
            _tool_reply(
                (
                    "propose_edits",
                    {
                        "edits": [
                            {
                                "segment_id": "1/0:0",
                                "old": "李智雄",
                                "new": "李治雄",
                                "issue": "name",
                                "reason": "人名统一",
                            }
                        ]
                    },
                )
            ),
            _text_reply("第 1 章完成。"),
            # Chapter 2: records an uncertainty without blocking remaining chapters!
            _tool_reply(
                (
                    "record_uncertainty",
                    {
                        "segment_id": "1/1:1",
                        "question": "崔有京是否应改为文彩赫？",
                        "reason": "缺少原文对照",
                        "missing_evidence": "未提供原文",
                        "candidates": ["文彩赫", "保持崔有京"],
                    },
                )
            ),
            _text_reply("第 2 章已记录存疑并完成。"),
            # Chapter 3 + nav: finishes cleanly!
            _text_reply("第 3 章完成。"),
            _text_reply("目录完成。"),
        ]
    )
    env = _env(tmp_path, transport)
    from transoria.workflows.assistant.workspace import BookInfo, Workspace

    dummy_ws = Workspace.build([(BookInfo("1", "novel.epub", "epub", None, None), [{"segment_id": "0:0", "src": "", "dst": "hi"}])])
    assert should_create_job("这个名字出现过几次？", dummy_ws) is False
    assert should_create_job("校对整本书，重点查人名和称呼", dummy_ws) is True

    # Launch unattended job with max_steps_per_round=1 to force multiple auto-relay rounds.
    started = env.call(
        "send",
        {
            "message": "校对整本书，重点查人名和称呼",
            "sources": records,
            "max_steps_per_round": 1,
            "backoff_base": 0.0,
        },
    )
    session_id = started["session_id"]
    state = env.wait(session_id)

    assert state["job"]["status"] == "completed"
    assert state["job"]["rounds"] >= 4  # crossed multiple auto-relay rounds with zero manual clicks!
    assert state["job"]["counts"]["done"] == state["job"]["counts"]["total"]
    assert state["job"]["counts"]["failed"] == 0
    assert not any(e["kind"] == "step_limit" for e in state["events"])
    assert any(e["kind"] == "job_summary" for e in state["events"])

    # Verify uncertainty was persisted and can be resolved into a book-level term decision.
    unc = env.call("uncertainties", {"session_id": session_id})
    assert len(unc["uncertainties"]) == 1
    uid = unc["uncertainties"][0]["id"]
    resolved = env.call(
        "resolve_uncertainty",
        {"session_id": session_id, "id": uid, "action": "decide_term", "term_src": "최유경", "term_dst": "崔有京", "note": "保留原名"},
    )
    assert resolved["uncertainties"][0]["status"] == "term_decided"
    assert len(resolved["term_decisions"]) == 1

    # Simulate an app crash/restart mid-job by marking unit 3 running on disk and opening a fresh SessionStore/env.
    cache_root = env.root / "cache"
    store = SessionStore(cache_root / "assistant")
    sess = store.load(session_id)
    job = store.read_job(sess)
    assert job is not None
    job.status = "running"
    job.units[2].status = "running"
    store.write_job(sess, job)

    # Fresh SessionStore + fresh handlers (simulating restarted desktop app) automatically recover running -> paused checkpoint.
    from transoria.bridge.task_registry import TaskRegistry
    from transoria.bridge.task_service import TaskService
    from transoria.llm.client import LlmClient
    from transoria.model_profiles import ModelProfileStore
    from transoria.runtime.cache import TaskCache

    transport2 = QueuedTransport(responses=[_text_reply("恢复后第 3 章完成。")])
    restarted_service = TaskService(
        cache=TaskCache(root=cache_root / "tasks"),
        registry=TaskRegistry(),
        settings_store=env.settings,
        profile_store=ModelProfileStore.from_cache_root(cache_root),
        prompts_cache_root=cache_root,
        llm_client_factory=lambda: LlmClient(transport=transport2),
    )
    fresh_handlers = build_assistant_handlers(
        restarted_service,
        load_snapshot=lambda p: {"items": []},
        update_segment=lambda p: {},
        regenerate_outputs=lambda p: {},
    )
    recovered = fresh_handlers["assistant.poll"]({"session_id": session_id})
    assert recovered["job"]["status"] == "paused"
    assert recovered["job"]["pause_reason"] == "interrupted"
    assert recovered["job"]["units"][0]["status"] == "done"
    assert recovered["job"]["units"][1]["status"] in {"done", "uncertain"}
    assert recovered["job"]["units"][2]["status"] == "pending"

    # Resume runs ONLY the remaining pending unit (unit 3), never re-running units 1-2 or duplicating proposals!
    fresh_handlers["assistant.job_action"]({"session_id": session_id, "action": "resume", "backoff_base": 0.0})
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        recovered = fresh_handlers["assistant.poll"]({"session_id": session_id})
        if not recovered["running"]:
            break
        time.sleep(0.02)
    assert recovered["job"]["status"] == "completed"
    assert len(transport2.captured) == 1  # only chapter 3 ran!
    props = fresh_handlers["assistant.proposals"]({"session_id": session_id})["proposals"]
    assert len(props) == 1  # no duplicate proposals!
