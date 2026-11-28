"""N3 semantic candidate recall; no qualification or assembly authority.

Admission, calls and issue annotations use the normal node checkpoints. The
full deterministic candidate set is retained even when the model returns three
suggestions. A frozen explicit scope may defer queries, never claim them read.
"""
from __future__ import annotations

import copy
import re

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .chain_purpose import DEFAULT_AUTOMATIC_CHAIN
from .material_reviewed_pages import ReviewedProofPage, reviewed_page_note, social_insurance_action
from .provider import ChatConfig, ChatProposalProvider, ProviderFailure
from .semantic_materials import (SEMANTIC_VERSION, check_declared_credential_conditions,
                                 recall_route, semantic_probe)
from .storage import digest


RECALL_VERSION = "n3-material-recall.v1"


class RecallOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = False
    read_selected_originals: bool = False
    original_ocr: dict | None = None
    max_queries: int = Field(default=12, ge=1, le=32)
    query_concurrency: int = Field(default=1, ge=1, le=8)
    defer_excess_queries: bool = False
    requirement_ids: list[str] | None = None
    provider: dict = Field(default_factory=dict)
    additional_evidence: list[dict] = Field(default_factory=list)
    recorded_source: dict | None = None
    reviewed_page_candidates: list[ReviewedProofPage] = Field(default_factory=list, max_length=100)


def admission_route(requirement: dict, query: dict) -> str:
    """Scope by response purpose before spending on catalog relevance."""
    mode = requirement.get("response_mode")
    if mode != "attachment" and not (mode == "factual_response" and requirement.get("category") == "qualification"):
        return "outside_material_recall_scope"
    route = recall_route(requirement, query)
    if route != "semantic_recall_needed":
        return route
    if "current_signed_commitment" in query["request"]["kinds"]:
        return "requires_current_signed_document"
    if (query["request"]["rule"] == "performance_proof_paths_require_separate_review"
            and query["candidate_group_ids"]):
        return "existing_performance_candidates_require_original_checks"
    return route


def plan_recall_scope(requirements: list, report: dict, settings: dict, handled_routes=None) -> dict:
    try:
        options = RecallOptions.model_validate(settings)
    except ValidationError:
        raise ProviderFailure("SEMANTIC_PLANNING_CONFIG_INVALID") from None
    if options.original_ocr is not None and not options.read_selected_originals:
        raise ProviderFailure("MATERIAL_OCR_SELECTED_ORIGINALS_REQUIRED")
    if options.original_ocr is not None and options.original_ocr.get("engine") != "deepseek_ocr":
        raise ProviderFailure("MATERIAL_OCR_DEEPSEEK_REQUIRED_NO_LOCAL_FALLBACK")
    if options.reviewed_page_candidates and options.original_ocr is None:
        raise ProviderFailure("MATERIAL_REVIEWED_PAGE_OCR_INDEX_REQUIRED")
    reqs = {r["requirement_id"]: r for r in requirements}
    if len(reqs) != len(requirements):
        raise ProviderFailure("SEMANTIC_REQUIREMENT_ID_DUPLICATE")
    queries = {q["requirement_id"]: q for q in report["proof_queries"]}
    if set(queries) != set(reqs):
        raise ProviderFailure("SEMANTIC_REQUIREMENT_SCOPE_MISMATCH")
    routes = {rid: admission_route(req, queries[rid]) for rid, req in reqs.items()}
    handled_routes = handled_routes or {}
    if not set(handled_routes) <= set(reqs):
        raise ProviderFailure("SEMANTIC_HANDLED_SCOPE_INVALID")
    for rid, proof in handled_routes.items():
        if routes[rid] == "semantic_recall_needed":
            routes[rid] = proof["route"]
    selected = options.requirement_ids
    if selected is not None and (len(selected) != len(set(selected)) or any(
            rid not in reqs or routes[rid] == "outside_material_recall_scope" for rid in selected)):
        raise ProviderFailure("SEMANTIC_SELECTED_SCOPE_INVALID")
    empty_catalog = options.defer_excess_queries and not report.get("proof_groups")
    selected_so_far = 0
    rows = []
    for rid, route in routes.items():
        status = route
        if route == "semantic_recall_needed":
            if not options.enabled:
                status = "disabled_not_searched"
            elif empty_catalog:
                status = "no_candidate_in_frozen_catalog"
            elif selected is not None and rid not in selected:
                status = "deferred_not_searched"
            elif options.defer_excess_queries and selected_so_far >= options.max_queries:
                status = "deferred_not_searched"
            else:
                status = "selected"
                selected_so_far += 1
        row = {"requirement_id": rid, "admission_route": route, "status": status}
        if rid in handled_routes:
            row["source_handling"] = copy.deepcopy(handled_routes[rid])
        rows.append(row)
    count = sum(r["status"] == "selected" for r in rows)
    if count > options.max_queries:
        raise ProviderFailure("SEMANTIC_PLANNED_QUERY_LIMIT_EXCEEDED")
    return {"version": RECALL_VERSION, "enabled": options.enabled, "queries": rows,
            "counts": {"total": len(rows), "eligible": sum(r["admission_route"] == "semantic_recall_needed" for r in rows),
                       "selected": count, "deferred": sum(r["status"] == "deferred_not_searched" for r in rows),
                       "outside_scope": sum(r["status"] == "outside_material_recall_scope" for r in rows)},
            "scope_policy": "attachments_and_qualification_factual_responses",
            "explicit_requirement_scope": selected, "query_limit": options.max_queries}


def integrate_material_recall(ctx, requirements: list, manifest: dict, parsed: dict,
                              report: dict, settings: dict, handled_routes=None) -> dict:
    try:
        options = RecallOptions.model_validate(settings)
    except ValidationError:
        raise ProviderFailure("SEMANTIC_PLANNING_CONFIG_INVALID") from None
    admission = ctx.run_unit("material-recall-admission", {
        "version": RECALL_VERSION, "requirements": requirements,
        "matching_report_sha256": digest(report), "settings": settings, "handled_routes": handled_routes},
        lambda: plan_recall_scope(requirements, report, settings, handled_routes))
    selected = {r["requirement_id"] for r in admission["queries"] if r["status"] == "selected"}
    results = {}
    if selected:
        if not options.provider:
            raise ProviderFailure("SEMANTIC_PROVIDER_REQUIRED")
        chat_config = ChatConfig(**options.provider)
        if options.recorded_source is not None:
            from .semantic_replay import AuthenticatedSemanticProvider
            provider = AuthenticatedSemanticProvider(ctx, chat_config, options.recorded_source)
        else:
            provider = ChatProposalProvider(chat_config)
        value = {"manifest": manifest, "parsed": parsed,
                 "requirements": [r for r in requirements if r["requirement_id"] in selected]}
        result = semantic_probe(
            ctx, value, provider, matching_report=report, query_limit=options.max_queries,
            concurrency=options.query_concurrency,
            degrade_validation_errors=(ctx.execution_config.get("run_purpose") == DEFAULT_AUTOMATIC_CHAIN),
        )
        results = {r["requirement_id"]: r for r in result["queries"]}
    queries = {q["requirement_id"]: q for q in report["proof_queries"]}
    rows = []
    for admitted in admission["queries"]:
        rid = admitted["requirement_id"]
        query = queries[rid]
        actual = results.get(rid)
        row = {**admitted, "qualification_result": "not_determined", "project_assignment": "not_made",
               "automatic_assembly_allowed": False, "absence_conclusion": "not_established",
               "deterministic_group_ids": list(query["candidate_group_ids"]), "candidates": [],
               "condition_findings": []}
        if actual:
            row.update(actual)
            accepted = [c for c in actual["candidates"] if c["decision"] != "blocked_candidate"]
            row["status"] = ("deferred_input_limit" if actual["route"] == "semantic_recall_deferred_input_limit" else
                             "candidates_pending_original_checks" if accepted else
                             "all_candidates_blocked" if actual["candidates"] else "no_candidate_in_frozen_catalog")
        elif admitted["admission_route"] not in {"outside_material_recall_scope", "skip_explicit_instruction_guard"}:
            row["condition_findings"] = check_declared_credential_conditions(query, query["candidate_group_ids"], report)
        query["semantic_recall_status"] = row["status"]
        query["semantic_recall"] = copy.deepcopy(row)
        rows.append(row)
    input_deferred = sum(row["status"] == "deferred_input_limit" for row in rows)
    counts = {**admission["counts"], "deferred": admission["counts"]["deferred"] + input_deferred,
              "completed": len(results) - input_deferred,
              "candidate_queries": sum(r["status"] == "candidates_pending_original_checks" for r in rows),
              "blocked_candidates": sum(c["decision"] == "blocked_candidate" for r in rows for c in r["candidates"])}
    new_queries = sum(bool(row.get("model_called")) for row in rows)
    replayed_queries = sum(bool(row.get("historical_response_reused")) for row in rows)
    response_mode = "live_provider"
    if options.recorded_source is not None or replayed_queries:
        response_mode = "live_provider_with_authenticated_responses" if new_queries else "authenticated_recorded_responses"
    report["report_scope"] = "deterministic_matching_with_semantic_candidate_recall"
    report["semantic_recall"] = {"version": RECALL_VERSION, "semantic_version": SEMANTIC_VERSION,
        "enabled": options.enabled, "status": "completed_with_deferred_queries" if counts["deferred"] else "completed" if options.enabled else "disabled",
        "counts": counts, "queries": rows, "source_scope": "catalog_labels_and_bound_declarations_only",
        "original_content_verification": "not_established_by_semantic_recall", "assembly_candidates_added": 0,
        "response_mode": response_mode,
        "new_model_query_count": new_queries, "reused_response_count": replayed_queries,
        "qualification_result": "not_determined"}
    return report


def _dictionary_stage(query: dict, row: dict) -> str:
    search_status = row.get("catalog_stage_dictionary_search_status", query.get("search_status"))
    candidate_ids = row.get("catalog_stage_dictionary_candidate_group_ids", query.get("candidate_group_ids"))
    if search_status == "not_searched":
        return "词典阶段：表达未支持，未检索"
    if candidate_ids:
        return "词典阶段：有候选，条件待核"
    if search_status == "searched_frozen_prepared_attachments":
        return "词典阶段：冻结范围内未命中"
    return "词典阶段：检索状态见匹配记录"


def _catalog_stage(row: dict, groups: dict) -> str:
    usable = [c for c in row["candidates"] if c["decision"] != "blocked_candidate"]
    if usable:
        titles = list(dict.fromkeys(groups[c["group_id"]]["title"] for c in usable))
        result = "语义目录补查：语义补找的待核候选：" + "；".join(titles)
    else:
        result = "语义目录补查：" + {
            "candidates_pending_original_checks": "历史响应曾给出候选，读取后检查另列",
            "no_candidate_in_frozen_catalog": "已补查冻结目录，未找到可用候选",
            "all_candidates_blocked": "候选未通过来源、类别或人员检查",
            "deferred_not_searched": "不在本次冻结范围，尚未完成补找",
            "deferred_input_limit": "要求与目录标识超出单次输入上限，尚未发起补找",
            "disabled_not_searched": "本次未启用，未补查",
            "deterministic_candidate_available": "词典已有候选，未另补查",
            "requires_current_signed_document": "需本次签署文件，未补查历史材料",
            "existing_performance_candidates_require_original_checks": "已有业绩候选，转原件核对",
            "outside_material_recall_scope": "不属材料补查范围，沿用原办理要求",
            "skip_explicit_instruction_guard": "按原文明示处理，未补查",
        }.get(row.get("catalog_stage_status", row["status"]), "未执行目录补查，原因见匹配记录")
    if row.get("historical_response_reused"):
        result += "（复用历史响应）"
    return result


def _candidate_group_ids(query: dict, row: dict) -> set:
    candidate_ids = set(query.get("candidate_group_ids", []))
    candidate_ids.update(row.get("deterministic_group_ids", []))
    candidate_ids.update(row.get("catalog_stage_dictionary_candidate_group_ids", []))
    candidate_ids.update(candidate["group_id"] for candidate in row.get("candidates", []))
    return candidate_ids


def _numeric_review_scope(content_index: dict, query: dict, row: dict) -> dict:
    """Bind OCR warnings to this requirement's candidate groups, never the whole library."""
    candidate_ids = _candidate_group_ids(query, row)
    units, linked_groups = {}, set()
    for group in content_index.get("groups", []):
        if group["group_id"] not in candidate_ids:
            continue
        for unit in group.get("units", []):
            numeric = unit.get("numeric_validation")
            if not isinstance(numeric, dict):
                continue
            linked_groups.add(group["group_id"])
            # A selected image can belong to multiple material groups. Count its
            # authenticated unit once while retaining every candidate binding.
            identity = (unit["source_id"], unit["unit_id"], unit.get("ocr_image_sha256"))
            units[identity] = {key: copy.deepcopy(unit.get(key)) for key in
                ("source_id", "unit_id", "target", "ocr_image_sha256", "ocr_unit_id", "ocr_output_sha256")}
            units[identity].update(status=numeric.get("status", "pending_source_check"),
                numeric_validation_sha256=digest(numeric),
                finding_codes=[finding["code"] for finding in numeric.get("findings", [])])
    codes = {}
    for unit in units.values():
        for code in unit["finding_codes"]:
            codes[code] = codes.get(code, 0) + 1
    return {"group_ids": sorted(linked_groups), "units": list(units.values()),
            "selected_unit_count": len(units),
            "pending_unit_count": sum(unit["status"] not in {"no_numeric_tokens", "no_numeric_content"}
                                      for unit in units.values()),
            "finding_count": sum(codes.values()), "finding_codes": codes,
            "scope": "requirement_candidate_groups_only", "automatic_numeric_adoption": False}


def _ocr_failure_review_scope(content_index: dict, query: dict, row: dict) -> dict:
    """Consume authenticated index dispositions, never classify source facts from OCR."""
    from .material_content_index import _require
    from .material_source_review import validate_material_source_review

    candidate_ids = _candidate_group_ids(query, row)
    units, linked_groups = {}, set()
    for group in content_index.get("groups", []):
        if group["group_id"] not in candidate_ids:
            continue
        for unit in group.get("units", []):
            disposition = unit.get("ocr_failure_disposition")
            if disposition is None and unit.get("transcription_status") != "ocr_failed_pending_review":
                continue
            _require(isinstance(disposition, dict)
                     and unit.get("transcription_status") == "ocr_failed_pending_review"
                     and unit.get("status") == "needs_ocr"
                     and disposition.get("status") == "reading_failed_pending_review"
                     and disposition.get("machine_text_adopted") is False
                     and disposition.get("material_presence") == "present_but_unread_or_conflicting"
                     and disposition.get("qualification_result") == "not_determined"
                     and isinstance(disposition.get("schema_version"), str)
                     and bool(disposition["schema_version"]), "MATERIAL_OCR_FAILURE_DISPLAY_INVALID")
            for key, pattern in (("origin_run_id", r"[0-9a-f]{32}"),
                                 ("origin_unit_id", r"[A-Za-z0-9_.:-]{1,160}"),
                                 ("identity_sha256", r"[0-9a-f]{64}"),
                                 ("error_code", r"[A-Z][A-Z0-9_]{1,120}")):
                _require(isinstance(disposition.get(key), str) and re.fullmatch(pattern, disposition[key]),
                         "MATERIAL_OCR_FAILURE_DISPLAY_INVALID")
            review = disposition.get("source_review")
            if review is not None:
                _require(disposition.get("source_review_authenticated") is True,
                         "MATERIAL_OCR_FAILURE_REVIEW_NOT_AUTHENTICATED")
                review = validate_material_source_review(review)
                original_identity = disposition.get("identity")
                _require(isinstance(original_identity, dict)
                         and digest(original_identity) == disposition["identity_sha256"]
                         and all(review["identity"][key] == original_identity.get(key)
                                 for key in ("source_id", "source_sha256", "selection_sha256", "image_sha256"))
                         and review["identity"]["source_id"] == unit.get("source_id")
                         and review["identity"]["source_sha256"] == unit.get("source_sha256")
                         and review["identity"]["image_sha256"] == unit.get("ocr_image_sha256")
                         and review["ocr"]["run_id"] == disposition["origin_run_id"]
                         and review["ocr"]["unit_id"] == disposition["origin_unit_id"],
                         "MATERIAL_OCR_FAILURE_REVIEW_SOURCE_CHANGED")
            identity = (unit["source_id"], unit["unit_id"], unit.get("ocr_image_sha256"))
            item = {key: copy.deepcopy(unit.get(key)) for key in
                    ("source_id", "source_sha256", "unit_id", "target", "format", "ocr_image_sha256", "ocr_unit_id")}
            item.update(disposition=copy.deepcopy(disposition), disposition_sha256=digest(disposition),
                        source_review=review)
            if identity in units:
                _require(units[identity]["disposition_sha256"] == item["disposition_sha256"],
                         "MATERIAL_OCR_FAILURE_DISPLAY_AMBIGUOUS")
                units[identity]["group_ids"].append(group["group_id"])
            else:
                item["group_ids"] = [group["group_id"]]
                units[identity] = item
            linked_groups.add(group["group_id"])
    return {"group_ids": sorted(linked_groups), "units": list(units.values()), "failed_unit_count": len(units),
            "scope": "requirement_candidate_groups_only", "machine_text_adopted": False,
            "qualification_result": "not_determined"}


def _ocr_failure_notes(scope: dict, groups: dict) -> list[str]:
    from .material_source_review import material_source_review_note

    notes = []
    if scope["failed_unit_count"]:
        notes.append(f"本条候选证明有{scope['failed_unit_count']}页/图读取失败待核；原材料已关联，"
                     "失败转录未采用，不能据此认定原文留空、公司缺资料或资格满足。")
    labels = {"MATERIAL_OCR_OUTPUT_INCOMPLETE": "接口输出被截断，未取得完整转录",
              "MATERIAL_OCR_REPETITIVE_OUTPUT": "接口输出重复，未通过转录校验",
              "MATERIAL_OCR_NUMERIC_REFERENCE_MISMATCH": "转录与已审原图字段冲突",
              "MATERIAL_OCR_NUMERIC_REFERENCE_AMBIGUOUS": "转录范围包含相互冲突的单位，字段范围待核"}
    for unit in scope["units"]:
        title = "、".join(dict.fromkeys(groups[gid].get("title", gid) if gid in groups else gid
                                      for gid in unit["group_ids"]))
        target = unit["target"]
        location = f"原件第{target}页" if unit.get("format") == "pdf_pages" else f"原件图片 {target}"
        code = unit["disposition"]["error_code"]
        detail = labels.get(code, "读取或校验未通过")
        notes.append(f"候选证明“{title}”｜{location}：{detail}（{code}）；读取失败状态保留，需核对原图或补齐可读证明。")
        if unit["source_review"] is not None:
            notes.append(material_source_review_note(unit["source_review"]))
    return notes


def _ocr_reading_scope(content_index: dict, query: dict, row: dict) -> dict:
    """Keep partial reading and no-text states bound to candidate proof images."""
    from .material_content_index import _require

    candidate_ids = _candidate_group_ids(query, row)
    units, linked_groups = {}, set()
    for group in content_index.get("groups", []):
        if group["group_id"] not in candidate_ids:
            continue
        for unit in group.get("units", []):
            partial = (unit.get("transcription_status") == "ocr_transcribed_unverified"
                       and unit.get("transcription_scope") in {"partial_selected_region", "selected_crop"})
            no_text = unit.get("transcription_status") == "ocr_no_text_unresolved"
            if not partial and not no_text:
                continue
            identity = (unit["source_id"], unit["unit_id"], unit.get("ocr_image_sha256"))
            item = {key: copy.deepcopy(unit.get(key)) for key in
                    ("source_id", "source_sha256", "unit_id", "target", "format", "ocr_image_sha256",
                     "ocr_unit_id", "ocr_output_sha256", "transcription_status", "transcription_scope",
                     "reading_region_projection")}
            item.update(partial_region_transcribed=partial, no_text_unresolved=no_text,
                        reading_completeness="not_established", qualification_result="not_determined")
            if identity in units:
                previous = {key: value for key, value in units[identity].items() if key != "group_ids"}
                _require(digest(previous) == digest(item), "MATERIAL_OCR_READING_SCOPE_DISPLAY_AMBIGUOUS")
                units[identity]["group_ids"].append(group["group_id"])
            else:
                item["group_ids"] = [group["group_id"]]
                units[identity] = item
            linked_groups.add(group["group_id"])
    return {"group_ids": sorted(linked_groups), "units": list(units.values()),
            "selected_unit_count": len(units),
            "partial_transcribed_unit_count": sum(u["partial_region_transcribed"] for u in units.values()),
            "no_text_unit_count": sum(u["no_text_unresolved"] for u in units.values()),
            "scope": "requirement_candidate_groups_only", "reading_completeness": "not_established",
            "qualification_result": "not_determined", "automatic_fact_adoption": False}


def _ocr_reading_scope_notes(scope: dict, groups: dict) -> list[str]:
    notes = []
    for unit in scope["units"]:
        title = "、".join(dict.fromkeys(groups[gid].get("title", gid) if gid in groups else gid
                                      for gid in unit["group_ids"]))
        location = (f"原件第{unit['target']}页" if unit.get("format") == "pdf_pages"
                    else f"原件图片 {unit['target']}")
        if unit["no_text_unresolved"]:
            detail = "未取得可用识别文字，需核对原图；不代表原文留空或资料缺失。"
        else:
            detail = "仅所选区域已转录，未读取全页。"
            projection = unit.get("reading_region_projection")
            if (isinstance(projection, dict) and projection.get("original_appendix_replaced") is False
                    and projection.get("whole_image_read") is False):
                detail += "完整附件保留。"
            detail += "机器文字、字段准确性和表格关系仍待核，不作为资格通过依据。"
        notes.append(f"本条候选证明“{title}”｜{location}：{detail}")
    return notes


_CERTIFICATE_CHECKS = {
    "environment_management_certificate": "核对该证的认证范围、递交时的有效状态及年度监督记录。",
    "occupational_health_safety_certificate": "核对职业健康安全体系认证范围、持证主体和递交时的有效状态。",
    "quality_management_certificate": "核对质量管理体系认证范围、持证主体和递交时的有效状态。",
    "corrosion_control_design_qualification": "核对设计资格的许可类别、设计范围及证书有效状态。",
    "corrosion_control_qualification": "对照评分子项核对腐蚀控制资质等级、持证主体和有效状态。",
    "high_tech_enterprise": "核对高新技术企业认定的发证机关、持证主体和证书有效期。",
}


def proof_submission_followup(request: dict) -> tuple[str, str, str] | None:
    """Describe only explicit alternative proof paths in the bound clause."""
    text = re.sub(r"\s+", "", request.get("original_text", ""))
    if request.get("negative_clauses"):
        return None
    paths = {path.get("proof_kind") for path in request.get("alternatives", [])}
    if (request.get("rule") == "performance_proof_paths_require_separate_review"
            and paths == {"performance_contract", "performance_acceptance"}
            and "证明文件之一" in text and "合同主要页原件扫描件" in text
            and "项目时间以合同签订时间或项目竣工（交工）验收文件签署时间为准" in text):
        return (
            "业绩评分证明路径待核",
            "本评分项允许选用合同主要页原件扫描件或竣工（交工）验收文件扫描件。相关业绩材料已列候选，完整性、时间和适用条件待核。",
            "按该项业绩核对合同首页、承包范围页和签署页，以签约日期计时。选用验收件时，逐项核对参与单位及人员、验收内容、结论和日期，以验收文件签署时间计时。按资格条款另核其证明种类。",
        )
    if re.search(r"法定代表人（单位负责人）签字或加盖电子印章的，应附法定代表人（单位负责人）身份证明[，。]"
                 r"由代理人签字或加盖电子印章的，应附由法定代表人（单位负责人）签署的授权委托书[。]$", text):
        return (
            "按实际签署人补齐身份证明或授权",
            "本条证明取决于实际签署人。签署人及对应证明仍待本项目确认。",
            "由法定代表人（单位负责人）签署时附其身份证明。由代理人签署时附法定代表人（单位负责人）签署的授权委托书，按招标格式核对人员、证件、授权期限、日期和签章。",
        )
    return None


def annotate_material_issues(issues: list, report: dict, *, proof_assembly=()) -> list:
    """Append scoped stage results; retain original gaps and response provenance."""
    groups = {g["group_id"]: g for g in report["proof_groups"]}
    queries = {q["requirement_id"]: q for q in report.get("proof_queries", [])}
    rows = {r["requirement_id"]: r for r in report.get("semantic_recall", {}).get("queries", [])}
    annotated = {"candidates_pending_original_checks", "no_candidate_in_frozen_catalog",
                 "all_candidates_blocked", "deferred_not_searched", "disabled_not_searched"}
    placements = {}
    for placement in proof_assembly:
        placements.setdefault((placement["issue_id"], placement["requirement_id"]), []).append(placement)
    content_index = report.get("original_content_index")
    changes = []
    for issue in issues:
        relevant = [(rid, rows[rid]) for rid in issue["requirement_refs"] if rid in rows]
        # Reading failures remain visible when no semantic lookup row exists.
        # This annotation-only row neither invents a query nor changes the report.
        for rid in issue["requirement_refs"]:
            if rid not in rows and rid in queries:
                fallback = {"requirement_id": rid, "status": "not_run_or_unavailable", "candidates": [],
                            "condition_findings": [], "annotation_only_no_semantic_record": True}
                content = content_index or {}
                if (queries[rid].get("reviewed_page_candidates")
                        or _ocr_failure_review_scope(content, queries[rid], fallback)["failed_unit_count"]
                        or _ocr_reading_scope(content, queries[rid], fallback)["selected_unit_count"]):
                    relevant.append((rid, fallback))
        certificate_placements = {}
        scoped_indexes = {}
        for rid, _ in relevant:
            scope = content_index or {}
            matches = placements.get((issue["issue_id"], rid), [])
            if (len(matches) == 1 and any(page["proof_kind"] == "environment_management_certificate"
                                         for page in queries.get(rid, {}).get("reviewed_page_candidates", []))):
                placement, = matches
                group_id = placement["group_id"]
                if groups[group_id]["proof_kind"] in _CERTIFICATE_CHECKS:
                    certificate_placements[rid] = placement
                    scope = {**scope, "groups": [group for group in scope.get("groups", []) if group["group_id"] == group_id]}
            scoped_indexes[rid] = scope
        numeric_scopes = {rid: _numeric_review_scope(scoped_indexes[rid], queries.get(rid, {}), row) for rid, row in relevant}
        failure_scopes = {rid: _ocr_failure_review_scope(scoped_indexes[rid], queries.get(rid, {}), row) for rid, row in relevant}
        reading_scopes = {rid: _ocr_reading_scope(scoped_indexes[rid], queries.get(rid, {}), row) for rid, row in relevant}
        if not any(row.get("catalog_stage_status", row["status"]) in annotated or row["condition_findings"]
                   or queries.get(rid, {}).get("reviewed_page_candidates")
                   or numeric_scopes[rid]["pending_unit_count"] or numeric_scopes[rid]["finding_count"]
                   or failure_scopes[rid]["failed_unit_count"]
                   or reading_scopes[rid]["selected_unit_count"]
                   for rid, row in relevant):
            continue
        before = copy.deepcopy(issue)
        additions, contexts = [], []
        for rid, row in relevant:
            query = queries.get(rid, {})
            original = query.get("request", {}).get("original_text", "")
            short = " ".join(original.split())
            short = short[:36] + ("…" if len(short) > 36 else "")
            label = rid + ("｜" + short if short else "")
            pages = query.get("reviewed_page_candidates", [])
            social = (query.get("request", {}).get("kinds") == ["social_insurance_proof"]
                      and any(page["proof_kind"] == "social_insurance_proof" for page in pages))
            placement = certificate_placements.get(rid)
            if social:
                line = f"【{label}】已定位参保登记页，实际缴费依据待补"
            elif placement:
                line = f"【{label}】按本项所附证书核对"
                if issue["requirement_refs"] == [rid]:
                    issue["action"] = _CERTIFICATE_CHECKS[groups[placement["group_id"]]["proof_kind"]]
            else:
                line = f"【{label}】{_dictionary_stage(query, row)}；{_catalog_stage(row, groups)}"
                if content_index:
                    line += "；原件读取后匹配：" + ("有候选，条件待核" if query.get("candidate_group_ids") else "未形成候选")
                    if row.get("catalog_stage_status") != row["status"] and row["status"] == "all_candidates_blocked":
                        line += "；读取后候选复查：未通过来源、类别或人员检查"
            additions.append(line + "。")
            reviewed_pages = [page for page in pages if page["proof_kind"] != "environment_management_certificate"
                or (placement and page["group_id"] == placement["group_id"] and page["attachment_id"] in placement["attachment_ids"])]
            additions.extend(reviewed_page_note(page) for page in reviewed_pages)
            if social and issue.get("action") != social_insurance_action(original):
                additions.append(social_insurance_action(original))
            if not (social or placement):
                for finding in row["condition_findings"]:
                    additions.append("条件核对：" + finding["reason"])
            numeric = numeric_scopes[rid]
            if not social and (numeric["pending_unit_count"] or numeric["finding_count"]):
                additions.append(f"本条候选证明的 OCR 核对：已关联{numeric['selected_unit_count']}页/图，"
                                 f"{numeric['pending_unit_count']}项的数字、日期或单位仍需原图核对。")
                if numeric["finding_count"]:
                    labels = {"OCR_DATE_INVALID": "日期不合法", "OCR_NUMERIC_GLYPH_AMBIGUOUS": "数字字形有歧义",
                              "OCR_TABLE_ARITHMETIC_INCONSISTENT": "表内数量、单价与金额不一致"}
                    findings = "、".join(f"{labels.get(code, '其他数字核对疑点')}{amount}处"
                                         for code, amount in sorted(numeric["finding_codes"].items()))
                    additions.append(f"本条候选证明的 OCR 数字校验发现{numeric['finding_count']}处疑点（{findings}）；"
                                     "对应页/图及来源保留在逐条诊断中，需回到原图核对，不自动改数或认定原件有错。")
            failure = failure_scopes[rid]
            reading_scope = reading_scopes[rid]
            if not social:
                additions.extend(_ocr_failure_notes(failure, groups))
                additions.extend(_ocr_reading_scope_notes(reading_scope, groups))
            contexts.append({"requirement_id": rid, "original_requirement": original,
                             "original_conditions": copy.deepcopy(query.get("request", {}).get("conditions", {})),
                             "deterministic_search_status": query.get("search_status"),
                             "deterministic_read_scope_status": query.get("read_scope_status"),
                             "semantic_recall": copy.deepcopy(row), "ocr_numeric_review": numeric,
                             "ocr_failure_review": failure, "ocr_reading_scope": reading_scope})
            if reviewed_pages:
                contexts[-1]["reviewed_page_candidates"] = copy.deepcopy(reviewed_pages)
            if placement:
                contexts[-1]["proof_assembly_group_id"] = placement["group_id"]
        if content_index:
            coverage = content_index["coverage"]
            count = coverage["selected_unit_count"]
            read = coverage["status_counts"].get("read", 0)
            unread = coverage["unread_unit_count"]
            unbound = coverage.get("unbound_group_count", 0)
            missing_scope = f"，另{unbound}组范围未绑定" if unbound else ""
            empty = coverage["status_counts"].get("empty", 0)
            empty_scope = f"，{empty}项读取后无文字" if empty else ""
            if "ocr_processed_unit_count" in coverage:
                transcribed = coverage["ocr_transcribed_unverified_count"]
                pending = coverage["pending_ocr_unit_count"]
                crops = coverage["ocr_transcribed_crop_count"]
                engine_name = "DeepSeek OCR" if coverage.get("ocr_engine", {}).get("engine") == "deepseek_ocr" else "历史OCR"
                additions.append(f"原件读取：目录索引内全部所选{count}页/图，{transcribed}项已有{engine_name}转录文字（含{crops}项裁剪区域），{pending}项仍未取得可用识别文字；字段准确性、手写内容和表格关系待核。机器转录不等于原件完整读取或资格核验。")
            else:
                additions.append(f"原件读取：目录索引内所选{count}页/图，{read}项读取完整，{unread}项未读全或不支持读取{empty_scope}{missing_scope}；正文读取不等于资格核验。")
            for context in contexts:
                query = queries.get(context["requirement_id"], {})
                context["current_content_matching"] = {
                    "candidate_group_ids": copy.deepcopy(query.get("candidate_group_ids", [])),
                    "read_scope_status": query.get("read_scope_status"),
                    "unread_scope_present": query.get("unread_scope_present")}
            additions.append("目录补查仅使用名称及同源历史声明，本次目录补查未检查原件内容；原件读取另列如上，适用条件待核，原缺项继续保留。未检索或未找到候选均不证明公司没有材料。")
        else:
            additions.append("目录补查仅使用名称及同源历史声明，本次目录补查未检查原件内容；原件及适用条件待核，原缺项继续保留。未检索或未找到候选均不证明公司没有材料。")
        issue["reason"] += "\n" + "\n".join(additions)
        changes.append({"issue_id": issue["issue_id"], "requirement_refs": [rid for rid, _ in relevant],
                        "before": before, "after": copy.deepcopy(issue),
                        "requirement_contexts": contexts,
                        "response_mode": report.get("semantic_recall", {}).get("response_mode"),
                        "original_content_index_sha256": digest(content_index) if content_index else None,
                        "rule": "append_scoped_stage_context_preserve_missing_conditions_and_provenance"})
    return changes
