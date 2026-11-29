"""Search frozen declarations and proof packages without deciding eligibility.

Maintained captions establish a candidate document type, not the contents of a
scan.  In particular, a personnel package is linked by its exact native name
and frozen original hash; neither that link nor a historical role appoints a
person to the current project.  The caller still validates source artifacts.
"""
from __future__ import annotations

import copy
import hashlib
import re
from collections import Counter
from functools import lru_cache
from pathlib import PureWindowsPath


MATERIAL_MATCHING_VERSION = "material-matching.v8"

_CAPTIONS = {
    "营业执照": "business_license", "企业营业执照": "business_license",
    "事业单位法人证书": "legal_entity_certificate",
    "安全生产许可证": "safety_production_license",
    "防腐蚀施工资质证书": "anti_corrosion_construction_qualification",
    "中国腐蚀控制资质证书": "corrosion_control_qualification",
    "中国腐蚀控制设计资格证书": "corrosion_control_design_qualification",
    "开户许可证": "bank_account_license", "高新技术企业资质": "high_tech_enterprise",
    "高新技术企业证书": "high_tech_enterprise",
    "质量管理体系认证证书": "quality_management_certificate",
    "环境管理体系认证证书": "environment_management_certificate",
    "职业健康安全管理体系认证证书": "occupational_health_safety_certificate",
    "财务审计报告": "financial_audit_report", "年度审计报告": "financial_audit_report",
    "资产负债表": "financial_audit_report", "利润表": "financial_audit_report",
    "现金流量表": "financial_audit_report", "近年财务状况表": "financial_audit_report",
    "企业资质证书": "enterprise_qualification", "行业资质证书": "enterprise_qualification",
    "中国腐蚀控制安全证书": "corrosion_control_safety_certificate",
    "腐蚀控制安全证书": "corrosion_control_safety_certificate",
    "信用查询截图": "credit_query_screenshot", "信誉查询截图": "credit_query_screenshot",
}
# Equivalence is deliberately narrower than semantic relevance. ISO 9001 is
# a related standard that must still be checked on the actual certificate.
_ALIASES = {
    "工商营业执照": "business_license", "安许证": "safety_production_license",
    "高企证书": "high_tech_enterprise", "质量体系证书": "quality_management_certificate",
    "质量体系认证证书": "quality_management_certificate",
    "质量管理体系证书": "quality_management_certificate",
}
_TERMS = {**_CAPTIONS, **_ALIASES}
_STANDARD_TERMS = {"ISO9001": "quality_management_certificate", "ISO14001": "environment_management_certificate",
                   "ISO45001": "occupational_health_safety_certificate"}
_SUPPLEMENTAL_CERTIFICATES = {
    "质量管理体系": "quality_management_certificate",
    "环境管理体系": "environment_management_certificate",
    "职业健康安全": "occupational_health_safety_certificate",
    "HSE": "occupational_health_safety_certificate",
    "防腐蚀施工": "anti_corrosion_construction_qualification",
    "腐蚀控制": "corrosion_control_qualification",
    "安全证书": "corrosion_control_safety_certificate",
}
# Recognize explicit variants in tender wording, including bounded repetition
# of the certificate suffix. Maintained labels and read evidence retain their
# separate type and role checks.
_CERTIFICATE_SUFFIX = r"(?:认证)?证(?:书?证){0,2}书"
_REQUEST_TYPE_PATTERNS = {
    "quality_management_certificate": re.compile(r"质量(?:管理)?体系" + _CERTIFICATE_SUFFIX),
    "environment_management_certificate": re.compile(r"环境管理体系" + _CERTIFICATE_SUFFIX),
    "occupational_health_safety_certificate": re.compile(r"职业健康安全管理体系" + _CERTIFICATE_SUFFIX),
    "corrosion_control_qualification": re.compile(r"中国腐蚀控制[特一二三四五壹贰叁肆伍1-5]级资质证书"),
    "financial_audit_report": re.compile(r"(?:(?:19|20)\d{2}年度?)?(?:财务(?:报表)?审计报告|年度审计报告|经审计的财务报表|近[年三二两123]年?财务状况表)"),
}
_TRADE_NAME = re.compile(r"[\u4e00-\u9fff]{2,18}?(?:专业承包|施工总承包)")
_TRADE_PREFIX = re.compile(r"^(?:投标人|供应商|企业|应当|必须|须|应|需|具备|具有|持有|提供|提交|有效的?|相应的?)+")
_QUALIFICATION_TERMS = re.compile(r"(?:专业承包|施工总承包|企业资质|(?:施工|设计|安全)(?:资质|资格)证书|行业安全证书|资质证书)")
_LEVEL_COMPARATOR = re.compile(r"(?:[特一二三四五壹贰叁肆伍\d]级)?[或及]以[上下]")
_PERSON_QUALIFICATION = re.compile(
    r"拟派|项目经理|项目负责人|技术负责人|安全总监|专职安全|施工员|质检员|安全员|资料员|"
    r"建安\s*[ABC]类|建造师|职称|执业资格|考核合格证|社保|社会保险", re.I)
_PERFORMANCE_TOPIC = re.compile(r"业绩|类似项目|同类项目|类似合同|同类合同|已完成项目|历史项目")
_NON_PERFORMANCE_LEAD = re.compile(r"^(?:[（(]?[\d一二三四五六七八九十.．]+[）)、.．]?)?"
    r"(?:(?:投标|响应)?保证金|利息(?:计算|返还)|(?:拟派|主要)?(?:项目(?:经理|负责人)|(?:项目)?人员|技术负责人|安全总监)简历)")
_ENTERPRISE_SCORE = re.compile(r"(?:投标人|响应人|供应商|企业)资质")
_PERFORMANCE_SCORE = re.compile(r"(?:投标人|响应人|供应商|企业)业绩")
_CREDIT_SITES = re.compile(r"信用中国|国家企业信用信息公示系统|中国执行信息公开网|(?:中国)?裁判文书网")
_LIBRARY_KINDS = {"business_license": "business_license", "financial_audit": "financial_audit_report",
                  "performance_contract": "performance_contract", "personnel_social_security": "personnel_proof_package",
                  "qualification_certificate": "enterprise_qualification"}
_PREFILL_PERFORMANCE_LIMIT = 6
_SINCE_YEAR = re.compile(r"((?:19|20)\d{2})年(?:\d{1,2}月\d{1,2}日)?(?:以来|起|之后|以后|及以后)")
_PERFORMANCE_TYPES = {
    "项目合同": "performance_contract", "合同主要页": "performance_contract",
    "中标通知书": "performance_award_notice", "项目竣工验收文件": "performance_acceptance",
    "项目交工验收文件": "performance_acceptance", "竣工验收报告": "performance_acceptance",
    "交工验收报告": "performance_acceptance", "订单": "performance_order",
    "用户评价材料": "performance_user_evaluation",
}
_COMMON_CHECKS = ["核对原件内容、证书类别、等级及有效期；附件存在不代表满足本次要求。"]
_PERSON_CHECKS = ["历史人员资料不代表本项目派任；确认拟投入人员及岗位。",
                  "逐页核对人员、证书、等级、有效期及本次要求的网上查询或社保证明。"]
_HISTORY_CHECKS = ["历史业绩声明不能代替合同、中标或验收证明。",
                   "按本条允许的证明路径核对项目范围、签署日期和证明主要页，不以服务日期代替签署日期。",
                   "历史参与人员不代表本项目派任，历史合同额不作本项目报价。"]
_SOURCE_KINDS = {"company_material", "manual_input", "attachment"}
_BROAD_ASSEMBLY_RULES = {"explicit_qualification_materials_heading", "explicit_personnel_materials_heading",
                         "explicit_historical_performance_compilation"}
_PROOF_LABELS = {kind: caption for caption, kind in reversed(list(_CAPTIONS.items()))}
_PROOF_LABELS.update({"personnel_proof_package": "人员证明资料", "performance_contract": "业绩合同主要页",
                      "performance_award_notice": "中标通知书", "performance_acceptance": "项目验收文件",
                      "social_insurance_proof": "社会保险证明"})
_CERTIFICATE_KINDS = set(_CAPTIONS.values()) - {"financial_audit_report", "credit_query_screenshot"}
_SYSTEM_CERTIFICATE_TOPICS = {
    "质量": "quality_management_certificate",
    "环境": "environment_management_certificate",
    "职业健康安全": "occupational_health_safety_certificate",
}


def certificate_section_kinds(title: str) -> set[str]:
    """Return allowed types for an explicitly scoped certificate heading."""
    from .response_outline import chapter_topic

    topic = chapter_topic(title)
    kind = _TERMS.get(topic)
    if kind in _CERTIFICATE_KINDS:
        return {kind}
    management_system = re.fullmatch(
        r"(?P<subject>质量|环境|职业健康安全|企业|公司)?(?:管理)?体系认证(?:证书|证明(?:材料)?|材料)?", topic)
    if not management_system:
        return set()
    subject = _SYSTEM_CERTIFICATE_TOPICS.get(management_system["subject"])
    return {subject} if subject else set(_SYSTEM_CERTIFICATE_TOPICS.values())


@lru_cache(maxsize=4096)
def _cached_term_hits(value: str, request_text: bool) -> tuple:
    text = _normal(value).upper()
    hits = [{"term": term, "proof_kind": kind, "relation": "equivalent_alias" if term in _ALIASES else "maintained_type"}
            for term, kind in _TERMS.items() if term.upper() in text]
    hits.extend({"term": term, "proof_kind": kind, "relation": "related_standard_requires_validation"}
                for term, kind in _STANDARD_TERMS.items() if re.search(re.escape(term) + r"(?!\d)", text))
    if request_text:
        hits.extend({"term": term, "proof_kind": kind, "relation": "equivalent_alias"}
                    for kind, pattern in _REQUEST_TYPE_PATTERNS.items()
                    for term in dict.fromkeys(pattern.findall(text)) if term not in _TERMS)
    if request_text:
        typed_spans = [match.span() for hit in hits if hit["proof_kind"] != "enterprise_qualification"
                       for match in re.finditer(re.escape(hit["term"].upper()), text)]
        seen = {hit["term"] for hit in hits}
        for match in _QUALIFICATION_TERMS.finditer(text):
            if match[0] not in seen and not any(left <= match.start() and match.end() <= right
                                               for left, right in typed_spans):
                hits.append({"term": match[0], "proof_kind": "enterprise_qualification", "relation": "named_qualification"})
                seen.add(match[0])
    return tuple(tuple(hit.items()) for hit in hits)


def _term_hits(value: str, *, request_text: bool = False) -> list[dict]:
    return [dict(hit) for hit in _cached_term_hits(value, request_text)]


def named_certificate_kinds(quote: str) -> set[str]:
    return {hit["proof_kind"] for hit in _term_hits(quote, request_text=True)
            if hit["proof_kind"] in _CERTIFICATE_KINDS
            and hit["relation"] != "related_standard_requires_validation"}


def independent_system_score_kinds(quote: str) -> list[str]:
    """Recognize named system certificates in a per-certificate scoring cell."""
    text = _normal(quote)
    if not re.search(r"每(?:一)?(?:项|个|份|种|张|证|本)(?:证书)?(?:可)?得\d+(?:\.\d+)?分", text):
        return []
    if re.search(r"(?:均须提交|必须同时|须同时|全部提供|缺一不可|集齐|齐全方可|不接受|不得提供)", text):
        return []
    hits = [hit for hit in _term_hits(quote, request_text=True)
            if hit["proof_kind"] in _SYSTEM_CERTIFICATE_TOPICS.values()
            and hit["relation"] != "related_standard_requires_validation"]
    hits.sort(key=lambda hit: text.find(hit["term"]))
    return list(dict.fromkeys(hit["proof_kind"] for hit in hits))


def review_system_score_images(kinds, groups, attachments, sources, *, allow_synthetic=False):
    """Bind one maintained image per score kind without inferring certificate dates."""
    from pathlib import Path

    from .models import file_sha256

    rows = []
    for kind in kinds:
        options = [group for group in groups if group["proof_kind"] == kind
                   and group.get("registered_category") == "qualification_certificate"
                   and not group.get("role_exclusions") and not inactive_certificate(group.get("title"),
                       *group.get("maintained_notes", []))]
        row = {"proof_kind": kind, "label": _PROOF_LABELS[kind],
               "candidate_group_ids": [group["group_id"] for group in options], "status": "not_located"}
        rows.append(row)
        if len(options) != 1:
            if options:
                row["status"] = "ambiguous"
            continue
        group = options[0]
        origin = group.get("origin") or {}
        ids = group["attachment_ids"]
        row["status"] = "original_binding_pending"
        if (not group["can_assemble"] or not group["source_bound"] or not group["bundle_complete"] or len(ids) != 1
                or origin.get("binding") != "standalone_complete_original_image_same_path_and_hash"):
            continue
        source_id = origin["source_id"]
        source = sources.get(source_id, {})
        asset = attachments.get(ids[0], {})
        production_source = (source.get("provenance") in {"original", "derived_from_bid"} and
                             not source.get("synthetic") and not asset.get("synthetic"))
        synthetic_source = (allow_synthetic and source.get("provenance") == "synthetic" and
                            source.get("synthetic") and asset.get("synthetic"))
        if (source.get("kind") != "company_material" or source.get("library_category") != "qualification_certificate"
                or not (production_source or synthetic_source)
                or asset.get("source_refs") != [source_id] or asset.get("path") != source.get("path")
                or asset.get("sha256") != source.get("sha256") or asset.get("sha256") != origin["source_sha256"]):
            continue
        try:
            authentic = file_sha256(Path(asset["path"])) == origin["source_sha256"]
        except OSError:
            authentic = False
        if not authentic:
            continue
        row.update(status="candidate_pending_dates_and_applicability", attachment_id=ids[0], group_id=group["group_id"],
                   source_id=source_id, source_sha256=origin["source_sha256"], source_provenance=source["provenance"],
                   catalog_title=group["title"])
    return rows


def _proof_type_operators(text: str, hits: list[dict]) -> list[str]:
    """Read connectors between requested proof types, excluding other clauses.

    Full requirement logic remains in conditions.boolean_tokens. The choice
    between licence documents must not inherit the earlier organisation-type
    alternatives or the rights-and-capacity conjunction in the same sentence.
    """
    spans = sorted({(match.start(), match.end(), hit["proof_kind"])
                    for hit in hits for match in re.finditer(re.escape(hit["term"]), text, re.I)},
                   key=lambda item: (item[0], -item[1]))
    distinct = []
    for span in spans:
        if distinct and span[0] < distinct[-1][1]:
            continue  # Nested equivalent labels are one document mention.
        distinct.append(span)
    operators = []
    explicit_and = False
    for left, right in zip(distinct, distinct[1:]):
        if left[2] == right[2]:
            continue
        connector = _LEVEL_COMPARATOR.sub("", text[left[1]:right[0]])
        tokens = re.findall(r"或者|并且?|以及|及(?!以上|以下)|且|和|与|或|之一|同时", connector)
        explicit_and = explicit_and or any(token in {"并", "并且", "以及", "及", "且", "和", "与", "同时"} for token in tokens)
        operators.extend(tokens or (["及"] if re.search(r"[、，,；;]", connector) else []))
    if len({span[2] for span in distinct}) > 1:
        tail = text[distinct[-1][1]:]
        if re.match(r"(?:等(?:相关)?(?:证明|材料|文件))?(?:之一|[，,；;]?(?:上述|以上)(?:两|二|2)种(?:证明|材料|文件)任选其一)", tail):
            # A trailing alternative qualifies the listed proofs, not their
            # separator. Contradictory explicit AND wording remains mixed.
            operators = [*operators, "或"] if explicit_and else ["或"]
    return operators


def _role_exclusions(value: str, *, document_label: bool = False) -> list[str]:
    """Exclude proof mentions in applications, instructions and absence notices."""
    text = _normal(value)
    reasons = []
    role_pattern = r"申请(?:说明|流程|表|指南|材料|办理|记录|文件)|办理(?:申请|说明|流程|指南|记录)|办证指南|证书申请|样本|模板"
    # A label can establish the document role. In read certificate contents,
    # application notes and references to forms do not change its role.
    declared_role = re.search(r"(?:本文件|本材料|本页|本文|该文件|此件)(?:仅|只)?(?:是|为|属于)[^。；;，,]{0,20}(?:" + role_pattern + r")", text)
    if ((document_label and re.search(role_pattern, text)) or declared_role or
            re.search(r"(?:并非|不是|非)(?:证照|证书|证明|原件)|仅供(?:参考|申请)", text)):
        reasons.append("application_explanation_or_non_proof_role")
    if re.search(r"(?:尚未|未曾|未能|没有|未|暂未)(?:取得|获得|获取|提供|提交|上传|附上|持有|出具)[^。；;，,]{0,16}(?:证书|执照|安许证|许可证|证明|合同)|(?:尚无|暂无|缺少|待补)[^。；;，,]{0,12}(?:证书|执照|安许证|许可证|证明|合同)|(?:证书|执照|许可证|证明|合同)[^。；;，,]{0,8}(?:待补|未提供|未取得|缺失)", text):
        reasons.append("proof_not_provided_or_not_obtained")
    return reasons


def _sha(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _normal(value: str) -> str:
    return re.sub(r"\s+", "", value)


def _caption(value: str) -> str:
    value = _normal(value)
    value = re.sub(r"^(?:[（(]\d+[）)]|\d+(?:\.\d+)*[、．.:：]?)", "", value)
    return re.sub(r"(?:原件扫描件|扫描件|复印件)$", "", value).strip("：:。.")


def compact_maintained_notes(notes, *, limit: int = 600) -> list[str]:
    """Keep distinct registered fields and summarize repeated page roles."""
    fields, roles = [], []
    for note in notes:
        if not isinstance(note, str):
            continue
        for value in note.split(" | "):
            value = re.sub(r"^固定资料库(?:成套原件图像（第\d+/\d+页：.*?）|选用的原件图像)。\s*", "", value).strip()
            if value.startswith("页面/文件角色："):
                roles.append(value.partition("：")[2])
            elif value:
                fields.append(value)
    fields = list(dict.fromkeys(fields))
    fields.sort(key=lambda part: not part.startswith(("证书名称：", "签订年份：", "审计年度：", "服务范围/专业：", "含验收报告：", "资质/职称等级：", "岗位/专业角色：")))
    if roles:
        fields.insert(0, "页面/文件角色：" + "、".join(dict.fromkeys(roles))[:80])
    compact = " | ".join(fields)[:limit].rstrip(" |")
    return [compact] if compact else []


def _registered_category(native_key, pages, refs, source_map):
    categories = {source_map.get(ref, {}).get("library_category") for ref in refs}
    if len(categories) == 1 and None not in categories and all(source_map[ref].get("kind") == "company_material" for ref in refs):
        return next(iter(categories))
    if not refs or not all(source_map.get(ref, {}).get("kind") == "company_material" for ref in refs):
        return None
    return next((category for category in _LIBRARY_KINDS if all(
        page.get("bundle_id") == native_key and native_key.startswith(f"library-group-{category}-") for page in pages)), None)


def _caption_kind(title: str, notes: list[str], category: str | None) -> str:
    caption = _caption(title)
    exact = _TERMS.get(caption) or _PERFORMANCE_TYPES.get(caption)
    if category and category != "qualification_certificate" and category in _LIBRARY_KINDS:
        return _LIBRARY_KINDS[category]
    if exact:
        return exact
    clean = re.sub(r"[（）()\s-]", "", caption).upper()
    certificate_names = [value for note in notes for value in re.findall(r"证书名称：([^|]+)", note)]
    if category == "qualification_certificate":
        if "腐蚀控制" in title and "安全证书" in title:
            return "corrosion_control_safety_certificate"
        for label in [*certificate_names, title]:
            hits = {hit["proof_kind"] for hit in _term_hits(label, request_text=True)} & (_CERTIFICATE_KINDS - {"enterprise_qualification"})
            if len(hits) == 1:
                return hits.pop()
        return "enterprise_qualification"
    for standard, kind in _STANDARD_TERMS.items():
        certificates = [label for label, value in _TERMS.items() if value == kind]
        if clean == standard or any(clean in {standard + label, label + standard} for label in certificates):
            return kind
    if _REQUEST_TYPE_PATTERNS["financial_audit_report"].fullmatch(clean):
        return "financial_audit_report"
    if re.fullmatch(r"[\u4e00-\u9fff]{2,14}(?:专业承包|施工总承包)(?:[特一二三四五壹贰叁肆伍1-5]级)?(?:资质证书)?", clean):
        return "enterprise_qualification"
    if _CREDIT_SITES.search(clean) and re.search(r"截图|查询结果|信用报告", clean):
        return "credit_query_screenshot"
    return "unclassified_proof"


def _field(value):
    if isinstance(value, dict):
        return value.get("value", "")
    return value if isinstance(value, str) else ""


def _record_sources(record: dict) -> list[dict]:
    fields = ("source_id", "source_sha256", "unit_id", "block_id", "locator", "page", "row", "row_sha256")
    return [{key: item[key] for key in fields if key in item} for item in record.get("citations", [])]


def _record_view(record: dict) -> dict:
    values = {}
    for key, value in record.get("fields", {}).items():
        if key == "certificate_declarations":
            values[key] = [{"declaration_id": item.get("declaration_id"), "status": item.get("status"),
                            **{name: _field(item.get(name)) for name in
                               ("certificate_name", "level", "number", "specialty")}}
                           for item in value]
        elif isinstance(value, list):
            values[key] = [_field(item) for item in value]
        else:
            values[key] = _field(value)
    return {"record_id": record["record_id"], "kind": record["kind"], "status": record["status"],
            "declared_fields": values, "citations": _record_sources(record),
            "source_refs": list(dict.fromkeys(item["source_id"] for item in record.get("citations", []))),
            "qualification_result": "not_determined", "project_assignment": "not_made",
            "assurance": record.get("assurance", "historical_declaration_not_independent_proof"),
            "pending_checks": _PERSON_CHECKS[:] if record["kind"] == "personnel_declaration" else _HISTORY_CHECKS[:]}


def _historical_derivation(binding: dict, selection: dict | None, title: str, count: int,
                           records: list[dict], source_map: dict) -> dict | None:
    """A frozen declared split relation permits display, never qualification.

    Agent visual review is intentionally separate from user verification. The
    parent's PDF page interval remains an explicitly unverified declaration.
    """
    child = source_map.get(binding.get("child_source_id"), {})
    parent = source_map.get(binding.get("parent_source_id"), {})
    candidates = [record for record in records if record["record_id"] == binding.get("record_id") and
                  record["kind"] == "historical_performance" and record["status"] == "usable_provisional"]
    if len(candidates) != 1 or selection is None:
        return None
    record = candidates[0]
    name = _field(record.get("fields", {}).get("project_name"))
    visual = binding.get("visual_review", {})
    pages = list(range(1, count + 1))
    reviewed = visual.get("physical_pages", [])
    citations = [item for item in _record_sources(record) if
                 item.get("source_id") == binding.get("parent_source_id") and
                 item.get("source_sha256") == binding.get("parent_source_sha256")]
    if not (binding.get("relation") == "user_authorized_bid_split" and binding.get("derivation_id") and
            child.get("provenance") == "derived_from_bid" and child.get("kind") == "company_material" and
            parent.get("kind") == "company_material" and _sha(binding.get("child_source_sha256")) and
            _sha(binding.get("parent_source_sha256")) and
            child.get("sha256") == binding.get("child_source_sha256") == selection.get("source_sha256") and
            parent.get("sha256") == binding.get("parent_source_sha256") and citations and
            selection.get("source_id") == binding.get("child_source_id") and
            selection.get("selection_id") == binding.get("selection_id") and selection.get("format") == "pdf_pages" and
            selection.get("pages") == binding.get("physical_pages") == pages and
            visual.get("method") == "agent_visual_review_of_local_render" and
            visual.get("status") == "candidate_identity_and_boundary_reviewed" and
            visual.get("project_title") == name == title and name and
            isinstance(reviewed, list) and len(set(reviewed)) == len(reviewed) and
            {1, count}.issubset(reviewed) and set(reviewed).issubset(pages) and visual.get("observations") and
            binding.get("parent_locator", {}).get("status") == "declared_unverified_parent_page_range" and
            binding.get("parent_locator", {}).get("text") and
            binding.get("qualification_result") == "not_determined" and
            binding.get("project_assignment") == "not_made"):
        return None
    return {"record_id": record["record_id"], "kind": record["kind"], "derivation_id": binding["derivation_id"],
            "basis": "frozen_declared_bid_split_and_agent_visual_project_mapping", "citations": citations,
            "child_source_id": binding["child_source_id"], "child_source_sha256": binding["child_source_sha256"],
            "parent_locator_status": binding["parent_locator"]["status"]}


def _direct_image_origin(group_kind: str, pages: list[dict], refs: list[str], source_map: dict) -> dict | None:
    """A standalone original image or grouped original image bundle needs no synthetic page-selection record.

    A cropped/rendered page differs from the original file path or hash and
    cannot use this whole-file binding to borrow its parent document's scope.
    """
    valid_suffixes = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}
    if group_kind == "single" and len(pages) == 1 and len(refs) == 1:
        page, original = pages[0], source_map.get(refs[0], {})
        if not (original.get("kind") in {"company_material", "attachment"} and page.get("page_count", 1) == 1 and
                page.get("page_index", 1) == 1 and page.get("path") and original.get("path") and
                _sha(page.get("sha256")) and page["sha256"] == original.get("sha256")):
            return None
        path, original_path = PureWindowsPath(str(page["path"])), PureWindowsPath(str(original["path"]))
        if path != original_path or path.suffix.lower() not in valid_suffixes:
            return None
        return {"source_id": refs[0], "source_sha256": original["sha256"], "format": "whole_image",
                "binding": "standalone_complete_original_image_same_path_and_hash", "pages": [1], "package_parts": []}
    if group_kind == "bundle" and len(pages) >= 2:
        image_sources = []
        for idx, page in enumerate(pages, 1):
            page_refs = page.get("source_refs") or []
            if len(page_refs) != 1 or page.get("page_index") != idx or page.get("page_count") != len(pages):
                return None
            ref = page_refs[0]
            original = source_map.get(ref, {})
            if not (original.get("kind") in {"company_material", "attachment"} and page.get("path") and original.get("path")
                    and _sha(page.get("sha256")) and page["sha256"] == original.get("sha256")):
                return None
            path, original_path = PureWindowsPath(str(page["path"])), PureWindowsPath(str(original["path"]))
            if path != original_path or path.suffix.lower() not in valid_suffixes:
                return None
            image_sources.append({"source_id": ref, "source_sha256": original["sha256"]})
        return {"format": "grouped_images",
                "binding": "grouped_complete_original_images_same_paths_and_hashes",
                "pages": list(range(1, len(pages) + 1)), "package_parts": [],
                "image_sources": image_sources}
    return None


def _proof_groups(attachments: list[dict], records: list[dict], sources: list[dict] | None,
                  selections: list[dict] | None, derivations: list[dict] | None = None) -> list[dict]:
    grouped = {}
    for attachment in attachments:
        key = ("bundle", attachment["bundle_id"]) if attachment.get("bundle_id") else ("single", attachment["attachment_id"])
        grouped.setdefault(key, []).append(attachment)
    native_counts = Counter(key[1] for key in grouped)
    reserved_ids = {key[1] for key in grouped}
    used_ids = set()
    source_map = {item["source_id"]: item for item in sources or []}
    selection_map = {item["selection_id"]: item for item in selections or []}
    output = []
    for (group_kind, native_key), pages in sorted(grouped.items()):
        key = native_key if native_counts[native_key] == 1 else f"{group_kind}:{native_key}"
        if native_counts[native_key] > 1:
            while key in reserved_ids or key in used_ids:
                key = ":" + key
        used_ids.add(key)
        pages = sorted(pages, key=lambda item: (item.get("page_index", 1), item["attachment_id"]))
        refs = list(dict.fromkeys(ref for page in pages for ref in page.get("source_refs", [])))
        title = pages[0]["title"]
        counts = {page.get("page_count", 1) for page in pages}
        complete = (len(counts) == 1 and len(pages) == next(iter(counts)) and
                    [page.get("page_index", 1) for page in pages] == list(range(1, len(pages) + 1)) and
                    len({page["attachment_id"] for page in pages}) == len(pages) and
                    all(page["title"] == title for page in pages))
        assets_complete = all(page.get("path") and _sha(page.get("sha256")) and page.get("source_refs") for page in pages)
        bound = bool(refs and sources is not None and all(
            ref in source_map and source_map[ref].get("kind") in _SOURCE_KINDS and
            _sha(source_map[ref].get("sha256")) for ref in refs))
        # A selection id names a bundle. A colliding standalone attachment
        # cannot borrow that bundle's selected original pages.
        selection = selection_map.get(native_key) if group_kind == "bundle" or native_counts[native_key] == 1 else None
        origin = None
        if selection:
            original = source_map.get(selection["source_id"], {})
            count = len(selection.get("pages", [])) + len(selection.get("package_parts", []))
            bound = bool(bound and original.get("sha256") == selection["source_sha256"] and
                         original.get("kind") in _SOURCE_KINDS and count == len(pages) and
                         selection["title"] == title and all(
                             source_map[ref].get("sha256") == selection["source_sha256"] for ref in refs))
            origin = {name: selection[name] for name in
                      ("selection_id", "source_id", "source_sha256", "format", "pages", "package_parts") if name in selection}
        elif native_key not in selection_map and (direct_origin := _direct_image_origin(group_kind, pages, refs, source_map)):
            origin = direct_origin
        elif selections is not None:
            bound = False
        original_hashes = {source_map[ref].get("sha256") for ref in refs if ref in source_map}
        linked = []
        history_kind = None
        for record in records:
            if record["status"] != "usable_provisional":
                continue
            person = record["kind"] == "personnel_declaration"
            name = _normal(_field(record.get("fields", {}).get("name" if person else "project_name")))
            if not name:
                continue
            identity_matches = _normal(title) == name
            suffix_kind = None
            if not person:
                for suffix, kind in _PERFORMANCE_TYPES.items():
                    if _normal(title) == name + suffix:
                        identity_matches, suffix_kind = True, kind
                if identity_matches and name.endswith("合同"):
                    suffix_kind = "performance_contract"
            if not identity_matches:
                continue
            lineage = [item for item in _record_sources(record) if item.get("source_sha256") in original_hashes]
            if bound and lineage:
                history_kind = suffix_kind or history_kind
                linked.append({"record_id": record["record_id"], "kind": record["kind"],
                               "basis": "exact_native_name_and_same_frozen_original_hash" if person else
                               "exact_native_project_title_and_same_frozen_original_hash",
                               "citations": lineage})
        category = _registered_category(native_key, pages, refs, source_map)
        maintained_notes = compact_maintained_notes([
            *(source_map.get(ref, {}).get("library_summary") for ref in refs),
            *(desc for page in pages if isinstance((desc := page.get("description")), str)
              and (category or " | " in desc or "套包：" in desc or "标签：" in desc)),
        ])
        proof_kind = _caption_kind(title, maintained_notes, category)
        if linked and all(link["kind"] == "personnel_declaration" for link in linked):
            proof_kind = "personnel_proof_package"
        elif history_kind:
            proof_kind = history_kind
        declared_derivations = [item for item in derivations or [] if item.get("selection_id") == native_key and selection]
        derived_links = [_historical_derivation(item, selection, title, len(pages), records, source_map)
                         for item in declared_derivations]
        derivation_valid = len(derived_links) == 1 and derived_links[0] is not None
        if derivation_valid and bound:
            linked = [derived_links[0]]
            proof_kind = "historical_performance_package"
        problems = []
        if declared_derivations and not derivation_valid:
            problems.append("派生资料与历史业绩声明的冻结来源、项目或完整物理页绑定不成立，不可装配。")
        inactive = (category == "qualification_certificate" or proof_kind in _CERTIFICATE_KINDS) and inactive_certificate(
            title, *maintained_notes, *(page.get("status") for page in pages),
            *(source_map[ref].get("library_summary") for ref in refs if ref in source_map))
        if inactive:
            problems.append("证书已标为历史参考、过期或停用，不可装配。")
        if not complete:
            problems.append("证明包页码或页数不完整，不可拆页冒充完整证明。")
        if not bound:
            problems.append("证明包尚未绑定完整冻结来源与明确选择范围。")
        if not assets_complete:
            problems.append("证明页缺少冻结文件路径、hash或来源，不能装配。")
        if proof_kind == "unclassified_proof":
            problems.append("证明类别未可靠识别，不能按文件名中的宽泛关键词归入具体要求。")
        if len(linked) > 1:
            problems.append("同名历史记录不唯一，须明确人员或项目身份后再装配。")
        role_exclusions = list(dict.fromkeys(reason for page in pages for reason in
            _role_exclusions(" ".join(str(page.get(field, "")) for field in ("title", "description", "document_role")), document_label=True)))
        if role_exclusions:
            problems.append("资料包含申请、说明或未提供声明，不能作为所请求证明装配。")
        pending = (_PERSON_CHECKS if proof_kind == "personnel_proof_package" else _HISTORY_CHECKS if
                   proof_kind.startswith("performance_") or proof_kind == "historical_performance_package" else _COMMON_CHECKS)
        if proof_kind == "historical_performance_package":
            pending = [*pending, "本包是人工标书选取的历史证明；未认定合同全文或本次所需主要页逐页完整。",
                       "本次agent视觉查看不是用户核验；父文档页范围仍为未核实的登记关系。"]
        registered_text = " ".join([title, *maintained_notes])
        secondary_kinds = []
        if category == "qualification_certificate" and proof_kind == "enterprise_qualification" and (
                "腐蚀控制" in registered_text and "安全证书" in registered_text):
            secondary_kinds.append("corrosion_control_safety_certificate")
        if proof_kind == "performance_contract" and category == "performance_contract" and (
                re.search(r"含验收报告[：:]是|页面/文件角色[：:][^|]*(?:验收|交工)|(?:附|含|及|与)(?:竣工|交工)?验收(?:报告|单|文件)|交工(?:证明|报告)", registered_text)):
            secondary_kinds.append("performance_acceptance")
        group_entry = {"group_id": key, "group_kind": group_kind, "native_group_id": native_key,
                       "title": title, "proof_kind": proof_kind,
                       "attachment_ids": [page["attachment_id"] for page in pages], "page_count": len(pages),
                       "source_refs": refs, "origin": origin, "record_links": linked,
                       "bundle_complete": complete, "source_bound": bound,
                       "can_assemble": complete and bound and assets_complete and proof_kind != "unclassified_proof" and len(linked) <= 1
                       and (not declared_derivations or derivation_valid) and not role_exclusions and not inactive,
                       "status": "assemblable" if not problems else "applicability_review",
                       "derivation_proofs": declared_derivations,
                       "role_exclusions": role_exclusions,
                       "pending_checks": [*problems, *pending], "qualification_result": "not_determined",
                       "project_assignment": "not_made", "asset_validation": "frozen_manifest_metadata_only"}
        if maintained_notes:
            group_entry["maintained_notes"] = maintained_notes
        if category:
            group_entry["registered_category"] = category
        if secondary_kinds:
            group_entry["secondary_kinds"] = secondary_kinds
        output.append(group_entry)
    return output


def _scope_group_read_text(group: dict, parsed: dict | None, selection_sha256: str | None = None) -> None:
    """Read only the selected original PDF pages or DOCX image/OCR descendants.

    A historical bid's nearby paragraphs, tables and other images never become
    text for a selected scan. Reader-owned image locators bind OCR descendants
    to a selected package part; a filename or whole-document hash is not scope.
    """
    origin = group.get("origin") or {}
    rows = []
    expected = set(origin.get("pages", [])) if origin.get("format") == "pdf_pages" else set(origin.get("package_parts", []))
    observed, unread = set(), set()
    indexed = bool(parsed and parsed.get("schema_version") == "material.content.parsed.v1")
    if indexed:
        # A selected view cannot lend one group's full page to another group's
        # cropped selection or a colliding attachment ID.
        binding = {key: group[key] for key in ("group_id", "origin", "attachment_ids", "source_refs")}
        if binding not in parsed.get("group_bindings", []):
            parsed = None
    if parsed is not None and group["source_bound"] and origin and expected:
        for doc in parsed.get("documents", []):
            if (doc.get("source_id") != origin.get("source_id") or doc.get("sha256") != origin.get("source_sha256")
                    or doc.get("role") == "tender"):
                continue
            for unit in doc.get("units", []):
                if unit.get("source_id") != origin["source_id"]:
                    continue
                if indexed and group["group_id"] not in unit.get("material_content_group_ids", []):
                    continue
                blocks = unit.get("blocks", [])
                if origin.get("format") == "pdf_pages":
                    keys = {unit.get("page")} & expected
                    selected = blocks if keys else []
                elif origin.get("format") == "docx_images":
                    images = [(block.get("locator"), block.get("image_ref", {}).get("package_part"))
                              for block in blocks if block.get("kind") == "image" and block.get("image_ref")
                              and block.get("source_id") == origin["source_id"]]
                    images = [(locator, part) for locator, part in images if part in expected and locator]
                    keys = {part for _, part in images}
                    selected = [block for block in blocks if any(
                        block.get("locator", "").startswith(locator + "/ocr/") for locator, _ in images)]
                else:
                    continue
                if not keys:
                    continue
                complete = unit.get("coverage", {}).get("status") in {"read", "empty"}
                partial_native = (indexed and origin.get("format") == "pdf_pages" and
                                  unit.get("coverage", {}).get("status") == "needs_ocr" and
                                  unit.get("material_content_native_readable") is True)
                partial_ocr = (indexed and unit.get("coverage", {}).get("status") == "needs_ocr" and
                               unit.get("material_content_ocr_candidate_readable") is True and
                               unit.get("transcription_status") == "ocr_transcribed_unverified" and
                               selection_sha256 is not None and
                               parsed.get("group_selection_sha256s", {}).get(group['group_id']) == selection_sha256)
                if not complete:
                    unread.update(keys)
                    if not partial_native and not partial_ocr:
                        continue
                else:
                    observed.update(keys)
                for block in selected:
                    if block.get("source_id") != origin["source_id"]:
                        continue
                    machine_text = not complete and partial_ocr and block.get('origin') == 'ocr'
                    if not complete and not (machine_text or partial_native and block.get('origin', 'native') == 'native'):
                        continue
                    text = "\n".join([block.get("text", ""), *[" | ".join(row) for row in block.get("rows", [])]]).strip()
                    if not text:
                        continue
                    hits = _term_hits(text)
                    hits.extend({"term": term, "proof_kind": kind, "relation": "proof_family_text"}
                                for term, kind in _PERFORMANCE_TYPES.items() if term in _normal(text))
                    rows.append({"source_id": origin["source_id"], "source_sha256": origin["source_sha256"],
                                 "unit_id": unit.get("unit_id"), "block_id": block.get("block_id"),
                                 "locator": block.get("locator"), "page": unit.get("page"),
                                 "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                                 **({"content_coverage": "partial_native_page_needs_ocr"} if partial_native and not machine_text else {}),
                                 **({"content_coverage": "ocr_transcribed_unverified", "candidate_only": True} if machine_text else {}),
                                 "hits": hits, "role_exclusions": _role_exclusions(text)})
    group["read_text_basis"] = rows
    group["read_scope_status"] = ("not_supplied" if parsed is None else "unbound" if not origin or not group["source_bound"]
                                  else "read" if expected and expected <= observed and not unread else "unread_or_incomplete")
    group["read_scope_unread_count"] = len((expected - observed) | unread)
    authoritative_rows = [row for row in rows if not row.get("candidate_only")]
    machine_rows = [copy.deepcopy(row) for row in rows if row.get("candidate_only")]
    if machine_rows:
        group["machine_findings_pending_review"] = machine_rows
    body_exclusions = list(dict.fromkeys(reason for row in authoritative_rows for reason in row["role_exclusions"]))
    # A maintained label may be assembled as a candidate with unknown fields.
    # Explicit contrary read evidence must still prevent assembly.
    body_kinds = {hit["proof_kind"] for row in authoritative_rows for hit in row["hits"]}
    comparisons = _CERTIFICATE_KINDS if group.get("registered_category") else set(_TERMS.values())
    if (group["proof_kind"] in comparisons and body_kinds & comparisons and
            group["proof_kind"] not in body_kinds and group["proof_kind"] != "enterprise_qualification"):
        body_exclusions.append("conflicting_read_document_type")
    if body_exclusions:
        group["role_exclusions"] = list(dict.fromkeys([*group["role_exclusions"], *body_exclusions]))
        group["can_assemble"] = False
        group["status"] = "applicability_review"
        group["pending_checks"].append("明确读取内容属于其他证明类别、申请说明或未提供声明，禁止作为本条证明装配。")


def _requested_person_identity(text: str) -> dict:
    """Recognize bounded explicit name syntax, never infer a name from a role."""
    value = _caption(text)
    value = re.sub(r"^(?:人员要求|人员资格要求|人员资质要求)[：:]?", "", value)
    # Source extraction can include a section heading, a role subheading and
    # an enumerated rule. Remove only these structural prefixes, preserving a
    # literal name following a role (项目负责人张三须...) for exact comparison.
    for _ in range(3):
        previous = value
        value = re.sub(r"^(?:拟投入人员|拟派人员|指定人员|项目技术负责人|项目负责人|项目经理|人员)[：:]?", "", value)
        value = re.sub(r"^[（(]\d+[）)]", "", value)
        if value == previous:
            break
    match = re.match(r"[（(]?([\u4e00-\u9fff]{2,4})[）)]?(?:必须|应当|须|应|需)(?:提供|提交|具有|具备|持有|出具)", value)
    if not match:
        match = re.match(r"[（(]?([\u4e00-\u9fff]{2,4})[）)]?(?:提供|提交|具有|具备|持有|出具)", value)
    if match and match[1] not in {"响应人", "投标人", "供应商", "企业", "公司", "负责人", "工程师", "所有人员"}:
        return {"status": "explicit_single_person", "names": [match[1]], "basis": "literal_name_before_proof_instruction"}
    if re.match(r"[\u4e00-\u9fff]{2,4}(?:[、和与及][\u4e00-\u9fff]{2,4})+(?:均?须|应|需)", value):
        return {"status": "unsupported_named_expression", "names": [], "basis": "multiple_literal_names_need_separate_requirements"}
    actor = re.match(r"(.{1,40}?)(?:必须|应当|须|应|需)?(?:提供|提交|具有|具备|持有|出具)", value)
    if actor and not re.match(r"^(?:响应人|投标人|供应商|企业|公司|负责人|工程师|所有人员|项目组人员|技术人员|拟派|拟投入|请|均|须|应|需|必须)", actor[1]):
        return {"status": "unsupported_named_expression", "names": [], "basis": "unrecognized_literal_proof_subject_requires_review"}
    return {"status": "generic_role_or_unrecognized", "names": [], "basis": "no_name_inferred"}


def _explicit_years(text: str) -> list[int]:
    span = re.search(r"((?:19|20)\d{2})年?(?:至|到|[-—–~～])((?:19|20)\d{2})年?", text)
    if span:
        first, last = map(int, span.groups())
        if 0 <= last - first <= 20:
            return list(range(first, last + 1))
    return sorted({int(year) for year in re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", text)})


def _performance_text(raw):
    clauses = re.split(r"[\n。；;]", raw)
    if _NON_PERFORMANCE_LEAD.match(_normal(clauses[0])) and not any(
            _PERFORMANCE_SCORE.search(clause) for clause in clauses[1:]):
        return ""
    return "；".join(clause for clause in clauses if not _NON_PERFORMANCE_LEAD.match(_normal(clause)))


def _proof_request(requirement: dict) -> dict:
    text = _normal(requirement["text"])
    heading = _caption(requirement["text"])
    clauses = re.split(r"[。；;，,\n]|(?:但是|但)(?=(?:仍|应|须|需|必须|应当)?(?:提供|提交|附|具备|具有))", text)
    negative_pattern = r"(?:无需|无须|不得|禁止|不需|不必|不要求|不)(?:再|另行|重复)?(?:提供|提交|附)"
    negative_clauses = [clause for clause in clauses if re.search(negative_pattern, clause)]
    positive_text = "；".join(clause for clause in clauses if not re.search(negative_pattern, clause))
    result = {"rule": "explicit_proof_type_search", "kinds": [], "alternatives": [],
              "original_text": requirement["text"], "query_terms": [], "negative_clauses": negative_clauses,
              "conditions": {"raw_text": requirement["text"], "validation": "pending_original_evidence",
                             "boolean_tokens": re.findall(r"或者|并且|以及|及(?!以上|以下)|且|和|与|或|之一|同时", text),
                             "negation_tokens": re.findall(r"无需|无须|不得|禁止|不需|不必|不要求|未被|不得低于|不低于", text),
                             "dates_levels_and_standards": re.findall(r"(?:19|20)\d{2}年?|\d+日内|[一二三四五贰叁壹肆伍\d]+级(?:及以上)?|ISO\s*\d+|CP[234]|有效(?:期)?", requirement["text"], re.I)}}
    if re.search(r"不得不|并非(?:无需|无须|不需)|不是(?:无需|无须|不需)", text):
        result["rule"] = "ambiguous_negation_requires_review"
        return result
    if negative_clauses and re.search(r"将|否则|视为|无效|否决|不予|后果|不合格|无资格", text):
        result["rule"] = "negative_condition_consequence_requires_review"
        return result
    if re.search(r"(?:提供|提交|附上?|出具)[^。；;，,]{0,40}(?:申请说明|办理流程|申请表|办证指南|申请流程|办理申请说明)", positive_text):
        result["rule"] = "non_proof_document_role_not_searched"
        return result
    if negative_clauses and not any(re.search(r"提供|提交|具有|具备|持有|出具", clause) for clause in clauses if clause not in negative_clauses):
        result["rule"] = "negative_proof_instruction_not_searched"
        return result
    search_text = positive_text
    performance_text = _performance_text(requirement["text"])
    # A scoring grid can carry independent enterprise and performance rows.
    # Rejoin wrapped table lines inside numbered scoring rows before splitting subjects.
    numbered_chunks = re.split(r"(?m)(?=^\s*\d+\t)", requirement["text"])
    raw_rows = [re.sub(r"\s*\n\s*", "", chunk).strip() for chunk in numbered_chunks if chunk.strip()] if len(numbered_chunks) > 1 else requirement["text"].splitlines()
    enterprise_rows = [row for row in raw_rows if _ENTERPRISE_SCORE.search(row) and
                       _QUALIFICATION_TERMS.search(_normal(row)) and not _PERSON_QUALIFICATION.search(row)]
    performance_rows = [row for row in raw_rows if _PERFORMANCE_SCORE.search(row)]
    broad_heading = heading in {"资质材料", "公司资质材料", "企业资质材料", "人员要求材料", "人员材料", "项目人员资料"}
    if (requirement.get("contract_evidence_scope", {}).get("stage") == "contract_performance"
            and requirement.get("response_mode") == "procedure"):
        result["rule"] = "contract_performance_evidence_for_counterparty"
        return result
    supplemental = _supplemental_certificate_request(requirement, search_text)
    if supplemental and supplemental.get("optional_support_only"):
        return {**result, **supplemental}
    if _NON_PERFORMANCE_LEAD.match(text) and _PERFORMANCE_TOPIC.search(text) and not performance_text and not supplemental:
        result["rule"] = "non_performance_document_role_not_searched"
        return result
    if not broad_heading and requirement.get("response_mode") not in {"attachment", "factual_response", "table"}:
        if supplemental:
            return {**result, **supplemental}
        result["rule"] = "unsupported_response_mode_for_proof_search"
        return result
    if any(re.search(r"^(?:由)?(?:采购人|招标人|采购方|招标方|发包人|业主)(?:负责)?(?:必须|应当|须|应|需|将)?(?:提供|提交|出具)|由(?:采购人|招标人|采购方|招标方|发包人|业主)(?:负责)?(?:提供|提交|出具)", clause)
           for clause in re.split(r"[；;，,]", search_text)):
        result["rule"] = "non_bidder_proof_provider_requires_review"
        return result
    if heading in {"资质材料", "公司资质材料", "企业资质材料"}:
        result.update(rule="explicit_qualification_materials_heading", kinds=sorted(_CERTIFICATE_KINDS))
    elif heading in {"人员要求材料", "人员材料", "项目人员资料"}:
        result.update(rule="explicit_personnel_materials_heading", kinds=["personnel_proof_package"])
    elif enterprise_rows and performance_rows and len(raw_rows) > 1:
        # Proofs on different scoring rows are independent. In particular,
        # nearby staff scoring and its social-insurance text do not own them.
        performance = _proof_request({**requirement, "text": "；".join(performance_rows)})
        enterprise = _proof_request({**requirement, "text": "；".join(enterprise_rows)})
        kinds = list(dict.fromkeys([*enterprise["kinds"], *performance["kinds"]]))
        result.update(rule=performance["rule"], kinds=kinds,
                      alternatives=[*performance["alternatives"], *({"proof_kind": kind} for kind in enterprise["kinds"])],
                      historical_package_candidates=performance.get("historical_package_candidates", False),
                      performance_compilation=performance.get("performance_compilation", False),
                      qualification_names=enterprise.get("qualification_names", []),
                      query_terms=enterprise["query_terms"], alternatives_operator="and")
        result["scoring_proof_rows"] = {**{kind: enterprise_rows for kind in enterprise["kinds"]},
                                       **{kind: performance_rows for kind in performance["kinds"]}}
        result["conditions"]["proof_boolean_tokens"] = ["及"]
        return result
    elif "社会保险" in search_text or "社保证明" in search_text:
        result["kinds"] = ["social_insurance_proof"]
    elif _CREDIT_SITES.search(search_text) and re.search(r"截图|查询结果|信用报告|证明", search_text):
        result["kinds"] = ["credit_query_screenshot"]
        result["credit_sites"] = list(dict.fromkeys(site.removeprefix("中国") if site.endswith("裁判文书网") else site
                                                     for site in _CREDIT_SITES.findall(search_text)))
    elif _PERFORMANCE_TOPIC.search(search_text) and _PERFORMANCE_TOPIC.search(performance_text):
        result["rule"] = "performance_proof_paths_require_separate_review"
        paths = []
        if "合同" in search_text:
            paths.append({"proof_kind": "performance_contract", "date_basis": "contract_signature_date",
                          "required_contents": ["合同首页", "服务或承包范围页", "合同签署页"]})
        if "中标通知书" in search_text:
            paths.append({"proof_kind": "performance_award_notice", "date_basis": "award_issue_date"})
        if re.search(r"竣工|交工|验收", search_text):
            paths.append({"proof_kind": "performance_acceptance", "date_basis": "acceptance_signature_date",
                          "required_contents": ["验收单位及人员", "验收内容", "验收结论", "验收时间"]})
        for token, kind in (("订单", "performance_order"), ("用户评价", "performance_user_evaluation")):
            if token in search_text:
                paths.append({"proof_kind": kind, "qualification_use": "not_established_by_compilation_heading"})
        general_performance = bool(re.search(r"(?:企业|投标人|响应人|供应商)业绩|类似业绩|同类业绩|近年完成|(?:类似|同类)项目|业绩材料", search_text)
                                   and not re.search(r"(?:合同名称|合同编号|项目名称)[：:]|《[^》]+合同》", search_text))
        if general_performance and not paths:
            paths.append({"proof_kind": "performance_contract", "date_basis": "contract_signature_date"})
        result.update(kinds=[item["proof_kind"] for item in paths], alternatives=paths,
                      **({"performance_compilation": True} if general_performance else {}),
                      historical_package_candidates=True)
        if (re.match(r"(?:\d+(?:\.\d+)*[、.．]?)?业绩材料[:：]", search_text) or
                re.match(r"(?:[（(]\d+[）)])?业绩[（(]包含有效业绩证明文件汇总", search_text)):
            result["rule"] = "explicit_historical_performance_compilation"
    elif (_PERSON_QUALIFICATION.search(search_text) or re.search(r"项目组人员|工程师|高工|AMPP|CP[234]", search_text, re.I)) and (
            re.search(r"证书|工程师|高工|人员要求", search_text) and requirement.get("response_mode") in {"attachment", "factual_response"}):
        result["kinds"] = ["personnel_proof_package"]
        result["requested_person_identity"] = _requested_person_identity(search_text)
        result["query_terms"] = [{"term": "高工", "expanded_term": "高级工程师", "relation": "equivalent_title_alias"}] if "高工" in search_text else []
    else:
        hits = []
        for clause in re.split(r"[；;，,]", search_text):
            clause_hits = _term_hits(clause, request_text=True)
            if _PERSON_QUALIFICATION.search(clause):
                clause_hits = [hit for hit in clause_hits if hit["proof_kind"] not in _CERTIFICATE_KINDS]
            label = _caption(clause).upper()
            document_list = (any(label.startswith(hit["term"].upper()) for hit in clause_hits) or
                             bool(_TRADE_NAME.match(label)) or
                             any(hit["proof_kind"] == "financial_audit_report" for hit in clause_hits)
                             and bool(re.match(r"(?:近[一二两三四五\d]+年|(?:19|20)\d{2}年度?)", label)))
            for hit in clause_hits:
                prefix, _, suffix = clause.upper().partition(hit["term"].upper())
                # Local proof request or a standalone document list is allowed;
                # a licence mentioned in a financial/status clause is not.
                if (re.search(r"提供|提交|附上?|具有|具备|持有|出具|上传", prefix) or
                    re.search(r"(?:须|应|需|必须)?(?:提供|提交|附上?)(?:原件|扫描件|复印件)", suffix) or
                    document_list):
                    # Bare status clauses do not become document lists.
                    if re.search(r"未被吊销|未被注销|不存在|未发生", suffix) and not re.search(r"提供|提交|附", prefix):
                        continue
                    hits.append(hit)
        result["query_terms"] = hits
        result["kinds"] = list(dict.fromkeys(hit["proof_kind"] for hit in hits))
        result["required_standards"] = list(dict.fromkeys(hit["term"] for hit in hits if hit["relation"] == "related_standard_requires_validation"))
        if "enterprise_qualification" in result["kinds"]:
            names = [_TRADE_PREFIX.sub("", value) for value in _TRADE_NAME.findall(search_text)]
            result["qualification_names"] = list(dict.fromkeys(name for name in names if len(name) > 4))
        if "financial_audit_report" in result["kinds"]:
            result["audit_years"] = _explicit_years(search_text)
            result["multi_year_audit"] = bool(len(result["audit_years"]) > 1 or re.search(r"近(?:年|[一二两三四五\d]+年)|历年|各年度|最近", search_text))
        if not hits and re.search(r"承诺|说明.*关系", search_text) and requirement.get("response_mode") == "attachment":
            result["kinds"] = ["current_signed_commitment"]
        elif not hits:
            result["rule"] = "unsupported_proof_expression_not_searched"
            if supplemental:
                return {**result, **supplemental}
    operators = (_proof_type_operators(search_text, result["query_terms"]) if result["query_terms"] and
                 all("proof_kind" in hit for hit in result["query_terms"]) else result["conditions"]["boolean_tokens"])
    result["conditions"]["proof_boolean_tokens"] = operators
    has_or = any(token in {"或", "或者", "之一"} for token in operators)
    has_and = any(token in {"和", "与", "及", "且", "并", "并且", "以及", "同时"} for token in operators)
    result["alternatives_operator"] = "mixed" if has_or and has_and else "or" if has_or else "and" if has_and else "not_determined"
    if not result["alternatives"] and len(result["kinds"]) > 1:
        result["alternatives"] = [{"proof_kind": kind} for kind in result["kinds"]]
    return result


_INACTIVE_CERTIFICATE = re.compile(r"历史参考|仅供历史|已过期|已失效|已停用|(?<!未)过期(?:证照|证书|件)|"
                                   r"\b(?:expired|inactive|archived|historical_reference)\b", re.I)


def inactive_certificate(*labels):
    return any(isinstance(label, str) and _INACTIVE_CERTIFICATE.search(label) for label in labels)


def _supplemental_certificate_request(requirement, text):
    if (_PERSON_QUALIFICATION.search(text) or
            requirement.get("category") not in {"technical", "qualification", "commercial", "scoring"} or re.search(
            r"由(?:招标人|采购人|发包人|业主)(?:负责)?(?:提供|提交|出具)|不适用|无需|无须|不得提供", text)):
        return None
    if re.search(r"可(?:另行)?(?:附|提供|提交)|允许(?:附|提供|提交)|补充(?:提供|证明|资料|材料)|"
                 r"(?:其他|相关|有效)企业资质", text) and re.search(
                 r"企业(?:实力|资质|证照|资格)|(?:公司|企业|投标人|响应人|供应商)基本(?:情况|信息)|开户许可证", text):
        return {"rule": "supplemental_certificate_compilation", "query_terms": [],
                "kinds": sorted(_CERTIFICATE_KINDS), "optional_support_only": True}
    if not re.search(r"企业|投标人|响应人|供应商|体系(?:认证|证书)|(?:质量|环境|职业健康安全)管理体系|"
                     r"ISO\s*(?:9001|14001|45001)|防腐蚀施工资质|腐蚀控制.{0,10}(?:资质|证书|资格)",
                     text, re.I):
        return None
    # Recognize topics as supplemental evidence, leaving applicability open.
    # A specific domain subtype suppresses the shorter parent keyword.
    hits = []
    for clause in re.split(r"[；;，,]", text.upper()):
        domain_type = re.search(r"腐蚀控制[^；;]{0,8}(?:安全证书|设计资格)|防腐蚀施工", clause)
        for term, kind in {**_SUPPLEMENTAL_CERTIFICATES, **_STANDARD_TERMS}.items():
            if term == "腐蚀控制" and domain_type:
                continue
            if re.search((r"(?<![A-Z0-9])" if term == "HSE" else "") + re.escape(term) + r"(?![A-Z0-9])", clause):
                hits.append({"term": term, "proof_kind": kind, "relation": "supplemental_certificate_topic"})
        if re.search(r"腐蚀控制[^；;]{0,8}设计资格", clause):
            hits.append({"term": "腐蚀控制设计资格", "proof_kind": "corrosion_control_design_qualification",
                         "relation": "supplemental_certificate_topic"})
    if hits:
        return {"rule": "supplemental_certificate_compilation", "query_terms": hits,
                "kinds": list(dict.fromkeys(hit["proof_kind"] for hit in hits))}
    return None


def _reading_scope(parsed: dict | None) -> dict:
    if parsed is None:
        return {"status": "not_supplied", "unread_unit_count": None}
    units = [unit for doc in parsed.get("documents", []) if doc.get("role") != "tender"
             for unit in doc.get("units", [])]
    statuses = Counter(unit.get("coverage", {}).get("status", "unknown") for unit in units)
    unread = sum(count for status, count in statuses.items() if status not in {"read", "empty"})
    status = "unparsed" if not units or not statuses.get("read") else "partially_parsed" if unread else "parsed_scope_only"
    return {"status": status, "unread_unit_count": unread,
            "unit_status_counts": dict(statuses), "whole_company_search_completed": False}


def _person_family_candidate(group: dict, request: dict, text: str, records: list[dict]) -> bool:
    """A declared certificate family is a lead, never a level comparison."""
    if group["proof_kind"] != "personnel_proof_package" or request["rule"] == "explicit_personnel_materials_heading":
        return True
    linked = {link["record_id"] for link in group["record_links"]}
    names = []
    for note in group.get("maintained_notes", []):
        names.extend(re.findall(r"(?:证书名称|资质/职称等级|岗位/专业角色)：([^|]+)", note))
    for record in records:
        if record["record_id"] in linked:
            fields = record.get("fields", {})
            names.extend(_field(item) for item in fields.get("titles", []))
            names.extend(_field(item.get("certificate_name")) for item in fields.get("certificate_declarations", [])
                         if item.get("status") == "usable_provisional")
    text = text.replace("高工", "高级工程师")
    names = [name.replace("高工", "高级工程师") for name in names]
    if re.search(r"CP[234]", text, re.I):
        return any(re.search(r"CP[234]", name, re.I) for name in names)
    if "高级工程师" in text or "中级工程师" in text:
        return any(term in text and any(term in name for name in names) for term in ("高级工程师", "中级工程师"))
    return False


def _person_identity_exclusion(group: dict, request: dict, records: list[dict]) -> str | None:
    identity = request.get("requested_person_identity", {})
    if identity.get("status") == "unsupported_named_expression":
        return "requested_person_identity_requires_review"
    if group["proof_kind"] != "personnel_proof_package" or identity.get("status") != "explicit_single_person":
        return None
    linked = {link["record_id"] for link in group["record_links"]}
    names = {_field(record.get("fields", {}).get("name")) for record in records if record["record_id"] in linked}
    if names != set(identity["names"]):
        return "requested_person_identity_mismatch"
    return None


def _assembly_selection(request: dict, selected: list[dict], potential: list[dict]) -> tuple[set[str], dict]:
    """Choose distinct requested types; uncertain alternatives remain explicit."""
    kinds = request["kinds"]
    broad = request["rule"] in _BROAD_ASSEMBLY_RULES or request["rule"] == "supplemental_certificate_compilation"
    potential_ids = {group["group_id"] for group in potential}
    rows = []
    for kind in kinds:
        candidates = [group["group_id"] for group in selected if kind in _group_kinds(group) or
                      any(hit["proof_kind"] == kind for hit in _term_hits(group["title"])) or
                      any(hit["proof_kind"] == kind for row in group["read_text_basis"] for hit in row["hits"])]
        allowed = [group["group_id"] for group in potential if kind in _group_kinds(group)]
        multi = False
        if kind == "financial_audit_report" and request.get("multi_year_audit"):
            years = [_group_year(group, "审计年度") for group in selected if group["group_id"] in candidates]
            multi = bool(years and all(years) and len(set(years)) == len(years))
        if kind.startswith("performance_") and request.get("performance_compilation"):
            multi = bool(allowed)
        rows.append({"proof_kind": kind, "label": _PROOF_LABELS.get(kind, kind),
                     "candidate_group_ids": candidates, "assemblable_group_ids": allowed,
                     "selection_status": "missing" if not candidates else "ambiguous" if len(candidates) > 1 and not (broad or multi)
                     else "candidate_assembly_pending_checks" if allowed else "candidate_requires_review"})
    ambiguous = [row["proof_kind"] for row in rows if row["selection_status"] == "ambiguous"]
    missing = [row["proof_kind"] for row in rows if row["selection_status"] == "missing"]
    unavailable = [row["proof_kind"] for row in rows if row["selection_status"] == "candidate_requires_review"]
    operator = request.get("alternatives_operator", "not_determined")
    if broad:
        chosen, missing, ambiguous, unavailable = potential_ids, [], [], []
    elif operator == "or":
        all_candidates = {gid for row in rows for gid in row["candidate_group_ids"]}
        performance_alternatives = request.get("performance_compilation") and all(kind.startswith("performance_") for kind in kinds)
        chosen = potential_ids & all_candidates if len(all_candidates) == 1 or performance_alternatives else set()
        if all_candidates:
            missing = []
        if len(all_candidates) > 1 and not performance_alternatives:
            ambiguous = [row["proof_kind"] for row in rows if row["candidate_group_ids"]]
    elif len(kinds) > 1 and operator in {"mixed", "not_determined"}:
        if request.get("performance_compilation") and all(kind.startswith("performance_") for kind in kinds):
            chosen = {gid for row in rows if row["selection_status"] == "candidate_assembly_pending_checks"
                      for gid in row["assemblable_group_ids"]}
        else:
            chosen = set()
            ambiguous = list(dict.fromkeys([*ambiguous, *[row["proof_kind"] for row in rows if row["candidate_group_ids"]]]))
    else:
        chosen = {gid for row in rows if row["selection_status"] == "candidate_assembly_pending_checks"
                  for gid in row["assemblable_group_ids"]}
    for row in rows:
        row["potential_assemblable_group_ids"] = row["assemblable_group_ids"]
        row["assemblable_group_ids"] = [gid for gid in row["assemblable_group_ids"] if gid in chosen]
    unavailable_details = [{"proof_kind": row["proof_kind"], "label": row["label"],
        "candidate_group_ids": row["candidate_group_ids"],
        "reasons": list(dict.fromkeys(reason for group in selected if group["group_id"] in row["candidate_group_ids"]
            for reason in group["pending_checks"][:1]))}
        for row in rows if row["proof_kind"] in unavailable]
    return chosen, {"operator": operator, "broad_compilation": broad, "required_kind_groups": rows,
                    "approved_group_ids": [group["group_id"] for group in potential if group["group_id"] in chosen], "missing_required_kinds": missing,
                    "selection_status": "partial" if chosen and (missing or ambiguous or unavailable) else "candidate_assembly_pending_checks" if chosen
                    else "ambiguous" if ambiguous else "pending_review" if selected else "no_candidate",
                    "missing_required_labels": [_PROOF_LABELS.get(kind, kind) for kind in missing],
                    "unavailable_required_kinds": unavailable,
                    "unavailable_required_labels": [_PROOF_LABELS.get(kind, kind) for kind in unavailable],
                    "unavailable_required_details": unavailable_details,
                    "ambiguous_candidate_kinds": ambiguous,
                    "ambiguous_required_labels": [_PROOF_LABELS.get(kind, kind) for kind in ambiguous]}


def _group_kinds(group):
    return {group["proof_kind"], *group.get("secondary_kinds", [])}


def _group_year(group, label):
    notes = " | ".join(group.get("maintained_notes", []))
    explicit = re.findall(label + r"[：:]\s*((?:19|20)\d{2})(?!\d)", notes)
    years = sorted({int(year) for year in explicit}) if explicit else _explicit_years(group["title"])
    return years[0] if len(years) == 1 else 0


def _registered_performance(group, request):
    return group.get("registered_category") == "performance_contract" and request.get("performance_compilation", False)


def _group_constraints(group, request):
    title = _normal(group["title"])
    notes = _normal(" ".join(group.get("maintained_notes", [])))
    if group["proof_kind"] == "enterprise_qualification" and request.get("qualification_names"):
        if not any(name in title or name in notes for name in request["qualification_names"]):
            return "registered_qualification_specialty_differs"
    if group["proof_kind"] == "credit_query_screenshot" and request.get("credit_sites"):
        named_sites = _CREDIT_SITES.findall(title + " " + notes)
        if named_sites and not any(site in title or site in notes for site in request["credit_sites"]):
            return "registered_credit_query_site_differs"
    if group["proof_kind"] == "financial_audit_report" and request.get("audit_years"):
        year = _group_year(group, "审计年度")
        since = _SINCE_YEAR.search(request["original_text"])
        if year and (year < int(since[1]) if since else year not in request["audit_years"]):
            return "registered_audit_year_outside_requested_scope"
    if _registered_performance(group, request):
        minimum = _SINCE_YEAR.search(request["original_text"])
        year = _group_year(group, "签订年份")
        if minimum and year and year < int(minimum[1]):
            return "registered_performance_year_before_requested_scope"
    return None


def material_relevance_context(requirements, project):
    """Bound specialty hints to frozen tender scope and declared extraction keywords."""
    snippets = [project.get("name", "")]
    for requirement in requirements:
        text = requirement["text"]
        if (requirement.get("category") == "technical" and
                re.search(r"(?:施工|服务|工作|设备|招标|采购|供货)(?:范围|内容)|工程概况|工程量", text)):
            snippets.append(text[:300])
        snippets.extend(requirement.get("reference_keywords", []))
    return " ".join(dict.fromkeys(snippets))[:1500]


def _rank_assemblies(groups, request, requirement, relevance_context):
    performance = [group for group in groups if _registered_performance(group, request)]
    if performance:
        terms = _performance_terms(request["original_text"], requirement.get("reference_keywords", []), relevance_context)
        performance.sort(key=lambda group: _performance_rank(group, terms))
    audits = sorted((group for group in groups if group["proof_kind"] == "financial_audit_report"),
                    key=lambda group: (-_group_year(group, "审计年度"), group["group_id"]))
    return [*audits, *performance, *(group for group in groups if group["proof_kind"] != "financial_audit_report"
                                    and not _registered_performance(group, request))]


def _performance_terms(text, keywords, context):
    query = _normal(" ".join([_performance_text(text), *keywords, context]))
    return set(re.findall(r"(?=([\u4e00-\u9fff]{3}))", query))


def _performance_rank(group, terms):
    kinds = _group_kinds(group)
    verified_acceptance = any(hit["proof_kind"] == "performance_acceptance" for row in group["read_text_basis"]
                              if not row.get("candidate_only") for hit in row["hits"])
    acceptance = "performance_acceptance" in kinds or verified_acceptance
    complete = "performance_contract" in kinds and acceptance and group["source_bound"] and group["bundle_complete"]
    text = _normal(" ".join([group["title"], *group.get("maintained_notes", [])]))
    return (-sum(term in text for term in terms), not (complete and verified_acceptance), not complete, group["group_id"])


def _cap_performance_assembly(assembly, queries, requirements, groups, relevance_context):
    group_map = {group["group_id"]: group for group in groups}
    performance = {row["group_id"] for row in assembly if row["basis"]["proof_kind"].startswith("performance_")
                   or row["basis"]["proof_kind"] == "historical_performance_package"}
    if len(performance) <= _PREFILL_PERFORMANCE_LIMIT:
        return assembly
    terms = {req["requirement_id"]: _performance_terms(req["text"], req.get("reference_keywords", []),
             relevance_context) for req in requirements if _PERFORMANCE_TOPIC.search(_performance_text(req["text"]))}
    ranking = {}
    for row in assembly:
        gid, rid = row["group_id"], row["requirement_id"]
        if gid in performance:
            rank = _performance_rank(group_map[gid], terms.get(rid, set()))
            ranking[gid] = min(ranking.get(gid, rank), rank)
    excluded = performance - set(sorted(performance, key=ranking.__getitem__)[:_PREFILL_PERFORMANCE_LIMIT])
    for query in queries:
        before = query["assemblable_group_ids"]
        if not excluded.intersection(before):
            continue
        kept = [gid for gid in before if gid not in excluded]
        query["assemblable_group_ids"] = kept
        query["performance_cap_excluded_group_ids"] = [gid for gid in before if gid in excluded]
        selection = query["assembly_selection"]
        selection["approved_group_ids"] = kept
        for row in selection["required_kind_groups"]:
            row["assemblable_group_ids"] = [gid for gid in row["assemblable_group_ids"] if gid not in excluded]
            if (row["selection_status"] == "candidate_assembly_pending_checks" and
                    row["potential_assemblable_group_ids"] and not row["assemblable_group_ids"]):
                row["selection_status"] = "excluded_by_bid_performance_cap"
        if not kept:
            selection["selection_status"] = "pending_review"
            query.update(status="applicability_review", decision="related_candidate_needs_review")
    return [row for row in assembly if row["group_id"] not in excluded]


def material_candidate_report(requirements: list[dict], records: list[dict], *,
                              attachments: list[dict] | None = None, sources: list[dict] | None = None,
                              parsed: dict | None = None, evidence_selections: list[dict] | None = None,
                              proof_derivations: list[dict] | None = None,
                              precomputed_groups: list[dict] | None = None, relevance_context: str = "",
                              cap_performance: bool = True) -> dict:
    """The search scope is the frozen prepared records, never the entire company."""
    queries = []
    for requirement in requirements:
        text = requirement["text"]
        kinds = []
        if re.search(r"人员|项目负责人|项目经理|职称|检测员|工程师|高工", text):
            kinds.append("personnel_declaration")
        if _PERFORMANCE_TOPIC.search(_performance_text(text)):
            kinds.append("historical_performance")
        for kind in kinds:
            selected = [record for record in records if record["kind"] == kind]
            usable = [record["record_id"] for record in selected if record["status"] == "usable_provisional"]
            queries.append({"requirement_id": requirement["requirement_id"], "kind": kind,
                            "status": "declarations_require_applicability_review" if usable else "no_usable_prepared_declarations",
                            "candidate_record_ids": usable,
                            "excluded_records": [{"record_id": record["record_id"], "status": record["status"]}
                                                 for record in selected if record["status"] != "usable_provisional"],
                            "qualification_result": "not_determined", "project_assignment": "not_made"})
    report = {"scope": "frozen_prepared_declarations_only", "counts": dict(Counter(record["kind"] for record in records)),
              "queries": queries, "unparsed_catalog_is_not_evidence_of_company_absence": True}
    # Preserve the small original API for consumers that only supplied records.
    if all(value is None for value in (attachments, sources, parsed, evidence_selections, proof_derivations, precomputed_groups)):
        return report
    groups = precomputed_groups
    if groups is None:
        groups = _proof_groups(attachments or [], records, sources, evidence_selections, proof_derivations)
        selected_hashes = {}
        if parsed and parsed.get('schema_version') == 'material.content.parsed.v1':
            from .evidence import EvidenceSelection
            from .storage import digest
            selected_hashes = {s['selection_id']: digest(EvidenceSelection.model_validate(s).model_dump(mode='json'))
                               for s in evidence_selections or []}
        for group in groups:
            _scope_group_read_text(group, parsed, selected_hashes.get((group.get('origin') or {}).get('selection_id')))
    reading = _reading_scope(parsed)
    proof_queries = []
    assembly = []
    for requirement in requirements:
        request = _proof_request(requirement)
        selected, evaluations = [], []
        for group in groups:
            type_hit = (bool(_group_kinds(group).intersection(request["kinds"])) or
                        (request.get("historical_package_candidates") and group["proof_kind"] == "historical_performance_package"))
            body_hits = [{**row, "hits": [hit for hit in row["hits"] if hit["proof_kind"] in request["kinds"]]}
                         for row in group["read_text_basis"] if any(hit["proof_kind"] in request["kinds"] for hit in row["hits"])]
            caption_hits = [hit for hit in _term_hits(group["title"]) if hit["proof_kind"] in request["kinds"]]
            related = bool(type_hit or body_hits or caption_hits)
            family_ok = _person_family_candidate(group, request, requirement["text"], records)
            excluded = group["role_exclusions"][:] if related else []
            if related and not family_ok:
                excluded.append("declared_person_certificate_family_differs")
            identity_exclusion = _person_identity_exclusion(group, request, records)
            if related and identity_exclusion:
                excluded.append(identity_exclusion)
            if related and (constraint := _group_constraints(group, request)):
                excluded.append(constraint)
            blockers = excluded[:]
            if related and not type_hit:
                blockers.append("related_text_does_not_establish_requested_proof_type")
            if related and group["proof_kind"] == "unclassified_proof":
                blockers.append("unclassified_proof_role_requires_review")
            if related and not group["source_bound"]:
                blockers.append("frozen_source_scope_not_bound")
            if related and not group["bundle_complete"]:
                blockers.append("incomplete_proof_package")
            if related and ((group["proof_kind"].startswith("performance_") and not _registered_performance(group, request)) or (
                    group["proof_kind"] == "historical_performance_package" and
                    request["rule"] != "explicit_historical_performance_compilation")):
                blockers.append("performance_applicability_not_established")
            if related and not group["can_assemble"] and not blockers:
                blockers.append("proof_group_integrity_or_provenance_incomplete")
            if related and not excluded:
                selected.append(group)
            evaluations.append({"group_id": group["group_id"], "relation": "excluded" if excluded else "candidate" if related else "unrelated",
                                "channels": [*(["maintained_type"] if type_hit else []),
                                             *(["controlled_caption_term"] if caption_hits else []),
                                             *(["selected_read_text"] if body_hits else [])],
                                "caption_terms": caption_hits, "read_text_hits": body_hits,
                                "negative_reasons": excluded, "assembly_blockers": blockers,
                                "matches_requested_type": type_hit,
                                "qualification_result": "not_determined", "project_assignment": "not_made"})
        type_matched_ids = {item["group_id"] for item in evaluations if item["matches_requested_type"]}
        potential_assembly = [group for group in selected if group["can_assemble"] and group["group_id"] in type_matched_ids and
                        (request["rule"] != "supplemental_certificate_compilation" or
                         group.get("registered_category") == "qualification_certificate") and
                        (not group["proof_kind"].startswith("performance_") or _registered_performance(group, request)) and
                        (group["proof_kind"] != "historical_performance_package" or
                         request["rule"] == "explicit_historical_performance_compilation")]
        potential_assembly = _rank_assemblies(potential_assembly, request, requirement, relevance_context)
        approved_ids, selection = _assembly_selection(request, selected, potential_assembly)
        can_assemble = [group for group in potential_assembly if group["group_id"] in approved_ids]
        supported = bool(request["kinds"] or request.get("historical_package_candidates"))
        status = ("not_searched" if attachments is None or not supported else
                  "assemblable" if can_assemble else "applicability_review" if selected else "no_candidate")
        pending = list(_PERSON_CHECKS if "personnel_proof_package" in request["kinds"] else
                   _HISTORY_CHECKS if request.get("historical_package_candidates") else _COMMON_CHECKS)
        if request.get("required_standards"):
            pending.append("相关体系类型仅作候选；逐页核对所请求标准及版本：" + "、".join(request["required_standards"]) + "。")
        if "financial_audit_report" in request["kinds"]:
            pending.append("核对财务报告年度范围及审计意见、报表和附注是否齐全。")
        if any(_registered_performance(item, request) for item in can_assemble):
            pending.append("已按专业相关性和可定位验收材料筛选业绩候选，请核对合同金额、验收页和评分扣重规则。")
        pending.append("核对本条与/或、否定、有效期、等级和范围条件；不能由候选命中推定满足。")
        scope_incomplete = bool(reading["unread_unit_count"] or any(
            group["read_scope_status"] in {"unread_or_incomplete", "not_supplied", "unbound"} for group in groups))
        decision = ("negative_instruction" if request["rule"] == "negative_proof_instruction_not_searched" else
                    "unsupported_expression_semantic_recall_needed" if not supported else
                    "not_searched" if attachments is None else
                    "candidate_assembly_pending_checks" if can_assemble else
                    "related_candidate_needs_review" if selected else
                    "scope_incomplete" if scope_incomplete else "no_candidate_in_frozen_scope")
        row = {"requirement_id": requirement["requirement_id"], "status": status, "request": request,
               "candidate_group_ids": [group["group_id"] for group in selected],
               "assemblable_group_ids": [group["group_id"] for group in can_assemble],
               "search_status": "searched_frozen_prepared_attachments" if attachments is not None and supported else "not_searched",
               "catalog_status": reading["status"], "unread_scope_present": scope_incomplete,
               "pending_checks": pending[:], "qualification_result": "not_determined", "project_assignment": "not_made",
               "absence_conclusion": "not_established"}
        row.update(decision=decision, assembly_selection=selection,
                   missing_required_kinds=selection["missing_required_kinds"],
                   missing_required_labels=selection["missing_required_labels"],
                   unavailable_required_kinds=selection["unavailable_required_kinds"],
                   unavailable_required_labels=selection["unavailable_required_labels"],
                   unavailable_required_details=selection["unavailable_required_details"],
                   ambiguous_candidate_kinds=selection["ambiguous_candidate_kinds"],
                   ambiguous_required_labels=selection["ambiguous_required_labels"],
                   required_kind_groups=selection["required_kind_groups"],
                   decision_basis={"matching_version": MATERIAL_MATCHING_VERSION,
                   "request_rule": request["rule"], "frozen_attachment_inventory_supplied": attachments is not None,
                   "supported_controlled_terms": supported, "conditions_validation": "pending_original_evidence"},
                   candidate_evaluations=evaluations,
                   negative_reasons=list(dict.fromkeys([reason for item in evaluations for reason in item["negative_reasons"]] +
                       (["negative_proof_instruction"] if request["rule"] == "negative_proof_instruction_not_searched" else []) +
                       (["unsupported_controlled_expression"] if not supported and request["rule"] != "negative_proof_instruction_not_searched" else []) +
                       (["explicitly_negated_clauses_not_searched"] if request["negative_clauses"] else []))),
                   excluded_group_ids=[item["group_id"] for item in evaluations if item["relation"] == "excluded"],
                   read_scope_status="incomplete" if scope_incomplete else "no_unread_selected_units_reported",
                   semantic_recall_status="not_applicable_negative_instruction" if request["rule"] == "negative_proof_instruction_not_searched"
                   else "needed_not_performed_in_deterministic_report" if not supported or not selected else "not_performed")
        if "corrosion_control_qualification" in request["kinds"]:
            row["distinct_related_group_ids"] = [group["group_id"] for group in groups if group["proof_kind"] in
                {"corrosion_control_design_qualification", "anti_corrosion_construction_qualification"}]
        proof_queries.append(row)
        for group in can_assemble:
            assembly.append({"requirement_id": requirement["requirement_id"], "group_id": group["group_id"],
                             "attachment_ids": group["attachment_ids"], "source_refs": group["source_refs"],
                             "basis": {"rule": request["rule"], "maintained_title": group["title"],
                                       "matching_version": MATERIAL_MATCHING_VERSION,
                                       "proof_kind": group["proof_kind"], "origin": group["origin"],
                                       "record_links": group["record_links"], "proof_derivations": group["derivation_proofs"],
                                       **({"request_score_rows": request["scoring_proof_rows"][group["proof_kind"]]}
                                          if group["proof_kind"] in request.get("scoring_proof_rows", {}) else {})},
                             "pending_checks": list(dict.fromkeys([*group["pending_checks"], *pending])),
                             "qualification_result": "not_determined", "project_assignment": "not_made",
                             "presentation": "historical_proof_candidate_pending_review",
                             "assembly_scope": "historical_supplement" if request["rule"] in {
                                 "explicit_qualification_materials_heading", "explicit_personnel_materials_heading",
                                 "explicit_historical_performance_compilation"}
                             else "requested_proof_candidate"})
    if cap_performance:
        assembly = _cap_performance_assembly(assembly, proof_queries, requirements, groups, relevance_context)
    report.update(schema_version="material.candidates.v3", matching_version=MATERIAL_MATCHING_VERSION,
                  report_scope="deterministic_baseline_only",
                  scope="frozen_prepared_declarations_and_proof_packages_only",
                  reading_scope=reading, record_candidates=[_record_view(record) for record in records],
                  proof_groups=groups, proof_queries=proof_queries, assembly_candidates=assembly,
                  proof_counts={"pages": len(attachments or []), "groups": len(groups),
                                "assemblable_groups": sum(group["can_assemble"] for group in groups)})
    return report
