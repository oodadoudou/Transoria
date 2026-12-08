"""Local shortcuts for unambiguous review requests. Other wording goes to the assistant."""

import re

GENDER_ISSUES = ("gender", "pronoun")
GENDER_RULE = "此轮只查性别。只提交与人物性别有关的代词或称谓问题，每条修改和存疑用 issue 标记 gender 或 pronoun；无关问题直接略过。"
CONTINUE_REQUESTS = {"继续", "续查", "继续检查", "接着查", "resume", "continue", "keep going"}
_GENDER_REQUEST = re.compile(
    r"(?:请|帮我|本次|这次|只需|仅需|只|仅|要|务必|全书|全文|检查|查|看|判断|核对|核查|校对|角色|人物|主要|的|人称|代词|与|和|性别|他[/／]她|错误|问题|是否|正确|一致|一下|\s)+"
)
_GENDER_SHORTCUT = "核对全书主要角色的性别，检查他/她和称谓是否与原文一致"
_EN_SHORTCUT = "check the main characters' gender throughout the book and whether he/she and forms of address match the source"


def gender_only_request(text: str) -> bool:
    request = text.strip().casefold().rstrip("。.!！")
    if request.startswith(_GENDER_SHORTCUT):
        request = "只查性别" + request[len(_GENDER_SHORTCUT):]
    clauses = [s.strip() for s in re.split(r"[。；，,;\n]+|\s+(?=[只仅])", request) if s.strip()]
    # A preference or exclusion may accompany the task. A second positive
    # instruction can broaden it, so leave that combination to the model.
    topics = [s for s in clauses if s not in {"全书", "全文"} and not s.startswith(
        ("不要", "不查", "忽略", "保留", "维持", "一切都遵循原文", "其他不", "其它不")
    )]
    if len(topics) != 1:
        return False
    topic = topics[0]
    if topic == _EN_SHORTCUT or re.fullmatch(
        r"(?:please )?(?:(?:only )?(?:check|review) (?:only )?)?(?:character )?gender(?: and pronouns)?(?: only)?", topic
    ):
        return True
    return any(s in topic for s in ("性别", "他/她", "他／她")) and _GENDER_REQUEST.fullmatch(topic) is not None


def vague_book_request(text: str) -> bool:
    return bool(re.fullmatch(
        r"(?:请|帮我|麻烦|先|能否|你)?\s*(?:帮我)?\s*(?:看一看|看看|看一下|处理(?:一下)?|检查一下|扫描一下)"
        r"(?:这[本个些]|一下|整个|我的|工作区的|全书|整本|文件夹|文件|小说|书|吧|呢|\s)*[。？！!?]*"
        r"|(?:please )?(?:take a look(?: at (?:this|the) (?:book|file))?|look at this book)[.!?]*",
        text.strip(), re.IGNORECASE,
    ))
