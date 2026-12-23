from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Mapping

import pytest

from transoria.domain import Language, SubtaskStatus, TaskKind, TaskStatus
from transoria.formats.epub_parser import EPUB_LINES_KEY, parse_epub_file
from transoria.llm import LlmClient, ModelConfig, ProviderFormat, ThinkingLevel
from transoria.llm.client import TransportResult
from transoria.prompts import PromptKind, default_preset
from transoria.runtime import Subtask, SubtaskResult, TaskCache, TaskRecord
from transoria.workflows.translation import (
    BILINGUAL_OUTPUT_FOLDER_EN,
    Glossary,
    GlossaryEntry,
    STATISTICS_FILENAME_JSON,
    TranslationConfig,
    TranslationOrchestrator,
)
from transoria.workflows.translation.orchestrator import (
    _default_runner_factory,
    _recovery_owners,
    _should_split_failed_subtask,
    _split_failed_payload,
)
from transoria.workflows.translation.config import TranslationRouteConfig
from tests.unit.formats.test_formats_epub_parser import _write_minimal_epub


_PREFIX = "翻译:"


@dataclass
class EchoTranslateTransport:
    """Fake transport that "translates" each JSONL line by prefixing it.

    The orchestrator's chunking, runner, and decoding are exercised end-to-end;
    only the network call is replaced.
    """

    requests: list[dict[str, object]] = field(default_factory=list)
    forced_failure_chunks: tuple[int, ...] = ()

    async def execute(
        self,
        url: str,
        headers: Mapping[str, str],
        payload: Mapping[str, object],
        timeout: float,
    ) -> TransportResult:
        self.requests.append(dict(payload))
        chunk_index = len(self.requests) - 1
        if chunk_index in self.forced_failure_chunks:
            return TransportResult(500, {"error": "boom"})

        user_message = payload["messages"][-1]["content"]
        translate_section = user_message.rsplit("[Translate]\n", 1)[-1]

        lines: list[str] = []
        for line in translate_section.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            # Tolerate non-JSON lines (e.g. trailing contract reminders
            # appended after the JSONL body) so the transport stays
            # usable as the runner's prompt structure evolves.
            if not stripped.startswith("{"):
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            for key, value in parsed.items():
                lines.append(
                    json.dumps({key: f"{_PREFIX}{value}"}, ensure_ascii=False)
                )
        body = {
            "choices": [
                {"message": {"role": "assistant", "content": "\n".join(lines)}}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20},
        }
        return TransportResult(200, body)


def _model() -> ModelConfig:
    return ModelConfig(
        id="m",
        display_name="m",
        provider_format=ProviderFormat.OPENAI,
        base_url="https://example/api/v1/",
        model_id="model-x",
        api_keys=("key",),
        thinking_level=ThinkingLevel.OFF,
        concurrency_limit=2,
        rpm_limit=0,
    )


_FROZEN_TIMES = iter([f"2026-04-27T00:00:{n:02d}+00:00" for n in range(60)])


def _frozen_clock() -> str:
    return next(_FROZEN_TIMES, "2026-04-27T00:00:59+00:00")


def _build_config(
    *,
    input_dir: Path,
    output_dir: Path,
    bilingual: bool = False,
    glossary: Glossary | None = None,
    chunk_size: int = 4,
    enable_confidence_check: bool = False,
    low_confidence_max_retries: int = 0,
    request_retry_attempts: int = 0,
) -> TranslationConfig:
    return TranslationConfig(
        input_dir=input_dir,
        output_dir=output_dir,
        source_language=Language.KOREAN,
        target_language=Language.CHINESE_SIMPLIFIED,
        model=_model(),
        prompt_preset=default_preset(PromptKind.TRANSLATION),
        glossary=glossary or Glossary.empty(),
        bilingual_enabled=bilingual,
        chunk_size=chunk_size,
        context_line_count=2,
        enable_confidence_check=enable_confidence_check,
        low_confidence_max_retries=low_confidence_max_retries,
        request_retry_attempts=request_retry_attempts,
    )


def _new_orchestrator(transport: EchoTranslateTransport, cache_root: Path) -> TranslationOrchestrator:
    counter = iter(range(1000))

    def id_factory() -> str:
        return f"task-{next(counter):04d}"

    return TranslationOrchestrator(
        cache=TaskCache(root=cache_root),
        client=LlmClient(transport=transport),
        clock=lambda: f"2026-04-27T00:00:{next(_TIMES, 59):02d}+00:00",
        id_factory=id_factory,
    )


_TIMES = iter(range(60))


def test_default_translation_runner_uses_config_request_retry_attempts(tmp_path: Path) -> None:
    config = _build_config(
        input_dir=tmp_path / "in",
        output_dir=tmp_path / "out",
        request_retry_attempts=4,
    )

    runner = _default_runner_factory(None, config)  # type: ignore[arg-type]

    assert runner.transport_retry_attempts == 4  # type: ignore[attr-defined]


def test_orchestrator_translates_txt_file_end_to_end(tmp_path: Path) -> None:
    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    cache_root = tmp_path / "cache"
    input_dir.mkdir()

    source = input_dir / "Sample Novel.txt"
    source.write_text("첫 줄\n둘째 줄\n\n셋째 줄\n", encoding="utf-8")

    transport = EchoTranslateTransport()
    orchestrator = _new_orchestrator(transport, cache_root)

    result = asyncio.run(
        orchestrator.run(_build_config(input_dir=input_dir, output_dir=output_dir))
    )

    assert result.final_status is TaskStatus.COMPLETED
    assert len(result.translated_outputs) == 1
    translated_path = result.translated_outputs[0]
    assert translated_path.name == "Sample Novel-zh.txt"
    body = translated_path.read_text(encoding="utf-8")
    # The blank line is preserved; the three non-empty lines are translated.
    assert body.count(_PREFIX) == 3
    assert "翻译:첫 줄" in body
    assert "\n\n" in body
    # Statistics file lives in the central cache (not output) so it survives
    # clean COMPLETED runs and feeds the proofreading flow.
    stats_path = result.statistics_path
    assert stats_path.name == STATISTICS_FILENAME_JSON
    assert not (output_dir / STATISTICS_FILENAME_JSON).exists()
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    assert stats["completed_segments"] == 3
    assert stats["total_segments"] == 3
    assert stats["failed_subtasks"] == 0
    assert stats["input_tokens"] >= 10
    assert stats["output_tokens"] >= 20
    recorded = orchestrator.cache.load_record(result.task_id).metadata["source_files"]
    assert recorded == [
        {
            "path": "Sample Novel.txt",
            "size": source.stat().st_size,
            "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        }
    ]


def test_advanced_routes_translate_chunks_with_both_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from transoria.workflows.translation import routing

    limits: dict[str, list[int]] = {}

    class Limiter:
        def __init__(self, profile_id: str) -> None:
            self.profile_id = profile_id

        def try_reserve(self, limit: int) -> object:
            limits.setdefault(self.profile_id, []).append(limit)
            return object()

        def claim(self, _ticket: object) -> bool:
            return True

        def release(self, _ticket: object) -> None:
            pass

        async def acquire(self, limit: int) -> None:
            limits.setdefault(self.profile_id, []).append(limit)

    monkeypatch.setattr(routing, "shared_rpm_limiter", lambda profile_id: Limiter(profile_id))
    input_dir = tmp_path / "in"
    input_dir.mkdir()
    (input_dir / "book.txt").write_text("첫 줄\n둘째 줄\n셋째 줄\n", encoding="utf-8")
    transport = EchoTranslateTransport()
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")
    first = replace(_model(), id="route-a", model_id="model-a", concurrency_limit=1, rpm_limit=7)
    second = replace(_model(), id="route-b", model_id="model-b", concurrency_limit=1, rpm_limit=11)
    config = replace(
        _build_config(input_dir=input_dir, output_dir=tmp_path / "out", chunk_size=1),
        model=first,
        routes=(
            TranslationRouteConfig(first, default_preset(PromptKind.TRANSLATION)),
            TranslationRouteConfig(second, default_preset(PromptKind.TRANSLATION)),
        ),
        group_concurrency=2,
        workflow_preset_id="group-1",
    )
    result = asyncio.run(orchestrator.run(config))
    models_used = {str(item["model"]) for item in transport.requests}
    subtasks = orchestrator.cache.load_subtasks(result.task_id)

    assert result.final_status is TaskStatus.COMPLETED
    assert models_used == {"model-a", "model-b"}
    assert {profile: set(values) for profile, values in limits.items()} == {
        "route-a": {7}, "route-b": {11}
    }
    assert {item.route_profile_id for item in subtasks} == {"route-a", "route-b"}
    saved_routes = orchestrator.cache.load_record(result.task_id).metadata["advanced_routing"]
    assert saved_routes["preset_id"] == "group-1"
    assert saved_routes["routes"][0]["model"]["api_keys"] == []


def test_advanced_group_concurrency_is_not_limited_by_profile_concurrency(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "in"
    input_dir.mkdir()
    (input_dir / "book.txt").write_text("첫 줄\n둘째 줄\n셋째 줄\n", encoding="utf-8")

    @dataclass
    class ActiveTransport(EchoTranslateTransport):
        active: int = 0
        peak: int = 0

        async def execute(self, url, headers, payload, timeout):
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                await asyncio.sleep(0.02)
                return await super().execute(url, headers, payload, timeout)
            finally:
                self.active -= 1

    transport = ActiveTransport()
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")
    model = replace(_model(), id="route-a", concurrency_limit=1)
    config = replace(
        _build_config(input_dir=input_dir, output_dir=tmp_path / "out", chunk_size=1),
        model=model,
        routes=(TranslationRouteConfig(model, default_preset(PromptKind.TRANSLATION)),),
        group_concurrency=3,
    )

    result = asyncio.run(orchestrator.run(config))

    assert result.final_status is TaskStatus.COMPLETED
    assert transport.peak == 3


def test_advanced_route_keeps_profile_key_rotation(tmp_path: Path) -> None:
    input_dir = tmp_path / "in"
    input_dir.mkdir()
    (input_dir / "book.txt").write_text("첫 줄\n둘째 줄\n셋째 줄\n", encoding="utf-8")

    @dataclass
    class KeyTransport(EchoTranslateTransport):
        keys_used: list[str] = field(default_factory=list)

        async def execute(self, url, headers, payload, timeout):
            self.keys_used.append(headers["Authorization"])
            return await super().execute(url, headers, payload, timeout)

    transport = KeyTransport()
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")
    model = replace(_model(), api_keys=("first", "second"), rotate_keys=True)
    config = replace(
        _build_config(input_dir=input_dir, output_dir=tmp_path / "out", chunk_size=1),
        model=model,
        routes=(TranslationRouteConfig(model, default_preset(PromptKind.TRANSLATION)),),
        group_concurrency=1,
    )

    result = asyncio.run(orchestrator.run(config))

    assert result.final_status is TaskStatus.COMPLETED
    assert transport.keys_used == ["Bearer first", "Bearer second", "Bearer first"]


def test_advanced_failed_retry_uses_fallback_only_after_first_pass(tmp_path: Path) -> None:
    input_dir = tmp_path / "in"
    input_dir.mkdir()
    (input_dir / "book.txt").write_text("첫 줄\n", encoding="utf-8")

    @dataclass
    class FallbackTransport(EchoTranslateTransport):
        async def execute(self, url, headers, payload, timeout):
            if payload["model"] == "primary":
                self.requests.append(dict(payload))
                return TransportResult(500, {"error": "primary failed"})
            return await super().execute(url, headers, payload, timeout)

    transport = FallbackTransport()
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")
    primary = replace(_model(), id="primary", model_id="primary", concurrency_limit=1)
    fallback = replace(_model(), id="fallback", model_id="fallback", concurrency_limit=1)
    config = replace(
        _build_config(
            input_dir=input_dir,
            output_dir=tmp_path / "out",
            chunk_size=1,
            request_retry_attempts=0,
        ),
        model=primary,
        routes=(TranslationRouteConfig(primary, default_preset(PromptKind.TRANSLATION)),),
        fallback_route=TranslationRouteConfig(
            fallback, default_preset(PromptKind.TRANSLATION)
        ),
        group_concurrency=1,
        retry_failed=True,
    )
    result = asyncio.run(orchestrator.run(config))

    assert result.final_status is TaskStatus.COMPLETED
    assert [item["model"] for item in transport.requests] == ["primary", "fallback"]
    assert orchestrator.cache.load_record(result.task_id).metadata["advanced_retry_state"] == "done"


@pytest.mark.parametrize("retry_failed, expected_calls", [(False, 1), (True, 2)])
def test_advanced_failed_retry_has_one_optional_extra_pass(
    tmp_path: Path, retry_failed: bool, expected_calls: int
) -> None:
    input_dir = tmp_path / "in"
    input_dir.mkdir()
    (input_dir / "book.txt").write_text("첫 줄\n", encoding="utf-8")

    @dataclass
    class AlwaysFailTransport(EchoTranslateTransport):
        async def execute(self, url, headers, payload, timeout):
            self.requests.append(dict(payload))
            return TransportResult(500, {"error": "unavailable"})

    transport = AlwaysFailTransport()
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")
    primary = replace(_model(), id="primary", concurrency_limit=1)
    config = replace(
        _build_config(
            input_dir=input_dir,
            output_dir=tmp_path / "out",
            chunk_size=1,
            request_retry_attempts=0,
        ),
        model=primary,
        routes=(TranslationRouteConfig(primary, default_preset(PromptKind.TRANSLATION)),),
        group_concurrency=1,
        retry_failed=retry_failed,
    )
    result = asyncio.run(orchestrator.run(config))

    assert result.final_status is TaskStatus.FAILED
    assert len(transport.requests) == expected_calls


def test_orchestrator_only_sends_source_language_residue_for_mixed_cache(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    cache_root = tmp_path / "cache"
    input_dir.mkdir()

    source = input_dir / "Patched Novel.txt"
    source.write_text(
        "这是已经补好的中文。\n"
        "반대쪽도 걸어 도망가지 못하게 한다.\n"
        "中文里混着 경해수 的残留。\n",
        encoding="utf-8",
    )

    transport = EchoTranslateTransport()
    orchestrator = _new_orchestrator(transport, cache_root)

    result = asyncio.run(
        orchestrator.run(_build_config(input_dir=input_dir, output_dir=output_dir))
    )

    assert result.final_status is TaskStatus.COMPLETED
    assert result.statistics.total_segments == 2
    translated = result.translated_outputs[0].read_text(encoding="utf-8")
    assert "这是已经补好的中文。" in translated
    assert "翻译:반대쪽도 걸어 도망가지 못하게 한다." in translated
    assert "翻译:中文里混着 경해수 的残留。" in translated

    sent = str(transport.requests[0]["messages"][-1]["content"])
    assert "这是已经补好的中文。" not in sent
    assert "반대쪽도 걸어 도망가지 못하게 한다." in sent
    assert "中文里混着 경해수 的残留。" in sent


def test_orchestrator_writes_bilingual_output_under_shared_subfolder(tmp_path: Path) -> None:
    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    input_dir.mkdir()
    (input_dir / "Novel.txt").write_text("원문\n", encoding="utf-8")

    transport = EchoTranslateTransport()
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")

    result = asyncio.run(
        orchestrator.run(
            _build_config(
                input_dir=input_dir,
                output_dir=output_dir,
                bilingual=True,
            )
        )
    )

    assert len(result.bilingual_outputs) == 1
    bilingual_path = result.bilingual_outputs[0]
    assert bilingual_path.parent.name == BILINGUAL_OUTPUT_FOLDER_EN
    assert bilingual_path.name == "Novel-zh-kr.txt"
    body = bilingual_path.read_text(encoding="utf-8")
    assert "원문" in body
    assert f"{_PREFIX}원문" in body


def test_orchestrator_dedupes_bilingual_when_source_equals_translation(tmp_path: Path) -> None:
    """If source == translation (e.g., a proper noun line that the LLM left
    unchanged), the bilingual writer must not duplicate the line when the
    setting is on."""

    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    input_dir.mkdir()
    (input_dir / "Echo.txt").write_text("Hello\n", encoding="utf-8")

    @dataclass
    class IdentityTransport:
        async def execute(
            self,
            url: str,
            headers: Mapping[str, str],
            payload: Mapping[str, object],
            timeout: float,
        ) -> TransportResult:
            user_message = payload["messages"][-1]["content"]
            translate_section = user_message.rsplit("[Translate]\n", 1)[-1]
            lines: list[str] = []
            for line in translate_section.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                if not stripped.startswith("{"):
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                for key, value in parsed.items():
                    # Echo unchanged.
                    lines.append(
                        json.dumps({key: value}, ensure_ascii=False)
                    )
            body = {
                "choices": [
                    {"message": {"role": "assistant", "content": "\n".join(lines)}}
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
            return TransportResult(200, body)

    transport = IdentityTransport()
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")  # type: ignore[arg-type]

    result = asyncio.run(
        orchestrator.run(
            _build_config(
                input_dir=input_dir, output_dir=output_dir, bilingual=True
            )
        )
    )

    bilingual_path = result.bilingual_outputs[0]
    body = bilingual_path.read_text(encoding="utf-8")

    # Only one "Hello" line, not two.
    assert body.count("Hello") == 1


def test_orchestrator_records_failed_subtasks_in_statistics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    input_dir.mkdir()
    (input_dir / "Two.txt").write_text(
        "\n".join(f"line {n}" for n in range(8)) + "\n", encoding="utf-8"
    )

    # Disable split so this test isolates "failed subtask → statistics".
    monkeypatch.setattr(
        "transoria.workflows.translation.orchestrator._SPLIT_ROUNDS", 0
    )

    # chunk_size=4 → two chunks. Force the second chunk to fail.
    transport = EchoTranslateTransport(forced_failure_chunks=(1,))
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")

    result = asyncio.run(
        orchestrator.run(
            _build_config(
                input_dir=input_dir,
                output_dir=output_dir,
                chunk_size=4,
            )
        )
    )

    assert result.final_status is TaskStatus.FAILED
    assert result.statistics.failed_subtasks == 1
    # Partial output is written on FAILED-with-some-completed: the first
    # chunk's 4 translated lines land in the output file; the second
    # chunk's 4 lines fall back to their original source text. The
    # ``failed_files`` entry still flags the file as incomplete so the
    # user can rerun via ``continue_task``.
    assert len(result.translated_outputs) == 1
    translated_path = result.translated_outputs[0]
    assert translated_path.name == "Two-zh.txt"
    body = translated_path.read_text(encoding="utf-8")
    assert body.count(_PREFIX) == 4
    for n in range(4, 8):
        assert f"line {n}" in body
    failed_file = next(
        item
        for item in result.statistics.failed_files
        if item.path.endswith("Two.txt")
    )
    assert failed_file.code == "missing_translations"
    assert failed_file.details == {"missing_segments": 4}
    assert result.bilingual_outputs == ()
    assert not (output_dir / BILINGUAL_OUTPUT_FOLDER_EN).exists()


def test_orchestrator_writes_no_outputs_when_stopped(tmp_path: Path) -> None:
    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    input_dir.mkdir()
    (input_dir / "Stopped.txt").write_text("a\nb\n", encoding="utf-8")
    holder: dict[str, object] = {}

    class StopAwareRunner:
        async def run(self, subtask: Subtask) -> SubtaskResult:
            while True:
                executor = holder.get("executor")
                if executor is not None and getattr(executor, "is_stopping", False):
                    break
                await asyncio.sleep(0)
            return SubtaskResult(response_content="")

    def request_stop(_event: object) -> None:
        executor = holder.get("executor")
        if executor is not None:
            executor.request_stop()  # type: ignore[attr-defined]

    orchestrator = TranslationOrchestrator(
        cache=TaskCache(root=tmp_path / "cache"),
        client=LlmClient(transport=EchoTranslateTransport()),
        runner_factory=lambda _client, _config: StopAwareRunner(),
        progress=request_stop,
        on_executor_created=lambda executor: holder.__setitem__("executor", executor),
        id_factory=lambda: "task-stopped",
    )

    result = asyncio.run(
        orchestrator.run(
            _build_config(
                input_dir=input_dir,
                output_dir=output_dir,
                chunk_size=1,
            )
        )
    )

    assert result.final_status is TaskStatus.STOPPED
    assert result.translated_outputs == ()
    assert result.bilingual_outputs == ()
    assert not list(output_dir.glob("*-zh.txt"))
    assert not (output_dir / BILINGUAL_OUTPUT_FOLDER_EN).exists()


def test_orchestrator_finalizes_outputs_when_stop_hits_after_all_segments(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    input_dir.mkdir()
    (input_dir / "Finished.txt").write_text("a\nb\n", encoding="utf-8")
    holder: dict[str, object] = {}

    class CompleteRunner:
        async def run(self, subtask: Subtask) -> SubtaskResult:
            translations = {
                str(segment["segment_id"]): f"{_PREFIX}{segment['prompt_text']}"
                for segment in subtask.request_payload["segments"]
            }
            return SubtaskResult(
                response_content=json.dumps(
                    {
                        "version": 2,
                        "translations": translations,
                        "low_confidence": [],
                    },
                    ensure_ascii=False,
                )
            )

    def request_stop(_event: object) -> None:
        executor = holder.get("executor")
        if executor is not None:
            executor.request_stop()  # type: ignore[attr-defined]

    orchestrator = TranslationOrchestrator(
        cache=TaskCache(root=tmp_path / "cache"),
        client=LlmClient(transport=EchoTranslateTransport()),
        runner_factory=lambda _client, _config: CompleteRunner(),
        progress=request_stop,
        on_executor_created=lambda executor: holder.__setitem__("executor", executor),
        id_factory=lambda: "task-stop-after-complete",
    )

    result = asyncio.run(
        orchestrator.run(
            _build_config(
                input_dir=input_dir,
                output_dir=output_dir,
                chunk_size=2,
            )
        )
    )

    assert result.final_status is TaskStatus.COMPLETED
    assert len(result.translated_outputs) == 1
    assert result.translated_outputs[0].read_text(encoding="utf-8").count(_PREFIX) == 2
    assert orchestrator.cache.load(result.task_id).record.status is TaskStatus.COMPLETED
    assert getattr(holder["executor"], "subtask_timeout_seconds") == 0.0


def test_orchestrator_does_not_split_empty_response_failure(tmp_path: Path) -> None:
    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    input_dir.mkdir()
    (input_dir / "Split.txt").write_text("a\nb\nc\nd\n", encoding="utf-8")

    @dataclass
    class FailLargeChunkTransport:
        request_line_counts: list[int] = field(default_factory=list)

        async def execute(
            self,
            url: str,
            headers: Mapping[str, str],
            payload: Mapping[str, object],
            timeout: float,
        ) -> TransportResult:
            user_message = payload["messages"][-1]["content"]
            translate_section = user_message.rsplit("[Translate]\n", 1)[-1]
            rows = [
                line
                for line in translate_section.splitlines()
                if line.strip().startswith("{")
            ]
            self.request_line_counts.append(len(rows))
            if len(rows) > 2:
                return TransportResult(
                    200,
                    {
                        "choices": [{"message": {"role": "assistant", "content": ""}}],
                        "usage": {"prompt_tokens": 1, "completion_tokens": 0},
                    },
                )
            lines: list[str] = []
            for line in rows:
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    continue
                for key, value in parsed.items():
                    lines.append(json.dumps({key: f"{_PREFIX}{value}"}, ensure_ascii=False))
            return TransportResult(
                200,
                {
                    "choices": [
                        {"message": {"role": "assistant", "content": "\n".join(lines)}}
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
            )

    transport = FailLargeChunkTransport()
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")  # type: ignore[arg-type]

    result = asyncio.run(
        orchestrator.run(
            _build_config(
                input_dir=input_dir,
                output_dir=output_dir,
                chunk_size=4,
            )
        )
    )

    assert result.final_status is TaskStatus.FAILED
    assert transport.request_line_counts == [4, 4, 4]
    assert result.statistics.failed_subtasks == 1
    assert result.statistics.completed_segments == 0
    assert result.translated_outputs == ()
    snapshot = orchestrator.cache.load(result.task_id)
    skipped = [s for s in snapshot.subtasks if s.status.value == "skipped"]
    children = [s for s in snapshot.subtasks if s.request_payload.get("parent_subtask_id")]
    assert skipped == []
    assert children == []


def test_orchestrator_fails_mass_source_echo_for_model_switch_recovery(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    input_dir.mkdir()
    sources = [f"안녕하세요 친구입니다 {idx}" for idx in range(4)]
    (input_dir / "Echo.txt").write_text("\n".join(sources) + "\n", encoding="utf-8")

    @dataclass
    class EchoLargeChunkTransport:
        request_line_counts: list[int] = field(default_factory=list)

        async def execute(
            self,
            url: str,
            headers: Mapping[str, str],
            payload: Mapping[str, object],
            timeout: float,
        ) -> TransportResult:
            user_message = payload["messages"][-1]["content"]
            translate_section = user_message.rsplit("[Translate]\n", 1)[-1]
            rows = [
                line
                for line in translate_section.splitlines()
                if line.strip().startswith("{")
            ]
            self.request_line_counts.append(len(rows))
            lines: list[str] = []
            for line in rows:
                parsed = json.loads(line)
                for key, value in parsed.items():
                    translated = value if len(rows) > 2 else f"中文{key}"
                    lines.append(json.dumps({key: translated}, ensure_ascii=False))
            return TransportResult(
                200,
                {
                    "choices": [
                        {"message": {"role": "assistant", "content": "\n".join(lines)}}
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
            )

    transport = EchoLargeChunkTransport()
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")  # type: ignore[arg-type]

    result = asyncio.run(
        orchestrator.run(
            _build_config(
                input_dir=input_dir,
                output_dir=output_dir,
                chunk_size=4,
                enable_confidence_check=True,
                low_confidence_max_retries=0,
            )
        )
    )

    assert result.final_status is TaskStatus.FAILED
    assert result.statistics.failed_subtasks == 0
    assert transport.request_line_counts == [4, 4]
    body = result.translated_outputs[0].read_text(encoding="utf-8")
    for source in sources:
        assert source in body
    snapshot = orchestrator.cache.load(result.task_id)
    skipped = [s for s in snapshot.subtasks if s.status.value == "skipped"]
    children = [s for s in snapshot.subtasks if s.request_payload.get("parent_subtask_id")]
    assert skipped == []
    assert children == []


def test_orchestrator_fails_persistent_source_echo_for_model_switch_recovery(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    input_dir.mkdir()
    sources = [f"안녕하세요 친구입니다 {idx}" for idx in range(4)]
    (input_dir / "Echo.txt").write_text("\n".join(sources) + "\n", encoding="utf-8")

    @dataclass
    class EchoEveryRequestTransport:
        request_line_counts: list[int] = field(default_factory=list)

        async def execute(
            self,
            url: str,
            headers: Mapping[str, str],
            payload: Mapping[str, object],
            timeout: float,
        ) -> TransportResult:
            user_message = payload["messages"][-1]["content"]
            translate_section = user_message.rsplit("[Translate]\n", 1)[-1]
            rows = [
                line
                for line in translate_section.splitlines()
                if line.strip().startswith("{")
            ]
            self.request_line_counts.append(len(rows))
            lines: list[str] = []
            for line in rows:
                parsed = json.loads(line)
                for key, value in parsed.items():
                    lines.append(json.dumps({key: value}, ensure_ascii=False))
            return TransportResult(
                200,
                {
                    "choices": [
                        {"message": {"role": "assistant", "content": "\n".join(lines)}}
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
            )

    transport = EchoEveryRequestTransport()
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")  # type: ignore[arg-type]

    result = asyncio.run(
        orchestrator.run(
            _build_config(
                input_dir=input_dir,
                output_dir=output_dir,
                chunk_size=4,
                enable_confidence_check=True,
                low_confidence_max_retries=1,
            )
        )
    )

    assert result.final_status is TaskStatus.FAILED
    assert len(result.translated_outputs) == 1
    assert result.statistics.failed_subtasks == 0
    assert transport.request_line_counts[0] == 4
    assert len(transport.request_line_counts) >= 2
    body = result.translated_outputs[0].read_text(encoding="utf-8")
    for source in sources:
        assert source in body
    snapshot = orchestrator.cache.load(result.task_id)
    terminal_failures = [
        s
        for s in snapshot.subtasks
        if s.status.value == "failed"
    ]
    assert terminal_failures == []


def test_continue_recovers_only_completed_source_fallback_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    input_dir.mkdir()
    sources = [f"복구 대상 문장 {idx}" for idx in range(13)]
    (input_dir / "Recovery.txt").write_text(
        "\n".join(sources) + "\n", encoding="utf-8"
    )

    @dataclass
    class SwitchableTransport:
        request_segment_ids: list[list[str]] = field(default_factory=list)

        async def execute(
            self,
            url: str,
            headers: Mapping[str, str],
            payload: Mapping[str, object],
            timeout: float,
        ) -> TransportResult:
            user_message = payload["messages"][-1]["content"]
            translate_section = user_message.rsplit("[Translate]\n", 1)[-1]
            rows = [
                json.loads(line)
                for line in translate_section.splitlines()
                if line.strip().startswith("{")
            ]
            segment_ids = [str(key) for row in rows for key in row]
            self.request_segment_ids.append(segment_ids)
            lines: list[str] = []
            for row in rows:
                for key in row:
                    translated = f"补救译文-{key}"
                    lines.append(json.dumps({key: translated}, ensure_ascii=False))
            return TransportResult(
                200,
                {
                    "choices": [
                        {"message": {"role": "assistant", "content": "\n".join(lines)}}
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
            )

    transport = SwitchableTransport()
    task_id = "translation-segment-recovery"
    orchestrator = TranslationOrchestrator(
        cache=TaskCache(root=tmp_path / "cache"),
        client=LlmClient(transport=transport),  # type: ignore[arg-type]
        clock=_frozen_clock,
        id_factory=lambda: task_id,
    )
    config = _build_config(
        input_dir=input_dir,
        output_dir=output_dir,
        chunk_size=16,
        enable_confidence_check=True,
        low_confidence_max_retries=0,
    )

    seeded_result = asyncio.run(orchestrator.run(config))
    assert seeded_result.final_status is TaskStatus.COMPLETED
    snapshot = orchestrator.cache.load(task_id)
    assert len(snapshot.subtasks) == 1
    owner = snapshot.subtasks[0]
    fallback_ids = {f"0:{index}" for index in range(1, 7)}
    fallback_payload = {
        "version": 2,
        "translations": {
            f"0:{index}": (
                sources[index]
                if f"0:{index}" in fallback_ids
                else f"初始正常译文-0:{index}"
            )
            for index in range(13)
        },
        "low_confidence": [
            {
                "segment_id": segment_id,
                "reasons": ["fell_back_to_source_after_max_retries"],
                "tags": ["source_residue"],
            }
            for segment_id in sorted(fallback_ids)
        ],
    }
    orchestrator.cache.save_subtask(
        replace(owner, response_content=json.dumps(fallback_payload, ensure_ascii=False))
    )
    orchestrator.cache.save_task(snapshot.record.with_status(TaskStatus.FAILED))
    transport.request_segment_ids.clear()
    switched_config = replace(
        config,
        model=replace(config.model, id="rescue-model", display_name="Rescue model"),
    )

    def unexpected_rebuild(*args, **kwargs):
        pytest.fail("A seeded recovery must not plan the whole book again")

    monkeypatch.setattr(
        "transoria.workflows.translation.orchestrator.build_chunks", unexpected_rebuild
    )
    recovered_result = asyncio.run(orchestrator.run(switched_config))

    assert recovered_result.final_status is TaskStatus.COMPLETED
    assert transport.request_segment_ids == [
        ["1", "2", "3", "4", "5"],
        ["6"],
    ]
    recovered_body = recovered_result.translated_outputs[0].read_text(encoding="utf-8")
    for index in (0, *range(7, 13)):
        assert f"初始正常译文-0:{index}" in recovered_body
    for index in range(1, 7):
        assert f"补救译文-{index}" in recovered_body


def test_recovery_indexes_split_owners_in_one_pass() -> None:
    visits = []

    class Rows(list):
        def __iter__(self):
            visits.append(1)
            return super().__iter__()

    def make(name, status, *ids):
        rows = Rows({"segment_id": key} for key in ids)
        return Subtask(name, "task", status, {"segments": rows})

    tasks = (
        make("parent", SubtaskStatus.COMPLETED, "a", "b", "c"),
        make("child", SubtaskStatus.FAILED, "b", "c", "c"),
        make("early", SubtaskStatus.PENDING, "d"),
        make("late", SubtaskStatus.RUNNING, "c", "d"),
        make("skip", SubtaskStatus.SKIPPED, "a", "b", "d", "e"),
    )
    owners = _recovery_owners(tasks, set("abcdef"))
    assert {key: sorted(ids) for key, ids in owners.items()} == {
        "parent": ["a"], "child": ["b", "c"], "early": ["d"],
    }
    assert len(visits) <= len(tasks)


def test_translation_preparation_heartbeats_before_executor(tmp_path: Path) -> None:
    source = tmp_path / "input"
    source.mkdir()
    (source / "book.txt").write_text("첫째.\n둘째.\n셋째.\n", encoding="utf-8")
    config = _build_config(input_dir=source, output_dir=tmp_path / "out", chunk_size=1)
    runner = _new_orchestrator(EchoTranslateTransport(), tmp_path / "cache")
    events = []
    runner.on_preparation_progress = lambda: events.append("progress")
    runner.on_executor_created = lambda _: events.append("executor")
    asyncio.run(runner.run(config))
    assert events[-1] == "executor"
    assert events.count("progress") >= 3


def test_split_failed_payload_preserves_context_lines() -> None:
    payload = {
        "segments": [
            {"segment_id": "0:0", "chunk_index": 0, "prompt_text": "a"},
            {"segment_id": "0:1", "chunk_index": 1, "prompt_text": "b"},
        ],
        "context_lines": ["previous sentence."],
    }

    children = _split_failed_payload(
        payload, parent_subtask_id="chunk-00000", max_rounds=2
    )

    assert len(children) == 2
    assert all(
        child["context_lines"] == ["previous sentence."] for child in children
    )


def test_split_failed_subtask_requires_explicit_source_residue() -> None:
    def failed_subtask(last_error: str, response_content: str = "") -> Subtask:
        return Subtask(
            id="chunk-00000",
            task_id="task",
            status=SubtaskStatus.FAILED,
            request_payload={
                "segments": [
                    {"segment_id": "0:0", "chunk_index": 0, "prompt_text": "a"},
                    {"segment_id": "0:1", "chunk_index": 1, "prompt_text": "b"},
                ]
            },
            last_error=last_error,
            response_content=response_content,
        )

    assert not _should_split_failed_subtask(
        failed_subtask("[llm.transport_error] LlmRequestError: timeout")
    )
    assert not _should_split_failed_subtask(
        failed_subtask("[llm.no_api_key] NoApiKeyError: missing")
    )
    assert not _should_split_failed_subtask(
        failed_subtask("[llm.http_error] LlmRequestError: HTTP 400 from provider")
    )
    assert not _should_split_failed_subtask(
        failed_subtask("[llm.http_error] LlmRequestError: HTTP 401 from provider")
    )
    assert not _should_split_failed_subtask(
        failed_subtask("[llm.http_error] LlmRequestError: HTTP 429 from provider")
    )
    assert not _should_split_failed_subtask(
        failed_subtask("[llm.http_error] LlmRequestError: HTTP 503 from provider")
    )
    assert not _should_split_failed_subtask(
        failed_subtask("[llm.line_count_mismatch] LlmRequestError: expected 2 got 1")
    )
    assert not _should_split_failed_subtask(
        failed_subtask(
            "[llm.degenerate_output] LlmDegenerateOutputError: runaway repetition"
        )
    )
    assert not _should_split_failed_subtask(
        failed_subtask("ValueError: malformed translation response")
    )
    assert not _should_split_failed_subtask(
        failed_subtask(
            "[translation.quality_failed] duplicate output",
            json.dumps(
                {
                    "version": 2,
                    "translations": {"0:0": "重复", "0:1": "重复"},
                    "low_confidence": [
                        {
                            "segment_id": "0:0",
                            "reasons": ["possible duplicate"],
                            "tags": ["possible_duplicate"],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        )
    )
    assert not _should_split_failed_subtask(
        failed_subtask(
            "[translation.quality_failed] source residue warning",
            json.dumps(
                {
                    "version": 2,
                    "translations": {"0:0": "申海范(신해범)"},
                    "low_confidence": [
                        {
                            "segment_id": "0:0",
                            "reasons": ["source language remains"],
                            "tags": ["source_residue"],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        )
    )
    source_residue_payload = json.dumps(
        {
            "version": 2,
            "translations": {"0:0": "원문", "0:1": "正常译文"},
            "low_confidence": [
                {
                    "segment_id": "0:0",
                    "reasons": ["fell_back_to_source_after_max_retries"],
                    "tags": ["source_residue"],
                }
            ],
        },
        ensure_ascii=False,
    )
    assert _should_split_failed_subtask(
        failed_subtask(
            "[translation.quality_failed] source residue remains",
            source_residue_payload,
        )
    )
    for model_error in (
        "[llm.http_error] LlmRequestError: HTTP 400 from provider",
        "[llm.http_error] LlmRequestError: HTTP 503 from provider",
        "[llm.transport_error] LlmRequestError: connection reset",
        "[llm.no_api_key] NoApiKeyError: missing",
        "[llm.all_keys_failed] LlmRequestError: exhausted",
        "[llm.malformed_response] LlmRequestError: invalid JSON",
        "[llm.degenerate_output] LlmDegenerateOutputError: repetition",
        "[llm.line_count_mismatch] LlmRequestError: expected 2 got 1",
        "[runtime.subtask_failed] TimeoutError: request timed out",
    ):
        assert not _should_split_failed_subtask(
            failed_subtask(model_error, source_residue_payload)
        )


def test_orchestrator_marks_running_before_source_residue_split(
    tmp_path: Path,
) -> None:
    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    orchestrator = _new_orchestrator(EchoTranslateTransport(), tmp_path / "cache")
    task_id = "task-source-residue-split"
    request_segments = [
        {
            "segment_id": f"0:{index}",
            "chunk_index": index,
            "prompt_text": f"원문 {index}",
        }
        for index in range(4)
    ]
    failed = Subtask(
        id="chunk-00000",
        task_id=task_id,
        status=SubtaskStatus.FAILED,
        request_payload={"segments": request_segments},
        response_content=json.dumps(
            {
                "version": 2,
                "translations": {f"0:{index}": f"원문 {index}" for index in range(4)},
                "low_confidence": [
                    {
                        "segment_id": f"0:{index}",
                        "reasons": ["fell_back_to_source_after_max_retries"],
                        "tags": ["source_residue"],
                    }
                    for index in range(4)
                ],
            },
            ensure_ascii=False,
        ),
        last_error="[translation.quality_failed] source residue remains",
    )
    orchestrator.cache.write_seed(
        TaskRecord(id=task_id, kind=TaskKind.TRANSLATION, status=TaskStatus.FAILED),
        [failed],
    )

    created = orchestrator._split_failed_subtasks(
        task_id,
        orchestrator.cache.load_subtasks(task_id),
        _build_config(input_dir=input_dir, output_dir=output_dir),
    )

    assert created == 2
    snapshot = orchestrator.cache.load(task_id)
    assert snapshot.record.status is TaskStatus.RUNNING
    assert len([s for s in snapshot.subtasks if s.status is SubtaskStatus.SKIPPED]) == 1
    assert len(
        [s for s in snapshot.subtasks if s.request_payload.get("parent_subtask_id")]
    ) == 2


def test_orchestrator_keeps_single_line_split_failure_as_final_failure(tmp_path: Path) -> None:
    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    input_dir.mkdir()
    (input_dir / "Single.txt").write_text("a\n", encoding="utf-8")

    transport = EchoTranslateTransport(forced_failure_chunks=(0,))
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")

    result = asyncio.run(
        orchestrator.run(
            _build_config(
                input_dir=input_dir,
                output_dir=output_dir,
                chunk_size=1,
            )
        )
    )

    assert result.final_status is TaskStatus.FAILED
    assert result.statistics.failed_subtasks == 1


def test_orchestrator_translates_epub_file_and_preserves_structure(tmp_path: Path) -> None:
    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    input_dir.mkdir()
    epub_source = _write_minimal_epub(input_dir / "Korean.epub")

    transport = EchoTranslateTransport()
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")

    result = asyncio.run(
        orchestrator.run(
            _build_config(input_dir=input_dir, output_dir=output_dir, chunk_size=8)
        )
    )

    assert result.final_status is TaskStatus.COMPLETED
    epub_outputs = [path for path in result.translated_outputs if path.suffix == ".epub"]
    assert len(epub_outputs) == 1
    out_path = epub_outputs[0]
    assert out_path.name == "Korean-zh.epub"

    # Re-parse the translated EPUB and verify body segments now carry the prefix.
    out_doc = parse_epub_file(out_path)
    body_texts = [seg.text for seg in out_doc.segments if seg.kind.value == "body"]
    assert body_texts
    assert all(_PREFIX in text for text in body_texts)

    # The original EPUB was not modified.
    src_doc = parse_epub_file(epub_source)
    assert all(_PREFIX not in seg.text for seg in src_doc.segments)


def test_orchestrator_sends_epub_format_reports_to_the_task_log_dir(
    tmp_path: Path, monkeypatch
) -> None:
    from dataclasses import replace as dataclass_replace

    from transoria.workflows.translation import orchestrator as orchestrator_module

    input_dir = tmp_path / "in"
    input_dir.mkdir()
    _write_minimal_epub(input_dir / "Korean.epub")
    report_dirs: list[object] = []
    for name in ("write_translated_epub", "write_bilingual_epub"):
        original = getattr(orchestrator_module, name)

        def capture(*args, _original=original, **kwargs):
            report_dirs.append(kwargs.get("report_dir"))
            return _original(*args, **kwargs)

        monkeypatch.setattr(orchestrator_module, name, capture)

    debug_dir = tmp_path / "cache" / "debug"
    config = dataclass_replace(
        _build_config(
            input_dir=input_dir, output_dir=tmp_path / "out", bilingual=True, chunk_size=8
        ),
        debug_log_dir=debug_dir,
    )
    result = asyncio.run(
        _new_orchestrator(EchoTranslateTransport(), tmp_path / "cache").run(config)
    )

    assert result.final_status is TaskStatus.COMPLETED
    assert report_dirs == [debug_dir, debug_dir]
    assert not list((tmp_path / "out").rglob("*.format-warnings.json"))


def test_orchestrator_passes_glossary_only_when_matched(tmp_path: Path) -> None:
    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    input_dir.mkdir()
    (input_dir / "Names.txt").write_text(
        "신해범 walked into the room.\nJust a plain line.\n", encoding="utf-8"
    )

    glossary = Glossary(
        entries=(
            GlossaryEntry(src="신해범", dst="申海范", info="Male Name"),
            GlossaryEntry(src="흑룡", dst="黑龙", info="Creature"),
        )
    )
    transport = EchoTranslateTransport()
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")

    asyncio.run(
        orchestrator.run(
            _build_config(
                input_dir=input_dir,
                output_dir=output_dir,
                glossary=glossary,
                chunk_size=8,
            )
        )
    )

    # The single chunk should contain a [Glossary] section that lists 신해범
    # but not 흑룡 (which never appears in the source).
    user_message = transport.requests[0]["messages"][-1]["content"]
    assert "[Glossary]" in user_message
    assert "신해범" in user_message
    assert "흑룡" not in user_message


def test_orchestrator_raises_typed_error_for_empty_input_dir(tmp_path: Path) -> None:
    """Empty input no longer silently completes — it raises
    ``TranslationEmptyInputError`` so ``_on_task_failure`` can record a
    specific reason in ``record.metadata.last_error`` instead of the
    user seeing "completed 0/0" with no explanation."""

    from transoria.workflows.translation.orchestrator import (
        TranslationEmptyInputError,
    )

    input_dir = tmp_path / "in"
    output_dir = tmp_path / "out"
    input_dir.mkdir()

    transport = EchoTranslateTransport()
    orchestrator = _new_orchestrator(transport, tmp_path / "cache")

    with pytest.raises(TranslationEmptyInputError):
        asyncio.run(
            orchestrator.run(_build_config(input_dir=input_dir, output_dir=output_dir))
        )


@pytest.mark.parametrize("started_before_line_split", [False, True])
def test_continued_task_keeps_the_segment_numbers_it_was_started_with(
    tmp_path: Path, monkeypatch, started_before_line_split: bool
) -> None:
    import transoria.workflows.translation.orchestrator as module

    source_dir = tmp_path / "input"
    source_dir.mkdir()
    _write_minimal_epub(source_dir / "book.epub", chapter_body="첫째 줄이다.<br/>둘째 줄이다.<br/>셋째 줄이다.")
    config = _build_config(input_dir=source_dir, output_dir=tmp_path / "output", chunk_size=1)
    cache = TaskCache(root=tmp_path / "cache")

    def orchestrator(transport):
        return TranslationOrchestrator(
            cache=cache, client=LlmClient(transport=transport),
            clock=_frozen_clock, id_factory=lambda: "task-lines",
        )

    with monkeypatch.context() as patch:
        if started_before_line_split:
            parse = parse_epub_file
            patch.setattr(module, "parse_epub_file", lambda path, *, buffer_archive, split_lines: parse(
                path, buffer_archive=buffer_archive, split_lines=False))
        asyncio.run(orchestrator(EchoTranslateTransport(forced_failure_chunks=(0,))).run(config))
    record = cache.load_record("task-lines")
    assert record.metadata[EPUB_LINES_KEY] is True
    if started_before_line_split:
        cache.save_task(replace(record, metadata={k: v for k, v in record.metadata.items() if k != EPUB_LINES_KEY}))
    seeded = [s["segment_id"] for t in cache.load_subtasks("task-lines") for s in t.request_payload["segments"]]
    assert len(seeded) == (3 if started_before_line_split else 5)

    result = asyncio.run(orchestrator(EchoTranslateTransport()).run(config))

    assert result.final_status is TaskStatus.COMPLETED
    lines = [s.text for s in parse_epub_file(result.translated_outputs[0]).segments]
    joined = "".join(lines)
    assert [joined.count(word) for word in ("첫째", "둘째", "셋째", "1장")] == [1, 1, 1, 1]
    assert lines[-1] == f"{_PREFIX}1장"
