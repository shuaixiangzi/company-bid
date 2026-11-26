import hashlib
import json

import pytest

from company_bid.document_map import build_document_map
from company_bid.high_risk_audit import HighRiskAuditError, run_high_risk_audit
from company_bid.runtime import Executor, NodeSpec
from test_document_map import paragraph, parsed, source
from test_source_selected_citations import Context


MANDATORY = "（2）拟派项目负责人须提供连续6个月社会保险证明，否则否决响应。"
OTHER = "（3）供应商须提供在有效期内的营业执照。"


def qualification_source(*extra):
    return parsed(source("T", [
        [paragraph("notice", "第一章 采购公告"), paragraph("intro", "兹邀请合格供应商。")],
        [paragraph("qualification", "第二章 资格要求"), paragraph("independent", MANDATORY), paragraph("other", OTHER), *extra],
        [paragraph("evaluation", "第三章 评审办法"), paragraph("evaluation-note", "评审员依规定核对资格。")],
    ]))


def block(data, block_id):
    return next(row for doc in data["documents"] for unit in doc["units"] for row in unit["blocks"] if row["block_id"] == block_id)


def requirement(data, block_id, rid, *, quote=None, category="qualification", mode="attachment", table_row=None):
    row = block(data, block_id)
    text = quote or row["text"]
    citation = {key: row[key] for key in ("block_id", "source_id", "locator")}
    citation.update(quote=text, quote_sha256=hashlib.sha256(text.encode()).hexdigest())
    if table_row is not None:
        citation.update(table_row_id="table-row", table_row_parts=[{"block_id": block_id, "row": table_row}])
    return {"requirement_id": rid, "category": category, "response_mode": mode, "text": text, "citations": [citation]}


def plan_for(*requirements, placement="issue"):
    prepared = {"requirements": list(requirements), "sections": [], "issues": [], "tables": []}
    for req in requirements:
        rid = req["requirement_id"]
        section = {"section_id": f"section-{rid}", "requirement_refs": [rid], "render_body": placement != "procedure"}
        prepared["sections"].append(section)
        if placement == "issue":
            prepared["issues"].append({"issue_id": f"issue-{rid}", "section_id": section["section_id"], "requirement_refs": [rid]})
        if placement == "table":
            prepared["tables"].append({"table_id": f"table-{rid}", "section_id": section["section_id"], "requirement_refs": [rid]})
    return {"prepared": prepared}


def item(block_id, text, *, row=None, column=None, kind="disqualification_gate", constraints=()):
    return {"risk_type": kind, "summary": text[:60], "source_block_ids": [block_id],
            "source_spans": [{"block_id": block_id, "row": row, "column": column, "quote": text}],
            "key_constraints": list(constraints)}


def run(data, reqs, plan, **options):
    ctx = Context()
    outline = build_document_map(ctx, data)
    return run_high_risk_audit(ctx, data, outline, reqs, plan, **options)


def test_independent_numbered_qualification_deletion_is_a_critical_gap():
    data = qualification_source()
    a = requirement(data, "independent", "R-A")
    b = requirement(data, "other", "R-B")
    annotation = item("independent", MANDATORY, constraints=["连续6个月", "项目负责人", "否决响应"])
    baseline = run(data, [a, b], plan_for(a, b), annotated_items=[annotation])
    assert baseline["items"][0]["status"] == "covered"
    assert baseline["findings"] == []

    deleted = run(data, [b], plan_for(b), annotated_items=[annotation])
    finding = deleted["findings"][0]
    assert finding["finding_id"] == "G-001" and finding["status"] == "critical_gap"
    assert finding["quote"] == MANDATORY
    assert finding["key_constraints"][:3] == ["连续6个月", "项目负责人", "否决响应"]
    assert finding["locations"][0]["page"] == 2 and finding["locations"][0]["clause_start_char"] == 0
    assert finding["locations"][0]["clause_end_char"] == len(MANDATORY)
    assert finding["requirement_refs"] == []
    assert deleted["scope_status"] == "partial_scope" and deleted["basis"] == "offline_annotations"


def test_same_block_partial_quote_cannot_cover_omitted_negation_or_time():
    data = qualification_source()
    a = requirement(data, "independent", "R-A", quote="拟派项目负责人须提供")
    result = run(data, [a], plan_for(a), annotated_items=[item("independent", "拟派项目负责人须提供")])
    assert result["items"][0]["status"] == "critical_gap"
    assert result["items"][0]["requirement_refs"] == ["R-A"]
    assert "不得" not in result["items"][0]["key_constraints"]
    assert {"项目负责人", "6个月", "否决"} <= set(result["items"][0]["key_constraints"])
    assert result["items"][0]["locations"][0]["clause_quote"] == MANDATORY


def test_procedure_only_placement_keeps_requirement_visible_as_weak():
    data = qualification_source()
    a = requirement(data, "independent", "R-A", category="procedure", mode="procedure")
    result = run(data, [a], plan_for(a, placement="procedure"), annotated_items=[item("independent", MANDATORY)])
    assert result["findings"][0]["status"] == "weakly_covered"
    assert result["findings"][0]["requirement_refs"] == ["R-A"]


def test_table_cell_coordinates_cannot_be_satisfied_by_adjacent_row_or_composed_quote():
    rows = [["岗位", "条件"], ["项目经理", "须提供2年证明"], ["技术负责人", "须提供2年证明"]]
    table = {"block_id": "conditions", "kind": "table", "rows": rows}
    data = qualification_source(table)
    annotated = item("conditions", "须提供2年证明", row=2, column=1, kind="personnel_or_social_security", constraints=["2年"])
    wrong = requirement(data, "conditions", "R-row1", quote="\t".join(rows[1]), table_row=1)
    result = run(data, [wrong], plan_for(wrong, placement="table"), annotated_items=[annotated])
    assert result["findings"][0]["status"] == "critical_gap"
    assert result["findings"][0]["locations"][0]["row"] == 2
    assert result["findings"][0]["requirement_refs"] == []
    correct = requirement(data, "conditions", "R-row2", quote="\t".join(rows[2]), table_row=2)
    result = run(data, [correct], plan_for(correct, placement="table"), annotated_items=[annotated])
    assert result["items"][0]["status"] == "covered"

    annotated["source_spans"][0]["quote"] = "技术负责人须提供2年证明"
    with pytest.raises(HighRiskAuditError, match="HIGH_RISK_AUDIT_QUOTE_NOT_UNIQUE"):
        run(data, [correct], plan_for(correct), annotated_items=[annotated])


def test_fallback_scope_records_partial_audit_and_finds_numbered_clause():
    data = qualification_source()
    result = run_high_risk_audit(Context(), data, None, [], {})
    assert result["status"] == "ok_with_issues" and result["audit_scope_fallback"]
    assert result["scope_status"] == "partial_scope" and result["extraction_call_count"] == 0
    assert any(finding["quote"] == MANDATORY for finding in result["findings"])


def test_model_checks_source_independently_and_never_receives_mainline_plan(tmp_path):
    data = qualification_source(paragraph("raw", "原文 CANARY-PAYLOAD：不得接受超过最高投标限价的报价。"))
    a = requirement(data, "independent", "MAINLINE-REQUIREMENT-A")
    plan = plan_for(a)
    plan["prepared"]["internal_model_summary"] = "MAINLINE-PLAN-CANARY"
    calls = []

    def gateway(ctx, task, unit, payload, validate):
        calls.append(task)
        sent = json.dumps(payload, ensure_ascii=False)
        assert "CANARY-PAYLOAD" in sent
        assert "MAINLINE-REQUIREMENT-A" not in sent and "MAINLINE-PLAN-CANARY" not in sent
        return validate({"items": [item("independent", MANDATORY)]})

    def handler(ctx, value):
        outline = build_document_map(ctx, value)
        return run_high_risk_audit(ctx, value, outline, [a], plan, call_json=gateway)

    executor = Executor(tmp_path, [NodeSpec("N3", "audit-v1", handler)], {"debug_capture": True})
    rid = executor.create_run(data)
    state = executor.execute(rid)
    assert state["status"] == "succeeded" and calls == ["extract_high_risk_checklist"]
    replay = Executor(tmp_path, [NodeSpec("N3", "audit-v1", handler)], {"debug_capture": True})
    replay.resume(rid)
    result = replay.output(rid)
    assert result["items"][0]["status"] == "covered" and result["scope_status"] == "selected_scope_audited"
    assert len(calls) == 1
    assert {"n3-high-risk-audit", "n3-high-risk-audit-extract-01"} <= set(state["nodes"][0]["units"])
    ordinary = "\n".join(path.read_text(encoding="utf-8") for path in (tmp_path / "runs" / rid).glob("*.jsonl"))
    assert "CANARY-PAYLOAD" not in ordinary and "MAINLINE-REQUIREMENT-A" not in ordinary


def test_model_extraction_is_capped_and_exposes_omitted_source_parts():
    rows = [paragraph(f"long-{i}", f"规则{i} 应提供有效证明。" * 80) for i in range(50)]
    data = qualification_source(*rows)
    sent = []

    def gateway(ctx, task, unit, payload, validate):
        sent.append(payload)
        assert len(json.dumps({**payload, "task_type": task}, ensure_ascii=False)) <= gateway.options["max_input_chars"]
        return validate({"items": []})

    gateway.options = {"max_input_chars": 4500}
    result = run(data, [], {}, call_json=gateway)
    assert len(sent) == result["extraction_call_count"] == 3
    assert result["omitted_source_parts"] and result["scope_status"] == "partial_scope"


@pytest.mark.parametrize("valid", [True, False])
def test_equivalence_requires_one_grounded_duplicate_and_cannot_accept_unknown_target(valid):
    text = "供应商不得以联合体方式投标。"
    data = qualification_source(paragraph("one", text), paragraph("duplicate", text))
    existing = requirement(data, "duplicate", "R-other-clause")
    calls = []

    def gateway(ctx, task, unit, payload, validate):
        calls.append(task)
        assert task == "verify_high_risk_equivalence"
        audit = payload["items"][0]
        assert len(audit["candidates"]) == 1 and audit["candidates"][0]["requirement_id"] == "R-other-clause"
        return validate({"claims": [{"audit_item_id": audit["audit_item_id"],
                                     "requirement_id": "R-other-clause" if valid else "R-fabricated",
                                     "confidence": "high", "rationale": "逐字等价。"}]})

    result = run(data, [existing], plan_for(existing), call_json=gateway, annotated_items=[item("one", text)], verify=True)
    assert len(calls) == 1 and result["equivalence_called"]
    assert result["items"][0]["status"] == ("covered_elsewhere" if valid else "critical_gap")
    assert not result["findings"] if valid else result["findings"][0]["finding_id"] == "G-001"


def test_cross_chapter_overlap_reaches_review_without_dismissing_different_conditions():
    original = "拟派项目负责人须提供连续6个月社会保险证明，否则否决响应。"
    other = "拟派项目负责人须提供累计6个月社会保险证明，否则否决响应。"
    data = qualification_source(paragraph("elsewhere", other))
    existing = requirement(data, "elsewhere", "R-OTHER")

    def gateway(ctx, task, unit, payload, validate):
        assert task == "verify_high_risk_equivalence"
        audit = payload["items"][0]
        assert audit["candidates"][0]["requirement_id"] == "R-OTHER"
        assert "6个月" in audit["candidates"][0]["matching_constraints"]
        return validate({"claims": [{"audit_item_id": audit["audit_item_id"], "requirement_id": "R-OTHER",
                                     "confidence": "high", "rationale": "内容近似。"}]})

    report = run(data, [existing], plan_for(existing), call_json=gateway,
                 annotated_items=[item("independent", original, constraints=["6个月", "项目负责人"])], verify=True)
    assert report["equivalence_called"] and report["findings"][0]["status"] == "critical_gap"
