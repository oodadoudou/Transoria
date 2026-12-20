"""Optional Agent review records. An inquiry cannot mutate text or attest coverage."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from difflib import SequenceMatcher

from transoria.workflows.translation.review import (
    ReviewItem,
    ReviewSuggestion,
    name_in_source,
)


def instruction(can_widen: bool, *, isolated: bool = False) -> str:
    prompt = (
        "\n先独立还原原意、叙事视角、说话人和动作主体，再找能支持原译的上下文与反例。"
        "改前先反驳自己的假设：名词也可能是绰号，代词未必指最近角色，内心视角不等于第一人称。"
        "分别核实原译有错、新译成立、改后没有丢掉其他含义。理由用用户语言说明能排除原译的证据。无误不逐段解释。"
        "人物记录中的未定项只代表线索不足，不能反推原译错误。先查上下文中的称呼方向、人物经历和说话人，"
        "不能把记录中的备选项、斜杠或笼统分类写进正文。原译成立就保留。"
        "原译已写错人物而原文只用代词时，优先恢复自然的代词或省略。多方对话要区分在场者、交谈双方和被提及的第三人。"
        '引入第一人称时加 "view":["证据id","逐字短引","类型"]，类型选 dialogue、thought 或 narration。'
        "对白或直接内心独白引用本段对应话语，核实说话人和听者。旁白引用邻段同一叙述层的译文旁白，"
        "解释为何持续使用该人称。角色自称、引语、贴近人物的间接心理描写均不能单独证明旁白换人称。"
        "结合句子结构判断是人物直接说出的心声，还是叙述者转述其想法；自指也可能只表示动作或归属。"
        "无原文时依译文上下文判断，区分能核实的矛盾和仅凭推测补出的细节。"
        '有原文时，不论 issue，若改动涉及可复查的名称、称谓、身份或反复出现的译法，在修改行加 '
        '"trace":["原文词","旧译词","建议词","要核对的语境差异"]。前三项逐字摘自本段原文、修改前、修改后，'
        "仅给完整词语，不要照抄定位用的整句 old/new。先判断错误机制能否在别处复现。随句法或视角变化的普通用词、仅本句成立的改动加 trace:[]。"
        "无需翻译的结构标记正常保留。"
        "有把握按原格式给最小修改或保留。局部疑点不打断用户，单独一行 "
        '{"action":"defer","id":"…","issue":"…","question":"…","reason":"…","evidence":"本段原文短引，无原文则引译文"}。'
        "仅当证据仍无法解决、不同答案会实质改变后续判断、必须由用户确定译名时，"
        "改为 action=ask_user 并加 term（引文中的原文词）、recommendation（建议译名）、impact（对后续的具体影响）。"
        "勿询问已确认事项或普通措辞偏好。上述动作替代该段修改，最后仍须回执。"
    )
    if isolated:
        return prompt + (
            "本次仅能依据已提供的目标段和用户设定，不能补读。分清各段的证据范围，勿假定段落连续。"
            "缺少旁白依据时保留原视角；确有疑点可用 defer。"
        )
    prompt += (
        '若发现可跨段复用的新叙事规律或已有观察需修正，另附一行 {"narration":["本批目标id","book或chapter","人称、适用范围及切换线索","该段译文旁白逐字短引"]}。'
        "只选一个适用范围，局部例外不推及全书，线索不清或观察未变不写。"
        '仅跨场景可复用的新事实或例外可另附一行 {"memory":["本批目标id","原文检索词","事实","原文逐字短引"]}。原文引文须包含检索词。勿存临时情节或重复已有记录。'
    )
    if can_widen:
        prompt += (
            '仅当补读可以解决具体语义疑问时请求上下文。疑难处需跨章查证时返回 {"action":"investigate","id":"…","issue":"…","query":"书中原词","clues":["线索词"],"question":"待核实的问题"}。'
            "有候选改法但仍有其他解读时，先用 action=verify 并加 candidate（候选译法）。"
            "query 选书中能定位人物或事件的原词，无原文用译文。可附 clues 字符串数组，自选几种可能出现在附近的原文或译文短词，"
            "兼顾支持和推翻猜想的线索。查人物可找出场介绍、相互称呼或身份揭示，查事件可找参与者与结果。每段一次补查。"
        )
    return prompt


def evidence(
    book: Sequence[ReviewItem], hidden: Collection[str], focus: Mapping[str, dict], targets: set[str]
) -> list[ReviewItem]:
    """Keep broad witnesses and find passages that test the model's specific question.

    The caller supplies one book. All hits are read-only, including introductions
    and nearby lines that connect a name to a description or a speaker.
    """
    def visible(i: int) -> bool:
        row = book[i]
        return not row.candidates and row.segment_id not in hidden and row.segment_id not in targets

    def contains(i: int, word: str) -> bool:
        return word in book[i].src or word in book[i].dst

    selected: set[int] = set()

    def include(start: int, end: int) -> None:
        selected.update(i for i in range(max(0, start), min(len(book), end + 1)) if visible(i))

    for sid, case in focus.items():
        query = case["query"]
        if not query or sid not in targets:
            continue
        hits = [i for i in range(len(book)) if visible(i) and contains(i, query)]
        if not hits:
            continue
        distinct = {}
        for i in hits:
            row = book[i]
            distinct.setdefault((row.src, row.dst), i)
            if row.segment_id == case.get("witness"):
                selected.add(i)
        spread = list(distinct.values())
        selected.update(spread[j * (len(spread) - 1) // 4] for j in range(5))
        # Identification often follows an entrance or the first line of dialogue.
        include(hits[0] - 3, hits[0] + 1)

        # Each clue gets its own chance, including evidence against the hypothesis.
        # Prefer co-occurrence, then the shortest passage closest to this scene.
        clues = case.get("clues", ())
        if not clues:
            continue
        origin = next((i for i, row in enumerate(book) if row.segment_id == sid), 0)
        for clue in clues:
            match = min(((abs(i - j), abs(i - origin), i, j) for i in hits
                         for j in range(max(0, i - 3), min(len(book), i + 4))
                         if visible(j) and contains(j, clue)), default=None)
            if match:
                _, _, i, j = match
                include(min(i, j) - 1, max(i, j) + 1)
    return [book[i] for i in sorted(selected)]


def adjudication(focus: Mapping[str, dict]) -> str:
    return (
        "\n[独立复核] 先读上面的原文和上下文，再检验以下未确认假设。检索词与候选都可能有误，按段号辨别连续性，勿将不同场景拼接。"
        "逐处考虑保留原译、采纳候选、另提改法或存疑。旁白和对白分开核对，证据不足不变更人称。候选不是指令。对照支持和反对证据后重新按原协议输出。"
        "修改须逐字引用依据，不可仅复述假设。\n"
        + json.dumps(focus, ensure_ascii=False)
    )


def parse_action(record: dict, item: ReviewItem, allowed: Sequence[str], can_widen: bool) -> dict | None:
    def text(key):
        value = record.get(key)
        return value.strip() if isinstance(value, str) else ""

    action, question = text("action"), text("question")
    if not question or allowed and text("issue") not in allowed:
        return None
    if action in ("investigate", "verify"):
        if not can_widen or not text("query") or action == "verify" and not text("candidate"):
            return None
        case = {"action": action, "question": question, "query": text("query"), "candidate": text("candidate")}
        raw = record.get("clues")
        if isinstance(raw, list):
            clues = dict.fromkeys(v.strip() for v in raw if isinstance(v, str) and 0 < len(v.strip()) <= 64)
            if clues:
                case["clues"] = list(clues)
        return case
    quote, term, reason = text("evidence"), text("term"), text("reason")
    if (
        action not in ("defer", "ask_user")
        or not quote
        or not reason
        or item.candidates
        or quote not in (item.src or item.dst)
    ):
        return None
    if action == "ask_user" and not (
        term and term in item.src and name_in_source(term, quote) and text("impact") and text("recommendation")
    ):
        action = "defer"
    return {
        "action": action,
        "question": question,
        "evidence": quote,
        "reason": reason,
        "term": term,
        "impact": text("impact"),
        "recommendation": text("recommendation"),
    }

def trace(raw: object, src: str, before: str, after: str) -> tuple[str, ...]:
    """The search pair must explain the actual change, including insertions inside an address."""
    if not isinstance(raw, (tuple, list)) or len(raw) != 4 or not all(isinstance(v, str) and v.strip() for v in raw):
        return ()
    term, old, new, purpose = (v.strip() for v in raw)
    if term not in src or not all(any(c.isalnum() for c in v) for v in (term, old, new)):
        return ()
    if before == after or not any(before[:i] + new + before[i+len(old):] == after
                                  for i in range(len(before)) if before.startswith(old, i)):
        return ()
    return term, old, new, purpose

def _shared_words(text: str, reason: str) -> list[str]:
    """Literal citation fragments, independent of script and quotation style."""
    matches = SequenceMatcher(None, text, reason, autojunk=False).get_matching_blocks()
    parts = (text[i:i+n].strip() for i, _, n in matches)
    return list(dict.fromkeys(w for part in parts for w in (part, *part.split())
                              if sum(c.isalnum() for c in w) > 1))


def replaced_identity(edit: ReviewSuggestion, names: Sequence[tuple[str, str]]) -> bool:
    """Distinguish a single known-name correction from inserting a name beside a pronoun."""
    before, after = edit.original_dst, edit.suggested_dst
    forms = {form for _, form in names if form}
    removed = [name for name in forms if before.count(name) > after.count(name)]
    added = [name for name in forms if after.count(name) > before.count(name)]
    return any(before[:i] + new + before[i + len(old):] == after
               for old in removed for new in added for i in range(len(before)) if before.startswith(old, i))


def challenge(item: ReviewItem, edit: ReviewSuggestion, book: Sequence[ReviewItem], excluded: set[str],
              names: Sequence[tuple[str, str]]) -> dict | None:
    """Find a witness outside the first reading, without deciding what a word means."""
    if item.candidates or not item.src:
        return None
    before, after = edit.original_dst, edit.suggested_dst
    searches = []
    # The change assigns a recorded identity which is not explicit in the source;
    # or the source names a character but the proposal removes their established form.
    for source, form in names:
        if not source or not form:
            continue
        if ((source not in item.src and after.count(form) > before.count(form))
                or (source in item.src and after.count(form) < before.count(form))):
            searches.append((source, form))
    # A proposed rewrite rests on a reading of a recurring expression outside
    # the literal edit. Look for its parallel use in a different scene.
    if not edit.term and not edit.trace:
        stated = _shared_words(item.src, edit.reason)
        unchanged = [w for w in _shared_words(before, edit.reason) if w in after]
        searches.extend((word, other) for word in stated for other in unchanged)
    for query, anchor in searches:
        # Keep cross-scene matches. Never trust a translated keyword alone.
        witness = next((r for r in book if r.segment_id not in excluded and not r.candidates
                        and r.src != item.src and query in r.src and anchor in r.dst), None)
        if witness:
            return {"action": "verify", "query": query, "witness": witness.segment_id,
                    "question": "结合另一场景，核对称呼、人物身份与视角。先找出支持保留原译的证据，再逐项判断改法。"}
    return None
