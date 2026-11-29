import copy
import hashlib

import pytest

from company_bid.document_map import build_skeleton_digest, validate_document_map
from company_bid.extraction import _citation
from company_bid.high_risk_audit import HighRiskAuditError, run_high_risk_audit
from company_bid.writing_plan import land_native_technical_scores
from test_document_map import paragraph, parsed, section, source, wire, zone
from test_source_selected_citations import Context


TITLE = "现场检测方案"
RULE = "拟写采样点位、复测条件与结果归档流程。缺少任一项扣3分。"
HEADER = ["评分项目", "评分因素", "评分依据", "分值"]


def table(block_id, rows):
    return {"block_id": block_id, "kind": "table", "rows": rows, "origin": "native",
            "text_basis": "table_rows_tsv_v1", "text": "\n".join("\t".join(row) for row in rows)}


def setup(*, title=TITLE, rule=RULE, band="技术部分", same_name=False, score_role="evaluation_scoring",
          cross_page=False, other_source=False, qualification_grid=False):
    format_title = "第二章 响应文件格式"
    lead = paragraph("format", format_title, origin="native")
    heading = paragraph("heading", "2.3 " + title + "；", origin="native")
    leaves = [lead, heading]
    if same_name:
        leaves.append(paragraph("homonym", "2.4 " + title + "。", origin="native"))
    factors = [[band, title + "（12分）", rule, "12"]]
    if qualification_grid:
        factors = [["1", title, rule]]
    score_rows = [["序号", "资格审查因素", "资格审查标准"], *factors] if qualification_grid else [HEADER, *factors]
    pages = [[paragraph("evaluation", "第一章 评审办法"), table("scores", score_rows)]]
    last_score = "scores"
    if cross_page:
        pages.append([table("continued", [["", "", "还须核对故障复测，已完成该项可得3分。", ""]])])
        last_score = "continued"
    documents = [source("tender", pages), source("other", [leaves])] if other_source else [source("tender", [*pages, leaves])]
    data = parsed(*documents)
    last_heading = leaves[-1]["block_id"]
    writable = section("format", last_heading, role="self_drafted_technical")
    writable["allows_free_technical_writing"] = True
    outline = validate_document_map(wire(zones=[
        zone("evaluation", last_score, role=score_role),
        zone("format", last_heading, identity="response")
    ], formats=[writable]), build_skeleton_digest(data)).model_dump(mode="json")
    blocks, units, sources = {}, {}, {}
    for doc in data["documents"]:
        sources[doc["source_id"]] = {"source_id": doc["source_id"], "sha256": doc["sha256"], "kind": "tender"}
        for unit in doc["units"]:
            units[unit["unit_id"]] = {**unit, "role": "tender"}
            for block in unit["blocks"]:
                blocks[block["block_id"]] = {**block, "unit_id": unit["unit_id"], "page": unit["page"],
                                              "ordinal": len(blocks)}
    heading = blocks["heading"]
    details = {"R-HEADING": {"requirement_id": "R-HEADING", "text": heading["text"], "category": "technical",
                              "format_status": "not_prescribed", "response_mode": "writing",
                              "citations": [_citation({"source_id": heading["source_id"], "locator": heading["locator"],
                                                        "block_id": "heading"}, blocks)]}}
    requirements = [{"requirement_id": "R-HEADING", "text": heading["text"], "category": "technical",
                     "response_mode": "writing", "source_refs": ["scope-heading"]}]
    sections = [{"section_id": "response", "title": heading["text"], "kind": "facts", "level": 2,
                 "render_body": True, "document_role": "response", "source_refs": ["scope-heading"],
                 "requirement_refs": ["R-HEADING"], "nonwriting_requirement_refs": ["R-HEADING"],
                 "fact_refs": [], "attachment_refs": [], "table_refs": [], "writing_tasks": [],
                 "fixed_content": [{"text": heading["text"], "source_refs": ["scope-heading"]}]}]

    def scoped(citation):
        proof = _citation(citation, blocks)
        identity = "SCOPE-" + proof["quote_sha256"][:20]
        sources[identity] = {**sources[citation["source_id"]], "source_id": identity,
                             "locator": proof["locator"] + "; quote_sha256=" + proof["quote_sha256"]}
        return identity

    return data, outline, sections, requirements, details, blocks, units, sources, scoped


@pytest.mark.parametrize("reuse", [False, True])
def test_native_score_writing_routes_only_the_full_rule_and_preserves_the_fixed_heading(reuse):
    data, outline, sections, requirements, details, blocks, units, sources, scope = setup()
    target, = sections
    if reuse:
        target["writing_tasks"] = [{"unit_id": "WRITE-existing", "title": TITLE, "must_cover": ["冻结检测任务"],
                                    "format_status": "not_prescribed", "table_refs": [], "requirement_refs": ["R-HEADING"],
                                    "completion_criteria": ["原写作条件"], "forbidden_fields": ["不得填写历史项目数据"]}]
    original_fixed = copy.deepcopy(target["fixed_content"])
    original_details = copy.deepcopy(details)
    result = land_native_technical_scores(data, outline, sections, requirements, details, blocks, units, sources, scope)
    route, = result["routes"]
    task, = target["writing_tasks"]
    assert not result["pending"] and not result["n2_candidate_mutation"]
    assert task["must_cover"] == (["冻结检测任务", RULE] if reuse else [RULE])
    assert (task["unit_id"] == "WRITE-existing") is reuse
    assert route["unit_id"] == task["unit_id"] and route["rule_quotes"] == [RULE]
    assert target["kind"] == "technical" and target["fixed_content"] == original_fixed
    assert not target["nonwriting_requirement_refs"] and target["table_refs"] == []
    assert requirements[0]["source_refs"] == ["scope-heading", route["source_ref"]] and details == original_details
    citation = _citation(route["citation"], blocks)
    assert citation["quote"] == TITLE + "（12分）\t" + RULE + "\t12"
    assert citation["cell_refs"] == [{"row": 1, "column": index} for index in (1, 2, 3)]
    assert route["satisfaction_status"] == "not_determined"

    plan = {"sources": list(sources.values()), "sections": sections, "requirements": requirements}
    output = run_high_risk_audit(Context(), data, outline, list(details.values()), plan, native_score_routes=[route])
    item, = [item for item in output["items"] if item["audit_item_id"] == route["audit_item_id"]]
    assert item["status"] == "covered" and item["reason"] == "native_score_row_in_technical_writing_plan"
    assert item["placements"] == [{"kind": "writing_task", "placement_id": task["unit_id"],
                                   "section_id": target["section_id"], "requirement_id": "R-HEADING"}]
    task["must_cover"] = ["空泛响应"]
    with pytest.raises(HighRiskAuditError, match="HIGH_RISK_AUDIT_SCORE_PLAN_TASK_INVALID"):
        run_high_risk_audit(Context(), data, outline, list(details.values()), plan, native_score_routes=[route])


@pytest.mark.parametrize("options", [
    {"qualification_grid": True, "rule": "须提供有效安全生产许可证作为资质证明材料。"},
    {"band": "商务部分", "rule": RULE},
    {"band": "价格部分", "title": "报价安排计划", "rule": "按最后报价及评审基准价计算，最低报价得12分。"},
    {"title": "人员安排方案", "rule": "须提交人员证书复印件及社保缴纳的证明材料。"},
    {"score_role": "technical_spec"},
    {"same_name": True},
    {"other_source": True},
    {"cross_page": True, "rule": "拟写采样点位和阈值以及"},
])
def test_ineligible_scoring_rows_do_not_become_technical_body_or_company_facts(options):
    fixture = setup(**options)
    _, _, sections, requirements, *_ = fixture
    before = copy.deepcopy((sections, requirements))
    result = land_native_technical_scores(*fixture)
    assert not result["routes"]
    assert (sections, requirements) == before
