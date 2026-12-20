"""Optional Agent review records. An inquiry cannot mutate text or attest coverage."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence

from transoria.workflows.translation.review import ReviewItem, name_in_source


def instruction(can_widen: bool) -> str:
    prompt = (
        "\n先独立还原原意、叙事视角、说话人和动作主体，再找能支持原译的上下文与反例。"
        "原译有误与改法成立分别举证，不从邻句错误推断本句也错。无误不逐段解释。"
        "有把握按原格式给最小修改或保留。局部疑点不打断用户，单独一行 "
        '{"action":"defer","id":"…","issue":"…","question":"…","reason":"…","evidence":"本段原文短引"}。'
        "仅当证据仍无法解决、不同答案会实质改变后续判断、必须由用户确定译名时，"
        "改为 action=ask_user 并加 term（引文中的原文词）、recommendation（建议译名）、impact（对后续的具体影响）。"
        "勿询问已确认事项或普通措辞偏好。上述动作替代该段修改，最后仍须回执。"
        '如发现后文可复用的新事实或例外，可另附一行 {"memory":["本批目标id","原文检索词","事实","原文逐字短引"]}。原文引文须包含检索词。勿重复已有记录。'
    )
    if can_widen:
        prompt += (
            '先取证再决定。疑难处需跨章查证时返回 {"action":"investigate","id":"…","issue":"…","query":"书中原词","question":"待核实的问题"}。'
            "仅对有具体反证风险的改法独立复核，用 action=verify 并加 candidate（候选译法）。仅一次补查。"
        )
    return prompt


def evidence(
    book: Sequence[ReviewItem], hidden: Collection[str], focus: Mapping[str, dict], targets: set[str]
) -> list[ReviewItem]:
    """Distinct first, intermediate and late witnesses. Never promote witnesses into targets."""
    selected = {}
    for case in focus.values():
        query = case["query"]
        if not query:
            continue
        found = {}
        for item in book:
            if item.segment_id in hidden or item.segment_id in targets or item.candidates:
                continue
            if query in item.src or query in item.dst:
                found.setdefault((item.src, item.dst), item)
        hits = list(found.values())
        if hits:
            for i in range(5):
                row = hits[i * (len(hits) - 1) // 4]
                selected[row.segment_id] = row
    return list(selected.values())


def adjudication(focus: Mapping[str, dict]) -> str:
    return (
        "\n[独立复核] 先读上面的原文和上下文，再检验以下未确认假设。跨章片段不一定相邻。"
        "允许保留原译、采纳候选、另提改法或存疑。修改须按原协议逐字引用依据，不能只复述假设。\n"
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
        return {"action": action, "question": question, "query": text("query"), "candidate": text("candidate")}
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
