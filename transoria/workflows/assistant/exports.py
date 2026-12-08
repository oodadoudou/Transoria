"""Reviewed file deliveries from the existing local book tools."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryDirectory

from transoria.tools.epub_compressor import EpubCompressAction, EpubCompressOptions, compress_epub_file
from transoria.tools.epub_converter import EpubConvertAction, convert_epub_to_txt
from transoria.tools.epub_merger import EpubMergeAction, EpubMergeOptions, merge_epub_files
from transoria.tools.epub_repair import repair_epub_file
from transoria.tools.txt_to_epub import TxtToEpubOptions, build_txt_to_epub_plan, convert_txt_to_epub
from transoria.utils.files import publish_file
from transoria.workflows.assistant.align import file_sha256

OPERATIONS = ("export_txt", "export_epub", "merge_books", "compress_epub", "repair_epub")


def destination(operation: str, inputs: Sequence[Path]) -> Path:
    first = inputs[0]
    suffix = first.suffix.lower()
    if operation == "merge_books":
        if len(inputs) < 2 or suffix not in {".txt", ".epub"} or any(p.suffix.lower() != suffix for p in inputs):
            raise ValueError("Merge requires two or more books of the same format, in reading order")
        return first.with_name(first.stem + " - merged" + suffix)
    if operation not in OPERATIONS or len(inputs) != 1 or suffix != (".txt" if operation == "export_epub" else ".epub"):
        raise ValueError("Incompatible source format or number of books")
    if operation in {"export_txt", "export_epub"}:
        return first.with_suffix(".txt" if operation == "export_txt" else ".epub")
    return first.with_name(first.stem + (" - repaired" if operation == "repair_epub" else " - compressed") + ".epub")


def deliver(operation: str, inputs: Sequence[Path], hashes: Sequence[str], name: str) -> tuple[Path, str, str]:
    base = destination(operation, inputs)
    if not name or Path(name).name != name or Path(name).suffix.lower() != base.suffix:
        raise ValueError("Invalid reviewed output name")
    output = base.with_name(name)

    def verify_inputs() -> None:
        if len(inputs) != len(hashes) or any(file_sha256(path) != digest for path, digest in zip(inputs, hashes)):
            raise ValueError("输入文件在预览后发生变化，请重新生成导出建议。")

    verify_inputs()
    if output.exists():
        raise ValueError(f"输出文件已存在：{output.name}")
    with TemporaryDirectory(dir=output.parent) as temp:
        staged = Path(temp) / ("book" + output.suffix)
        first = str(inputs[0])
        if operation == "export_txt":
            result = convert_epub_to_txt(EpubConvertAction("export", first, str(staged)))
        elif operation == "export_epub":
            plan = build_txt_to_epub_plan(TxtToEpubOptions(source_path=first, output_dir=temp, output_filename=staged.name))
            result = convert_txt_to_epub(plan.action)
        elif operation == "compress_epub":
            result = compress_epub_file(EpubCompressAction("compress", first, str(staged)), EpubCompressOptions())
        elif operation == "repair_epub":
            result = repair_epub_file(inputs[0], staged)
        else:
            actions = [EpubMergeAction(str(i), str(p), i, p.stem, p.stat().st_size) for i, p in enumerate(inputs)]
            result = merge_epub_files(action_id="merge", input_dir=inputs[0].parent, output_path=staged,
                                      actions=actions, options=EpubMergeOptions(output_format=output.suffix[1:], keep_original_images=True))
        if getattr(result, "status", "") == "failed" or getattr(result, "outcome", "") == "failed":
            raise ValueError(getattr(result, "error", "") or "输出文件未通过校验")
        digest = file_sha256(staged)
        verify_inputs()
        publish_file(staged, output, overwrite=False)
        outcome = getattr(result, "outcome", "success")
        warning = f"{output.name}: {outcome}" if outcome != "success" else ""
    return output, digest, warning
