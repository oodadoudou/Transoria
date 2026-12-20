"""Recorded facts about characters, and structural checks on an edit. What the text means is the reviewer's judgement."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from os.path import commonprefix

CAST_GUIDANCE = (
    "记录前判断：离开当前场景，这条事实还能帮助后文辨别身份、称谓、指代或人物关系吗？"
    "只记录有直接证据且值得跨场景复用的新事实，标注 scope=book。一次明确揭示也可成立。"
    "动作、请求和当下感受只用于本次判断；若揭示了稳定关系，提炼关系本身，注明必要的时间范围。"
    "判断称呼是否随说话人、场景而变；可指不同对象时不录为别名或独立人物。长期的称呼习惯可在有双方姓名和原句时记为谁称谁什么，不能据此推断血缘。"
    "关系只记录确知的部分，未核定的属性不列备选项。引文必须保留证明关系的关键措辞，不能只截双方姓名。"
    "核对谁称呼谁、关系方向及原句依据，不能只凭同段出现。已有关系换说法或换语言不重复记，保留独立关系和真实矛盾。"
)


@dataclass(frozen=True)
class CharacterFact:
    # Every name the record gives this person, in either language.
    names: tuple[str, ...]
    pronoun: str
    evidence: str


_TITLES = {"先生": "他", "小姐": "她", "女士": "她", "夫人": "她"}
_TITLE = re.compile("|".join(_TITLES))
_ZH_PRONOUN = re.compile("[他她它祂]")
_PERSON = re.compile("自己|[我你您他她它祂咱]们?")


def person_shift(before: str, after: str) -> bool:
    """Signals for an evidence check, never a decision about who narrates."""
    # A name or an implicit subject can change to first person too.
    return after.count("我") > before.count("我")


def added_beside_pronoun(before: str, after: str, name: str) -> bool:
    """Find a new mention even when a reflexive survives a reordered clause."""
    if not name or _PERSON.fullmatch(name) or not _PERSON.search(before):
        return False
    return any(name in text and _PERSON.search(text.replace(name, "")) and text not in before
               for text in re.split(r"[。！？!?\n]", after))


_GENDERS = {"男": "他", "男性": "他", "男主": "他", "男主角": "他", "남자": "他", "male": "他",
            "女": "她", "女性": "她", "女主": "她", "女主角": "她", "여자": "她", "female": "她"}


def recorded_gender(relation: str) -> str:
    """The pronoun a relation stands for when it states a gender, as the relation table writes it."""
    return _GENDERS.get(relation.lower(), "")


def recorded_names(row: Mapping[str, object]) -> tuple[str, ...]:
    return tuple(filter(None, (row["name"], row["translation"], *row.get("aliases", ()))))


def character_facts(rows: Iterable[Mapping[str, object]]) -> tuple[CharacterFact, ...]:
    # Only an explicit attribute. Never derive gender from a relationship's other party.
    return tuple(CharacterFact(recorded_names(row), pronoun, row["relation"])
                 for row in rows if row["kind"] == "person" and (pronoun := recorded_gender(row["relation"])))


def mentions(text: str, names: Iterable[str], others: Iterable[str] = ()) -> bool:
    """Whether ``text`` names someone, not merely a longer name of somebody else that contains theirs."""
    own = set(names)
    for other in sorted({other for other in others if other not in own and any(name in other for name in own)}, key=len, reverse=True):
        text = text.replace(other, " ")
    return any(name in text for name in own)


def contradicted(
    facts: Sequence[CharacterFact], before: str, after: str, src: str, reason: str, who: str = "",
) -> list[CharacterFact]:
    """The recorded genders an edit overrules. ``who`` is the person the edit says it is about.

    Unless that is exactly a recorded name, the reason is read as well. A gender it claims of nobody
    by name is taken to be about the one person the source names, when ``who`` is not given."""
    added = {pronoun for pronoun in "他她" if after.count(pronoun) > before.count(pronoun)}
    if not (added or _TITLE.search(after) or pronoun_swaps(before, after)):
        return []
    # A longer name is someone else only when it has a gender of its own; otherwise it may be the full name.
    others = {name for fact in facts for name in fact.names}
    who = "".join(who.split())
    exact = [fact for fact in facts if who in ("".join(name.split()) for name in fact.names)]
    about = exact or [fact for fact in facts if mentions(who, fact.names, others)
                      or len(who) >= 2 and any(who in name for name in fact.names)]
    held = [fact for fact in about if added and fact.pronoun not in added
            or contradicts(fact, before, after, fact.names[0], fact.names[0])]
    if exact:
        return held
    present = [fact for fact in facts if mentions(src, fact.names, others)]
    if (not who and len({fact.names[0] for fact in present}) == 1
            and any(word in reason.lower() for word in (*_GENDERS, "他", "她"))
            and not any(mentions(reason, fact.names, others) for fact in facts)):
        reason = f"{reason} {present[0].names[0]}"
    return [fact for fact in facts if fact in held or contradicts(fact, before, after, src, reason, others)]


def contradicts(
    fact: CharacterFact, before: str, after: str, src: str, reason: str, others: Iterable[str] = (),
) -> bool:
    """Whether an edit gives a person the gender their record rules out."""
    if any(gender != fact.pronoun and after.count(name + title) > before.count(name + title)
           for name in fact.names for title, gender in _TITLES.items()):
        return True
    old, new = ([_TITLES[title] for title in _TITLE.findall(text)] for text in (before, after))
    wanted = {b for a, b in zip(old, new) if a != b} if len(old) == len(new) else set()
    wanted |= pronoun_swaps(before, after) & {"他", "她"}
    return (bool(wanted) and fact.pronoun not in wanted and mentions(reason, fact.names, others)
            and (mentions(src, fact.names, others) or mentions(before, fact.names, others)))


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


def pronoun_replacements(before: str, after: str) -> Iterable[tuple[str, str]]:
    """Compare the changed spans, including edits padded with surrounding text."""
    for op, i, j, k, end in SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if op != "replace":
            continue
        old = before[i:j].strip()
        new = after[k:end].strip()
        if _PERSON.fullmatch(new):
            continue
        if _PERSON.fullmatch(old):
            yield old, new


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
