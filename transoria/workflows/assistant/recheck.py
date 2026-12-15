"""After the user confirms a name, settle the certain places locally and queue only the ambiguous ones for the model."""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from transoria.llm.usage import TokenUsage
from transoria.workflows.assistant.holds import decision_for
from transoria.workflows.assistant.workspace import Segment, Workspace
from transoria.workflows.translation.review import (
    ReviewSuggestion,
    name_count,
    name_in_source,
)

# Failed model attempts before a paragraph leaves the queue, so a refused one cannot loop.
ATTEMPTS = 2


@dataclass(frozen=True)
class RecheckPlan:
    edits: tuple[ReviewSuggestion, ...] = ()
    semantic: tuple[str, ...] = ()
    matched: int = 0


@dataclass(frozen=True)
class RecheckRequest:
    """One model request's view of the queue, read once: what it asks about and the version of each paragraph."""
    ids: tuple[str, ...] = ()
    names: tuple[str, ...] = ()
    sent: Mapping[str, Mapping[str, str]] = field(default_factory=dict)

    def current(self, workspace: Workspace, sid: str) -> bool:
        segment = workspace.get(sid)
        return bool(segment and sid in self.sent and all(
            (decision := _in_force(workspace, segment, term))
            and fingerprint(workspace, segment, decision) == version
            for term, version in self.sent[sid].items()
        ))


def decision_key(decision: Mapping[str, object]) -> tuple[str, str, str]:
    work = "" if decision.get("scope") == "global" else str(decision.get("work") or "").casefold()
    return work, str(decision.get("src") or ""), str(decision.get("dst") or "")


def _version(decision: Mapping[str, object]) -> tuple[str, ...]:
    """What a recheck request is told about the decision; spellings that only choose paragraphs are not part of it."""
    return (*decision_key(decision), str(decision.get("note") or ""))


def verified_olds(decision: Mapping[str, object]) -> list[str]:
    """Spellings the user confirmed belong to this role; nothing else may be rewritten without the model."""
    name = str(decision.get("dst") or "")
    olds = {str(old) for old in decision.get("olds") or () if len(str(old)) > 1 and old != name and name not in old}
    return sorted(olds, key=len, reverse=True)


def _owing(segment: Segment, decision: Mapping[str, object]) -> list[str]:
    """The role's old spellings this paragraph still shows, longest first."""
    term, name = str(decision["src"]), str(decision["dst"])
    # The chosen name already written must not count as an old one inside it.
    rest = segment.dst.replace(name, "\0")
    present = [old for old in verified_olds(decision) if old in rest]
    former = set(decision.get("former") or ())
    if segment.src.strip() and not name_in_source(term, segment.src):
        # Only a name chosen earlier for the word is its translation anywhere; a card's old spelling outside
        # the word's own paragraphs is someone else until shown otherwise, even one the user vouched for.
        present = [old for old in present if old in former]
    return present


def _in_force(workspace: Workspace, segment: Segment, term: str) -> Mapping[str, object] | None:
    info = workspace.books.get(segment.book)
    found = decision_for(workspace.decisions, info.work, term) if info else None
    return found if found and workspace.confirmed_name(segment.book, term) == found["dst"] else None


def plan_recheck(
    workspace: Workspace, decision: Mapping[str, object], segment_ids: Collection[str] | None = None,
) -> RecheckPlan:
    """``workspace.decisions`` must already hold the decision; books it does not govern are left alone."""
    term, name = str(decision["src"]), str(decision["dst"])
    former = set(decision.get("former") or ())
    edits: list[ReviewSuggestion] = []
    semantic: list[str] = []
    matched = 0
    for segment in workspace.segments:
        if segment_ids is not None and segment.segment_id not in segment_ids:
            continue
        found = _in_force(workspace, segment, term)
        if found is None or _version(found) != _version(decision):
            continue
        present = _owing(segment, decision)
        if not present:
            matched += name in segment.dst
        elif present[0] in former and certain_rename(workspace, segment, term, name, present):
            # A card's old spelling, vouched for or not, may still be someone the records do not list: the model checks.
            old = present[0]
            edits.append(ReviewSuggestion(
                segment_id=segment.segment_id, original_dst=segment.dst, suggested_dst=segment.dst.replace(old, name),
                issue="name", reason=f"按已确认的译名统一：{term} → {name}", group=f"{old} → {name}",
                term=term, term_to=name, quotes=(old,),
            ))
        else:
            semantic.append(segment.segment_id)
    return RecheckPlan(tuple(edits), tuple(semantic), matched)


def _whole_mention(term: str, source: str) -> bool:
    # A substring is a search hit, not proof of identity. Allow a complete Korean case
    # particle, but never a prefix of a longer word. Other forms need context.
    suffix = r"(?:[이가은는을를의와과도만]|에게|한테|에서|으로|로)?" if re.search("[가-힣]$", term) else ""
    return bool(re.search(r"(?<!\w)" + re.escape(term) + suffix + r"(?!\w)", source))


def certain_rename(workspace: Workspace, segment: Segment, term: str, name: str, present: Sequence[str]) -> bool:
    """One aligned mention of one person, and no other known name the old spelling could belong to."""
    old = present[0]
    if (len(present) != 1 or name in segment.dst or not segment.src.strip() or not segment.alignment_reliable
            or segment.dst.count(old) != 1 or name_count(term, segment.src) != 1
            or not _whole_mention(term, segment.src)):
        return False
    info = workspace.books[segment.book]
    glossary = workspace.glossary_for(segment.book)
    others = [*info.core_names, *((entry.src, entry.dst) for entry in (glossary.match(segment.src) if glossary else ()))]
    others += [(str(d.get("src") or ""), choice) for d in workspace.decisions
               if (choice := workspace.confirmed_name(segment.book, str(d.get("src") or "")))]
    for src, dst in others:
        if src == term or not name_in_source(src, segment.src):
            continue
        # A longer source word, or another name written with the old form, may be someone else.
        if term in src or old in dst:
            return False
    return True


def fingerprint(workspace: Workspace, segment: Segment, decision: Mapping[str, object]) -> str:
    """What a judgment depended on: the paragraph, its neighbouring source and the decision version."""
    position = workspace.position[segment.segment_id]
    near = [workspace.segments[i].src for i in (position - 1, position + 1)
            if 0 <= i < len(workspace.segments) and workspace.segments[i].book == segment.book]
    data = [segment.book, segment.segment_id, segment.src, segment.dst, near, *map(str, _version(decision))]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()[:24]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Rechecks:
    """Paragraphs a newer name decision needs the model to judge again, kept apart from the job's coverage.

    ``pending`` maps a paragraph to source words only; the decision each one is judged against is read
    when its request starts, so a decision changed meanwhile is never sent under the old name.
    """

    def __init__(self, path: Path, lock: threading.Lock,
                 covered: Callable[[], Collection[tuple[str, str, str]]] = lambda: ()) -> None:
        self.path = path
        self.lock = lock
        # (paragraph, source word, name) already carrying a pending edit: the user decides those, not the model.
        self.covered = covered

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data = data if isinstance(data, dict) else {}
        for name, empty in (("pending", {}), ("attempts", {}), ("done", []), ("triggers", []), ("runs", []),
                            ("dropped", 0)):
            if not isinstance(data.get(name), type(empty)):
                data[name] = empty
        data["pending"] = {sid: [w for w in words if isinstance(w, str)]
                           for sid, words in data["pending"].items() if isinstance(words, list)}
        return data

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def decide(
        self, workspace: Workspace, decision: Mapping[str, object], reviewed: Collection[str],
    ) -> tuple[RecheckPlan, int]:
        """Plan the whole book for a new decision; only already reviewed ambiguous paragraphs are queued."""
        plan = plan_recheck(workspace, decision)
        covered = set(self.covered())
        with self.lock:
            data = self._load()
            queued = self._enqueue(data, workspace, str(decision["src"]), [sid for sid in plan.semantic if sid in reviewed],
                                   covered)
            data["triggers"].append({
                "at": _now(), "decision": f"{decision['src']} → {decision['dst']}", "work": decision_key(decision)[0],
                "edits": len(plan.edits), "matched": plan.matched, "queued": queued,
                "deferred": len(plan.semantic) - queued,
            })
            self._save(data)
        return plan, queued

    def follow(self, workspace: Workspace, ids: Collection[str], launched: Sequence[Mapping[str, object]]) -> int:
        """Queue paragraphs whose review started before a decision that now applies to them."""
        before = {_version(d) for d in launched}
        fresh = [d for d in workspace.decisions if _version(d) not in before and d.get("src")]
        if not fresh:
            return 0
        covered = set(self.covered())
        with self.lock:
            data = self._load()
            queued = sum(self._enqueue(data, workspace, str(d["src"]), plan_recheck(workspace, d, ids).semantic, covered)
                         for d in fresh)
            if queued:
                self._save(data)
        return queued

    def _enqueue(self, data: dict, workspace: Workspace, term: str, ids: Iterable[str],
                 covered: Collection[tuple[str, str, str]]) -> int:
        queued = 0
        done = set(data["done"])
        for sid in ids:
            if not self._owed(workspace, sid, [term], covered):
                continue
            segment = workspace.get(sid)
            found = _in_force(workspace, segment, term)
            if fingerprint(workspace, segment, found) in done:
                continue
            # Counted even if already waiting: the count is what waits on this decision, not what is new.
            words = data["pending"].get(sid, [])
            data["pending"][sid] = words if term in words else [*words, term]
            queued += 1
        return queued

    @staticmethod
    def _owed(workspace: Workspace, sid: str, words: Iterable[str],
              covered: Collection[tuple[str, str, str]]) -> dict[str, Mapping[str, object]]:
        segment = workspace.get(sid)
        owed = {}
        for term in words:
            found = _in_force(workspace, segment, term) if segment else None
            if found and (sid, term, found["dst"]) not in covered and _owing(segment, found):
                owed[term] = found
        return owed

    def take(self, workspace: Workspace, scope: Collection[str]) -> tuple[str, ...]:
        """Queued paragraphs in ``scope`` that still owe a judgment; the rest leave the queue."""
        covered = set(self.covered())
        with self.lock:
            data = self._load()
            for sid, words in list(data["pending"].items()):
                if owed := self._owed(workspace, sid, words, covered):
                    data["pending"][sid] = list(owed)
                else:
                    del data["pending"][sid]
                    data["attempts"].pop(sid, None)
            self._save(data)
        order = workspace.position
        return tuple(sorted((sid for sid in data["pending"] if sid in scope), key=lambda sid: order.get(sid, 0)))

    def request(self, workspace: Workspace, ids: Sequence[str]) -> RecheckRequest:
        """Read once per model request, after ``workspace`` is refreshed, so its focus matches its brief."""
        covered = set(self.covered())
        with self.lock:
            data = self._load()
        sent: dict[str, dict[str, str]] = {}
        names: dict[str, None] = {}
        for sid in ids:
            owed = self._owed(workspace, sid, data["pending"].get(sid, ()), covered)
            if owed:
                segment = workspace.get(sid)
                sent[sid] = {term: fingerprint(workspace, segment, found) for term, found in owed.items()}
                names.update(dict.fromkeys(f"{term} → {found['dst']}" for term, found in owed.items()))
        return RecheckRequest(tuple(sid for sid in ids if sid in sent), tuple(names), sent)

    def settle(self, workspace: Workspace, request: RecheckRequest, sent: Collection[str], checked: Collection[str],
               usage: TokenUsage) -> None:
        """Record a request's judgments at once; one made against a since changed version stays queued."""
        with self.lock:
            data = self._load()
            done = set(data["done"])
            for sid in checked:
                segment = workspace.get(sid)
                words = data["pending"].get(sid, [])
                for term, version in request.sent.get(sid, {}).items():
                    found = _in_force(workspace, segment, term) if segment else None
                    if found is None or fingerprint(workspace, segment, found) != version:
                        continue
                    if version not in done:
                        data["done"].append(version)
                        done.add(version)
                    words = [word for word in words if word != term]
                if words:
                    data["pending"][sid] = words
                else:
                    data["pending"].pop(sid, None)
                    data["attempts"].pop(sid, None)
            data["runs"].append({"at": _now(), "decisions": list(request.names), "segments": len(sent),
                                 "checked": len(set(checked) & set(request.sent)), **usage.to_dict()})
            self._save(data)

    def give_up(self, workspace: Workspace, sent: Mapping[str, Mapping[str, str]]) -> None:
        """Charge once per sent version still pending after the run, never an unsent or superseding decision."""
        covered = set(self.covered())
        with self.lock:
            data = self._load()
            for sid, versions in sent.items():
                if sid not in data["pending"]:
                    continue
                owed = self._owed(workspace, sid, data["pending"][sid], covered)
                previous = data["attempts"].pop(sid, {})
                # Old caches counted by paragraph, with no way to verify which version failed.
                counts = previous if isinstance(previous, dict) else {}
                remaining = []
                for term, decision in owed.items():
                    version = fingerprint(workspace, workspace.get(sid), decision)
                    count = counts.get(version, 0) + int(versions.get(term) == version)
                    if count >= ATTEMPTS:
                        continue
                    remaining.append(term)
                    if count:
                        data["attempts"].setdefault(sid, {})[version] = count
                if remaining:
                    data["pending"][sid] = remaining
                else:
                    del data["pending"][sid]
                    data["dropped"] += int(bool(owed))
            self._save(data)

    def pending(self) -> tuple[str, ...]:
        with self.lock:
            return tuple(self._load()["pending"])

    def waiting(self, scope: Collection[str]) -> int:
        with self.lock:
            return sum(1 for sid in self._load()["pending"] if sid in scope)


__all__ = ["RecheckPlan", "RecheckRequest", "Rechecks", "decision_key", "fingerprint", "plan_recheck", "verified_olds"]
