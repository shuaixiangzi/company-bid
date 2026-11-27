"""Recognize bidder-owned fields in source-backed forms."""
from __future__ import annotations

import re

from .slots import has_fill_marker


_BIDDER = r"(?:投标人|响应人|供应商)(?:名称|全称)?|单位名称|公司名称"
_REPRESENTATIVE = r"(?:法定代表人|法人代表)(?:姓名)?"
_OWN_ADDRESS = r"(?:投标人|响应人|供应商|单位|公司)(?:联系|注册)?地址"
_OTHER_OWNER = re.compile(r"^(?:招标人|采购人|发包人|业主|委托代理人|授权代理人|被授权人|项目经理|项目负责人)(?:名称|姓名)?[：:]|"
                          r"^[（(](?:招标人|采购人|发包人)(?:名称)?[）)]")
_FORM_LINE = re.compile(r"(?P<label>[^：:，,；;。！？\n\t_＿]{1,30})[：:](?P<blank>[ \t_＿\u3000]*)"
                        r"(?P<sign>[（(](?:加)?盖(?:单位|公)?章[）)]|[（(]签(?:字|名|章)[）)])?")
_COMPANY_FORM = re.compile(r"(?:投标函|响应函)(?:及(?:投标函|响应函)附录)?|"
                           r"法定代表人(?:[（(]单位负责人[）)])?身份证明(?:书)?|授权委托书")
_IDENTITY_NAME_LINE = re.compile(r"\s*姓\s*名[：:](?P<blank>[ \t_＿\u3000]*)(?=性\s*别[：:])")
_PENDING_LABEL = re.compile(r"(?:招标人|采购人|发包人)(?:名称)?|[（(](?:招标人|采购人|发包人)(?:名称)?[）)]|"
                            r"(?:委托|授权)代理人(?:姓名)?|被授权人(?:姓名)?|标段(?:名称|编号)?|(?:投标|响应)?(?:总)?报价|"
                            r"金额|(?:投标|签署)?日期|(?:法定代表人)?签[字名章]|盖章|地址|注册地址|注册住所|"
                            r"姓名|(?:联系人|项目经理|项目负责人)(?:姓名)?")
_PROFILE_ALIASES = {
    "company_name": ("公司名称", "投标人名称", "响应人名称", "供应商名称", "单位名称", "company_name"),
    "legal_representative": ("法定代表人", "法定代表人姓名", "法人代表", "legal_representative"),
    "address": ("注册地址", "注册住所", "企业地址", "公司地址", "投标人地址", "地址", "registered_address", "address"),
}


def bidder_form(title, *, cover=False, parent_title=""):
    from .document_map import _bare_title

    bare = _bare_title(title).rstrip("：:")
    bare = re.sub(r"[（(]续[）)]$", "", bare)
    return (cover or bool(_COMPANY_FORM.fullmatch(bare)) or
            bool(re.match(r"^(?:投标函|响应函)", _bare_title(parent_title)) and
                 re.match(r"^\s*\d+[.．、)）]", title) and re.search(r"本(?:投标函|响应函)", title)))


def bidder_form_slot(text, address_owned=None, *, identity_form=False):
    """Return one isolated labelled blank and its optional bidder fact key."""
    match = _FORM_LINE.fullmatch(text.strip("\r\n"))
    if not match:
        identity = _IDENTITY_NAME_LINE.match(text) if identity_form and address_owned is not False else None
        if identity:
            return *identity.span("blank"), "legal_representative", True
        return None
    label = re.sub(r"\s+", "", match["label"])
    field = None
    if re.fullmatch(_BIDDER, label):
        field = "company_name"
    elif re.fullmatch(_REPRESENTATIVE, label) and not match["sign"] and address_owned is not False:
        field = "legal_representative"
    elif re.fullmatch(_OWN_ADDRESS, label) or label in {"地址", "注册地址", "注册住所"} and address_owned:
        field = "address"
    if not (field or match["sign"] or _PENDING_LABEL.fullmatch(label) or
            re.fullmatch(_REPRESENTATIVE, label)):
        return None
    return *match.span("blank"), field, bool(match["sign"])


def bidder_address_context(text, previous):
    label = re.sub(r"\s+", "", text)
    if _OTHER_OWNER.match(label):
        return False
    return True if re.match(rf"(?:{_BIDDER})[：:]", label) else previous


def frozen_bidder_values(facts, sources, company_name):
    facts = tuple(facts)
    values = {}
    for field, aliases in _PROFILE_ALIASES.items():
        matches = {f["value"] for f in facts if f["label"] in aliases and f["value"].strip() and
                   not has_fill_marker(f["value"]) and not re.search(r"待补|待核|[\r\n\t]", f["value"]) and
                   all(ref in sources and sources[ref]["kind"] in {"company_material", "manual_input"} and
                       sources[ref].get("provenance") != "derived_from_bid" for ref in f["source_refs"])}
        if len(matches) == 1 and (field != "company_name" or company_name in matches):
            values[field] = matches.pop()
    return values
