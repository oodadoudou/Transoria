"""Work grouping, file-role inference, and bilingual-to-target segment alignment."""

from __future__ import annotations

import re
import unicodedata
import zipfile
from bisect import bisect_left
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from transoria.utils.files import file_sha256
from transoria.workflows.assistant.books import BookText, load_book

VALID_ROLES = frozenset({"target", "bilingual_ref", "source_ref", "glossary", "reference"})

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_HANGUL_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_PUNCT_SPACE_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_BRACKET_TAG_RE = re.compile(r"[\[\(（【][^\]\)）】]{1,40}[\]\)）】]")
_BILINGUAL_HINT_RE = re.compile(r"(双语|雙語|对照|對照|bilingual|dual)", re.IGNORECASE)
_ZH_HINT_RE = re.compile(r"(中文|汉化|漢化|译文|譯文|翻译版|翻譯版|zh[-_]?cn|zh[-_]?tw|chs|cht)", re.IGNORECASE)
_SRC_HINT_RE = re.compile(r"(原文|生肉|原版|raw|source|kr|jp|kor|jpn)", re.IGNORECASE)
_GLOSSARY_HINT_RE = re.compile(r"(术语|術語|词表|詞表|glossary|terms?)", re.IGNORECASE)
_VOLUME_PATTERNS = (
    re.compile(r"(?:第\s*(\d+)\s*[卷册冊部集])"),
    re.compile(r"(?:vol(?:ume)?\.?\s*(\d+))", re.IGNORECASE),
    re.compile(r"(?:[_\-\s](\d{1,3}))$"),
    re.compile(r"(外传|外傳|番外|외전)(?:\s*(\d+))?"),
)
_NOISE_SUFFIX_RE = re.compile(
    r"(?:[_\-\s]+(?:双语|雙語|对照|對照|中文|译文|譯文|翻译版|翻譯版|原文|生肉|术语表?|glossary|bilingual|zh|cn|ko|kr|jp|ja|edited|final|copy|v\d+|rev\d+|修[订改]版?|校对版?|\d+))+$",
    re.IGNORECASE,
)


def _epub_title(path: Path) -> str:
    try:
        with zipfile.ZipFile(path) as archive:
            opf_name = next((name for name in archive.namelist() if name.lower().endswith(".opf")), None)
            if not opf_name:
                return ""
            root = ElementTree.fromstring(archive.read(opf_name))
            for elem in root.iter():
                if elem.tag.endswith("}title") or elem.tag == "title":
                    text = (elem.text or "").strip()
                    if text:
                        return text
    except Exception:  # noqa: BLE001
        return ""
    return ""


def detect_dominant_language(texts: Sequence[str]) -> str:
    sample = "\n".join(texts[:80])[:8000]
    cjk = len(_CJK_RE.findall(sample))
    hangul = len(_HANGUL_RE.findall(sample))
    kana = len(_KANA_RE.findall(sample))
    total = cjk + hangul + kana
    if total == 0:
        return "other"
    if hangul >= max(cjk, kana) and hangul / total >= 0.35:
        return "ko"
    if kana >= 10 and (kana + cjk) / total >= 0.5 and kana / max(1, cjk + kana) >= 0.15:
        return "ja"
    if cjk / total >= 0.5:
        return "zh"
    return "mixed"


def extract_volume(name: str) -> str:
    for pattern in _VOLUME_PATTERNS:
        match = pattern.search(name)
        if not match:
            continue
        if match.lastindex and match.lastindex >= 2 and match.group(1) in {"外传", "外傳", "番外", "외전"}:
            suffix = match.group(2) or "1"
            return f"extra-{suffix}"
        if match.group(1):
            return f"vol-{int(match.group(1))}" if match.group(1).isdigit() else match.group(1)
    return ""


def normalize_work_name(raw: str) -> str:
    text = unicodedata.normalize("NFKC", raw).strip()
    if "." in text and text.rsplit(".", 1)[-1].lower() in {"epub", "txt", "xlsx"}:
        text = text.rsplit(".", 1)[0]
    text = _BRACKET_TAG_RE.sub(" ", text)
    for pattern in _VOLUME_PATTERNS:
        text = pattern.sub(" ", text)
    text = _NOISE_SUFFIX_RE.sub("", text)
    # Strip trailing bilingual hyphenated original title when Chinese title precedes it (e.g. "中文名-한국어제목").
    parts = re.split(r"\s*[-–—|]\s*", text)
    if len(parts) >= 2 and _CJK_RE.search(parts[0]) and (_HANGUL_RE.search(parts[1]) or _KANA_RE.search(parts[1])):
        text = parts[0]
    text = re.sub(r"[\s_\-]+", " ", text).strip(" -_.")
    return text or raw.strip()


def inspect_file_source(path: Path, folder: str = "") -> dict[str, object]:
    """Reads lightweight metadata and content fingerprint for one local source file."""

    kind = path.suffix.lower().lstrip(".")
    record: dict[str, object] = {
        "kind": kind,
        "path": str(path),
        "label": path.name,
        "content_hash": file_sha256(path),
        **({"folder": folder} if folder else {}),
    }
    stem = path.stem
    volume = extract_volume(stem)
    if kind == "xlsx":
        record["work"] = normalize_work_name(stem)
        record["volume"] = volume
        record["role"] = "glossary"
        record["bilingual"] = False
        record["language"] = "table"
        return record
    if kind in {"epub", "txt"}:
        title = _epub_title(path) if kind == "epub" else ""
        bilingual = False
        dominant = "other"
        chapters: list[str] = []
        try:
            loaded = load_book(path)
            bilingual = loaded.bilingual
            dominant = detect_dominant_language([seg.dst for seg in loaded.segments])
            seen: set[str] = set()
            for seg in loaded.segments:
                chap = seg.local_id.split(":", 1)[0]
                if chap not in seen:
                    seen.add(chap)
                    chapters.append(chap)
        except Exception:  # noqa: BLE001
            pass
        if not bilingual and _BILINGUAL_HINT_RE.search(stem):
            bilingual = True
        work_base = normalize_work_name(title) if title else normalize_work_name(stem)
        if not work_base:
            work_base = normalize_work_name(stem)
        record["title"] = title or stem
        record["work"] = work_base
        record["volume"] = volume
        record["bilingual"] = bilingual
        record["language"] = dominant
        record["chapter_count"] = len(chapters)
        if bilingual:
            record["role"] = "bilingual_ref"
        elif dominant in {"ko", "ja"} or (dominant != "zh" and _SRC_HINT_RE.search(stem) and not _ZH_HINT_RE.search(stem)):
            record["role"] = "source_ref"
        else:
            record["role"] = "target"
        return record
    record["work"] = normalize_work_name(stem)
    record["volume"] = volume
    record["role"] = "reference"
    return record


def _group_key(source: Mapping[str, object]) -> tuple[str, str]:
    work = str(source.get("work") or normalize_work_name(str(source.get("label") or "")))
    volume = str(source.get("volume") or "")
    return (work.casefold(), volume.casefold())


def _title_keys(item: Mapping[str, object]) -> set[str]:
    """An exported translation often keeps the original title after a dash."""
    keys = {_group_key(item)[0]}
    for field in ("label", "title"):
        raw = str(item.get(field) or "")
        if not raw:
            continue
        keys.add(normalize_work_name(raw).casefold())
        parts = re.split(r"\s*[-–—|]\s*", raw, maxsplit=1)
        if len(parts) == 2 and _CJK_RE.search(parts[0]) and (_HANGUL_RE.search(parts[1]) or _KANA_RE.search(parts[1])):
            keys.add(normalize_work_name(parts[1]).casefold())
    return {key for key in keys if len(key) >= 2}


def suggest_workspace_roles(sources: Sequence[Mapping[str, object]]) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Assigns default roles and pairings per work/volume without overwriting user-confirmed choices.

    Returns ``(updated_sources, ambiguous_works)`` where each ambiguous entry lists candidate target ids.
    """

    items = [dict(source) for source in sources]
    # Ensure every source has a normalized work name and role.
    for item in items:
        kind = str(item.get("kind") or "")
        if not item.get("work"):
            item["work"] = normalize_work_name(str(item.get("label") or item.get("task_id") or ""))
        if not item.get("role") or str(item.get("role")) not in VALID_ROLES:
            if kind in {"xlsx", "glossary"}:
                item["role"] = "glossary"
            elif kind == "task":
                item["role"] = "target"
            elif item.get("bilingual"):
                item["role"] = "bilingual_ref"
            elif item.get("language") in {"ko", "ja"}:
                item["role"] = "source_ref"
            else:
                item["role"] = "target"

    for item in items:
        item.pop("auto_reference_path", None)
        if not item.get("role_confirmed"):
            item.pop("pair_with", None)
    by_work_vol: dict[tuple[str, str], list[dict[str, object]]] = {}
    for item in items:
        if item.get("kind") in {"epub", "txt", "task"}:
            by_work_vol.setdefault(_group_key(item), []).append(item)

    ambiguous: list[dict[str, object]] = []
    for (_work_key, _vol_key), group in by_work_vol.items():
        # If an unconfirmed bilingual book was previously promoted to target when alone, demote it back once a Chinese target arrives.
        has_non_bilingual_target = any(
            item.get("role") == "target" and not item.get("bilingual") and item.get("kind") in {"epub", "txt"}
            for item in group
        )
        if has_non_bilingual_target:
            for item in group:
                if item.get("bilingual") and not item.get("role_confirmed") and item.get("role") == "target":
                    item["role"] = "bilingual_ref"

        targets = [item for item in group if item.get("role") == "target"]
        bilinguals = [item for item in group if item.get("role") == "bilingual_ref"]
        sources_ref = [item for item in group if item.get("role") == "source_ref"]

        # If a bilingual book is the only book in this work/volume and not explicitly locked as ref, treat it as target.
        if not targets and len(bilinguals) == 1 and not bilinguals[0].get("role_confirmed"):
            bilinguals[0]["role"] = "target"
            targets = [bilinguals[0]]
            bilinguals = []

        # Link bilingual_ref / source_ref to the single target when unambiguous.
        if len(targets) == 1:
            target_id = str(targets[0].get("id") or "")
            if target_id:
                for ref in (*bilinguals, *sources_ref):
                    if not ref.get("role_confirmed") or not ref.get("pair_with"):
                        ref["pair_with"] = target_id
                # Select the target's reference below, after all roles are final.
        elif len(targets) >= 2:
            unconfirmed = [item for item in targets if not item.get("role_confirmed")]
            if unconfirmed:
                ambiguous.append(
                    {
                        "work": str(group[0].get("work") or ""),
                        "volume": str(group[0].get("volume") or ""),
                        "candidate_ids": [str(item.get("id") or "") for item in targets if item.get("id")],
                        "candidates": [
                            {"id": str(item.get("id") or ""), "label": str(item.get("label") or ""), "path": str(item.get("path") or "")}
                            for item in targets
                        ],
                    }
                )

    for target in items:
        if target.get("role") != "target" or target.get("bilingual"):
            continue
        refs = [ref for ref in items if ref.get("role") in {"source_ref", "bilingual_ref"}
                and _group_key(ref)[1] == _group_key(target)[1]]
        matches = [ref for ref in refs if _group_key(ref) == _group_key(target)]
        if not matches:
            aliases = _title_keys(target)
            matches = [ref for ref in refs if aliases & _title_keys(ref)]
        preferred = [ref for ref in matches if ref["role"] == "bilingual_ref"] or matches
        if len(preferred) == 1:
            if preferred[0].get("path"):
                target["auto_reference_path"] = preferred[0]["path"]
            if preferred[0].get("id") and not target.get("pair_with"):
                target["pair_with"] = str(preferred[0]["id"])
        if target.get("reference_path") is not None:
            selected = next((ref for ref in items if ref.get("role") in {"source_ref", "bilingual_ref"}
                             and ref.get("path") == target["reference_path"]), None)
            target["pair_with"] = str(selected.get("id") or "") if selected else ""
    return items, ambiguous


def _norm_text(text: str) -> str:
    return _PUNCT_SPACE_RE.sub("", unicodedata.normalize("NFKC", text)).casefold()


def _bigrams(text: str) -> Counter[str]:
    if len(text) < 2:
        return Counter({text: 1}) if text else Counter()
    return Counter(text[index : index + 2] for index in range(len(text) - 1))


def _dice(left: str, right: str) -> float:
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    if len(left) < 2 or len(right) < 2:
        return 1.0 if left == right else 0.0
    a, b = _bigrams(left), _bigrams(right)
    overlap = sum((a & b).values())
    total = sum(a.values()) + sum(b.values())
    return (2.0 * overlap / total) if total else 0.0


@dataclass(frozen=True)
class AlignedSegment:
    ref_local_id: str
    src: str
    confidence: float
    reliable: bool


@dataclass(frozen=True)
class AlignmentResult:
    mapping: Mapping[str, AlignedSegment]
    matched: int
    unreliable: int
    total: int


def original_windows(
    targets: Sequence[Mapping[str, object]], refs: Sequence[Mapping[str, object]], ref_id: str,
) -> dict[str, tuple[str, ...]]:
    """Position is a retrieval hint only. The reviewer must cite a passage from this window."""
    def chapters(rows):
        groups: dict[str, list[str]] = {}
        for row in rows:
            key = str(row["segment_id"])
            groups.setdefault(key.split(":", 1)[0], []).append(key)
        return list(groups.values())

    if not refs:
        return {}
    left, right = chapters(targets), chapters(refs)
    if len(left) != len(right):
        left = [[key for chapter in left for key in chapter]]
        right = [[key for chapter in right for key in chapter]]
    result = {}
    for translated, original in zip(left, right):
        for index, key in enumerate(translated):
            center = int((index + 0.5) * len(original) / len(translated))
            result[key] = tuple(f"{ref_id}/{sid}" for sid in original[max(0, center - 3):center + 4])
    return result


def align_books(
    target_segments: Sequence[BookText | Mapping[str, object]],
    ref_segments: Sequence[BookText | Mapping[str, object]],
) -> AlignmentResult:
    """Aligns target translation segments to bilingual reference segments despite extra frontmatter or split/merge diffs."""

    def _pair(item: BookText | Mapping[str, object]) -> tuple[str, str, str]:
        if isinstance(item, BookText):
            return item.local_id, item.src, item.dst
        return str(item.get("segment_id", "")), str(item.get("src", "")), str(item.get("dst", ""))

    targets = [_pair(item) for item in target_segments]
    refs = [_pair(item) for item in ref_segments]
    if not targets or not refs:
        return AlignmentResult(mapping={}, matched=0, unreliable=len(targets), total=len(targets))

    t_norm = [_norm_text(dst) for _lid, _src, dst in targets]
    r_norm = [_norm_text(dst) for _lid, _src, dst in refs]

    # A corrected line can now match a sentence hundreds of pages later. Choose
    # a longest ordered chain of unique pairs before considering repeated lines.
    left_counts, right_counts = Counter(t_norm), Counter(r_norm)
    unique = {v: i for i, v in enumerate(r_norm) if v and right_counts[v] == 1}
    tails: list[int] = []
    ends: list[int] = []
    previous: dict[int, int] = {}
    for i, value in enumerate(t_norm):
        if left_counts[value] != 1 or value not in unique:
            continue
        j = unique[value]
        slot = bisect_left(tails, j)
        previous[i] = ends[slot - 1] if slot else -1
        if slot == len(tails):
            tails.append(j)
            ends.append(i)
        else:
            tails[slot], ends[slot] = j, i
    anchor_pairs: list[tuple[int, int]] = []
    cursor = ends[-1] if ends else -1
    while cursor != -1:
        anchor_pairs.append((cursor, unique[t_norm[cursor]]))
        cursor = previous[cursor]
    anchor_pairs.reverse()
    result: dict[str, AlignedSegment] = {}
    for t_idx, r_idx in anchor_pairs:
        t_lid = targets[t_idx][0]
        r_lid, r_src, _r_dst = refs[r_idx]
        result[t_lid] = AlignedSegment(ref_local_id=r_lid, src=r_src, confidence=1.0, reliable=True)

    # Pass 2: fill gaps between consecutive anchors with bounded fuzzy 1:1, 1:2 (merged ref), and 2:1 (split target).
    boundaries = [(-1, -1), *anchor_pairs, (len(targets), len(refs))]
    for (t_start, r_start), (t_end, r_end) in zip(boundaries, boundaries[1:]):
        t_indices = list(range(t_start + 1, t_end))
        r_indices = list(range(r_start + 1, r_end))
        if not t_indices:
            continue
        if not r_indices:
            for t_idx in t_indices:
                result[targets[t_idx][0]] = AlignedSegment(ref_local_id="", src="", confidence=0.0, reliable=False)
            continue
        # Bound search window when gap is large (e.g. extra frontmatter at start/end of book).
        # Between equal-sized anchors, a long unchanged neighbour can dominate
        # a merged similarity score and consume the wrong source for a short line.
        balanced = len(t_indices) == len(r_indices)
        r_cursor = r_indices[0]
        t_pos = 0
        while t_pos < len(t_indices):
            t_idx = t_indices[t_pos]
            t_lid = targets[t_idx][0]
            norm_t = t_norm[t_idx]
            if not norm_t:
                result[t_lid] = AlignedSegment(ref_local_id="", src="", confidence=0.0, reliable=False)
                t_pos += 1
                continue

            if balanced:
                r_cursor = r_indices[t_pos]
            window_end = min(r_end, r_cursor + (1 if balanced else 25))
            best_score = 0.0
            best_kind = ""
            best_r = -1

            for r_idx in range(r_cursor, window_end):
                # 1:1 similarity
                score = _dice(norm_t, r_norm[r_idx])
                if score > best_score:
                    best_score, best_kind, best_r = score, "1:1", r_idx
                # 1:2 (target merged two ref segments)
                if r_idx + 1 < window_end and r_norm[r_idx] and r_norm[r_idx + 1]:
                    merged_r = r_norm[r_idx] + r_norm[r_idx + 1]
                    score_12 = _dice(norm_t, merged_r)
                    if score_12 > best_score + 0.05:
                        best_score, best_kind, best_r = score_12, "1:2", r_idx
                # 2:1 (target split one ref segment into two)
                if not balanced and t_pos + 1 < len(t_indices) and t_norm[t_indices[t_pos + 1]]:
                    merged_t = norm_t + t_norm[t_indices[t_pos + 1]]
                    score_21 = _dice(merged_t, r_norm[r_idx])
                    if score_21 > best_score + 0.05:
                        best_score, best_kind, best_r = score_21, "2:1", r_idx

            if best_kind == "1:1" and best_score >= 0.65:
                r_lid, r_src, _ = refs[best_r]
                result[t_lid] = AlignedSegment(ref_local_id=r_lid, src=r_src, confidence=round(best_score, 3), reliable=True)
                r_cursor = best_r + 1
                t_pos += 1
            elif best_kind == "1:2" and best_score >= 0.72:
                r_lid1, r_src1, _ = refs[best_r]
                _r_lid2, r_src2, _ = refs[best_r + 1]
                combined_src = "\n".join(part for part in (r_src1, r_src2) if part)
                result[t_lid] = AlignedSegment(ref_local_id=r_lid1, src=combined_src, confidence=round(best_score, 3), reliable=True)
                r_cursor = best_r + 2
                t_pos += 1
            elif best_kind == "2:1" and best_score >= 0.72:
                r_lid, r_src, _ = refs[best_r]
                result[t_lid] = AlignedSegment(ref_local_id=r_lid, src=r_src, confidence=round(best_score, 3), reliable=True)
                next_t_lid = targets[t_indices[t_pos + 1]][0]
                result[next_t_lid] = AlignedSegment(ref_local_id=r_lid, src=r_src, confidence=round(best_score, 3), reliable=True)
                r_cursor = best_r + 1
                t_pos += 2
            else:
                result[t_lid] = AlignedSegment(ref_local_id="", src="", confidence=round(best_score, 3), reliable=False)
                t_pos += 1

    matched = sum(1 for item in result.values() if item.reliable)
    unreliable = len(targets) - matched
    return AlignmentResult(mapping=result, matched=matched, unreliable=unreliable, total=len(targets))


__all__ = [
    "AlignedSegment",
    "AlignmentResult",
    "VALID_ROLES",
    "align_books",
    "detect_dominant_language",
    "extract_volume",
    "file_sha256",
    "inspect_file_source",
    "normalize_work_name",
    "suggest_workspace_roles",
]
