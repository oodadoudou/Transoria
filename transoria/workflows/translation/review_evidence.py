"""Local evidence for high-risk changes. Never learn character facts from proposed edits."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from os.path import commonprefix


@dataclass(frozen=True)
class CharacterFact:
    name: str
    pronoun: str
    evidence: str


# Only direct identifications. Proximity to a gendered noun is not an identification.
_IDENTIFICATION = re.compile(
    r"(?<![가-힣])([가-힣]{2,5}?)(?:이?라는|이?란) (남자|여자)(?=[은는이가을를의에와도였]|[^가-힣]|$)"
)
# Require the grammatical subject to recur elsewhere. Metaphors, vocatives and
# isolated descriptions (including nicknames and occupations) do not identify a person.
_DIRECT = re.compile(r"(?<![가-힣])([가-힣]{2,5}?)(?:은|는|이|가) (?:한 )?(남자|여자|사내)(?:다|였다|이었다|입니다)(?=[.!?。…\s”]|$)")
_LIFETIME = re.compile(
    r"(?<![가-힣])(사내|남자|여자)로 (?:[가-힣0-9]{1,5} )?(?:평생을?|일생을?|년을?) 살아온 ([가-힣]{2,5}?)[이가은는](?![가-힣])"
)
_NAMED_ADDRESS = re.compile(r"(?<![가-힣])([가-힣]{2,5}?)\s*씨(?=[은는이가을를의에와도]|[^가-힣]|$)")
_TITLES = re.compile("先生|小姐|女士|夫人")
_KOREAN_PRONOUN = re.compile(r"(?<![가-힣])(?:그녀(?:는|가|를|의|에게|도|와)?|그(?:는|가|를|의|에게|도|와))(?![가-힣])")
_ZH_PRONOUN = re.compile("[他她它祂]")
_SUBJECT = re.compile(r"(?<![가-힣])([가-힣]{2,5})[이가은는](?![가-힣])")
ROLE_RADIUS = 12


def confirmed_facts(rows: Iterable[dict[str, str]]) -> tuple[CharacterFact, ...]:
    # Only explicit, user-confirmed attributes. Never derive gender from a relationship's other party.
    tags = {"男": "他", "男性": "他", "男主": "他", "男主角": "他", "남자": "他", "male": "他",
            "女": "她", "女性": "她", "女主": "她", "女主角": "她", "여자": "她", "female": "她"}
    return tuple(CharacterFact(name, tags[row["relation"].lower()], row["relation"])
                 for row in rows if row["kind"] == "person" and row["relation"].lower() in tags
                 for name in (row["name"], row["translation"]) if name)


def source_facts(lines: Iterable[str]) -> tuple[CharacterFact, ...]:
    facts = {}
    subjects: dict[str, set[int]] = {}
    for index, line in enumerate(lines):
        for name in _SUBJECT.findall(line):
            subjects.setdefault(name, set()).add(index)
        for pattern in (_IDENTIFICATION, _DIRECT, _LIFETIME):
            for match in pattern.finditer(line):
                name, word = match.groups()
                if pattern is _LIFETIME:
                    name, word = word, name
                pronoun = "她" if word == "여자" else "他"
                facts.setdefault((name, pronoun), (index, CharacterFact(name, pronoun, match.group())))
    return tuple(fact for index, fact in facts.values() if subjects.get(fact.name, set()) - {index})


def changed_title_gender(before: str, after: str, src: str) -> set[str]:
    def genders(text: str) -> list[str]:
        return ["他" if title == "先生" else "她" for title in _TITLES.findall(text)]
    old, new = genders(before), genders(after)
    if len(old) == len(new):
        return {b for a, b in zip(old, new) if a != b}
    # Adding a gendered title to a neutral Korean form of address also requires evidence.
    neutral = _NAMED_ADDRESS.search(src)
    return {p for p in new if new.count(p) > old.count(p) and (neutral or ("她" if p == "他" else "他") in old)}


def unverified_deletion(before: str, after: str, src: str, reason: str) -> bool:
    """A claim of absent material cannot be grounded by stitching disjoint quotations together."""
    if not src or len(before) <= len(after):
        return False
    if not re.search(r"没有|没写|未(?:写|提|说|出现)|并无|原文(?:只|无|不)|增译|擅自|多译|多余|added|absent", reason, re.IGNORECASE):
        return False
    if not re.search("[가-힣]", src):
        return False
    quotes = re.findall(r"""[「『“‘"]([^」』”’"\n]+)[」』”’"]""", reason)
    quoted = [q for q in quotes if re.search("[가-힣]", q)]
    def clean(text: str) -> str:
        return "".join(c for c in text if c.isalnum())
    if quoted:
        return any(clean(q) not in clean(src) for q in quoted)
    return len(clean(before)) - len(clean(after)) >= 4


def pronoun_swaps(before: str, after: str) -> set[str]:
    """Compare actual edits, including repeated replacements and edits under other labels."""
    old, new = (_ZH_PRONOUN.findall(text) for text in (before, after))
    if not old or not new:
        return set()
    if len(old) == len(new):
        return {b for a, b in zip(old, new) if a != b}
    # A second insertion or removal must not disguise a substitution.
    if any(old.count(c) > new.count(c) for c in set(old)):
        return {c for c in new if new.count(c) > old.count(c)}
    return set()


def role_change(before: str, after: str) -> bool:
    """Flag a change of voice or an individual replaced with a group, not a verdict on either reading."""
    passive = r"被(?![子单套褥窝面])"
    if len(re.findall(passive, before)) != len(re.findall(passive, after)):
        return True
    group = r"其他[一-龥]{1,5}?都|大家|众人|[他她]们"
    return len(re.findall(group, after)) > len(re.findall(group, before))


def role_evidence(src: str, reason: str, context: Sequence[str]) -> bool:
    for quote in re.findall(r"""[「『“‘"]([^」』”’"\n]+)[」』”’"]""", reason):
        if sum(c.isalnum() for c in quote) < 4:
            continue
        if quote in src:
            # A single explicit subject, object and predicate can stand on their own.
            if re.fullmatch(r"[가-힣]+[이가]\s+[가-힣]+[을를]\s+[가-힣]+다[.!?]?", quote):
                return True
            continue
        # A real but unrelated quote (e.g. weather in the next scene) isn't corroboration.
        if any(quote in line for line in context) and any(
            pair in src for pair in re.findall(r"(?=([^\W\d_]{2}))", quote)
        ):
            return True
    return False


def unsupported_gender(before: str, after: str, src: str, reason: str, facts: Sequence[CharacterFact],
                       *, issue: str = "") -> bool:
    # Removing a pronoun on gender grounds still requires identifying its referent.
    if (len(before) > len(after) and len(re.findall("(?<!其)[他她]", before)) > len(re.findall("(?<!其)[他她]", after))
            and (issue == "gender" or re.search(r"性别|[男女][性主子人]|代词|gender|pronoun", reason, re.IGNORECASE))):
        return True
    titles = changed_title_gender(before, after, src)
    if re.search(r"性别|[男女][性子人]|\b(?:male|female)\b", reason, re.IGNORECASE):
        titles.update("他" if title == "先生" else "她" for title in _TITLES.findall(after)
                      if after.count(title) > before.count(title))
    wanted = (pronoun_swaps(before, after) & {"他", "她"}) | titles
    if not wanted:
        return False
    # A name must occur in this passage and be identified by the reviewer. Conflicts require a human.
    present = [fact for fact in facts if (
        re.search(r"(?<![가-힣])" + re.escape(fact.name) + r"(?=[은는이가을를의에와도]|[^가-힣]|$)", src)
        or fact.name in before
    )]
    known = {fact.pronoun for fact in present if fact.name in reason}
    if titles:
        # Neither the speaker nor a bystander can supply the gender of an unknown addressee.
        addressed = set(_NAMED_ADDRESS.findall(src))
        identified = {fact.name for fact in present if fact.name in reason}
        return (known != wanted or len(wanted) != 1 or any(fact.pronoun not in wanted for fact in present)
                or not addressed.issubset(identified))
    explicit = ["她" if p.startswith("그녀") else "他" for p in _KOREAN_PRONOUN.findall(src)]
    if known or explicit:
        if known.union(explicit) != wanted or len(wanted) != 1:
            return True
        # A pronoun already accounted for cannot by itself identify a second person.
        return not known and _ZH_PRONOUN.findall(after).count(explicit[0]) > len(explicit)
    return bool(re.search("[가-힣]", src))


def removes_passage(before: str, after: str) -> bool:
    """Check the final text, so full-paragraph replies and padded fragments get the same protection."""
    if not after.strip():
        return True
    # Reordering a phrase often looks like a deletion and insertion. Count net loss as well.
    old, new = ("".join(c for c in text if c.isalnum()) for text in (before, after))
    loss = len(old) - len(new)
    if loss <= 0:
        return False
    if loss >= 4:
        # A copy must be adjacent, and the rest of the text must be unchanged.
        end = len(commonprefix([old, new]))
        if end >= loss and old[end - loss:end] == old[end:end + loss] and old[end + loss:] == new[end:]:
            return False
    for op, i, j, a, b in SequenceMatcher(None, before, after).get_opcodes():
        if op not in {"delete", "replace"} or any(c.isalnum() for c in after[a:b]):
            continue
        removed = before[i:j]
        size = sum(c.isalnum() for c in removed)
        if not size:
            continue
        if loss >= 8 and size >= 8:
            return True
        if size > loss:
            continue
        if (i == 0 or before[i - 1] in "。！？!?\n“「") and (
                j == len(before) or before[j] in "。！？!?\n”」" or removed[-1] in "。！？!?\n"):
            return True
    return False
