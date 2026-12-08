"""Authenticated archive search, reference-template inspection and Word export."""

from __future__ import annotations

import json
import os
import re
import unicodedata
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import uuid4
from weakref import WeakKeyDictionary
from zipfile import BadZipFile

import pypdfium2 as pdfium
from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from lxml.etree import XMLSyntaxError
from PIL import UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError, model_validator
from starlette.concurrency import run_in_threadpool

from ..archive_personnel import DispatchFilter, DispatchStatus, EmploymentStatus, FilterMode, PERSONNEL_FIELDS, PERSONNEL_GAPS
from ..embeddings import get_embedding_backend
from ..provider import ProviderFailure
from ..storage import ArtifactIntegrityError, atomic_json
from . import archive_assistant_provider as provider
from .archive_assistant_provider import ArchiveAssistantError
from .archive_assistant_word import ArchiveField, ExportRow, FIELD_LABELS, inspect_tables, render_docx, suggest_field
from .archive_index import (ARCHIVE_SEARCH_FORMATS, active_material_rows, archive_catalog_version, archive_documents,
                            archive_overrides, current_archive_vectors, package_hashes, package_index)
from .bulk_archive_ingest import ROLE_NAMES, _page_role
from .library_m3 import _COMPANY_TIMEZONE, MaterialCategory
from .tender_ocr import _PDF_LOCK, render_png
from .uploads import FILE_TYPES, detect_type, stream_upload


ArchiveFlag = Literal["has_contract_stamp", "has_invoice", "has_acceptance", "has_award_notice",
                      "has_social_security", "has_labor_contract"]
Sort = Literal["relevance", "year_desc", "amount_desc", "title_asc"]
GroupKey = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,179}$")]
TemplateId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
Keyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
_GroupList = Annotated[list[GroupKey], Field(max_length=50)]
_GROUP_LIST = TypeAdapter(_GroupList)
_DOCX_TYPE = FILE_TYPES["docx"][1]
_CATALOG_LOCK = Lock()
_CATALOG_CACHE = WeakKeyDictionary()
_CATEGORY_TERMS = {
    "performance_contract": ("合同业绩", "业绩", "过往项目", "项目案例"),
    "personnel_social_security": ("人员档案", "人员", "员工", "项目经理", "社保", "劳动合同"),
    "qualification_certificate": ("资质证照", "资质证书", "资质"),
    "business_license": ("营业执照",),
    "financial_audit": ("财务审计", "审计报告", "审计", "财务报表"),
}
_FLAG_TERMS = {
    "has_contract_stamp": ("合同双方签章页", "合同签章页", "合同签字盖章", "合同签章", "合同签署页", "签章页", "签章"),
    "has_invoice": ("增值税专用发票", "增值税发票", "发票"),
    "has_acceptance": ("竣工验收", "验收报告", "验收证明", "验收"),
    "has_award_notice": ("中标通知书", "成交通知书"),
    "has_social_security": ("社会保险缴费证明", "社保证明", "社会保险", "社保"),
    "has_labor_contract": ("劳动合同",),
}
_KEY_ROLES = {"合同首页", "合同范围", "合同价款", "合同签章页", "发票", "验收报告", "中标通知书",
              "社保证明", "劳动合同", "职业证书", "资质证书", "营业执照", "审计报告", "财务报表附注", "审计机构证照"}
_ROW_FACTS = {"owner": "client_name", "sign_year": "signed_year", "amount": "contract_amount_wan",
              "service_scope": "service_scope", "person_name": "person_name", "certificate": "certificate_name",
              "certificate_level": "certificate_level", "certificate_no": "certificate_no", "issuing_authority": "issuing_authority",
              "social_security": "social_security_period", "audit_year": "audit_year", "audit_firm": "audit_firm"}
_REVIEW_FACTS = {"owner": "owner", "sign_year": "sign_year", "sign_date": "sign_date", "amount": "amount_wan",
                 "service_scope": "scope_summary", "person_name": "person_name", "certificate": "certificates",
                 "certificate_level": "level", "valid_through": "valid_until"}
_CONFLICT_LABELS = {"amount": "合同金额", "sign_year": "签订年份", "sign_date": "签订日期", "audit_year": "审计年度",
                    "valid_through": "有效期截止日"}
_CHINESE_NUMBERS = dict(zip("一二三四五六七八九十", range(1, 11))) | {"两": 2}
_YEAR_PATTERN = r"(?:19\d{2}|20\d{2}|2100)"
_PAGE_FLAGS = {"合同首页": "has_cover", "合同范围": "has_scope", "合同价款": "has_amount", "合同签章页": "has_contract_stamp",
               "发票": "has_invoice", "验收报告": "has_acceptance", "中标通知书": "has_award_notice", "社保证明": "has_social_security",
               "劳动合同": "has_labor_contract"}


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SearchRequest(_Body):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    limit: int = Field(20, ge=1, le=50)


class SearchPlan(_Body):
    categories: list[MaterialCategory] = Field(default_factory=list, max_length=7)
    keywords: list[Keyword] = Field(default_factory=list, max_length=12)
    year_from: int | None = Field(None, ge=1900, le=2100)
    year_to: int | None = Field(None, ge=1900, le=2100)
    require_flags: list[ArchiveFlag] = Field(default_factory=list, max_length=6)
    sort_by: Sort = "relevance"
    target_count: int | None = Field(None, ge=1, le=50)
    min_amount_wan: float | None = Field(None, ge=0, allow_inf_nan=False)
    min_title: Literal["初级", "中级", "高级", "正高"] | None = None
    min_cp_level: Literal["CP1", "CP2", "CP3", "CP4"] | None = None
    registered_major: Keyword | None = None
    project_manager_name: Keyword | None = None
    employment_status: EmploymentStatus | None = None
    dispatch_status: DispatchStatus | None = None
    filter_mode: FilterMode = "include_unknown"
    dispatch_filter: DispatchFilter = "prefer_available"
    include_resigned: bool = False

    @model_validator(mode="after")
    def ordered_years(self):
        if self.year_from is not None and self.year_to is not None and self.year_from > self.year_to:
            raise ValueError("The archive year range must be in ascending order.")
        return self


class ColumnMapping(_Body):
    table_index: int = Field(ge=0)
    fields: list[ArchiveField]


class ColumnPlan(_Body):
    column_mappings: list[ColumnMapping]


class ExportRequest(_Body):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180,
                                             pattern=r"^[^\x00-\x1f\x7f]+$")]
    group_keys: _GroupList = Field(min_length=1)
    mode: Literal["default", "template"]
    template_id: TemplateId | None = None
    table_index: int = Field(0, ge=0)
    column_mappings: list[ArchiveField] | None = None
    attachment_mode: Literal["none", "key_pages", "all_pages"] = "none"
    include_gap_note: bool = True


@dataclass(frozen=True)
class ArchivePackage:
    group_id: str
    group_key: str
    category: str
    title: str
    facts: dict
    page_roles: dict[str, bool]
    known_gaps: list[str]
    materials: list[dict]


def _year(value):
    if not isinstance(value, bool) and re.fullmatch(_YEAR_PATTERN, str(value)):
        return int(value)


def _fact_value(field, value):
    if value is None or value == "" or value == [] or isinstance(value, bool):
        return None
    if field in {"sign_year", "audit_year"}:
        return _year(value)
    if field == "sign_date":
        try:
            return date.fromisoformat(value).isoformat()
        except (TypeError, ValueError):
            return None
    if field == "amount":
        try:
            amount = Decimal(str(value))
            if amount.is_finite() and amount >= 0 and -200 <= amount.adjusted() <= 200:
                if amount.is_zero():
                    return "0"
                whole, separator, fraction = format(amount, "f").partition(".")
                return (whole + separator + fraction.rstrip("0")).rstrip(".")
        except (InvalidOperation, ValueError):
            pass
        return None
    return value if isinstance(value, (str, list)) else None


def _single(values):
    if values and all(value == values[0] for value in values[1:]):
        return values[0]


def _archive_facts(rows, review):
    facts = {}
    candidates = {field: [] for field in _CONFLICT_LABELS}
    for field, key in _ROW_FACTS.items():
        values = [value for row in rows if (value := _fact_value(field, row["structured_facts"].get(key))) is not None]
        if field in candidates:
            candidates[field].extend(values)
            continue
        if field in {"certificate", "social_security"}:
            value = list(dict.fromkeys(item for entry in values for item in (entry if isinstance(entry, list) else [entry])))
        else:
            value = _single(values)
        if value is not None and value != []:
            facts[field] = value
    if "service_scope" not in facts and rows[0]["category"] == "qualification_certificate":
        scope = _single([row["structured_facts"]["scope_summary"] for row in rows if row["structured_facts"].get("scope_summary")])
        if scope is not None:
            facts["service_scope"] = scope
    candidates["valid_through"].extend(row["valid_through"].isoformat() for row in rows if row["valid_through"] is not None)
    if review.get("verification_status") == "human_verified":
        for field, key in _REVIEW_FACTS.items():
            if (value := _fact_value(field, review.get(key))) is not None:
                if field in candidates:
                    candidates[field].append(value)
                else:
                    facts[field] = value
        if "certificate_level" not in facts and review.get("highest_title"):
            facts["certificate_level"] = review["highest_title"]
    candidates["sign_year"].extend(int(value[:4]) for value in candidates["sign_date"])
    conflicts = []
    for field, values in candidates.items():
        if (value := _single(values)) is not None:
            facts[field] = value
        elif values:
            conflicts.append(field)
    if "sign_year" in conflicts and facts.pop("sign_date", None) is not None:
        conflicts.append("sign_date")
    return facts, [f"{_CONFLICT_LABELS[field]}记录不一致，待核" for field in conflicts]


def _recognized_roles(category, *, label="", native=""):
    if category == "business_license":
        return {"营业执照"}
    if category not in ROLE_NAMES:
        return set()
    return set(_page_role(category, native, filename=label).split("、")) - {"页角色待核"}


def _archive_roles(category, rows, review):
    relevant = {"performance_contract": {"has_cover", "has_scope", "has_amount", "has_contract_stamp", "has_invoice",
                                          "has_acceptance", "has_award_notice"},
                "personnel_social_security": {"has_social_security", "has_labor_contract"}}.get(category, set())
    roles = {flag: False for flag in sorted(relevant)}
    for row in rows:
        for role in _recognized_roles(category, label=_page_role_label(row)):
            if (flag := _PAGE_FLAGS.get(role)) in roles:
                roles[flag] = True
    if review.get("verification_status") == "human_verified":
        roles.update(review.get("page_roles") or {})
        for field, flag in (("has_recent_social_security", "has_social_security"), ("has_labor_contract", "has_labor_contract")):
            if flag in roles and field in review:
                roles[flag] = review[field]
    return roles


def _archive_gaps(card, roles, rows, review):
    reviewed = review.get("verification_status") == "human_verified" and review.get("review_note")
    reviewed_gaps = review.get("known_gaps", []) if reviewed else []
    if card["kind"] == "personnel":
        checks = {"has_labor_contract": "劳动合同", "has_social_security": "社保缴费证明"}
    elif card["kind"] == "performance":
        checks = {"has_cover": "合同首页", "has_scope": "合同范围页", "has_contract_stamp": "合同双方签章页",
                  "has_invoice": "对应合同发票", "has_acceptance": "验收证明", "has_award_notice": "中标或成交通知书"}
    else:
        checks = {}
    unlabelled = [label for flag, label in checks.items() if not roles.get(flag)]
    gaps = list(reviewed_gaps)
    if card["kind"] == "personnel":
        gaps.extend(gap for gap in PERSONNEL_GAPS if gap in card["known_gaps"])
    if card["kind"] == "financial_audit" and not reviewed_gaps:
        if "known_gaps" in review:
            gaps.extend(f"档案待核提示“{note}”，请核对原件" for note in card["known_gaps"])
        else:
            unlabelled.extend(note.removeprefix("未见").removesuffix("（若招标要求须补齐）") for note in card["known_gaps"])
    gaps.extend(f"档案未标注{label}，请核对原件" for label in unlabelled)
    today = datetime.now(_COMPANY_TIMEZONE).date()
    for row in rows:
        if row["valid_through"] and row["valid_through"] < today:
            gaps.append(f"{row['name']}有效期已届满（{row['valid_through'].isoformat()}）")
        elif row["valid_from"] and row["valid_from"] > today:
            gaps.append(f"{row['name']}有效期尚未开始（{row['valid_from'].isoformat()}）")
    return list(dict.fromkeys(gaps))


def _catalog(library, actor_id, *, include_vectors: bool = False):
    with library.db._transaction() as connection:
        library.db._actor(connection, actor_id)
        backend = get_embedding_backend() if include_vectors else None
        library._company(connection)
        version = (*archive_catalog_version(connection, backend.model_id if backend else None),
                   datetime.now(_COMPANY_TIMEZONE).date())
        base_version = (version[0], version[1], version[4])
        with _CATALOG_LOCK:
            cached = _CATALOG_CACHE.get(library)
            if cached is not None:
                c_ver, c_base, c_has_vec, c_res = cached
                if (not include_vectors and c_base == base_version) or (include_vectors and c_has_vec and c_ver == version):
                    return c_res
            rows = active_material_rows(connection)
            groups, evidence = archive_documents(rows, formats=ARCHIVE_SEARCH_FORMATS, include_outside_validity=True,
                                                 embedding_library=library if backend is not None else None)
            reviews = archive_overrides(connection, package_hashes(groups, evidence))
            result = _build_catalog(connection, rows, groups, evidence, reviews, backend)
            _CATALOG_CACHE[library] = (version, base_version, backend is not None, result)
            return result


def _build_catalog(connection, rows, groups, evidence, reviews, backend):
    index = package_index(groups, evidence, reviews)
    by_evidence = {f"library-image-{row['material_id']}-{row['version']}": row for row in rows}
    group_members = {gid: [by_evidence[eid] for eid in group["evidence_ids"]] for gid, group in groups.items()}
    key_counts = Counter(members[0]["group_key"] for members in group_members.values())
    packages = {}
    for gid, members in group_members.items():
        group = groups[gid]
        card = index.cards[gid]
        key = members[0]["group_key"]
        key = key if key and key_counts[key] == 1 and key not in groups else gid
        review = reviews.get(gid, {})
        roles = _archive_roles(group["category"], members, review)
        facts, conflicts = _archive_facts(members, review)
        if card["kind"] == "personnel":
            facts.update({field: card[field] for field in PERSONNEL_FIELDS if card[field] is not None})
            roles.update(has_social_security=card["has_recent_social_security"], has_labor_contract=card["has_labor_contract"])
        elif card["kind"] == "performance":
            roles.update(card["page_roles"])
        packages[key] = ArchivePackage(
            gid, key, group["category"], group["title"], facts,
            roles, list(dict.fromkeys([*conflicts, *_archive_gaps(card, roles, members, review)])), members,
        )
    if backend is not None:
        vectors = current_archive_vectors(connection, groups, evidence, index, backend)
        index.load_vectors(vectors, backend.embed_query)
    return packages, index


def _selection(packages, keys):
    if len(set(keys)) != len(keys):
        raise ArchiveAssistantError(422, "archive_group_duplicate", "所选套包不能重复，请核对选择。")
    if any(key not in packages for key in keys):
        raise ArchiveAssistantError(409, "archive_group_unavailable", "有套包已停用或发生变化，请重新查询后选择。")
    return [packages[key] for key in keys]


def _number(value):
    return int(value) if value.isdecimal() else _CHINESE_NUMBERS[value]


def _offline_plan(query):
    text = unicodedata.normalize("NFKC", query).strip()
    categories = [category for category, terms in _CATEGORY_TERMS.items() if any(term in text for term in terms)]
    flags = []
    for flag, terms in _FLAG_TERMS.items():
        # A request about missing evidence must not become a positive proof filter.
        for term in terms:
            match = re.search(r"(?P<absent>不要求|不需要|无需|缺少|未见|没有|缺|无)?\s*" + re.escape(term), text)
            if match:
                if match["absent"] is None:
                    flags.append(flag)
                text = text[:match.start()] + " " + text[match.end():]
                break

    year_from = year_to = None
    if years := re.search(rf"({_YEAR_PATTERN})年?\s*(?:到|至|[-~—])\s*({_YEAR_PATTERN})年?", text):
        year_from, year_to = sorted((int(years[1]), int(years[2])))
        text = text.replace(years[0], " ", 1)
    elif recent := re.search(r"(?:最近|近)(\d{1,2}|[一二两三四五六七八九十])年", text):
        year_to = datetime.now(_COMPANY_TIMEZONE).year
        year_from = max(1900, year_to - max(1, _number(recent[1])) + 1)
        text = text.replace(recent[0], " ", 1)
    elif year := re.search(rf"(?<!\d)({_YEAR_PATTERN})年(以前|之前|以来|以后|之后)?", text):
        year_from = int(year[1]) if year[2] not in {"以前", "之前"} else None
        year_to = int(year[1]) if year[2] not in {"以来", "以后", "之后"} else None
        text = text.replace(year[0], " ", 1)

    target = re.search(r"(?:前\s*)?(\d{1,2}|[一二两三四五六七八九十])\s*(?:份|项|组|条|名|个)", text)
    if target:
        text = text.replace(target[0], " ", 1)
    order = "relevance"
    if ordering := re.search(r"按(?:合同)?金额(?:降序|从高到低|排序)?|金额最高|按(?:签订)?年份(?:排序)?|最新|按名称(?:排序)?", text):
        phrase = ordering[0]
        order = "amount_desc" if "金额" in phrase else "title_asc" if "名称" in phrase else "year_desc"
        text = text.replace(phrase, " ", 1)
    for category in categories:
        for term in _CATEGORY_TERMS[category]:
            text = text.replace(term, " ")
    if flags:
        text = re.sub(r"(?:齐全|俱全)(?:的)?|(?:具备|包含|附有|带有|提供|含有|拥有|有|带|附)\s+", " ", text)
    text = re.sub(r"^(?:\s*(?:帮我|请|查找|查库|搜索|查询|筛选|找出|找|列出|显示|查看|给我|把))+", "", text)
    fragments = re.split(r"[\s,，、。;；:：!?！？]+", text.strip())
    keywords = [part.strip("的和及与")[:160] for part in fragments
                if part.strip("的和及与") not in {"", "有", "带", "含", "包含", "齐全", "所有", "全部", "档案", "资料", "证明"}]
    return SearchPlan(categories=categories, keywords=list(dict.fromkeys(keywords))[:12], year_from=year_from, year_to=year_to,
                      require_flags=flags, sort_by=order, target_count=min(50, max(1, _number(target[1]))) if target else None)


_SEARCH_INSTRUCTIONS = (
    "把输入解释为公司档案筛选条件，只输出指定 JSON。categories 仅填明确提及的系统分类，"
    "keywords 只保留有区分度的主题、机构或人名。年份区间含端点。require_flags 只记录用户明确要求存在的凭证，"
    "包含社保只能按库内凭证存在理解。默认保留待核候选，明确只要已确认时才用 strict。"
    "仅用户明确查找离职档案时设置 include_resigned。只要可拟派时用 available_only。"
    "未提及条件留空，严禁推断人员或公司资格，严禁返回或编造候选档案。"
)


def _matched_packages(packages, index, plan):
    query = " ".join(plan.keywords)
    flags = set(plan.require_flags)
    perf_flags = {
        "has_contract_stamp": "require_contract_stamp", "has_invoice": "require_invoice",
        "has_acceptance": "require_acceptance", "has_award_notice": "require_award_notice",
    }
    person_flags = {"has_social_security": "require_social_security", "has_labor_contract": "require_labor_contract"}
    has_year = plan.year_from is not None or plan.year_to is not None
    wants_personnel = any(value is not None for value in (plan.employment_status, plan.dispatch_status,
                                                           plan.min_title, plan.min_cp_level,
                                                           plan.registered_major)) or plan.dispatch_filter == "available_only"
    wants_performance = plan.min_amount_wan is not None or plan.project_manager_name is not None
    by_id = {package.group_id: package for package in packages.values()}
    counts = {"confirmed_total": 0, "needs_verification_total": 0, "excluded_count": 0}
    results = []
    base = {"query": query, "filter_mode": plan.filter_mode}

    def requested(category):
        return not plan.categories or category in plan.categories

    needs_full_scan = (
        plan.registered_major is not None
        or plan.project_manager_name is not None
        or plan.sort_by != "relevance"
    )
    perf_limit = len(index.performances) if needs_full_scan else min(len(index.performances), max(plan.target_count or 50, 200))
    pers_limit = len(index.personnel) if needs_full_scan else min(len(index.personnel), max(plan.target_count or 50, 200))

    if requested("performance_contract") and not (flags & person_flags.keys() or wants_personnel):
        results.append(index.search_performances(
            **base, min_year=plan.year_from, max_year=plan.year_to, min_amount_wan=plan.min_amount_wan,
            limit=perf_limit, **{arg: flag in flags for flag, arg in perf_flags.items()},
        ))
    if requested("personnel_social_security") and not (flags & perf_flags.keys() or has_year or wants_performance):
        results.append(index.search_personnel(
            **base, min_title=plan.min_title, min_cp_level=plan.min_cp_level, employment_status=plan.employment_status,
            dispatch_status=plan.dispatch_status, dispatch_filter=plan.dispatch_filter, include_resigned=plan.include_resigned,
            limit=pers_limit, **{arg: flag in flags for flag, arg in person_flags.items()},
        ))

    matches = []
    for result in results:
        for key in counts:
            counts[key] += result[key]
        matches.extend((by_id[card["group_id"]], card, order) for order, card in enumerate(result["items"]))

    if not (flags or wants_personnel or wants_performance):
        general = [package for package in packages.values() if requested(package.category)
                   and package.category not in {"performance_contract", "personnel_social_security"}]
        texts = [" ".join([package.title, *(row["name"] for row in package.materials),
                           *(str(value) for value in package.facts.values())]) for package in general]
        scores = index._lexical_scores(unicodedata.normalize("NFKC", query).casefold(), index._index_docs(texts, str)) if query else {}
        for pos, package in enumerate(general):
            if query and not scores[pos]:
                continue
            year = package.facts.get("audit_year")
            if has_year and (year is None or year < (plan.year_from or 0) or year > (plan.year_to or 2100)):
                counts["excluded_count"] += year is not None
                continue
            matches.append((package, {"match_tier": "confirmed", "unverified_conditions": [], "relevance": scores.get(pos, 0)}, 0))
            counts["confirmed_total"] += 1

    def _norm_text(raw):
        return unicodedata.normalize("NFKC", str(raw or "")).casefold()

    def _package_contains(package, fact_keys, needle):
        parts = [package.title]
        for key in fact_keys:
            if package.facts.get(key):
                parts.append(str(package.facts[key]))
        for row in package.materials:
            parts.append(str(row.get("name") or ""))
            sf = row.get("structured_facts") or {}
            for key in fact_keys:
                val = sf.get(key)
                if val:
                    parts.append(" ".join(str(x) for x in val) if isinstance(val, list) else str(val))
        return needle in _norm_text(" ".join(parts))

    if plan.registered_major is not None or plan.project_manager_name is not None:
        major_needle = _norm_text(plan.registered_major) if plan.registered_major else None
        pm_needle = _norm_text(plan.project_manager_name) if plan.project_manager_name else None
        kept = []
        for entry in matches:
            package, match, _order = entry
            ok = True
            if major_needle and not _package_contains(
                package, ("registered_major", "certificate_name", "certificate", "role_title", "scope_summary"), major_needle
            ):
                ok = False
            if pm_needle and not _package_contains(
                package, ("project_manager_name", "person_name", "remarks"), pm_needle
            ):
                ok = False
            if ok:
                kept.append(entry)
            else:
                tier_key = "confirmed_total" if match.get("match_tier") == "confirmed" else "needs_verification_total"
                counts[tier_key] = max(0, counts[tier_key] - 1)
                counts["excluded_count"] += 1
        matches = kept

    def rank(entry):
        package, match, order = entry
        score = match["relevance"]
        year = match.get("sign_year") or package.facts.get("audit_year") or 0
        amount = match.get("amount_wan")
        dispatch = match.get("dispatch_status")
        priority = {"available": 0, "unknown": 1, "assigned": 2, "restricted": 2}.get(dispatch, 0)
        if plan.dispatch_filter != "prefer_available" or query and plan.sort_by == "relevance":
            priority = 0
        sort = {"relevance": (order if query else 0, -score, -year), "year_desc": (-year, -score),
                "amount_desc": (-(amount if amount is not None else -1), -score), "title_asc": ()}[plan.sort_by]
        return (match["match_tier"] != "confirmed", priority, sort, package.title, package.group_id)

    return [(package, match) for package, match, _ in sorted(matches, key=rank)], counts


def _match_result(package, plan, match=None):
    match = match or {}
    source = match.get("match_source")
    if source == "exact_passthrough":
        reasons = ["精确直通命中"]
    elif source == "rerank":
        reasons = [f"语义精排命中（相关度 {float(match.get('relevance') or 0.0):.2f}）"]
    elif source == "vector_maxsim":
        reasons = ["多粒度语义命中"]
    else:
        reasons = ["与检索主题相关"] if plan.keywords else []
    if match.get("match_tier") == "needs_verification":
        reasons.append("筛选条件待核对原件")
    else:
        if plan.year_from is not None or plan.year_to is not None:
            reasons.append("档案标注年份符合筛选")
        if plan.require_flags:
            reasons.append("档案标注有所选凭证")
        if plan.registered_major:
            reasons.append(f"专业命中“{plan.registered_major}”")
        if plan.project_manager_name:
            reasons.append(f"项目经理命中“{plan.project_manager_name}”")
    return {
        "group_id": package.group_id, "group_key": package.group_key, "category": package.category, "title": package.title,
        "match_reason": "、".join(reasons) if reasons else "档案分类命中",
        "facts": package.facts, "page_roles": package.page_roles, "known_gaps": package.known_gaps,
        **{key: match[key] for key in ("match_tier", "unverified_conditions", "dispatch_warning", "match_source",
                                      "lexical_score", "semantic_score", "relevance", "matched_sub_item",
                                      "confidence_tier") if key in match},
        "materials": [{"material_id": row["material_id"], "name": row["name"], "format": row["format"],
                       "page_role": _page_role_label(row),
                       "file_url": f"/company/materials/{row['material_id']}/file?version={row['version']}"}
                      for row in package.materials],
    }


def _page_role_label(row):
    value = row["structured_facts"].get("page_role")
    if isinstance(value, list):
        return "、".join(value)
    return value if isinstance(value, str) else ""


_TEMPLATE_INSTRUCTIONS = (
    "为每张 Word 表格的每一列给出且只给出一个标准字段，严格保持列顺序和列数。"
    "不要解释说明，不要生成公司事实，未识别或无对应标准字段填 blank_pending。"
)


def _mapping_plan(library, tables, selected, *, use_model=True):
    if use_model and provider.backend() == "deepseek":
        guide = [{"table_index": table["table_index"], "headers": [text[:160] for text in table["headers"]],
                  "column_count": table["column_count"]} for table in tables]
        plan = provider.json_call(library, "archive_template_columns", {
            "tables": guide, "field_labels": FIELD_LABELS, "selected_categories": sorted({row.category for row in selected}),
        }, _TEMPLATE_INSTRUCTIONS, ColumnPlan, max_tokens=2400)
    else:
        plan = ColumnPlan(column_mappings=[ColumnMapping(table_index=table["table_index"],
                    fields=[suggest_field(header) for header in table["headers"]]) for table in tables])
    by_index = {mapping.table_index: mapping for mapping in plan.column_mappings}
    if len(by_index) != len(plan.column_mappings) or any(
        table["table_index"] not in by_index or len(by_index[table["table_index"]].fields) != table["column_count"]
        for table in tables
    ) or len(by_index) != len(tables):
        raise ArchiveAssistantError(422, "archive_template_mapping_invalid", "参考表列映射未通过列数和顺序校验。")
    return [by_index[table["table_index"]].model_dump() for table in tables]


def _inspect_template(library, actor_id, incoming, keys, *, use_model=True):
    detect_type(incoming, frozenset({"docx"}))
    try:
        tables = inspect_tables(Document(incoming.temporary))
    except (PackageNotFoundError, BadZipFile, KeyError, ValueError, XMLSyntaxError) as exc:
        raise ArchiveAssistantError(422, "archive_template_unreadable", "参考 Word 无法读取，请在原应用另存后重新上传。") from exc
    if not tables:
        raise ArchiveAssistantError(422, "archive_template_no_tables", "参考 Word 正文没有可识别的原生表格。")
    packages, _ = _catalog(library, actor_id)
    mappings = _mapping_plan(library, tables, _selection(packages, keys), use_model=use_model)
    template_id = uuid4().hex
    relative = f"assistant-export/{template_id}/template.docx"
    path = library.store.resolve(relative)
    path.parent.mkdir(parents=True, exist_ok=False)
    try:
        os.link(incoming.temporary, path)
        atomic_json(path.parent / "manifest.json", {"actor_id": actor_id, "filename": incoming.filename,
                    "reference": {"path": relative, "sha256": incoming.sha256, "size_bytes": incoming.size_bytes},
                    "column_mappings": mappings})
    except BaseException:
        path.unlink(missing_ok=True)
        path.parent.rmdir()
        raise
    return {"template_id": template_id, "filename": incoming.filename, "tables": tables, "column_mappings": mappings}


def _template(library, actor_id, request):
    if request.template_id is None:
        raise ArchiveAssistantError(422, "archive_template_required", "请先上传参考 Word 并确认列映射。")
    manifest_path = library.store.resolve(f"assistant-export/{request.template_id}/manifest.json")
    try:
        manifest = json.loads(manifest_path.read_bytes())
    except FileNotFoundError as exc:
        raise ArchiveAssistantError(404, "archive_template_not_found", "当前账号没有可用的参考 Word。") from exc
    except (OSError, ValueError, TypeError) as exc:
        raise ArchiveAssistantError(409, "archive_template_integrity_failed", "参考 Word 记录无法核对，请重新上传。") from exc
    if not isinstance(manifest, dict) or manifest.get("actor_id") != actor_id:
        raise ArchiveAssistantError(404, "archive_template_not_found", "当前账号没有可用的参考 Word。")
    try:
        reference = manifest["reference"]
        if reference["path"] != f"assistant-export/{request.template_id}/template.docx":
            raise ValueError("Invalid template reference")
        recommendations = ColumnPlan.model_validate({"column_mappings": manifest["column_mappings"]}).column_mappings
        content = library.store.read_bytes(reference)
        document = Document(BytesIO(content))
    except (ArtifactIntegrityError, PackageNotFoundError, BadZipFile, KeyError, TypeError, ValueError, XMLSyntaxError) as exc:
        raise ArchiveAssistantError(409, "archive_template_integrity_failed", "参考 Word 完整性无法核对，请重新上传。") from exc
    fields = request.column_mappings
    if fields is None:
        recommendation = next((row for row in recommendations if row.table_index == request.table_index), None)
        if recommendation is None:
            raise ArchiveAssistantError(422, "archive_template_table_invalid", "指定参考表不存在，请重新选择。")
        fields = recommendation.fields
    return document, fields


def _pdf_proof_pages(content, category, caption, mode, marked_key):
    pdf = None
    try:
        with _PDF_LOCK:
            pdf = pdfium.PdfDocument(content)
            page_count = len(pdf)
        for pos in range(page_count):
            with _PDF_LOCK, closing(pdf[pos]) as page:
                if mode == "key_pages" and not (page_count == 1 and marked_key):
                    with closing(page.get_textpage()) as text_page:
                        native = text_page.get_text_range()
                    key_role = ("营业执照" in native if category == "business_license"
                                else bool(_recognized_roles(category, native=native) & _KEY_ROLES))
                    if not key_role:
                        continue
                image = render_png(page)
            yield f"{caption}（第 {pos + 1} 页）", image
    finally:
        if pdf is not None:
            with _PDF_LOCK:
                pdf.close()


def _proof_pages(library, selected, mode):
    if mode == "none":
        return
    for seq, package in enumerate(selected, 1):
        for row in package.materials:
            caption = f"{seq} {package.title}　{row['name']}"
            marked_key = bool(_recognized_roles(package.category, label=_page_role_label(row)) & _KEY_ROLES)
            if row["format"] in {"png", "jpeg"} and mode == "key_pages" and not marked_key:
                continue
            try:
                content = library.store.read_bytes(row)
                if row["format"] in {"png", "jpeg"}:
                    yield caption, content
                    continue
                yield from _pdf_proof_pages(content, package.category, caption, mode, marked_key)
            except (ArtifactIntegrityError, OSError, ProviderFailure, pdfium.PdfiumError, ValueError) as exc:
                raise ArchiveAssistantError(409, "source_integrity_failed", "所选证明原件无法读取或与已登记的文件不一致。") from exc


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _download(library, actor_id, body):
    packages, _ = _catalog(library, actor_id)
    selected = _selection(packages, body.group_keys)
    rows = [ExportRow(seq, package.title, package.category, package.facts, package.known_gaps)
            for seq, package in enumerate(selected, 1)]
    document, fields = _template(library, actor_id, body) if body.mode == "template" else (None, None)
    library.temporary_root.mkdir(parents=True, exist_ok=True)
    tmp_path = library.temporary_root / f"export-{uuid4().hex}.docx"
    try:
        try:
            with closing(_proof_pages(library, selected, body.attachment_mode)) as pictures:
                render_docx(body.title, rows, template=document, table_index=body.table_index, mappings=fields,
                            pictures=pictures, include_gap_note=body.include_gap_note, output_path=tmp_path)
        except (UnidentifiedImageError, BadZipFile) as exc:
            raise ArchiveAssistantError(409, "archive_export_unreadable", "有原件图无法嵌入 Word，请核对档案原件。") from exc
        with library.db._transaction() as connection:
            library.db._actor(connection, actor_id, lock=True)
            library.db._audit(connection, "company.assistant.export_docx", actor_id=actor_id)
    except BaseException:
        _unlink_quiet(tmp_path)
        raise
    filename = re.sub(r'[\\/:*?"<>|]', "_", body.title).rstrip(" .") or "公司档案"
    if not filename.lower().endswith(".docx"):
        filename += ".docx"
    return FileResponse(
        tmp_path,
        media_type=_DOCX_TYPE,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
        background=BackgroundTask(_unlink_quiet, tmp_path),
    )


def install_export_routes(app, library, current_user):
    router = APIRouter(prefix="/company/assistant")

    @router.post("/search")
    def search(body: SearchRequest, actor: dict = Depends(current_user)):
        if provider.backend() == "deepseek":
            plan = provider.json_call(library, "archive_search", {"query": body.query,
                                     "current_year": datetime.now(_COMPANY_TIMEZONE).year},
                                     _SEARCH_INSTRUCTIONS, SearchPlan, max_tokens=800)
        else:
            plan = _offline_plan(body.query)
        packages, index = _catalog(library, actor["user_id"], include_vectors=False)
        from .archive_retrieval import hybrid_search_for_plan

        hybrid = hybrid_search_for_plan(library, actor["user_id"], packages, plan)
        meta: dict = {}
        if hybrid is not None:
            matches, stats, meta = hybrid
        else:
            if plan.keywords:
                packages, index = _catalog(library, actor["user_id"], include_vectors=True)
            matches, stats = _matched_packages(packages, index, plan)
            meta = {"retrieval_mode": "local_hybrid" if plan.keywords else "structured_filter"}
        limit = min(body.limit, plan.target_count or body.limit)
        return {"interpreted_plan": plan.model_dump(), "total_matched": len(matches),
                **stats, **meta, "matches": [_match_result(package, plan, match) for package, match in matches[:limit]]}

    @router.post("/export/inspect-template")
    async def inspect_template(request: Request, actor: dict = Depends(current_user)):
        async with stream_upload(request, library.temporary_root, fields=frozenset({"group_keys"}),
                                 max_bytes=library.max_upload_bytes) as (incoming, fields):
            try:
                keys = _GROUP_LIST.validate_json(fields["group_keys"], strict=True)
            except (KeyError, ValidationError) as exc:
                raise ArchiveAssistantError(422, "archive_group_keys_invalid", "请选择有效的套包列表。") from exc
            return await run_in_threadpool(_inspect_template, library, actor["user_id"], incoming, keys)

    @router.post("/export/docx")
    def export(body: ExportRequest, actor: dict = Depends(current_user)):
        return _download(library, actor["user_id"], body)

    app.include_router(router)
