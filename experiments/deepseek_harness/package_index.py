"""Package-level structured archive cards and hybrid retrieval for 1,000+ scale."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import date
from itertools import chain
import logging
import math
from operator import ge, le
import re
import struct
import unicodedata

from company_bid.archive_fact_verifier import as_truthy_bool
from company_bid.archive_personnel import (
    DispatchFilter, DispatchStatus, EmploymentStatus, FilterMode, PERSONNEL_GAPS, personnel_fields,
)
from company_bid.personnel_roles import (
    is_non_technical_signatory_role,
    normalize_personnel_role_category,
    parse_required_role,
    role_matches_requirement,
)

CARD_SCHEMA_VERSION = "bid.package-cards.v1"
_LOGGER = logging.getLogger(__name__)
_DISPATCH_RANK = {"available": 2, "unknown": 1, "assigned": 0, "restricted": 0}
_PERFORMANCE_REQUIREMENTS = {
    "require_contract_stamp": "has_contract_stamp", "require_invoice": "has_invoice",
    "require_acceptance": "has_acceptance", "require_award_notice": "has_award_notice",
}
_PERFORMANCE_GAPS = {"has_cover": "合同首页", "has_scope": "合同范围/内容页", "has_contract_stamp": "合同双方签章页",
                     "has_invoice": "对应合同发票", "has_award_notice": "中标/成交通知书"}
_PERSONNEL_ROLES = {"has_social_security": "has_recent_social_security", "has_labor_contract": "has_labor_contract"}

_TITLE_RANK = {"初级": 1, "助理": 1, "中级": 2, "副高": 3, "高级": 3, "正高": 4}
_CP_RANK = {"CP1": 1, "CPL1": 1, "CP2": 2, "CPL2": 2, "CP3": 3, "CPL3": 3, "CP4": 4, "CPL4": 4}

_YEAR_RE = re.compile(r"签订年份[：:]\s*((?:19|20)\d{2}|2100)(?!\d)")
_DATE_RE = re.compile(r"(?:签订|签署|签约)日期[：:]\s*(20\d{2})[-./年](\d{1,2})[-./月](\d{1,2})")
_AMOUNT_RE = re.compile(r"合同金额[（(]万元[）)][：:]\s*([0-9]+(?:\.[0-9]+)?)(?=[ \t]*(?:[|\n]|$))")
_OWNER_RE = re.compile(r"业主/采购单位[：:]\s*([^|\n]+)")
_SCOPE_RE = re.compile(r"服务范围/专业[：:]\s*([^|\n]+)")
_NOTE_RE = re.compile(r"补充说明[：:]\s*([^|\n]+)")
_PERSON_RE = re.compile(r"人员姓名[：:]\s*([^|\n]+)")
_ROLE_HINT_RE = re.compile(r"岗位/专业角色[：:]\s*([^|\n]+)")
_LEVEL_RE = re.compile(r"资质/职称等级[：:]\s*([^|\n]+)")
_CERT_RE = re.compile(r"证书名称[：:]\s*([^|\n]+)")
_PAGE_ROLE_PAREN_RE = re.compile(r"第\s*\d+/\d+\s*页[：:]\s*[^）)]*?[－-]\s*([^）)]+)")
_PAGE_ROLE_FIELD_RE = re.compile(r"页面/文件角色[：:]\s*([^|\n]+)")
_NEGATIVE_ROLE = re.compile(r"缺失|待补|未见|示例|(?:缺|无|未)(?:少|提交|提供)?(?:合同签章页|发票|验收|中标通知书|社保|劳动合同)")
_PM_ATTEST_RE = re.compile(r"项目经理[：:]\s*([\u4e00-\u9fff]{2,4})")
_VALID_UNTIL_RE = re.compile(r"有效期[^0-9]{0,6}(20\d{2}[-年./]\d{1,2}(?:[-月./]\d{1,2})?)")

_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._/-]*")
_OWNER_SPLIT_RE = re.compile(r"[\s,，、;；/|]+|(?<=[\u4e00-\u9fff])或(?=[\u4e00-\u9fff])")
# Generic cross-industry contract/engineering boilerplate bigrams that do not establish specialty match
_GENERIC_DOMAIN_TERMS = frozenset({
    "施工", "工程", "项目", "合同", "服务", "采购", "供货", "材料", "设备", "系统",
    "技术", "建设", "管理", "改造", "治理", "维护", "检测", "评价", "评估", "咨询",
    "设计", "安装", "调试", "公司", "有限", "责任", "集团", "分公", "公司", "综合",
    "专业", "方案", "标准", "要求", "业绩", "类似", "同类", "年度", "产品", "购销",
    "万元", "单位", "工作", "内容", "主要", "相关", "配套", "附属", "配件", "现场",
    "运行", "安全", "质量", "检验", "测试", "保护", "防护", "整改", "隐患", "项目",
    "承包", "总承", "分包", "投标", "响应", "招标", "供应", "甲方", "乙方", "业主",
})
LOCAL_SEMANTIC_CONFIDENCE_FLOOR = 0.50
LOCAL_LOW_CONFIDENCE_HINT = (
    "库内未检索到与本查询专业高度匹配的业绩/档案（仅存在弱语义参考候选，请核对关键词或确认为本公司缺项，禁止强行凑数）。"
)


def _parse_owner_terms(owner: str | None) -> list[str]:
    raw = _norm(owner).casefold()
    if not raw:
        return []
    return [tok.strip() for tok in _OWNER_SPLIT_RE.split(raw) if len(tok.strip()) >= 2]


def _domain_lexical_hits(query: str, text_compact: str) -> int:
    """Count non-generic domain token overlaps between query and a candidate document."""
    q_norm = _norm(query).casefold()
    if not q_norm or not text_compact:
        return 0
    hits = 0
    for tok in set(_ASCII_TOKEN_RE.findall(q_norm)):
        if len(tok) >= 2 and tok in text_compact:
            hits += 1
    seen_bi: set[str] = set()
    for seg in _CJK_RE.findall(q_norm):
        if len(seg) < 2:
            continue
        for i in range(len(seg) - 1):
            bi = seg[i:i + 2]
            if bi in seen_bi or bi in _GENERIC_DOMAIN_TERMS:
                continue
            seen_bi.add(bi)
            if bi in text_compact:
                hits += 1
    return hits


def _norm(text: str | None) -> str:
    return unicodedata.normalize("NFKC", text or "").strip()


_CP_CERT_FAMILY = frozenset({"cp1", "cp2", "cp3", "cp4"})
_TITLE_CERT_FAMILY = frozenset({
    "初级", "中级", "高级", "正高",
    "助理工程师", "工程师", "高级工程师", "正高级工程师",
})


def cert_keywords_match(haystack: str, req_certs: list[str] | tuple[str, ...]) -> bool:
    """Match personnel certificate keywords with family-aware OR for mutually exclusive tiers.

    Mutually exclusive CP grades (CP1..CP4) or title tiers (初级/中级/高级/正高) passed together
    in `cert_keywords` (e.g. `['CP2', 'CP3', 'CP4']`) match if ANY tier in that family is present,
    while distinct certificate requirements (e.g. `['CP3', '安全']` or `['建造师', '安全']`) still
    require ALL families/keywords to match.
    """
    hay = _norm(haystack).casefold()
    cp_reqs: list[str] = []
    title_reqs: list[str] = []
    other_reqs: list[str] = []
    for raw in req_certs:
        tok = _norm(raw).casefold()
        if not tok:
            continue
        if tok in _CP_CERT_FAMILY:
            cp_reqs.append(tok)
        elif tok in _TITLE_CERT_FAMILY:
            title_reqs.append(tok)
        else:
            other_reqs.append(tok)
    if cp_reqs and not any(re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", hay) for k in cp_reqs):
        return False
    if title_reqs and not any(k in hay for k in title_reqs):
        return False
    return all(k in hay for k in other_reqs)


def _one_value(values):
    distinct = set(values)
    return next(iter(distinct)) if len(distinct) == 1 else None


def _structured_facts(group, pages):
    return [row["structured_facts"] for row in [group, *pages] if isinstance(row.get("structured_facts"), dict)]


def _values(facts, key):
    return [row[key] for row in facts if key in row and row[key] not in (None, "")]


def _registered_text(facts, key, description, pattern):
    values = [_norm(value) for value in _values(facts, key) if isinstance(value, str) and _norm(value)]
    if values:
        return _one_value(values)
    return found.group(1).strip() if (found := pattern.search(description)) else None


def _extract_page_role_text(row: dict) -> str:
    """Return the per-page role caption (not the group-wide tag bag)."""
    desc = _norm(row.get("description", ""))
    parts = []
    if m := _PAGE_ROLE_PAREN_RE.search(desc):
        parts.append(m.group(1).strip())
    if m := _PAGE_ROLE_FIELD_RE.search(desc):
        parts.append(m.group(1).strip())
    if row.get("page_role"):
        parts.append(_norm(str(row["page_role"])))
    labels = re.split(r"[、|]", " | ".join(parts) if parts else _norm(row.get("title", "")))
    return " | ".join(label for label in labels if not _NEGATIVE_ROLE.search(label))


def _classify_performance_page(role_text: str, ocr_text: str = "") -> set[str]:
    """Deterministically classify one evidence page's role; never confuse acceptance with contract stamp."""
    roles = set()
    rt = role_text
    combined = f"{rt}\n{ocr_text[:600]}"
    if any(k in rt for k in ("合同首页", "合同封面", "正文首页")):
        roles.add("cover")
    if any(k in rt for k in ("范围", "工程内容", "工作内容", "服务内容", "合同标的", "项目概况")):
        roles.add("scope")
    if any(k in rt for k in ("金额", "合同价", "价款", "工程款")):
        roles.add("amount")
    if any(k in rt for k in ("合同签署页", "合同签章页", "签字盖章页", "签署盖章页")):
        roles.add("contract_stamp")
    if any(k in rt for k in ("发票", "增值税")):
        roles.add("invoice")
    if any(k in rt for k in ("验收", "完工报告", "竣工", "交工")):
        roles.add("acceptance")
    if any(k in rt for k in ("中标通知书", "成交通知书")):
        roles.add("award_notice")
    if "用户证明" in rt:
        roles.add("user_proof")

    # Conservative OCR-assisted fallback ONLY for clear unambiguous headers when catalog role text lacked it
    if not roles and ocr_text:
        head = ocr_text[:400]
        if any(k in head for k in ("签字盖章页", "以下为签署页", "合同专用章")):
            roles.add("contract_stamp")
        if any(k in head for k in ("增值税专用发票", "增值税普通发票", "电子发票")):
            roles.add("invoice")
        if any(k in head for k in ("验收报告", "验收证明", "竣工验收", "交工验收单", "完工报告")):
            roles.add("acceptance")
        if any(k in head for k in ("中标通知书", "成交通知书")):
            roles.add("award_notice")
    # Also check OCR for embedded scope/amount on combined cover+scope pages
    if "cover" in roles and any(k in combined for k in ("委托范围", "工程概况", "承包范围", "工程内容")):
        roles.add("scope")
    return roles


def _page_ocr_text(page: dict, ocr_by_sha: dict) -> str:
    sha = page.get("sha256", "")
    pdf_page = page.get("pdf_page")
    if pdf_page is not None:
        return ocr_by_sha.get((sha, int(pdf_page)), "")
    return ocr_by_sha.get(sha, "")


def _build_performance_card(group: dict, pages: list[dict], ocr_by_sha: dict) -> dict:
    descs = [_norm(p.get("description", "")) for p in pages]
    joined_desc = "\n".join(descs)
    ocrs = [_page_ocr_text(p, ocr_by_sha) for p in pages]
    joined_ocr = "\n".join(o for o in ocrs if o)

    facts = _structured_facts(group, pages)
    owner = _registered_text(facts, "client_name", joined_desc, _OWNER_RE)
    client_contact_name = _registered_text(facts, "client_contact_name", "", _OWNER_RE)
    client_contact_phone = _registered_text(facts, "client_contact_phone", "", _OWNER_RE)
    service_start_date = _registered_text(facts, "service_start_date", "", _OWNER_RE)
    service_end_date = _registered_text(facts, "service_end_date", "", _OWNER_RE)
    scope = _registered_text(facts, "service_scope", joined_desc, _SCOPE_RE)
    project_overview = _registered_text(facts, "project_overview", "", _SCOPE_RE)
    note = _registered_text(facts, "remarks", joined_desc, _NOTE_RE) or ""
    years = _YEAR_RE.findall(joined_desc) + [str(year) for year in _values(facts, "signed_year")
                                           if re.fullmatch(r"(?:19|20)\d{2}|2100", str(year))]
    sign_year = _one_value(map(int, years))
    amounts = [float(value) for value in _AMOUNT_RE.findall(joined_desc)]
    for value in _values(facts, "contract_amount_wan"):
        if type(value) in {int, float} or isinstance(value, str) and re.fullmatch(r"\d+(?:\.\d+)?", value):
            amounts.append(float(str(value)))
    amount_wan = _one_value(value for value in amounts if math.isfinite(value) and value >= 0)
    sign_date = None
    if date_parts := _one_value(_DATE_RE.findall(joined_ocr)):
        try:
            signed = date(*map(int, date_parts))
        except ValueError:
            pass
        else:
            sign_date = signed.isoformat()
            if not years:
                sign_year = signed.year

    role_map: dict[str, list[str]] = {
        "cover": [], "scope": [], "amount": [], "contract_stamp": [],
        "invoice": [], "acceptance": [], "award_notice": [], "user_proof": [],
    }
    for page, ocr_text in zip(pages, ocrs):
        eid = page["evidence_id"]
        role_text = _extract_page_role_text(page)
        for role in _classify_performance_page(role_text, ocr_text):
            if eid not in role_map[role]:
                role_map[role].append(eid)

    page_roles = {f"has_{k}": bool(v) for k, v in role_map.items()}
    for flag in ("has_award_notice", "has_acceptance", "has_contract_stamp", "has_invoice"):
        page_roles[flag] |= any(as_truthy_bool(value) for value in _values(facts, flag))
    personnel_roles: list[dict] = []
    seen_pr: set[tuple[str, str]] = set()
    for pr in (group.get("personnel_roles") or ()):
        if not isinstance(pr, dict):
            continue
        bstatus = str(pr.get("binding_status") or ("confirmed" if pr.get("person_entity_id") else "unlinked"))
        if bstatus == "external_ignored":
            continue
        pname = _norm(pr.get("person_name"))
        if len(pname) < 2 or is_non_technical_signatory_role(pr.get("role_name")):
            continue
        rcat, rname = normalize_personnel_role_category(pr.get("role_name"), pr.get("role_category"))
        if (pname, rcat) in seen_pr:
            continue
        seen_pr.add((pname, rcat))
        ev_src = str(pr.get("evidence_source") or "document_attested")
        if ev_src not in {"document_attested", "manual_claimed"}:
            ev_src = "document_attested"
        personnel_roles.append({
            "person_entity_id": _norm(pr.get("person_entity_id")) or None,
            "person_name": pname,
            "role_category": rcat,
            "role_name": rname,
            "binding_status": bstatus,
            "evidence_source": ev_src,
            "source_pages": [int(p) for p in (pr.get("source_pages") or ()) if isinstance(p, int)],
        })

    pm_set = set(_PM_ATTEST_RE.findall(joined_ocr))
    for raw_pm in _values(facts, "project_manager_name"):
        pm_clean = _norm(str(raw_pm))
        if 2 <= len(pm_clean) <= 12:
            pm_set.add(pm_clean)
    for pm_clean in sorted(pm_set):
        if (pm_clean, "project_manager") not in seen_pr:
            seen_pr.add((pm_clean, "project_manager"))
            personnel_roles.append({
                "person_entity_id": None,
                "person_name": pm_clean,
                "role_category": "project_manager",
                "role_name": "项目经理",
                "binding_status": "unlinked",
                "evidence_source": "document_attested",
                "source_pages": [],
            })
    pm_names = sorted({
        r["person_name"] for r in personnel_roles if r["role_category"] == "project_manager"
    })

    sub_items = [
        {
            "discipline_tag": _norm(si.get("discipline_tag")),
            "title_or_summary": _norm(si.get("title_or_summary")),
            "amount_wan": si.get("amount_wan"),
            "source_pages": list(si.get("source_pages") or ()),
        }
        for si in (group.get("sub_items") or ())
        if isinstance(si, dict) and _norm(si.get("title_or_summary"))
    ]

    known_gaps = []
    if page_roles["has_cover"] and ("替代单独封面" in note or "正文首" in joined_desc):
        known_gaps.append("无独立合同封面页（以正文首页替代，严审时待核）")

    return {
        "kind": "performance",
        "group_id": group["group_id"],
        "title": _norm(group.get("title", "")),
        "category": group.get("category", "performance_contract"),
        "owner": owner,
        "client_contact_name": client_contact_name,
        "client_contact_phone": client_contact_phone,
        "sign_year": sign_year,
        "sign_date": sign_date,
        "service_start_date": service_start_date,
        "service_end_date": service_end_date,
        "amount_wan": amount_wan,
        "scope_summary": scope or _norm(group.get("title", "")),
        "project_overview": project_overview,
        "note": note,
        "evidence_ids": list(group.get("evidence_ids", [])),
        "page_count": len(pages),
        "page_roles": page_roles,
        "page_role_map": {k: v for k, v in role_map.items() if v},
        "pm_names": pm_names,
        "personnel_roles": personnel_roles,
        "sub_items": sub_items,
        "known_gaps": known_gaps,
        "verification_status": "auto_indexed",
    }


def _build_personnel_card(group: dict, pages: list[dict], ocr_by_sha: dict) -> dict:
    descs = [_norm(p.get("description", "")) for p in pages]
    joined_desc = "\n".join(descs)
    ocrs = [_page_ocr_text(p, ocr_by_sha) for p in pages]
    joined_all = joined_desc + "\n" + "\n".join(ocrs)

    facts = _structured_facts(group, pages)
    person_name = (_registered_text(facts, "person_name", joined_desc, _PERSON_RE)
                   or _norm(group.get("title", "")).split("·")[0].strip())
    role_hint = _registered_text(facts, "role_title", joined_desc, _ROLE_HINT_RE)
    _NO_FALLBACK_RE = re.compile(r"(?!)")
    resume_profile = {
        key: _registered_text(facts, key, "", _NO_FALLBACK_RE)
        for key in (
            "gender", "birth_month", "phone", "work_start_year",
            "education", "graduation_year", "graduation_school", "graduation_major",
            "title_level", "title_major", "title_cert_no",
            "registered_cert_name", "registered_major", "registered_cert_no",
            "safety_cert_no", "certificate_no", "initial_issue_date", "social_security_period",
        )
    }

    certs = []
    for p in pages:
        desc = _norm(p.get("description", ""))
        if m := re.search(r"第\s*\d+/\d+\s*页[：:]\s*([^）)]+)", desc):
            label = m.group(1).strip()
            if label and label not in certs:
                certs.append(label)
        elif m := _CERT_RE.search(desc):
            label = m.group(1).strip()
            if label and label not in certs:
                certs.append(label)

    certs = list(dict.fromkeys([
        *(_norm(c) for c in certs if _norm(c)),
        *(_norm(name) for name in _values(facts, "certificate_name") if isinstance(name, str) and _norm(name)),
        *([resume_profile["registered_cert_name"]] if resume_profile.get("registered_cert_name") else []),
    ]))
    levels = [
        *[f"职称等级:{value}" for value in _values(facts, "certificate_level") if isinstance(value, str)],
        *[f"职称等级:{value}" for value in _values(facts, "title_level") if isinstance(value, str)],
        *[str(value) for value in _values(facts, "cp_level") if isinstance(value, str)],
    ]
    joined_all += "\n" + "\n".join([*certs, *levels])
    # Extract highest title & CP level conservatively from descriptions/OCR
    highest_title = None
    best_title_rank = 0
    for kw, rank in _TITLE_RANK.items():
        if (f"{kw}职称" in joined_all or f"{kw}工程师" in joined_all
                or f"职称等级：{kw}" in joined_all or f"职称等级:{kw}" in joined_all):
            if rank > best_title_rank:
                best_title_rank = rank
                highest_title = "正高" if rank == 4 else ("高级" if rank == 3 else ("中级" if rank == 2 else "初级"))
    if highest_title is None and resume_profile.get("title_level"):
        tl = resume_profile["title_level"]
        for kw, rank in _TITLE_RANK.items():
            if kw in tl:
                if rank > best_title_rank:
                    best_title_rank = rank
                    highest_title = "正高" if rank == 4 else ("高级" if rank == 3 else ("中级" if rank == 2 else "初级"))
        if highest_title is None and "工程师" in tl and not any(k in tl for k in ("助理", "初级", "高级", "正高")):
            highest_title = "中级"

    cp_level = None
    best_cp_rank = 0
    for m in re.finditer(r"(?<![a-z0-9])(CPL?[1-4])(?![a-z0-9])", joined_all, re.I):
        code = m.group(1).upper()
        rank = _CP_RANK.get(code, 0)
        if rank > best_cp_rank:
            best_cp_rank = rank
            cp_level = code

    page_role_texts = [_extract_page_role_text(p) for p in pages]
    has_labor = (
        any("劳动合同" in t for t in page_role_texts)
        or any(as_truthy_bool(v) for v in _values(facts, "has_labor_contract"))
    )
    has_ss = (
        any(any(k in t for k in ("社保", "社会保险", "参保证明", "缴费证明")) for t in page_role_texts)
        or any(as_truthy_bool(v) for v in _values(facts, "has_social_security"))
    )

    known_gaps = ["按本标要求核对原图证书是否需补盖公章", "档案岗位仅作历史参考，本标实际拟派岗位须经办确认"]

    return {
        "kind": "personnel",
        "group_id": group["group_id"],
        "person_name": person_name,
        "title": _norm(group.get("title", "")),
        "category": group.get("category", "personnel_social_security"),
        "historical_role_hint": role_hint,
        "certificates": certs,
        "highest_title": highest_title,
        "cp_level": cp_level,
        **{k: v for k, v in resume_profile.items() if v is not None},
        "has_labor_contract": has_labor,
        "has_recent_social_security": has_ss,
        "pm_performance_groups": [],
        "evidence_ids": list(group.get("evidence_ids", [])),
        "page_count": len(pages),
        "known_gaps": known_gaps,
        "verification_status": "auto_indexed",
        **personnel_fields(facts),
    }


def _build_general_card(group: dict, pages: list[dict], ocr_by_sha: dict) -> dict:
    cat = group.get("category", "other")
    descs = [_norm(p.get("description", "")) for p in pages]
    joined_desc = "\n".join(descs)
    joined_ocr = "\n".join(_page_ocr_text(p, ocr_by_sha) for p in pages)
    level = m.group(1).strip() if (m := _LEVEL_RE.search(joined_desc)) else None
    valid_until = m.group(1).strip() if (m := _VALID_UNTIL_RE.search(joined_desc + "\n" + joined_ocr)) else None
    known_gaps = []
    if cat == "financial_audit":
        role_texts = " ".join(_extract_page_role_text(p) for p in pages)
        if "附注" not in role_texts and "附注" not in joined_ocr:
            known_gaps.append("未见财务报表附注页（若招标要求须补齐）")
        if "营业执照" not in role_texts and "执业证书" not in role_texts:
            known_gaps.append("未见审计机构营业执照及注册会计师执业证书页（若招标要求须补齐）")
    return {
        "kind": cat,
        "group_id": group["group_id"],
        "title": _norm(group.get("title", "")),
        "category": cat,
        "level": level,
        "valid_until": valid_until,
        "evidence_ids": list(group.get("evidence_ids", [])),
        "page_count": len(pages),
        "known_gaps": known_gaps,
        "verification_status": "auto_indexed",
    }


def _apply_verified_overlay(card: dict, overlay: dict) -> dict:
    """Merge a hash-bound human-verified card overlay onto an auto-indexed card."""
    merged = dict(card)
    for key in (
        "owner", "client_contact_name", "client_contact_phone", "sign_year", "sign_date",
        "service_start_date", "service_end_date", "amount_wan", "scope_summary", "project_overview", "note",
        "pm_names", "known_gaps", "person_name", "gender", "birth_month", "phone", "work_start_year",
        "education", "graduation_year", "graduation_school", "graduation_major",
        "title_level", "title_major", "title_cert_no",
        "registered_cert_name", "registered_major", "registered_cert_no",
        "safety_cert_no", "certificate_no", "initial_issue_date", "social_security_period",
        "certificates", "highest_title", "cp_level", "has_labor_contract", "has_recent_social_security",
        "pm_performance_groups", "level", "valid_until",
    ):
        if key in overlay:
            merged[key] = overlay[key]
    if isinstance(overlay.get("page_roles"), dict):
        merged["page_roles"] = {**merged.get("page_roles", {}), **overlay["page_roles"]}
    merged["verified_absent_roles"] = overlay.get("verified_absent_roles") or []
    if card["kind"] == "personnel":
        merged.update(personnel_fields([card], overlay))
    status = overlay.get("verification_status", "human_verified")
    if status in {"human_verified", "auto_indexed", "unverified"}:
        merged["verification_status"] = status
    return merged


def _absent_roles(card):
    aliases = {"has_recent_social_security": "has_social_security", "recent_social_security": "has_social_security"}
    return {aliases.get(role, role if role.startswith("has_") else "has_" + role)
            for role in card.get("verified_absent_roles", [])}


def _finalize_card(card, overlay):
    absent = _absent_roles(card)
    if card["kind"] == "performance":
        roles = card["page_roles"]
        if card["verification_status"] == "human_verified" and isinstance(overlay.get("page_roles"), dict):
            absent.update(set(_PERFORMANCE_REQUIREMENTS.values()) - overlay["page_roles"].keys())
        for flag in roles.keys() & absent:
            roles[flag] = False
        card["page_role_map"] = {key: ids for key, ids in card["page_role_map"].items() if roles[f"has_{key}"]}
        gaps = list(card["known_gaps"] or [])
        for flag, label in _PERFORMANCE_GAPS.items():
            if not roles[flag]:
                confirmed_absent = flag in absent or card["verification_status"] == "human_verified"
                gaps.append(f"人工核验确认档案缺{label}" if confirmed_absent else f"档案未标注{label}，请核对原件")
        card["known_gaps"] = list(dict.fromkeys(gaps))
    elif card["kind"] == "personnel":
        gaps = list(card["known_gaps"] or [])
        marks = overlay.get("page_roles")
        for flag, key in _PERSONNEL_ROLES.items():
            if isinstance(marks, dict):
                if flag in marks or key in marks:
                    card[key] = marks.get(flag, marks.get(key)) is True
                elif key not in overlay and card["verification_status"] == "human_verified":
                    card[key] = False
            if flag in absent:
                card[key] = False
            if not card[key]:
                label = "社保缴费证明" if flag == "has_social_security" else "劳动合同"
                confirmed_absent = flag in absent or card["verification_status"] == "human_verified"
                gaps.append(f"人工核验确认档案缺{label}" if confirmed_absent else f"档案未标注{label}，请核对原件")
        if "unknown" in (card["employment_status"], card["dispatch_status"]):
            gaps.append(PERSONNEL_GAPS[0])
        if card["employment_status"] == "retired_rehire":
            gaps.append(PERSONNEL_GAPS[1])
        card["known_gaps"] = list(dict.fromkeys(gaps))
        if card["dispatch_status"] in {"assigned", "restricted"}:
            state = "在建已占用" if card["dispatch_status"] == "assigned" else "暂不可派"
            card["dispatch_warning"] = (f"{state}。在建/占用项目：{card['current_project'] or '未维护'}。"
                                        f"预计释放日期：{card['available_after'] or '未维护'}。拟派前须经办确认替换或释放安排。")
        else:
            card["dispatch_warning"] = None
    card["verified_absent_roles"] = sorted(absent)


def _comparison(value, threshold, predicate):
    return None if value is None or value == "" else predicate(value, threshold)


def _required_role(card, flag, present):
    if flag in card["verified_absent_roles"]:
        return False
    if present is True:
        return True
    return False if card["verification_status"] == "human_verified" else None


def _status_comparison(value, expected):
    return None if value == "unknown" and expected != "unknown" else value == expected


def _normalized_vector(vector):
    if isinstance(vector, (bytes, memoryview)):
        if len(vector) % 4:
            return None
        vector = struct.unpack(f"<{len(vector) // 4}f", vector)
    try:
        norm = math.hypot(*vector)
    except (TypeError, ValueError, OverflowError):
        return None
    return [value / norm for value in vector] if norm and math.isfinite(norm) else None


_OCR_ROLE_PRIORITY = {
    "scope": 0,
    "acceptance": 1,
    "user_proof": 1,
    "cover": 2,
    "award_notice": 3,
    "amount": 3,
}
_OCR_NOISE_ONLY_ROLES = frozenset({"contract_stamp", "invoice"})
_OCR_SUMMARY_MAX_CHARS = 600
_OCR_PAGE_NUM_LINE_RE = re.compile(
    r"^[-—–\s]*(?:第\s*\d+\s*页(?:\s*[/／共]\s*\d+\s*页)?|\d+\s*/\s*\d+)[-—–\s]*$"
)
_OCR_FILLER_LINE_RE = re.compile(
    r"^[（(\[]?(?:以下无正文|本页无正文|此页无正文|本页为(?:合同)?签(?:字|署)盖章页|签(?:字|署)盖章页|合同专用章)[）)\]]?[。.]?$"
)
_OCR_ADMIN_LINE_RE = re.compile(
    r"^(?:(?:甲方|乙方|发包人|承包人|委托方|受托方|采购人|供应商)\s*)?"
    r"(?:开户(?:银行|行)|银行账号|基本账号|账号|税号|纳税人识别号|统一社会信用代码|"
    r"邮政编码|邮编|传真|联系电话|电话|通讯地址|联系地址|住所|注册地址|"
    r"法定代表人|委托代理人|授权代表|签约代表|签订地点|签约地点)\s*[:：]"
)
_OCR_LEGAL_PREAMBLE_RE = re.compile(
    r"(?:根据|依照|依据)《中华人民共和国(?:民法典|合同法|招标投标法|建筑法)》"
    r"[^。\n]{0,200}?(?:签订本合同|订立本合同|达成如下协议|协商一致)[。：:,，]?"
)


def _clean_ocr_for_embedding(text: str) -> str:
    """Deterministically strip contract legal boilerplate and pure admin/seal lines."""
    cleaned = _OCR_LEGAL_PREAMBLE_RE.sub("", _norm(text))
    kept: list[str] = []
    for raw_line in cleaned.splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line:
            continue
        if _OCR_PAGE_NUM_LINE_RE.fullmatch(line) or _OCR_FILLER_LINE_RE.fullmatch(line):
            continue
        if _OCR_ADMIN_LINE_RE.match(line):
            continue
        kept.append(line)
    return " ".join(kept)


def _ocr_page_priority(page: dict, text: str, role_by_eid: dict[str, set[str]]) -> int | None:
    """Return selection priority (0 = highest) or None to skip pure stamp/invoice noise pages."""
    eid = page.get("evidence_id")
    roles = set(role_by_eid.get(eid, ())) if eid else set()
    if not roles:
        roles = _classify_performance_page(_extract_page_role_text(page), text)
    if not roles:
        return 4
    useful = [prio for role, prio in _OCR_ROLE_PRIORITY.items() if role in roles]
    if useful:
        return min(useful)
    if roles <= _OCR_NOISE_ONLY_ROLES:
        return None
    return 4


def _ocr_summary(pages, ocr_by_sha, *, page_role_map: dict[str, list[str]] | None = None):
    role_by_eid: dict[str, set[str]] = {}
    for role, eids in (page_role_map or {}).items():
        for eid in eids or ():
            role_by_eid.setdefault(eid, set()).add(role)

    ranked: list[tuple[int, int, str]] = []
    for idx, page in enumerate(pages):
        digest = page.get("sha256")
        excerpt = page.get("certified_ocr_excerpt", {})
        text = _page_ocr_text(page, ocr_by_sha)
        if not text and page.get("pdf_page") is None and excerpt.get("image_sha256") == digest:
            text = excerpt.get("text", "")
        if not text:
            continue
        priority = _ocr_page_priority(page, text, role_by_eid)
        if priority is None:
            continue
        cleaned = _clean_ocr_for_embedding(text)
        if cleaned:
            ranked.append((priority, idx, cleaned[:_OCR_SUMMARY_MAX_CHARS]))

    ranked.sort(key=lambda item: (item[0], item[1]))
    parts: list[str] = []
    remaining = _OCR_SUMMARY_MAX_CHARS
    for _, _, snippet in ranked:
        if remaining <= 0:
            break
        sep = 1 if parts else 0
        if remaining <= sep:
            break
        take = snippet[:remaining - sep].strip()
        if take:
            parts.append(take)
            remaining -= len(take) + sep
    return " ".join(parts)


def _tokenize(text: str) -> Counter:
    """Language-agnostic tokenizer: ASCII/numeric tokens + CJK character bigrams."""
    norm = _norm(text).casefold()
    counts: Counter = Counter()
    for tok in _ASCII_TOKEN_RE.findall(norm):
        counts[tok] += 1
    for seg in _CJK_RE.findall(norm):
        if len(seg) == 1:
            counts[seg] += 1
        else:
            for i in range(len(seg) - 1):
                counts[seg[i:i + 2]] += 1
            if len(seg) <= 6:
                counts[seg] += 1
    return counts


class PackageIndex:
    """In-memory package-level index designed to scale cleanly from 10s to 1,000+ records."""

    def __init__(self, groups: dict[str, dict], evidence: dict[str, dict],
                 ocr_rows: list[dict] | None = None,
                 verified_cards: dict[str, dict] | None = None,
                 vectors: dict[str, list[float] | bytes] | None = None,
                 embed_query: Callable[[str], list[float]] | None = None, *, min_cosine: float = 0.35,
                 semantic_top_k: int = 80, build_lexical: bool = True,
                 sub_vectors: dict[str, list[tuple[str, str, list[int], list[float] | bytes]]] | None = None):
        ocr_by_sha: dict[object, list[str]] = {}
        certified_ocr: dict[object, list[str]] = {}
        for row in ocr_rows or []:
            if not row.get("text"):
                continue
            image_sha = row["source_sha256"]
            if "page" not in row or row.get("page") is None:
                ocr_by_sha.setdefault(image_sha, []).append(str(row["text"]))
                if row.get("image_sha256") == image_sha:
                    certified_ocr.setdefault(image_sha, []).append(str(row["text"]))
            elif isinstance(row.get("page"), int) and row["page"] >= 1:
                page_key = (image_sha, int(row["page"]))
                ocr_by_sha.setdefault(page_key, []).append(str(row["text"]))
                if row.get("provider") == "archive_page_native" or row.get("image_sha256"):
                    certified_ocr.setdefault(page_key, []).append(str(row["text"]))
        ocr_joined = {key: "\n".join(chunks) for key, chunks in ocr_by_sha.items()}
        certified = {key: "\n".join(chunks) for key, chunks in certified_ocr.items()}
        overlays = verified_cards or {}

        self.min_cosine = min_cosine
        self.semantic_top_k = max(1, int(semantic_top_k))
        self.cards: dict[str, dict] = {}
        self._embedding_texts: dict[str, str] = {}
        self.performances: list[dict] = []
        self.personnel: list[dict] = []
        self.others: list[dict] = []

        for gid, group in groups.items():
            pages = [evidence[eid] for eid in group.get("evidence_ids", []) if eid in evidence]
            cat = group.get("category", "")
            if cat == "performance_contract":
                card = _build_performance_card(group, pages, ocr_joined)
            elif cat in {"personnel_social_security", "personnel"}:
                card = _build_personnel_card(group, pages, ocr_joined)
            else:
                card = _build_general_card(group, pages, ocr_joined)
            overlay = overlays.get(gid, {})
            if overlay and overlay.get("source_sha256") != [page.get("sha256") for page in pages]:
                overlay = {}
            if overlay:
                card = _apply_verified_overlay(card, overlay)
            _finalize_card(card, overlay)
            self.cards[gid] = card
            if card["kind"] == "performance":
                self.performances.append(card)
                ocr_part = _ocr_summary(pages, certified, page_role_map=card.get("page_role_map"))
                self._embedding_texts[gid] = f"{self._perf_embedding_text(card)} {ocr_part}".strip()
            elif card["kind"] == "personnel":
                self.personnel.append(card)
                self._embedding_texts[gid] = self._pers_searchable_text(card)
            else:
                self.others.append(card)

        # Cross-link multi-role personnel bindings from performance cards to personnel cards
        pers_by_gid = {p["group_id"]: p for p in self.personnel}
        pers_by_name: dict[str, list[dict]] = {}
        for person in self.personnel:
            pers_by_name.setdefault(person["person_name"], []).append(person)
            person.setdefault("related_performances", [])

        pm_to_groups: dict[str, set[str]] = {}
        for perf in self.performances:
            for role in perf.get("personnel_roles") or ():
                pname = role["person_name"]
                peid = role.get("person_entity_id")
                targets: list[dict] = []
                if peid and peid in pers_by_gid:
                    targets = [pers_by_gid[peid]]
                elif not peid:
                    cands = pers_by_name.get(pname, [])
                    if len(cands) == 1:
                        role["person_entity_id"] = cands[0]["group_id"]
                        role["binding_status"] = "confirmed"
                        targets = cands
                    elif len(cands) > 1:
                        role["binding_status"] = "ambiguous"
                        targets = cands
                for person in targets:
                    if role["role_category"] == "project_manager":
                        pm_to_groups.setdefault(person["group_id"], set()).add(perf["group_id"])
                    person["related_performances"].append({
                        "group_id": perf["group_id"],
                        "title": perf["title"],
                        "owner": perf.get("owner"),
                        "client_contact_name": perf.get("client_contact_name"),
                        "client_contact_phone": perf.get("client_contact_phone"),
                        "project_overview": perf.get("project_overview") or perf.get("scope_summary"),
                        "role_category": role["role_category"],
                        "role_name": role["role_name"],
                        "evidence_source": role["evidence_source"],
                        "binding_status": role["binding_status"],
                        "sign_year": perf.get("sign_year"),
                        "service_start_date": perf.get("service_start_date"),
                        "service_end_date": perf.get("service_end_date"),
                        "amount_wan": perf.get("amount_wan"),
                    })
        for person in self.personnel:
            linked = sorted(set(person.get("pm_performance_groups") or []) | pm_to_groups.get(person["group_id"], set()))
            person["pm_performance_groups"] = linked

        # Prepare the BM25 posting lists once per catalog version.
        if build_lexical:
            self._perf_docs = self._index_docs(self.performances, self._perf_searchable_text)
            self._pers_docs = self._index_docs(self.personnel, self._pers_searchable_text)
        self.load_vectors(vectors, embed_query, sub_vectors=sub_vectors)

    def embedding_documents(self) -> dict[str, str]:
        return self._embedding_texts.copy()

    def sub_item_embedding_documents(self) -> dict[str, list[tuple[str, str, list[int]]]]:
        """Return focused per-sub-item passages for MaxSim multi-vector scoring."""
        out: dict[str, list[tuple[str, str, list[int]]]] = {}
        for card in self.performances:
            subs = card.get("sub_items") or []
            if not subs:
                continue
            rows: list[tuple[str, str, list[int]]] = []
            owner = _norm(card.get("owner"))
            for idx, si in enumerate(subs, 1):
                parts = []
                if si.get("discipline_tag"):
                    parts.append(f"专业：{si['discipline_tag']}")
                if si.get("title_or_summary"):
                    parts.append(si["title_or_summary"])
                if owner:
                    parts.append(f"业主：{owner}")
                txt = " | ".join(parts)[:600]
                if txt:
                    rows.append((f"sub-{idx}", txt, list(si.get("source_pages") or ())))
            if rows:
                out[card["group_id"]] = rows
        return out

    def load_vectors(self, vectors, embed_query, *, sub_vectors=None):
        self._embed_query = embed_query
        self._vector_lanes = {}
        self._sub_vector_lanes = {}
        if (not vectors and not sub_vectors) or embed_query is None:
            return
        # Batch cosine scores efficiently when the optional numeric dependency is installed.
        try:
            import numpy as np
        except ImportError:
            np = None
        if vectors:
            for cards in (self.performances, self.personnel):
                by_dim = {}
                for position, card in enumerate(cards):
                    if (vector := vectors.get(card["group_id"])) is not None and (unit := _normalized_vector(vector)):
                        by_dim.setdefault(len(unit), []).append((position, unit))
                self._vector_lanes[id(cards)] = {
                    dim: ([pos for pos, _ in rows], np.asarray([row for _, row in rows], dtype=np.float32)
                          if np is not None else [row for _, row in rows]) for dim, rows in by_dim.items()
                }
        if sub_vectors:
            by_dim_sub: dict[int, list[tuple[int, str, str, list[int], list[float]]]] = {}
            pos_by_gid = {card["group_id"]: pos for pos, card in enumerate(self.performances)}
            for gid, items in sub_vectors.items():
                pos = pos_by_gid.get(gid)
                if pos is None:
                    continue
                for item_key, snippet, pages, raw_vec in items:
                    unit = _normalized_vector(raw_vec)
                    if unit:
                        by_dim_sub.setdefault(len(unit), []).append((pos, item_key, snippet, list(pages or ()), unit))
            self._sub_vector_lanes[id(self.performances)] = {
                dim: (
                    [(r[0], r[1], r[2], r[3]) for r in rows],
                    np.asarray([r[4] for r in rows], dtype=np.float32) if np is not None else [r[4] for r in rows],
                )
                for dim, rows in by_dim_sub.items()
            }

    @staticmethod
    def _perf_embedding_text(card: dict) -> str:
        """Clean semantic text without duplicated title or contract-code noise (kept in BM25)."""
        title = _norm(card.get("title"))
        scope = _norm(card.get("scope_summary"))
        note = re.sub(r"合同编号\s*[:：]?\s*[A-Za-z0-9\-_/]+", "", _norm(card.get("note"))).strip(" ，。,.;；")
        parts = [title] if title else []
        if scope and scope != title:
            parts.append(scope)
        if note:
            parts.append(note)
        return " ".join(parts)

    @staticmethod
    def _perf_searchable_text(card: dict) -> str:
        sub_parts = [
            f"{si.get('discipline_tag', '')} {si.get('title_or_summary', '')}".strip()
            for si in (card.get("sub_items") or [])
        ]
        role_parts = [
            f"{r.get('person_name', '')} {r.get('role_name', '')}".strip()
            for r in (card.get("personnel_roles") or [])
        ]
        return " ".join(filter(None, [
            card.get("title"), card.get("title"),  # title weighted 2x
            card.get("scope_summary"), card.get("owner"), card.get("note"),
            " ".join(card.get("pm_names") or []),
            " ".join(role_parts),
            " ".join(sub_parts),
        ]))

    @staticmethod
    def _pers_searchable_text(card: dict) -> str:
        return " ".join(filter(None, [
            card.get("person_name"), card.get("title"),
            card.get("historical_role_hint"), card.get("highest_title"), card.get("title_level"),
            card.get("title_major"), card.get("registered_cert_name"), card.get("registered_major"),
            card.get("cp_level"), card.get("education"), card.get("graduation_school"),
            card.get("graduation_major"),
            " ".join(card.get("certificates") or []), card.get("current_project"),
        ]))

    @staticmethod
    def _index_docs(cards: list[dict], text_fn):
        tf_list = []
        df: Counter = Counter()
        lengths = []
        texts = []
        for card in cards:
            raw = _norm(text_fn(card)).casefold()
            texts.append("".join(raw.split()))
            tf = _tokenize(raw)
            tf_list.append(tf)
            lengths.append(sum(tf.values()) or 1)
            for term in tf:
                df[term] += 1
        n = len(cards) or 1
        avg_len = sum(lengths) / n
        idf = {term: math.log((n - freq + 0.5) / (freq + 0.5) + 1.0) for term, freq in df.items()}
        postings: dict[str, list[tuple[int, float]]] = {}
        for pos, (terms, length) in enumerate(zip(tf_list, lengths)):
            denominator = 1.2 * (0.25 + 0.75 * length / max(avg_len, 1.0))
            for term, frequency in terms.items():
                weight = idf[term] * frequency * 2.2 / (frequency + denominator)
                postings.setdefault(term, []).append((pos, weight))
        return {"tf": tf_list, "len": lengths, "avg_len": avg_len, "idf": idf, "postings": postings, "texts": texts}

    @staticmethod
    def _lexical_scores(query, docs):
        scores = Counter()
        for term, count in _tokenize(query).items():
            for position, weight in docs["postings"].get(term, ()):
                scores[position] += count * weight
        for phrase in query.split():
            if len(phrase) >= 2:
                for position, text in enumerate(docs["texts"]):
                    if phrase in text:
                        scores[position] += 2.5
        return scores

    def _semantic_scores(self, query, cards):
        lanes = self._vector_lanes.get(id(cards))
        sub_lanes = self._sub_vector_lanes.get(id(cards))
        if (not lanes and not sub_lanes) or not self._embed_query:
            return {}, {}
        try:
            vector = _normalized_vector(self._embed_query(query))
        except Exception as exc:
            _LOGGER.warning("Archive query embedding failed (%s); using BM25.", type(exc).__name__)
            return {}, {}
        if not vector:
            return {}, {}
        dim = len(vector)
        best_scores: dict[int, float] = {}
        matched_subs: dict[int, dict] = {}
        try:
            import numpy as np
        except ImportError:
            np = None

        if lanes and dim in lanes:
            positions, matrix = lanes[dim]
            if isinstance(matrix, list):
                scores = [sum(a * b for a, b in zip(row, vector)) for row in matrix]
            else:
                scores = np.einsum("ij,j->i", matrix, np.asarray(vector, dtype=np.float32))
            for pos, score in zip(positions, scores):
                sc = float(score)
                if sc >= self.min_cosine and sc > best_scores.get(pos, -1.0):
                    best_scores[pos] = sc

        if sub_lanes and dim in sub_lanes:
            meta_rows, sub_mat = sub_lanes[dim]
            if isinstance(sub_mat, list):
                sub_scores = [sum(a * b for a, b in zip(row, vector)) for row in sub_mat]
            else:
                sub_scores = np.einsum("ij,j->i", sub_mat, np.asarray(vector, dtype=np.float32))
            for (pos, item_key, snippet, pages), score in zip(meta_rows, sub_scores):
                sc = float(score)
                if sc >= self.min_cosine and sc > best_scores.get(pos, -1.0):
                    best_scores[pos] = sc
                    matched_subs[pos] = {
                        "sub_item_id": item_key,
                        "snippet": snippet,
                        "source_pages": pages,
                        "score": round(sc, 4),
                    }

        hits = list(best_scores.items())
        if len(hits) > self.semantic_top_k:
            hits.sort(key=lambda item: (-item[1], cards[item[0]]["group_id"]))
            hits = hits[:self.semantic_top_k]
        kept_scores = dict(hits)
        kept_subs = {pos: sub for pos, sub in matched_subs.items() if pos in kept_scores}
        return kept_scores, kept_subs

    @staticmethod
    def _bm25_score(query_text: str, raw_text: str, doc_tf: Counter, doc_len: int, avg_len: float, idf: dict[str, float]) -> float:
        q_norm = _norm(query_text).casefold()
        if not q_norm:
            return 0.0
        q_tokens = _tokenize(q_norm)
        k1, b = 1.2, 0.75
        score = 0.0
        for term, qf in q_tokens.items():
            tf = doc_tf.get(term, 0)
            if tf:
                term_idf = idf.get(term, 0.5)
                score += qf * term_idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * doc_len / max(avg_len, 1.0)))
        # Exact whitespace-split phrase match bonus
        raw_compact = re.sub(r"\s+", "", _norm(raw_text).casefold())
        for phrase in q_norm.split():
            if len(phrase) >= 2 and phrase in raw_compact:
                score += 2.5
        return round(score, 4)

    def summary(self) -> dict:
        by_cat = Counter(c["category"] for c in self.cards.values())
        by_status = Counter(c["verification_status"] for c in self.cards.values())
        perf_roles = Counter()
        for p in self.performances:
            for k, v in p["page_roles"].items():
                if v:
                    perf_roles[k] += 1
        pers_with_ss = sum(1 for p in self.personnel if p["has_recent_social_security"])
        pers_with_labor = sum(1 for p in self.personnel if p["has_labor_contract"])
        avail_pers = [
            p for p in self.personnel
            if p.get("employment_status") != "resigned" and p.get("dispatch_status") == "available"
        ]
        cat_order = {"business_license": 0, "qualification_certificate": 1, "financial_audit": 2, "other": 3}
        core_cards = sorted(
            (c for c in self.others if c["category"] in cat_order),
            key=lambda c: (cat_order.get(c["category"], 9), c["group_id"]),
        )
        core_credentials = []
        for card in core_cards[:40]:
            all_eids = card["evidence_ids"]
            preview_eids = all_eids[:12]
            item = {
                "group_id": card["group_id"],
                "category": card["category"],
                "title": card["title"],
                "page_count": card["page_count"],
                "evidence_ids": preview_eids,
            }
            if len(all_eids) > len(preview_eids):
                item["evidence_ids_truncated"] = True
                item["evidence_ids_note"] = (
                    f"套包库内实际共 {card['page_count']} 张影像，此处仅预览前 {len(preview_eids)} 个 ID；"
                    "正文用 group_id 挂载时会自动附入全套，查其余页请调 bid_company_group。"
                )
            if card.get("level"):
                item["level"] = card["level"]
            if card.get("valid_until"):
                item["valid_until"] = card["valid_until"]
            core_credentials.append(item)
        scope_note = (
            f"当前已入库档案收录 {len(self.performances)} 份业绩和 {len(self.personnel)} 名人员"
            f"（其中可拟派 {len(avail_pers)} 名，含高级/正高职称 "
            f"{sum(1 for p in avail_pers if p.get('highest_title') in {'高级', '正高'})} 名），"
            f"另有 {len(core_cards)} 项营业执照、资质/体系认证及财务审计（已列于 core_credentials，"
            "各套包实际总页数以 page_count 为准，宣称任一证照“库内未见”或“缺页”前须核对此清单及 bid_company_group）。"
            "请按本标条件筛选并核对原件，在《待办与风险清单》写明未命中的条件及所缺材料。"
        )
        return {
            "schema_version": CARD_SCHEMA_VERSION,
            "total_groups": len(self.cards),
            "by_category": dict(sorted(by_cat.items())),
            "by_verification_status": dict(sorted(by_status.items())),
            "core_credentials_total": len(core_cards),
            "core_credentials": core_credentials,
            "performances": {
                "total": len(self.performances),
                "with_contract_stamp": perf_roles["has_contract_stamp"],
                "with_invoice": perf_roles["has_invoice"],
                "with_acceptance": perf_roles["has_acceptance"],
                "with_award_notice": perf_roles["has_award_notice"],
            },
            "personnel": {
                "total": len(self.personnel),
                "available_total": len(avail_pers),
                "available_senior_title": sum(1 for p in avail_pers if p.get("highest_title") in {"高级", "正高"}),
                "available_intermediate_title": sum(1 for p in avail_pers if p.get("highest_title") == "中级"),
                "available_with_labor_and_ss": sum(
                    1 for p in avail_pers if p["has_labor_contract"] and p["has_recent_social_security"]
                ),
                "with_recent_social_security": pers_with_ss,
                "with_labor_contract": pers_with_labor,
            },
            "archive_scope_note": scope_note,
        }

    @staticmethod
    def _best_lexical_sub_item(query: str, card: dict) -> dict | None:
        subs = card.get("sub_items") or []
        if not subs or not query:
            return None
        best: tuple[int, dict] | None = None
        for idx, si in enumerate(subs, 1):
            txt = f"{si.get('discipline_tag', '')} {si.get('title_or_summary', '')}"
            compact = re.sub(r"\s+", "", _norm(txt).casefold())
            ov = _domain_lexical_hits(query, compact)
            if ov > 0 and (best is None or ov > best[0]):
                best = (ov, {
                    "sub_item_id": f"sub-{idx}",
                    "snippet": si.get("title_or_summary", "")[:160],
                    "source_pages": list(si.get("source_pages") or ()),
                    "score": None,
                })
        return best[1] if best else None

    def _retrieve(self, cards, docs, query, condition_test, tie_break, exact_fields, *, filter_mode, offset, limit):
        query = _norm(query).casefold()
        lexical = self._lexical_scores(query, docs) if query else {}
        semantic, matched_subs = self._semantic_scores(query, cards) if query else ({}, {})
        candidates = sorted(lexical.keys() | semantic.keys()) if query else range(len(cards))
        eligible = {}
        excluded_count = needs_verification_total = 0
        for pos in candidates:
            allowed, states = condition_test(cards[pos])
            if not allowed or False in states.values():
                excluded_count += 1
                continue
            unknown = [name for name, state in states.items() if state is None]
            if unknown and filter_mode == "strict":
                excluded_count += 1
                continue
            needs_verification_total += bool(unknown)
            eligible[pos] = unknown

        lexical = {pos: lexical[pos] for pos in eligible.keys() & lexical.keys()}
        semantic = {pos: semantic[pos] for pos in eligible.keys() & semantic.keys()}
        domain_hits = {pos: _domain_lexical_hits(query, docs["texts"][pos]) for pos in eligible} if query else {}
        exact_pos = {
            pos for pos in eligible
            if query and (
                any(query == _norm(cards[pos].get(field)).casefold() for field in exact_fields)
                or bool(_ASCII_TOKEN_RE.fullmatch(query) and query in docs["tf"][pos])
            )
        }
        top_domain = max(domain_hits.values(), default=0)
        top_sem = max(semantic.values(), default=0.0)
        low_confidence = bool(
            query and eligible and not exact_pos and top_domain == 0 and top_sem < LOCAL_SEMANTIC_CONFIDENCE_FLOOR
        )
        low_confidence_hint = LOCAL_LOW_CONFIDENCE_HINT if low_confidence else None

        if low_confidence and filter_mode == "strict":
            excluded_count += len(eligible)
            eligible = {}
            needs_verification_total = 0
            lexical = {}
            semantic = {}

        if semantic:
            relevance = Counter()
            for lane in (lexical, semantic):
                ranked = sorted(lane, key=lambda pos: (-lane[pos], cards[pos]["group_id"]))
                for rank, pos in enumerate(ranked, 1):
                    relevance[pos] += 1 / (60 + rank)
        else:
            relevance = lexical

        def rank_key(pos):
            card = cards[pos]
            exact = pos in exact_pos
            dom_boost = 1 if domain_hits.get(pos, 0) > 0 else 0
            preference, *completeness = tie_break(card)
            return (not eligible[pos], exact, dom_boost, preference, relevance.get(pos, 0.0), *completeness, card["group_id"])

        ordered = sorted(eligible, key=rank_key, reverse=True)
        if low_confidence and len(ordered) > 5:
            ordered = ordered[:5]
        window = ordered[offset:offset + limit]
        items = []
        for pos in window:
            unknown = eligible[pos]
            lexical_match, semantic_match = pos in lexical, pos in semantic
            match_source = ("lexical+semantic" if lexical_match and semantic_match else "lexical" if lexical_match
                            else "semantic" if semantic_match else None)
            sub_hit = matched_subs.get(pos) or (self._best_lexical_sub_item(query, cards[pos]) if query else None)
            item_low = low_confidence and pos not in exact_pos
            row = {
                **{key: value for key, value in cards[pos].items() if key not in {"note", "verified_absent_roles", "sub_items"}},
                "match_tier": "needs_verification" if unknown else "confirmed",
                "unverified_conditions": unknown, "match_source": match_source,
                "lexical_score": round(lexical.get(pos, 0.0), 4), "semantic_score": semantic.get(pos),
                "relevance": relevance.get(pos, 0.0),
                "confidence_tier": "low" if item_low else "normal",
            }
            if sub_hit is not None:
                row["matched_sub_item"] = sub_hit
            items.append(row)
        total = len(ordered)
        needs_ver_final = sum(1 for pos in ordered if eligible[pos])
        return {
            "items": items, "offset": offset, "total": total, "total_in_archive": len(cards),
            "next_offset": offset + limit if offset + limit < total else None,
            "confirmed_total": total - needs_ver_final, "needs_verification_total": needs_ver_final,
            "excluded_count": excluded_count,
            "low_confidence": low_confidence,
            "low_confidence_hint": low_confidence_hint,
            "relevant_total": 0 if low_confidence else total,
        }

    def search_performances(
        self,
        *,
        query: str = "",
        owner: str = "",
        person_name: str = "",
        person_role: str = "",
        include_unassigned_candidates: bool = True,
        min_year: int | None = None,
        max_year: int | None = None,
        min_amount_wan: float | None = None,
        require_contract_stamp: bool = False,
        require_invoice: bool = False,
        require_acceptance: bool = False,
        require_award_notice: bool = False,
        only_verified: bool = False,
        offset: int = 0,
        limit: int = 12,
        filter_mode: FilterMode = "include_unknown",
    ) -> dict:
        owner_terms = _parse_owner_terms(owner)
        target_person = _norm(person_name)
        req_role_cat, _ = parse_required_role(person_role) if target_person else (None, "")
        floors = [(name, key, value, compare) for name, key, value, compare in (
            ("min_year", "sign_year", min_year, ge), ("max_year", "sign_year", max_year, le),
            ("min_amount_wan", "amount_wan", min_amount_wan, ge),
        ) if value is not None]
        requirements = {name: flag for required, (name, flag) in zip(
            (require_contract_stamp, require_invoice, require_acceptance, require_award_notice),
            _PERFORMANCE_REQUIREMENTS.items(), strict=True,
        ) if required}

        personal_meta: dict[str, dict] = {}

        def _evaluate_personal(card: dict) -> tuple[bool, dict[str, bool | None], dict | None]:
            if not target_person:
                return True, {}, None
            roles = [
                r for r in (card.get("personnel_roles") or ())
                if r.get("binding_status") != "external_ignored"
            ]
            matched = [
                r for r in roles
                if _norm(r.get("person_name")).casefold() == target_person.casefold()
                and role_matches_requirement(r.get("role_category"), r.get("role_name"), person_role)
            ]
            if matched:
                attested = [r for r in matched if r.get("evidence_source") == "document_attested"]
                chosen = attested[0] if attested else matched[0]
                if attested:
                    bstatus = chosen.get("binding_status")
                    needs_disamb = bstatus in {"ambiguous", "unlinked"}
                    hint = (
                        "原件载明该姓名，但档案库内存在重名或尚未关联具体员工档案，请在档案中心确认具体绑定人员。"
                        if needs_disamb else None
                    )
                    return (
                        True,
                        {"person_binding_disambiguation": None} if needs_disamb else {"person_role": True},
                        {
                            "tier": "attested_personal",
                            "priority": 3,
                            "matched_role": chosen,
                            "todo_hint": hint,
                        },
                    )
                return (
                    True,
                    {"person_proof_required": None},
                    {
                        "tier": "claimed_needs_proof",
                        "priority": 2,
                        "matched_role": chosen,
                        "todo_hint": (
                            f"系统内已人工认领为「{target_person}（{chosen['role_name']}）」业绩，"
                            "但合同原件未载明该人员姓名；若招标要求原件体现姓名，须补充业主盖章业绩证明或任命文件。"
                        ),
                    },
                )

            if req_role_cat in {"project_manager", "technical_lead"}:
                has_other_in_role = any(
                    role_matches_requirement(r.get("role_category"), r.get("role_name"), person_role)
                    for r in roles
                )
            else:
                has_other_in_role = bool(roles)

            if not has_other_in_role and include_unassigned_candidates and filter_mode != "strict":
                return (
                    True,
                    {"person_unassigned": None},
                    {
                        "tier": "unassigned_potential",
                        "priority": 1,
                        "matched_role": None,
                        "todo_hint": (
                            f"该合同原件未登记相关实施人员，暂不可直接作为「{target_person}」已证实个人业绩；"
                            "如确由其承担且可补开业主盖章证明，请先在档案库认领绑定后再引用。"
                        ),
                    },
                )
            return False, {}, None

        def check(card):
            if only_verified and card["verification_status"] != "human_verified":
                return False, {}
            p_ok, p_states, p_info = _evaluate_personal(card)
            if not p_ok:
                return False, {}
            if p_info is not None:
                personal_meta[card["group_id"]] = p_info
            states = {name: _comparison(card[key], threshold, compare) for name, key, threshold, compare in floors}
            states.update(p_states)
            if owner_terms:
                card_owner = _norm(card.get("owner")).casefold()
                card_title = _norm(card.get("title")).casefold()
                if any(tok in card_owner or tok in card_title for tok in owner_terms):
                    states["owner"] = True
                elif not card_owner:
                    states["owner"] = None
                else:
                    states["owner"] = False
            states.update({name: _required_role(card, flag, card["page_roles"].get(flag))
                           for name, flag in requirements.items()})
            return True, states

        def tie_break(card):
            p_prio = personal_meta.get(card["group_id"], {}).get("priority", 0)
            return (p_prio, card["verification_status"] == "human_verified", card["page_roles"]["has_contract_stamp"],
                    card["sign_year"] or 0, card["amount_wan"] or 0.0)

        raw_offset = 0 if target_person else offset
        raw_limit = len(self.performances) if target_person else limit
        res = self._retrieve(self.performances, self._perf_docs, query, check, tie_break, ("title", "owner"),
                             filter_mode=filter_mode, offset=raw_offset, limit=max(1, raw_limit))
        if not target_person:
            return res

        filtered_items: list[dict] = []
        unassigned_kept = 0
        counts = {"attested_personal": 0, "claimed_needs_proof": 0, "unassigned_potential": 0}
        for item in res["items"]:
            p_info = personal_meta.get(item["group_id"])
            if p_info is None:
                continue
            tier = p_info["tier"]
            if tier == "unassigned_potential":
                if unassigned_kept >= 3:
                    continue
                unassigned_kept += 1
            counts[tier] += 1
            item["personal_match_tier"] = tier
            if p_info["matched_role"]:
                item["matched_personnel_role"] = p_info["matched_role"]
            if p_info["todo_hint"]:
                item["personnel_todo_hint"] = p_info["todo_hint"]
            filtered_items.append(item)

        total = len(filtered_items)
        needs_ver = sum(1 for it in filtered_items if it["match_tier"] == "needs_verification")
        window = filtered_items[offset:offset + limit]
        res.update({
            "items": window,
            "offset": offset,
            "total": total,
            "next_offset": offset + limit if offset + limit < total else None,
            "confirmed_total": total - needs_ver,
            "needs_verification_total": needs_ver,
            "personal_search_summary": {
                "person_name": target_person,
                "person_role": _norm(person_role) or "any",
                **counts,
            },
        })
        return res

    def search_personnel(
        self,
        *,
        query: str = "",
        cert_keywords: list[str] | None = None,
        min_title: str | None = None,
        min_cp_level: str | None = None,
        require_social_security: bool = False,
        require_labor_contract: bool = False,
        only_pm_attested: bool = False,
        offset: int = 0,
        limit: int = 12,
        filter_mode: FilterMode = "include_unknown",
        dispatch_filter: DispatchFilter = "prefer_available",
        include_resigned: bool = False,
        employment_status: EmploymentStatus | None = None,
        dispatch_status: DispatchStatus | None = None,
    ) -> dict:
        title_floor = _TITLE_RANK.get(min_title)
        cp_floor = _CP_RANK.get((min_cp_level or "").upper())
        req_certs = [_norm(key).casefold() for key in (cert_keywords or []) if _norm(key)]

        def check(card):
            if card["employment_status"] == "resigned" and not include_resigned:
                return False, {}
            if only_pm_attested and not card["pm_performance_groups"]:
                return False, {}
            if req_certs:
                certs = " ".join(chain(card["certificates"] or [], (card["cp_level"] or "", card["highest_title"] or "")))
                if not cert_keywords_match(certs, req_certs):
                    return False, {}
            states = {}
            if title_floor:
                states["min_title"] = _comparison(_TITLE_RANK.get(card["highest_title"]), title_floor, ge)
            if cp_floor:
                states["min_cp_level"] = _comparison(_CP_RANK.get(card["cp_level"]), cp_floor, ge)
            if require_social_security:
                states["require_social_security"] = _required_role(card, "has_social_security", card["has_recent_social_security"])
            if require_labor_contract:
                states["require_labor_contract"] = _required_role(card, "has_labor_contract", card["has_labor_contract"])
            if employment_status:
                states["employment_status"] = _status_comparison(card["employment_status"], employment_status)
            if dispatch_status:
                states["dispatch_status"] = _status_comparison(card["dispatch_status"], dispatch_status)
            if dispatch_filter == "available_only":
                states["dispatch_filter"] = _status_comparison(card["dispatch_status"], "available")
            return True, states

        def tie_break(card):
            preference = _DISPATCH_RANK[card["dispatch_status"]] if dispatch_filter == "prefer_available" else 0
            return (preference, len(card["pm_performance_groups"]), _CP_RANK.get(card["cp_level"], 0),
                    _TITLE_RANK.get(card["highest_title"], 0))

        return self._retrieve(self.personnel, self._pers_docs, query, check, tie_break, ("person_name", "cp_level"),
                              filter_mode=filter_mode, offset=offset, limit=limit)
