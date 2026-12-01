"""Per-condition checks for enterprise and project-manager performance proofs.

The tender usually states several independent conditions in one clause: a time
window with a named date basis, a minimum number of independent projects, an
amount and tax basis, the subject that owns the experience, and one or more
proof routes with mandatory or alternative documents.  A proof package that is
merely "related" cannot answer those questions, and a single readable page does
not establish the whole clause.

This module parses those conditions deterministically from the frozen tender
text and evaluates one already source-bound proof group against them.  It never
decides qualification: each condition returns ``satisfied``/``insufficient``/
``conflict`` together with the source field or page that supports it.  Declared
library fields can prove a condition on its face; a contradiction is reported
even when the only evidence is a machine-read label, because that is exactly
the case a reviewer must open the original page for.

Only conditions with an explicit textual basis are produced.  Unrecognised
wording is preserved as a pending human condition instead of being guessed.
"""

from __future__ import annotations

import re
from datetime import date

PERFORMANCE_CONDITION_VERSION = "performance-condition-check-v2"

SATISFIED = "satisfied"
INSUFFICIENT = "insufficient"
CONFLICT = "conflict"

_STATUS_LABELS = {SATISFIED: "已证实", INSUFFICIENT: "证据不足", CONFLICT: "与条件冲突"}

# A whole preliminary-review or scoring table can mention "业绩" without being a
# performance clause.  Such text is not parsed into business conditions.
_NON_CLAUSE = re.compile(
    r"初步评审|废标一览|评审因素\s*评审标准|评审项目\s*评审标准|形式评审标准|资格评审标准|"
    r"响应性评审标准|资格审查标准\s*序号|符合性审查|"
    r"详细评分表\s*序号|评分因素\s*分值\s*评分标准"
)
_PERFORMANCE_TOPIC = re.compile(r"业绩|类似(?:项目|工程|合同)|同类(?:项目|工程|合同)|同类业绩|类似业绩")
_CLAUSE_LIMIT = 700

_PERIOD_SPAN = re.compile(
    r"((?:19|20)\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*"
    r"(?:至|到|—|－|-|～|~|起至)\s*"
    r"(?:本(?:项目|标段|次)?\s*(?:投标|响应|应答|采购|报价)?\s*(?:截止|递交截止)(?:时间|之日|日期)?|"
    r"投标截止(?:时间|之日)?|响应截止(?:时间|之日)?|采购截止(?:时间|之日)?|递交截止(?:时间|之日)?|至今)"
)
_YEAR_WINDOW = re.compile(r"近\s*([一二两三四五\d]+)\s*年")
_CN_NUMBER = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
              "七": 7, "八": 8, "九": 9, "十": 10}

_CONTRACT_BASIS = re.compile(r"(?:时间|日期)?\s*以\s*(?:项目|业绩|有效)?\s*合同(?:的)?\s*(?:签订|签署)\s*(?:时间|日期)(?:为准)?")
_ACCEPTANCE_BASIS = re.compile(r"(?:或|和|及)?\s*(?:项目)?\s*(?:竣工|交工)\s*(?:[（(][^）)]*[）)])?\s*验收(?:文件|报告)?\s*(?:的)?\s*(?:签署|签订)\s*(?:时间|日期)(?:为准)?")
_NOTICE_BASIS = re.compile(r"(?:或)?\s*(?:中标|成交|中选)通知书\s*(?:的)?\s*(?:签发|出具|发出)\s*(?:时间|日期)(?:为准)?")

_AT_LEAST_COUNT = re.compile(r"至少\s*(?:承担|具有|完成|提供|具备)?\s*(?:过|有)?\s*([一二两三四五六七八九十\d]+)\s*项")
_SCORE_INCREMENT = re.compile(
    r"每\s*(?:额外)?\s*(?:增加|提供|多)\s*([一二两三四五六七八九十\d]+)\s*项[^。；;]{0,60}?得\s*(\d+(?:\.\d+)?)\s*分"
    r"[^。；;]{0,40}?(?:最多|最高)\s*(?:得分|得)?\s*(\d+(?:\.\d+)?)\s*分"
)
_AMOUNT_MIN = re.compile(
    r"(?:单项|单个)?\s*(?:合同)?\s*金额\s*(?:不低于|不少于|不得低于|≥|大于等于|超过)\s*"
    r"([\d]+(?:\.\d+)?)\s*万元"
)
_TAX_INCLUDED = re.compile(r"(?<!不)含税|价税合计|含增值税")
_TAX_EXCLUDED = re.compile(r"不含税|不含增值税|税前")

_PERSON_SUBJECT = re.compile(
    r"(?:项目经理|项目负责人|技术负责人|拟派(?:项目)?负责人|项目人员|主要人员)[^。；;]{0,45}?"
    r"(?:的|个人)?\s*(?:业绩|类似(?:项目|工程))"
)
_COMPANY_SUBJECT = re.compile(r"(?:响应人|投标人|供应商|企业|公司)\s*(?:的)?\s*业绩")

_ALTERNATIVES = re.compile(r"之一|任选(?:一|其一)|择一|任一(?:项|种)|或")
_JOINT = re.compile(r"同时(?:提供|提交|附)|一并(?:提供|提交|附)|(?:均|一并)(?:须|需)|缺一不可|以及|及|和")

_ROUTE_ITEMS = (
    ("contract", re.compile(r"合同(?:书|主要页|扫描件|复印件|首页|协议书|正文|关键页|复印件)?")),
    ("notice", re.compile(r"(?:中标|成交|中选)通知书")),
    ("acceptance", re.compile(r"验收(?:证明|文件|报告|记录|单|意见|检查意见|材料)?|(?:竣工|交工)(?:[（(][^）)]*[）)])?验收")),
    ("invoice", re.compile(r"(?:增值税)?发票")),
    ("order", re.compile(r"订单")),
    ("user", re.compile(r"用户(?:评价|证明)|业主(?:评价|证明)")),
)

_CONTRACT_PAGE_ITEMS = (
    ("contract_cover", re.compile(r"合同(?:正文)?(?:首|封)页|合同封面")),
    ("contract_scope", re.compile(r"(?:服务|承包|委托|工作|施工|项目)(?:内容|范围)(?:页)?")),
    ("contract_main_content", re.compile(r"合同(?:的)?主要内容(?:相关)?页|主要内容相关页|合同(?:的)?主要内容")),
    ("contract_signature", re.compile(r"(?:合同)?(?:签署|签字|签章|盖章)页|交易双方盖章页")),
)
_CONTRACT_PAGE_LABELS = {"contract_cover": "合同首页", "contract_scope": "服务或承包范围页",
                         "contract_main_content": "合同主要内容相关页", "contract_signature": "合同签署页"}
_OWNER_LETTER = re.compile(r"合同未体现[^。；;]{0,20}(?:主要)?信息[^。；;]{0,20}需[^。；;]{0,10}(?:建设单位|业主|招标人)"
                           r"出具[^。；;]{0,20}证明")
_ACCEPTANCE_CHECKS = (
    ("验收单位及人员", re.compile(r"(?:参与)?验收的?单位(?:及|和|、)人员")),
    ("内容", re.compile(r"验收的?内容")),
    ("结论", re.compile(r"验收的?结论")),
    ("时间", re.compile(r"验收的?(?:时间|日期)")),
)


def strip_score_cells(text: str) -> str:
    """Remove a standalone score cell that interrupts a wrapped criterion.

    A multi-page scoring table is extracted as tab-separated cells.  When the
    criterion continues on the next row, the independent score column can land in
    the middle of a sentence (``…参与验收<TAB>12`` / next line ``<TAB><TAB>的单位…``).
    A trailing cell that is only a number, followed by a wrapped continuation, is
    that score column and not part of the requirement text.  The continuation
    itself is the proof: the next row starts with empty leading cells, so the
    sentence has not ended even when the previous line ends a sentence of its
    own (a clause often lists several credential options before the wrap).
    """
    lines = (text or "").replace("\r\n", "\n").split("\n")
    kept = []
    for index, line in enumerate(lines):
        following = lines[index + 1] if index + 1 < len(lines) else ""
        match = re.fullmatch(r"(.*\t)\s*\d+(?:\.\d+)?\s*", line)
        if match and following.startswith("\t") and following.strip():
            kept.append(match.group(1).rstrip("\t"))
            continue
        kept.append(line)
    return "\n".join(kept)


def normalize_criterion(text: str) -> str:
    """Frozen criterion text without table score cells and soft line wraps.

    Chinese tender tables wrap mid-sentence; a newline inside one criterion is a
    layout soft break, not a new condition.  Removing it keeps ``参与验收的
    单位及人员`` matchable without adding any sample-specific pattern.
    """
    return re.sub(r"\s+", "", strip_score_cells(text))


def _number(value: str) -> int | None:
    value = value.strip()
    if value.isdigit():
        return int(value)
    return _CN_NUMBER.get(value)


def _iso(year: str, month: str, day: str) -> str | None:
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return None


def performance_clause(text: str) -> bool:
    """A performance clause, not a whole evaluation table or a contract duty.

    A clause must state an explicit condition: a dated window, a minimum
    project count, an amount floor, or an explicit performance-proof document.
    A contract clause that merely mentions the word 业绩 (for example, a
    replacement-manager duty) is not a performance requirement.
    """
    compact = re.sub(r"[\s\u3000]+", "", text or "")
    if not compact or len(compact) > _CLAUSE_LIMIT or not _PERFORMANCE_TOPIC.search(compact):
        return False
    if _NON_CLAUSE.search(compact):
        return False
    explicit = bool(_PERIOD_SPAN.search(compact) or _AT_LEAST_COUNT.search(compact) or _AMOUNT_MIN.search(compact))
    if explicit:
        return True
    # A blank statistics table can carry the heading “业绩材料” without
    # stating any condition; it is a form, not a countable requirement.
    return bool(re.search(r"业绩(?:证明|材料)|类似(?:项目|工程)业绩|同类(?:项目|工程)业绩", compact)
                and re.search(r"提供|提交|扫描件|复印件|时间以|不予认定|得分|评分", compact))


def _clause_rows(text: str) -> list[tuple[str, str]]:
    """Separate independent numbered scoring rows in one requirement."""
    parts = re.split(r"(?m)(?=^\s*\d+[.、]?\t)", text or "")
    if len(parts) <= 1:
        return [("", text or "")]
    rows = []
    for part in parts:
        if not _PERFORMANCE_TOPIC.search(part):
            continue
        label = ""
        if match := re.match(r"\s*\d+[.、]?\t([^\t\n]{2,40})", part):
            label = match.group(1).strip()
        elif match := re.match(r"\s*\d+[.、]?\s*([^\t\n]{2,40})", part):
            label = match.group(1).strip()
        rows.append((re.sub(r"\s+", "", label) or "业绩行", part))
    return rows or [("", text or "")]


def requirement_rows(text: str) -> list[tuple[str, str]]:
    """Public helper: independent performance rows inside one requirement."""
    return _clause_rows(text)


def parse_conditions(text: str, *, subject_hint: str | None = None,
                     scope_hint: list[str] | None = None) -> dict:
    """Parse one requirement, keeping independent scoring rows separate.

    A single scoring table can carry enterprise performance and project-manager
    performance as different rows with different scores.  Merging them would
    invent a count that no row states, so each row keeps its own conditions.
    ``subject_hint`` comes from the frozen parent heading of the clause (for
    example ``3.6.1 项目经理``) and is used only when the clause itself does not
    name the subject.
    """
    rows = []
    for index, (label, row_text) in enumerate(_clause_rows(text)):
        parsed = _parse_clause(row_text, subject_hint=subject_hint, scope_hint=scope_hint)
        if not parsed["applicable"] or not parsed["conditions"]:
            continue
        for condition in parsed["conditions"]:
            condition["condition_id"] = f"R{index + 1}-{condition['condition_id']}"
            condition["row"] = label
            condition["row_index"] = index
        rows.append({"label": label, "index": index, **parsed})
    if not rows:
        return {"applicable": False, "conditions": [], "rows": [], "original_text": text}
    return {"applicable": True, "rows": rows,
            "conditions": [condition for row in rows for condition in row["conditions"]],
            "credential_options": rows[0]["credential_options"],
            "credential_relation": rows[0]["credential_relation"],
            "original_text": text, "schema_version": PERFORMANCE_CONDITION_VERSION}


def _parse_clause(text: str, *, subject_hint: str | None = None,
                  scope_hint: list[str] | None = None) -> dict:
    """Parse the explicit conditions of one performance clause.

    The returned mapping is JSON serialisable and stores the exact clause text
    used for every condition.  Conditions without a textual basis are omitted;
    the caller keeps the original requirement for human review.
    """
    compact = normalize_criterion(text)
    if not performance_clause(compact):
        return {"applicable": False, "conditions": [], "original_text": text}
    conditions: list[dict] = []

    subject_kind, subject_label = "company", "响应人"
    person = _PERSON_SUBJECT.search(compact)
    topic_at = compact.find("业绩")
    # A “项目经理” that only appears inside the credential description
    # (“…由其担任项目经理或副经理的证明”) is not the subject of the clause.
    person_is_subject = bool(person and (topic_at < 0 or person.start() <= topic_at))
    required_person = None
    if person_is_subject:
        if match := re.search(r"(?:项目经理|项目负责人|技术负责人)\s*[：:]?\s*([\u4e00-\u9fff]{2,4}?)(?=须|应|需|具有|具备|的|，|、|。|；|负责|提供|$|\s)", compact):
            if "担任" not in compact[max(0, match.start() - 4):match.start()]:
                required_person = match.group(1)
    if person_is_subject and (not _COMPANY_SUBJECT.search(compact) or person.start() < _COMPANY_SUBJECT.search(compact).start()):
        subject_kind = "project_manager"
        subject_label = person.group(0).replace(" ", "")[:24]
    elif subject_hint == "project_manager" and not _COMPANY_SUBJECT.search(compact):
        subject_kind = "project_manager"
        subject_label = "拟派项目经理（上位条款）"
    conditions.append({"condition_id": "C-1", "kind": "subject", "label": f"业绩主体：{subject_label}",
                       "params": {"subject": subject_kind, "person": required_person},
                       "source_text": person.group(0) if person else "响应人业绩"})

    period = _PERIOD_SPAN.search(compact)
    if period:
        start = _iso(*period.groups()[:3])
        basis = []
        if _CONTRACT_BASIS.search(compact[period.end():] if period else compact):
            basis.append("contract_signature")
        if _ACCEPTANCE_BASIS.search(compact[period.end():] if period else compact):
            basis.append("acceptance_signature")
        if _NOTICE_BASIS.search(compact[period.end():] if period else compact):
            basis.append("notice_issue")
        start_text = period.group(0)[:period.group(0).find("至") if "至" in period.group(0) else 12]
        conditions.append({"condition_id": f"C-{len(conditions) + 1}", "kind": "period",
                           "label": f"业绩期间：{start} 起" + ("（以" + "、".join(
                               {"contract_signature": "合同签订", "acceptance_signature": "验收签署",
                                "notice_issue": "通知书签发"}[item] for item in basis) + "时间为准）" if basis else ""),
                           "params": {"start": start, "basis": basis or ["contract_signature"]},
                           "source_text": start_text})
    else:
        window = _YEAR_WINDOW.search(compact)
        if window and (count := _number(window.group(1))):
            conditions.append({"condition_id": f"C-{len(conditions) + 1}", "kind": "period",
                               "label": f"业绩期间：近{window.group(1)}年",
                               "params": {"relative_years": count, "start": None, "basis": ["contract_signature"]},
                               "source_text": window.group(0)})

    at_least = _AT_LEAST_COUNT.search(compact)
    score = _SCORE_INCREMENT.search(compact)
    if at_least or score:
        minimum = (_number(at_least.group(1)) if at_least else 1) or 1
        required_for_full = minimum
        if score and (per := float(score.group(2))) > 0 and (top := float(score.group(3))) > 0:
            step = _number(score.group(1)) or 1
            required_for_full = max(minimum, minimum + int((top + per - 1e-9) // per) * step)
        count_params = {"minimum": minimum, "required_for_full": required_for_full}
        if score:
            count_params.update(score_per_item=float(score.group(2)), max_score=float(score.group(3)))
        conditions.append({"condition_id": f"C-{len(conditions) + 1}", "kind": "count",
                           "label": f"可计入的独立项目数：至少 {minimum} 项" +
                                    (f"，满分需 {required_for_full} 项" if required_for_full > minimum else ""),
                           "params": count_params,
                           "source_text": (score.group(0) if score else at_least.group(0))})

    if amount := _AMOUNT_MIN.search(compact):
        tail = compact[amount.end():amount.end() + 40]
        head = compact[max(0, amount.start() - 30):amount.start()]
        tax = ("excluded" if _TAX_EXCLUDED.search(tail) or _TAX_EXCLUDED.search(head) else
               "included" if _TAX_INCLUDED.search(tail) or _TAX_INCLUDED.search(head) else None)
        conditions.append({"condition_id": f"C-{len(conditions) + 1}", "kind": "amount",
                           "label": f"合同金额：不低于 {amount.group(1)} 万元" +
                                    ("（含税）" if tax == "included" else "（不含税）" if tax == "excluded" else ""),
                           "params": {"minimum_wan": float(amount.group(1)), "tax_basis": tax},
                           "source_text": amount.group(0)})

    if subject_kind == "project_manager" and re.search(r"担任(?:项目)?经理或副经理|姓名在合同中不能体现", compact):
        conditions.append({"condition_id": f"C-{len(conditions) + 1}", "kind": "person_identity",
                           "label": "项目经理身份：合同体现姓名或业主任职证明",
                           "params": {"accepts": ["contract_shows_name", "owner_role_certificate"]},
                           "source_text": "如姓名在合同中不能体现，须提供业主出具的其在项目中担任项目经理或副经理的盖章证明文件"})
    if _OWNER_LETTER.search(compact):
        conditions.append({"condition_id": f"C-{len(conditions) + 1}", "kind": "owner_letter",
                           "label": "合同未体现业绩主要信息时：建设单位证明",
                           "params": {"trigger": "main_information_missing"},
                           "source_text": _OWNER_LETTER.search(compact).group(0)[:120]})

    scope_terms = _scope_terms(compact, scope_hint)
    if scope_terms:
        conditions.append({"condition_id": f"C-{len(conditions) + 1}", "kind": "scope",
                           "label": "业务范围：" + "或".join(scope_terms),
                           "params": {"terms": scope_terms}, "source_text": "类似项目/同类项目"})

    if reference := re.search(r"证明材料同[^。；;]{0,60}|详见[^。；;]{0,30}(?:公告|资格|业绩要求)[^。；;]{0,30}", compact):
        conditions.append({"condition_id": f"C-{len(conditions) + 1}", "kind": "reference",
                           "label": "交叉引用：公告或资格业绩证明要求",
                           "params": {"text": reference.group(0)[:80]}, "source_text": reference.group(0)})

    routes = _credential_options(compact)
    if routes["options"]:
        conditions.append({"condition_id": f"C-{len(conditions) + 1}", "kind": "credential",
                           "label": "证明文件：" + routes["relation_label"],
                           "params": {"relation": routes["relation"], "options": routes["options"]},
                           "source_text": routes["source_text"]})
    return {"applicable": True, "conditions": conditions, "credential_options": routes["options"],
            "credential_relation": routes["relation"], "original_text": text,
            "schema_version": PERFORMANCE_CONDITION_VERSION}


_SCOPE_TERMS = ("阴极保护", "阴保", "防腐巡检", "防腐层", "杂散电流", "外检测", "腐蚀控制", "管道检测", "检测", "评价", "维修", "保洁")


def _scope_terms(text: str, hint: list[str] | None = None) -> list[str]:
    """Explicit business scope words; a generic “类似项目” has no machine scope."""
    if hint:
        return list(dict.fromkeys(hint))
    found = [term for term in _SCOPE_TERMS if term in text]
    if any(term != "检测" and term in found for term in ("阴极保护", "阴保", "防腐巡检", "防腐层", "杂散电流", "外检测")):
        found = [term for term in found if term != "检测"]
    return list(dict.fromkeys(found))


def _option_items(segment: str) -> list[str]:
    items = [kind for kind, pattern in _ROUTE_ITEMS if pattern.search(segment)]
    # A contract route also carries the named contract pages when the clause
    # lists them; they are part of the same mandatory document.
    if "contract" in items:
        pages = [name for name, pattern in _CONTRACT_PAGE_ITEMS if pattern.search(segment)]
        items.extend(pages)
    return list(dict.fromkeys(items))


def _strip_parenthetical(segment: str) -> str:
    """Drop explanatory brackets but keep page and acceptance-check lists."""
    def replace(match):
        value = match.group(0)
        return "" if len(value) > 2 and not re.search(
            r"首|封|页|范围|签署|盖章|验收|单位|人员|内容|结论|时间|张|份", value) else value
    return re.sub(r"[（(][^（）()]*[）)]", replace, segment)


def _credential_options(text: str) -> dict:
    body = re.split(r"(?:时间|日期)(?:均)?(?:以|按)", text, maxsplit=1)[0]
    numbered = re.split(r"(?:[（(]\s*[1-9１-９]\s*[）)]|[①-⑩])", body)
    options: list[dict] = []
    alternative = bool(_ALTERNATIVES.search(body) and re.search(r"之一|任选|择一|任一", body))
    joint_marker = bool(re.search(r"同时(?:提供|提交|附)|一并(?:提供|提交|附)|(?:均|一并)(?:须|需)|缺一不可", body))
    if len(numbered) > 1 and joint_marker:
        segments = [_strip_parenthetical(part) for part in numbered[1:] if part.strip()]
        items = [item for segment in segments for item in _option_items(segment)]
        if items:
            options.append(_option(1, list(dict.fromkeys(items)), body))
        relation = "joint"
        relation_label = "所需凭证须并交"
    elif len(numbered) > 1:
        segments = [_strip_parenthetical(part) for part in numbered[1:] if part.strip()]
        for index, segment in enumerate(segments, 1):
            items = _option_items(segment)
            if items:
                options.append(_option(index, items, segment))
        relation = "alternative"
        relation_label = "以下路径择一，路径内凭证须并交"
    else:
        cleaned = _strip_parenthetical(body)
        segments = [part for part in re.split(r"或|或者", cleaned) if _option_items(part)]
        if len(segments) > 1:
            for index, segment in enumerate(segments, 1):
                options.append(_option(index, _option_items(segment), segment))
            relation = "alternative"
            relation_label = "以下凭证择一，路径内凭证须并交"
        else:
            items = _option_items(cleaned)
            if items:
                options.append(_option(1, items, cleaned))
            joint = bool(re.search(r"同时(?:提供|提交|附)|一并|(?:均|一并)(?:须|需)|缺一不可", cleaned))
            relation = "joint" if joint else "single"
            relation_label = ("所需凭证须并交" if joint else "按标明凭证提交")
    if len(options) > 1 and not alternative and relation == "single":
        relation, relation_label = "alternative", "以下凭证择一，路径内凭证须并交"
    for option in options:
        text = option["source_text"]
        option["acceptance_checks"] = [label for label, pattern in _ACCEPTANCE_CHECKS if pattern.search(text)]
        option["joint"] = len(option["required"]) > 1
    return {"options": options, "relation": relation, "relation_label": relation_label,
            "source_text": body[:220]}


def _option(index: int, items: list[str], segment: str) -> dict:
    labels = {"contract": "合同", "notice": "中标通知书", "acceptance": "验收文件", "invoice": "发票",
              "order": "订单", "user": "用户证明", **_CONTRACT_PAGE_LABELS}
    amount = re.search(r"至少\s*([一二两三四五六七八九十\d]+)\s*张", segment)
    return {"option_id": f"P{index}", "required": list(dict.fromkeys(items)),
            "labels": [labels[item] for item in dict.fromkeys(items)],
            "minimum_invoice_count": (int(amount.group(1)) if amount and amount.group(1).isdigit() else
                                      _CN_NUMBER.get(amount.group(1)) if amount else None),
            "source_text": segment.strip()[:260]}


def group_facts(notes: list[str] | tuple[str, ...], title: str, pages: list[dict]) -> dict:
    """Read only maintained library fields and page roles already in the group."""
    text = " | ".join(notes or ())
    fields = {}
    for part in text.split(" | "):
        if "：" in part:
            key, value = part.split("：", 1)
            if key.strip() and not key.strip().startswith("标签"):
                fields[key.strip()] = value.strip()
    year = int(match[1]) if (match := re.search(r"((?:19|20)\d{2})", fields.get("签订年份", ""))) else None
    amount = None
    if raw := fields.get("合同金额（万元）"):
        if match := re.search(r"[\d]+(?:\.\d+)?", raw):
            amount = float(match.group(0))
    roles = {role for page in pages for role in page.get("roles", ())}
    labels = " ".join(str(page.get("label", "")) for page in pages) + " " + str(fields.get("页面/文件角色", ""))
    acceptance = bool(fields.get("含验收报告") == "是" or "验收" in labels)
    notice = bool(fields.get("含中标通知书") == "是" or "通知书" in labels)
    invoice = bool(fields.get("含发票") == "是" or "发票" in labels)
    invoice_count = 0
    if raw_count := fields.get("发票张数"):
        if match := re.search(r"\d+", raw_count):
            invoice_count = int(match.group(0))
    acceptance_details = [label for label in ("验收单位及人员", "内容", "结论", "时间")
                          if f"验收{label}" in labels or label == "内容" and "验收内容" in labels]
    acceptance_date = bool(re.search(r"验收(?:时间|日期)[：:]", labels) or fields.get("验收日期"))
    return {"year": year, "amount_wan": amount, "tax_basis": (
        "included" if _TAX_INCLUDED.search(fields.get("补充说明", "")) or "含税" in str(fields.get("合同金额", "")) else
        "excluded" if _TAX_EXCLUDED.search(fields.get("补充说明", "")) else None),
        "acceptance": acceptance, "notice": notice, "invoice": invoice,
        "invoice_count": invoice_count, "acceptance_details": acceptance_details,
        "acceptance_date": acceptance_date,
        "person": fields.get("项目经理") or fields.get("人员姓名") or fields.get("项目负责人"),
        "roles": roles, "labels": labels, "fields": fields, "title": title,
        "scope": fields.get("服务范围/专业", ""), "owner": fields.get("业主/采购单位", "")}


def _page_evidence(pages, predicate, *, best=None) -> list[dict]:
    def entry(page):
        return {"source_refs": page.get("source_refs", []), "page_index": page.get("page_index"),
                "label": page.get("label"), "section_title": page.get("section_title")}
    selected = [page for page in pages if predicate(page)]
    if best is not None and selected:
        # One named page is enough for a condition that a single page answers;
        # roles are ordered so the most specific page wins.
        for role in best:
            preferred = [page for page in selected if role in (page.get("roles") or ())]
            if preferred:
                return [entry(preferred[0])]
    return [entry(page) for page in selected]


def _field_page_evidence(condition: dict, facts: dict, pages: list[dict]) -> list[dict]:
    """The reviewed original page that carries the field used by a condition."""
    review = facts.get("field_review") or {}
    wanted = {"period": ("contract_date", "acceptance_signed_date"), "amount": ("contract_amount_or_invoice",),
              "scope": ("contract_scope",), "person_identity": ("historical_person",)}.get(condition["kind"], ())
    pages_wanted = {item.get("page") for item in review.get("fields", ()) if item.get("kind") in wanted}
    evidence = []
    for page in pages:
        if page.get("page_index") in pages_wanted:
            evidence.append({"source_refs": page.get("source_refs", []), "page_index": page.get("page_index"),
                             "label": page.get("label"), "section_title": page.get("section_title"),
                             "field_review": True})
    return evidence


def _condition_evidence(kind: str, condition: dict, pages: list[dict], facts: dict | None = None) -> list[dict]:
    """Point each condition at the page that can answer it, not at any contract page."""
    facts = facts or {}
    reviewed = _field_page_evidence(condition, facts, pages)
    if kind == "period":
        basis = condition["params"].get("basis") or ["contract_signature"]
        roles = set()
        if "contract_signature" in basis:
            roles.add("signature")
        if "acceptance_signature" in basis:
            roles.add("acceptance")
        if "notice_issue" in basis:
            roles.add("notice")
        found = _page_evidence(pages, lambda page: bool(set(page.get("roles", ())) & roles), best=["signature", "notice"])
        return reviewed or found
    if kind == "amount":
        return reviewed or _page_evidence(pages, lambda page: bool(
            re.search(r"金额|价款|价格", str(page.get("label", ""))) or "scope" in page.get("roles", ())))
    if kind == "subject":
        # The parties appear on the contract cover or its signed page; the
        # amount page alone never proves who the parties are.
        return _page_evidence(pages, lambda page: bool(
            set(page.get("roles", ())) & {"cover", "signature", "contract"}), best=["cover", "signature"])
    if kind == "scope":
        return reviewed or _page_evidence(pages, lambda page: "scope" in page.get("roles", ()))
    if kind == "person_identity":
        return reviewed or _page_evidence(pages, lambda page: bool(
            set(page.get("roles", ())) & {"cover", "signature", "contract"}), best=["signature", "cover"])
    if kind in {"count", "reference", "owner_letter"}:
        return []
    return _page_evidence(pages, lambda page: True)


def _result(condition: dict, status: str, reason: str, evidence: list[dict]) -> dict:
    return {**condition, "status": status, "status_label": _STATUS_LABELS[status],
            "reason": reason, "evidence": evidence}


_BASIS_LABELS = {"contract_signature": "合同签订", "acceptance_signature": "验收签署",
                 "notice_issue": "通知书签发"}
# Which tender date basis a credential item can carry.  A contract route carries
# its signing date; an acceptance document carries its own signing date.
_ITEM_BASIS = {"acceptance": "acceptance_signature", "notice": "notice_issue"}


def _route_basis(condition: dict | None, evaluated: tuple | None) -> set[str] | None:
    """The date bases the proof routes actually presented can support.

    The tender states the date basis and the proof route in one clause: a date
    may only be read from the document path the package really presents.  When
    no route is complete, ``None`` keeps the declared basis (the package cannot
    count anyway, and the period clause stays a diagnostic).
    """
    if not condition or not evaluated:
        return None
    detail = (evaluated[3] if len(evaluated) > 3 else None) or {}
    ready = {path["option_id"] for path in detail.get("paths", ()) if not path["missing"]}
    if not ready:
        return None
    basis: set[str] = set()
    for option in condition["params"].get("options", ()):
        if option["option_id"] not in ready:
            continue
        for item in option.get("required", ()):
            basis.add(_ITEM_BASIS.get(item, "contract_signature"))
    return basis


def evaluate(parsed: dict, facts: dict, pages: list[dict], *, reference_year: int | None = None,
             confirmed_person: str | None = None) -> dict:
    """Evaluate parsed conditions for one source-bound proof group."""
    multi = len(parsed.get("rows", ())) > 1
    results: list[dict] = []
    blocking: list[str] = []
    row_state: dict[int, dict] = {}

    def emit(condition, status, reason, evidence):
        display = condition
        if multi and condition.get("row"):
            display = {**condition, "label": f"{condition['row']}：{condition['label']}"}
        row = row_state.setdefault(condition.get("row_index", 0), {
            "row_index": condition.get("row_index", 0), "label": condition.get("row", ""),
            "blocking_condition_ids": []})
        if status != SATISFIED:
            blocking.append(condition["condition_id"])
            row["blocking_condition_ids"].append(condition["condition_id"])
        results.append(_result(display, status, reason, evidence))

    ordered = [condition for condition in parsed.get("conditions", []) if condition["kind"] != "count"]
    ordered += [condition for condition in parsed.get("conditions", []) if condition["kind"] == "count"]
    # The proof route decides which original date the period clause may use, so
    # the route is evaluated once before the clause that depends on it.
    credential = next((condition for condition in parsed.get("conditions", ())
                       if condition["kind"] == "credential"), None)
    credential_result = _credential(credential, facts, pages) if credential else None
    usable_basis = _route_basis(credential, credential_result)
    for condition in ordered:
        kind = condition["kind"]
        evidence = _condition_evidence(kind, condition, pages, facts)
        if kind == "subject":
            required = condition["params"]["subject"]
            required_person = condition["params"].get("person")
            if required == "project_manager":
                if not confirmed_person:
                    status, reason = INSUFFICIENT, ("本条属于拟派项目经理的业绩；本标尚未确认拟派人及任职证明。"
                                                    + (f"条款载明 {required_person}。" if required_person else ""))
                elif required_person and required_person != confirmed_person:
                    status, reason = CONFLICT, f"本条要求 {required_person} 的个人业绩；本标拟派人为 {confirmed_person}。"
                elif facts.get("person") and facts["person"] != confirmed_person:
                    status, reason = CONFLICT, (f"历史材料载明人员 {facts['person']}；"
                                                f"本标拟派人为 {confirmed_person}，历史姓名不能替代。")
                elif facts.get("historical_person") and facts["historical_person"] != confirmed_person:
                    status, reason = CONFLICT, (f"原图载明历史项目经理 {facts['historical_person']}；"
                                                f"本标拟派人为 {confirmed_person}，历史人员不能替代。")
                else:
                    status, reason = INSUFFICIENT, ("本标已确认拟派人；历史合同即使出现同一姓名，"
                                                    "仍须以本标劳动合同、社保和任职文件核对。")
            else:
                status, reason = SATISFIED, "本组为响应人合同业绩，主体按合同当事人核对。"
        elif kind == "person_identity":
            shown = bool(facts.get("person")) or "姓名" in str(facts.get("labels", ""))
            owner_certificate = bool(re.search(r"任职|担任|副经理|业主证明", str(facts.get("labels", ""))))
            if shown and owner_certificate:
                status, reason = SATISFIED, "合同姓名与业主任职证明均有线索，仍待翻图核对签章。"
            elif shown:
                status, reason = INSUFFICIENT, "合同可读姓名，但业主任职证明未单独定位；如合同姓名不能体现须补该证明。"
            else:
                status, reason = INSUFFICIENT, "合同未体现项目经理姓名，且未定位业主出具的任职证明。"
        elif kind == "period":
            start = condition["params"].get("start")
            declared = condition["params"].get("basis") or ["contract_signature"]
            # Only a basis the presented proof path can carry may be read.  With
            # an acceptance-only path the contract date is not part of what the
            # package proves, and the other way round.
            basis = declared if usable_basis is None else [item for item in declared if item in usable_basis]
            basis_label = "、".join(_BASIS_LABELS.get(item, item) for item in basis)
            # A maintained signing year is a library field, not an original
            # reading: it may only stand in when no dated original was read at
            # all, and never against a contract date the route excluded.
            year = (facts.get("year") if "contract_signature" in declared and not facts.get("contract_date")
                    else None)
            contract_date = facts.get("contract_date") if "contract_signature" in basis else None
            acceptance_value = facts.get("acceptance_date_value") if "acceptance_signature" in basis else None
            if condition["params"].get("relative_years") and reference_year:
                start = f"{reference_year - condition['params']['relative_years'] + 1}-01-01"
            if usable_basis is not None and not basis:
                status, reason = INSUFFICIENT, (
                    "本次采用的凭证路径仅支持" + "、".join(_BASIS_LABELS.get(item, item) for item in
                                                          sorted(usable_basis)) +
                    "时间，本条要求的日期基准（" + "、".join(_BASIS_LABELS.get(item, item) for item in declared) +
                    "）须另附对应原件。")
                emit(condition, status, reason, evidence)
                continue
            if basis == ["acceptance_signature"] and not facts.get("acceptance_date"):
                status, reason = INSUFFICIENT, "验收签署日期未核实，不能以合同签订年份替代。"
                emit(condition, status, reason, evidence)
                continue
            dated = []
            if contract_date:
                dated.append(("合同签订日", contract_date))
            if acceptance_value:
                dated.append(("验收签署日", acceptance_value))
            if start and dated:
                within = [item for item in dated if item[1] >= start]
                if within:
                    label, value = within[0]
                    status, reason = SATISFIED, f"{label} {value} 不早于要求起点 {start}。"
                else:
                    label, value = min(dated, key=lambda item: item[1])
                    status, reason = CONFLICT, f"{label} {value} 早于要求起点 {start}。"
            elif start and year:
                if year < int(start[:4]):
                    status, reason = CONFLICT, f"维护签订年份 {year} 早于要求起点 {start[:4]}（以{basis_label}时间为准）。"
                elif year > int(start[:4]):
                    status, reason = SATISFIED, f"维护签订年份 {year} 在要求起点之后（以{basis_label}时间为准），月日待翻图。"
                else:
                    status, reason = INSUFFICIENT, f"维护年份 {year} 与起点同年，需翻图核对具体{basis_label}日期。"
            elif facts.get("acceptance") and "acceptance_signature" in basis and not year:
                issuer = facts.get("acceptance_issuer_date")
                status, reason = INSUFFICIENT, (
                    "仅见验收页" + (f"及出具单位落款日 {issuer}（落款不等同验收文件签署日期）" if issuer else "") +
                    "，未取得可核的验收签署日期。")
            else:
                status, reason = INSUFFICIENT, "未取得合同签订或验收签署日期，不能核对期间。"
        elif kind == "count":
            minimum = condition["params"]["minimum"]
            row_blocked = row_state.get(condition.get("row_index", 0), {}).get("blocking_condition_ids")
            if row_blocked:
                status, reason = INSUFFICIENT, "本行尚无完整凭证或期间/金额条件，本次不计入独立项目。"
            else:
                status, reason = SATISFIED, f"本行可计入 1 个独立项目（至少 {minimum} 项由项目合计核对）。"
        elif kind == "amount":
            required = condition["params"]["minimum_wan"]
            amount = facts.get("amount_wan")
            tax = condition["params"].get("tax_basis")
            if amount is None:
                status, reason = INSUFFICIENT, f"未取得合同金额，要求不低于 {required} 万元。"
            elif amount < required:
                status, reason = CONFLICT, f"维护合同金额 {amount} 万元低于 {required} 万元。"
            elif tax == "excluded" and facts.get("tax_basis") != "excluded":
                status, reason = INSUFFICIENT, f"金额 {amount} 万元未标明不含税口径，不能按不含税下限认定。"
            else:
                status, reason = SATISFIED, f"维护合同金额 {amount} 万元不低于 {required} 万元" + (
                    "（含税口径）" if tax == "included" else "")
        elif kind == "scope":
            terms = condition["params"]["terms"]
            haystack = " ".join(str(facts.get(key, "")) for key in ("scope", "labels", "title"))
            aliases = {"阴极保护": ("阴保",), "阴保": ("阴极保护",)}
            matched = [term for term in terms
                       if term in haystack or any(alias in haystack for alias in aliases.get(term, ()))]
            if matched:
                status, reason = SATISFIED, "维护业务范围含" + "、".join(matched) + "，项目内容仍待翻图核对。"
            elif re.search(r"保洁|物业|绿化|家政", haystack) and not re.search(r"阴极保护|阴保|防腐|检测|评价", haystack):
                status, reason = CONFLICT, f"材料业务范围为保洁类，不属于本条要求的{'、'.join(terms)}。"
            else:
                status, reason = INSUFFICIENT, "材料未载明与本条一致的业务范围。"
        elif kind == "reference":
            if condition["params"].get("resolved") and condition["params"].get("target_requirement_id"):
                status, reason = SATISFIED, ("已绑定 " + condition["params"]["target_requirement_id"] +
                                             " 的业绩条件，按该条的凭证路径核对。")
            else:
                status, reason = INSUFFICIENT, "引用的资格或公告业绩条款未在本次冻结要求中定位，不能视为已满足。"
        elif kind == "owner_letter":
            main_information = bool(facts.get("scope")) and bool(facts.get("contract_date") or facts.get("year"))
            if main_information:
                status, reason = SATISFIED, "合同已载明项目范围与签订日期，无需另附建设单位证明；原件仍待翻图核对。"
            else:
                status, reason = INSUFFICIENT, "合同未体现业绩主要信息，需建设单位出具相关证明文件。"
        elif kind == "credential":
            status, reason, evidence, path_detail = credential_result
            condition = {**condition, "path_detail": path_detail}
        else:
            status, reason = INSUFFICIENT, "条件类型尚无自动核对规则。"
        emit(condition, status, reason, evidence)
    rows = [{**row, "eligible": not row["blocking_condition_ids"]} for row in row_state.values()]
    return {"conditions": results, "blocking_condition_ids": blocking, "rows": rows, "eligible": not blocking}


def _role_pages(pages: list[dict], roles) -> list[int]:
    return sorted({page["page_index"] for page in pages if set(page.get("roles", ())) & set(roles)})


def _pending_roles(pages: list[dict]) -> dict[str, int]:
    """Named page roles a reviewer marked as still unconfirmed, with their page."""
    labels = {"cover": "合同首页", "scope": "服务或承包范围页", "signature": "合同签署页",
              "main_content": "合同主要内容相关页"}
    result: dict[str, int] = {}
    for page in pages:
        for role in (page.get("pending_roles") or ()):
            result.setdefault(labels.get(role, role), page.get("page_index"))
    return result


def _credential(condition: dict, facts: dict, pages: list[dict]) -> tuple[str, str, list[dict]]:
    options = condition["params"]["options"]
    relation = condition["params"]["relation"]
    pending = _pending_roles(pages)
    evaluated = []
    detail = []
    for option in options:
        missing, evidence, items = [], [], []
        for item in option["required"]:
            if item == "contract":
                if not any(set(page.get("roles", ())) & {"contract"} for page in pages):
                    missing.append("合同页")
                found = _role_pages(pages, {"contract"})
                evidence.extend(_page_evidence(pages, lambda page: "contract" in page.get("roles", ())))
                items.append({"item": "合同", "label": "合同", "status": "satisfied" if found else "missing",
                              "pages": found})
            elif item in _CONTRACT_PAGE_LABELS:
                role = {"contract_cover": "cover", "contract_scope": "scope",
                        "contract_signature": "signature", "contract_main_content": "main_content"}[item]
                label = _CONTRACT_PAGE_LABELS[item]
                found = _role_pages(pages, {role})
                if not found:
                    missing.append(label)
                    status = "pending" if label in pending else "missing"
                    items.append({"item": item, "label": label, "status": status, "pages": [],
                                  "pending_page": pending.get(label)})
                else:
                    status = "satisfied"
                    items.append({"item": item, "label": label, "status": status, "pages": found})
                    evidence.extend(_page_evidence(pages, lambda page: role in page.get("roles", ())))
            elif item == "acceptance":
                checks = option.get("acceptance_checks") or ["验收单位及人员", "内容", "结论", "时间"]
                details = list(facts.get("acceptance_details") or ())
                pages_found = _role_pages(pages, {"acceptance"})
                if not facts.get("acceptance"):
                    missing.append("验收文件")
                    items.append({"item": "acceptance", "label": "验收文件", "status": "missing", "pages": []})
                else:
                    absent = [label for label in checks if label not in details]
                    if absent:
                        missing.append("验收内容（" + "、".join(absent) + "）")
                    if not facts.get("acceptance_date"):
                        missing.append("验收日期")
                    items.append({"item": "acceptance", "label": "验收文件",
                                  "status": "satisfied" if not absent and facts.get("acceptance_date") else "partial",
                                  "pages": pages_found, "absent_checks": absent,
                                  "checks": checks,
                                  "confirmed_checks": [label for label in checks if label not in absent],
                                  "date_verified": bool(facts.get("acceptance_date"))})
            elif item == "notice":
                if not facts.get("notice"):
                    missing.append("中标通知书")
                items.append({"item": "notice", "label": "中标通知书",
                              "status": "satisfied" if facts.get("notice") else "missing",
                              "pages": _role_pages(pages, {"notice"})})
            elif item == "invoice":
                need = option.get("minimum_invoice_count") or 1
                count = facts.get("invoice_count") or (1 if facts.get("invoice") else 0)
                if count < need:
                    missing.append(f"发票{need}张" if need > 1 else "发票")
                items.append({"item": "invoice", "label": "发票", "status": "satisfied" if count >= need else "missing",
                              "pages": _role_pages(pages, {"invoice"}), "required_count": need,
                              "found_count": count})
            elif item == "order":
                found = _role_pages(pages, {"order"})
                if not found:
                    missing.append("订单")
                items.append({"item": "order", "label": "订单", "status": "satisfied" if found else "missing",
                              "pages": found})
            elif item == "user":
                found = _role_pages(pages, {"user"})
                if not found:
                    missing.append("用户证明")
                items.append({"item": "user", "label": "用户证明", "status": "satisfied" if found else "missing",
                              "pages": found})
        evaluated.append({"option": option, "missing": list(dict.fromkeys(missing)), "evidence": evidence})
        detail.append({"option_id": option["option_id"], "labels": option["labels"], "items": items,
                       "missing": list(dict.fromkeys(missing))})
    condition_detail = {"relation": relation, "paths": detail, "pending_roles": pending}
    ready = [item for item in evaluated if not item["missing"]]
    if relation == "alternative":
        if ready:
            chosen = ready[0]
            reason = "已满足路径 " + chosen["option"]["option_id"] + "：" + "、".join(chosen["option"]["labels"])
            if chosen["option"].get("acceptance_checks"):
                reason += "；验收单位及人员、内容、结论和时间待翻图核对。"
            return SATISFIED, reason, chosen["evidence"], condition_detail
        detail_text = "；".join(f"路径 {item['option']['option_id']} 缺{'、'.join(item['missing'])}"
                                for item in evaluated if item["missing"])
        evidence = [entry for item in evaluated for entry in item["evidence"]]
        return INSUFFICIENT, "各择一路径仍缺：" + detail_text, evidence, condition_detail
    if relation == "joint" and len(evaluated) == 1:
        item = evaluated[0]
        if item["missing"]:
            return INSUFFICIENT, "并交凭证缺：" + "、".join(item["missing"]), item["evidence"], condition_detail
        return SATISFIED, "并交凭证已齐：" + "、".join(item["option"]["labels"]), item["evidence"], condition_detail
    item = evaluated[0]
    if item["missing"]:
        return INSUFFICIENT, "缺：" + "、".join(item["missing"]), item["evidence"], condition_detail
    return SATISFIED, "所需凭证已齐：" + "、".join(item["option"]["labels"]), item["evidence"], condition_detail


def project_identity(facts: dict) -> tuple[str, str]:
    """Stable project identity used for counting, not a display title."""
    title = re.sub(r"[（(](?:主稿|副本|扫描件|复印件|电子版)[）)]", "", str(facts.get("title", "")))
    title = re.sub(r"(主稿|副本|扫描件|复印件|电子版|\s)+", "", title)
    owner = re.sub(r"(公司|分公司|厂|处|\s)+", "", str(facts.get("owner", "")))
    return title, owner


def deduplicate(groups: list[dict]) -> tuple[list[dict], int]:
    """One independent project counts once even if split into several packages."""
    seen, unique = set(), []
    for group in groups:
        key = project_identity(group.get("facts", {}))
        if key in seen:
            continue
        seen.add(key)
        unique.append(group)
    return unique, len(groups) - len(unique)


def summarize(parsed: dict, groups: list[dict], *, attached_count: int | None = None) -> dict:
    """Count attached packages, countable independent projects and pending ones."""
    counts = [condition for condition in parsed.get("conditions", []) if condition["kind"] == "count"]
    attached = attached_count if attached_count is not None else len(groups)
    unique, duplicates = deduplicate(groups)
    if not counts:
        return {"status": "not_determined", "attached_count": attached, "eligible_count": 0,
                "pending_count": len(unique), "duplicates_removed": duplicates, "required": None, "rows": []}
    per_row = []
    for count in counts:
        row_index = count.get("row_index", 0)
        eligible = [group for group in unique if any(
            row["row_index"] == row_index and row["eligible"] for row in group.get("result", {}).get("rows", ()))]
        required = count["params"]["minimum"]
        full = count["params"].get("required_for_full", required)
        per_row.append({
            "status": "satisfied" if len(eligible) >= required else "insufficient",
            "attached_count": attached, "eligible_count": len(eligible),
            "pending_count": len(unique) - len(eligible), "duplicates_removed": duplicates,
            "required": required, "required_for_full": full,
            "shortfall_for_full": max(0, full - len(eligible)),
            "row": count.get("row", ""), "row_index": row_index, "condition_id": count["condition_id"],
            "label": (f"{count.get('row', '') + '：' if count.get('row') and len(counts) > 1 else ''}"
                      f"已附 {attached} 包，可计独立项目 {len(eligible)} 项，待核 {len(unique) - len(eligible)} 项；"
                      f"要求至少 {required} 项" + (f"，满分需 {full} 项" if full > required else ""))})
    top = per_row[0]
    return {**top, "rows": per_row,
            "label": "；".join(row["label"] for row in per_row) if len(per_row) > 1 else top["label"]}

