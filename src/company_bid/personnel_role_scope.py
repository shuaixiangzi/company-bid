"""Flag missing personnel scope in qualification clauses for review in N3."""

from __future__ import annotations

import re
import unicodedata


_ROLE = re.compile(
    r"项目经理|项目总监|项目(?:技术|安全|质量|施工)?负责人|"
    r"(?:安全|技术|质量|施工)总监|(?:HSE|专业|技术|安全|质量|施工|现场)负责人|"
    r"专职安全(?:生产)?管理(?:人员|员)|现场(?:工作)?人员|检测人员|安全员|质检员|施工员", re.IGNORECASE,
)
_NUMBERING = re.compile(r"^(?:\(\d{1,3}\)|\d{1,3}(?:\.\d{1,3})*[.、])")
_DATE = r"(?:19|20)\d{2}年\d{1,2}月\d{1,2}日"
_TIME_PREFIX = re.compile(
    rf"^(?:自)?{_DATE}(?:起)?(?:至(?:今|(?:投标|响应|开标|文件递交)截止(?:日|日期|时间)|{_DATE})|以来|起)"
)
_BIDDER = r"(?:投标人|响应人|供应商|应答人|竞标人|申请人)"
_APPOINTMENT_PREFIX = re.compile(
    rf"^(?:{_BIDDER}(?:的)?)?(?:本项目)?(?:应当|应|须|需|必须)?"
    r"(?:拟委派|拟派|拟投入|拟任|拟聘|委派|选派|配备|确定)(?:的)?"
    r"(?:(?:[1-9]\d*|[一二两三四五六七八九十])(?:名|位))?"
)
_SHARED = re.compile(r"以及|和|与|及|、")
_PARENTHETICAL = re.compile(r"\([^()]{1,100}\)")
_ALIAS_SPLIT = re.compile(r"、|,|/|或")
_ALIAS_PREFIX = re.compile(r"^(?:以下简称|又称|亦称|简称|即)")
_ALTERNATIVE = re.compile(r"^(?:可|可以|须|应当|应|需|必须)?(?:从中|其中|中|[在从]两人中)?"
                          r"(?:任选|任一|之一|任意一|择一|或者|或)")
_DUTY = re.compile(
    r"^(?:均|各|分别|都)?(?:须|应|需|必须|持有|具有|具备|至少|不得|不能|提供|为(?!例)|"
    r"是|以(?:项目|其)|项目实施期间|在(?:本项目|项目实施期间|岗))"
)
_EVIDENCE = re.compile(
    r"证书|证件|资格|执业|持证|上岗|任职|业绩|劳动(?:关系|合同)|聘用合同|"
    r"社保|社会保险|自有员工|本单位(?:在职)?(?:员工|人员|职工)|"
    r"承诺|工作经历|从业经历|管理经验|学历|职称"
)
_QUOTED = re.compile(r'《[^》]*》|“[^”]*”|‘[^’]*’|「[^」]*」|"[^"]*"')
_PREDICATE_END = re.compile(rf"[。；;！？!?]|,(?:{_BIDDER}|企业|公司|本单位)(?:应当|应|须|需|必须)")


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _role_identity(role: str) -> str:
    if role in {"项目技术负责人", "项目安全负责人", "项目质量负责人", "项目施工负责人"}:
        return role.removeprefix("项目")
    return role.upper().replace("专职安全生产管理", "专职安全管理")


def _role_at(text: str, start: int = 0) -> tuple[str, set[str], int] | None:
    role = _ROLE.match(text, start)
    if role is None:
        return None
    primary = role[0]
    identities = {_role_identity(primary)}
    end = role.end()
    # Parentheses can name the same position or qualify it. Read aliases only
    # when their entire contents name positions.
    if details := _PARENTHETICAL.match(text, end):
        mentions = {_ALIAS_PREFIX.sub("", part) for part in _ALIAS_SPLIT.split(details[0][1:-1]) if part}
        allowed = {"负责人"} if primary in {"项目经理", "项目负责人"} else set()
        if all(_ROLE.fullmatch(mention) or mention in allowed for mention in mentions):
            identities.update(_role_identity(mention) for mention in mentions)
        end = details.end()
    return primary, identities, end


def _explicit_roles(text: str) -> dict[str, set[str]]:
    """Read the subject list before the main qualification predicate."""
    text = _NUMBERING.sub("", _compact(text))
    time = _TIME_PREFIX.match(text)
    if time:
        text = text[time.end():].lstrip(",")
    appointment = _APPOINTMENT_PREFIX.match(text)
    if time and not appointment:
        return {}
    if appointment:
        text = text[appointment.end():]
    roles = {}
    cursor = 0
    while role := _role_at(text, cursor):
        primary, identities, cursor = role
        roles.setdefault(primary, set()).update(identities)
        if conjunction := _SHARED.match(text, cursor):
            cursor = conjunction.end()
        else:
            break
        if not _ROLE.match(text, cursor):
            return {}
    predicate = text[cursor:]
    if not roles or _ALTERNATIVE.match(predicate) or not _DUTY.match(predicate):
        return {}
    first_sentence = _PREDICATE_END.split(_QUOTED.sub("", predicate), maxsplit=1)[0]
    if not _EVIDENCE.search(first_sentence):
        return {}
    return roles


def _recorded_role_identities(label: str) -> set[str]:
    text = _compact(label)
    if (role := _role_at(text)) and role[-1] == len(text):
        return role[1]
    return {_role_identity(text)}


def qualification_role_review(item: dict) -> dict | None:
    """Preserve a tender clause for review when its personnel label is missing."""
    if item.get("kind") != "qualification" or not (text := item.get("text")):
        return None
    roles = _explicit_roles(text)
    if not roles:
        return None
    labels = item.get("subjects") or ([item["subject"]] if item.get("subject") else [])
    recorded = [_recorded_role_identities(label) for label in dict.fromkeys(labels) if label]
    missing = any(all(names.isdisjoint(known) for known in recorded) for names in roles.values())
    unexpected = any(all(known.isdisjoint(names) for names in roles.values()) for known in recorded)
    if not missing and not unexpected and len(roles) <= len(recorded):
        return None
    title = "资格条款共同适用岗位待核" if len(roles) > 1 else "资格条款适用岗位待核"
    reported = "、".join(dict.fromkeys(labels))
    reason = "原文列出的岗位为" + "、".join(roles) + "。"
    reason += f"现有核对记录标明{reported}，需核对岗位范围。" if reported else "现有核对记录缺少岗位标注。"
    return {"title": title, "reason": reason, "roles": list(roles)}
