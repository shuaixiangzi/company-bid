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
from collections import defaultdict
from datetime import date

PERFORMANCE_CONDITION_VERSION = "performance-condition-check-v3"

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

_DAY = r"((?:19|20)\d{2})[-年./](\d{1,2})[-月./](\d{1,2})日?"
_SUBMISSION_END = (r"(?:本(?:项目|标段|次)(?:的)?)?(?:(?:投标|响应|应答|采购|报价)(?:文件)?"
                   r"(?:递交|提交)?|递交|提交)?截止(?:时间|之日|日期|日)?")
_PERIOD_SPAN = re.compile(
    rf"{_DAY}(?:(?:起?(?:至|到|—|－|～|~)|-)(?:{_DAY}|(?P<deadline>{_SUBMISSION_END}|今))|以来|起)"
)
_YEAR_WINDOW = re.compile(r"近\s*([一二两三四五\d]+)\s*年")
_CN_NUMBER = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
              "七": 7, "八": 8, "九": 9, "十": 10}

_CONTRACT_BASIS = re.compile(r"(?:时间|日期)?\s*以\s*(?:项目|业绩|有效)?\s*合同(?:的)?\s*(?:签订|签署)\s*(?:时间|日期)(?:为准)?")
_ACCEPTANCE_BASIS = re.compile(r"(?:或|和|及|以)?(?:项目)?(?:(?:竣工|交工)(?:[（(][^）)]*[）)])?)?验收(?:文件|报告|证明)?(?:的)?(?:签署|签订)(?:时间|日期)(?:为准)?")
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
_PERSON_PROOF = re.compile(
    r"(?:姓名在合同中不能体现|合同(?:中|内)?未(?:载明|体现)(?:其)?姓名)[^。；;]{0,90}?"
    r"(?:业主|建设单位|招标人)出具[^。；;]{0,50}?(?:担任|任职)[^。；;]{0,26}?(?:证明(?:文件)?)"
)
_COMPANY_SUBJECT = re.compile(r"(?:响应人|投标人|供应商|企业|公司)\s*(?:的)?\s*业绩")

_PROOF_DIRECTIVE = re.compile(
    r"(?:提供|提交|附)(?=(?:以下)?(?:有效)?(?:业绩)?(?:证明文件|证明材料|证明|合同|发票|"
    r"(?:项目|对应|有效|服务)合同|项目(?:竣工|交工|验收)|竣工|交工|验收|中标|成交|中选|"
    r"订单|用户|业主|原件|扫描件|[（(①-⑩]))"
)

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


def _date_fact(value) -> str | None:
    if match := re.search(_DAY, str(value or "")):
        return _iso(*match.groups())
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
    explicit = bool(_PERIOD_SPAN.search(compact) or _YEAR_WINDOW.search(compact)
                    or _AT_LEAST_COUNT.search(compact) or _AMOUNT_MIN.search(compact))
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
        if match := re.match(r"\s*\d+[.、]?\t([^\t]{2,40})(?=\t)", part):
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


def _period_condition(text: str, condition_id: str) -> dict | None:
    span, window = _PERIOD_SPAN.search(text), _YEAR_WINDOW.search(text)
    years = _number(window[1]) if window else None
    if not span and not years:
        return None
    basis = [key for key, pattern in (("contract_signature", _CONTRACT_BASIS),
                                     ("acceptance_signature", _ACCEPTANCE_BASIS), ("notice_issue", _NOTICE_BASIS))
             if pattern.search(text[span.end():] if span else text)]
    start = _iso(*span.groups()[:3]) if span else None
    end = _iso(*span.groups()[3:6]) if span and span[4] else None
    end_kind = "submission_deadline"
    if span:
        if span[4]:
            end_kind = "fixed"
        elif span["deadline"] == "今":
            end_kind = "as_of_source"
        elif span["deadline"] is None:
            end_kind = "open"
    ending = {"submission_deadline": "至正式递交截止", "fixed": f"至 {end}",
              "as_of_source": "至今", "open": "起"}[end_kind]
    label = f"{start} {ending}" if span else f"正式递交截止前近 {years} 年"
    basis_text = "（以" + "、".join(_BASIS_LABELS[key] for key in basis) + "时间为准）" if basis else ""
    params = {"start": start, "end": end, "end_kind": end_kind, "basis": basis or ["contract_signature"],
              "basis_explicit": bool(basis)}
    if not span:
        params["relative_years"] = years
    return {"condition_id": condition_id, "kind": "period", "label": "业绩期间：" + label + basis_text,
            "params": params, "source_text": (span or window)[0]}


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
            if ("担任" not in compact[max(0, match.start() - 4):match.start()] and not re.search(
                    r"项目|业绩|个人|要求|资格|能力|人员|经验|本标|本单位", match[1])):
                required_person = match.group(1)
    if person_is_subject and (not _COMPANY_SUBJECT.search(compact) or person.start() < _COMPANY_SUBJECT.search(compact).start()):
        subject_kind = "project_manager"
        subject_label = person.group(0).replace(" ", "")[:24]
    elif (subject_hint == "project_manager" or _PERSON_PROOF.search(compact)) and not _COMPANY_SUBJECT.search(compact):
        subject_kind = "project_manager"
        subject_label = "拟派项目经理（上位条款）"
    conditions.append({"condition_id": "C-1", "kind": "subject", "label": f"业绩主体：{subject_label}",
                       "params": {"subject": subject_kind, "person": required_person},
                       "source_text": person.group(0) if person else "响应人业绩"})

    if period := _period_condition(compact, f"C-{len(conditions) + 1}"):
        conditions.append(period)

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

    if subject_kind == "project_manager" and (identity := _PERSON_PROOF.search(compact)):
        conditions.append({"condition_id": f"C-{len(conditions) + 1}", "kind": "person_identity",
                           "label": "项目经理身份：合同体现姓名或业主任职证明",
                           "params": {"accepts": ["contract_shows_name", "owner_role_certificate"]},
                           "source_text": identity[0]})
    if _OWNER_LETTER.search(compact):
        conditions.append({"condition_id": f"C-{len(conditions) + 1}", "kind": "owner_letter",
                           "label": "合同未体现业绩主要信息时：建设单位证明",
                           "params": {"trigger": "main_information_missing"},
                           "source_text": _OWNER_LETTER.search(compact).group(0)[:120]})

    scope_terms = _scope_terms(compact, scope_hint)
    if scope_terms:
        initial = re.split(r"在此基础上", compact, maxsplit=1)
        minimum_terms = _scope_terms(initial[0], scope_hint) if len(initial) > 1 else scope_terms
        conditions.append({"condition_id": f"C-{len(conditions) + 1}", "kind": "scope",
                           "label": "业务范围：" + "或".join(scope_terms),
                           "params": {"terms": scope_terms, "minimum_terms": minimum_terms},
                           "source_text": initial[0] if len(initial) > 1 and minimum_terms != scope_terms else "类似项目/同类项目"})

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


_SCOPE_TERMS = ("防腐专业巡检", "阴极保护检测", "阴极保护巡查", "阴极保护", "阴保", "防腐巡检", "防腐层",
                "杂散电流", "外检测", "腐蚀控制", "管道检测", "检测", "评价", "维修", "保洁")
_SCOPE_ALIASES = {"阴极保护": r"阴保", "阴保": r"阴极保护",
                  "阴极保护检测": r"(?:阴极保护|阴保)(?:有效性)?检测",
                  "阴极保护巡查": r"(?:阴极保护|阴保)巡查",
                  "防腐专业巡检": r"防腐(?:专业)?巡检"}


def _scope_terms(text: str, hint: list[str] | None = None) -> list[str]:
    """Explicit business scope words; a generic “类似项目” has no machine scope."""
    if hint:
        return list(dict.fromkeys(hint))
    found = []
    for term in _SCOPE_TERMS:
        pattern = re.escape(term)
        if re.search(pattern, text):
            found.append(term)
            text = re.sub(pattern, "", text)
    if set(found) & {"阴极保护", "阴保", "防腐层", "杂散电流", "外检测"} and "检测" in found:
        found.remove("检测")
    return found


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
    # Restrict operators such as “或” to the actual proof directive. They
    # can also appear in the eligible project scope or an appointment clause.
    directive = _PROOF_DIRECTIVE.search(text)
    body = text[directive.start():] if directive else ""
    if directive and (prefix := re.search(r"(?:同时|一并)$", text[:directive.start()])):
        body = prefix[0] + body
    body = re.split(r"(?:项目)?(?:时间|日期)(?:均)?(?:以|按)|[，。；;](?:如|若|当)?(?:合同未体现|姓名在合同中不能体现)|"
                    r"[，。；;]如合同(?:中|内)?未(?:载明|体现)(?:其)?姓名", body, maxsplit=1)[0]
    numbered = re.split(r"(?:[（(]\s*[1-9１-９]\s*[）)]|[①-⑩])", body)
    options: list[dict] = []
    numbered_alternative = (bool(re.search(r"之一|任选|择一|任一", numbered[0])) or
                            any(part.endswith("或") for part in numbered[1:-1]))
    joint_marker = bool(re.search(r"同时(?:提供|提交|附)|一并(?:提供|提交|附)|(?:均|一并)(?:须|需)|缺一不可", body))
    if len(numbered) > 1 and (joint_marker or not numbered_alternative):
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
    wanted = {"amount": ("contract_amount_or_invoice",),
              "scope": ("contract_scope",), "person_identity": ("historical_person",)}.get(condition["kind"], ())
    pages_wanted = {item.get("page") for item in review.get("fields", ()) if item.get("kind") in wanted}
    evidence = []
    for page in pages:
        if page.get("page_index") in pages_wanted:
            evidence.append({"source_refs": page.get("source_refs", []), "page_index": page.get("page_index"),
                             "label": page.get("label"), "section_title": page.get("section_title"),
                             "field_review": True})
    return evidence


def _identity_check(facts: dict, pages: list[dict], confirmed_person: str | None) -> tuple[str, str, list[dict]]:
    historic = facts.get("historical_person")
    reviewed = (facts.get("field_values") or {}).get("historical_person", "")
    people = {item["page"] for item in (facts.get("field_review") or {}).get("fields", ())
              if item["kind"] == "historical_person" and item["value"] == reviewed}
    evidence = _page_evidence(pages, lambda page: page["page_index"] in people
                             and bool(set(page.get("roles", ())) & _CONTRACT_ROLES))
    if not confirmed_person:
        return INSUFFICIENT, "本标拟派人尚未确认，须对照历史合同姓名及岗位；合同未体现时补业主盖章任职证明。", evidence
    if historic and historic != confirmed_person and evidence:
        return CONFLICT, f"合同原图历史人员为 {historic}，与本标拟派人 {confirmed_person} 不一致。", evidence
    name = re.escape(confirmed_person)
    role = r"(?:项目(?:副)?经理|副经理)"
    has_role = re.search(rf"{role}(?:姓名)?(?:载明|载|为|系|是|\s|[：:]){{0,4}}{name}|{name}(?:为|担任|任){role}", reviewed)
    if (historic == confirmed_person and has_role and evidence
            and not re.search(r"(?:未|无)(?:载|体现|核实|确认|明确)|待核", reviewed)):
        return SATISFIED, f"合同原图载明本标拟派人 {confirmed_person} 的历史项目经理或副经理角色。", evidence
    return INSUFFICIENT, "须核对合同是否载明本标拟派人的历史经理或副经理任职；未体现时补业主盖章任职证明。", evidence


def _condition_evidence(kind: str, condition: dict, pages: list[dict], facts: dict | None = None) -> list[dict]:
    """Point each condition at the page that can answer it, not at any contract page."""
    facts = facts or {}
    reviewed = _field_page_evidence(condition, facts, pages)
    if kind == "period":
        return []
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
_DATE_EVIDENCE = {"contract_signature": ("contract_date", "contract_date", "signature"),
                  "acceptance_signature": ("acceptance_date_value", "acceptance_signed_date", "acceptance"),
                  "notice_issue": ("notice_issue_date", "notice_issue_date", "notice")}
_CONTRACT_ROLES = {"contract", "cover", "scope", "main_content", "signature"}


def _on_role(page: dict, role: str) -> bool:
    return role in page.get("roles", ())


def _date_evidence(basis: str, facts: dict, pages: list[dict]) -> tuple[str | None, list[dict]]:
    """Use just the attached source page that carries the selected date."""
    value_key, field_kind, role = _DATE_EVIDENCE[basis]
    value = _date_fact(facts.get(value_key))
    fields = [item for item in (facts.get("field_review") or {}).get("fields", ())
              if item.get("kind") == field_kind]
    if fields:
        confirmed = {item["page"] for item in fields if _date_fact(item["value"]) == value and value}
        roles = _CONTRACT_ROLES if basis == "contract_signature" else {role}
        evidence = _page_evidence(pages, lambda page: page["page_index"] in confirmed
                                  and bool(set(page.get("roles", ())) & roles), best=[role])
        return (value, [{**evidence[0], "field_review": True}]) if evidence else (None, [])
    evidence = _page_evidence(pages, lambda page: _on_role(page, role))
    return (value, evidence) if value and len(evidence) == 1 else (None, [])


def _period_bounds(params: dict, deadline: dict | None) -> tuple[str | None, str | None]:
    start, end = params.get("start"), params.get("end")
    if params.get("end_kind") == "submission_deadline" and deadline:
        end = _date_fact(deadline.get("submitted_before"))
    years = params.get("relative_years")
    if years and end:
        until = date.fromisoformat(end)
        year = until.year - years
        start = _iso(year, until.month, until.day) or _iso(year, until.month, until.day - 1)
    return start, end


def _period_for_path(condition: dict, facts: dict, pages: list[dict], deadline: dict | None,
                     path: dict | None = None, *, unresolved_proof: bool = False) -> dict:
    params = condition["params"]
    start, end = _period_bounds(params, deadline)
    path_id = path["option"]["option_id"] if path else None
    declared = params.get("basis") or ["contract_signature"]
    if unresolved_proof or (path and path["missing"]):
        bases = []
    elif path:
        items = set(path["option"]["required"])
        bases = [key for key, item in (("contract_signature", "contract"), ("acceptance_signature", "acceptance"),
                                     ("notice_issue", "notice")) if key in declared and item in items]
    else:
        bases = declared

    def result(status, reason, evidence=(), *, basis=None, value=None):
        return {"status": status, "reason": reason, "evidence": list(evidence), "path_option_id": path_id,
                "date_basis": basis, "date_value": value, "start": start, "end": end,
                "deadline_source_refs": list((deadline or {}).get("source_refs", ()))
                if params.get("end_kind") == "submission_deadline" and end else []}

    issuer = facts.get("acceptance_issuer_date")
    issuer_note = (f"验收出具单位落款日 {issuer}，落款不等同验收文件签署日期。"
                   if issuer and "acceptance_signature" in declared else "")
    end_kind = params.get("end_kind")
    missing_cutoff = end_kind in {"submission_deadline", "as_of_source", "fixed"} and not end
    cutoff_note = ({"submission_deadline": "正式递交截止时点未从冻结招标原件核实。",
                    "as_of_source": "原文“今”的日期口径待核。", "fixed": "原文终点日期待核。"}.get(end_kind, "")
                   if missing_cutoff else "")
    if not bases:
        reason = ("交叉引用的凭证条件未定位，期间待核。" if unresolved_proof else
                  "凭证路径尚不完整，期间待核。" if path and path["missing"] else
                  "本凭证路径未包含原文日期基准所需的凭证，期间待核。")
        return result(INSUFFICIENT, reason + issuer_note + cutoff_note)

    outcomes = []
    for basis in bases:
        value, evidence = _date_evidence(basis, facts, pages)
        prefix = f"{_BASIS_LABELS[basis]}日 {value}" if value else ""
        if value and start and value < start:
            status, reason = CONFLICT, f"{prefix} 早于要求起点 {start}。"
        elif value and end and value > end:
            status, reason = CONFLICT, f"{prefix} 晚于要求终点 {end}。"
        elif value and start and not missing_cutoff:
            until = f"，不晚于终点 {end}" if end else ""
            status, reason = SATISFIED, f"{prefix} 不早于要求起点 {start}{until}。"
        elif value:
            status, reason = INSUFFICIENT, f"{prefix} 已定位，期间边界待核。" + cutoff_note
        else:
            status, reason = INSUFFICIENT, f"未取得可核的{_BASIS_LABELS[basis]}日期。" + (
                issuer_note if basis == "acceptance_signature" else "") + cutoff_note
        outcomes.append(result(status, reason, evidence, basis=basis, value=value))
    return next((item for item in outcomes if item["status"] == SATISFIED),
                next((item for item in outcomes if item["status"] == INSUFFICIENT), outcomes[0]))


def _row_proofs(conditions: list[dict], facts: dict, pages: list[dict], deadline: dict | None) -> dict:
    """Evaluate document and date on each path before adopting an option."""
    periods = [condition for condition in conditions if condition["kind"] == "period"]
    credentials = [condition for condition in conditions if condition["kind"] == "credential"]
    unresolved_proof = any(condition["kind"] == "reference" and not condition["params"].get("resolved")
                           for condition in conditions)
    output = {}
    period_paths = defaultdict(list)
    for credential in credentials:
        paths, detail = _credential_paths(credential, facts, pages)
        ready = [path for path in paths if not path["missing"]]
        for path, path_detail in zip(paths, detail["paths"]):
            path["periods"] = {period["condition_id"]: _period_for_path(period, facts, pages, deadline, path,
                                                                      unresolved_proof=unresolved_proof)
                               for period in periods}
            if periods:
                path_detail["periods"] = list(path["periods"].values())
        adopted = next((path for path in ready if all(item["status"] == SATISFIED
                                                      for item in path["periods"].values())), None)
        candidate = adopted or next((path for path in ready if not any(item["status"] == CONFLICT
                                                                        for item in path["periods"].values())),
                                    ready[0] if ready else None)
        output[credential["condition_id"]] = _credential_result(paths, detail, adopted, candidate)
        for period in periods:
            identifier = period["condition_id"]
            if candidate:
                period_paths[identifier].append(candidate["periods"][identifier])
            else:
                pending = _period_for_path(period, facts, pages, deadline, paths[0] if paths else None,
                                           unresolved_proof=unresolved_proof)
                period_paths[identifier].append({**pending, "path_option_id": None})
    for period in periods:
        identifier = period["condition_id"]
        # A row can combine separately required groups of proof. Every group
        # must support the period; one group cannot lend its date to another.
        choices = period_paths[identifier]
        conclusion = next((item for item in choices if item["status"] == CONFLICT), None)
        if conclusion is None:
            conclusion = next((item for item in choices if item["status"] == INSUFFICIENT), None)
        output[identifier] = conclusion or (choices[0] if choices else _period_for_path(
            period, facts, pages, deadline, unresolved_proof=unresolved_proof))
    return output


def evaluate(parsed: dict, facts: dict, pages: list[dict], *, reference_year: int | None = None,
             confirmed_person: str | None = None, deadline: dict | None = None) -> dict:
    """Evaluate one source-bound group. A reference year alone cannot establish period bounds."""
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
    by_row = defaultdict(list)
    for condition in ordered:
        by_row[condition.get("row_index", 0)].append(condition)
    proofs = {index: _row_proofs(conditions, facts, pages, deadline) for index, conditions in by_row.items()}
    for condition in ordered:
        kind = condition["kind"]
        row_index = condition.get("row_index", 0)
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
            status, reason, evidence = _identity_check(facts, pages, confirmed_person)
        elif kind == "period":
            decision = proofs[row_index][condition["condition_id"]]
            status, reason, evidence = decision["status"], decision["reason"], decision["evidence"]
            condition = {**condition, **decision}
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
            matched = [term for term in terms
                       if term in haystack or re.search(_SCOPE_ALIASES.get(term, re.escape(term)), haystack)]
            condition = {**condition, "matched_terms": matched}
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
            status, reason, evidence, path_detail = proofs[row_index][condition["condition_id"]]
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


def _acceptance_details(facts: dict, acceptance_pages: list[int]) -> set[str]:
    """The four reviewed checks must come from the group's acceptance pages."""
    details = set(facts.get("acceptance_details") or ())
    if "field_values" not in facts:
        return details
    fields = [item for item in (facts.get("field_review") or {}).get("fields", ())
              if item["page"] in acceptance_pages]
    kinds = {item["kind"] for item in fields}
    evidence = {
        "验收单位及人员": "acceptance_units_and_people" in kinds or {"acceptance_unit", "acceptance_people"} <= kinds,
        "内容": bool(kinds & {"acceptance_content", "acceptance_content_and_conclusion"}),
        "结论": bool(kinds & {"acceptance_conclusion", "acceptance_content_and_conclusion"}),
        "时间": bool(facts.get("acceptance_event_date")) and any((item["kind"] == "acceptance_event_date" or
                     (item["kind"] == "acceptance_content_and_conclusion" and re.search(r"时间|日期", item["label"])))
                    and _date_fact(item["value"]) == facts.get("acceptance_event_date") for item in fields),
    }
    return {item for item in details if evidence.get(item)}


def _credential_paths(condition: dict, facts: dict, pages: list[dict]) -> tuple[list[dict], dict]:
    options = condition["params"]["options"]
    relation = condition["params"]["relation"]
    pending = _pending_roles(pages)
    evaluated = []
    detail = []
    for option in options:
        missing, evidence, items = [], [], []
        for item in option["required"]:
            if item == "contract":
                found = _role_pages(pages, _CONTRACT_ROLES)
                if not found:
                    missing.append("合同页")
                evidence.extend(_page_evidence(pages, lambda page: bool(set(page.get("roles", ())) & _CONTRACT_ROLES)))
                items.append({"item": "contract", "label": "合同", "status": "satisfied" if found else "missing",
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
                checks = option.get("acceptance_checks") or []
                pages_found = _role_pages(pages, {"acceptance"})
                if not facts.get("acceptance") or not pages_found:
                    missing.append("验收文件")
                    items.append({"item": "acceptance", "label": "验收文件", "status": "missing", "pages": []})
                else:
                    details = _acceptance_details(facts, pages_found)
                    absent = [label for label in checks if label not in details]
                    if absent:
                        missing.append("验收内容（" + "、".join(absent) + "）")
                    if "时间" in absent:
                        missing.append("验收日期")
                    items.append({"item": "acceptance", "label": "验收文件",
                                  "status": "satisfied" if not absent else "partial",
                                  "pages": pages_found, "absent_checks": absent,
                                  "checks": checks,
                                  "confirmed_checks": [label for label in checks if label not in absent],
                                  "date_verified": bool(_date_evidence("acceptance_signature", facts, pages)[0])})
                    evidence.extend(_page_evidence(pages, lambda page: _on_role(page, "acceptance")))
            elif item == "notice":
                found = _role_pages(pages, {"notice"})
                if not found:
                    missing.append("中标通知书")
                items.append({"item": "notice", "label": "中标通知书",
                              "status": "satisfied" if found else "missing", "pages": found})
                evidence.extend(_page_evidence(pages, lambda page: _on_role(page, "notice")))
            elif item == "invoice":
                need = option.get("minimum_invoice_count") or 1
                found = _role_pages(pages, {"invoice"})
                count = min(len(found), facts.get("invoice_count") or 1)
                if count < need:
                    missing.append(f"发票{need}张" if need > 1 else "发票")
                items.append({"item": "invoice", "label": "发票", "status": "satisfied" if count >= need else "missing",
                              "pages": found, "required_count": need,
                              "found_count": count})
                evidence.extend(_page_evidence(pages, lambda page: _on_role(page, "invoice")))
            elif item == "order":
                found = _role_pages(pages, {"order"})
                if not found:
                    missing.append("订单")
                items.append({"item": "order", "label": "订单", "status": "satisfied" if found else "missing",
                              "pages": found})
                evidence.extend(_page_evidence(pages, lambda page: _on_role(page, "order")))
            elif item == "user":
                found = _role_pages(pages, {"user"})
                if not found:
                    missing.append("用户证明")
                items.append({"item": "user", "label": "用户证明", "status": "satisfied" if found else "missing",
                              "pages": found})
                evidence.extend(_page_evidence(pages, lambda page: _on_role(page, "user")))
        evidence = list({entry["page_index"]: entry for entry in evidence}.values())
        evaluated.append({"option": option, "missing": list(dict.fromkeys(missing)), "evidence": evidence})
        detail.append({"option_id": option["option_id"], "labels": option["labels"], "items": items,
                       "missing": list(dict.fromkeys(missing))})
    return evaluated, {"relation": relation, "paths": detail, "pending_roles": pending}


def _credential_result(paths: list[dict], detail: dict, adopted: dict | None,
                       candidate: dict | None) -> tuple[str, str, list[dict], dict]:
    relation = detail["relation"]
    detail["selected_option_id"] = adopted["option"]["option_id"] if adopted else None
    detail["evaluated_option_id"] = candidate["option"]["option_id"] if candidate else None
    if candidate:
        option = candidate["option"]
        conflict = any(period["status"] == CONFLICT for period in candidate["periods"].values())
        pending = "凭证已齐，期间与原文冲突的路径" if conflict else "凭证已齐，期间待核的路径"
        heading = ("已满足路径" if adopted else pending) if relation == "alternative" else (
            "并交凭证已齐" if relation == "joint" else "所需凭证已齐")
        if relation == "alternative":
            heading += " " + option["option_id"]
        return SATISFIED, heading + "：" + "、".join(option["labels"]), candidate["evidence"], detail
    if relation == "alternative":
        detail_text = "；".join(f"路径 {item['option']['option_id']} 缺{'、'.join(item['missing'])}"
                                for item in paths if item["missing"])
        evidence = list({entry["page_index"]: entry for item in paths for entry in item["evidence"]}.values())
        return INSUFFICIENT, "各择一路径仍缺：" + detail_text, evidence, detail
    item = paths[0]
    heading = "并交凭证缺：" if relation == "joint" else "缺："
    return INSUFFICIENT, heading + "、".join(item["missing"]), item["evidence"], detail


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
        eligible = [group for group in groups if any(
            row["row_index"] == row_index and row["eligible"] for row in group.get("result", {}).get("rows", ()))]
        eligible_projects = {project_identity(group["facts"]) for group in eligible}
        scope = next((condition["params"] for condition in parsed["conditions"]
                      if condition["kind"] == "scope" and condition.get("row_index", 0) == row_index), {})
        minimum_terms = scope.get("minimum_terms")
        distinct_minimum = minimum_terms and set(minimum_terms) != set(scope["terms"])
        base_count = (len({project_identity(group["facts"]) for group in eligible
                          if any(condition["kind"] == "scope" and condition.get("row_index", 0) == row_index
                                 and set(condition.get("matched_terms", ())) & set(minimum_terms)
                                 for condition in group["result"]["conditions"])}) if distinct_minimum else len(eligible_projects))
        required = count["params"]["minimum"]
        full = count["params"].get("required_for_full", required)
        eligible_count = len(eligible_projects) if base_count >= required else base_count
        unused_extras = len(eligible_projects) - eligible_count
        per_row.append({
            "status": "satisfied" if base_count >= required else "insufficient",
            "attached_count": attached, "eligible_count": eligible_count,
            "pending_count": len(unique) - eligible_count, "duplicates_removed": duplicates,
            "required": required, "required_for_full": full,
            "shortfall_for_full": max(0, full - eligible_count, required - base_count),
            "row": count.get("row", ""), "row_index": row_index, "condition_id": count["condition_id"],
            "label": (f"{count.get('row', '') + '：' if count.get('row') and len(counts) > 1 else ''}"
                      f"已附 {attached} 包，可计独立项目 {eligible_count} 项，待核 {len(unique) - eligible_count} 项；"
                      f"要求至少 {required} 项" + (f"，满分需 {full} 项" if full > required else "") +
                      (f"；基础数量按{'或'.join(minimum_terms)}核对，已计 {base_count} 项" if distinct_minimum else "") +
                      (f"，另有 {unused_extras} 项增项待基础数量满足后计入" if unused_extras else ""))})
    top = per_row[0]
    return {**top, "rows": per_row,
            "label": "；".join(row["label"] for row in per_row) if len(per_row) > 1 else top["label"]}

