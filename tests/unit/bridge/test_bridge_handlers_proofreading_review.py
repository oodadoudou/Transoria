from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_proofreading import _seed_translation_task
from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers.proofreading import register
from transoria.bridge.router import BridgeRouter
from transoria.bridge.task_registry import TaskRegistry
from transoria.bridge.task_service import TaskService
from transoria.llm.client import LlmClient, TransportResult
from transoria.llm.config import ModelConfig, ProviderFormat, ThinkingLevel
from transoria.model_profiles import ModelProfileStore
from transoria.runtime.cache import TaskCache
from transoria.settings import SettingsStore


def _reply(lines: list[dict[str, str]]) -> TransportResult:
    content = "\n".join(json.dumps(line, ensure_ascii=False) for line in lines)
    return TransportResult(
        200,
        {
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30},
        },
    )


def _make_env(tmp_path: Path, file_segments: list[tuple[str, str, str]]):
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    transport = QueuedTransport()
    profile_store = ModelProfileStore.from_cache_root(cache_root)
    profile = ModelConfig(
        id="reviewer",
        display_name="Reviewer",
        provider_format=ProviderFormat.OPENAI,
        base_url="https://example/api/v1/",
        model_id="m",
        api_keys=("key",),
        thinking_level=ThinkingLevel.OFF,
        rpm_limit=0,
    )
    profile_store.create(profile)
    profile_store.set_api_keys(profile.id, ("key",))
    settings_store = SettingsStore(path=cache_root / "settings.json")
    settings_store.save_partial("app", {"active_translation_review_model_id": profile.id})
    service = TaskService(
        cache=TaskCache(root=cache_root / "tasks"),
        registry=TaskRegistry(),
        settings_store=settings_store,
        profile_store=profile_store,
        prompts_cache_root=cache_root,
        llm_client_factory=lambda: LlmClient(transport=transport),
    )
    router = BridgeRouter()
    register(router, service=service)
    _seed_translation_task(
        service,
        task_id="translation-review",
        input_dir=tmp_path / "in",
        output_dir=tmp_path / "out",
        file_segments=file_segments,
        metadata_overrides={"glossary": [{"src": "민지", "dst": "敏智", "info": "female"}]},
    )
    return router, transport


@pytest.fixture
def review_env(tmp_path: Path):
    return _make_env(
        tmp_path,
        [
            ("0:0", "민지가 들어왔다.", "敏智进来了。"),
            ("0:1", "그녀가 웃었다.", "他笑了。"),
            ("0:2", "나는 떠났다.", "我离开了。"),
        ],
    )


def _dst(router: BridgeRouter, segment_id: str) -> str:
    items = router.call("proofreading.load_snapshot", {"task_id": "translation-review"})["items"]
    return next(item["dst"] for item in items if item["segment_id"] == segment_id)


def test_review_proposes_gated_suggestions_without_touching_translations(review_env) -> None:
    router, transport = review_env
    transport.responses.append(
        _reply(
            [
                {"id": "0:1", "dst": "她笑了。", "issue": "gender", "reason": "敏智是女性"},
                {"id": "0:2", "dst": "나는 走了。", "issue": "residue", "reason": ""},
            ]
        )
    )

    result = router.call(
        "proofreading.review_segments", {"task_id": "translation-review", "segment_ids": ["0:1", "0:2"]}
    )

    assert [s["segment_id"] for s in result["suggestions"]] == ["0:1"]
    assert [(r["segment_id"], r["suggested_dst"], r["failed"]) for r in result["rejected"]] == [
        ("0:2", "나는 走了。", ["source_residue"])
    ]
    assert result["usage"] == {"input_tokens": 120, "output_tokens": 30}
    user_prompt = transport.captured[0]["payload"]["messages"][-1]["content"]
    assert "민지 -> 敏智 (female)" in user_prompt
    assert '"id": "0:0"' in user_prompt
    assert _dst(router, "0:1") == "他笑了。"


def test_accept_undo_and_reject_suggestions(review_env) -> None:
    router, transport = review_env
    transport.responses.append(
        _reply(
            [
                {"id": "0:1", "dst": "她笑了。", "issue": "gender", "reason": "敏智是女性"},
                {"id": "0:2", "dst": "我走了。", "issue": "mistranslation", "reason": "x"},
            ]
        )
    )
    router.call(
        "proofreading.review_segments", {"task_id": "translation-review", "segment_ids": ["0:1", "0:2"]}
    )

    accepted = router.call(
        "proofreading.resolve_review_suggestions",
        {"task_id": "translation-review", "action": "accept", "segment_ids": ["0:1"]},
    )
    assert _dst(router, "0:1") == "她笑了。"
    assert {s["segment_id"]: s["status"] for s in accepted["suggestions"]} == {"0:1": "accepted", "0:2": "pending"}

    router.call(
        "proofreading.resolve_review_suggestions",
        {"task_id": "translation-review", "action": "undo", "segment_ids": ["0:1"]},
    )
    assert _dst(router, "0:1") == "他笑了。"

    router.call(
        "proofreading.update_segment", {"task_id": "translation-review", "segment_id": "0:2", "dst": "我先走了。"}
    )
    stale = router.call(
        "proofreading.resolve_review_suggestions",
        {"task_id": "translation-review", "action": "accept", "segment_ids": ["0:2"]},
    )
    assert stale["skipped"] == ["0:2"]
    assert _dst(router, "0:2") == "我先走了。"

    remaining = router.call(
        "proofreading.resolve_review_suggestions",
        {"task_id": "translation-review", "action": "reject", "segment_ids": ["0:1", "0:2"]},
    )
    assert remaining["suggestions"] == []
    assert router.call("proofreading.review_suggestions", {"task_id": "translation-review"})["suggestions"] == []


def test_accept_applies_an_edited_suggestion_and_undo_restores(review_env) -> None:
    router, transport = review_env
    transport.responses.append(_reply([{"id": "0:1", "dst": "她笑了。", "issue": "gender", "reason": "x"}]))
    router.call("proofreading.review_segments", {"task_id": "translation-review", "segment_ids": ["0:1"]})

    accepted = router.call(
        "proofreading.resolve_review_suggestions",
        {"task_id": "translation-review", "action": "accept", "segment_ids": ["0:1"], "dst": "她轻轻笑了。"},
    )
    assert _dst(router, "0:1") == "她轻轻笑了。"
    assert accepted["suggestions"][0]["suggested_dst"] == "她轻轻笑了。"

    router.call(
        "proofreading.resolve_review_suggestions",
        {"task_id": "translation-review", "action": "undo", "segment_ids": ["0:1"]},
    )
    assert _dst(router, "0:1") == "他笑了。"

    with pytest.raises(BridgeError):
        router.call(
            "proofreading.resolve_review_suggestions",
            {"task_id": "translation-review", "action": "reject", "segment_ids": ["0:1"], "dst": "x"},
        )


def test_review_without_a_model_reports_it(review_env, tmp_path: Path) -> None:
    router, _ = review_env
    settings = SettingsStore(path=tmp_path / "cache" / "settings.json")
    settings.save_partial("app", {"active_translation_review_model_id": None})

    with pytest.raises(BridgeError) as caught:
        router.call("proofreading.review_segments", {"task_id": "translation-review", "segment_ids": ["0:1"]})
    assert caught.value.payload.message_key == "model.not_selected"



def test_review_context_reads_eight_before_and_three_after(tmp_path: Path) -> None:
    router, transport = _make_env(
        tmp_path, [(f"0:{index}", f"문장 {index}.", f"句子{index}。") for index in range(16)]
    )
    transport.responses.append(_reply([]))

    router.call("proofreading.review_segments", {"task_id": "translation-review", "segment_ids": ["0:10"]})

    user_prompt = transport.captured[0]["payload"]["messages"][-1]["content"]
    context_ids = [index for index in range(16) if f'"id": "0:{index}"' in user_prompt and index != 10]
    assert context_ids == [2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13]
