"""Recognize bidder-owned fields in source-backed forms."""
from __future__ import annotations

import re

from .slots import has_fill_marker
from .source_format_contracts import negative_fill_instruction


_BIDDER = r"(?:投标人|响应人|供应商)(?:名称|全称)?|单位名称|公司名称"
_REPRESENTATIVE = r"(?:法定代表人|法人代表)(?:姓名)?"
_OWN_ADDRESS = r"(?:投标人|响应人|供应商|单位|公司)(?:联系|注册)?地址"
_OTHER_OWNER = re.compile(r"^(?:招标人|采购人|发包人|业主|委托代理人|授权代理人|被授权人|项目经理|项目负责人)(?:名称|姓名)?[：:]|"
                          r"^[（(](?:招标人|采购人|发包人)(?:名称)?[）)]|^(?:受托人|代理人姓名)[：:]")
_FORM_LINE = re.compile(r"(?P<label>[^：:，,；;。！？\n\t_＿]{1,30})[：:](?P<blank>[ \t_＿\u3000]*)"
                        r"(?P<sign>[（(](?:加)?盖(?:单位|公)?章[）)]|[（(]签(?:字|名|章)[）)])?")
_COMPANY_FORM = re.compile(r"(?:投标函|响应函)(?:及(?:投标函|响应函)附录)?|"
                           r"法定代表人(?:[（(]单位负责人[）)])?身份证明(?:书)?")
_CANONICAL_AUTHORIZATION = re.compile(r"授权委托书(?:[（(]续[）)])?")
_AUTHORIZATION_FORM = re.compile(r"(?:法定代表人|法人代表)(?:[（(]单位负责人[）)])?\s*授权(?:委托)?书(?:[（(]续[）)])?")
_IDENTITY_NAME_LINE = re.compile(r"\s*姓\s*名[：:](?P<blank>[ \t_＿\u3000]*)(?=性\s*别[：:])")
_PENDING_LABEL = re.compile(r"(?:招标人|采购人|发包人)(?:名称)?|[（(](?:招标人|采购人|发包人)(?:名称)?[）)]|"
                            r"(?:委托|授权)代理人(?:姓名)?|(?:被授权人|受托人|代理人)(?:姓名)?|标段(?:名称|编号)?|(?:投标|响应)?(?:总)?报价|"
                            r"金额|工期|(?:投标|签署)?日期|(?:法定代表人)?签[字名章]|盖章|地址|注册地址|注册住所|"
                            r"姓名|(?:联系人|项目经理|项目负责人)(?:姓名)?")
_PROFILE_ALIASES = {
    "company_name": ("公司名称", "投标人名称", "响应人名称", "供应商名称", "单位名称", "company_name"),
    "legal_representative": ("法定代表人", "法定代表人姓名", "法人代表", "legal_representative"),
    "address": ("注册地址", "注册住所", "企业地址", "公司地址", "投标人地址", "地址", "registered_address", "address"),
    "established_date": ("成立日期", "成立时间", "设立日期", "established_date"),
    "registered_capital": ("注册资本", "注册资金", "registered_capital"),
    "unified_social_credit_code": ("统一社会信用代码", "unified_social_credit_code"),
    "bank_name": ("开户银行", "开户行", "开户银行名称", "银行名称", "bank_name"),
    "bank_account": ("银行账号", "银行帐号", "开户账号", "银行账户", "账号", "帐号", "bank_account"),
}
_BLANK = r"[ \t　_＿]*[_＿][ \t　_＿]*"
_BUYER = r"(?:招标人|采购人)(?:名称|全称)?"
_PROJECT = r"(?:招标|采购)?项目名称"
PROJECT_NUMBER_LABEL = r"(?:项目|招标|采购|询比|文件)编号"
TENDER_FORM_FIELDS = frozenset({"project_name", "project_number", "purchaser_name"})
_ESTABLISHED_DATE = re.compile(r"\s*成立(?:时间|日期)[：:](?P<blank>[ \t　_＿]*年[ \t　_＿]*月[ \t　_＿]*日)\s*")
_TENDER_INLINE = re.compile(rf"(?:{_BLANK})?[（(](?P<label>{_PROJECT}|{PROJECT_NUMBER_LABEL}|{_BUYER})[）)]")
_ADDRESSEE = re.compile(rf"\s*(?:致\s*)?(?P<slot>(?:{_BLANK})?[（(]{_BUYER}[）)])\s*[：:]")
_PROFILE_FORM = re.compile(r"(?:投标人|响应人|供应商|公司|企业)(?:基本情况|基本信息|企业概况|概况)(?:表)?")
_COMMITMENT_FORM = re.compile(r"[^。；！？]{0,24}承诺(?:函|书)(?:[（(](?:格式自拟|自拟格式)[）)])?")
_COMPANY_INLINE = rf"(?:{_BLANK})?[（(](?:{_BIDDER})[）)]|{_BLANK}"
_REP_INLINE = rf"(?:{_BLANK})?[（(](?:姓名|{_REPRESENTATIVE})[）)]|{_BLANK}"
_IDENTITY_CLAUSE = re.compile(
    rf"(?:(?P<self>本人|我)\s*(?P<person>{_REP_INLINE})\s*)?"
    rf"系\s*(?P<company>{_COMPANY_INLINE})\s*的法定代表人")
_AUTHORIZATION_AGENT_CAPTION = re.compile(r"[，,]\s*现委托\s*(?P<slot>[（(]姓名[）)])")
_PENDING_INLINE = re.compile(
    rf"(?P<label>[（(](?:(?:委托|授权)代理人(?:姓名)?|受托人(?:姓名)?|代理人姓名|被授权人(?:姓名)?|"
    rf"标段(?:名称|编号)?|(?:投标|响应)?(?:总)?报价|金额|工期|签[字名章]|盖章|(?:签署)?日期)[）)])|"
    rf"(?:委托|授权|受托人|(?:委托|授权)?代理人(?:姓名)?|被授权人|工期|[大小]写|报价|金额)"
    rf"\s*[：:]?\s*(?P<blank>{_BLANK}(?:[（(](?:代理人姓名|受托人姓名)[）)])?)")
_INLINE_FIELDS = {alias: field for field, aliases in _PROFILE_ALIASES.items()
                  for alias in aliases if alias not in {"地址", "法人代表", "账号", "帐号"} and alias.isascii() is False}
_INLINE_LABEL = "|".join(sorted(_INLINE_FIELDS, key=len, reverse=True))
_INLINE_PROFILE = re.compile(
    rf"(?:(?:^|(?<=[，,；;。\s])|(?<=本公司)|(?<=本单位)|(?<=本企业)|(?<=我公司)|(?<=投标人))"
    rf"\s*(?P<label>{_INLINE_LABEL})\s*(?:为|[：:])[ \t　]*(?P<blank>{_BLANK})"
    rf"(?=\s*(?:[，,；;。\n]|$))|(?P<caption>(?:{_BLANK})?[（(](?P<caption_label>{_INLINE_LABEL})[）)]))")


_BID_TERM_LABELS = {
    "service_period": r"(?:服务|履约|实施)(?:期限|周期)|项目期限",
    "work_duration": r"(?:总|计划|施工|建设|完工|交货)?工期|交货期(?:限)?",
    "quality": r"质量(?:要求|标准|目标|等级)|工程质量",
    "standards": r"(?:执行|适用|服务|技术)(?:的)?标准(?:及要求)?",
}
_BID_TERM_SOURCE_LABELS = {
    **_BID_TERM_LABELS,
    "work_duration": _BID_TERM_LABELS["work_duration"] + r"|(?:最长|最大|最高)工期|工期上限",
    "standards": _BID_TERM_LABELS["standards"] + r"|技术标准和要求|主要技术要求或技术方案",
}
_BID_TERM_WIDE_HEADINGS = {"技术标准和要求", "技术标准及要求", "主要技术要求或技术方案"}
_BID_TERM_STANDARD = re.compile(
    r"(?:符合|满足|执行|遵循|按照|依据|采用)[^。；！？]{0,100}(?:标准|规范|规程)(?:要求|规定)?"
    r"(?=[\s。，、；！？（(]|$|进行|开展|执行)|"
    r"《[^》]{0,100}(?:标准|规范|规程)(?!化)[^》]{0,60}》|"
    r"(?<![A-Za-z0-9])(?:GB(?:/T)?|JGJ(?:/T)?|SY/T|DL/T|ISO)\s*\d{2,}")
_BID_TERM_LOT = (r"(?:(?:第)?[A-Z0-9一二三四五六七八九十]+(?:标段|包件|标包|采购包|包)|"
                 r"(?:标段|包件|标包|采购包)\s*[A-Z0-9一二三四五六七八九十]+)")


def bid_term_field(label):
    """Recognize a bidder's proposed schedule or standard, separate from price and validity."""
    label = re.sub(r"\s+", "", label).rstrip("：:")
    return next((field for field, pattern in _BID_TERM_LABELS.items() if re.fullmatch(
        rf"(?:(?:投标|响应|承诺)的?)?(?:{pattern})(?:[（(](?:日历天|工作日|天|日|月|年)[）)])?", label)), None)


def bid_term_review_requirements(requirements):
    """Index exact, bounded N2 requirement quotes for checking unfilled response fields."""
    matches = {}
    for requirement in requirements:
        if requirement["category"] not in {"commercial", "technical"}:
            continue
        text = requirement["text"].strip()
        if len(text) > 300:
            continue
        for field, pattern in _BID_TERM_SOURCE_LABELS.items():
            heading = re.match(rf"(?:\d+(?:\.\d+)*[、.．]?\s*)?(?:{_BID_TERM_LOT}[、.．：:\s]*)?"
                               rf"(?P<label>{pattern})(?:[ \t]*[：:]|[ \t]*\n)\s*(?=\S)", text)
            if not heading:
                continue
            if heading["label"] in _BID_TERM_WIDE_HEADINGS and not _BID_TERM_STANDARD.search(text[heading.end():]):
                continue
            # Keep the entire scoped quote, including limits, conditions and catch-alls.
            matches.setdefault(field, []).append(requirement)
            break
    return matches


def bid_term_pending_issue(requirement_refs, candidates):
    value = {"reason": "该字段须由经办人确认本次拟承诺的内容。",
             "action": "对照招标要求确认本次承诺后填写原表。",
             "requirement_refs": requirement_refs}
    if candidates:
        quotes = list(dict.fromkeys(item["text"] for item in candidates))
        scope_pending = len(candidates) > 1 or any(re.search(_BID_TERM_LOT, quote) for quote in quotes)
        value.update(requirement_refs=list(dict.fromkeys([*requirement_refs,
                         *(item["requirement_id"] for item in candidates)])),
                     source_requirement="；".join(quotes),
                     action="逐条核对附录所列原文及各自适用的标段、包件或条件，确认本次承诺后填写原表。" if scope_pending else
                            "核对附录所列招标原文和适用条件，确认本次承诺后填写原表。")
    return value


def bidder_form(title, *, cover=False, parent_title=""):
    from .document_map import _bare_title

    bare = _bare_title(title).rstrip("：:")
    bare = re.sub(r"[（(]续[）)]$", "", bare)
    return (cover or bool(_COMPANY_FORM.fullmatch(bare) or bidder_authorization_form(title) or
                          _PROFILE_FORM.fullmatch(bare) or
                          _COMMITMENT_FORM.fullmatch(bare)) or
            bool(re.match(r"^(?:投标函|响应函)", _bare_title(parent_title)) and
                 re.match(r"^\s*\d+[.．、)）]", title) and re.search(r"本(?:投标函|响应函)", title)))


def bidder_authorization_form(title, *, canonical_only=False):
    from .document_map import _bare_title

    bare = _bare_title(title).rstrip("：:")
    return bool(_CANONICAL_AUTHORIZATION.fullmatch(bare) or not canonical_only and _AUTHORIZATION_FORM.fullmatch(bare))


def bidder_form_slot(text, address_owned=None, *, identity_form=False, letter=False):
    """Return one isolated labelled blank and its optional bidder fact key."""
    match = _FORM_LINE.fullmatch(text.strip("\r\n"))
    if not match:
        identity = _IDENTITY_NAME_LINE.match(text) if identity_form and address_owned is not False else None
        if identity:
            return *identity.span("blank"), "legal_representative", True
        return None
    label = re.sub(r"\s+", "", match["label"])
    field = None
    if re.fullmatch(_BUYER, label) and letter:
        field = "purchaser_name"
    elif re.fullmatch(_PROJECT, label):
        field = "project_name"
    elif re.fullmatch(PROJECT_NUMBER_LABEL, label):
        field = "project_number"
    elif re.fullmatch(_BIDDER, label):
        field = "company_name"
    elif re.fullmatch(_REPRESENTATIVE, label) and not match["sign"] and address_owned is not False:
        field = "legal_representative"
    elif re.fullmatch(_OWN_ADDRESS, label) or label in {"地址", "注册地址", "注册住所"} and address_owned:
        field = "address"
    elif address_owned is not False:
        profile_field = bidder_profile_field(label)
        if profile_field not in {"address", "company_name", "legal_representative"}:
            field = profile_field
    if not (field or match["sign"] or _PENDING_LABEL.fullmatch(label) or
            re.fullmatch(_REPRESENTATIVE, label)):
        return None
    return *match.span("blank"), field, bool(match["sign"])


def bidder_form_slots(text, address_owned=None, *, identity_form=False, authorization=False,
                      letter=False, cover=False, profile=False, prescribed=False):
    """Locate nonoverlapping source slots, preserving printed text around each fill."""
    if negative_fill_instruction(text):
        return []
    buyer = _ADDRESSEE.match(text) if letter or prescribed else None
    if buyer and not text[buyer.end():].strip():
        return [(*buyer.span("slot"), "purchaser_name", False)]
    if cover:
        project = re.match(rf"\s*(?P<slot>(?:{_BLANK})?[（(]项目名称[）)])", text)
        if project:
            slots = [(*project.span("slot"), "project_name", False)]
            lot = re.search(r"[（(]标段(?:名称|编号)?[）)]|[_＿]+(?=\s*标段)", text[project.end():])
            if lot:
                slots.append((project.end() + lot.start(), project.end() + lot.end(), None, False))
            elif re.match(r"\s+标段", text[project.end():]):
                # A bare lot label on the title line denotes a second slot.
                slots.append((project.end(), project.end(), "unselected_lot", False))
            return slots
    if identity_form and address_owned is not False and (date := _ESTABLISHED_DATE.fullmatch(text)):
        return [(*date.span("blank"), "established_date", False)]
    single = bidder_form_slot(text, address_owned, identity_form=identity_form, letter=letter or prescribed)
    if single is not None:
        return [single]
    slots = []
    if letter or cover or identity_form or authorization or prescribed:
        for match in _TENDER_INLINE.finditer(text):
            label = match["label"]
            if buyer and match.end() == buyer.end("slot"):
                slots.append((*buyer.span("slot"), "purchaser_name", False))
            else:
                slots.append((*match.span(), tender_form_field(label), False))
    if identity_form or authorization or letter or profile:
        for match in _IDENTITY_CLAUSE.finditer(text):
            before = text[:match.start()].rstrip()
            if match["self"] and re.search(r"(?:非|该|对方|受托人|委托代理人)[：:]?$", before):
                continue
            if match["person"]:
                slots.append((*match.span("person"), "legal_representative", False))
            # An unlabeled blank may belong to another subject. Require a
            # self-identification clause unless the bidder is named explicitly.
            if match["self"] or re.search(rf"[（(](?:{_BIDDER})[）)]", match["company"]):
                slots.append((*match.span("company"), "company_name", False))
            if authorization and match["self"] and (agent := _AUTHORIZATION_AGENT_CAPTION.match(text, match.end())):
                slots.append((*agent.span("slot"), "authorization_agent_caption", False))
        if address_owned is not False:
            for match in _INLINE_PROFILE.finditer(text):
                left, right = match.span("blank" if match["label"] else "caption")
                prior = re.split(r"[。；;]", text[:left])[-1]
                if re.search(r"委托代理人|代理人姓名|受托人|被授权人|招标人|采购人|历史业绩|项目简历", prior):
                    continue
                field = _INLINE_FIELDS[match["label"] or match["caption_label"]]
                if field == "legal_representative" and re.search(r"(?:签[字章名署]|盖章)\s*[：:]?\s*$", prior):
                    continue
                if not any(start < right and left < end for start, end, *_ in slots):
                    slots.append((left, right, field, False))
    for match in _PENDING_INLINE.finditer(text):
        left, right = match.span("label" if match["label"] else "blank")
        if not any(start < right and left < end for start, end, *_ in slots):
            slots.append((left, right, None, False))
    return sorted(slots)


def form_replacements(text, slots, values):
    fills = []
    for start, end, field, signing in slots:
        if field == "authorization_agent_caption":
            continue  # Keep the printed label and original blank for the agent's authorized name.
        if field in values:
            fills.append((start, end, values[field] + (" " if signing else "")))
        elif field in {"project_name", "project_number"}:
            continue  # Preserve the original line when the tender identity is unresolved.
        elif field == "unselected_lot":
            if "project_name" in values:
                fills.append((start, end, " 【待补】"))
        elif not signing or text[start:end].strip():
            fills.append((start, end, "【待补】"))
    return fills


def bidder_address_context(text, previous):
    label = re.sub(r"\s+", "", text)
    if _OTHER_OWNER.match(label):
        return False
    return True if re.match(rf"(?:{_BIDDER})[：:]", label) else previous


def _fact_field_evidence(candidates, accepted, matches, usable):
    return {"candidate_fact_ids": [fact["fact_id"] for fact in candidates],
            "authenticated_fact_ids": [fact["fact_id"] for fact in accepted],
            "source_refs": list(dict.fromkeys(ref for fact in accepted for ref in fact["source_refs"])),
            "status": ("unique_authenticated_value" if usable else "conflicting_authenticated_values" if len(matches) > 1 else
                       "company_identity_mismatch" if matches else "candidate_source_or_value_rejected" if candidates else
                       "fact_absent")}


def frozen_bidder_values(facts, sources, company_name, *, evidence=None):
    facts = tuple(facts)
    values = {}
    for field, aliases in _PROFILE_ALIASES.items():
        candidates = [fact for fact in facts if fact["label"] in aliases]
        accepted = [fact for fact in candidates if fact["value"].strip()
                    and not has_fill_marker(fact["value"]) and not re.search(r"待补|待核|[\r\n\t]", fact["value"])
                    and fact["source_refs"] and all(
                        ref in sources and sources[ref]["kind"] in {"company_material", "manual_input"}
                        and sources[ref].get("provenance") != "derived_from_bid" for ref in fact["source_refs"])]
        matches = {fact["value"] for fact in accepted}
        usable = len(matches) == 1 and (field != "company_name" or company_name in matches)
        if evidence is not None:
            evidence[field] = _fact_field_evidence(candidates, accepted, matches, usable)
        if usable:
            values[field] = next(iter(matches))
    return values


def frozen_tender_form_values(facts, sources, *, evidence=None):
    facts = tuple(facts)
    values = {}
    for label in sorted(TENDER_FORM_FIELDS):
        candidates = [fact for fact in facts if fact["label"] == label]
        accepted = [fact for fact in candidates if fact["source_refs"] and all(
            sources.get(ref, {}).get("kind") == "tender"
            and sources[ref].get("provenance") in {"original", "synthetic"} for ref in fact["source_refs"])]
        matches = {fact["value"] for fact in accepted}
        usable = len(matches) == 1
        if evidence is not None:
            evidence[label] = _fact_field_evidence(candidates, accepted, matches, usable)
        if usable:
            values[label] = next(iter(matches))
    return values


def bidder_profile_field(label):
    """Map an exact profile table label to a frozen fact key."""
    label = re.sub(r"\s+", "", label).rstrip("：:")
    if label in {"账号", "帐号"}:
        return "bank_account"
    return next((field for field, aliases in _PROFILE_ALIASES.items() if label in aliases), None)


def bidder_profile_form(title):
    from .response_outline import format_key

    return bool(_PROFILE_FORM.fullmatch(format_key(title)))


def historical_record_form(title):
    from .response_outline import format_key

    key = format_key(title)
    return bool(not _COMMITMENT_FORM.fullmatch(key) and re.search(
        r"历史(?:项目|工程|业绩)|类似(?:项目|工程|业绩)|(?:近年|已完成|在建|新承接).{0,12}(?:项目|工程|业绩)|"
        r"业绩(?:材料|统计|汇总|一览|证明|情况)|简历", key))


def commitment_form(title):
    from .response_outline import format_key

    return bool(_COMMITMENT_FORM.fullmatch(format_key(title)))


def tender_form_field(label):
    label = re.sub(r"\s+", "", label).rstrip("：:")
    if re.fullmatch(_PROJECT, label):
        return "project_name"
    if re.fullmatch(PROJECT_NUMBER_LABEL, label):
        return "project_number"
    if re.fullmatch(_BUYER, label):
        return "purchaser_name"
    return None
