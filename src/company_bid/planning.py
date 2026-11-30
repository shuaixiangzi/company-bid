"""N3 deterministic bid planning from frozen, source-checked N2 candidates.

Models may map eligible empty cells, but never supply their values. Source
views and the N2 public entry are re-exported from extraction for compatibility.
"""
from __future__ import annotations

import copy
import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass

from pydantic import Field

from .decision_trace import decisions_active, record_decision
from .models import (PreparedBid, SourceRef, SourceContextProof, RequirementSourceContext,
                     context_digest, source_context_operator)
from .provider import ProviderFailure
from .slots import has_fill_marker, whole_cell_slot
from .source_clauses import build_clause_catalog
from .contract_clause_packing import POLICY_KEY as CONTRACT_PACKING
from .extraction import (
    EXTRACTION_VERSION, PlanningError, Text, _Strict, _WindowResponse,
    _EXTRACT_INSTRUCTIONS, _json, _hash, _id, _fail, _capture, _index, _windows,
    _citation, _decision_citation, _validate_window, _merge_results, _wire_candidate, _raw_grid, extraction_window_config,
    _heading_level, extract_requirements, _validate_normalized_window_result, _close_deferred_context,
    _chapter_boundary, _repair_numbered_procedure_spans, build_contract_clause_indexes, CONTRACT_CLAUSE_INDEX_OUTPUT_KEY,
    unresolved_source_review, _source_safe_skips,
    CONTRACT_ANNEX_LIST_RESOLUTION_KEY, PRICE_SCORING_CONFIG_KEY, RESPONSE_REVIEW_TABLE_CONFIG_KEY,
    SCORING_ROW_SOURCE_CONFIG_KEY,
)
from .table_continuations import build_table_continuations, build_table_row_catalog
from .preparation_rules import (preparation_rule, manual_signing_submission, proof_compilation,
                                bidder_deposit_payment_cell)
from .signing_review import signing_exemption_clauses
from .source_format_contracts import negative_fill_instruction
from .plan_component_controls import collect_plan_controls, component_targets
from .project_constraint_runtime import plan_project_constraints
from .format_continuation_sources import fixed_letter_items as _fixed_letter_items
from .format_navigation import discover_format_navigation
from .format_review import (CORRUPT_FORMAT_FINDINGS, READABLE_CONTRACT_REVIEW, READABLE_COVER_OMISSION,
                            format_review_findings, is_orphan_finding, ocr_review_findings,
                            retain_unplaced_findings, unowned_format_groups)
from .self_authored_form_scope import is_self_authored_commitment_title, prove_self_authored_commitment
from .contract_pending_plan import contract_pending_plan
from .contract_orphan_routing import (ContractOrphanRouter, VERSION as CONTRACT_ORPHAN_VERSION, appendix_only,
                                      appendix_without_resolver)
from .contract_review_slots import _CONTRACT as _CONTRACT_SOURCE_HEADING
from .writing_plan import _clean_writing_title


PLANNING_VERSION = "bid-plan-v39"
# Preserve the unchanged, independently checkpointed field-mapping request.
MAPPING_VERSION = "bid-plan-v24"


class _Fill(_Strict):
    row: int = Field(ge=0)
    column: int = Field(ge=0)
    fact_id: Text
    label: Text
    label_row: int = Field(ge=0)
    label_column: int = Field(ge=0)


class _GridMapping(_Strict):
    grid_sha256: Text
    fills: list[_Fill]


_LABEL_GROUPS = (
    ("项目名称", "工程名称", "标的名称"),
    ("投标人名称", "投标单位名称", "响应人名称", "供应商名称", "企业名称", "公司名称", "单位名称"),
    ("统一社会信用代码", "营业执照号", "营业执照注册号"),
    ("注册地址", "注册住所", "住所", "企业地址"),
    ("注册资本", "注册资金"),
    ("成立日期", "成立时间"),
    ("企业类型", "公司类型", "单位性质"),
    ("经营范围", "业务范围"),
    ("邮政编码", "邮编"),
)


_MODEL_DENY = re.compile(r"报价|金额|价格|税|联系人|电话|手机|代表|授权|签[字章]|盖章|日期|人数|数量|账号|银行|备注|承诺")


_VOLATILE = re.compile(r"报价|投标价|响应价|总价|单价|价款|价格|金额|税|费用|费率|成本|万元|人民币|[（(]元[）)]|[￥¥]|(?:人工|材料|机械|服务|交通|管理|运输)费|联系人|项目经理|被授权|签字|盖章|投标日期")
_CURRENT_ELIGIBILITY_STATUS = re.compile(r"经营异常|失信|信用中国|信用信息公示|信用(?:状态|记录)|信誉")


_BIDDER_UNIT_SEAL = re.compile(
    r"[ \t　]*(?:投标人|响应人|供应商)(?:名称|全称|[（(](?:名称|全称|单位名称)[）)])?[ \t　]*[：:][ \t　]*"
    r"(?P<printed>[^：:\r\n]{0,100}?)[ \t　]*[（(]\s*(?:加)?盖(?:本?单位章|(?:单位)?(?:电子)?公章)"
    r"(?:[，,、；;]\s*(?:不得|禁止|严禁)代签(?:字)?)?\s*[）)][ \t　]*"
)
_OTHER_SEAL_SUBJECT = re.compile(r"^(?:[（(]\s*)?(?:联合体|采购人|招标人|发包人|制造商|法定代表人|委托代理人)")
_SEAL_PROHIBITION = re.compile(r"(?:不(?:得|可|允许|应)|禁止|严禁).{0,8}(?:盖(?:本?单位)?(?:电子)?公?章|用印|代签)")


def _bidder_unit_seal_name(text: str) -> str | None:
    """Identify one bidder-owned unit seal line and retain any preprinted name."""
    line = _BIDDER_UNIT_SEAL.fullmatch(text)
    if not line or negative_fill_instruction(text):
        return None
    printed = line["printed"].strip(" \t　_＿")
    if _OTHER_SEAL_SUBJECT.match(printed) or _SEAL_PROHIBITION.search(printed):
        return None
    return "" if whole_cell_slot(printed) else printed


def _normal(label: str) -> str:
    return re.sub(r"[\s：:（）()、/]+", "", label).casefold()


def _title_key(title: str) -> str:
    return _normal(re.sub(r"^(?:第[零一二三四五六七八九十百0-9]+[章节篇部]|[一二三四五六七八九十百]+[、．.]|\d+(?:\.\d+)*[、．.]?\s*)\s*", "", title.strip()))


def _wire_citation(citation: dict) -> dict:
    return {key: citation[key] for key in ("source_id", "block_id", "locator", "quote", "block_ids", "clause_id", "table_row_id") if key in citation}


def _response_writing_control(requirement: dict, blocks: dict, *, safe_skips=None) -> str | None:
    """Recognize complete instructions about a response, not a method to draft."""
    if requirement["category"] != "technical" or requirement["response_mode"] != "writing":
        return None
    patterns = {
        "single_response_scheme": r"(?:\d+(?:\.\d+)*\s*)?响应人只能提出唯一的响应方案[。.]响应人在响应文件中提出多个响应方案的[，,]其响应文件将被视为无效[。.]",
        "substantive_response_scope": r"(?:\d+(?:\.\d+)*\s*)?响应文件应当对采购文件有关工期[、,，]质量要求[、,，]技术标准和要求[、,，]采购范围等实质性内容作出响应[。.]",
    }
    text = re.sub(r"\s+", "", requirement["text"])
    rule = next((key for key, pattern in patterns.items() if re.fullmatch(pattern, text)), None)
    if not rule or len(requirement["citations"]) != 1:
        return None
    citation = _citation(_wire_citation(requirement["citations"][0]), blocks,
                         _source_safe_skips(blocks) if safe_skips is None else safe_skips)
    values = [blocks[key] for key in (citation.get("block_ids") or [citation["block_id"]])]
    if (not _native_source_span(values) or citation["quote"] != requirement["text"] or
            citation["quote"] != "\n".join(value["text"] for value in values)):
        return None
    return rule


def _deposit_payment_writing_scope(requirement, blocks):
    if (requirement["category"] != "technical" or requirement["response_mode"] != "writing"
            or requirement["format_status"] != "not_prescribed" or requirement.get("format_title")
            or len(requirement["citations"]) != 1):
        return None
    original = requirement["citations"][0]
    block = blocks[original["block_id"]]
    if (original["basis"] != "table_rows_tsv_v1" or block.get("origin") != "native"
            or block.get("read_disposition") or block["kind"] != "table"
            or original["quote"] != block["text"] or requirement["text"] != block["text"]):
        return None
    candidates = [(row, col, cell) for row, cells in enumerate(block["rows"]) for col, cell in enumerate(cells)
                  if bidder_deposit_payment_cell(cell) and block["text"].count(cell) == 1]
    if len(candidates) != 1:
        return None
    row, col, quote = candidates[0]
    citation = _citation({**{key: block[key] for key in ("block_id", "source_id", "locator")}, "quote": quote}, blocks)
    if citation["cell_refs"] != [{"row": row, "column": col}]:
        return None
    return citation


def _material_match_report(ctx, requirements: list, manifest: dict, parsed: dict, *, recall_settings=None, recall_handled=None) -> dict:
    """Persist one shared inventory and independently resumable query results.

    Full text stays in controlled inputs/outputs; ordinary unit events contain
    only identifiers and hashes.  Even an empty result has a checkpoint so a
    completed search is distinguishable from an interrupted one.
    """
    from .material_matching import (_cap_performance_assembly, material_candidate_report, material_relevance_context,
                                    MATERIAL_MATCHING_VERSION as MATCHING_VERSION)

    records = manifest.get("material_records", [])
    scope = {"attachments": manifest.get("attachments", []), "sources": manifest["sources"],
             "evidence_selections": manifest.get("evidence_selections"),
             "proof_derivations": manifest.get("proof_derivations", []), "parsed": parsed,
             "relevance_context": material_relevance_context(requirements, manifest.get("project", {}))}
    scope_hash = _hash({"records": records, **scope})
    base = ctx.run_unit("material-index", {"matching_version": MATCHING_VERSION,
        "scope_sha256": scope_hash, "parsed_sha256": _hash(parsed)},
        lambda: material_candidate_report([], records, **scope))
    report = copy.deepcopy(base)
    inventory_hash = _hash(base)
    query_keys = ("queries", "proof_queries", "assembly_candidates")
    for key in query_keys:
        report[key] = []
    report["checkpoint_units"] = []
    for requirement in requirements:
        unit_id = _id("material-query-", requirement["requirement_id"])
        def evaluate(requirement=requirement):
            result = material_candidate_report([requirement], records, precomputed_groups=base["proof_groups"],
                                               cap_performance=False, **scope)
            return {key: result[key] for key in query_keys}
        result = ctx.run_unit(unit_id, {"matching_version": MATCHING_VERSION,
            "scope_sha256": scope_hash, "inventory_sha256": inventory_hash, "requirement": requirement}, evaluate)
        for key in query_keys:
            report[key].extend(result[key])
        report["checkpoint_units"].append({"unit_id": unit_id, "requirement_id": requirement["requirement_id"],
                                           "output_sha256": _hash(result)})
    report["matching_version"] = MATCHING_VERSION
    if recall_settings is not None:
        from .material_recall import RecallOptions, integrate_material_recall
        report = integrate_material_recall(ctx, requirements, manifest, parsed, report, recall_settings, recall_handled)
        if recall_settings.get("read_selected_originals", False):
            from .material_content_matching import integrate_original_content
            _capture(ctx, "n3-material-matching-catalog-stage", report)
            report = integrate_original_content(ctx, requirements, manifest, parsed, report,
                                                recall_settings.get("original_ocr"))
            reviewed_pages = RecallOptions.model_validate(recall_settings).reviewed_page_candidates
            if reviewed_pages:
                from .material_reviewed_pages import bind_reviewed_pages

                reviewed_page_result = ctx.run_unit("material-reviewed-pages", {
                    "report_sha256": _hash(report),
                    "reviews": [page.model_dump(mode="json") for page in reviewed_pages],
                }, lambda: {"candidates": bind_reviewed_pages(manifest, report, reviewed_pages)})
                candidates = reviewed_page_result["candidates"]
                queries = {q["requirement_id"]: q for q in report["proof_queries"]}
                for candidate in candidates:
                    queries[candidate["requirement_id"]].setdefault("reviewed_page_candidates", []).append(candidate)
                report["reviewed_page_candidates"] = candidates
    report["assembly_candidates"] = _cap_performance_assembly(report["assembly_candidates"], report["proof_queries"],
        requirements, report["proof_groups"], scope["relevance_context"])
    _capture(ctx, "n3-material-matching", report)
    return report


def _record_material_queries(report):
    groups = {group["group_id"]: group for group in report["proof_groups"]}
    units = {row["requirement_id"]: row["unit_id"] for row in report["checkpoint_units"]}
    assembly = defaultdict(list)
    for candidate in report["assembly_candidates"]:
        assembly[candidate["requirement_id"]].append(candidate["group_id"])
    for candidate in report.get("ocr_candidate_assembly_guard", {}).get("withheld_candidates", []):
        record_decision("N3", "material_candidate", candidate["requirement_id"], "withheld", "new_match_from_machine_text",
                        group_id=candidate["group_id"], attachment_ids=candidate["attachment_ids"],
                        source_refs=candidate["source_refs"])
    for row in report["proof_queries"]:
        rid, request = row["requirement_id"], row["request"]
        record_decision("N3", "material_query", rid, row["status"], row["decision"],
                        query_unit_id=units[rid], request_rule=request["rule"], requested_kinds=request["kinds"],
                        search_status=row["search_status"], read_scope_status=row["read_scope_status"],
                        candidate_group_ids=row["candidate_group_ids"], matcher_group_ids=row["assemblable_group_ids"],
                        assembly_group_ids=assembly[rid],
                        missing_kinds=row["missing_required_kinds"], unavailable_kinds=row["unavailable_required_kinds"],
                        ambiguous_kinds=row["ambiguous_candidate_kinds"], semantic_recall_status=row["semantic_recall_status"],
                        qualification_result=row["qualification_result"])
        for selection in row["required_kind_groups"]:
            record_decision("N3", "material_proof_kind_selection", rid, selection["selection_status"],
                            row["assembly_selection"]["selection_status"], proof_kind=selection["proof_kind"],
                            alternatives_operator=row["assembly_selection"]["operator"],
                            candidate_group_ids=selection["candidate_group_ids"],
                            potential_assembly_group_ids=selection["potential_assemblable_group_ids"],
                            matcher_group_ids=selection["assemblable_group_ids"])
        for candidate in row["candidate_evaluations"]:
            if candidate["relation"] == "unrelated":
                continue
            gid = candidate["group_id"]
            group = groups[gid]
            record_decision("N3", "material_candidate", rid, candidate["relation"],
                            "assembly_blockers" if candidate["assembly_blockers"] else "source_catalog_match",
                            group_id=gid, channels=candidate["channels"], blockers=candidate["assembly_blockers"],
                            negative_reasons=candidate["negative_reasons"], attachment_ids=group["attachment_ids"],
                            source_refs=group["source_refs"])
        semantic = row.get("semantic_recall", {})
        for candidate in semantic.get("candidates", []):
            record_decision("N3", "semantic_material_candidate", rid, candidate["decision"],
                            "deterministic_source_or_condition_guard" if candidate["blockers"] else
                            "semantic_candidate_requires_independent_source_checks",
                            group_id=candidate["group_id"], blockers=candidate["blockers"],
                            source_refs=candidate["source_refs"], attachment_ids=candidate["attachment_ids"])


def _record_final_plan(output):
    by_requirement = defaultdict(lambda: defaultdict(list))
    for kind, rows, key in (("section_ids", output["sections"], "section_id"),
                            ("proof_ids", output["attachments"], "attachment_id"),
                            ("issue_ids", output["issues"], "issue_id"),
                            ("action_ids", output["review_actions"], "action_id"),
                            ("table_ids", output["tables"], "table_id")):
        for row in rows:
            for rid in row["requirement_refs"]:
                by_requirement[rid][kind].append(row[key])
    trees = defaultdict(list)
    for position, section in enumerate(output["sections"], start=1):
        role = section["document_role"]
        stack = trees[role]
        parent = None
        if section["render_body"]:
            while stack and stack[-1]["level"] >= section["level"]:
                stack.pop()
            parent = stack[-1]["section_id"] if stack else None
            stack.append(section)
        record_decision("N3", "planned_section", section["section_id"], role,
                        "visible_planned_heading" if section["render_body"] else "non_rendering_plan_entry",
                        title=section["title"][:120], position=position, level=section["level"], parent_section_id=parent,
                        source_refs=section["source_refs"], requirement_refs=section["requirement_refs"],
                        fact_refs=section["fact_refs"], table_refs=section["table_refs"],
                        attachment_refs=section["attachment_refs"],
                        writing_unit_ids=[task["unit_id"] for task in section["writing_tasks"]])
        for task in section["writing_tasks"]:
            for rid in task["requirement_refs"]:
                by_requirement[rid]["writing_unit_ids"].append(task["unit_id"])
    for item in output["issues"]:
        record_decision("N3", "pending_item", item["issue_id"], item["severity"], "final_plan_pending_record",
                        title=item["title"][:120], business_reason=item["reason"][:400],
                        section_id=item["section_id"], requirement_refs=item["requirement_refs"])
    for item in output["review_actions"]:
        record_decision("N3", "review_action", item["action_id"], item["status"], item["kind"],
                        requirement_refs=item["requirement_refs"], source_refs=item["source_refs"])
    for item in output["attachments"]:
        record_decision("N3", "planned_proof", item["attachment_id"], "associated", "final_plan_proof_owner",
                        section_id=item["section_id"], source_refs=item["source_refs"], bundle_id=item.get("bundle_id"),
                        requirement_refs=item["requirement_refs"])
    for requirement in output["requirements"]:
        rid = requirement["requirement_id"]
        routes = by_requirement[rid]
        record_decision("N3", "requirement_disposition", rid, "linked" if routes else "unlinked",
                        "final_plan_links" if routes else "no_final_plan_target_observed",
                        category=requirement["category"], mandatory=requirement["mandatory"],
                        response_mode=requirement["response_mode"], source_refs=requirement["source_refs"],
                        disposition_status="satisfaction_not_determined", **routes)


def _system_certificate_score_row(detail, blocks, section_title, allowed_kinds):
    from .material_matching import certificate_section_kinds, independent_system_score_kinds
    from .response_outline import chapter_topic

    declared_title = detail.get("format_title")
    if not allowed_kinds or (declared_title and chapter_topic(declared_title) != chapter_topic(section_title)):
        return None
    rows = {}
    for citation in detail["citations"]:
        parts = citation.get("block_parts") or [{"block_id": citation["block_id"], "quote_start": 0,
                                                 "quote_end": len(citation["quote"])}]
        for part in parts:
            block = blocks[part["block_id"]]
            if (block["kind"] != "table" or block.get("origin") != "native" or block.get("read_disposition")
                    or citation["quote"][part["quote_start"]:part["quote_end"]] != block["text"] or not block["rows"]):
                continue
            header = [_normal(cell) for cell in block["rows"][0]]
            factors = [i for i, cell in enumerate(header) if cell in {"评分因素", "评审因素", "评分项", "评分项目", "评审项目"}]
            descriptions = [i for i, cell in enumerate(header) if cell in {"评分内容", "评审内容", "评分标准", "评审标准"}]
            if not factors or len(descriptions) != 1 or not any(cell in {"分值", "分数", "满分"} for cell in header):
                continue
            column = descriptions[0]
            for position, cells in enumerate(block["rows"][1:], 1):
                if len(cells) != len(header) or not any(certificate_section_kinds(cells[i]) & allowed_kinds for i in factors):
                    continue
                kinds = [kind for kind in independent_system_score_kinds(cells[column]) if kind in allowed_kinds]
                if kinds:
                    rows[(block["block_id"], position)] = {"block_id": block["block_id"], "row": position,
                        "column": column, "locator": block["locator"], "source_id": block["source_id"], "kinds": kinds,
                        "quote_sha256": hashlib.sha256(cells[column].encode("utf-8")).hexdigest(), "row_sha256": _hash(cells)}
    return next(iter(rows.values())) if len(rows) == 1 else None


def _attachment_candidates(detail: dict, attachments: list, material_report: dict, *, section_title: str = "",
                           blocks: dict | None = None, sources: dict | None = None,
                           allow_synthetic: bool = False) -> tuple[list, dict]:
    """Consume only the shared source-bound matcher's assembly decisions."""
    from .material_matching import certificate_section_kinds, review_system_score_images

    rid = detail["requirement_id"]
    query = next((row for row in material_report["proof_queries"] if row["requirement_id"] == rid), None)
    candidates = [row for row in material_report["assembly_candidates"] if row["requirement_id"] == rid]
    accepted = candidates
    allowed_kinds = certificate_section_kinds(section_title)
    withheld = []
    if allowed_kinds:
        groups = {group["group_id"]: group for group in material_report["proof_groups"]}
        accepted = []
        for row in candidates:
            group = groups.get(row["group_id"], {})
            kind = group.get("proof_kind")
            if kind in allowed_kinds and kind == row["basis"].get("proof_kind"):
                accepted.append(row)
            else:
                withheld.append({"group_id": row["group_id"], "proof_kind": kind,
                                 "attachment_ids": list(row["attachment_ids"]), "source_refs": list(row["source_refs"])})
    allowed = list(dict.fromkeys(aid for row in accepted for aid in row["attachment_ids"]))
    by_id = {item["attachment_id"]: item for item in attachments}
    policy = {"rule": "unified_source_bound_material_match", "matching_version": material_report["matching_version"],
              "query_status": query["status"] if query else "not_searched",
              "request": copy.deepcopy(query["request"]) if query else None,
              "eligibility_status": "not_determined", "query": copy.deepcopy(query)}
    if withheld:
        policy["section_placement_review"] = {"status": "proof_kind_incompatible_with_certificate_section",
                                              "allowed_proof_kinds": sorted(allowed_kinds), "withheld_groups": withheld}
    if blocks is not None and sources is not None:
        score_row = _system_certificate_score_row(detail, blocks, section_title, allowed_kinds)
        if score_row:
            score_row["source_sha256"] = sources[score_row["source_id"]]["sha256"]
            evaluations = review_system_score_images(score_row["kinds"], material_report["proof_groups"],
                                                       by_id, sources, allow_synthetic=allow_synthetic)
            # Optional scores keep their own per-kind result and do not inherit
            # missing proofs or alternatives from the neighboring scoring rows.
            policy["system_certificate_score_review"] = {"source_row": score_row, "items": evaluations,
                "suppressed_group_ids": [row["group_id"] for row in accepted],
                "basis": "native_independent_score_row_and_unique_frozen_certificate_image",
                "eligibility_status": "not_determined", "score_status": "not_calculated", "assembly_status": "candidate_only"}
            return [], policy
    return [by_id[aid] for aid in allowed if aid in by_id], policy


def _certificate_placement_names(detail, blocks, allowed_kinds):
    from .material_matching import _PROOF_LABELS, named_certificate_kinds

    named = set()
    for citation in detail["citations"]:
        quoted = citation["quote"]
        members = [blocks[key] for key in citation.get("block_ids") or [citation["block_id"]]]
        if any(block["kind"] == "table" for block in members):
            # Only complete native rows inside the bound quote may supply names.
            excerpts = ["\t".join(row) for block in members if block["kind"] == "table"
                        and block.get("origin") == "native" and not block.get("read_disposition")
                        for row in block["rows"] if "\t".join(row) in quoted]
        else:
            excerpts = [quoted]
        for excerpt in excerpts:
            named.update(named_certificate_kinds(excerpt) & allowed_kinds)
    return "、".join(_PROOF_LABELS[kind] for kind in sorted(named))


def _mount_supplemental_certificates(sections, requirements, inventory, material_report, attachments, issue):
    """Keep supporting certificates in the qualification chapter, even for writing requirements."""
    from .material_matching import _CERTIFICATE_KINDS, _PERSON_QUALIFICATION, inactive_certificate
    from .response_outline import chapter_topic
    from .bidder_form_slots import bidder_profile_form

    controlled_types = _CERTIFICATE_KINDS
    registered = {group["group_id"] for group in material_report.get("proof_groups", [])
                  if group.get("can_assemble") and group.get("registered_category") == "qualification_certificate" and
                  ({group["proof_kind"], *group.get("secondary_kinds", [])} & controlled_types)}
    candidates = [row for row in material_report["assembly_candidates"]
                  if row["basis"]["rule"] == "supplemental_certificate_compilation" or row["group_id"] in registered]
    if not candidates:
        return []
    destination = None
    profiles = [section for section in sections if section["render_body"] and
                section.get("document_role", "response") == "response" and bidder_profile_form(section["title"])]
    if len(profiles) == 1:
        destination = profiles[0]
    for label in (() if destination else (r"(?:资格审查|资格证明|资质)(?:资料|材料|文件)", r"其他(?:资料|材料)")):
        found = [s for s in sections if s["level"] == 1 and s["render_body"] and
                 s.get("document_role", "response") == "response" and re.fullmatch(label, chapter_topic(s["title"]))]
        if len(found) == 1:
            destination = found[0]
            break
    if destination is None:
        return []
    mounted = {item["attachment_id"]: item for item in attachments}
    assets = {item["attachment_id"]: item for item in inventory}
    known = {item["requirement_id"]: item for item in requirements}
    by_section = {item["section_id"]: item for item in sections}
    family = {destination["section_id"]}
    for child in sections[sections.index(destination) + 1:]:
        if child["level"] <= destination["level"] or child.get("document_role") == "review":
            break
        family.add(child["section_id"])
    moves, new_refs = [], []
    for row in candidates:
        rid = row["requirement_id"]
        if (rid not in known or not all(aid in assets for aid in row["attachment_ids"]) or any(
                inactive_certificate(assets[aid].get("title"), assets[aid].get("description"), assets[aid].get("status"))
                for aid in row["attachment_ids"])):
            continue
        if _PERSON_QUALIFICATION.search(known[rid]["text"]):
            continue
        changed = False
        for aid in row["attachment_ids"]:
            if aid in mounted:
                item = mounted[aid]
                owner = by_section[item["section_id"]]
                if owner["section_id"] in family:
                    if rid not in item["requirement_refs"]:
                        item["requirement_refs"].append(rid)
                        if rid not in owner["requirement_refs"]:
                            owner["requirement_refs"].append(rid)
                            owner["source_refs"] = list(dict.fromkeys([*owner["source_refs"], *known[rid]["source_refs"]]))
                            if owner["writing_tasks"]:
                                owner["nonwriting_requirement_refs"].append(rid)
                    continue
                owner["attachment_refs"].remove(aid)
                item["section_id"] = destination["section_id"]
            else:
                item = mounted[aid] = {**assets[aid], "section_id": destination["section_id"], "requirement_refs": []}
                attachments.append(item)
            changed = True
            if aid not in destination["attachment_refs"]:
                destination["attachment_refs"].append(aid)
            item["requirement_refs"] = list(dict.fromkeys([*item["requirement_refs"], rid]))
            for ref in item["requirement_refs"]:
                if ref not in destination["requirement_refs"]:
                    new_refs.append(ref)
                    destination["requirement_refs"].append(ref)
                    destination["source_refs"] = list(dict.fromkeys([*destination["source_refs"], *known[ref]["source_refs"]]))
                    if destination["writing_tasks"]:
                        destination["nonwriting_requirement_refs"].append(ref)
        if changed:
            moves.append({"group_id": row["group_id"], "requirement_id": rid, "section_id": destination["section_id"]})
    if moves:
        refs = list(dict.fromkeys([*new_refs, *(row["requirement_id"] for row in moves)]))
        issue(destination, refs, "补充证书适用性待核对", "已装配冻结资料中的相关证书原件页。",
              "逐份核对证书编号、标准、有效期及本项目适用性。")
    return moves


def _writing_space(detail: dict, chapter: dict, blocks: dict, *, safe_skips=None) -> list:
    # A named technical chapter is not permission to rewrite a fixed letter.
    if ((not chapter.get("document_map_allows_writing") and not re.search(r"技术|方案|施工|实施|设计|方法", chapter["title"])) or
            re.search(r"承诺|保证|声明|授权|函", chapter["title"])):
        return []
    permission = re.compile(r"自行编(?:写|制)|自拟(?:格式|方案)|格式自拟|自定义格式|自定格式")
    denied = re.compile(r"不得|禁止|不可|不能|不允许|不应|不宜|无须|无需|严禁|不准|未经|未获|并非|而非|不是|非\s*(?:自行|自拟|由)|不接受|不予接受|无效|作废|拒绝|勿")
    other_actor = re.compile(r"采购人|招标人|业主|代理机构|招标代理|委托人|发包人|中标人|成交人|[甲乙丙丁]方|设计单位|施工单位|监理单位|第三方|其他单位|他人")
    conditional = re.compile(r"(?:^|[，,；;。\n（(])\s*(?:如|若)|仅(?:在|当)|只有|除非|前提|条件|须经|需经|经[^。；\n]{0,60}(?:同意|批准|确认|授权)|(?:同意|批准|确认|授权)后|(?:满足|符合|获准|获得|取得)[^。；\n]{0,40}(?:后|方可)|另行通知|另行约定")
    candidate_ids = list(dict.fromkeys([*(key for citation in detail["citations"]
                                        for key in (citation.get("block_ids") or [citation["block_id"]])),
                                       *chapter["content_block_ids"]]))
    footer_skips = _source_safe_skips(blocks) if safe_skips is None else safe_skips
    result = []
    for key in candidate_ids:
        block = blocks[key]
        if block["kind"] != "paragraph" or key in footer_skips or not permission.search(block.get("text", "")):
            continue
        # Candidate quotes may be arbitrary exact substrings. Permission must
        # instead come from complete frozen source blocks, including a nearby
        # antecedent such as a separate "不得" or "经书面同意后方可" paragraph.
        source = sorted((value for value in blocks.values() if value["source_id"] == block["source_id"]),
                        key=lambda value: value["ordinal"])
        position = next(i for i, value in enumerate(source) if value["block_id"] == key)
        context = [block]
        for previous in reversed(source[:position]):
            if previous["block_id"] in footer_skips:
                continue
            if previous["kind"] != "paragraph" or _heading_level(previous.get("text", "")) is not None:
                break
            context.insert(0, previous)
            if re.search(r"[。；;.!！?？]\s*$", previous.get("text", "")) or len(context) >= 7:
                break
        text = "\n".join(value.get("text", "") for value in context)
        if denied.search(text) or other_actor.search(text) or conditional.search(text):
            continue
        # An explicit but unidentified actor is not implicit bidder permission.
        ambiguous_actor = False
        for match in permission.finditer(text):
            prefix = re.split(r"[，,。；;：:（）()]", text[:match.start()])[-1]
            prefix = re.sub(r"(?:(?:可以|可|应当|必须|应|须|需|负责)\s*)+$", "", prefix).strip()
            bidder = re.search(r"响应人|投标人|供应商|投标单位|响应单位", prefix)
            implicit = not prefix or re.fullmatch(r"(?:本(?:项目)?的?)?(?:技术|服务|施工|实施|设计|响应|投标)?(?:方案|格式)|本(?:章|节|章节|部分)(?:响应)?", prefix)
            if not bidder and not implicit:
                ambiguous_actor = True
        if ambiguous_actor:
            continue
        first = context[0]
        citation = {"source_id": first["source_id"], "block_id": first["block_id"], "locator": first["locator"],
                    "quote": text, "block_ids": [value["block_id"] for value in context]}
        checked = _citation(citation, blocks, footer_skips)
        if checked not in result:
            result.append(checked)
    return result


def _canonical(label: str) -> str:
    label = _normal(label)
    return next((_normal(group[0]) for group in _LABEL_GROUPS if label in {_normal(v) for v in group}), label)


def _fact_index(manifest: dict, *, limited_tender_scope: bool = False) -> list:
    facts = copy.deepcopy(manifest.get("facts", []))
    identities = [("project", "项目名称")]
    # A scoped original-page diagnostic can carry a company display label
    # without providing company evidence. An explicit fact remains eligible.
    if not limited_tender_scope:
        identities.append(("company", "投标人名称"))
    facts.extend({"fact_id": _id("F-INPUT-", [key, manifest[key]]), "label": label,
                  "value": manifest[key]["name"], "source_refs": manifest[key]["source_refs"]}
                 for key, label in identities)
    _fail(len({f["fact_id"] for f in facts}) != len(facts), "DUPLICATE_FACT_ID")
    # Identical duplicate values can share a label. Conflicting values stay
    # ambiguous rather than selecting the first library record.
    return facts


def _label_facts(label: str, facts: list, sources: dict, source_roles: dict, *, require_project_input: bool = False,
                 decision_subject=None, **decision_target) -> list:
    candidates = [fact for fact in facts if _canonical(fact["label"]) == _canonical(label)]
    eligible = candidates
    if require_project_input or _VOLATILE.search(label):
        eligible = [fact for fact in candidates if all(sources.get(ref, {}).get("kind") == "manual_input" and
                                                      sources.get(ref, {}).get("provenance") != "derived_from_bid" and
                                                      source_roles.get(ref) == "project_supplement"
                                                      for ref in fact["source_refs"])]
    matches = eligible if len({fact["value"] for fact in eligible}) <= 1 else []
    if decision_subject is not None and decisions_active():
        eligible_ids = {fact["fact_id"] for fact in eligible}
        record_decision("N3", "fact_source_eligibility", decision_subject, "eligible" if matches else "pending",
                        "unique_eligible_value" if matches else "conflicting_eligible_values" if eligible else
                        "explicit_project_input_required" if candidates else "no_matching_fact_label",
                        field=label[:120], eligible_fact_ids=[fact["fact_id"] for fact in eligible],
                        candidate_facts=[{"fact_id": fact["fact_id"], "source_refs": fact["source_refs"],
                                          "eligible_source": fact["fact_id"] in eligible_ids} for fact in candidates],
                        **decision_target)
    return matches


def _adjacent_labels(rows: list, row: int, column: int) -> list:
    labels = [(row, c, rows[row][c]) for c in range(column) if rows[row][c].strip()]
    if labels:
        return [labels[-1]]
    if row > 0 and rows[row - 1][column].strip():
        return [(row - 1, column, rows[row - 1][column])]
    return []


def _bidder_profile_grid_fills(rows, merges, covered, facts, values, sources):
    from .bidder_form_slots import bidder_profile_field

    verified = {}
    for fact in facts:
        field = bidder_profile_field(fact["label"])
        if (field and values.get(field) == fact["value"] and fact["source_refs"] and
                all(sources[ref]["kind"] in {"company_material", "manual_input"} and
                    sources[ref].get("provenance") != "derived_from_bid" for ref in fact["source_refs"])):
            verified.setdefault(field, fact["fact_id"])
    widths = {(m["row"], m["column"]): m["col_span"] for m in merges}
    spanning_labels = {(r, c): rows[m["row"]][m["column"]] for m in merges
                       for r in range(m["row"], m["row"] + m["row_span"])
                       for c in range(m["column"], m["column"] + m["col_span"])}
    fills = {}
    for r, row in enumerate(rows):
        for c, label in enumerate(row):
            field = bidder_profile_field(label)
            if _normal(label).rstrip("：:") == "姓名" and any(
                    bidder_profile_field(spanning_labels.get((r, k), row[k])) == "legal_representative"
                    for k in range(c)):
                field = "legal_representative"
            target = c + widths.get((r, c), 1)
            if (field in verified and (r, c) not in covered and target < len(row) and
                    (r, target) not in covered and whole_cell_slot(row[target])):
                if field == "legal_representative" and any(
                        re.sub(r"\s+", "", value).rstrip("：:") == "姓名" for value in row[target + 1:]):
                    continue
                fills[r, target] = verified[field]
    return fills


def _tender_form_grid_fills(rows, merges, covered, tender_facts, *, historical=False):
    from .bidder_form_slots import tender_form_field

    verified = {fact["label"]: fact["fact_id"] for fact in tender_facts
                if not historical or fact["label"] == "project_name"}
    spans = {(item["row"], item["column"]): item["col_span"] for item in merges}
    fills = {}
    for r, row in enumerate(rows):
        for c, label in enumerate(row):
            target = c + spans.get((r, c), 1)
            if (field := tender_form_field(label)) in verified and target < len(row) and (r, target) not in covered:
                value = row[target]
                if (r, c) not in covered and whole_cell_slot(value):
                    fills[r, target] = verified[field]
    return fills


def _table_mapping(ctx, block: dict, facts: list, sources: dict, source_roles: dict,
                   call_json, config: dict, *, protect_bid_terms: bool = False) -> tuple[dict, dict]:
    from .bidder_form_slots import bid_term_field

    rows, merges, covered = _raw_grid(block)
    blank = {(r, c) for r, row in enumerate(rows) for c, text in enumerate(row) if whole_cell_slot(text) and (r, c) not in covered}
    fills, reasons = {}, []
    bid_term_targets = set()
    for row, column in sorted(blank):
        labels = _adjacent_labels(rows, row, column)
        if not labels:
            record_decision("N3", "table_field_mapping", block["block_id"], "pending", "no_adjacent_source_label",
                            row=row, column=column, locator=block.get("locator"))
            continue
        lr, lc, label = labels[0]
        # A tender condition or past contract term is not today's bid promise.
        bid_term = protect_bid_terms and bid_term_field(label)
        if bid_term:
            bid_term_targets.add((row, column))
        matches = _label_facts(label, facts, sources, source_roles, require_project_input=bool(bid_term),
                               decision_subject=block["block_id"], row=row, column=column, label_row=lr, label_column=lc)
        # A row label followed by several empty cells has no deterministic
        # destination. The narrow mapping call must resolve that geometry.
        horizontal_blanks = [(r, c) for r, c in blank if r == row and c > lc] if lr == row else [(row, column)]
        if matches and len(horizontal_blanks) == 1 and (not bid_term or lr == row):
            fills[(row, column)] = matches[0]["fact_id"]
        if matches:
            record_decision("N3", "table_field_mapping", block["block_id"],
                            "mapped" if (row, column) in fills else "pending",
                            "unique_fact_and_unambiguous_anchor" if (row, column) in fills else
                            "ambiguous_horizontal_slot" if len(horizontal_blanks) != 1 else "bid_term_requires_same_row_label",
                            row=row, column=column, locator=block.get("locator"), fact_id=matches[0]["fact_id"],
                            label_row=lr, label_column=lc, source_refs=matches[0]["source_refs"])
    allowed = {}
    adopted_labels = set()
    for fact in facts:
        label_key = _canonical(fact["label"])
        matches = _label_facts(fact["label"], facts, sources, source_roles)
        if (not _MODEL_DENY.search(fact["label"]) and label_key not in adopted_labels and matches and
                any(label_key == _normal(group[0]) for group in _LABEL_GROUPS)):
            allowed[matches[0]["fact_id"]] = matches[0]
            adopted_labels.add(label_key)
    remaining = blank - set(fills) - bid_term_targets
    grid_hash = _hash({"rows": rows, "merges": merges, "column_widths": block.get("column_widths", [])})
    candidate_targets = [(r, c) for r, c in sorted(remaining)
                         if any(not _MODEL_DENY.search(label) and
                                any(_canonical(label) == _canonical(f["label"]) for f in allowed.values())
                                for _, _, label in _adjacent_labels(rows, r, c))]
    if candidate_targets and allowed and config.get("map_table_fields", True):
        payload = {"producer_version": MAPPING_VERSION, "grid_sha256": grid_hash, "rows": rows,
                   "merges": merges, "allowed_targets": [list(value) for value in candidate_targets],
                   "allowed_facts": [{"fact_id": key, "label": fact["label"]} for key, fact in allowed.items()],
                   "output_contract": _GridMapping.model_json_schema(),
                   "task_instructions": "仅标注空白目标格到允许fact_id，不输出值。label必须逐字来自同一行左侧或正上方原格，给出label坐标。不得改原表标签/行列/单位/合并，不标报价/人/签章/日期/银行等高风险格；不确定返回空fills。"}

        def validate(raw):
            try:
                result = _GridMapping.model_validate(raw).model_dump()
            except Exception as exc:
                raise PlanningError("TABLE_MAPPING_SCHEMA_INVALID") from exc
            _fail(result["grid_sha256"] != grid_hash, "TABLE_MAPPING_GRID_HASH_MISMATCH")
            targets = set()
            for fill in result["fills"]:
                target = (fill["row"], fill["column"])
                label_target = (fill["label_row"], fill["label_column"])
                _fail(target not in candidate_targets or target in targets or fill["fact_id"] not in allowed,
                      "TABLE_MAPPING_TARGET_INVALID")
                targets.add(target)
                labels = _adjacent_labels(rows, *target)
                _fail(not any((r, c) == label_target and text == fill["label"] for r, c, text in labels) or
                      _MODEL_DENY.search(fill["label"]) is not None or
                      _canonical(fill["label"]) != _canonical(allowed[fill["fact_id"]]["label"]) or
                      not _label_facts(fill["label"], facts, sources, source_roles), "TABLE_MAPPING_LABEL_INVALID")
            return result

        unit_id = _id("form-map-", [block["block_id"], grid_hash])

        def map_fields():
            store = getattr(getattr(ctx, "executor", None), "store", None)
            replay = getattr(store, "replay_form_mapping", None)
            try:
                if callable(replay):
                    recorded = replay(ctx, call_json, unit_id, payload, validate)
                    if recorded is not None:
                        return recorded
                return validate(call_json(ctx, "map_form_fields", unit_id, payload, validate))
            except (PlanningError, ProviderFailure) as exc:
                code = exc.code if isinstance(exc, PlanningError) else exc.error_code
                if code != "TABLE_MAPPING_LABEL_INVALID":
                    raise
                # A rejected suggestion provides no source authority for any
                # ambiguous slot. The original grid and deterministic fills survive.
                return {"grid_sha256": grid_hash, "fills": [], "validation_error_code": code}

        result = ctx.run_unit(unit_id, payload, map_fields)
        mapped = {(fill["row"], fill["column"]): fill["fact_id"] for fill in result["fills"]}
        for row, column in candidate_targets:
            fact_id = mapped.get((row, column))
            record_decision("N3", "table_field_model_mapping", block["block_id"], "mapped" if fact_id else "pending",
                            "source_validated_mapping" if fact_id else
                            result.get("validation_error_code", "no_validated_mapping_suggestion"), row=row, column=column,
                            mapping_unit_id=unit_id, fact_id=fact_id, grid_sha256=grid_hash)
        for fill in result["fills"]:
            fills[(fill["row"], fill["column"])] = fill["fact_id"]
        decision = {"unit_id": unit_id, "mapped_cell_count": len(result["fills"])}
        if result.get("validation_error_code"):
            decision.update(status="pending_manual", error_code=result["validation_error_code"],
                            pending_targets=[list(target) for target in candidate_targets])
        reasons.append(decision)
    elif candidate_targets:
        record_decision("N3", "table_field_model_mapping", block["block_id"], "skipped", "mapping_disabled",
                        target_cells=[list(target) for target in candidate_targets], grid_sha256=grid_hash)
    return fills, {"block_id": block["block_id"], "grid_sha256": grid_hash,
                   "blank_anchor_count": len(blank), "filled_count": len(fills), "mapping_units": reasons}


_RECORD_FIELDS = {
    "project": r"项目名称|工程名称|标的名称",
    "owner": r"(?:发包人|建设单位|业主|甲方|委托方)(?:名称)?",
    "location": r"(?:项目|工程)?(?:所在地|地点)",
    "price": r"合同(?:价格|金额|额)(?:人民币)?(?:万元|元)?",
    "period": r"(?:开工|竣工|完工|服务|合同)(?:日期|时间|期限)",
    "scope": r"工程质量|工程描述|项目概况|建设规模|履约评价",
    "position": r"项目经理|技术负责人|担任职务",
}
_RECORD_TITLE = re.compile(r"业绩|已完成|近年完成|在建|正在施工|新承接|类似项目|简历")
_TABLE_HEADER = re.compile(
    r"序号|编号|名称|项目|内容|规格|型号|单位|数量|单价|总价|金额|报价|费率|税率|"
    r"日期|时间|工期|地点|年份|要求|响应|偏差|页码|索引|备注|说明|类型|类别|"
    r"等级|分值|评分|标准|参数|指标|岗位|人员|专业|职称|证书|证明|材料|措施|"
    r"责任|联系人|方式|效果|阶段|周期|频次|比例|合计|工种"
)
_TABLE_DATA = re.compile(
    r"^(?:[（(]?\d+(?:\.\d+)?[）).、．]|(?:合计|小计|续表)(?:$|[：:]))"
    r"|^[-+￥¥]?\d+(?:[.,]\d+)*(?:%|元|万元|人|台|套|项|天|年|月|日)?$"
    r"|^\d{4}(?:年|[-/]\d{1,2})|[。；！？]|(?:有限公司|股份公司)$"
)


def _record_field(value):
    label = _normal(value)
    return next((key for key, pattern in _RECORD_FIELDS.items() if re.fullmatch(pattern, label)), None)


def _infer_table_header_rows(rows, merges, caption):
    """Infer only a leading label band; an unmarked continuation stays a data table."""
    if len(rows) < 2 or len(rows[0]) < 3:
        return 0
    covered = {(r, c) for merge in merges
               for r in range(merge["row"], merge["row"] + merge.get("row_span", 1))
               for c in range(merge["column"], merge["column"] + merge.get("col_span", 1))
               if (r, c) != (merge["row"], merge["column"])}

    def labels(index):
        return [value.strip() for c, value in enumerate(rows[index]) if (index, c) not in covered]

    first = labels(0)
    if len(first) < 2 or any(whole_cell_slot(value) or _TABLE_DATA.search(value) for value in first):
        return 0
    hits = sum(bool(_TABLE_HEADER.search(value) or _record_field(value)) for value in first)
    # A caption helps a terse band of labels, but cannot turn a data row into a header.
    if hits < 2 and not (hits == 1 and re.search(r"表$", _title_key(caption)) and
                        all(len(value) <= 8 for value in first)):
        return 0
    if any(len(value) > 28 for value in first):
        return 0
    span = max((merge.get("row_span", 1) for merge in merges if merge["row"] == 0), default=1)
    composite = False
    if span == 1 and len(rows) > 2:
        second = [value for value in labels(1) if value]
        horizontal = [merge for merge in merges if merge["row"] == 0 and merge.get("col_span", 1) > 1]
        grouped_labels = any(sum(bool(rows[1][c].strip()) for c in range(
            merge["column"], merge["column"] + merge["col_span"])) >= 2 for merge in horizontal)
        if grouped_labels and all(_TABLE_HEADER.search(value) or _record_field(value) for value in second):
            span = 2
            composite = True
    if span > min(10, len(rows) - 1) or any(
            any(whole_cell_slot(value) or len(value) > 28 or _TABLE_DATA.search(value)
                for value in labels(r) if value or not composite)
            for r in range(1, span)):
        return 0
    return span


def _table_header_rows(block, rows, merges, caption):
    header_rows = block.get("header_rows") or []
    _fail(any(type(i) is not int or i < 0 or i >= len(rows) for i in header_rows), "SOURCE_TABLE_HEADER_INVALID")
    if not header_rows:
        return _infer_table_header_rows(rows, merges, caption) if block.get("origin") == "native" else 0
    return next(i for i in range(len(rows) + 1) if i not in header_rows)


_COVER_TITLE = re.compile(r"(?:(?:投标|响应)文件(?:封面)?|封面)")
_SOURCE_REVIEW_TITLE = re.compile(
    r"(?:(?:投标|响应|评标|评审|开标)(?:纪律|程序)|(?:通用)?禁止情形|"
    r"(?:招标|采购)公告|(?:投标人|响应人|供应商)须知(?:前附表)?|"
    r"(?:否决|无效)(?:投标|响应)(?:情形|条款)|(?:本项目|本次(?:招标|采购))?不接受联合体(?:投标|响应|参加)?)"
)


def _cover_shape(title, content):
    if not content or any(
            block["kind"] != "paragraph" or block.get("read_disposition") for block in content):
        return False
    body = "\n".join(block["text"] for block in content)
    headings = [title, *[line for line in body.splitlines() if line.strip()][:2]]
    if not any(_COVER_TITLE.fullmatch(_title_key(line)) or
               re.fullmatch(r"[^。；！？]{1,30}(?:投标|响应)文件(?:封面)?", _title_key(line)) for line in headings):
        return False
    text = _normal(title + "\n" + body)
    return (bool(re.search(r"(?:项目|工程|采购)(?:名称|编号)|标段", text)) and
            bool(re.search(r"投标人|响应人|供应商", text)) and
            bool(re.search(r"法定代表人|授权代表|年月日|日期|盖章|盖单位章", text)))


def _recognize_prescribed_cover(formats, blocks, safe_skips):
    if any(chapter.get("source_role") == "prescribed_cover" for chapter in formats):
        return
    candidates = []
    navigation_titles = {"目录", "评审索引表", "评标索引表"}
    for chapter in formats:
        anchor = blocks[chapter["citation"]["block_id"]]
        members = list(dict.fromkeys([anchor["block_id"], *chapter["content_block_ids"]]))
        # Some extraction headings name the second line (the document title)
        # while the citation starts at the project caption. Use source order.
        source_title = anchor["text"]
        if chapter["title"] != source_title and (len(members) < 2 or
                _title_key(chapter["title"]) != _title_key(blocks[members[1]]["text"]) or
                not _COVER_TITLE.fullmatch(_title_key(chapter["title"]))):
            continue
        tail = []
        for index, key in enumerate(members[1:], 1):
            if (_normal(blocks[key]["text"]) in navigation_titles and
                    re.search(r"年\s*月\s*日|日期[：:]", blocks[members[index - 1]]["text"]) and
                    all(blocks[k]["kind"] == "paragraph" and (_normal(blocks[k]["text"]) in navigation_titles or
                        _response_heading(blocks[k]["text"]) and not has_fill_marker(blocks[k]["text"]))
                        for k in members[index:])):
                members, tail = members[:index], members[index:]
                break
        body = [blocks[key] for key in members[1:]]
        if (chapter["status"] != "prescribed" or not _cover_shape(source_title, body) or
                any(not block["text"].strip() or block["text"].strip() == source_title for block in body) or
                any(block["source_id"] != anchor["source_id"] for block in body)):
            continue
        # A cover is a single uninterrupted original template. Do not take a
        # partial selection or absorb a second format headed on the same page.
        try:
            citation = _citation({"source_id": anchor["source_id"], "block_id": anchor["block_id"],
                                  "locator": anchor["locator"], "block_ids": members}, blocks, safe_skips)
        except PlanningError:
            continue
        if citation["quote"] != "\n".join([source_title, *(block["text"] for block in body)]):
            continue
        candidates.append((chapter, members, citation, tail))
    if len(candidates) == 1:
        chapter, members, citation, tail = candidates[0]
        chapter.update(title=blocks[members[0]]["text"],
                       content_block_ids=[key for key in chapter["content_block_ids"] if key in members],
                       source_role="prescribed_cover", cover_source_proof={
            "rule": "contiguous_cover_template_v1", "citation": citation,
            "members": [{key: blocks[block_id][key] for key in ("block_id", "source_id", "locator")}
                        for block_id in members]})
        if tail:
            anchor = blocks[tail[0]]
            navigation_citation = _citation({key: anchor[key] for key in ("source_id", "block_id", "locator")}, blocks, safe_skips)
            formats.append({"format_id": _id("FMT-", [chapter["format_id"], tail]), "title": anchor["text"],
                            "level": 2, "citation": navigation_citation, "content_block_ids": tail,
                            "requirement_refs": [], "status": "prescribed", "source_role": "response_navigation"})


def _source_review_excerpt(group, zone_role=None):
    """Classify only source instructions with no response form or fillable content."""
    if not group or any(block["kind"] != "paragraph" or has_fill_marker(block["text"]) or
           re.search(r"(?:签[字章名署]|盖章|用印|项目名称|投标人|响应人)\s*[：:]$|"
                     r"[（(](?:签字|签章|盖章|盖单位章)[）)]", block["text"].strip())
           for block in group):
        return False
    first = _title_key(re.split(r"[：:。\n]", group[0]["text"], maxsplit=1)[0])
    return bool(_SOURCE_REVIEW_TITLE.fullmatch(first) or
                (zone_role in {"notice_or_bidder_info", "evaluation_scoring"} and
                 not re.search(r"(?:表|函|书|声明|证明|承诺)$", first)))


def _response_heading(text, *, has_table=False):
    """Use the printed title and its numbering when laying out the response."""
    from .document_map import _CHAPTER, _MODAL, _NUMBER, _bare_title

    title = text.strip()
    bare = _bare_title(title)
    if not 0 < len(bare) <= 50 or _MODAL.match(bare) or re.search(r"[。；！？\n：:]", bare):
        return None
    number = _NUMBER.match(title)
    if _CHAPTER.match(title) or re.match(r"^[一二三四五六七八九十]+[、.．]", title):
        return title, 1
    if number:
        return title, min(3, len(re.split(r"[.．]", number[1])) + 1) if number[1] else 2
    if re.match(r"^附表[一二三四五六七八九十\d]", title):
        return title, 2
    if re.search(r"(?:表|函|承诺书|委托书|方案|证明|清单)$", bare):
        return title, 2 if has_table else None
    return None


def _split_review_groups(groups, blocks):
    for keys in groups:
        start = 0
        for index, key in enumerate(keys[1:], 1):
            block = blocks[key]
            if block["kind"] != "paragraph":
                continue
            heading = _response_heading(block["text"])
            bare = _title_key(block["text"]).rstrip("。")
            if _SOURCE_REVIEW_TITLE.fullmatch(bare) or _COVER_TITLE.fullmatch(bare) or (
                    heading and (heading[1] == 1 or re.search(r"(?:表|书|函|方案|材料|证明)$", bare))):
                yield keys[start:index]
                start = index
        yield keys[start:]


def _guard_historical_table_fills(block, blocks, fills, fact_map, manifest, *, section_heading=None):
    """A generic project or bidder identity cannot identify a historical record."""
    rows, merges, covered = _raw_grid(block)
    prior = [b for b in blocks.values() if b["source_id"] == block["source_id"] and
             b.get("unit_id") == block.get("unit_id") and b.get("page") == block.get("page") and
             b.get("ordinal", -1) < block.get("ordinal", -1)]
    caption = max(prior, key=lambda b: b["ordinal"]) if prior else None
    caption = next((item for item in (caption, section_heading) if item and
                    item["kind"] == "paragraph" and item["source_id"] == block["source_id"] and
                    item.get("origin") == block.get("origin") and block.get("origin") in {"native", "ocr"} and
                    item["ordinal"] < block["ordinal"] and _RECORD_TITLE.search(_title_key(item["text"])) and
                    (item is section_heading or ("表" in item["text"] or _heading_level(item["text"]) is not None)) and
                    not re.search(r"[。；！？]", item["text"])), None)
    fields = [[_record_field(value) for value in row] for row in rows]
    targets = {}
    if caption:
        # Explicit headers may span more than one row, including source merges.
        header_count = max(1, _table_header_rows(block, rows, merges, caption["text"]))
        columns = {c: field for row in fields[:header_count] for c, field in enumerate(row) if field}
        if "project" in columns.values() and len(set(columns.values())) >= 3:
            targets.update({(r, c): field for r in range(header_count, len(rows)) for c, field in columns.items()})
        else:
            spans = {(merge["row"], merge["column"]): merge.get("col_span", 1) for merge in merges}
            pairs = {(r, c + spans.get((r, c), 1)): field
                     for r, row in enumerate(fields) for c, field in enumerate(row)
                     if field and c + spans.get((r, c), 1) < len(row) and
                     (r, c + spans.get((r, c), 1)) not in covered and
                     (not row[c + spans.get((r, c), 1)] or not fields[r][c + spans.get((r, c), 1)])}
            if "project" in pairs.values() and len(set(pairs.values())) >= 3:
                targets = pairs
    historical = bool(targets)
    report = {"rule": "source_historical_project_row_v1", "block_id": block["block_id"],
              "source_id": block["source_id"], "locator": block["locator"],
              "source_file_sha256": next(s["sha256"] for s in manifest["sources"] if s["source_id"] == block["source_id"]),
              "source_grid_sha256": _hash(rows), "scope": "historical_performance" if historical else "not_proven_historical",
              "source_caption": ({**{key: caption[key] for key in
                  ("block_id", "source_id", "unit_id", "page", "ordinal", "locator", "text")},
                  "text_sha256": hashlib.sha256(caption["text"].encode()).hexdigest()} if historical else None),
              "blocked": [], "original_filled_count": len(fills), "retained_filled_count": len(fills)}
    kept = dict(fills)
    if historical:
        for (row, column), fact_id in fills.items():
            fact = fact_map[fact_id]
            field = targets.get((row, column))
            company = manifest.get("company", {}).get("name")
            project_fill = field == "project" and (_canonical(fact["label"]) in {"项目名称", "project_name"} or
                                                   fact["value"] == manifest["project"]["name"])
            owner_fill = field == "owner" and (_canonical(fact["label"]) in {"投标人名称", "purchaser_name"} or
                                               bool(company and fact["value"] == company))
            if not (project_fill or owner_fill):
                continue
            # Atomic fact labels have no historical row/tuple binding. Retain
            # source-printed history, but never turn a current identity (or an
            # otherwise unbound name) into the first past-performance record.
            del kept[(row, column)]
            report["blocked"].append({"row": row, "column": column, "fact": copy.deepcopy(fact),
                "is_current_project_identity": fact["value"] == manifest["project"]["name"],
                "reason": ("historical_row_requires_explicit_source_bound_record_not_generic_project_identity"
                           if project_fill else "historical_owner_requires_explicit_source_bound_record_not_bidder_identity")})
    report["retained_filled_count"] = len(kept)
    return kept, report


def _reference(requirement: dict, blocks: dict, units: dict, sources: dict) -> dict | None:
    keywords = requirement.get("reference_keywords", [])
    if not keywords:
        return None
    candidates = []
    for block in blocks.values():
        if units[block["unit_id"]]["role"] != "reference_bid" or units[block["unit_id"]].get("coverage", {}).get("status") != "read":
            continue
        text = block.get("text", "")
        hits = [word for word in keywords if word in text]
        # A reference method must have specific lexical applicability and must
        # not introduce old corporate/project facts into the writing context.
        if (not hits or (max(map(len, hits)) < 4 and len(hits) < 2) or block["kind"] != "paragraph" or
                len(text) > 3500 or not re.search(r"检查|检测|记录|测量|复测|流程|方法|巡检|交付|隔离|许可", text) or
                re.search(r"我公司|本公司|有限公司|责任公司|业绩|合同金额|报价|身份证|开户|项目名称|已配备|现有|拥有|成立于|\d{3,}", text)):
            continue
        candidates.append((len(hits), -block["ordinal"], block, hits))
    if not candidates:
        return None
    _, _, block, hits = max(candidates, key=lambda value: value[:2])
    text = block["text"]
    return {"reference_id": _id("REF-", [block["source_id"], block["locator"], text]),
            "source_id": block["source_id"], "locator": block["locator"], "text": text,
            "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "applicability": "仅适用原文关键词：" + "、".join(hits) + "；作为拟实施方法参考，不证明公司既有事实。",
            "retained_points": hits, "excluded_points": ["历史项目、公司、人员、业绩和设备事实", "旧报价、旧日期和未经本次要求授权的服务承诺"]}


def _writing_instruction_only(text: str) -> bool:
    """Recognize whole drafting instructions, never a mixed fixed declaration."""
    return re.fullmatch(
        r"[（(]?\s*(?:注[：:]\s*)?(?:响应人|投标人|供应商)?\s*(?:可以|可|应当|应|须|需)?\s*"
        r"(?:本(?:项目)?的?)?(?:(?:技术|服务|施工|实施|设计)?方案)?\s*"
        r"(?:自行编(?:写|制)(?:技术方案|方案)?|自拟(?:格式|方案)|格式自拟|自定义格式|自定格式)"
        r"(?:[，,]\s*根据[^。；;！？!?\n]{1,120}(?:要求|规定)编(?:写|制))?\s*[）)]?[。.]?",
        text.strip()) is not None


def _signable_drafting_instruction_only(text: str) -> bool:
    """A whole drafting/signing instruction is not a bidder declaration."""
    return re.fullmatch(
        r"[（(]?\s*(?:格式自拟|格式自定|自定格式|自拟格式)[，,]\s*"
        r"(?:要求|须有|应有|须|应)(?:响应人|投标人|供应商)?"
        r"(?:法定代表人|法人代表)(?:或授权代表)?(?:签字|签署)并加盖(?:单位)?公章"
        r"\s*[）)]?[。.]?", text.strip()) is not None


_SOURCE_LINE = re.compile(r"^pdf/page\[(\d+)\]/line\[(\d+)\]$")
_SOURCE_ITEM = re.compile(r"^(?:[（(]\d+[）)]|[①②③④⑤⑥⑦⑧⑨⑩])")


def _native_source_line(block: dict) -> bool:
    match = _SOURCE_LINE.fullmatch(block.get("locator", ""))
    return bool(match and block.get("kind") == "paragraph" and block.get("origin") == "native" and
                not block.get("read_disposition") and block.get("page") == int(match[1]) and
                "\n" not in block.get("text", "") and "\r" not in block.get("text", ""))


def _native_source_span(values: list[dict]) -> bool:
    if not values or not all(_native_source_line(value) for value in values):
        return False
    first = values[0]
    if any(value.get("unit_id") != first.get("unit_id") or value["source_id"] != first["source_id"]
           for value in values):
        return False
    numbers = [int(_SOURCE_LINE.fullmatch(value["locator"])[2]) for value in values]
    ordinals = [value["ordinal"] for value in values]
    return (numbers == list(range(numbers[0], numbers[0] + len(values))) and
            ordinals == list(range(ordinals[0], ordinals[0] + len(values))))


def _format_source_roles(document: dict, body: list[dict]) -> dict:
    """Prove a small set of auxiliary roles from N1, never from model labels.

    Unsupported prelude shapes keep the existing unresolved-format behavior.
    Roles account for source; they neither create requirements nor prove delivery.
    """
    if document.get("format") != "pdf":
        return {}
    roles = {}
    by_id = {value["block_id"]: value for value in body}

    def assign(values, role, *, scope=(), container=(), **extra):
        def identities(items):
            return [{key: value.get(key) for key in ("block_id", "locator", "ordinal", "page", "unit_id")} |
                    {"text_sha256": hashlib.sha256(value["text"].encode()).hexdigest()} for value in items]
        proof = {"rule": "native_format_source_role_v1", "source_id": document["source_id"],
                 "source_sha256": document["sha256"], "role": role,
                 "members": identities(values), "scope_members": identities([by_id[key] for key in scope]),
                 "container_members": identities(container), "scope_block_ids": list(scope)}
        for value in values:
            roles[value["block_id"]] = {"source_role": role, "role_proof": proof,
                "role_proof_sha256": _hash(proof), "scope_block_ids": list(scope), **extra}

    starts = [i for i, value in enumerate(body) if _chapter_boundary(value) and
              re.search(r"(?:投标|响应|报价).{0,18}(?:格式|组成)", value["text"])]
    for start in starts:
        end = next((i for i in range(start + 1, len(body)) if _chapter_boundary(body[i])), len(body))
        assign([body[start]], "format_region_boundary")
        for i in range(start + 1, end):
            value = body[i]
            if not _native_source_line(value):
                continue
            text = value["text"].strip()
            page = [item for item in body[i:end] if item["unit_id"] == value["unit_id"]]
            if re.fullmatch(r"目\s*录", text):
                entries = [re.fullmatch(r"([1-9]\d*)[.．、]\s*([^。；;！？!?\n]{2,60})", item["text"].strip())
                           if _native_source_line(item) and not has_fill_marker(item["text"]) else None
                           for item in page[1:]]
                if (_native_source_span(page) and len(entries) >= 2 and all(entries) and
                        [int(item[1]) for item in entries] == list(range(1, len(entries) + 1)) and
                        not any(re.search(r"(?<!响)应|需|须|必须|不得|禁止|不可|签字|盖章", item[2]) for item in entries)):
                    assign(page, "source_contents")
            elif re.fullmatch(r"(?:投标|响应)文件(?:封面)?", text):
                joined = "\n".join(item["text"] for item in page)
                if (3 <= len(page) <= 8 and _native_source_span(page) and
                        re.search(r"(?:项目|采购|招标)(?:名称|编号)[：:]", joined) and
                        re.search(r"签字|盖章|盖单位章", joined) and re.search(r"年\s*月\s*日|日期[：:]", joined)):
                    assign(page, "prescribed_cover")
            match = re.match(r"^([1-9]\d*)[.．、].{0,24}(?:文件|材料)的?组成[，,：:]", text)
            if not match or not re.search(r"包含|包括", text):
                continue
            following = next((j for j in range(i + 1, end) if re.match(
                rf"^{int(match[1]) + 1}[.．、]", body[j]["text"].strip())), None)
            if following is None:
                continue
            span = body[i:following + 1]
            if not _native_source_span(span):
                continue
            assign([value], "preparation_scope", container=span)
            scope, outer_scope, leaf = [], [], []
            condition_number, condition_unknown = 0, False

            def finish():
                if leaf:
                    assign(leaf, "preparation_instruction", scope=scope, container=span,
                           instruction_block_ids=[item["block_id"] for item in leaf],
                           scope_ambiguous=condition_unknown or bool(scope and not _SOURCE_ITEM.match(leaf[0]["text"].strip())))
                    leaf.clear()

            for item in body[i + 1:following]:
                item_text = item["text"].strip()
                group = re.fullmatch(r"[A-Z][.．、].{1,60}(?:包含|包括)[：:]", item_text)
                condition = re.fullmatch(r"[（(](\d+)[）)].{1,40}适用", item_text)
                if group or condition:
                    finish()
                    if group:
                        outer_scope = [item["block_id"]] if re.search(r"不|不得|禁止|仅", item_text) else []
                        scope, condition_number, condition_unknown = list(outer_scope), 0, False
                    else:
                        number = int(condition[1])
                        condition_unknown = condition_unknown or number != condition_number + 1
                        condition_number = number
                        scope = [*outer_scope, item["block_id"]]
                    assign([item], "preparation_scope", scope=scope, container=span)
                else:
                    if _SOURCE_ITEM.match(item_text) or (leaf and re.search(r"[。；;]$", leaf[-1]["text"].strip())):
                        finish()
                    leaf.append(item)
            finish()
            tail = body[following]
            if re.fullmatch(r"\d+[.．、].{0,30}格式[（(]未提供格式[^。；;]{1,100}自定义格式[）)]", tail["text"].strip()):
                assign([tail], "preparation_instruction", container=span, instruction_block_ids=[tail["block_id"]])
    return roles


def _numbered_child_context(role: dict, requirement: dict, blocks: dict, *, safe_skips=None) -> dict | None:
    """Derive only two supported operators for a proved native circled child."""
    ids = role["instruction_block_ids"]
    if (role.get("scope_ambiguous") or not role.get("scope_block_ids") or
            requirement["category"] != "technical" or requirement["response_mode"] == "procedure" or
            not re.match(r"^[①②③④⑤⑥⑦⑧⑨⑩]", blocks[ids[0]]["text"].strip()) or
            len(requirement.get("citations", [])) != 1):
        return None
    proof = role["role_proof"]
    container = [blocks[member["block_id"]] for member in proof["container_members"]]
    if not _native_source_span(container):
        return None
    parents = [blocks[key] for key in role["scope_block_ids"]]
    operators = [source_context_operator(parent["text"]) for parent in parents]
    if (None in operators or len(set(operators)) != len(operators) or
            max(parent["ordinal"] for parent in parents) >= blocks[ids[0]]["ordinal"]):
        return None
    prefix = [value for value in container if max(parent["ordinal"] for parent in parents) < value["ordinal"] <= blocks[ids[0]]["ordinal"]]
    markers = ["①②③④⑤⑥⑦⑧⑨⑩".index(value["text"].strip()[0]) + 1 for value in prefix
               if re.match(r"^[①②③④⑤⑥⑦⑧⑨⑩]", value["text"].strip())]
    if markers != list(range(1, len(markers) + 1)):
        return None
    for index, value in enumerate(prefix):
        if not re.match(r"^[①②③④⑤⑥⑦⑧⑨⑩]", value["text"].strip()) and (
                _SOURCE_ITEM.match(value["text"].strip()) or _heading_level(value["text"].strip()) is not None or
                index and re.search(r"[。；;]$", prefix[index - 1]["text"].strip())):
            return None
    citation = requirement["citations"][0]
    if citation.get("clause_id") or citation.get("table_row_id"):
        return None
    selected = citation.get("block_ids") or [citation["block_id"]]
    if not set(ids) <= set(selected) or set(selected) - set([*ids, *role["scope_block_ids"]]):
        return None
    checked = _citation(_wire_citation(citation), blocks, _source_safe_skips(blocks) if safe_skips is None else safe_skips)
    if (checked["quote"] != requirement["text"] or checked["start"] != 0 or
            checked["end"] != len("\n".join(blocks[key]["text"] for key in selected))):
        return None
    return {"rule": "native_numbered_child_context_v1", "source_id": proof["source_id"],
            "source_sha256": proof["source_sha256"], "requirement_id": requirement["requirement_id"],
            "requirement_quote_sha256": hashlib.sha256(requirement["text"].encode()).hexdigest(),
            "scope_members": copy.deepcopy(proof["scope_members"]),
            "container_members": copy.deepcopy(proof["container_members"]),
            "child_members": copy.deepcopy(proof["members"]),
            "selected_members": [{key: blocks[block_id].get(key) for key in
                                  ("block_id", "locator", "ordinal", "page", "unit_id")} |
                                 {"text_sha256": hashlib.sha256(blocks[block_id]["text"].encode()).hexdigest()}
                                 for block_id in selected]}


def _instruction_requirements(role: dict, extracted: dict, blocks: dict, *, safe_skips=None) -> tuple[list, list]:
    ids = role["instruction_block_ids"]
    text = "\n".join(blocks[key]["text"] for key in ids)
    matches = [item for item in extracted.get("requirements", []) if any(
        set(ids) <= set(citation.get("block_ids") or [citation["block_id"]]) for citation in item["citations"])]
    # These closed administrative sentences can have a deterministic N3
    # handler. They do not repair or rewrite the semantic N2 candidates.
    rule = preparation_rule(text) if not role.get("scope_ambiguous") else None
    derived = None
    if rule and not matches:
        first = blocks[ids[0]]
        citation = _citation({**{key: first[key] for key in ("source_id", "block_id", "locator")},
                              "block_ids": ids}, blocks, _source_safe_skips(blocks) if safe_skips is None else safe_skips)
        derived = {"requirement_id": _id("R-PREP-", [role["role_proof_sha256"], rule]),
            "text": text, "citations": [citation], "response_mode": "procedure",
            "category": "commercial" if "商务类" in text else "procedure",
            "mandatory": rule != "unsupplied_format_permission", "confidence": "high",
            "format_status": "not_prescribed", "format_title": None,
            "required_fact_labels": [], "attachment_keywords": [], "reference_keywords": [], "window_ids": []}
        matches = [derived]
    pure_manual = bool(matches and manual_signing_submission(text) and
        any(item["response_mode"] == "procedure" for item in matches) and all(
        item["category"] == "procedure" and item["response_mode"] in {"procedure", "fixed_text"} and item["text"] == text and
        (item["response_mode"] == "procedure" or _title_key(item.get("format_title") or "") in {"响应文件", "投标文件"}) and
        all((citation.get("block_ids") or [citation["block_id"]]) == ids for citation in item["citations"])
        for item in matches))
    errors = []
    if not matches:
        errors.append("unmapped_preparation_instruction")
    if role.get("scope_ambiguous") and not pure_manual:
        errors.append("preparation_instruction_scope_ambiguous")
    expected = []
    for pattern, modes in ((r"方案", {"writing"}), (r"授权书|承诺", {"fixed_text"}),
                           (r"报价表|偏离表", {"table"}), (r"证明|证书|执照", {"attachment"})):
        if re.search(pattern, text):
            expected.append(modes)
    compilation = proof_compilation(text)
    multiple = bool(re.search(r"清单|汇总", text) and re.search(r"证明|证据", text)) and not compilation
    if multiple and "清单" in text:
        expected.append({"table", "factual_response"})
    allowed = set().union(*expected) if expected else None
    if multiple and allowed is not None:
        allowed |= {"table", "factual_response"}
    substantive = re.search(r"方案|授权书|报价表|证明|证书|执照|业绩|承诺|偏离表|资料|材料", text)
    valid = [item for item in matches if (allowed is None or item["response_mode"] in allowed) and
             (item["response_mode"] != "procedure" or not substantive or rule)]
    if rule:
        allowed_rule_modes = {"procedure", "attachment"} if rule == "additional_materials_review" else {"procedure"}
        valid = [item for item in valid if item["response_mode"] in allowed_rule_modes and item["text"] == text]
    if pure_manual:
        # A separately retained fixed-cover candidate does not remove the
        # identical manual action or prove the preceding conditional scope.
        valid = [item for item in valid if item["response_mode"] == "procedure"]
    if matches and (not valid or any(not modes & {item["response_mode"] for item in valid} for modes in expected)):
        errors.append("preparation_instruction_response_role_invalid")
    if multiple:
        modes = {item["response_mode"] for item in valid}
        if "attachment" not in modes or not modes & {"table", "factual_response"}:
            errors.append("preparation_instruction_component_unmapped" if "清单" in text else
                          "preparation_instruction_summary_unproved")
    results = []
    for item in valid:
        result = {"requirement_id": item["requirement_id"], "response_mode": item["response_mode"]}
        if rule and item["response_mode"] == "procedure" or pure_manual:
            result.update(source_rule=rule or "manual_signing_submission", source_scope_status=(
                "unresolved" if role.get("scope_ambiguous") else "not_checked") if role.get("scope_block_ids") else "not_applicable",
                source_scope_block_ids=list(role.get("scope_block_ids", [])), source_role_proof=copy.deepcopy(role["role_proof"]),
                source_role_proof_sha256=role["role_proof_sha256"])
            if derived:
                result["derived_requirement"] = derived
        elif role.get("scope_block_ids"):
            derivation = _numbered_child_context(role, item, blocks, safe_skips=safe_skips)
            if derivation:
                result["source_context_derivation"] = derivation
            else:
                errors.append("preparation_instruction_scope_unproved")
        if compilation:
            result["proof_compilation"] = True
        results.append(result)
    return results, errors


def _instruction_placements(ledger, sections, attachments, actions, issues):
    """Validate actual handlers after assembly, not just matching source IDs."""
    results, errors, seen = [], [], set()
    for row in ledger:
        for item in row.get("instruction_requirements", []):
            rid, mode = item["requirement_id"], item["response_mode"]
            if (rid, mode) in seen:
                continue
            seen.add((rid, mode))
            pending = [issue["issue_id"] for issue in issues if rid in issue["requirement_refs"]]
            owners = [section for section in sections if rid in section["requirement_refs"]]
            if mode == "procedure":
                selected_actions = [action for action in actions if rid in action["requirement_refs"]]
                handled = bool(selected_actions) and all(action.get("source_scope_status", "not_applicable") ==
                    item.get("source_scope_status", "not_applicable") for action in selected_actions)
            elif mode == "writing":
                handled = any(rid in task["requirement_refs"] for section in owners for task in section["writing_tasks"])
            elif mode == "attachment":
                handled = bool(pending) or any(rid in value["requirement_refs"] for value in attachments)
                if item.get("proof_compilation"):
                    handled = any(rid in value["requirement_refs"] for value in attachments) or any(
                        rid in value["requirement_refs"] and value.get("severity", "missing") == "missing" for value in issues)
            else:
                field = {"table": "table_refs", "fixed_text": "fixed_content", "factual_response": "fact_refs"}[mode]
                handled = bool(pending) or any(section[field] for section in owners)
            result = {"requirement_id": rid, "response_mode": mode,
                            "status": "mapped_with_issue" if pending else "mapped_pending" if handled else "unresolved",
                            "issue_refs": pending}
            if item.get("source_rule"):
                result.update(source_rule=item["source_rule"], source_scope_status=item["source_scope_status"],
                              satisfaction_status="not_determined")
            if item.get("proof_compilation"):
                result.update(proof_compilation_status="pending_review", satisfaction_status="not_determined",
                              attachment_refs=[value["attachment_id"] for value in attachments if rid in value["requirement_refs"]])
            results.append(result)
            if not handled:
                errors.append({"reason": "preparation_instruction_handler_missing", "requirement_id": rid})
    return results, errors


_CONTENTS_ROLES = {"document_contents_heading", "document_contents_entry"}


def _format_body(document, blocks, footer_skips):
    return sorted((block for key, block in blocks.items() if block["source_id"] == document["source_id"]
                   and key not in footer_skips and not re.search(r"(?:^|/)(?:header|footer)\d*\.xml", block["locator"])),
                  key=lambda block: block["ordinal"])


def _source_format_additions(extracted, blocks, documents, formats, *, navigation_by_source=None, safe_skips=None):
    """Recover only source-proven outer sections, never invent a response body.

    A complete N2 requirement must already quote the native source. The two
    accepted forms are a bounded self-drafting instruction and the existing
    independently proved qualification-material family. Unknown headings,
    images, partial reading and arbitrary unextracted forms still fail.
    """
    from .material_heading_sources import _family, _PARENT
    additions = []
    existing = {f["citation"]["block_id"] for f in formats}
    skips = _source_safe_skips(blocks) if safe_skips is None else safe_skips
    for doc in documents:
        if doc.get("format") != "pdf" or any(
                u.get("coverage", {}).get("status") not in {"read", "empty"} or
                u.get("coverage", {}).get("unread_objects") or u.get("coverage", {}).get("unmapped_glyphs") or
                u.get("coverage", {}).get("error_code") for u in doc["units"]):
            continue
        body = _format_body(doc, blocks, skips)
        units = {u["unit_id"]: u for u in doc["units"]}
        roles = _format_source_roles(doc, body)
        navigation = (navigation_by_source[doc["source_id"]] if navigation_by_source is not None else
                      discover_format_navigation(doc, body, format_chapters=formats, requirements=extracted["requirements"],
                                                 footer_block_ids=skips))
        for index, heading in enumerate(body):
            if heading["block_id"] in existing or heading["block_id"] in navigation or not _native_source_line(heading):
                continue
            ancestors = [b for b in body[:index] if _chapter_boundary(b) and b["block_id"] not in navigation]
            if (not ancestors or not re.search(r"(?:投标|响应|报价).{0,18}(?:格式|组成)", ancestors[-1]["text"]) or
                    heading["block_id"] in roles or not re.match(r"^[1-9]\d*(?:[.、．]|\s)\s*[^\d]", heading["text"])):
                continue
            stop = next((i for i in range(index + 1, len(body)) if _chapter_boundary(body[i]) or
                         re.match(r"^[1-9]\d*(?:[.、．]|\s)\s*[^\d]", body[i]["text"])), len(body))
            members, kind, extra = [], None, {}
            span = body[index:stop]
            if (len(span) == 2 and _native_source_span(span) and
                    (_signable_drafting_instruction_only(span[1]["text"]) or
                     _writing_instruction_only(span[1]["text"]) and re.search(r"技术|服务|施工|实施|设计|方案", heading["text"]))):
                members, kind = span, "native_self_drafting_section"
            match = _PARENT.fullmatch(heading["text"])
            if match and (family := _family(body, index, match, units, doc["source_id"])):
                first_anchor = next((i for i in range(index + 1, stop) if body[i]["block_id"] in existing), None)
                if first_anchor is not None:
                    members, kind = body[index:first_anchor], "native_material_family_prefix"
                    extra = {"reference_text": family["reference"], "reference_resolution": "not_determined",
                             "sibling_block_ids": [b["block_id"] for b, _ in family["siblings"]]}
            if not kind or not _native_source_span(members):
                continue
            # Require a complete selected source span, not title similarity.
            member_ids = {b["block_id"] for b in members}
            matches = [r for r in extracted["requirements"] if any(
                set(c.get("block_ids") or [c["block_id"]]) <= member_ids and
                heading["block_id"] in (c.get("block_ids") or [c["block_id"]]) for c in r["citations"])]
            if not matches:
                continue
            covered = set()
            for requirement in matches:
                for citation in requirement["citations"]:
                    checked = _citation(_wire_citation(citation), blocks, skips)
                    if checked["quote"] == requirement["text"] and checked["start"] == 0:
                        covered.update(checked.get("block_ids") or [checked["block_id"]])
            required = member_ids if kind == "native_self_drafting_section" else {family["parent"]["block_id"], family["note"]["block_id"]}
            if not required <= covered:
                continue
            proof = {"rule": "native_source_format_addition_v1", "kind": kind, "source_id": doc["source_id"],
                     "source_sha256": doc["sha256"], "region_heading_id": ancestors[-1]["block_id"],
                     "members": [{k:b[k] for k in ("block_id", "locator", "ordinal", "unit_id")} |
                                 {"text_sha256": hashlib.sha256(b["text"].encode()).hexdigest()} for b in members], **extra}
            citation = _citation({k:heading[k] for k in ("source_id", "block_id", "locator")}, blocks, skips)
            refs = [r["requirement_id"] for r in matches]
            additions.append({"format_id": _id("FMT-SOURCE-", proof), "title": heading["text"], "level": 1,
                "status": "prescribed", "citation": citation, "content_block_ids": [b["block_id"] for b in members],
                "requirement_refs": refs, "source_derivation": proof, "source_derivation_sha256": _hash(proof)})
    return additions


def _fixed_native_table_notes(body, anchors):
    """Recognize numbered explanatory notes immediately following a prescribed native table."""
    result = {}
    numbered = re.compile(r"^(\d{1,3})([.．、])\s*(?!\d)(\S.*)$")
    for index, start in enumerate(body):
        anchor = anchors.get(start["block_id"])
        if not anchor or anchor["status"] != "prescribed" or not anchor["title"].endswith("表"):
            continue
        if index + 2 >= len(body):
            continue
        table, opening = body[index + 1:index + 3]
        introduction = re.fullmatch(r"注[：:]\s*(.+)", opening["text"].strip())
        first_item = numbered.fullmatch(introduction[1]) if introduction else None
        frame = start.get("source_id"), start.get("page")

        def native(block, kind):
            return (frame[1] is not None and (block.get("source_id"), block.get("page")) == frame and
                    block["kind"] == kind and block.get("origin") == "native" and
                    not block.get("read_disposition") and bool(block.get("bbox")))

        if (not native(start, "paragraph") or not native(table, "table") or not native(opening, "paragraph") or
                not first_item or first_item[1] != "1" or opening["block_id"] in anchors or
                not -1 <= opening["bbox"][1] - table["bbox"][3] <= 16):
            continue
        marker, number, previous = first_item[2], 1, opening
        for position in range(index + 3, len(body)):
            block = body[position]
            if (not native(block, "paragraph") or block["block_id"] in anchors or
                    abs(block["bbox"][0] - opening["bbox"][0]) > 1 or
                    not 0 < block["bbox"][1] - previous["bbox"][1] <= 30):
                break
            text = block["text"].strip()
            level = _heading_level(text)
            item = numbered.fullmatch(text)
            if item:
                if int(item[1]) != number + 1 or item[2] != marker:
                    break
                if level is not None:
                    following = body[position + 1] if position + 1 < len(body) else {}
                    if (not re.search(r"[，,]", item[3]) or
                            re.search(r"(?:表|函|书|资料|材料|方案|声明|承诺|证明|清单|目录)$", item[3]) or
                            not following or not native(following, "paragraph") or
                            following["block_id"] in anchors or
                            abs(following["bbox"][0] - opening["bbox"][0]) > 1 or
                            not 0 < following["bbox"][1] - block["bbox"][1] <= 30 or
                            numbered.match(following["text"].strip()) or
                            _heading_level(following["text"]) is not None or
                            not re.search(r"[。；]$", following["text"].strip())):
                        break
                    proof = {"rule": "fixed_native_table_numbered_notes_v1",
                             "anchor_block_id": start["block_id"], "table_block_id": table["block_id"],
                             "introducer_block_id": opening["block_id"], "previous_block_id": previous["block_id"],
                             "continuation_block_id": following["block_id"], "item_number": int(item[1]),
                             "number_marker": marker, "original_heading_level": level,
                             "text_sha256": hashlib.sha256(block["text"].encode()).hexdigest()}
                    result[block["block_id"]] = {**proof, "proof_sha256": _hash(proof)}
                number = int(item[1])
            elif level is not None:
                break
            previous = block
    return result


def _format_plan(extracted: dict, blocks: dict, documents: list, *, certified_sources=False,
                 safe_skips=None, allow_readable_cover_review=False) -> tuple[list, list, list]:
    """Account for whole structural format regions, including window continuations.

    A grounded chapter anchor is necessary. Unclaimed non-heading continuation
    blocks can be attached deterministically inside that chapter's source
    boundary; unknown headings and images never disappear into free writing.
    """
    formats = copy.deepcopy(extracted.get("format_chapters", []))
    format_blocks = {key: block for key, block in blocks.items() if not block.get("illustration_source_use")}
    readable_review = bool(extracted.get("window_config", {}).get("readable_source_review"))
    footer_skips = (_source_safe_skips(blocks, documents, readable_source_review=readable_review)
                    if safe_skips is None else safe_skips)
    bodies = {doc["source_id"]: _format_body(doc, format_blocks, footer_skips) for doc in documents}
    navigation_by_source = {doc["source_id"]: discover_format_navigation(
        doc, bodies[doc["source_id"]], format_chapters=formats, requirements=extracted["requirements"],
        footer_block_ids=footer_skips) for doc in documents}
    formats.extend(_source_format_additions(extracted, format_blocks, documents, formats,
                                           navigation_by_source=navigation_by_source, safe_skips=footer_skips))
    ledger, errors = list(footer_skips.values()), []
    ledger.extend({"source_id": block["source_id"], "block_id": key, "locator": block["locator"],
                   "kind": block["kind"], "status": "illustration_source", "format_id": None,
                   "illustration_source_use": block["illustration_source_use"]}
                  for key, block in blocks.items() if key not in format_blocks)
    anchors = {chapter["citation"]["block_id"]: chapter for chapter in formats}
    for anchor in set(anchors) & set(footer_skips):
        errors.append({"reason": "format_anchor_is_page_footer", "block_id": anchor})
    for document in documents:
        body = bodies[document["source_id"]]
        positions = {block["block_id"]: i for i, block in enumerate(body)}
        source_roles = _format_source_roles(document, body)
        navigation = navigation_by_source[document["source_id"]]
        contents_ids = {key for key, role in navigation.items() if role["source_role"] in _CONTENTS_ROLES}
        for key, route in navigation.items():
            previous = source_roles.get(key)
            if previous and previous["source_role"] not in {"source_contents", "format_region_boundary"}:
                errors.append({"reason": "source_role_conflict", "block_id": key,
                               "source_role": previous["source_role"], "navigation_role": route["source_role"]})
            else:
                source_roles[key] = route
        cover_regions = []
        reviewed_regions = {}
        reviewed_body = set()
        rebuilt_reviews = {}
        for chapter in formats:
            proof = chapter.get("source_derivation", {})
            if proof.get("rule") == "native_pdf_preliminary_response_table_v1" and proof.get("source_id") == document["source_id"]:
                anchor = chapter["citation"]["block_id"]
                page = proof["physical_page"]
                if certified_sources:
                    rebuilt_reviews[page] = proof
                elif page not in rebuilt_reviews:
                    from .response_review_table_sources import build_response_review_table_proof, response_review_native_blocks

                    native = response_review_native_blocks(blocks.values(), document["source_id"], page)
                    config = {"source_id": document["source_id"], "source_sha256": document["sha256"], "physical_page": page}
                    rebuilt_reviews[page] = build_response_review_table_proof(config, native, footer_skips)
                if rebuilt_reviews[page] != proof or chapter["source_derivation_sha256"] != proof["proof_sha256"]:
                    errors.append({"reason": "reviewed_format_source_mismatch", "block_id": anchor})
                    continue
                form_ids = proof["content_block_ids"]
                letter_ids = [member["block_id"] for member in proof["letter_members"]]
                owned_letter_ids = letter_ids[:12]
                continuation = chapter.get("source_continuation_derivation")
                if continuation is not None:
                    rebuilt_letter = continuation
                    if not certified_sources:
                        from .response_letter_sources import build_response_letter_proof

                        rebuilt_letter = build_response_letter_proof(continuation, rebuilt_reviews[page])
                    if (anchor != letter_ids[0] or rebuilt_letter != continuation or
                            continuation["heading_block_id"] != anchor):
                        errors.append({"reason": "reviewed_letter_continuation_mismatch", "block_id": anchor})
                        continue
                    owned_letter_ids = letter_ids
                scopes = {form_ids[0]: (form_ids, form_ids, letter_ids[0]),
                          letter_ids[0]: (letter_ids, owned_letter_ids, proof["following_heading"]["block_id"])}
                scope = scopes.get(anchor)
                if (scope is None or chapter["status"] != "prescribed" or chapter["content_block_ids"] != scope[1] or
                        chapter["citation"]["block_ids"] != scope[0] or not set([*scope[0], scope[2]]) <= positions.keys() or
                        [positions[key] for key in scope[0]] != list(range(positions[anchor], positions[scope[2]]))):
                    errors.append({"reason": "reviewed_format_scope_mismatch", "block_id": anchor})
                    continue
                reviewed_regions[anchor] = (positions[anchor], positions[scope[2]], scope[0])
                reviewed_body.update(scope[0][1:])
                continue
            if proof.get("rule") != "native_split_response_cover_v1" or proof.get("source_id") != document["source_id"]:
                continue
            member_ids = chapter["content_block_ids"]
            members = [member for member in proof["members"] if member["role"] != "page_footer"]
            indices = [positions[key] for key in member_ids if key in positions]
            start = positions.get(chapter["citation"]["block_id"])
            if (start is None or len(members) != 8 or proof["source_sha256"] != document["sha256"] or
                    chapter["source_derivation_sha256"] != proof["proof_sha256"] or
                    member_ids != [member["block_id"] for member in members] or
                    indices != list(range(start, start + len(members))) or any(
                        member["text_sha256"] != hashlib.sha256(body[index]["text"].encode()).hexdigest() or
                        any(member[key] != body[index][key] for key in ("locator", "unit_id", "bbox", "page", "ordinal"))
                        for member, index in zip(members, indices, strict=True))):
                errors.append({"reason": "prescribed_cover_source_incomplete", "block_id": chapter["citation"]["block_id"]})
                continue
            role_proof = {"rule": "native_split_response_cover_role_v1", "source_id": proof["source_id"],
                          "source_sha256": proof["source_sha256"], "members": members,
                          "source_proof_sha256": proof["proof_sha256"], "role": "prescribed_cover"}
            for key in member_ids:
                source_roles[key] = {"source_role": "prescribed_cover", "role_proof": role_proof,
                                     "role_proof_sha256": _hash(role_proof), "scope_block_ids": []}
            cover_regions.append((start, start + len(members), "source_proven_prescribed_cover"))
            for key in set(member_ids[1:]) & set(anchors):
                errors.append({"reason": "ambiguous_prescribed_cover_source", "block_id": key, "format_id": anchors[key]["format_id"]})
        pending_cover_blocks = set()
        if allow_readable_cover_review:
            coverage_by_unit = {unit["unit_id"]: unit["coverage"] for unit in document["units"]}
            for key, role in source_roles.items():
                if role["source_role"] != "prescribed_cover" or key in anchors:
                    continue
                proof = role["role_proof"]
                members = proof["members"]
                if (proof["rule"] != "native_format_source_role_v1" or members[0]["block_id"] != key or
                        any(member["block_id"] in anchors for member in members)):
                    continue
                coverage = coverage_by_unit[members[0]["unit_id"]]
                if coverage["status"] != "read" or any(coverage.get(field) for field in (
                        "unread_objects", "unmapped_glyphs", "error_code")):
                    continue
                member_ids = [item["block_id"] for item in members]
                pending_cover_blocks.update(member_ids)
                cover_regions.append((positions[key], positions[member_ids[-1]] + 1, "prescribed_cover_pending_review"))
            if pending_cover_blocks:
                for chapter in formats:
                    chapter["content_block_ids"] = [key for key in chapter["content_block_ids"] if key not in pending_cover_blocks]
        for anchor, chapter in anchors.items():
            if anchor not in positions or not is_self_authored_commitment_title(chapter["title"]):
                continue
            proof = prove_self_authored_commitment(chapter, body, anchors, document, extracted["requirements"],
                                                  safe_skips=footer_skips if readable_review else None)
            if proof is None:
                errors.append({"reason": "self_authored_commitment_scope_unresolved", "block_id": anchor,
                               "format_id": chapter["format_id"], "locator": body[positions[anchor]]["locator"]})
                continue
            chapter.update(source_role="self_authored_commitment", n2_format_status=chapter["status"],
                           status="not_prescribed", self_authored_scope=proof)
            ids = proof["content_block_ids"]
            reviewed_regions[anchor] = (positions[anchor], positions[ids[-1]] + 1, ids)
            reviewed_body.update(ids[1:])
        auxiliary = pending_cover_blocks | {key for key, role in source_roles.items()
                                            if role["source_role"] != "prescribed_cover"}
        for anchor in set(anchors) & auxiliary:
            errors.append({"reason": "source_role_conflict", "block_id": anchor,
                           "format_id": anchors[anchor]["format_id"],
                           "source_role": source_roles[anchor]["source_role"]})
        continuation_items = _fixed_letter_items(body, anchors) | _fixed_native_table_notes(body, anchors)

        def structural_level(block):
            return None if block["block_id"] in continuation_items or block["block_id"] in reviewed_body else _heading_level(block.get("text", ""))

        regions = list(cover_regions)
        regions.extend((start, end, "source_proven_response_form") for start, end, _ in reviewed_regions.values())
        for i, block in enumerate(body):
            text = block.get("text", "").strip()
            if (block["block_id"] not in contents_ids and block["kind"] == "paragraph" and _heading_level(text) == 0 and
                    re.search(r"(?:投标|响应|报价).{0,18}(?:格式|组成)", text) and not re.search(r"\.{2,}|…{2,}", text)):
                end = next((j for j in range(i + 1, len(body)) if body[j]["block_id"] not in contents_ids and
                            _heading_level(body[j].get("text", "")) == 0), len(body))
                regions.append((i, end, "explicit_format_region"))
        for anchor, chapter in anchors.items():
            if anchor not in positions:
                continue
            start = positions[anchor]
            if any(a <= start < b for a, b, _ in regions):
                continue
            level = _heading_level(body[start].get("text", ""))
            end = next((j for j in range(start + 1, len(body)) if body[j]["block_id"] in anchors or
                        structural_level(body[j]) is not None and
                        structural_level(body[j]) <= (level if level is not None else 1)), len(body))
            # A following obvious form heading is not evidence that its format
            # was read. Extend the ledger so a missed form fails explicitly.
            if end < len(body) and body[end]["block_id"] not in anchors and re.search(r"(?:表|函|书|证明|承诺)$", body[end].get("text", "").strip()):
                errors.append({"reason": "unextracted_format_heading", "block_id": body[end]["block_id"], "locator": body[end]["locator"]})
            regions.append((start, end, "grounded_format_chapter"))
        for start, end, kind in regions:
            if kind == "explicit_format_region" and not any(body[i]["block_id"] in anchors for i in range(start, end)):
                errors.append({"reason": "format_region_has_no_grounded_chapter", "block_id": body[start]["block_id"],
                               "locator": body[start]["locator"]})
        relevant = {i for start, end, _ in regions for i in range(start, end)}
        relevant.update(positions[key] for key in navigation)
        owners, boundaries = {}, {}
        for chapter in formats:
            anchor = chapter["citation"]["block_id"]
            if anchor not in positions:
                continue
            anchor_position = positions[anchor]
            containing = [(a, b) for a, b, _ in regions if a <= anchor_position < b]
            region_end = min((b for _, b in containing), default=len(body))
            source_level = _heading_level(body[anchor_position].get("text", ""))
            boundary = next((j for j in range(anchor_position + 1, region_end)
                             if body[j]["block_id"] in anchors or body[j]["block_id"] in auxiliary or
                             (structural_level(body[j]) is not None and
                                structural_level(body[j]) <= (source_level if source_level is not None else 1))), region_end)
            boundaries[anchor] = boundary
            for block_id in chapter["content_block_ids"]:
                position = positions.get(block_id)
                if block_id in auxiliary:
                    errors.append({"reason": "source_role_conflict", "format_id": chapter["format_id"],
                                   "block_id": block_id, "source_role": source_roles[block_id]["source_role"]})
                elif position is None or not anchor_position <= position < boundary or block_id in owners:
                    errors.append({"reason": "format_content_outside_structural_boundary", "format_id": chapter["format_id"], "block_id": block_id})
                else:
                    owners[block_id] = chapter
        for i in sorted(relevant):
            block = body[i]
            block_id, text = block["block_id"], block.get("text", "").strip()
            source_role = source_roles.get(block_id, {})
            if (block_id not in auxiliary and structural_level(block) is not None and block_id not in anchors and
                    re.search(r"(?:表|函|书|资料|方案|声明|承诺)$", text) and
                    not (_heading_level(text) == 0 and re.search(r"(?:投标|响应|报价).{0,18}(?:格式|组成)", text))):
                errors.append({"reason": "unextracted_format_heading", "block_id": block_id, "locator": block["locator"]})
            instruction_requirements = source_role.get("instruction_requirements", [])
            if block_id in auxiliary:
                status, owner = source_role["source_role"], None
                if block_id in pending_cover_blocks:
                    status = "prescribed_cover_pending_review"
                if status == "preparation_instruction":
                    instruction_requirements, instruction_errors = _instruction_requirements(
                        source_role, extracted, blocks, safe_skips=footer_skips)
                    errors.extend({"reason": reason, "block_id": block_id, "locator": block["locator"],
                                   "instruction_block_ids": source_role["instruction_block_ids"],
                                   "scope_block_ids": source_role.get("scope_block_ids", [])}
                                  for reason in instruction_errors)
            elif block_id in anchors and text == anchors[block_id]["title"].strip():
                status, owner = "chapter_boundary", anchors[block_id]
            elif _heading_level(text) == 0 and re.search(r"(?:投标|响应|报价).{0,18}(?:格式|组成)", text) and block_id not in owners:
                status, owner = "format_region_boundary", None
            elif block_id in owners:
                status, owner = "declared_content", owners[block_id]
            else:
                candidates = [chapter for chapter in formats if chapter["citation"]["block_id"] in positions and
                              positions[chapter["citation"]["block_id"]] <= i and
                              i < boundaries[chapter["citation"]["block_id"]] and
                              any(a <= positions[chapter["citation"]["block_id"]] <= i < b for a, b, _ in regions)]
                owner = max(candidates, key=lambda chapter: positions[chapter["citation"]["block_id"]]) if candidates else None
                if owner and structural_level(block) is None and block["kind"] != "image" and owner["status"] == "prescribed":
                    owner["content_block_ids"].append(block_id)
                    owner["content_block_ids"].sort(key=lambda key: blocks[key]["ordinal"])
                    status = "structural_continuation"
                else:
                    status = "unresolved"
                    errors.append({"reason": "unassigned_format_block", "block_id": block_id, "locator": block["locator"]})
            if block["kind"] == "image" and status not in {"chapter_boundary", "format_region_boundary"}:
                errors.append({"reason": "unread_editable_format_image", "block_id": block_id, "locator": block["locator"]})
            row = {"source_id": block["source_id"], "block_id": block_id, "locator": block["locator"],
                   "kind": block["kind"], "status": status, "format_id": owner["format_id"] if owner else None}
            if owner and owner.get("self_authored_scope"):
                row["self_authored_scope_sha256"] = owner["self_authored_scope"]["proof_sha256"]
                row["source_layout_policy"] = "self_authored"
            if source_role:
                row.update(copy.deepcopy(source_role))
                row["instruction_requirements"] = instruction_requirements
            if block_id in continuation_items:
                row["continuation_basis"] = continuation_items[block_id]
            if block_id in boundaries:
                boundary = boundaries[block_id]
                row["boundary_basis"] = {
                    "block_id": body[boundary]["block_id"] if boundary < len(body) else None,
                    "locator": body[boundary]["locator"] if boundary < len(body) else None,
                    "reason": "next_grounded_format" if boundary < len(body) and body[boundary]["block_id"] in anchors else
                              "source_heading_or_region_end" if boundary < len(body) else "source_end"}
            ledger.append(row)
        for anchor, (_, _, ids) in reviewed_regions.items():
            if anchors[anchor]["content_block_ids"] != ids:
                errors.append({"reason": "reviewed_format_source_incomplete", "block_id": anchor})
    covers = [row for row in ledger if row.get("source_role") == "prescribed_cover" and
              row["block_id"] == row["role_proof"]["members"][0]["block_id"]]
    if len(covers) > 1:
        errors.append({"reason": "multiple_prescribed_covers", "block_ids": [row["block_id"] for row in covers]})
    for row in covers:
        chapter = anchors.get(row["block_id"])
        member_ids = [item["block_id"] for item in row["role_proof"]["members"]]
        if row["status"] == "prescribed_cover_pending_review":
            errors.append({"reason": READABLE_COVER_OMISSION, "block_id": row["block_id"], "block_ids": member_ids})
            continue
        expected = set(member_ids)
        if (chapter is None or chapter["status"] != "prescribed" or
                {chapter["citation"]["block_id"], *chapter["content_block_ids"]} != expected or
                any(blocks[key]["kind"] != "paragraph" for key in member_ids)):
            errors.append({"reason": "prescribed_cover_source_incomplete", "block_id": row["block_id"]})
            continue
        chapter["source_role"] = "prescribed_cover"
        chapter["cover_source_proof"] = copy.deepcopy(row["role_proof"])
    return formats, ledger, errors


def _joint_response_formats(requirement, formats, ledger, blocks, units, documents, coverage, *, safe_skips=None):
    """Prove one joint obligation's two distinct native response tables.

    This recognizes a complete positive source sentence and a unique role pair,
    not a general equivalence between different deviation-table titles. The
    original N2 requirement and its citation remain unchanged.
    """
    if (requirement["category"] != "commercial" or requirement["response_mode"] != "table" or
            requirement["format_status"] not in {"prescribed", "not_prescribed"} or requirement.get("format_title")):
        return None, None
    positive = re.compile(r"^(?:\d+(?:\.\d+)*[、．.]?)?响应文件对采购文件的全部偏差[，,]?"
                          r"均应在响应文件的商务和技术偏差表中列明[。.]")
    source_text = re.sub(r"\s+", "", requirement["text"])
    # Only this complete follow-up structure is known to preserve the joint
    # obligation: omitted entries are presumed responsive, with review after
    # clarification of inconsistency or missing supporting documents. Unknown
    # suffixes stay unresolved; a growing denial blacklist cannot prove them.
    follow_up = re.compile(
        r"响应文件偏差表中未列明的(?:内容|事项)[，,]将视为响应人响应采购文件的要求[；;]"
        r"但如在(?:询比采购|采购)活动中发现响应文件的其他部分与商务和技术偏差表的(?:描述|记载)不一致"
        r"或响应人的响应缺乏支持性(?:文件|材料)[，,]则(?:采购评审小组|评审小组)有权要求响应人"
        r"对相关(?:问题|事项)进行澄清[，,]并根据澄清结果对响应人的响应文件进行评审[。.]"
    )

    def supported_statement(text):
        first = positive.match(text)
        return first is not None and (first.end() == len(text) or follow_up.fullmatch(text[first.end():]) is not None)

    pricing = re.fullmatch(r"(?:[（(]\d+[）)])?(?:询比|采购|招标)文件要求的各类报价表格[（(]格式见"
                           r"(?:响应|投标)文件部分格式([1-9]\d*)[、，,]([1-9]\d*)[）)]", source_text)
    if pricing and pricing[1] == pricing[2]:
        return None, None
    if not pricing and not supported_statement(source_text):
        return None, None
    rule = "explicit_numbered_quotation_pair_v1" if pricing else "joint_business_technical_deviation_pair_v1"
    error = {"reason": "numbered_quotation_format_pair_unresolved" if pricing else "joint_deviation_format_pair_unresolved",
             "requirement_id": requirement["requirement_id"]}
    citations = requirement["citations"]
    source_ids = {citation["source_id"] for citation in citations}
    if len(source_ids) != 1:
        return None, error
    source_id = next(iter(source_ids))
    document = next((item for item in documents if item["source_id"] == source_id), None)
    if document is None or document.get("format") != "pdf":
        return None, error

    def native(block, kind):
        label = "table" if kind == "table" else "line"
        return (block["source_id"] == source_id and block["kind"] == kind and block.get("origin") == "native" and
                re.fullmatch(rf"pdf/page\[\d+\]/{label}\[\d+\]", block["locator"]) is not None and
                not block.get("read_disposition") and units[block["unit_id"]].get("coverage", {}).get("status") == "read")

    # Every cited native block must be present in full. Selecting only a
    # positive substring cannot hide a source waiver or activation condition;
    # line wrapping of a complete supported follow-up remains harmless.
    for citation in citations:
        source_blocks = [blocks[key] for key in (citation.get("block_ids") or [citation["block_id"]])]
        if (any(not native(block, "paragraph") for block in source_blocks) or
                re.sub(r"\s+", "", "".join(block["text"] for block in source_blocks)) != source_text or
                re.sub(r"\s+", "", citation["quote"]) != source_text):
            return None, error
    role_titles = {"business": "商务条款偏离表", "technical": "技术规格偏离表"}
    required_headers = {"business": {"询比文件的商务条款", "响应文件的商务条款", "偏离", "说明"},
                        "technical": {"询比规格", "响应文件规格", "偏离", "说明"}}
    if pricing:
        role_titles = {"quotation_summary": "报价表", "quotation_breakdown": "分项报价明细表"}
        required_headers = {"quotation_summary": {"项目名称", "响应人名称", "报价"},
                            "quotation_breakdown": {"序号", "内容", "不含税报价万元", "备注"}}
    targets = []
    for role, title in role_titles.items():
        candidates = [chapter for chapter in formats if _title_key(chapter["title"]) == title and
                      chapter["citation"]["source_id"] == source_id]
        if pricing:
            number = pricing[1] if role == "quotation_summary" else pricing[2]
            candidates = [chapter for chapter in candidates if re.match(r"^" + re.escape(number) + r"(?:[.、．]|\s)\s*[^\d]", chapter["title"])]
        if len(candidates) != 1:
            return None, {**error, "role": role, "candidate_format_ids": [item["format_id"] for item in candidates]}
        chapter = candidates[0]
        anchor = chapter["citation"]["block_id"]
        content_ids = list(dict.fromkeys([anchor, *chapter["content_block_ids"]]))
        by_id = {row["block_id"]: row for row in ledger if row.get("format_id") == chapter["format_id"]}
        if (chapter["status"] != "prescribed" or not native(blocks[anchor], "paragraph") or
                blocks[anchor]["text"].strip() != chapter["title"].strip() or not set(content_ids) <= set(by_id) or
                any(by_id[key]["status"] not in {"chapter_boundary", "declared_content", "structural_continuation"} or
                    not native(blocks[key], blocks[key]["kind"]) for key in content_ids)):
            return None, {**error, "role": role, "format_id": chapter["format_id"]}
        table_blocks = [blocks[key] for key in content_ids if blocks[key]["kind"] == "table"]
        if len(table_blocks) != 1:
            return None, {**error, "role": role, "format_id": chapter["format_id"], "table_count": len(table_blocks)}
        table = table_blocks[0]
        rows, merges, _ = _raw_grid(table)
        headers = {_normal(row[0]) for row in rows} if role == "quotation_summary" else {_normal(cell) for cell in rows[0]}
        if len(rows) < 2 or not required_headers[role] <= headers:
            return None, {**error, "role": role, "format_id": chapter["format_id"], "detail": "native_role_columns_unproven"}
        grid = {"rows": rows, "merges": merges, "column_widths": table.get("column_widths", [])}
        targets.append({"role": role, "format_id": chapter["format_id"], "source_title": chapter["title"],
            "format_citation": copy.deepcopy(chapter["citation"]), "content_block_ids": list(chapter["content_block_ids"]),
            "source_blocks": [{"block_id": key, "locator": blocks[key]["locator"],
                               "text_sha256": hashlib.sha256(blocks[key]["text"].encode()).hexdigest()} for key in content_ids],
            "tables": [{"block_id": table["block_id"], "locator": table["locator"], **grid,
                        "grid_sha256": _hash(grid), "table_id": _id("TABLE-", [source_id, table["block_id"]])}],
            "format_source_coverage": copy.deepcopy(list(by_id.values()))})
    if len({target["tables"][0]["block_id"] for target in targets}) != 2:
        return None, error
    footer_skips = _source_safe_skips(blocks) if safe_skips is None else safe_skips
    body = sorted((block for block in blocks.values() if block["source_id"] == source_id and
                   block["block_id"] not in footer_skips), key=lambda block: block["ordinal"])
    positions = {block["block_id"]: i for i, block in enumerate(body)}
    anchor_positions = [positions[target["format_citation"]["block_id"]] for target in targets]
    regions = []
    for i, block in enumerate(body):
        text = block.get("text", "").strip()
        if (native(block, "paragraph") and _heading_level(text) == 0 and
                re.search(r"(?:投标|响应|报价).{0,18}(?:格式|组成)", text) and not re.search(r"\.{2,}|…{2,}", text)):
            end = next((j for j in range(i + 1, len(body)) if _heading_level(body[j].get("text", "")) == 0), len(body))
            if all(i < position < end for position in anchor_positions):
                regions.append((i, end))
    if len(regions) != 1:
        return None, {**error, "detail": "shared_native_format_region_unproven"}
    start, end = regions[0]
    region_members = [{"block_id": block["block_id"], "locator": block["locator"],
                       "text_sha256": hashlib.sha256(block["text"].encode()).hexdigest()} for block in body[start:end]]
    proof = {"rule": rule, "requirement_id": requirement["requirement_id"],
        "source_id": source_id, "source_sha256": document["sha256"], "requirement_citations": copy.deepcopy(citations),
        "format_region": {"anchor_block_id": body[start]["block_id"], "members": region_members,
            "end_block_id": body[end]["block_id"] if end < len(body) else None,
            "end_locator": body[end]["locator"] if end < len(body) else None,
            "end_text_sha256": hashlib.sha256(body[end]["text"].encode()).hexdigest() if end < len(body) else None,
            "members_sha256": _hash(region_members), "boundary_basis": "next_source_major_heading_or_source_end"},
        "targets": targets, "full_N2_coverage_sha256": _hash(coverage), "status": "source_proven",
        "satisfaction_status": "not_determined", "n2_candidate_mutation": False}
    proof["proof_sha256"] = _hash(proof)
    return proof, None


def _format_region_instruction(requirement, ledger, blocks, *, safe_skips=None):
    """Bind a complete procedural chapter reference, not a bidder response form."""
    if requirement["category"] != "procedure" or requirement["response_mode"] != "procedure":
        return None
    statement = re.sub(r"\s+", "", requirement["text"])
    match = re.fullmatch(r"(?:\d+(?:\.\d+)*[、．.]?)?(响应|投标)文件应按(第[零一二三四五六七八九十百\d]+章)"
        r"[“\"]\1文件格式[”\"]进行编写[，,]如有必要[，,]可以增加附页[，,]作为\1文件的组成部分[。.]", statement)
    if not match or len(requirement["citations"]) != 1:
        return None
    citation = requirement["citations"][0]
    ids = citation.get("block_ids") or [citation["block_id"]]
    if any(not _native_source_line(blocks[key]) for key in ids):
        return None
    checked = _citation(_wire_citation(citation), blocks, _source_safe_skips(blocks) if safe_skips is None else safe_skips)
    if checked["quote"] != "\n".join(blocks[key]["text"] for key in ids):
        return None
    candidates = [row for row in ledger if row.get("source_role") == "format_region_boundary" and
        row["source_id"] == citation["source_id"] and re.fullmatch(re.escape(match[2] + match[1]) +
        r"文件(?:要求及)?格式", re.sub(r"\s+", "", blocks[row["block_id"]]["text"]))]
    if len(candidates) != 1:
        return None
    row = candidates[0]
    proof = {"rule": "native_format_region_instruction_v1", "requirement_id": requirement["requirement_id"],
        "requirement_citations": copy.deepcopy(requirement["citations"]), "source_role_proof": copy.deepcopy(row["role_proof"]),
        "source_role_proof_sha256": row["role_proof_sha256"], "status": "source_proven_pending_manual",
        "n2_candidate_mutation": False, "satisfaction_status": "not_determined"}
    proof["proof_sha256"] = _hash(proof)
    return proof


def _remote_format_resolution(requirement, chapter, ledger, blocks, windows, documents, coverage):
    """Derive a remote format observation only after full N1/N2 revalidation.

    The caller has already checked global format source errors. This cannot
    resolve an unread window, an unread template or an overlapping local quote.
    """
    title = requirement.get("format_title")
    if (requirement["format_status"] != "unread" or not title or chapter["status"] != "prescribed" or
            _title_key(title) != _title_key(chapter["title"])):
        return None
    anchor = chapter["citation"]["block_id"]
    source_id = chapter["citation"]["source_id"]
    if any(citation["source_id"] != source_id for citation in requirement["citations"]):
        return None
    content_ids = chapter["content_block_ids"]
    template_ids = {anchor, *content_ids}
    selected_ids = {key for citation in requirement["citations"]
                    for key in citation.get("block_ids") or [citation["block_id"]]}
    origin_windows = [window for window in windows if window["window_id"] in requirement["window_ids"]]
    if (not origin_windows or selected_ids & template_ids or any(
            anchor in {block["block_id"] for block in window["blocks"]} for window in origin_windows)):
        return None
    rows = [row for row in ledger if row.get("format_id") == chapter["format_id"]]
    by_id = {row["block_id"]: row for row in rows}
    if (not template_ids <= set(by_id) or any(by_id[key]["status"] not in {
            "chapter_boundary", "declared_content", "structural_continuation"} for key in template_ids) or
            any(blocks[key]["kind"] == "image" or blocks[key]["source_id"] != source_id or
                blocks[key].get("read_disposition") for key in template_ids)):
        return None
    body = [blocks[key] for key in content_ids if key != anchor and
            (blocks[key]["kind"] == "table" or blocks[key].get("text", "").strip())]
    if not body:
        return None
    source = next(document for document in documents if document["source_id"] == source_id)
    return {"requirement_id": requirement["requirement_id"], "format_id": chapter["format_id"],
            "original_format_status": "unread", "resolved_format_status": "prescribed",
            "basis": "complete_source_verified_remote_format_v1", "source_id": source_id,
            "source_sha256": source["sha256"], "requirement_citations": copy.deepcopy(requirement["citations"]),
            "format_citation": copy.deepcopy(chapter["citation"]), "content_block_ids": list(content_ids),
            "origin_window_ids": list(requirement["window_ids"]),
            "format_owner_window_id": next(window["window_id"] for window in windows
                if anchor in {block["block_id"] for block in window["blocks"]}),
            "format_source_coverage": copy.deepcopy(rows), "full_N2_coverage_sha256": _hash(coverage)}


@dataclass(frozen=True)
class _FrozenExtraction:
    input_sha256: str
    blocks: dict
    units: dict
    documents: list
    windows: list
    requirements: list
    review: dict | None
    window_results: list
    clause_by_id: dict
    table_continuations: list
    table_rows: list
    reviewed_continuations: dict
    reviewed_row_hashes: set
    document_map: dict | None


def verify_extraction_inputs(extracted, parsed, source_manifest, *, degrade=False, legacy_sources=False):
    """Authenticate previous N2 output before planning or transferring a frozen run."""
    manifest = source_manifest
    blocks, units, documents = _index(parsed, manifest)
    _fail(parsed.get("coverage", {}).get("required_complete") is False, "TENDER_READING_INCOMPLETE")
    _fail(extracted.get("producer_version") != EXTRACTION_VERSION or extracted.get("parsed_hash") != _hash(parsed),
          "EXTRACTION_INPUT_MISMATCH")
    _fail(extracted.get("coverage", {}).get("status") != "complete", "EXTRACTION_COVERAGE_INCOMPLETE")
    frozen_window_config = extracted.get("window_config")
    _fail(not isinstance(frozen_window_config, dict) or extraction_window_config(frozen_window_config) != frozen_window_config,
          "EXTRACTION_WINDOW_CONFIGURATION_MISSING")
    readable_review = bool(frozen_window_config.get("readable_source_review"))
    safe_skips = _source_safe_skips(blocks, documents, readable_source_review=readable_review)
    review_skips = safe_skips if readable_review else None
    indexes = None
    _fail(CONTRACT_PACKING in frozen_window_config and CONTRACT_CLAUSE_INDEX_OUTPUT_KEY not in extracted,
          "EXTRACTION_CONTRACT_CLAUSE_INDEX_MISMATCH")
    if CONTRACT_CLAUSE_INDEX_OUTPUT_KEY in extracted:
        indexes = build_contract_clause_indexes(documents, blocks, safe_skips=review_skips)
        _fail(extracted[CONTRACT_CLAUSE_INDEX_OUTPUT_KEY] != indexes, "EXTRACTION_CONTRACT_CLAUSE_INDEX_MISMATCH")
    document_map = extracted.get("document_map")
    if document_map is not None:
        from .document_map import verify_document_map
        document_map = verify_document_map(document_map, parsed, footer_block_ids=safe_skips).model_dump(mode="json")
    windows, denominator = _windows(documents, blocks, frozen_window_config, manifest=source_manifest,
                                   contract_clause_indexes=indexes, legacy_sources=legacy_sources, document_map=document_map,
                                   safe_skips=safe_skips)
    expected_coverage = {"status": "complete", "semantic_review": "requires_source_review", "tender_unit_count": len(denominator), "window_count": len(windows),
                         "completed_window_count": len(windows), "units": denominator}
    for row in denominator:
        row["window_ids"] = [window["window_id"] for window in windows if row["unit_id"] in window["unit_ids"]]
    _fail(extracted["coverage"].get("tender_unit_count") != len(denominator) or
          len(extracted.get("window_results", [])) != len(windows) or
          {w["window_id"] for w in windows} != {w["window_id"] for w in extracted.get("window_results", [])} or
          extracted["coverage"] != expected_coverage or
          extracted.get("source_hashes") != {d["source_id"]: d["sha256"] for d in documents},
          "EXTRACTION_DENOMINATOR_MISMATCH")
    by_window = {window["window_id"]: window for window in windows}
    by_result = {result["window_id"]: result for result in extracted["window_results"]}
    predecessor_by_window = {current["window_id"]: previous["window_id"] for previous, current in zip(windows, windows[1:])}
    verified_results = []
    for result in extracted["window_results"]:
        _fail(result.get("status") != "complete", "EXTRACTION_COVERAGE_INCOMPLETE")
        identity = result["window_id"]
        validated = _validate_normalized_window_result(
            result, by_window[identity], predecessor_result=by_result.get(predecessor_by_window.get(identity)))
        verified_results.append({**result, "validated": validated})
    _fail(extracted.get("deferred_context_closure") != _close_deferred_context(windows, verified_results),
          "EXTRACTION_DEFERRED_CLOSURE_MISMATCH")
    if frozen_window_config.get("readable_source_review"):
        pending = unresolved_source_review(windows, verified_results)
        _fail(extracted.get("unresolved_source_review") != pending, "EXTRACTION_SOURCE_REVIEW_MISMATCH")
    merge_results, source_repairs = _repair_numbered_procedure_spans(windows, verified_results)
    _fail(extracted.get("source_clause_repairs", []) != source_repairs, "EXTRACTION_SOURCE_CLAUSE_REPAIRS_MISMATCH")
    from .contract_clause_resolution import PERFORMANCE_EVIDENCE_POLICY
    routing = extracted.get("contract_evidence_routing")
    _fail(routing is not None and (routing != PERFORMANCE_EVIDENCE_POLICY or indexes is None),
          "EXTRACTION_CONTRACT_EVIDENCE_ROUTING_MISMATCH")
    expected_requirements, expected_formats = _merge_results(merge_results, contract_indexes=indexes if routing else ())
    _fail(expected_requirements != extracted.get("requirements") or expected_formats != extracted.get("format_chapters"),
          "EXTRACTION_MERGE_MISMATCH")
    from . import source_item_review
    review = extracted.get(source_item_review.REVIEW_KEY)
    if extracted.get("schema_version") == "1.1" or review is not None:
        expected_review = source_item_review.review_source_items(
            source_item_review.discover_source_items({"documents": documents}, safe_skips=review_skips),
            expected_requirements, verified_results, blocks,
            role_claims_requested=source_item_review.CLAIMS_POLICY in frozen_window_config)
        _fail(review != expected_review, "EXTRACTION_SOURCE_ITEM_REVIEW_MISMATCH")
        _fail(any(row["role_scope_status"] in {"role_mismatch", "unlinked_claim", "incomplete_claim_source"}
                  for row in review["items"]), "EXTRACTION_SOURCE_ITEM_ROLE_CONFLICT")
        if source_item_review.CLAIMS_POLICY in frozen_window_config and not degrade:
            _fail(any("requested_source_item_not_addressed" in row["findings"]
                      or "source_context_unresolved" in row["findings"] or row["role_scope_status"] == "source_scope_unresolved"
                      for row in review["items"]), "EXTRACTION_SOURCE_ITEM_PENDING")
        _fail(not degrade and any(row["source_status"] in {"missing", "partial", "other_use_only"} and row["kind"] == "qualification"
                  for row in review["items"]), "EXTRACTION_QUALIFICATION_SOURCE_GAP")
    uses = {block["block_id"]: block["illustration_source_use"] for window in windows for block in window["blocks"]
            if "illustration_source_use" in block}
    if uses:
        blocks = {key: (block | {"illustration_source_use": uses[key]}) if key in uses else block
                  for key, block in blocks.items()}
    clause_by_id = {}
    clauses = [clause for window in windows for clause in build_clause_catalog(window)]
    clauses.extend(clause for result in verified_results if CONTRACT_ANNEX_LIST_RESOLUTION_KEY in result
                   for clause in result[CONTRACT_ANNEX_LIST_RESOLUTION_KEY]["proof"]["focused_clause_catalog"])
    for clause in clauses:
        _fail(clause["clause_id"] in clause_by_id and clause_by_id[clause["clause_id"]] != clause, "CLAUSE_CATALOG_ID_CONFLICT")
        clause_by_id[clause["clause_id"]] = clause
    table_continuations = [proof for document in documents for proof in build_table_continuations(
        document, [block for block in blocks.values() if block["source_id"] == document["source_id"]], safe_skips)]
    table_rows = [row for document in documents for row in build_table_row_catalog(
        document, [block for block in blocks.values() if block["source_id"] == document["source_id"]],
        [proof for proof in table_continuations if proof["source_id"] == document["source_id"]])]
    # The source-resolution proof was reconstructed above with the full N1.
    # It is available for citation verification without becoming a model row.
    reviewed_continuations = {proof["proof_sha256"]: proof for result in verified_results
                              for key in (PRICE_SCORING_CONFIG_KEY, RESPONSE_REVIEW_TABLE_CONFIG_KEY) if key in result
                              for proof in [result[key]["proof"]["table_continuation"]]}
    table_rows.extend(row for result in verified_results if SCORING_ROW_SOURCE_CONFIG_KEY in result
                      for row in result[SCORING_ROW_SOURCE_CONFIG_KEY]["proof"]["rows"])
    review_rows = [row for result in verified_results if RESPONSE_REVIEW_TABLE_CONFIG_KEY in result
                   for proof in [result[RESPONSE_REVIEW_TABLE_CONFIG_KEY]["proof"]]
                   for row in [*proof["independent_requirement_rows"], proof["rows"][-1]]]
    table_rows.extend(review_rows)
    reviewed_row_hashes = {row["proof_sha256"] for row in review_rows}
    if legacy_sources:
        _, _, historical_format_errors = _format_plan(extracted, blocks, documents)
        _fail(any(row["reason"] in CORRUPT_FORMAT_FINDINGS for row in historical_format_errors),
              "REQUIRED_FORMAT_UNREAD_OR_CORRUPTED")

    return _FrozenExtraction(
        _hash([parsed, extracted, source_manifest]), blocks, units, documents, windows, expected_requirements,
        review, verified_results, clause_by_id, table_continuations, table_rows, reviewed_continuations, reviewed_row_hashes,
        document_map,
    )


def _original_review_block_ref(block, safe_skips, scoped_source, source_map, sources):
    key = block["block_id"]
    if key not in safe_skips and block["text"].strip() and not block.get("illustration_source_use"):
        return scoped_source({name: block[name] for name in ("source_id", "block_id", "locator")})
    source_id = _id("SCOPE-", [key, block["source_id"], block["locator"]])
    if source_id not in source_map:
        ref = {**source_map[block["source_id"]], "source_id": source_id, "locator": block["locator"]}
        source_map[source_id] = ref
        sources.append(ref)
    return source_id


_PLATFORM_INPUT_KIND = "docx_autotext_platform_input"
_PLATFORM_INPUT_COMMAND = re.compile(
    r'\s*AUTOTEXT\s+(?:"(input[0-9]+)"|(input[0-9]+))(?:\s+\\\*\s+MERGEFORMAT)?\s*',
    re.IGNORECASE | re.ASCII,
)
_FORM_UNIT = re.compile(
    r"word/(?:document\.xml/body|(?:header|footer)\d+\.xml|(?:footnotes|endnotes|comments)\.xml/note\[\d+\])/"
    r"(?:block\[\d+\]/sdt/)*block\[\d+\]"
)
_FORM_CELL = re.compile(r"/row\[(\d+)\]/cell\[(\d+)\]")
_FORM_CELL_PARAGRAPH = re.compile(
    r"(?:/row\[\d+\]/cell\[\d+\]/nested-table\[\d+\])*/row\[\d+\]/cell\[\d+\]/paragraph\[\d+\]"
)
_FORM_TITLE = re.compile(
    r"(?:(?:附件|附表)\s*[0-9一二三四五六七八九十]+\s*[:：、.]?\s*)?"
    r"(?:[^\s：:；;。！？、]{0,32}(?:开标|报价|响应|投标|评审|递交|提交|登记|申报|信息|填报|核对)"
    r"[^\s：:；;。！？、]{0,12}(?:表|表册|清单)|(?:报价|投标|响应)函|"
    r"[^\s：:；;。！？、]{2,24}(?:承诺书|授权书|声明书|确认书|说明书))"
    r"(?:[（(][^（）()]{1,12}[）)])?"
)
_FORM_LABEL = (
    r"(?:采购|招标)?项目(?:名称|编号)|(?:包件|标包|标段|分包)(?:名称|编号|号)|"
    r"(?:投标|响应)(?:人|单位)(?:名称)?|供应商(?:名称)?|单位名称|"
    r"(?:(?:投标|报价|签署|递交|填报)日期|日期)|"
    r"(?:总价|报价|单价|金额|工期|服务期|联系人|联系电话|法定代表人|授权代表)(?:[（(][^（）()]{1,12}[）)])?"
)
_FORM_TEXT_LABEL = r"[\u3400-\u9fff][\u3400-\u9fffA-Za-z0-9（）()·]{0,23}"
_FORM_INLINE_LABEL = re.compile(rf"(?:^|[\s；;、])({_FORM_LABEL}|{_FORM_TEXT_LABEL})\s*[:：]\s*$")
_FORM_CELL_LABEL = re.compile(rf"(?:({_FORM_LABEL})\s*[:：]?|({_FORM_TEXT_LABEL})\s*[:：])")
_FORM_SEAL = re.compile(r"[（(]\s*(电子签章|电子签名|电子盖章)\s*[）)]")


def _platform_field_spans(changes, source, unit, block):
    """Bind cached placeholders to the certified body unit and its projected text."""
    paragraphs = {}
    fields = set()
    for item in changes:
        paragraph = item.get("paragraph_locator", "")
        locator = item.get("locator", "")
        cache, raw, span = (item.get(key) for key in ("cached_text", "raw_paragraph_text", "cached_text_span"))
        instruction = item.get("instruction")
        command = _PLATFORM_INPUT_COMMAND.fullmatch(instruction) if isinstance(instruction, str) else None
        valid_location = isinstance(paragraph, str) and (
            paragraph == unit["locator"] if block["kind"] == "paragraph" else
            paragraph.startswith(unit["locator"]) and
            _FORM_CELL_PARAGRAPH.fullmatch(paragraph[len(unit["locator"]):]))
        _fail(not (item.get("version") == "docx-autotext-platform-input-v1" and
            item.get("disposition") == "pending_platform_input" and item.get("field_type") == "AUTOTEXT" and
            item.get("storage") in {"complex", "simple"} and item.get("source_id") == source["source_id"] and
            item.get("source_sha256") == source["sha256"] and valid_location and isinstance(locator, str) and
            re.fullmatch(re.escape(paragraph) + r"/field\[\d+\]", locator) and locator not in fields and command and
            (command[1] or command[2]) == item.get("slot_key") == cache and isinstance(raw, str) and
            isinstance(span, (list, tuple)) and len(span) == 2 and all(type(index) is int for index in span) and
            0 <= span[0] < span[1] <= len(raw) and raw[span[0]:span[1]] == cache), "PLATFORM_FORM_READING_INVALID")
        fields.add(locator)
        paragraphs.setdefault(paragraph, []).append(item)
    return paragraphs


def _platform_form_fields(changes, source, unit, block):
    rows = block["rows"] if block["kind"] == "table" else None
    for paragraph, items in _platform_field_spans(changes, source, unit, block).items():
        row = column = None
        cells = _FORM_CELL.findall(paragraph)
        if cells:
            row, column = map(int, cells[0])
            _fail(row >= len(rows) or column >= len(rows[row]), "PLATFORM_FORM_READING_INVALID")
        raw, end = items[0]["raw_paragraph_text"], 0
        static_parts = []
        ordered = sorted(items, key=lambda entry: entry["cached_text_span"])
        for item in ordered:
            start, stop = item["cached_text_span"]
            _fail(raw != item["raw_paragraph_text"] or start < end, "PLATFORM_FORM_READING_INVALID")
            static_parts.append(raw[end:start])
            end = stop
        static_parts.append(raw[end:])
        projected = " ".join(static_parts).strip()
        # An ordinary Word field in the same paragraph can contribute to the
        # raw cache while the reader suppresses it from the visible text.
        projection_matches = projected == block["text"] if rows is None else projected in rows[row][column]
        # A table cell at the left can label its next usable cell in the same
        # row. A merged continuation, a separate row and a nested grid cannot.
        neighbor_label = None
        if projection_matches and len(cells) == 1 and column and len(items) == 1 and not projected:
            neighbor = _FORM_CELL_LABEL.fullmatch(rows[row][column - 1].strip())
            if neighbor:
                neighbor_label = neighbor[1] or neighbor[2]
        for item, preceding, following in zip(ordered, static_parts[:-1], static_parts[1:]):
            local = _FORM_INLINE_LABEL.search(preceding) if projection_matches else None
            seal = _FORM_SEAL.match(following.lstrip()) if projection_matches else None
            yield {"unit_id": unit["unit_id"], "block_id": block["block_id"], "locator": item["locator"],
                   "label": local[1] if local else neighbor_label,
                   "label_locator": paragraph if local else
                       f"{unit['locator']}/row[{row}]/cell[{column - 1}]" if neighbor_label else None,
                   "seal_wording": seal[1] if seal else None, "reading_proof_sha256": _hash(item)}


def _platform_form_handoff(documents, manifest):
    """Record original forms for the operator without changing N2 or writing requests."""
    forms = []
    sources = {item["source_id"]: item for item in manifest["sources"]}
    for document in documents:
        source = sources[document["source_id"]]
        if (document["role"] != "tender" or manifest.get("source_roles", {}).get(source["source_id"]) != "tender" or
                document.get("format") != "docx" or source["kind"] != "tender" or
                source.get("provenance", "original") != "original"):
            continue
        _fail(document.get("sha256") != source["sha256"], "PLATFORM_FORM_READING_INVALID")
        current = unscoped = None
        for unit in document["units"]:
            if not _FORM_UNIT.fullmatch(unit["locator"]):
                continue
            coverage = unit["coverage"]
            if (coverage["status"] not in {"read", "empty"} or
                    any(coverage.get(key) for key in ("unread_objects", "unmapped_glyphs", "error_code"))):
                current = None
                continue
            native = [block for block in unit["blocks"] if block.get("origin", "native") == "native" and
                      block["locator"] == unit["locator"] and block["kind"] in {"paragraph", "table"}]
            changes = [change for change in coverage.get("transformations", []) if change.get("kind") == _PLATFORM_INPUT_KIND]
            _fail(bool(changes) and (unit["source_id"] != source["source_id"] or
                  any(block["source_id"] != source["source_id"] for block in native)), "PLATFORM_FORM_READING_INVALID")
            if not native and not unit["blocks"] and changes:
                block = {"kind": "paragraph", "block_id": None, "text": ""}
            elif len(native) == 1:
                block = native[0]
            else:
                _fail(bool(changes), "PLATFORM_FORM_READING_INVALID")
                continue
            context = unit["locator"].rsplit("/", 1)[0]
            if current and context != current["heading_locator"].rsplit("/", 1)[0]:
                current = None
            text = block["text"].strip()
            title = text[1:-1] if text.startswith("《") and text.endswith("》") else text
            if changes:
                fields = list(_platform_form_fields(changes, source, unit, block))
                if current:
                    current["fields"].extend(fields)
                else:
                    if unscoped is None:
                        unscoped = {"title": None, "source_id": source["source_id"], "source_sha256": source["sha256"],
                                    "heading_unit_id": None, "heading_block_id": None, "heading_locator": None,
                                    "heading_text": None, "fields": []}
                        forms.append(unscoped)
                    unscoped["fields"].extend(fields)
            elif (block["kind"] == "paragraph" and unit["locator"].startswith("word/document.xml/body/") and
                  _FORM_TITLE.fullmatch(title)):
                current = {"title": title, "source_id": source["source_id"], "source_sha256": source["sha256"],
                           "heading_unit_id": unit["unit_id"], "heading_block_id": block["block_id"],
                           "heading_locator": unit["locator"], "heading_text": text, "fields": []}
                forms.append(current)
            elif block["kind"] == "paragraph" and text:
                current = None
    forms = [form for form in forms if form["fields"]]
    if forms:
        report = {"schema_version": "platform-form-handoff-v1", "status": "pending_platform_input", "forms": forms}
        return {**report, "report_sha256": _hash(report)}
    return None


def plan_bid(ctx, extracted: dict, parsed: dict, manifest: dict, call_json, config: dict, *, certified_extraction=None,
             legacy_sources=None, resolver_call=None, audit_call=None) -> dict:
    """N3: freeze an automatic PreparedBid; never let a model fill values."""
    manifest = _json(manifest)
    source_manifest = copy.deepcopy(manifest)
    degrade = getattr(ctx, "execution_config", {}).get("run_purpose") == "default_automatic_chain"
    if config.get("semantic_material_recall") is not None:
        from .material_recall import RecallOptions
        recall_options = RecallOptions.model_validate(config["semantic_material_recall"])
        if recall_options.additional_evidence:
            from .material_source_selection import extend_material_evidence
            manifest = extend_material_evidence(ctx, manifest, parsed, recall_options.additional_evidence)
    _fail("map_table_fields" in config and type(config["map_table_fields"]) is not bool, "PLANNING_CONFIGURATION_INVALID")
    if legacy_sources is None:
        from .chain_purpose import historical_extraction_keys
        purpose = getattr(ctx, "execution_config", {}).get("run_purpose")
        legacy_sources = purpose == "legacy_diagnostic_replay" or (purpose == "diagnostic_replay" and
            bool(historical_extraction_keys({"extraction": extracted.get("window_config")})))
    verified = certified_extraction or verify_extraction_inputs(
        extracted, parsed, source_manifest, degrade=degrade, legacy_sources=legacy_sources)
    _fail(verified.input_sha256 != _hash([parsed, extracted, source_manifest]), "EXTRACTION_INPUT_MISMATCH")
    blocks, units, documents, windows = verified.blocks, verified.units, verified.documents, verified.windows
    expected_requirements, review, verified_results = verified.requirements, verified.review, verified.window_results
    clause_by_id = verified.clause_by_id
    table_continuations, table_rows = verified.table_continuations, verified.table_rows
    reviewed_continuations, reviewed_row_hashes = verified.reviewed_continuations, verified.reviewed_row_hashes
    document_map = verified.document_map
    readable_source_review = bool(extracted["window_config"].get("readable_source_review"))
    safe_skips = _source_safe_skips(blocks, documents, readable_source_review=(
        readable_source_review or degrade and certified_extraction is not None))
    from . import source_item_review

    input_data = {"producer_version": PLANNING_VERSION, "extracted": extracted, "manifest": source_manifest,
                  "parsed_hash": _hash(parsed), "config": config}
    if certified_extraction is not None and document_map is not None:
        from .document_map import verify_document_map
        verify_document_map(document_map, parsed, footer_block_ids=safe_skips)
        input_data["certified_document_map_sha256"] = _hash(document_map)
    if manifest != source_manifest:
        input_data["material_manifest"] = manifest

    def assemble():
        planned_formats, format_ledger, format_errors = _format_plan(
            extracted, blocks, documents, certified_sources=certified_extraction is not None, safe_skips=safe_skips,
            allow_readable_cover_review=degrade and not legacy_sources)
        map_format_targets = {}
        if document_map is not None:
            from .document_map_usage import add_map_format_sections
            map_format_targets, mapped_blocks = add_map_format_sections(document_map, planned_formats, format_ledger, blocks,
                extracted["requirements"], lambda block: _citation({key: block[key] for key in ("source_id", "block_id", "locator")}, blocks), _id)
            format_errors = [row for row in format_errors if row["reason"] not in {"unassigned_format_block", "unextracted_format_heading"}
                             or row.get("block_id") not in mapped_blocks]
            pending_cover_blocks = {row["block_id"] for row in format_ledger if row["status"] == "prescribed_cover_pending_review"}
            format_errors.extend({"reason": "document_map_unmapped_format_block", "block_id": row["block_id"]}
                                 for row in document_map["unmapped_format_blocks"]
                                 if row["block_id"] not in mapped_blocks and row["block_id"] not in pending_cover_blocks)
            format_errors.extend({"reason": "document_map_structure_needs_review", "block_ids": row["block_ids"]}
                                 for row in document_map.get("structural_findings", []) if row["block_ids"])
        _recognize_prescribed_cover(planned_formats, blocks, safe_skips)
        source_format_derivations = [{"format_id": f["format_id"], "source_proof": f["source_derivation"],
            "source_proof_sha256": f["source_derivation_sha256"], "requirement_refs": f["requirement_refs"],
            **({"source_continuation": f["source_continuation_derivation"]} if "source_continuation_derivation" in f else {})}
            for f in planned_formats if f.get("source_derivation")]
        _capture(ctx, "n3-source-format-derivations", {"items": source_format_derivations,
            "n2_candidate_mutation": False, "n2_formats_sha256": _hash(extracted["format_chapters"])})
        for row in format_ledger:
            record_decision("N3", "format_block_ownership", row["block_id"], row["status"],
                            (row.get("boundary_basis") or {}).get("reason", row["status"]),
                            source_id=row.get("source_id"), locator=row.get("locator"), format_id=row.get("format_id"),
                            source_role=row.get("source_role"), boundary=row.get("boundary_basis"),
                            source_layout_policy=row.get("source_layout_policy"))
        source_rules = {}
        for row in format_ledger:
            for handler in row.get("instruction_requirements", []):
                if handler.get("source_rule"):
                    rid = handler["requirement_id"]
                    _fail(rid in source_rules and source_rules[rid] != handler, "PREPARATION_SOURCE_RULE_CONFLICT")
                    source_rules[rid] = copy.deepcopy(handler)
        derived_requirements = [item["derived_requirement"] for item in source_rules.values() if item.get("derived_requirement")]
        existing_ids = {item["requirement_id"] for item in extracted["requirements"]}
        _fail(any(item["requirement_id"] in existing_ids for item in derived_requirements), "PREPARATION_SOURCE_RULE_CONFLICT")
        planned_requirements = [*extracted["requirements"], *derived_requirements]
        # This finite catalogue has an explicit contract-chapter scope. Other
        # document formats/chapters keep their existing planning paths; they do
        # not earn a claim that every possible contract field was checked.
        contract_scope_present = any(_CONTRACT_SOURCE_HEADING.fullmatch(block["text"]) for block in blocks.values()
                                     if block["source_id"] in {document["source_id"] for document in documents
                                                               if document.get("format") == "pdf"})
        contract_pending = contract_pending_plan(
            planned_requirements, parsed, manifest, readable_source_review=readable_source_review) if contract_scope_present else {
            "rule": "contract_pending_plan_v1", "derived_requirements": [], "bindings": {}, "binding_proofs": {},
            "derivations": {}, "errors": [], "n2_candidate_mutation": False,
            "catalog_summary": {"exhaustive": False, "coverage_status": "supported_contract_scope_not_detected"},
            "limitations": ["Only explicitly scoped native contract chapters are supported; other possible fields remain unclassified."]}
        _capture(ctx, "n3-contract-pending-plan", contract_pending)
        _fail(any(not degrade or row["reason"] not in READABLE_CONTRACT_REVIEW for row in contract_pending["errors"]),
              "CONTRACT_PENDING_REQUIRES_SOURCE_REVIEW")
        for row in contract_pending["errors"]:
            locations = [] if row.get("block_id") or row.get("requirement_id") else [block["block_id"] for block in blocks.values()
                if _CONTRACT_SOURCE_HEADING.fullmatch(block["text"]) and (not row.get("source_id") or block["source_id"] == row["source_id"])]
            format_errors.append({**row, **({"block_ids": locations} if locations else {})})
        if degrade:
            format_errors.extend(extracted.get("unresolved_source_review", []))
            format_errors.extend({"reason": "qualification_source_review", "block_ids": ids}
                for item in (review or {}).get("items", []) if item["kind"] == "qualification"
                and item["source_status"] in {"missing", "partial", "other_use_only"}
                and (ids := [ref["block_id"] for ref in item["refs"] if ref["block_id"] not in safe_skips]))
            format_errors.extend({"reason": "ungrounded_label_review", "requirement_id": item["requirement_id"], "citation": citation}
                for item in extracted["requirements"] for citation in item["citations"] if citation.get("ungrounded_label_warnings"))
            format_errors.extend({"reason": warning["reason"], "requirement_id": item["requirement_id"], "citation": citation,
                "block_id": warning.get("additional_block_id")}
                for item in extracted["requirements"] for citation in item["citations"] for warning in citation.get("source_review_warnings", [])
                if warning["reason"] != "safe_running_chrome_removed_from_citation")
            format_errors.extend({"reason": "shared_source_context_review", "requirement_id": item["requirement_id"],
                                  "citations": [citation["parent_context"], citation]}
                for item in extracted["requirements"] for citation in item["citations"] if citation.get("parent_context"))
        planned_requirements.extend(contract_pending["derived_requirements"])
        contract_source_review = contract_pending.get("source_review", {})
        planned_requirements.extend(contract_source_review.get("derived_requirements", []))
        contract_review_bindings = contract_source_review.get("bindings", {})
        contract_source_review_handling = []
        contract_bindings = contract_pending["bindings"]
        contract_pending_handling = []
        from .reviewed_source_actions import reviewed_source_actions
        reviewed_additions, reviewed_source_report = reviewed_source_actions(
            config.get("reviewed_source_actions"), blocks, documents, planned_requirements, safe_skips=safe_skips)
        planned_requirements.extend(reviewed_additions)
        reviewed_actions_by_id = {item["requirement_id"]: item for item in reviewed_source_report["items"]}
        _capture(ctx, "n3-reviewed-source-actions", reviewed_source_report)
        source_controls = collect_plan_controls(planned_requirements, blocks, units, documents, _native_source_span)
        global_control_ids = {item["requirement_id"] for item in source_controls["global_controls"]}
        global_control_handling = []
        _capture(ctx, "n3-source-component-controls", {"producer_version": PLANNING_VERSION,
            **source_controls, "n2_candidate_mutation": False,
            "n2_requirements_sha256": _hash(extracted["requirements"]), "status": "source_proven_pending_review"})
        _capture(ctx, "n3-preparation-source-rules", {"producer_version": PLANNING_VERSION,
            "derived_requirements": derived_requirements, "rules": list(source_rules.values()),
            "n2_candidate_mutation": False, "n2_requirements_sha256": _hash(extracted["requirements"]),
            "status": "pending_review"})
        writing_spaces = {}
        pending_response_bodies = set()
        pending_body_reports = []
        format_links = []
        remote_format_resolutions = []
        format_associations = []
        format_region_resolutions = []
        joint_formats = {}
        for result in extracted["window_results"]:
            if result["validated"]["format_status"] in {"unread", "conflict"}:
                format_errors.append({"reason": "window_format_unresolved", "window_id": result["window_id"]})
        for chapter in planned_formats:
            if (chapter["status"] != "prescribed" and not chapter.get("self_authored_scope") and
                    chapter.get("document_map_role") not in {"evidence_paste_area", "self_drafted_technical", "self_authored_commitment"}):
                format_errors.append({"reason": "format_chapter_unresolved", "format_id": chapter["format_id"], "citation": chapter["citation"]})
        if degrade or not format_errors:
            for requirement in planned_requirements:
                proof, error = _joint_response_formats(requirement, planned_formats, format_ledger, blocks, units,
                                                       documents, extracted["coverage"], safe_skips=safe_skips)
                if error:
                    format_errors.append(error)
                if proof:
                    format_associations.append(proof)
                    joint_formats[requirement["requirement_id"]] = {target["format_id"] for target in proof["targets"]}
        composition_procedures = {item["requirement_id"] for row in format_ledger
                                  if row.get("source_role") == "response_composition_heading"
                                  for item in row["instruction_requirements"] if item["response_mode"] == "procedure"}
        for requirement in planned_requirements:
            title = requirement.get("format_title")
            joint_ids = joint_formats.get(requirement["requirement_id"], set())
            matches = [chapter for chapter in planned_formats if chapter["format_id"] in joint_ids] if joint_ids else [
                chapter for chapter in planned_formats if title and _title_key(title) == _title_key(chapter["title"])
                and (degrade or not chapter.get("self_authored_scope"))]
            if not matches and not title and requirement["requirement_id"] not in composition_procedures:
                matches = [chapter for chapter in planned_formats if len(_title_key(chapter["title"])) >= 4 and
                           chapter.get("source_role") not in {"prescribed_cover", "self_authored_commitment"} and
                           _title_key(chapter["title"]) in _normal(requirement["text"])]
            if len(matches) > 1 and not joint_ids:
                format_errors.append({"reason": "ambiguous_grounded_format_title", "requirement_id": requirement["requirement_id"],
                                      "format_ids": [chapter["format_id"] for chapter in matches]})
            else:
                for chapter in matches:
                    if requirement["requirement_id"] not in chapter["requirement_refs"]:
                        chapter["requirement_refs"].append(requirement["requirement_id"])
                    format_links.append({"requirement_id": requirement["requirement_id"], "format_id": chapter["format_id"],
                        "basis": next(p["rule"] for p in format_associations if p["requirement_id"] == requirement["requirement_id"]) if joint_ids else
                                 "exact_source_title_after_number_prefix_normalization", "title": chapter["title"]})
        format_sources_complete = degrade or not format_errors
        for requirement in planned_requirements:
            if any(citation["block_id"] in safe_skips for citation in requirement["citations"]):
                format_errors.append({"reason": "requirement_anchor_is_page_footer", "requirement_id": requirement["requirement_id"]})
            unresolved = requirement["format_status"] in {"unread", "conflict"}
            needs_format = (requirement["format_status"] == "prescribed" or requirement["response_mode"] in {"table", "fixed_text"} or
                            requirement["response_mode"] == "factual_response" and bool(requirement.get("format_title")))
            region_resolution = _format_region_instruction(
                requirement, format_ledger, blocks, safe_skips=safe_skips) if format_sources_complete else None
            if region_resolution is not None:
                format_region_resolutions.append(region_resolution)
                needs_format = unresolved = False
            matching_formats = [chapter for chapter in planned_formats if requirement["requirement_id"] in chapter["requirement_refs"] or
                                (degrade or not chapter.get("self_authored_scope")) and
                                _title_key(requirement.get("format_title") or "") == _title_key(chapter["title"])]
            located = bool(matching_formats)
            if requirement["response_mode"] == "table":
                located = bool(matching_formats) and all(any(blocks[key]["kind"] == "table" for key in chapter["content_block_ids"])
                                                        for chapter in matching_formats)
                if len(matching_formats) > 1 and requirement["requirement_id"] not in joint_formats:
                    format_errors.append({"reason": "ambiguous_grounded_format_title", "requirement_id": requirement["requirement_id"],
                                          "format_ids": [chapter["format_id"] for chapter in matching_formats]})
                if requirement["requirement_id"] in joint_formats:
                    located = located and {chapter["format_id"] for chapter in matching_formats} == joint_formats[requirement["requirement_id"]]
            elif requirement["response_mode"] == "fixed_text":
                located = any(blocks[key]["kind"] == "paragraph" and blocks[key].get("text", "").strip() != chapter["title"].strip()
                              for chapter in matching_formats for key in chapter["content_block_ids"])
            elif requirement["response_mode"] == "factual_response" and needs_format:
                located = any(blocks[key]["kind"] == "table" or
                              (key != chapter["citation"]["block_id"] and blocks[key]["kind"] == "paragraph" and
                               bool(blocks[key].get("text", "").strip()) and
                               _title_key(blocks[key]["text"]) != _title_key(chapter["title"]))
                              for chapter in matching_formats for key in chapter["content_block_ids"])
            if (format_sources_complete and located and len(matching_formats) == 1 and
                    requirement["format_status"] == "unread"):
                resolution = _remote_format_resolution(requirement, matching_formats[0], format_ledger,
                    blocks, windows, documents, extracted["coverage"])
                if resolution is not None:
                    remote_format_resolutions.append(resolution)
                    unresolved = False
            if (format_sources_complete and not matching_formats and requirement["response_mode"] == "fixed_text" and
                    requirement["category"] in {"qualification", "commercial"} and
                    requirement["format_status"] == "not_prescribed" and not requirement.get("format_title")):
                # The source requirement is read; the bidder's complete
                # declaration is missing. Preserve every facet as pending,
                # without drafting a claim or classifying it as a procedure.
                needs_format = False
                pending_response_bodies.add(requirement["requirement_id"])
            if unresolved or (needs_format and not located):
                format_errors.append({"reason": "required_response_format_unresolved", "requirement_id": requirement["requirement_id"],
                                      "citations": requirement["citations"]})
            if requirement["response_mode"] == "writing" and requirement["category"] == "technical":
                for chapter in matching_formats:
                    evidence = _writing_space(requirement, chapter, blocks, safe_skips=safe_skips)
                    if not evidence:
                        format_errors.append({"reason": "technical_writing_space_not_grounded", "requirement_id": requirement["requirement_id"],
                                              "format_id": chapter["format_id"], "citation": chapter["citation"]})
                    else:
                        writing_spaces[(chapter["format_id"], requirement["requirement_id"])] = evidence
        fatal_format_errors = [row for row in format_errors if row["reason"] in CORRUPT_FORMAT_FINDINGS]
        format_status = "failed" if fatal_format_errors or (format_errors and not degrade) else "ok_with_issues" if format_errors else "complete"
        for row in format_errors:
            record_decision("N3", "format_source_validation", row.get("requirement_id") or row.get("format_id")
                            or row.get("block_id") or row.get("window_id") or "tender",
                            "blocked" if not degrade or row["reason"] in CORRUPT_FORMAT_FINDINGS else "review_pending",
                            row["reason"], format_id=row.get("format_id"), format_ids=row.get("format_ids"),
                            block_id=row.get("block_id"), block_ids=row.get("block_ids"),
                            source=_decision_citation(row["citation"]) if isinstance(row.get("citation"), dict) else None)
        _capture(ctx, "n3-format-associations", {"producer_version": PLANNING_VERSION, "items": format_associations,
            "errors": format_errors, "n2_candidate_mutation": False, "n2_requirements_sha256": _hash(extracted["requirements"]),
            "status": format_status if format_errors else "source_proven" if format_associations else "not_needed"})
        _capture(ctx, "n3-format-coverage", {"producer_version": PLANNING_VERSION, "blocks": format_ledger,
                                             "self_authored_commitment_scopes": [f["self_authored_scope"] for f in planned_formats
                                                                               if f.get("self_authored_scope")],
                                             "format_associations": format_associations,
                                             "format_region_resolutions": format_region_resolutions,
                                             "remote_format_resolutions": remote_format_resolutions,
                                             "errors": format_errors, "status": format_status})
        _fail(bool(fatal_format_errors) and degrade, "REQUIRED_FORMAT_UNREAD_OR_CORRUPTED")
        _fail(bool(format_errors) and not degrade, "REQUIRED_FORMAT_UNRESOLVED")
        contract_orphans = ContractOrphanRouter(document_map if degrade else None, blocks, units,
                                                expected_requirements, planned_formats, safe_skips)
        resolver_records = []
        if degrade and document_map is not None:
            from .bounded_resolver import resolve_format_findings
            preliminary = format_review_findings(format_errors, blocks, planned_requirements, planned_formats, windows,
                                                 safe_skips=safe_skips)
            bindable_reasons = {"required_response_format_unresolved", "ambiguous_grounded_format_title",
                                "joint_deviation_format_pair_unresolved", "numbered_quotation_format_pair_unresolved"}
            unique_questions = {}
            for row in preliminary:
                if row.get("candidate_source_review_pending"):
                    continue
                if (is_orphan_finding(row) and not row["requirement_refs"] and row["source_block_ids"] and
                        all(appendix_without_resolver(contract_orphans.decision(key)) for key in row["source_block_ids"])):
                    continue
                if row["reason"] in {*bindable_reasons, "unassigned_format_block", "document_map_unmapped_format_block",
                                     "unresolved_source_review", "contract_scope_not_proven",
                                     "contract_review_scope_or_reading_not_proven"} and row["source_block_ids"]:
                    key = tuple(row["requirement_refs"] or row["source_block_ids"])
                    unique_questions.setdefault(key, row)
            questions = sorted(unique_questions.values(), key=lambda row: (row["reason"] not in bindable_reasons,
                not row["requirement_refs"]))
            resolver_records = resolve_format_findings(ctx, questions, document_map, blocks, planned_requirements,
                call_json=resolver_call, max_calls=config.get("bounded_resolver_max_calls", 6), deterministic=True)
            questions_by_id = {row["finding_id"]: row for row in questions}
            formats_by_id = {row["format_id"]: row for row in planned_formats}
            confirmed_bindings = {}
            conflicting = set()
            owned_blocks = {key for chapter in planned_formats for key in chapter["content_block_ids"]}
            resolved_blocks = set()
            for record in resolver_records:
                candidate = record["candidate"]
                if not record["verified"]:
                    continue
                action = candidate["action"]
                question = questions_by_id[record["finding_id"]]
                keys = question["source_block_ids"]
                disposition = record.get("disposition")
                if disposition == "contract_blank_pending_value":
                    record["applied"] = "original_blank_preserved_pending_value"
                    continue
                if action == "bind_format_sections":
                    binding = record.get("binding")
                    if not binding:
                        continue
                    targets = tuple(map_format_targets.get(key) for key in binding["target_section_keys"])
                    if any(target is None for target in targets) or len(set(targets)) != len(targets):
                        continue
                    rid = binding["requirement_id"]
                    if disposition == "needs_human_confirm" or any(formats_by_id[target].get("self_authored_scope") for target in targets):
                        format_errors.append({"reason": "bounded_format_binding_pending_review", "requirement_id": rid,
                                              "format_ids": list(targets)})
                        record["applied"] = "pending_relationship_only"
                        continue
                    if disposition != "bind":
                        continue
                    if rid in confirmed_bindings and confirmed_bindings[rid] != targets:
                        conflicting.add(rid)
                    else:
                        confirmed_bindings[rid] = targets
                    continue
                if disposition != "apply_advisory":
                    continue
                if any(appendix_only(contract_orphans.decision(key)) for key in keys):
                    record["applied"] = "contract_original_retained_for_review"
                    continue
                if action == "mark_covered_by_existing_requirement" and question["reason"] == "unresolved_source_review":
                    resolved_blocks.update((question["reason"], key) for key in keys)
                    record["applied"] = True
                if action != "attach_to_neighbor_section":
                    continue
                target = map_format_targets.get(candidate["target_ids"][0])
                if target is None or formats_by_id[target].get("self_authored_scope"):
                    continue
                if action == "attach_to_neighbor_section":
                    chapter = formats_by_id[target]
                    if (chapter["status"] != "prescribed" or chapter.get("document_map_role") != "prescribed_letter"
                            or set(keys) & owned_blocks or any(blocks[key]["kind"] != "paragraph" for key in keys)):
                        continue
                    chapter["content_block_ids"] = sorted([*chapter["content_block_ids"], *keys], key=lambda key: blocks[key]["ordinal"])
                    owned_blocks.update(keys)
                    resolved_blocks.update((question["reason"], key) for key in keys)
                    record["applied"] = True
            for rid, targets in confirmed_bindings.items():
                if rid in conflicting or any(row.get("requirement_id") == rid and row["reason"] not in {
                    *bindable_reasons, "ungrounded_label_review"} for row in format_errors):
                    continue
                for chapter in planned_formats:
                    chapter["requirement_refs"] = [ref for ref in chapter["requirement_refs"] if ref != rid]
                for target in targets:
                    formats_by_id[target]["requirement_refs"].append(rid)
                    format_links.append({"requirement_id": rid, "format_id": target, "basis": "bounded_resolver_source_checked",
                                         "title": formats_by_id[target]["title"]})
                joint_formats[rid] = set(targets)
                format_errors = [row for row in format_errors if row.get("requirement_id") != rid or row["reason"] not in bindable_reasons]
            format_errors = [row for row in format_errors if row.get("candidate_source_review_pending")
                             or (row["reason"], row.get("block_id")) not in resolved_blocks]
            _capture(ctx, "n3-bounded-resolver-report", {"decisions": resolver_records})
        degraded_requirements = {row["requirement_id"] for row in format_errors if degrade and row.get("requirement_id")
                                 and row["reason"] not in {"ungrounded_label_review", "table_continuation_unproven_source_review"}}
        recall_handled = {}
        for route, bindings in (("source_bound_contract_pending", contract_bindings),
                                ("source_bound_contract_review", contract_review_bindings),
                                ("source_bound_preparation_action", source_rules),
                                ("source_bound_reviewed_action", reviewed_actions_by_id)):
            for rid, binding in bindings.items():
                recall_handled[rid] = {"route": route, "binding_sha256": _hash(binding)}
        material_report = _material_match_report(ctx, planned_requirements, manifest, parsed,
            recall_settings=config.get("semantic_material_recall"), recall_handled=recall_handled)
        if decisions_active():
            _record_material_queries(material_report)
        sources = copy.deepcopy(manifest["sources"])
        source_map = {item["source_id"]: item for item in sources}
        facts = _fact_index(manifest, limited_tender_scope=bool(parsed.get("coverage", {}).get("diagnostic_pdf_range")))
        from .bidder_form_slots import (bidder_address_context, bidder_authorization_form, bidder_form, bidder_form_slots, bidder_profile_form,
                                        bid_term_field, bid_term_pending_issue, bid_term_review_requirements, frozen_bidder_values,
                                        historical_record_form, TENDER_FORM_FIELDS)
        polish_forms = config.get("organize_response", degrade)
        bidder_values = frozen_bidder_values(facts, source_map, manifest["company"]["name"])
        fact_map = {fact["fact_id"]: fact for fact in facts}
        requirements, details = [], {}
        sections, tables, attachments, issues, references = [], [], [], [], []
        prescribed_cover_section_id = None
        table_owners, attachment_owners, section_formats = {}, {}, {}
        placements, table_reports, attachment_reports = [], [], []
        withheld_proof_routes = set()
        deferred_table_issues = []
        writing_space_reports = []
        instruction_omissions = []
        factual_response_reports = []

        def scoped_source(citation):
            source_proof = reviewed_continuations.get(citation.get("table_continuation_proof_sha256"))
            checked = _citation(_wire_citation(citation), blocks, safe_skips, list(clause_by_id.values()),
                                table_continuations + [source_proof] if source_proof else table_continuations, table_rows,
                                readable_source_review=readable_source_review)
            source_id = _id("SCOPE-", checked)
            if source_id not in source_map:
                parent = source_map[checked["source_id"]]
                item = {**parent, "source_id": source_id,
                        "locator": f"{checked['locator']}; basis={checked['basis']}; {'selected_row_view_chars' if checked.get('table_row_id') else 'chars'}[{checked['start']}:{checked['end']}]; quote_sha256={checked['quote_sha256']}"}
                if checked.get("cell_refs"):
                    item["locator"] += "; cells=" + ",".join(
                        (cell["block_id"] + ":" if cell.get("block_id") else "") + f"r{cell['row']}c{cell['column']}"
                        for cell in checked["cell_refs"])
                if checked.get("block_ids"):
                    item["locator"] += "; through=" + checked["end_locator"] + "; blocks=" + ",".join(checked["block_ids"])
                if checked.get("table_row_proof_sha256") in reviewed_row_hashes:
                    item["locator"] += "; reviewed_row_proof_sha256=" + checked["table_row_proof_sha256"]
                SourceRef.model_validate(item)
                source_map[source_id] = item
                sources.append(item)
            return source_id

        from .project_identity import derive_project_number, derive_tender_form_identity

        tender_identity_facts, tender_identity_report = derive_tender_form_identity(parsed, manifest, scoped_source, document_map)
        number_facts, identity_report = derive_project_number(parsed, manifest, facts, scoped_source, degrade=True)
        tender_identity_facts.extend(number_facts)
        project = manifest["project"]
        if project_fact := next((fact for fact in tender_identity_facts if fact["label"] == "project_name"), None):
            project = {**project, "name": project_fact["value"], "source_refs": project_fact["source_refs"]}
            for fact in facts:
                if fact["fact_id"].startswith("F-INPUT-") and fact["label"] == "项目名称":
                    fact.update(value=project["name"], source_refs=project["source_refs"])
        record_decision("N3", "project_display_name", "project_name", "selected",
                        "unique_tender_project_name" if project_fact else
                        "retain_frozen_project_input_without_unique_tender_name", value_preview=project["name"][:120],
                        source_refs=project["source_refs"], source_fact_id=project_fact["fact_id"] if project_fact else None,
                        input_source_refs=manifest["project"]["source_refs"],
                        tender_identity_status=tender_identity_report["project_name"]["status"])
        bidder_values.update({fact["label"]: fact["value"] for fact in tender_identity_facts})
        fact_map.update({fact["fact_id"]: fact for fact in tender_identity_facts})
        _capture(ctx, "n3-project-identity", identity_report)
        _capture(ctx, "n3-tender-form-identity", tender_identity_report)

        context_derivations, source_context_proofs = {}, {}
        for row in format_ledger:
            for handler in row.get("instruction_requirements", []):
                derivation = handler.get("source_context_derivation")
                if derivation:
                    rid = handler["requirement_id"]
                    _fail(rid in context_derivations and context_derivations[rid] != derivation,
                          "SOURCE_CONTEXT_DERIVATION_AMBIGUOUS")
                    context_derivations[rid] = derivation

        deposit_routes, deposit_requirements = {}, {}
        for raw in planned_requirements:
            citations = raw.get("citations", [])
            _fail(not citations or any(c["quote"] != raw["text"] for c in citations), "REQUIREMENT_CITATION_MISMATCH")
            requirement = {key: raw[key] for key in ("requirement_id", "text", "category", "mandatory", "response_mode")}
            # Source equivalence and ownership were rebuilt from N1 during the N2 merge check.
            annex_citations = raw.get("equivalent_annex_citations", [])
            requirement["source_refs"] = list(dict.fromkeys(scoped_source(c) for c in [*citations, *annex_citations]))
            requirement["source_contexts"] = []
            if raw["requirement_id"] in context_derivations:
                payload = {**context_derivations[raw["requirement_id"]], "child_source_refs": requirement["source_refs"]}
                proof_sha = context_digest(payload)
                proof = {**payload, "proof_id": "CTXP-" + proof_sha[:24], "proof_sha256": proof_sha}
                source_context_proofs[proof["proof_id"]] = SourceContextProof.model_validate(proof).model_dump(mode="json")
                for parent in proof["scope_members"]:
                    block = blocks[parent["block_id"]]
                    operator = source_context_operator(block["text"])
                    context = {"kind": "applicability_condition" if operator == "service_applicability" else "assembly_constraint",
                        "operator": operator, "text": block["text"], "parent_block_id": block["block_id"],
                        "source_refs": [scoped_source({key: block[key] for key in ("source_id", "block_id", "locator")})],
                        "proof_ref": proof["proof_id"], "proof_sha256": proof_sha, "review_status": "not_checked"}
                    context["context_id"] = "CTX-" + context_digest(context)[:24]
                    requirement["source_contexts"].append(RequirementSourceContext.model_validate(context).model_dump(mode="json"))
            requirements.append(requirement)
            # The original N2 observation is immutable; only N3's derived
            # planning view adopts a separately captured source resolution.
            details[raw["requirement_id"]] = ({**raw, "format_status": "prescribed"} if any(
                item["requirement_id"] == raw["requirement_id"] for item in remote_format_resolutions) else raw)
            if (degrade and (payment := _deposit_payment_writing_scope(details[raw["requirement_id"]], blocks))
                    and source_map[payment["source_id"]]["kind"] == "tender"):
                payment_ref = scoped_source(payment)
                payment_id = _id("R-PREP-", ["bidder_deposit_payment", payment_ref])
                if payment_id not in deposit_requirements:
                    deposit_requirements[payment_id] = {**requirement, "requirement_id": payment_id,
                        "text": payment["quote"], "category": "procedure", "response_mode": "procedure",
                        "source_refs": [payment_ref], "source_contexts": []}
                    details[payment_id] = {**raw, "requirement_id": payment_id, "text": payment["quote"],
                        "category": "procedure", "response_mode": "procedure", "citations": [payment],
                        "required_fact_labels": [], "attachment_keywords": [], "reference_keywords": []}
                deposit_routes[raw["requirement_id"]] = payment_id
        requirements.extend(deposit_requirements.values())

        term_review_refs = bid_term_review_requirements(requirements) if polish_forms else {}
        composition_checks, technical_reference_checks = {}, {}
        for row in format_ledger:
            route = row.get("navigation_route", {})
            if route.get("status") != "destination_needs_source_review":
                continue
            if row.get("source_role") == "response_composition_entry":
                checks, quotes = composition_checks, [route["source_text"]]
            elif row.get("source_role") == "response_preparation_instruction":
                checks = technical_reference_checks
                quotes = route["reference_texts"]
            else:
                continue
            for rid in route["requirement_ids"]:
                for quote in quotes:
                    if quote in details[rid]["text"]:
                        checks.setdefault(rid, {}).setdefault(quote, None)

        def reference_check_instruction(quotes):
            references_text = "、".join(f"“{quote}”" for quote in quotes)
            return f"查明{references_text}所指技术文件的原件和版本。核对适用内容并记录对应的响应正文位置。"

        def base_review_action(requirement):
            commercial = requirement["category"] == "commercial"
            return {"action_id": _id("RA-", requirement["requirement_id"]),
                "kind": "commercial_constraint" if commercial else "procedure",
                "status": "not_checked" if commercial else "pending_manual",
                "requirement_refs": [requirement["requirement_id"]], "source_refs": requirement["source_refs"],
                "source_requirement": requirement["text"],
                "instruction": "按来源规则核对本项目明确输入；尚未判断满足，不以规则值代替报价或履约承诺。" if commercial else
                               "按来源要求线下办理并核对；本记录不代表事项已经完成。"}

        review_actions = []
        for requirement in requirements:
            if requirement["response_mode"] != "procedure":
                continue
            review_actions.append(base_review_action(requirement))
            if requirement["requirement_id"] in deposit_requirements:
                review_actions[-1]["instruction"] = (
                    "按招标原件核对保证金金额和可选方式，完成所选方式的办理，"
                    "将对应凭证编入招标指定位置并复核到账或保函状态。金额、方式及办理结果须由经办人确认。")
            rule = source_rules.get(requirement["requirement_id"])
            if rule:
                action = review_actions[-1]
                action["source_scope_status"] = rule["source_scope_status"]
                action["source_scope_contexts"] = []
                for key in rule["source_scope_block_ids"]:
                    block = blocks[key]
                    action["source_scope_contexts"].append({"text": block["text"], "source_ref": scoped_source(
                        {field: block[field] for field in ("source_id", "block_id", "locator")})})
                action["instruction"] = {
                    "additional_materials_review": "核对招标另列的具体资料要求，并线下决定是否补充其他材料；未认定材料齐备，不据此生成新的证明、事实或承诺。",
                    "unsupplied_format_permission": "只对已独立证成未提供格式的内容使用默认版式；原有指定格式必须保留，未读或冲突不能据此解除。",
                    "manual_signing_submission": "线下核对封面签署、盖章及递交事项；适用父层范围仍未确定，本项不用于选择正文、报价或判定资格，尚未执行任何事项。",
                }[rule["source_rule"]]
            if requirement["requirement_id"] in contract_bindings:
                action = review_actions[-1]
                action["instruction"] = "按保留的完整合同原文逐项明确待约定字段及来源回指；甲方信息由甲方确认，未确定值或适用性，不将本记录视为已履行或已满足。"
            if requirement["requirement_id"] in reviewed_actions_by_id:
                review_actions[-1]["instruction"] = reviewed_actions_by_id[requirement["requirement_id"]]["instruction"]
            rid = requirement["requirement_id"]
            if rid in composition_checks:
                entries = "、".join(composition_checks[rid])
                review_actions[-1]["instruction"] += (
                    f" 清单中的{entries}仍待核对。逐项确认应采用的原文表式、证明原件或正文位置。")
            if rid in technical_reference_checks:
                review_actions[-1]["instruction"] += " " + reference_check_instruction(technical_reference_checks[rid])

        def issue(section, refs, title, reason, action):
            value = {"issue_id": f"M-{len(issues) + 1:03d}", "title": title, "section_id": section["section_id"],
                     "requirement_refs": list(dict.fromkeys(refs)), "reason": reason, "action": action,
                     "source_requirement": "；".join(details[ref]["text"] for ref in refs), "severity": "missing"}
            issues.append(value)
            return value["issue_id"]

        def adopt_facts_or_mark_missing(section, rid, detail):
            labels = detail.get("required_fact_labels", [])
            current_status = (detail["response_mode"] == "factual_response" and
                              bool(_CURRENT_ELIGIBILITY_STATUS.search(detail["text"])))
            decisions = []
            for label in labels:
                if (_normal(label) == "乙方名称" and re.search(r"[（(]\s*乙方名称\s*[）)]", detail["text"])):
                    decisions.append({"label": label, "candidate_fact_ids": [], "adopted_fact_ids": [],
                        "status": "known_company_pending_manual_entry", "available_company": copy.deepcopy(manifest["company"])})
                    marker = issue(section, [rid], label + "待补", "原合同字段尚未填写，已有公司名称可供填写。",
                                   "在原合同“（乙方名称）”字段线下填写“" + manifest["company"]["name"] + "”。")
                    record_decision("N3", "factual_response", rid, "pending", "explicit_contract_company_slot_requires_manual_entry",
                                    section_id=section["section_id"], field=label, issue_id=marker,
                                    company_source_refs=manifest["company"]["source_refs"])
                    continue
                matches = _label_facts(label, facts, source_map, manifest.get("source_roles", {}),
                                       require_project_input=current_status, decision_subject=rid,
                                       section_id=section["section_id"])
                decisions.append({"label": label,
                    "candidate_fact_ids": [fact["fact_id"] for fact in facts if _canonical(fact["label"]) == _canonical(label)],
                    "adopted_fact_ids": [matches[0]["fact_id"]] if matches else [],
                    "status": "source_fact_selected_for_review" if matches else "missing_unique_eligible_fact"})
                if matches:
                    if matches[0]["fact_id"] not in section["fact_refs"]:
                        section["fact_refs"].append(matches[0]["fact_id"])
                    record_decision("N3", "factual_response", rid, "selected", "unique_eligible_fact",
                                    section_id=section["section_id"], field=label[:120], fact_id=matches[0]["fact_id"],
                                    source_refs=matches[0]["source_refs"])
                else:
                    issue(section, [rid], label + "待补", "冻结资料中无唯一、可采用的明确事实值。", "补充该字段原件或本项目明确输入。")
            if not labels:
                issue(section, [rid], "事实响应资料待完善", "该要求不是可自由起草的技术方法，且无明确可填字段。", "补充有来源的事实或指定响应格式。")
            if detail["response_mode"] == "factual_response":
                factual_response_reports.append({"requirement_id": rid, "section_id": section["section_id"],
                    "adoption_policy": "explicit_project_status_input_required" if current_status else "source_backed_unique_fact",
                    "semantic_review": "requires_source_review", "decisions": decisions,
                    "status": "no_fact_labels_pending_manual" if not labels else "facts_checked_for_eligibility"})

        def new_section(identity, title, refs, level=1, source_refs=None):
            section = {"section_id": _id("SEC-", identity), "title": title, "kind": "facts",
                       "requirement_refs": list(dict.fromkeys(refs)), "source_refs": source_refs or [],
                       "fact_refs": [], "table_refs": [], "attachment_refs": [], "writing_tasks": [],
                       "fixed_content": [], "nonwriting_requirement_refs": [], "level": level,
                       "start_on_new_page": False, "render_body": True}
            sections.append(section)
            return section

        assigned = set()
        format_outline = []
        for chapter in sorted(planned_formats, key=lambda value: blocks[value["citation"]["block_id"]]["ordinal"]):
            title_key = _title_key(chapter["title"])
            refs = list(dict.fromkeys([*chapter["requirement_refs"],
                         *(r["requirement_id"] for r in planned_requirements if not chapter.get("self_authored_scope")
                           and _title_key(r.get("format_title") or "") == title_key)]))
            refs = [ref for ref in refs if (ref not in assigned or chapter["format_id"] in joint_formats.get(ref, set()))
                    and (not degrade or ref not in joint_formats or chapter["format_id"] in joint_formats[ref])]
            if degrade:
                refs = [ref for ref in refs if ref not in degraded_requirements and not chapter.get("self_authored_scope")
                        or ref in (chapter.get("self_authored_scope") or {}).get("requirement_refs", [])]
            # The prescribed chapter itself is a grounded structural obligation,
            # even if no semantic requirement was extracted beside its heading.
            structural_citation = chapter["citation"]
            if chapter.get("source_role") == "prescribed_cover":
                cover_ids = [item["block_id"] for item in chapter["cover_source_proof"]["members"]]
                refs = [ref for ref in refs if details[ref]["response_mode"] in {"fixed_text", "procedure"} and
                        (not degrade or all(set(citation.get("block_ids") or [citation["block_id"]]).issubset(cover_ids)
                                           for citation in details[ref].get("citations", [])))]
                first = blocks[cover_ids[0]]
                structural_citation = _citation({"source_id": first["source_id"], "block_id": cover_ids[0],
                    "locator": first["locator"], "block_ids": cover_ids}, blocks, safe_skips)
            structural_id = _id("R-FORM-", [chapter["format_id"], structural_citation])
            structural = {"requirement_id": structural_id, "text": structural_citation["quote"],
                          "category": "fixed_table" if any(blocks[key]["kind"] == "table" for key in chapter["content_block_ids"]) else "procedure",
                          "mandatory": True, "response_mode": "fixed_text",
                          "source_refs": [scoped_source(structural_citation)]}
            requirements.append(structural)
            details[structural_id] = {**structural, "format_status": chapter["status"]}
            refs.append(structural_id)
            level = chapter["level"]
            if degrade:
                heading = _response_heading(chapter["title"])
                if heading and heading[1] is not None:
                    level = heading[1]
            section = new_section(chapter["format_id"], chapter["title"], refs, level, structural["source_refs"])
            while format_outline and format_outline[-1][0] >= level:
                format_outline.pop()
            parent_title = format_outline[-1][1] if format_outline else ""
            format_outline.append((level, chapter["title"]))
            record_decision("N3", "source_format_section", section["section_id"], "placed", "grounded_format_heading",
                            format_id=chapter["format_id"], level=level, source_level=chapter["level"],
                            source=_decision_citation(structural_citation), chapter_source_role=chapter.get("source_role"),
                            requirement_refs=refs, title=chapter["title"][:120], parent_title=parent_title[:120],
                            source_status=chapter["status"])
            if chapter.get("source_role") == "response_navigation":
                section["document_role"] = "review" if config.get("organize_response", degrade) else "response"
            if chapter.get("source_role") == "prescribed_cover":
                _fail(prescribed_cover_section_id is not None, "MULTIPLE_PRESCRIBED_COVERS")
                prescribed_cover_section_id = section["section_id"]
                title_slots = bidder_form_slots(chapter["title"], cover=True) if polish_forms else []
                if polish_forms and (has_fill_marker(chapter["title"]) or any(
                        field not in bidder_values for _, _, field, _ in title_slots)):
                    if any(field == "project_name" and field in bidder_values for _, _, field, _ in title_slots):
                        issue(section, refs, "封面标段或签章待确认", "项目名称已由招标原件确认，保留标段与签署位置。",
                              "选定本次投标标段，核对封面签署人、盖章及日期后按原格式办理。")
                    else:
                        issue(section, refs, "封面标题字段待填写", "保留原件标题及填空位置。",
                              "逐项核对本次项目和标段，按指定格式填写已确认的信息。")
            section_formats[section["section_id"]] = chapter["status"]
            assigned.update(refs)
            self_authored = chapter.get("self_authored_scope")
            if self_authored is not None:
                from .source_format_scope import self_authored_commitment_content

                source_rids = set(self_authored["requirement_refs"])
                _fail(set(refs) != source_rids | {structural_id} or any(
                    details[rid]["response_mode"] != "fixed_text" or
                    rid in contract_bindings or rid in contract_review_bindings or
                    rid in global_control_ids or rid in pending_response_bodies
                    for rid in source_rids), "SELF_AUTHORED_COMMITMENT_RESPONSE_ROUTING_CONFLICT")
                section["fixed_content"] = self_authored_commitment_content(
                    self_authored, blocks, scoped_source, structural["source_refs"])
                section["source_refs"] = list(dict.fromkeys(
                    ref for item in section["fixed_content"] for ref in item["source_refs"]))
                section["nonwriting_requirement_refs"] = list(refs)
                marker = issue(section, refs, "自拟承诺逐项核实及签章待办",
                    "招标原文列有具体义务并允许自拟格式，每项仍需公司核实和确认。",
                    "对照原文逐项核实公司实际情况，确认完整承诺正文后线下填写签章栏及日期。")
                next(value for value in issues if value["issue_id"] == marker)["source_requirement"] = structural_citation["quote"]
                pending_body_reports.append({"section_id": section["section_id"], "requirement_refs": refs,
                    "source_refs": section["source_refs"], "source_requirement": structural_citation["quote"],
                    "decision": "self_authored_commitment_pending_company_confirmation", "issue_id": marker,
                    "source_proof_sha256": self_authored["proof_sha256"], "status": "pending_manual",
                    "satisfaction_status": "not_determined"})
                continue
            permission_blocks = {key for (format_id, _), citations in writing_spaces.items()
                                 if format_id == chapter["format_id"] for citation in citations
                                 for key in citation.get("block_ids", [citation["block_id"]])}
            body_blocks = [blocks[key] for key in chapter["content_block_ids"]
                           if blocks[key].get("text", "").strip() and blocks[key]["text"].strip() != chapter["title"].strip()]
            instruction_only = bool(body_blocks) and all(block["kind"] == "paragraph" and (
                _signable_drafting_instruction_only(block["text"]) or _writing_instruction_only(block["text"]))
                for block in body_blocks)
            company_form = polish_forms and bidder_form(chapter["title"], cover=section["section_id"] == prescribed_cover_section_id,
                                                       parent_title=parent_title)
            historical_form = historical_record_form(chapter["title"])
            authorization_form = bidder_authorization_form(chapter["title"])
            bidder_address = True if (section["section_id"] == prescribed_cover_section_id or
                                      bidder_profile_form(chapter["title"])) else None
            for block_id in chapter["content_block_ids"]:
                block = blocks[block_id]
                source_ref = scoped_source({"source_id": block["source_id"], "block_id": block_id,
                                            "locator": block["locator"], "quote": block["text"]}) if block.get("text", "").strip() else block["source_id"]
                if block["kind"] == "paragraph":
                    if not block.get("text", "").strip() or block["text"].strip() == chapter["title"].strip():
                        continue
                    if block_id in permission_blocks and _writing_instruction_only(block["text"]):
                        # This is the grounded permission to draft, not text
                        # that the final bidder should present as its answer.
                        instruction_omissions.append({"format_id": chapter["format_id"], "block_id": block_id,
                            "source_ref": source_ref, "basis": "whole_grounded_drafting_instruction",
                            "text_sha256": hashlib.sha256(block["text"].encode()).hexdigest()})
                        continue
                    if instruction_only and (_signable_drafting_instruction_only(block["text"]) or _writing_instruction_only(block["text"])):
                        # The section and the original instruction remain
                        # accounted for, but no declaration body was supplied.
                        # This route never licenses writing a company fact.
                        instruction_omissions.append({"format_id": chapter["format_id"], "block_id": block_id,
                            "source_ref": source_ref, "basis": "whole_drafting_instruction_body_pending",
                            "text_sha256": hashlib.sha256(block["text"].encode()).hexdigest()})
                        marker = issue(section, refs, "本章节完整响应正文待补", "原文仅提供编写说明，尚无可装配的承诺或响应正文。",
                                       "依据全部招标要求补充完整正文，核实公司声明并按原文完成签字盖章；不能只提交编写说明。")
                        next(value for value in issues if value["issue_id"] == marker)["source_requirement"] = block["text"]
                        pending_body_reports.append({"section_id": section["section_id"], "requirement_refs": refs,
                            "source_refs": [source_ref], "source_instruction": block["text"],
                            "decision": "instruction_preserved_as_evidence_body_missing", "issue_id": marker,
                            "satisfaction_status": "not_determined"})
                        continue
                    section["fixed_content"].append({"kind": "paragraph", "text": block["text"], "source_refs": [source_ref]})
                    slots = []
                    if polish_forms and not historical_form:
                        bidder_address = bidder_address_context(block["text"], bidder_address)
                        slots = bidder_form_slots(block["text"], bidder_address,
                            identity_form="身份证明" in chapter["title"], authorization=authorization_form,
                            letter=bool(re.search(r"投标函|响应函", chapter["title"])),
                            cover=section["section_id"] == prescribed_cover_section_id,
                            profile=bidder_profile_form(chapter["title"]), prescribed=True)
                        if not company_form:
                            slots = [slot for slot in slots if slot[2] in TENDER_FORM_FIELDS]
                    cover_blank = (chapter.get("source_role") == "prescribed_cover" and (
                        re.fullmatch(r"[^：:\n]{1,60}[：:]\s*", block["text"]) or
                        re.fullmatch(r"\s*年\s*月\s*日\s*", block["text"]) or "盖单位章" in block["text"]))
                    if signing_exemption_clauses(block["text"]):
                        marker_id = issue(section, refs, "指定格式及免签章范围待核",
                                          "招标原文明示免签章范围，指定文字格式已保留。",
                                          "按原文核对免签章的适用范围及填写内容的真实性。")
                        next(item for item in issues if item["issue_id"] == marker_id)["source_requirement"] = block["text"]
                    elif (authorization_form and section.get("document_role", "response") == "response" and
                          (printed_name := _bidder_unit_seal_name(block["text"])) is not None):
                        known_name = bidder_values.get("company_name")
                        if known_name and (not printed_name or printed_name == known_name):
                            reason = "本次投标主体名称已有核定来源，原件此行仍要求加盖单位章。"
                            action = "按原件在该授权表的投标主体栏加盖本单位章。"
                        else:
                            reason = "原件此行要求加盖单位章，本次投标主体名称仍需核对。"
                            action = "先核对本次投标主体名称及原表已有文字，再按原件在该栏加盖本单位章。"
                        issue(section, refs, "授权表投标主体单位盖章待办理", reason, action)
                        issues[-1]["source_requirement"] = block["text"]
                    elif re.search(r"签字|盖章", block["text"]) or (
                            cover_blank and "盖单位章" in block["text"]):
                        issue(section, refs, "指定文字格式仍有待填写或签章字段",
                              "原文格式已保留，空白、日期和签章状态待核。",
                              "按原格式填写明确输入，核对签章适用范围后办理。")
                    elif (has_fill_marker(block["text"]) or cover_blank or slots) and not (
                            slots and all(field in bidder_values and not signing for _, _, field, signing in slots)):
                        issue(section, refs, "指定文字格式待填写", "招标指定文字格式已保留，填报内容待核。",
                              "按原格式填写已核实的信息，并确认所填内容的真实性。")
                elif block["kind"] == "table":
                    _fail(block_id in table_owners, "PRESCRIBED_TABLE_MULTIPLE_OWNERS")
                    table_owners[block_id] = section["section_id"]
                    rows, merges, covered = _raw_grid(block)
                    protect_bid_terms = polish_forms and not historical_form and section.get("document_role") != "review"
                    fills, report = _table_mapping(ctx, block, facts, source_map, manifest.get("source_roles", {}),
                                                   call_json, config, protect_bid_terms=protect_bid_terms)
                    if polish_forms:
                        fills.update(_tender_form_grid_fills(rows, merges, covered, tender_identity_facts,
                                                              historical=historical_form))
                    if polish_forms and bidder_profile_form(chapter["title"]):
                        fills.update(_bidder_profile_grid_fills(rows, merges, covered, facts, bidder_values, source_map))
                    fills, guard = _guard_historical_table_fills(block, blocks, fills, fact_map, manifest,
                        section_heading=blocks[chapter["citation"]["block_id"]])
                    report.update(filled_count=len(fills), context_guard=guard)
                    table_reports.append(report)
                    blocked = {(item["row"], item["column"]): item for item in guard["blocked"]}
                    mapping_pending = {tuple(target) for decision in report["mapping_units"]
                                       for target in decision.get("pending_targets", [])}
                    table_id = _id("TABLE-", [block["source_id"], block_id])
                    from .slots import structural_total_slots

                    repeat = _table_header_rows(block, rows, merges, chapter["title"])
                    structural_blanks = structural_total_slots(rows, repeat)
                    cells = [[{"text": text, "fact_refs": [], "issue_refs": []} for text in row] for row in rows]
                    for r, row in enumerate(rows):
                        for c, text in enumerate(row):
                            if (r, c) in covered or (r, c) in structural_blanks:
                                continue
                            if (r, c) in fills:
                                fact = fact_map[fills[(r, c)]]
                                cells[r][c] = {"text": fact["value"], "fact_refs": [fact["fact_id"]], "issue_refs": []}
                                record_decision("N3", "table_cell_disposition", block_id, "filled", "accepted_source_fact",
                                                row=r, column=c, table_id=table_id, section_id=section["section_id"],
                                                fact_id=fact["fact_id"], source_refs=fact["source_refs"])
                            elif (r, c) in blocked:
                                withheld = blocked[(r, c)]
                                record_decision("N3", "table_cell_disposition", block_id, "withheld", withheld["reason"],
                                                row=r, column=c, table_id=table_id, section_id=section["section_id"],
                                                fact_id=withheld["fact"]["fact_id"], source_refs=withheld["fact"]["source_refs"])
                                deferred_table_issues.append({"table_id": table_id, "row": r, "column": c,
                                    "requirement_refs": refs, "guard": withheld})
                            elif whole_cell_slot(text) or has_fill_marker(text):
                                if polish_forms and not historical_form and text.strip():
                                    text_slots = bidder_form_slots(text, bidder_address, prescribed=True)
                                    if text_slots and all(field in TENDER_FORM_FIELDS and field in bidder_values
                                                          for _, _, field, _ in text_slots):
                                        record_decision("N3", "table_cell_disposition", block_id, "delegated",
                                                        "source_format_inline_tender_fields_available", row=r, column=c,
                                                        table_id=table_id, section_id=section["section_id"],
                                                        fields=[field for _, _, field, _ in text_slots])
                                        continue
                                reason = ("原表字段与空白格的对应建议未通过原文标签校验。" if (r, c) in mapping_pending
                                          else "原表空白格无唯一、允许使用的明确事实值。")
                                marker_id = issue(section, refs, f"{chapter['title']}原表第{r + 1}行第{c + 1}列待填写",
                                                  reason, "补充本项目明确输入；保持原表标签、单位和行列结构。")
                                labels = _adjacent_labels(rows, r, c) if protect_bid_terms else []
                                if labels and labels[0][0] == r and (field := bid_term_field(labels[0][2])):
                                    issues[-1].update(bid_term_pending_issue(refs, term_review_refs.get(field, [])))
                                cells[r][c] = {"text": text, "fact_refs": [], "issue_refs": [marker_id]}
                                record_decision("N3", "table_cell_disposition", block_id, "pending",
                                                "mapping_label_not_validated" if (r, c) in mapping_pending else
                                                "no_adopted_fact_for_source_slot", row=r, column=c, table_id=table_id,
                                                section_id=section["section_id"], issue_id=marker_id)
                    tables.append({"table_id": table_id, "section_id": section["section_id"], "title": chapter["title"],
                                   "columns": [f"C{i + 1}" for i in range(len(rows[0]))], "rows": cells,
                                   "source_refs": [source_ref], "requirement_refs": refs, "merges": merges,
                                   "column_widths": block.get("column_widths", []), "header_from_columns": False,
                                   "repeat_header_rows": repeat})
                    section["table_refs"].append(table_id)
                    section["fixed_content"].append({"kind": "table_ref", "table_ref": table_id, "source_refs": [source_ref]})
                else:
                    issue(section, refs, "指定格式图片待处理", "图片格式不能冒充可编辑文字或表格。", "补充可读取原格式或明确允许采用的图片页。")

            map_role = chapter.get("document_map_role") if chapter.get("document_map_section_key") else None
            if map_role == "self_authored_commitment":
                section["nonwriting_requirement_refs"].extend(refs)
                issue(section, refs, "自拟承诺和签章待核", "已保留本节招标原文，承诺内容和签署人仍待公司确认。",
                      "逐项核对适用条款，按原件要求拟定响应并完成签章。")
            elif map_role == "evidence_paste_area" and not any(details[ref]["response_mode"] == "attachment" for ref in refs):
                issue(section, refs, "证明粘贴位置与所需原件待核", "已保留来源及该节位置，证明类别仍待核定。",
                      "对照原文逐项确认所需证明及附件位置。")
            elif map_role == "self_drafted_technical" and not any((chapter["format_id"], ref) in writing_spaces for ref in refs):
                issue(section, refs, "自编技术章节待核", "已保留技术章节骨架和原文，适用条款或自由编写权限尚待核验。",
                      "核对原件编写权限及适用条款后，在本节补充技术方案。")

        outline_groups, writing_control_handling = [], []
        writing_controls = {r["requirement_id"]: rule for r in planned_requirements
                            if (rule := _response_writing_control(r, blocks, safe_skips=safe_skips))}
        contract_sections = {}
        for requirement in planned_requirements:
            rid = requirement["requirement_id"]
            if rid in assigned:
                continue
            refs = next(r["source_refs"] for r in requirements if r["requirement_id"] == rid)
            guarded = contract_bindings.get(rid, []) + contract_review_bindings.get(rid, [])
            scope_keys = {_hash([item["source_proof"]["source_id"], item["scope"]]) for item in guarded}
            section, grouping = None, None
            candidates = []
            if len(scope_keys) == 1:
                key = next(iter(scope_keys))
                section = contract_sections.get(key)
                if section is None:
                    section = new_section(["contract-review-group", key],
                        guarded[0]["scope"]["title"] + "：原文与待核事项", [])
                    contract_sections[key] = section
                grouping = {"rule": "same_proven_contract_scope", "scope": guarded[0]["scope"],
                            "source_proof_sha256s": sorted({item["source_proof_sha256"] for item in guarded})}
            elif (not guarded and rid not in writing_controls and rid not in deposit_routes and rid not in global_control_ids and
                    requirement["category"] == "technical" and requirement["response_mode"] == "writing" and
                    requirement["format_status"] == "not_prescribed" and not requirement.get("format_title")):
                candidates = [(chapter, evidence) for chapter in planned_formats
                    if {c["source_id"] for c in requirement["citations"]} == {chapter["citation"]["source_id"]}
                    and (_title_key(chapter["title"]) in {"技术服务方案", "技术方案", "施工方案", "实施方案"}
                         or chapter.get("document_map_role") == "self_drafted_technical")
                    and (evidence := _writing_space(requirement, chapter, blocks, safe_skips=safe_skips))]
                if len(candidates) == 1:
                    chapter, evidence = candidates[0]
                    section = next(item for item in sections if item["section_id"] == _id("SEC-", chapter["format_id"]))
                    writing_spaces[(chapter["format_id"], rid)] = evidence
                    grouping = {"rule": "unique_open_technical_chapter", "format_id": chapter["format_id"],
                                "permission_citations": evidence}
            if section is None:
                title = requirement["text"].strip().replace("\n", " ")[:70]
                if requirement["category"] == "technical" and requirement["response_mode"] == "writing":
                    title = _clean_writing_title(requirement["text"], "技术响应")
                section = new_section(rid, title, [rid], source_refs=refs)
            else:
                section["requirement_refs"].append(rid)
                section["source_refs"] = list(dict.fromkeys([*section["source_refs"], *refs]))
                outline_groups.append({"requirement_id": rid, "section_id": section["section_id"], **grouping,
                    "n2_candidate_mutation": False, "satisfaction_status": "not_determined"})
            record_decision("N3", "requirement_outline_assignment", rid, "grouped" if grouping else "own_section",
                            grouping["rule"] if grouping else "conflicting_contract_scopes" if len(scope_keys) > 1 else
                            "multiple_grounded_technical_destinations" if len(candidates) > 1 else "no_specialized_group_applied",
                            section_id=section["section_id"], source_refs=refs,
                            candidate_format_ids=[chapter["format_id"] for chapter, _ in candidates],
                            source_proof_sha256s=grouping.get("source_proof_sha256s", []) if grouping else [],
                            response_mode=requirement["response_mode"])
            assigned.add(rid)
            if requirement["response_mode"] == "procedure" and not guarded:
                section["render_body"] = False

        for rid, payment in deposit_requirements.items():
            section = new_section(rid, "投标保证金办理", [rid], source_refs=payment["source_refs"])
            section["render_body"] = False
            section["document_role"] = "review"

        for section in sections:
            for rid in section["requirement_refs"]:
                detail = details[rid]
                placements.append({"requirement_id": rid, "section_id": section["section_id"],
                                   "response_mode": detail["response_mode"], "render_body": section["render_body"]})
                if rid in contract_review_bindings:
                    record_decision("N3", "requirement_route", rid, "pending", "source_bound_contract_review",
                                    section_id=section["section_id"], source_proof_sha256s=[
                                        row["source_proof_sha256"] for row in contract_review_bindings[rid]])
                    section["render_body"] = placements[-1]["render_body"] = True
                    section["kind"] = "facts"
                    section["nonwriting_requirement_refs"] = list(dict.fromkeys([*section["nonwriting_requirement_refs"], rid]))
                    for item in contract_review_bindings[rid]:
                        source_ref = scoped_source(item["citation"])
                        section["fixed_content"].append({"kind": "paragraph",
                            "text": "合同条款原文（履约及适用性待核对）：\n" + item["text"], "source_refs": [source_ref]})
                        section["source_refs"] = list(dict.fromkeys([*section["source_refs"], source_ref]))
                        title = "合同原文第0条回指待澄清" if item["literal_zero_reference_count"] else "合同条款履约及适用性待核对"
                        marker = issue(section, [rid], title,
                            "完整合同条款及其否定、例外和原文异常均保留为本次响应待核项；尚未核对履约适用性或判定满足，不将合同条款扩写为技术方案。",
                            "按完整合同原文核对履约条件并澄清异常引用；不猜填、不解释第0条、不代为承诺或认定已满足。")
                        next(value for value in issues if value["issue_id"] == marker)["source_requirement"] = item["text"]
                        contract_source_review_handling.append({"requirement_id": rid, "section_id": section["section_id"],
                            "review_id": item["review_id"], "source_proof_sha256": item["source_proof_sha256"],
                            "issue_ids": [marker], "response_status": "pending_manual", "satisfaction_status": "not_determined",
                            "writing_unit_ids": [], "adopted_fact_ids": [], "values_inferred": False,
                            "literal_zero_reference_count": item["literal_zero_reference_count"]})
                    if rid not in contract_bindings:
                        continue
                if rid in contract_bindings:
                    pending_items = contract_bindings[rid]
                    record_decision("N3", "requirement_route", rid, "pending", "source_bound_contract_fields",
                                    section_id=section["section_id"],
                                    source_proof_sha256s=[row["source_proof_sha256"] for row in pending_items])
                    requirement = next(item for item in requirements if item["requirement_id"] == rid)
                    section["render_body"] = True
                    section["nonwriting_requirement_refs"] = list(dict.fromkeys([*section["nonwriting_requirement_refs"], rid]))
                    section["fixed_content"].append({"kind": "paragraph", "text": "合同待约定原文（已读文本未给值）：\n" + detail["text"],
                                                     "source_refs": requirement["source_refs"]})
                    contexts = {}
                    for pending in pending_items:
                        proof = pending["source_proof"]
                        for member in [proof["scope_heading"], proof["article_heading"], *proof["article_preamble"], *proof["parent_context"]]:
                            contexts[member["block_id"]] = member
                    ordered_context = sorted(contexts.values(), key=lambda member: member["ordinal"])
                    context_refs = [scoped_source({key: member[key] for key in ("source_id", "block_id", "locator")}) for member in ordered_context]
                    if ordered_context:
                        section["fixed_content"].append({"kind": "paragraph", "text": "合同来源范围及父条件（原文）：\n" + "\n".join(member["text"] for member in ordered_context),
                                                         "source_refs": context_refs})
                        section["source_refs"] = list(dict.fromkeys([*section["source_refs"], *context_refs]))
                    for pending in pending_items:
                        scope = pending["scope"]
                        clause_label = ("合同" if scope["kind"] == "main_contract" else scope["title"]) + "第" + pending["clause_number"] + "条"
                        if pending["subclause_number"]:
                            clause_label += "（" + pending["subclause_number"] + "）"
                        owner = pending["owner_party"]
                        fields = "、".join(field["field"] for field in pending["pending_fields"])
                        marker = issue(section, [rid], clause_label + "：" + ("甲方待约定" if owner == "甲方" else "合同待约定") + "：" + fields,
                            "已读原文未给出这些字段的值，需明确约定或补充信息；物理留白未判定，尚未确定具体值、适用性或符合性。",
                            "由甲方确认并提供本项资料、工作条件或协作内容；不列为公司缺材料，不猜填。" if owner == "甲方" else
                            "按完整原文及全部备选核对并明确约定；不猜填数值、不代选选项，不将本项视为已满足。")
                        row = {"requirement_id": rid, "section_id": section["section_id"], "catalog_pending_id": pending["pending_id"],
                            "issue_ids": [marker], "source_proof_sha256": pending["source_proof_sha256"], "scope": copy.deepcopy(scope),
                            "pending_fields": copy.deepcopy(pending["pending_fields"]), "owner_party": owner,
                            "reading_status": "read", "value_status": pending["value_status"], "response_status": "pending_manual",
                            "physical_blank_status": "not_determined", "satisfaction_status": "not_determined",
                            "writing_unit_ids": [], "adopted_fact_ids": [], "values_inferred": False}
                        for blocking in pending["blocking_issues"]:
                            clarification = issue(section, [rid], clause_label + "：原文第0条回指待澄清",
                                "完整来源含字面“第0条”回指，引用对象尚未证成；原文、全部备选及固定比例均已保留。",
                                "向合同提供方澄清真实引用条款；不解释第0条、不确定知识产权归属，也不据此判定任何备选已经适用。")
                            row["issue_ids"].append(clarification)
                            row.setdefault("blocking_issues", []).append({**copy.deepcopy(blocking), "issue_id": clarification})
                        contract_pending_handling.append(row)
                    continue
                if rid in global_control_ids:
                    record_decision("N3", "requirement_route", rid, "pending", "global_rule_preserved_for_manual_control",
                                    section_id=section["section_id"])
                    requirement = next(item for item in requirements if item["requirement_id"] == rid)
                    _fail(bool(requirement.get("source_contexts")), "GLOBAL_CONTROL_CONTEXT_UNRESOLVED")
                    # Preserve the complete original rule as neutral source and
                    # an explicit pending control. In particular this remains a
                    # facts section, avoiding N4's task-less technical fallback.
                    section["render_body"] = True
                    section["fixed_content"].append({"kind": "paragraph",
                        "text": "关键条款全局规则（招标原文）：\n" + detail["text"],
                        "source_refs": requirement["source_refs"]})
                    marker = issue(section, [rid], "关键条款逐项响应及证据待核对",
                        "本条仅规定全局响应规则，不是可独立起草的实施方法；尚未核验具体关键条款及相应证据。",
                        "按完整招标原文逐项定位实际关键条款、响应和所需证明；未定位或缺响应的项目保留待补，不以通用承诺代替。")
                    next(item for item in issues if item["issue_id"] == marker)["severity"] = "warning"
                    global_control_handling.append({"requirement_id": rid, "section_id": section["section_id"],
                        "issue_id": marker, "decision": "original_rule_preserved_as_pending_control",
                        "writing_unit_ids": [], "n2_candidate_mutation": False,
                        "satisfaction_status": "not_determined"})
                    continue
                if rid in writing_controls:
                    record_decision("N3", "requirement_route", rid, "pending", writing_controls[rid],
                                    section_id=section["section_id"])
                    original = next(item for item in requirements if item["requirement_id"] == rid)
                    section["fixed_content"].append({"kind": "paragraph",
                        "text": "响应编写规则（招标原文，待核对）：\n" + detail["text"],
                        "source_refs": original["source_refs"]})
                    section["nonwriting_requirement_refs"].append(rid)
                    marker = issue(section, [rid], "响应编写规则待核对",
                        "本条约束整份响应，不提供可以扩写的具体技术方法；保留原文并等待最终内容核对。",
                        "核对最终响应是否符合本规则，不能用一段通用承诺代替逐项检查。")
                    next(item for item in issues if item["issue_id"] == marker)["severity"] = "warning"
                    writing_control_handling.append({"requirement_id": rid, "section_id": section["section_id"],
                        "rule": writing_controls[rid], "issue_id": marker, "writing_unit_ids": [],
                        "source_refs": original["source_refs"], "satisfaction_status": "not_determined"})
                    continue
                if rid in deposit_routes:
                    payment_id = deposit_routes[rid]
                    record_decision("N3", "requirement_route", rid, "split", "deposit_payment_action_extracted_from_cited_cell",
                                    section_id=section["section_id"], payment_requirement_id=payment_id,
                                    source_refs=deposit_requirements[payment_id]["source_refs"])
                    original = next(item for item in requirements if item["requirement_id"] == rid)
                    section["fixed_content"].append({"kind": "paragraph", "text": detail["text"],
                                                     "source_refs": original["source_refs"]})
                    section["nonwriting_requirement_refs"].append(rid)
                    if section["section_id"] == _id("SEC-", rid):
                        section["title"] = "保证金办理及相邻原文范围待核"
                        section["document_role"] = "review"
                    marker = issue(section, [rid], "保证金及相邻原文范围待核",
                        "保证金办理已单独按原单元格落位。同一引文还包含其他表内内容，适用范围和响应去向待逐项核对。",
                        "在经办清单核对保证金要求；按原表行逐项核对其余条款的技术响应、资格证明和递交去向。")
                    next(item for item in issues if item["issue_id"] == marker)["severity"] = "warning"
                    writing_control_handling.append({"requirement_id": rid, "section_id": section["section_id"],
                        "rule": "bidder_deposit_payment", "issue_id": marker, "writing_unit_ids": [],
                        "payment_requirement_id": payment_id, "source_refs": deposit_requirements[payment_id]["source_refs"],
                        "satisfaction_status": "not_determined"})
                    continue
                if rid.startswith("R-FORM-") or detail["response_mode"] == "procedure" or (
                        rid in section["nonwriting_requirement_refs"] and any(chapter.get("document_map_role") == "self_authored_commitment"
                            and _id("SEC-", chapter["format_id"]) == section["section_id"] for chapter in planned_formats)):
                    record_decision("N3", "requirement_route", rid, "retained",
                                    "structural_format_requirement" if rid.startswith("R-FORM-") else
                                    "procedure_review_action" if detail["response_mode"] == "procedure" else
                                    "source_bound_self_authored_commitment", section_id=section["section_id"])
                    continue
                if degrade and rid in degraded_requirements and detail["response_mode"] != "attachment":
                    original = next(item for item in requirements if item["requirement_id"] == rid)
                    keep_context_writing = bool(
                        original.get("source_contexts")
                        and detail["response_mode"] == "writing"
                        and detail["category"] == "technical"
                        and section["level"] < 3
                    )
                    record_decision("N3", "requirement_route", rid, "review",
                                    "source_format_unresolved_continue_grounded_technical_writing" if keep_context_writing
                                    else "preserve_read_source_with_unresolved_format", section_id=section["section_id"])
                    if not keep_context_writing:
                        parents = list({context["quote_sha256"]: context for cite in detail["citations"]
                                        if (context := cite.get("parent_context"))}.values())
                        for parent in parents:
                            section["fixed_content"].append({"kind": "paragraph", "text": parent["quote"],
                                                             "source_refs": [scoped_source(parent)]})
                        section["fixed_content"].append({"kind": "paragraph", "text": detail["text"], "source_refs": original["source_refs"]})
                        section["nonwriting_requirement_refs"].append(rid)
                    if any(row.get("requirement_id") == rid and row["reason"] in READABLE_CONTRACT_REVIEW for row in format_errors):
                        issue(section, [rid], "合同原文范围待核", "合同条款已读取，条款适用范围或待约定字段仍需核对。",
                              "核对招标原件和待约定事项后填写已明确的信息。")
                    else:
                        issue(section, [rid], "对应表式或原文范围待核对", "招标要求已读取，对应格式或填写位置仍待核定。",
                              "核对实际表式、章节及签章条件，按招标原件补充对应响应。")
                    issues[-1]["severity"] = "warning"
                    if not keep_context_writing:
                        continue
                if not degrade and section_formats.get(section["section_id"]) in {"unread", "conflict"}:
                    raise PlanningError("REQUIRED_FORMAT_UNRESOLVED")
                if not degrade and detail.get("format_status") in {"unread", "conflict"}:
                    raise PlanningError("REQUIRED_FORMAT_UNRESOLVED")
                if not degrade and detail.get("format_status") == "prescribed" and section["section_id"] not in section_formats:
                    raise PlanningError("REQUIRED_FORMAT_UNRESOLVED")
                mode = detail["response_mode"]
                if mode == "writing" and detail["category"] == "technical":
                    if section["level"] >= 3:
                        issue(section, [rid], "技术写作层级待安排", "原格式已到第三级，当前合同不能再生成第四级标题。", "调整目录落点并保持招标格式。")
                        record_decision("N3", "requirement_route", rid, "pending", "source_outline_at_max_writing_level",
                                        section_id=section["section_id"], issue_id=issues[-1]["issue_id"])
                        continue
                    reference = _reference(detail, blocks, units, source_map)
                    if reference and reference["reference_id"] not in {item["reference_id"] for item in references}:
                        references.append(reference)
                    task = {"unit_id": _id("WRITE-", [section["section_id"], rid]),
                            "title": _clean_writing_title(detail["text"], "技术响应"),
                            "objective": "依据该招标原文编写本项目拟实施方法，明确流程、控制点、记录和交付边界。",
                            "must_cover": [detail["text"]], "requirement_refs": [rid],
                            "reference_refs": [reference["reference_id"]] if reference else [],
                            "forbidden_fields": ["不得虚构公司既有人员、设备、资质、业绩或完成情况", "不得生成未明确输入的报价、人名、证照号或日期",
                                                 "不得扩大维修、更换材料、即时处置等未经授权的义务", "不得改变指定格式、标签、单位或合并"],
                            "completion_criteria": ["覆盖原文要求并标识拟实施方法", "给出可操作流程和记录交付，异常按授权边界报告", "不引入历史项目或公司事实"],
                            "operation": "reference_adaptation" if reference else "bounded_new_draft",
                            "format_status": "not_prescribed",
                            "no_reference_reason": None if reference else "冻结参考资料中未检索到具有明确关键词适用性且不混入历史事实的可读方法片段。",
                            "table_refs": []}
                    section["kind"] = "technical"
                    section["writing_tasks"].append(task)
                    evidence = [citation for (format_id, requirement_id), citations in writing_spaces.items()
                                if requirement_id == rid for citation in citations]
                    evidence_refs = [scoped_source(citation) for citation in evidence]
                    section["source_refs"] = list(dict.fromkeys([*section["source_refs"], *evidence_refs]))
                    writing_space_reports.append({"unit_id": task["unit_id"], "requirement_id": rid, "section_id": section["section_id"],
                        "section_format_status": detail["format_status"], "task_body_format_status": "not_prescribed",
                        "decision": "grounded_open_body_in_prescribed_section" if evidence else "no_prescribed_body_after_complete_extraction",
                        "source_refs": evidence_refs, "citations": evidence})
                    record_decision("N3", "requirement_route", rid, "scheduled", task["operation"],
                                    section_id=section["section_id"], writing_unit_id=task["unit_id"],
                                    reference_ids=task["reference_refs"], writing_space_source_refs=evidence_refs)
                elif mode == "factual_response":
                    _fail(detail["category"] not in {"qualification", "commercial"}, "FACTUAL_RESPONSE_CATEGORY_INVALID")
                    # Preserve the complete condition, including time and
                    # exceptions, as a source rule rather than a company claim.
                    requirement = next(item for item in requirements if item["requirement_id"] == rid)
                    section["fixed_content"].append({"kind": "paragraph", "text": "响应要求（招标原文）：\n" + detail["text"],
                                                     "source_refs": requirement["source_refs"]})
                    adopt_facts_or_mark_missing(section, rid, detail)
                elif mode == "attachment":
                    matches, matching_policy = _attachment_candidates(detail, manifest.get("attachments", []),
                        material_report, section_title=section["title"], sources=source_map,
                        blocks=blocks if section_formats.get(section["section_id"]) == "prescribed" else None,
                        allow_synthetic=manifest.get("synthetic", False))
                    placement_review = matching_policy.get("section_placement_review")
                    score_review = matching_policy.get("system_certificate_score_review")
                    if score_review:
                        withheld_proof_routes.update((rid, group) for group in score_review["suppressed_group_ids"])
                        evaluations = score_review["items"]
                        reasons = {"candidate_pending_dates_and_applicability": "候选图已绑定，签发日及有效期待核",
                                   "not_located": "冻结范围未定位对应原图", "ambiguous": "对应原图组不唯一，待选",
                                   "original_binding_pending": "原图绑定待核"}
                        names = "、".join(item["label"] for item in evaluations)
                        marker = issue(section, [rid], "体系认证评分证明待核对",
                            "评分按证书分别计算。" + "；".join(f"{item.get('catalog_title', item['label'])}：{reasons[item['status']]}"
                                for item in evaluations) + "。",
                            "逐证核对招标截止日、本版签发日及有效期，再按原格式选择适用证明。" + names + "。")
                        issues[-1]["severity"] = "warning"
                        score_review.update(section_id=section["section_id"], issue_id=marker)
                    def proof_group(item):
                        return ("bundle", item["bundle_id"]) if item.get("bundle_id") else ("single", item["attachment_id"])
                    bundle_keys = {proof_group(item) for item in matches}
                    query = {} if score_review else matching_policy["query"] or {}
                    related_ids = {aid for group in material_report["proof_groups"]
                                   if group["group_id"] in query.get("candidate_group_ids", []) for aid in group["attachment_ids"]}
                    if score_review:
                        candidate_groups = {gid for item in score_review["items"] for gid in item["candidate_group_ids"]}
                        related_ids.update(aid for group in material_report["proof_groups"]
                                           if group["group_id"] in candidate_groups for aid in group["attachment_ids"])
                    related = [a for a in manifest.get("attachments", []) if a["attachment_id"] in related_ids]
                    related_groups = {proof_group(item) for item in related}
                    missing_labels = query.get("missing_required_labels", [])
                    ambiguous_labels = query.get("ambiguous_required_labels", [])
                    unavailable = query.get("unavailable_required_details", [])
                    unavailable_reason = "".join("已找到但暂不能装配的候选：" + item["label"] + "。" +
                        "".join(item["reasons"]) for item in unavailable)
                    attachment_reports.append({"requirement_id": rid, "status": "partial" if matches and (missing_labels or ambiguous_labels or unavailable or placement_review)
                                               else "matched" if matches else "score_candidates_pending" if score_review
                                               else "placement_pending" if placement_review
                                               else "ambiguous" if ambiguous_labels else "no_match",
                                               "matching_policy": matching_policy,
                                               "candidate_ids": [item["attachment_id"] for item in related],
                                               "selected_ids": [item["attachment_id"] for item in matches],
                                               "candidate_bundle_ids": [identity for _, identity in sorted(related_groups)],
                                               "candidate_groups": [{"kind": kind, "identity": identity} for kind, identity in sorted(related_groups)],
                                               "scope": "冻结证明附件匹配；不构成额外资格或公司主体核验"})
                    if (matching_policy.get("request") or {}).get("rule") == "negative_proof_instruction_not_searched" and not (
                            matches or placement_review or score_review):
                        proof_status = "not_required"
                    else:
                        proof_status = attachment_reports[-1]["status"]
                    record_decision("N3", "proof_requirement_route", rid, proof_status,
                                    "section_proof_kind_guard" if placement_review else
                                    "source_scoring_proofs_need_independent_checks" if score_review else
                                    (matching_policy.get("request") or {}).get("rule", "no_material_query"),
                                    section_id=section["section_id"], query_status=matching_policy["query_status"],
                                    candidate_attachment_ids=attachment_reports[-1]["candidate_ids"],
                                    selected_attachment_ids=attachment_reports[-1]["selected_ids"],
                                    withheld_group_ids=[row["group_id"] for row in placement_review["withheld_groups"]]
                                    if placement_review else [],
                                    score_candidate_group_ids=sorted(candidate_groups) if score_review else [])
                    if placement_review:
                        from .material_matching import _PROOF_LABELS

                        blocked = placement_review["withheld_groups"]
                        withheld_proof_routes.update((rid, row["group_id"]) for row in blocked)
                        labels = "、".join(dict.fromkeys(_PROOF_LABELS.get(row["proof_kind"], "类别待核") for row in blocked))
                        expected = _certificate_placement_names(detail, blocks, set(placement_review["allowed_proof_kinds"]))
                        scope = f"本条原文列有{expected}。" if expected else "本节适用的具体证明类别待查招标原文。"
                        action = (f"核对{expected}的适用条件及有效期。" if expected else
                                  "按招标原文核对体系类别、适用条件及有效期。")
                        marker = issue(section, [rid], "证明类别与本节不符，落位待核",
                            f"{scope}已选资料中有{len(blocked)}组{labels}，未放入本节，原件及来源仍可回查。",
                            action + "评分材料按原评分条件准备，原文明确要求递交的证明按该要求办理。"
                            "其他候选经相应要求独立匹配后再放入对应章节。")
                        next(item for item in issues if item["issue_id"] == marker)["severity"] = "warning"
                        placement_review.update(section_id=section["section_id"], issue_id=marker)
                    if matches:
                        # Distinct required proof kinds can each contribute a
                        # complete package. Competing candidates within one
                        # kind have already been withheld by the shared matcher.
                        selected_pages = matches
                        marker = issue(section, [rid], "证明材料适用性待核对",
                            "按维护的证明类别装配了原件页；尚未据此判断证照状态或本次资格已满足。",
                            "结合原件和本次招标条件核对适用性，不以附件存在代替资格结论。" +
                            "".join(check for check in query.get("pending_checks", [])
                                    if check.startswith(("已按专业相关性", "核对财务报告年度"))))
                        next(item for item in issues if item["issue_id"] == marker)["severity"] = "warning"
                        if re.search(r"有效|未过期|等级|级资质|到期|不少于|至少", detail["text"]):
                            issue(section, [rid], "证明适用条件仍需明确资料", "已定位证明，但当前快照没有可核验的有效期、等级或数量条件字段。", "补充条件字段及原件定位；不能仅凭关键词判定满足资格。")
                        cross_referenced = set()
                        for selected in selected_pages:
                            owner = attachment_owners.get(selected["attachment_id"])
                            if owner:
                                adopted = next(a for a in attachments if a["attachment_id"] == selected["attachment_id"])
                                if rid not in adopted["requirement_refs"]:
                                    adopted["requirement_refs"].append(rid)
                                if owner is not section and owner["section_id"] not in cross_referenced:
                                    section["fixed_content"].append({"kind": "paragraph", "text": "证明材料见“" + owner["title"] + "”章节。",
                                                                     "source_refs": selected["source_refs"]})
                                    cross_referenced.add(owner["section_id"])
                            else:
                                adopted = {**selected, "section_id": section["section_id"], "requirement_refs": [rid]}
                                attachments.append(adopted)
                                section["attachment_refs"].append(selected["attachment_id"])
                                attachment_owners[selected["attachment_id"]] = section
                        if missing_labels or ambiguous_labels or unavailable:
                            reason = ("尚未找到可装配的证明：" + "、".join(missing_labels) + "。" if missing_labels else "")
                            reason += ("同一证明类别存在多个候选，尚未确定：" + "、".join(ambiguous_labels) + "。" if ambiguous_labels else "")
                            reason += unavailable_reason
                            issue(section, [rid], "本条证明材料尚未配齐", reason,
                                  "补充缺失证明或明确候选；已附部分材料不代表本条全部要求已满足。")
                    elif placement_review or score_review:
                        continue
                    elif (matching_policy["request"] or {}).get("rule") == "negative_proof_instruction_not_searched":
                        # The source explicitly says no proof is required. It
                        # remains traceable, but is not a missing company file.
                        attachment_reports[-1]["status"] = "not_required"
                        requirement = next(item for item in requirements if item["requirement_id"] == rid)
                        section["fixed_content"].append({"kind": "paragraph", "text": "证明提交说明（招标原文）：\n" + detail["text"],
                                                         "source_refs": requirement["source_refs"]})
                    elif (query.get("reviewed_page_candidates")
                          and query["request"]["kinds"] == ["social_insurance_proof"]):
                        from .material_reviewed_pages import social_insurance_action

                        issue(section, [rid], "已有参保登记明细，实缴依据待补",
                              "已定位本条参保登记明细。拟派负责人、用工主体、正式递交截止时点及规定窗口内实缴情况待核。",
                              social_insurance_action(query["request"]["original_text"]))
                    else:
                        from .material_recall import proof_submission_followup

                        followup = proof_submission_followup(query.get("request", {}))
                        if followup:
                            title, reason, action = followup
                            issue(section, [rid], title, reason, action)
                            continue
                        reason = ("当前表达尚未完成可支持的材料检索，不能据此认定公司没有材料。"
                                  if matching_policy["query_status"] == "not_searched" else
                                  "已找到相关材料，但其来源、类别或适用条件不足以支持本条装配。"
                                  if query.get("candidate_group_ids") and not matches else
                                  "本条有多个可用候选，尚未确定唯一证明包。" if ambiguous_labels else
                                  "当前冻结的已检索范围未找到可装配证明；不代表公司不存在相应资料。")
                        if missing_labels:
                            reason += "尚缺对应证明：" + "、".join(missing_labels) + "。"
                        if ambiguous_labels:
                            reason += "待明确候选类别：" + "、".join(ambiguous_labels) + "。"
                        reason += unavailable_reason
                        if query.get("unread_scope_present"):
                            reason += "仍有资料未完成读取，应先补齐对应读取范围。"
                        issue(section, [rid], "所需证明附件未能唯一匹配", reason,
                              "依据匹配记录核对候选、读取状态和本条条件；补充或明确选择对应证明页。")
                elif mode in {"table", "fixed_text"}:
                    if rid in pending_response_bodies:
                        requirement = next(item for item in requirements if item["requirement_id"] == rid)
                        section["fixed_content"].append({"kind": "paragraph", "text": "响应要求（招标原文）：\n" + detail["text"],
                                                         "source_refs": requirement["source_refs"]})
                        marker = issue(section, [rid], "本条全文响应正文待补", "已完整读取要求，但尚无经确认的公司声明或承诺正文。",
                                       "逐项完成本条全部声明、告知及申报义务，核实事实并签章；未生成或确认任何公司结论。")
                        pending_body_reports.append({"section_id": section["section_id"], "requirement_refs": [rid],
                            "source_refs": requirement["source_refs"], "decision": "read_requirement_full_response_missing",
                            "source_requirement": detail["text"], "issue_id": marker, "satisfaction_status": "not_determined"})
                        record_decision("N3", "requirement_route", rid, "pending", pending_body_reports[-1]["decision"],
                                        section_id=section["section_id"], issue_id=marker)
                    elif not section["fixed_content"] and not any(
                            rid in item["requirement_refs"] and item["severity"] == "missing" for item in issues):
                        marker = issue(section, [rid], "指定响应格式未定位", "要求需要原文格式，但没有通过引用校验的格式内容。", "补充并定位指定格式，不能改为自由写作。")
                        record_decision("N3", "requirement_route", rid, "pending", "required_format_content_not_available",
                                        section_id=section["section_id"], issue_id=marker)
                else:
                    adopt_facts_or_mark_missing(section, rid, detail)
            if section["writing_tasks"]:
                # Structural obligations/fixed items are already represented by
                # fixed_content; the existing task contract demands exact cover.
                writing_refs = {ref for task in section["writing_tasks"] for ref in task["requirement_refs"]}
                other_refs = set(section["requirement_refs"]) - writing_refs
                section["nonwriting_requirement_refs"] = sorted(other_refs)
            if section["render_body"] and not any((section["fact_refs"], section["table_refs"], section["attachment_refs"],
                                                     section["writing_tasks"], section["fixed_content"],
                                                     any(item["section_id"] == section["section_id"] for item in issues))):
                issue(section, section["requirement_refs"], "指定章节内容待补", "已定位章节标题，但没有可装配的正文、原表或证明内容。", "补充该章节原始格式与资料后重新读取。")

        component_matrix = []
        linked_formats = [{**chapter, "planned_section_id": _id("SEC-", chapter["format_id"])}
                          for chapter in planned_formats]
        for group in source_controls["component_groups"]:
            for component in group["components"]:
                targets = component_targets(component, group, linked_formats, sections, tables, issues, _title_key, blocks)
                source_ref = scoped_source(component["citation"])
                section = new_section([group["group_id"], component["number"]],
                    component["source_name"] + "：响应组成待核对", group["requirement_refs"], source_refs=[source_ref])
                section["fixed_content"].append({"kind": "paragraph",
                    "text": "响应组成要求（招标原文）：\n" + component["source_text"], "source_refs": [source_ref]})
                conditional = component["component"] in {"authorization", "joint_bid"}
                additional = component["component"] == "other_materials"
                reason = ("原文为条件性组成项；尚未根据本项目明确输入核验签署或联合体适用性，不能据资料缺少推定不适用。"
                          if conditional else "本项需与前附表及独立的具体资料要求逐项核对；兜底清单不能证明存在额外证明要求，也不能证明资料齐备。"
                          if additional else "已列出候选原格式落点，仍须核对实际响应、空白字段及证明；标题或空表不代表该组成项已完成。"
                          if targets else "尚无已证成的独立组件正文或资料落点；组成清单和程序待办本身不能代替响应。")
                marker = issue(section, group["requirement_refs"], component["source_name"] +
                    ("适用性待核对" if conditional else "范围及完整性待核对" if additional else
                     "完整响应待核对" if targets else "响应内容待补"), reason,
                    "逐项核对本项实际正文、原格式和资料；缺项补有来源内容，未知条件保留待核，不编造公司事实或履约承诺。")
                next(item for item in issues if item["issue_id"] == marker).update(
                    source_requirement=component["source_text"], severity="warning" if conditional or additional or targets else "missing")
                row = {"group_id": group["group_id"], **component, "requirement_refs": group["requirement_refs"],
                    "source_ref": source_ref, "section_id": section["section_id"], "format_candidates": targets,
                    "issue_id": marker, "decision": "source_component_requires_explicit_review_or_missing_response",
                    "reason": reason, "status": "pending_manual", "satisfaction_status": "not_determined"}
                row["proof_sha256"] = _hash(row)
                component_matrix.append(row)
                placements.extend({"requirement_id": rid, "section_id": section["section_id"],
                    "response_mode": details[rid]["response_mode"], "render_body": True} for rid in group["requirement_refs"])
        conflict_handling = []
        for conflict in source_controls["number_name_conflicts"]:
            refs = conflict["requirement_refs"]
            source_refs = list(dict.fromkeys(ref for item in requirements if item["requirement_id"] in refs
                                            for ref in item["source_refs"]))
            section = new_section(["source-number-conflict", conflict["proof_sha256"]],
                "响应组成原文编号冲突待核对", refs, source_refs=source_refs)
            marker = issue(section, refs, "第3.1.1（4）项名称与例外回指冲突",
                "组成清单第（4）项为商务和技术偏差表，后文却将同一编号称为响应保证金；不得按错误编号删除偏差表。",
                "保留商务及技术偏离表与两处原文，线下核对编号冲突；不静默改写招标要求，不据此判断保证金或公司响应已满足。")
            next(item for item in issues if item["issue_id"] == marker)["severity"] = "warning"
            conflict_handling.append({**conflict, "section_id": section["section_id"], "issue_id": marker,
                                      "satisfaction_status": "not_determined"})
            placements.extend({"requirement_id": rid, "section_id": section["section_id"],
                "response_mode": details[rid]["response_mode"], "render_body": True} for rid in refs)
        _capture(ctx, "n3-component-dispositions", {"producer_version": PLANNING_VERSION,
            "items": component_matrix, "number_name_conflicts": conflict_handling,
            "n2_candidate_mutation": False, "status": "pending_manual" if component_matrix else "not_needed"})
        _capture(ctx, "n3-global-critical-controls", {"producer_version": PLANNING_VERSION,
            "source_controls": source_controls["global_controls"], "handling": global_control_handling,
            "marker_observations": [{"source_id": block["source_id"], "block_id": block["block_id"],
                "locator": block["locator"], "text_sha256": hashlib.sha256(block["text"].encode()).hexdigest(),
                "requirement_refs": [raw["requirement_id"] for raw in planned_requirements if any(
                    block["block_id"] in (citation.get("block_ids") or [citation["block_id"]]) for citation in raw["citations"])]}
                for block in blocks.values() if block["source_id"] in {doc["source_id"] for doc in documents}
                and re.search(r"[＊*★]", block["text"])],
            "target_interpretation": "pending_source_review_markers_are_not_automatically_concrete_clauses",
            "n2_candidate_mutation": False, "satisfaction_status": "not_determined"})

        requirement_map = {item["requirement_id"]: item for item in requirements}
        for section in sections:
            for rid in section["requirement_refs"]:
                for context in requirement_map[rid].get("source_contexts", []):
                    section["source_refs"] = list(dict.fromkeys([*section["source_refs"], *context["source_refs"]]))
                    issues.append({"issue_id": f"M-{len(issues) + 1:03d}", "section_id": section["section_id"],
                        "requirement_refs": [rid], "severity": "warning", "source_requirement": context["text"],
                        "title": "服务适用条件待核验" if context["operator"] == "service_applicability" else "技术文件报价分离待核对",
                        "reason": "原文父条件已保留，尚未核验本项目适用性或最终正文的实质符合性。",
                        "action": "按原文确认适用范围并审查实际响应；该提醒不替代技术正文或代表已满足。"})
            for task in section["writing_tasks"]:
                contexts = [context for requirement in requirements if requirement["requirement_id"] in task["requirement_refs"]
                            for context in requirement.get("source_contexts", [])]
                task["source_context_refs"] = list(dict.fromkeys(context["context_id"] for context in contexts))
                task["forbidden_fields"].extend(context["text"] for context in contexts
                                                if context["operator"] == "exclude_commercial_quotation")
                if contexts:
                    task["completion_criteria"].append("父条件适用性尚未核验，不得声称已确认适用或将拟实施内容表述为公司事实。")

        for rid, quotes in technical_reference_checks.items():
            if details[rid]["response_mode"] != "writing":
                continue
            section = next((section for section in sections
                            if any(rid in task["requirement_refs"] for task in section["writing_tasks"])), None)
            if section is not None:
                issue(section, [rid], "所引技术文件待核对", "编写说明引用的技术文件尚未确认原件及适用范围。",
                      reference_check_instruction(quotes))
                issues[-1]["severity"] = "warning"

        compilations = {item["requirement_id"] for row in format_ledger for item in row.get("instruction_requirements", [])
                        if item.get("proof_compilation")}
        for rid in compilations:
            section = next(section for section in sections if rid in section["requirement_refs"])
            marker = issue(section, [rid], "证明材料汇编待核对", "证明材料的完整性及其与统计表的对应关系尚未核对。",
                           "逐项核对实际证明页和招标另行指定的统计表；缺件补原件，空表字段补有来源事实。")
            next(value for value in issues if value["issue_id"] == marker)["severity"] = "warning"

        writing_refinement = {}
        if config.get("refine_writing_tasks", degrade):
            from .writing_plan import refine_writing_plan
            writing_refinement = refine_writing_plan(sections, details, blocks, units, source_map, references, generic=degrade)
            for control in writing_refinement.get("controls", []):
                section = next(s for s in sections if s["section_id"] == control["section_id"])
                rid = control["requirement_id"]
                marker = issue(section, [rid], "技术编制及覆盖范围待核对",
                    "该要求控制本章的编写范围；具体内容由所列技术单元响应，仍需核对正文而非以编写说明代替响应。",
                    "对照本条原文核对各技术单元、适用条件及评分内容；当前未认定已满足。")
                next(i for i in issues if i["issue_id"] == marker)["severity"] = "warning"
                control["issue_id"] = marker
            if degrade:
                from .writing_plan import consolidate_technical_sections, structure_technical_scoring
                writing_refinement["consolidated_units"] = consolidate_technical_sections(
                    sections, details, blocks, planned_formats, document_map, issues)
                scoring = structure_technical_scoring(sections, details, blocks, units, source_map, planned_formats, issues)
                writing_refinement["technical_scoring"] = scoring
                section_redirects = {old: row["section_id"] for row in writing_refinement["consolidated_units"]
                                     for old in row["source_section_ids"]}
                section_redirects.update({row["from_section_id"]: row["section_id"] for row in scoring["moves"]})
                for record in [*placements, *writing_space_reports]:
                    while record["section_id"] in section_redirects:
                        record["section_id"] = section_redirects[record["section_id"]]
                final_task_ids = {task["unit_id"] for section in sections for task in section["writing_tasks"]}
                original_spaces = {row["unit_id"]: row for row in writing_space_reports}
                writing_space_reports[:] = [row for row in writing_space_reports if row["unit_id"] in final_task_ids]
                for child in scoring["score_rows"]:
                    if (child["unit_id"] != child["parent_unit_id"] and
                            (original := original_spaces.get(child["parent_unit_id"]))):
                        writing_space_reports.append({**original, "unit_id": child["unit_id"], "section_id": child["section_id"]})
            _capture(ctx, "n3-writing-refinement", writing_refinement)
        instruction_handling, instruction_errors = _instruction_placements(
            format_ledger, sections, attachments, review_actions, issues)
        _capture(ctx, "n3-instruction-handling", {"items": instruction_handling, "errors": instruction_errors,
                                               "status": "failed" if instruction_errors else "mapped_pending"})
        _fail(bool(instruction_errors) and not degrade, "PREPARATION_INSTRUCTION_HANDLING_UNRESOLVED")
        _capture(ctx, "n3-pending-response-bodies", {"producer_version": PLANNING_VERSION,
            "items": pending_body_reports, "n2_candidate_mutation": False, "status": "pending_manual" if pending_body_reports else "not_needed"})
        association_placements = []
        association_errors = []
        for proof in format_associations:
            rid = proof["requirement_id"]
            for target in proof["targets"]:
                section_id = _id("SEC-", target["format_id"])
                section = next((item for item in sections if item["section_id"] == section_id), None)
                for native_table in target["tables"]:
                    matches = [item for item in tables if item["table_id"] == native_table["table_id"]]
                    handled = (len(matches) == 1 and section is not None and rid in section["requirement_refs"] and
                               rid in matches[0]["requirement_refs"] and matches[0]["section_id"] == section_id and
                               native_table["table_id"] in section["table_refs"])
                    association_placements.append({"requirement_id": rid, "format_id": target["format_id"],
                        "section_id": section_id, "table_id": native_table["table_id"], "proof_sha256": proof["proof_sha256"],
                        "status": "mapped" if handled else "unresolved", "satisfaction_status": "not_determined"})
                    if not handled:
                        association_errors.append({"requirement_id": rid, "format_id": target["format_id"],
                                                   "table_id": native_table["table_id"]})
        _capture(ctx, "n3-format-association-placement", {"items": association_placements, "errors": association_errors,
            "status": "failed" if association_errors else "mapped" if association_placements else "not_needed"})
        _fail(bool(association_errors) and not degrade, "JOINT_FORMAT_ASSOCIATION_INCOMPLETE")
        source_findings = []
        preserved_format_headings = {}
        contract_review_section_ids = set()
        if degrade:
            source_findings = format_review_findings([*format_errors, *instruction_errors, *(
                {"reason": "joint_format_placement_unresolved", **row} for row in association_errors)],
                blocks, planned_requirements, planned_formats, windows, safe_skips=safe_skips)
            owners = {key: _id("SEC-", chapter["format_id"]) for chapter in planned_formats
                      for key in [chapter["citation"]["block_id"], *chapter["content_block_ids"]]}
            ranked = {_id("SEC-", chapter["format_id"]): blocks[chapter["citation"]["block_id"]]["ordinal"]
                      for chapter in planned_formats}

            def original_block_ref(key):
                return _original_review_block_ref(blocks[key], safe_skips, scoped_source, source_map, sources)

            zones = [(blocks[zone["start_block_id"]], blocks[zone["end_block_id"]], zone["zone_role"])
                     for zone in (document_map or {}).get("document_zones", [])]
            orphaned = unowned_format_groups(source_findings, owners, blocks, safe_skips=safe_skips)
            contract_routes = {key: decision for group in orphaned for key in group
                               if (decision := contract_orphans.decision(key))}
            contract_actions = {}
            for key, route in contract_routes.items():
                if appendix_only(route):
                    contract_actions.setdefault(tuple(route["source_block_ids"]), []).append(key)
            moved = set()
            contract_route_report = []
            for ids, keys in contract_actions.items():
                route = contract_routes[keys[0]]
                source_ids = sorted(set(route["parent_block_ids"]) | set(ids), key=lambda key: blocks[key]["ordinal"])
                source_refs = list(dict.fromkeys(original_block_ref(key) for key in (*ids, *source_ids)))
                quote = "\n".join(blocks[key]["text"] for key in source_ids if blocks[key]["text"].strip())
                quote = quote or "该位置的合同原件待核。"
                rid = _id("R-CONTRACT-ORPHAN-", [route["zone_id"], ids])
                instruction = {
                    "contract_numeric_layout_pending": "核对原件版面和相邻页序，确认独立数字的作用。保留当前读数及原件位置，等待人工核定。",
                    "contract_response_scope_pending": "按原件位置核对冲突的章节、指定表式和提交条件，确认本段的投标适用范围。",
                    "contract_reading_or_scope_pending": "按原件位置核对阅读范围及条款身份，再确定适用范围和是否需随标办理。",
                    "contract_clause_parent_pending": "核对原件中的条号、父项和相邻条款，确认该段适用的角色及范围。",
                }.get(route["reason"],
                    "结合原文的父层条件核对签约待约定项、履约责任及需澄清处。遇空栏或可选项，由约定责任方确认。")
                if any(blocks[key]["origin"] == "ocr" for key in ids):
                    instruction += "摘录含 OCR 转录，字符、空栏和选项请以原件为准。"
                requirement = {"requirement_id": rid, "text": quote, "source_refs": source_refs,
                               "mandatory": False, "response_mode": "procedure", "category": "procedure"}
                requirements.append(requirement)
                details[rid] = requirement
                section = new_section(["contract-orphan", ids], "合同原文与签约事项待核", [rid], 2, source_refs=source_refs)
                section.update(document_role="review", render_body=False)
                contract_review_section_ids.add(section["section_id"])
                action = base_review_action(requirement)
                action["instruction"] = instruction
                review_actions.append(action)
                placements.append({"requirement_id": rid, "section_id": section["section_id"],
                                   "response_mode": "procedure", "render_body": False, "document_role": "review"})
                moved.update(keys)
                contract_route_report.append({**route, "orphan_block_ids": keys, "requirement_id": rid,
                                              "action_id": action["action_id"], "section_id": section["section_id"],
                                              "source_refs": source_refs})
            contract_route_report.extend({**route, "orphan_block_ids": [key]} for key, route in contract_routes.items() if key not in moved)
            _capture(ctx, "n3-contract-orphan-routing", {"version": CONTRACT_ORPHAN_VERSION, "routes": contract_route_report,
                                                       "n2_candidate_mutation": False})
            source_findings = list(retain_unplaced_findings(source_findings, moved))
            orphaned = unowned_format_groups(source_findings, {*owners, *moved}, blocks, safe_skips=safe_skips)
            for keys in _split_review_groups(orphaned, blocks):
                rid = _id("R-REVIEW-", keys)
                refs_by_block = {key: original_block_ref(key) for key in keys}
                group = [blocks[key] for key in keys]
                anchor = group[0]
                quote = "\n".join(block["text"] for block in group if block["text"].strip())
                has_table = any(block["kind"] == "table" for block in group)
                heading = _response_heading(anchor["text"], has_table=has_table) if anchor["kind"] == "paragraph" else None
                zone_role = next((role for first, last, role in zones
                                  if first["source_id"] == anchor["source_id"] and
                                  first["ordinal"] <= anchor["ordinal"] <= last["ordinal"]), None)
                contract_conflict = any(key in contract_routes for key in keys)
                review_only = (not contract_conflict and
                               (_cover_shape(anchor["text"], group[1:]) or _source_review_excerpt(group, zone_role)))
                title, level = heading or ("招标原文核对" if review_only else
                                           "补充响应表格" if has_table else "补充响应内容", 2)
                mode = "procedure" if review_only else "fixed_text"
                source_refs = list(dict.fromkeys(refs_by_block.values()))
                requirement = {"requirement_id": rid, "text": quote or "该位置的原件图像待核", "source_refs": source_refs,
                               "mandatory": False, "response_mode": mode, "category": "procedure"}
                requirements.append(requirement)
                details[rid] = requirement
                if review_only:
                    review_actions.append(base_review_action(requirement))
                section = new_section(keys, title, [rid], level or 2, source_refs=source_refs)
                if review_only:
                    section["document_role"] = "review"
                elif heading:
                    preserved_format_headings[section["section_id"]] = {"title": title, "content_block_ids": keys,
                        "citation": {"source_id": anchor["source_id"], "block_id": anchor["block_id"]}}
                for key in keys:
                    block = blocks[key]
                    owners[key] = section["section_id"]
                    source_ref = refs_by_block[key]
                    if block["kind"] == "table":
                        rows, merges, _ = _raw_grid(block)
                        table_id = _id("TABLE-", [block["source_id"], key])
                        tables.append({"table_id": table_id, "section_id": section["section_id"], "title": title,
                            "columns": [f"C{i + 1}" for i in range(len(rows[0]))],
                            "rows": [[{"text": cell} for cell in row] for row in rows], "merges": merges,
                            "source_refs": [source_ref], "requirement_refs": [rid], "header_from_columns": False,
                            "column_widths": block.get("column_widths", []),
                            "repeat_header_rows": _table_header_rows(block, rows, merges, title)})
                        section["table_refs"].append(table_id)
                        section["fixed_content"].append({"kind": "table_ref", "table_ref": table_id, "source_refs": [source_ref]})
                    elif (block["text"].strip() or block["kind"] == "image") and (
                            review_only or not heading or key != keys[0]):
                        section["fixed_content"].append({"kind": "paragraph",
                            "text": block["text"] if block["text"].strip() else f"原件图像待核（{block['locator']}）",
                            "source_refs": [source_ref]})
                marker = issue(section, [rid], "招标原文待核对" if review_only else "表格与格式核对",
                               "原件及位置已保留，适用范围仍待核对。" if review_only else
                               "原件内容已保留，尚未确认在响应文件中的归属及填写方式。",
                               "对照原件核对该要求及其办理条件。" if review_only else
                               "对照原件核对章节归属及表格填写要求。")
                issues[-1]["severity"] = "warning"
                if contract_conflict:
                    issues[-1].update(title="合同原文与投标落位待核",
                                      reason="已保留原文及位置，提交范围、阅读证据或角色尚待核。",
                                      action="核对招标递交要求、指定表式及合同原件，确认本段是否随标填报或签章。")
                for finding in source_findings:
                    if set(finding["source_block_ids"]) & set(keys):
                        finding.setdefault("issue_refs", []).append(marker)
                        if not finding["requirement_refs"]:
                            finding["requirement_refs"].append(rid)
                position = blocks[keys[0]]["ordinal"]
                sections.pop()
                index = next((i for i, item in enumerate(sections) if ranked.get(item["section_id"], float("inf")) > position), len(sections))
                sections.insert(index, section)
                ranked[section["section_id"]] = position
                placements.append({"requirement_id": rid, "section_id": section["section_id"], "response_mode": mode,
                                   "render_body": True, "document_role": section.get("document_role", "response")})
            for finding in source_findings:
                targets = {owners[key] for key in finding["source_block_ids"] if key in owners}
                refs = set(finding["requirement_refs"])
                finding["section_ids"] = [section["section_id"] for section in sections if section["section_id"] in targets
                                          or refs.intersection(section["requirement_refs"])]
                finding["source_refs"] = list(dict.fromkeys(original_block_ref(key) for key in finding["source_block_ids"]))
            source_findings.extend(ocr_review_findings(parsed["documents"], offset=len(source_findings)))
            _capture(ctx, "n3-format-review-dispositions", {"status": "ok_with_issues" if source_findings else "ok",
                                                          "findings": source_findings})
        from .response_outline import evaluation_category

        evaluation_by_block = {}
        for zone in (document_map or {}).get("document_zones", []):
            if zone["zone_role"] != "evaluation_scoring":
                continue
            first, last = blocks[zone["start_block_id"]], blocks[zone["end_block_id"]]
            category = None
            for block in sorted((block for block in blocks.values() if block["source_id"] == first["source_id"]
                                 and first["ordinal"] <= block["ordinal"] <= last["ordinal"]),
                                key=lambda block: block["ordinal"]):
                if block["kind"] == "paragraph":
                    heading = block["text"].strip()
                    if len(heading) <= 36:
                        category = evaluation_category(heading) or category
                evaluation_by_block[block["block_id"]] = category

        for requirement in requirements:
            detail = details.get(requirement["requirement_id"], {})
            cited = [evaluation_by_block[key] for citation in detail.get("citations", ())
                     for key in citation.get("block_ids") or [citation["block_id"]] if key in evaluation_by_block]
            groups = set(filter(None, cited))
            if cited and not groups:
                category = evaluation_category(requirement["text"])
                if category is None:
                    category = {"technical": "technical", "commercial": "commercial",
                                "qualification": "preliminary"}.get(requirement["category"])
                groups = {category} if category else set()
            if len(groups) == 1:
                requirement["evaluation_category"] = groups.pop()
        response_organization = {}
        if config.get("organize_response", degrade):
            from .response_organization import organize_response
            formats_by_section = {_id("SEC-", chapter["format_id"]): chapter for chapter in planned_formats}
            requirements_by_id = {requirement["requirement_id"]: requirement for requirement in requirements}
            rule_zones = [(blocks[zone["start_block_id"]], blocks[zone["end_block_id"]])
                          for zone in (document_map or {}).get("document_zones", [])
                          if zone["zone_role"] in {"notice_or_bidder_info", "evaluation_scoring"}]
            rule_source_refs = set()
            for rid, detail in details.items():
                cited = [blocks[key] for citation in detail.get("citations", ())
                         for key in citation.get("block_ids") or [citation["block_id"]]]
                if cited and any(all(first["source_id"] == block["source_id"] and
                                     first["ordinal"] <= block["ordinal"] <= last["ordinal"] for block in cited)
                                 for first, last in rule_zones):
                    rule_source_refs.add(rid)
            source_review_placements = []
            for section in sections:
                if not section["render_body"] or section.get("document_role") == "review" or any(
                        section[field] for field in ("fact_refs", "table_refs", "attachment_refs", "writing_tasks")):
                    continue
                scoped = [details[rid] for rid in section["requirement_refs"]]
                if any(item["response_mode"] not in {"procedure", "fixed_text"} or item.get("required_fact_labels")
                       or item.get("attachment_keywords") for item in scoped):
                    continue
                chapter = formats_by_section.get(section["section_id"])
                if chapter and chapter.get("source_role") == "prescribed_cover":
                    continue
                ids = ([chapter["citation"]["block_id"], *chapter["content_block_ids"]] if chapter else
                       [key for item in scoped for citation in item.get("citations", ())
                        for key in (citation.get("block_ids") or [citation["block_id"]])])
                group = [blocks[key] for key in dict.fromkeys(ids)]
                if not _source_review_excerpt(group):
                    continue
                section["document_role"] = "review"
                source_review_placements.append({"section_id": section["section_id"], "source_block_ids": ids,
                    "prior_modes": {rid: details[rid]["response_mode"] for rid in section["requirement_refs"]}})
                for rid in section["requirement_refs"]:
                    requirement = requirements_by_id[rid]
                    if requirement["response_mode"] != "procedure":
                        requirement["response_mode"] = "procedure"
                        details[rid] = {**details[rid], "response_mode": "procedure"}
                        review_actions.append(base_review_action(requirement))
            # The organizer can mount additional candidates. Do not remount a
            # rejected requirement/group pair or remove it from the source report.
            placement_material_report = {**material_report, "assembly_candidates": [
                row for row in material_report["assembly_candidates"]
                if (row["requirement_id"], row["group_id"]) not in withheld_proof_routes]}
            response_organization = organize_response(sections, requirements, details, planned_formats, blocks,
                issues, attachments, manifest, placement_material_report, preserve_grounded=degrade,
                unresolved_response_refs=degraded_requirements | pending_response_bodies,
                rule_source_refs=rule_source_refs, preserved_format_headings=preserved_format_headings,
                preserved_review_sections=contract_review_section_ids)
            response_organization["supplemental_certificate_routes"] = _mount_supplemental_certificates(
                sections, requirements, manifest.get("attachments", []), placement_material_report, attachments, issue)
            response_organization["source_review_placements"] = source_review_placements
            placements = [{"requirement_id": rid, "section_id": section["section_id"],
                "response_mode": details[rid]["response_mode"], "render_body": section["render_body"],
                "document_role": section.get("document_role", "response")}
                for section in sections for rid in section["requirement_refs"]]
            _capture(ctx, "n3-response-organization", response_organization)
        # Append new context-guard markers after the existing list so retained
        # M numbers and unrelated review links do not shift in a child run.
        for pending in deferred_table_issues:
            table = next(t for t in tables if t["table_id"] == pending["table_id"])
            section = next(s for s in sections if s["section_id"] == table["section_id"])
            owner = pending["guard"]["reason"] == "historical_owner_requires_explicit_source_bound_record_not_bidder_identity"
            marker = issue(section, pending["requirement_refs"],
                "历史或在建记录的业主名称待填写" if owner else "历史业绩项目名称待填写",
                "原表记录的业主名称须由对应项目的原件确认。" if owner else
                "原表要求填写历史业绩项目；当前投标项目名称不能作为历史业绩，尚无与本行完整对应的明确历史记录。",
                "按对应项目的合同或证明原件填写业主名称。" if owner else
                "依据本行业绩证明填写对应历史项目名称及其余记录字段；无明确对应资料时保留待补。")
            table["rows"][pending["row"]][pending["column"]]["issue_refs"] = [marker]
            pending["guard"]["issue_id"] = marker
        _capture(ctx, "n3-table-context-guard", {"tables": [report["context_guard"] for report in table_reports],
            "n2_candidate_mutation": False, "mapping_requests_unchanged": True,
            "historical_tuple_adoption": "not_supported_by_generic_fact_label_mapping"})
        native_formats = {}
        facts.extend(tender_identity_facts)
        if config.get("native_response_formats", False):
            from .source_format import recover_source_formats
            layout_review = {"degrade": True, "issue": issue, "issues": issues, "safe_skips": safe_skips} if degrade else {}
            native_formats = recover_source_formats(ctx, sections, planned_formats, blocks, source_map, tables, facts,
                                                   {**manifest, "project": project}, scoped_source, **layout_review)
        native_score_writing = {"routes": [], "pending": [], "n2_candidate_mutation": False}
        audit_safe_skips = safe_skips if readable_source_review else None
        if degrade and document_map is not None and config.get("refine_writing_tasks", True):
            from .writing_plan import land_native_technical_scores
            native_score_writing = land_native_technical_scores(parsed, document_map, sections, requirements, details,
                blocks, units, source_map, scoped_source, safe_skips=audit_safe_skips)
            _capture(ctx, "n3-native-technical-score-writing", native_score_writing)
        output_values = {"input_kind": "automatic", "synthetic": manifest.get("synthetic", False),
                    "project": project, "company": manifest["company"], "sources": sources, "facts": facts,
                    "requirements": requirements, "attachments": attachments, "issues": issues,
                    "source_context_proofs": list(source_context_proofs.values()),
                    "review_actions": review_actions, "prescribed_cover_section_id": prescribed_cover_section_id,
                    "reference_excerpts": references, "style": manifest.get("style", {}), "sections": sections, "tables": tables,
                    "preparation_note": manifest.get("preparation_note") or "系统依据冻结招标原文及固定公司资料自动编排；缺项按编号保留。"}
        commitment_plan = {"status": "disabled", "tasks": [], "issue_changes": []}
        if degrade and config.get("draft_source_commitments", True):
            from .commitment_planning import apply_source_commitment_plan

            commitment_plan = apply_source_commitment_plan(output_values, issue)
        elif config.get("draft_source_commitments", False):
            from .commitment_planning import plan_commitment_tasks, commitment_nonwriting_heading_refs
            tasks = plan_commitment_tasks(output_values, source_drafts=False)
            nonwriting_headings = commitment_nonwriting_heading_refs(output_values)
            commitment_plan["status"] = "planned_pending_company_confirmation" if tasks else "no_matching_source_formats"
            for section in sections:
                task = tasks.get(section["section_id"])
                if task is None:
                    continue
                section["kind"] = "technical"
                section["writing_tasks"] = [task.model_dump(mode="json")]
                section["requirement_refs"] = list(dict.fromkeys([*section["requirement_refs"], *task.requirement_refs]))
                section["nonwriting_requirement_refs"] = list(dict.fromkeys([
                    *section["nonwriting_requirement_refs"], *nonwriting_headings.get(section["section_id"], [])]))
                section["source_refs"] = list(dict.fromkeys([*section["source_refs"],
                    *(ref for item in requirements if item["requirement_id"] in task.requirement_refs for ref in item["source_refs"])]))
                commitment_plan["tasks"].append({"section_id": section["section_id"], "unit_id": task.unit_id,
                    "task_sha256": _hash(task.model_dump(mode="json")), "requirement_refs": task.requirement_refs,
                    "company_confirmation": "pending", "satisfaction_status": "not_determined"})
                for item in issues:
                    if item["section_id"] != section["section_id"] or item["title"] != "本章节完整响应正文待补":
                        continue
                    before = copy.deepcopy(item)
                    item.update(title="拟承诺待公司确认并签章", severity="warning",
                        reason="本章已安排依据招标原文起草独立拟承诺；草稿仍不代表公司已经确认或完成签章。",
                        action="核对本章拟承诺与完整招标条款、原合同留空范围及实际履约安排，确认后填写授权人和日期并签章。")
                    commitment_plan["issue_changes"].append({"before": before, "after": copy.deepcopy(item)})
        project_constraints = plan_project_constraints(parsed, planned_requirements, manifest, sections)
        if commitment_plan["status"] != "disabled":
            final_tasks = {task["unit_id"]: task for section in sections for task in section["writing_tasks"]}
            for row in commitment_plan["tasks"]:
                if "unit_id" in row:
                    row["task_sha256"] = _hash(final_tasks[row["unit_id"]])
            _capture(ctx, "n3-commitment-writing-plan", commitment_plan)
        _capture(ctx, "n3-project-constraints", project_constraints)
        _capture(ctx, "n3-outline-grouping", {"producer_version": PLANNING_VERSION,
            "placements": outline_groups, "writing_controls": writing_control_handling,
            "n2_candidate_mutation": False, "satisfaction_status": "not_determined"})
        from .personnel_source_handoff import build_personnel_source_items, personnel_scope_notices, register_personnel_proof_issues
        from .personnel_proof_routes import build_personnel_proof_routes
        personnel_review = review
        if personnel_review is None:
            personnel_review = source_item_review.review_source_items(
                source_item_review.discover_source_items({"documents": documents},
                    safe_skips=safe_skips if readable_source_review else None),
                expected_requirements, verified_results, blocks)
        personnel_items = build_personnel_source_items(personnel_review, blocks, scoped_source, expected_requirements)
        personnel_routes = build_personnel_proof_routes(personnel_items, requirements, material_report, manifest)
        if decisions_active():
            for route in personnel_routes:
                record_decision("N3", "personnel_proof_route", route["item_id"], route["status"], route["kind"],
                                requirement_refs=route["requirement_ids"], source_refs=route["source_refs"],
                                certificate_operator=route["certificate_operator"], certificate_options=route["certificate_options"],
                                personnel_scope_conflicts=route["personnel_scope_conflicts"],
                                candidate_attachment_ids=route["candidate_attachment_ids"],
                                qualification_result=route["qualification_result"], scoring_result=route["scoring_result"])
        material_recall_issue_changes = []
        if config.get("semantic_material_recall") is not None:
            from .material_recall import annotate_material_issues
            material_recall_issue_changes = annotate_material_issues(
                issues, material_report, proof_assembly=response_organization.get("proof_assembly", []))
            _capture(ctx, "n3-material-recall-issues", {"changes": material_recall_issue_changes,
                "qualification_result": "not_determined", "assembly_candidates_added": 0})
        scope_notices = personnel_scope_notices(personnel_items)
        register_personnel_proof_issues([*personnel_routes, *scope_notices], personnel_items, sections, tables,
                                        attachments, issues, issue, create_pending_section=new_section if degrade else None)
        output = PreparedBid.model_validate(output_values).model_dump(mode="json")
        if decisions_active():
            _record_final_plan(output)
        audit = {}
        if degrade and document_map is not None:
            from .high_risk_audit import run_high_risk_audit
            audit = run_high_risk_audit(ctx, parsed, document_map, extracted["requirements"], output,
                                        call_json=audit_call, verify=config.get("verify_high_risk_equivalence", True),
                                        safe_skips=audit_safe_skips, concurrency=config.get("audit_concurrency", 1),
                                        native_score_routes=native_score_writing["routes"])
            if decisions_active():
                finding_ids = {finding["audit_item_id"]: finding["finding_id"] for finding in audit["findings"]}
                record_decision("N3", "high_risk_source_scope", "tender", audit["scope_status"], audit["basis"],
                                scope_block_ids=audit["scope_block_ids"], candidate_count=len(audit["items"]),
                                finding_count=len(audit["findings"]), omitted_count=len(audit["omitted_source_parts"]),
                                semantic_review=audit["semantic_review"])
                for item in audit["items"]:
                    record_decision("N3", "high_risk_source_item", item["audit_item_id"], item["status"], item["reason"],
                                    finding_id=finding_ids.get(item["audit_item_id"]), risk_type=item["risk_type"],
                                    requirement_refs=item["requirement_refs"],
                                    sources=[{key: value for key, value in location.items()
                                              if key in {"source_id", "block_id", "locator", "row", "column",
                                                         "clause_start_char", "clause_end_char"}}
                                             for location in item["locations"]],
                                    section_ids=sorted({place["section_id"] for place in item["placements"] if place.get("section_id")}))
        platform_forms = _platform_form_handoff(documents, source_manifest)
        report = {"producer_version": PLANNING_VERSION, "parsed_hash": _hash(parsed),
                  "writing_refinement": writing_refinement, "response_organization": response_organization,
                  "native_technical_score_writing": native_score_writing,
                  "native_response_formats": native_formats,
                  "commitment_writing_plan": commitment_plan,
                  "reviewed_source_actions": reviewed_source_report,
                  "material_matching": material_report,
                  "personnel_source_items": personnel_items, "personnel_proof_routes": personnel_routes,
                  "personnel_role_reviews": scope_notices,
                  "material_recall_issue_changes": material_recall_issue_changes,
                  "outline_grouping": outline_groups, "response_writing_controls": writing_control_handling,
                  "source_format_derivations": source_format_derivations,
                  "requirement_placements": placements, "tables": table_reports, "attachments": attachment_reports,
                  "format_block_coverage": format_ledger,
                  "document_map_format_targets": map_format_targets,
                  "format_review_findings": source_findings,
                  "bounded_format_resolver": resolver_records,
                  "high_risk_audit": audit,
                  "instruction_handling": instruction_handling,
                  "preparation_source_rules": list(source_rules.values()),
                  "source_context_proofs": list(source_context_proofs.values()),
                  "format_links": format_links, "format_associations": format_associations,
                  "format_region_resolutions": format_region_resolutions,
                  "format_association_placements": association_placements, "writing_space_decisions": writing_space_reports,
                  "remote_format_resolutions": remote_format_resolutions,
                  "prescribed_cover": {"section_id": prescribed_cover_section_id,
                      "source_proofs": [chapter["cover_source_proof"] for chapter in planned_formats
                                        if chapter.get("source_role") == "prescribed_cover"],
                      "values_policy": "preserve_source_slots_with_explicit_missing_issues_no_guessed_values"},
                  "drafting_instruction_omissions": instruction_omissions,
                  "factual_responses": factual_response_reports,
                  "contract_pending_plan": contract_pending,
                  "contract_pending_handling": contract_pending_handling,
                  "contract_source_review_handling": contract_source_review_handling,
                  "review_actions": review_actions,
                  "component_dispositions": component_matrix, "component_number_conflicts": conflict_handling,
                  "global_critical_controls": global_control_handling,
                  "project_constraints": project_constraints,
                  "counts": {"requirements": len(requirements), "sections": len(sections),
                             "response_sections": sum(s.get("document_role") != "review" and s["render_body"] for s in sections),
                             "writing_tasks": sum(len(s["writing_tasks"]) for s in sections),
                             "tables": len(tables), "attachments": len(attachments), "issues": len(issues),
                             "review_actions": len(review_actions), "pending_review": len(review_actions),
                             "commercial_constraints": sum(action["kind"] == "commercial_constraint" for action in review_actions),
                             "procedure_actions": sum(action["kind"] == "procedure" for action in review_actions)},
                  "coverage": extracted["coverage"], "status": "ok_with_issues" if issues or review_actions or source_findings or platform_forms or
                  audit.get("status") == "ok_with_issues" else "ok"}
        if platform_forms:
            report["platform_form_handoff"] = platform_forms
        if review is not None:
            report["source_item_review"] = {"status": review["status"], "counts": review["counts"]}
        from .material_matching import material_candidate_report
        report["material_candidates"] = material_candidate_report(requirements, manifest.get("material_records", []))
        _capture(ctx, "n3-planning-report", report)
        return {"prepared": output, "report": report}

    return ctx.run_unit("plan-assemble", input_data, assemble)["prepared"]
