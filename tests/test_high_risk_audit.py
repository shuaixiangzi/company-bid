import hashlib
import json
from types import SimpleNamespace

import pytest

from company_bid.document_map import build_document_map
from company_bid.high_risk_audit import (MAX_EXTRACT_CALLS, SOURCE_REVIEW_PENDING, HighRiskAuditError,
                                        run_high_risk_audit)
from company_bid.provider import ProviderFailure
from company_bid.review_document import _front_risk_groups, _layered_findings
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
            prepared["issues"].append({"issue_id": f"issue-{rid}", "section_id": section["section_id"],
                                       "requirement_refs": [rid], "action": f"请落实本条：{req['text']}"})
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


def test_submission_material_recall_ignores_generic_form_issue():
    quote = "投标文件递交方式：送达216室或邮寄，现场代表须携带营业执照及身份证。"
    data = qualification_source(paragraph("delivery", quote))
    req = requirement(data, "delivery", "R-DELIVERY", category="commercial", mode="procedure")
    plan = plan_for(req)
    plan["prepared"]["review_actions"] = [{"action_id": "P-DELIVERY", "requirement_refs": ["R-DELIVERY"],
                                             "source_requirement": quote, "instruction": "按原文办理"}]
    issue, = plan["prepared"]["issues"]
    issue.update(title="指定授权书待填写", action="核查签署人与格式")
    findings = run(data, [req], plan)["findings"]
    assert any(row["quote"] == quote and row["status"] == "weakly_covered" for row in findings)
    issue.update(title="核对递交", action=quote)
    findings = run(data, [req], plan)["findings"]
    assert not any(row["quote"] == quote for row in findings)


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
    rejected = run(data, [correct], plan_for(correct), annotated_items=[annotated])
    assert rejected["items"] == [] and len(rejected["rejected_candidates"]) == 1
    assert rejected["scope_status"] == "partial_scope"

    annotated["source_spans"][0]["quote"] = "须提供2年证明技术负责人"
    rejected = run(data, [correct], plan_for(correct), annotated_items=[annotated])
    assert rejected["items"] == [] and len(rejected["rejected_candidates"]) == 1


@pytest.mark.parametrize("native_cell", [False, True])
def test_soft_wrap_and_spacing_locate_exact_native_source_interval(native_cell):
    quote = "不得低于12 \n万元并提交书面证明"
    raw = f"报价门槛。  {quote}。后文另列。"
    if native_cell:
        data = qualification_source({"block_id": "custom", "kind": "table", "rows": [["报价", raw]]})
    else:
        data = qualification_source(paragraph("custom", raw))
    candidate = item("custom", "不得低于 12万元并提交书面证明", row=0 if native_cell else None,
                     column=1 if native_cell else None, constraints=["12万元", "不得低于"])
    report = run(data, [], {}, annotated_items=[candidate])
    assert report["rejected_candidates"] == []
    audit = report["items"][0]
    location = audit["locations"][0]
    assert (location["start_char"], location["end_char"]) == (raw.index(quote), raw.index(quote) + len(quote))
    assert location["quote"] == quote
    assert (location["row"], location["column"]) == ((0, 1) if native_cell else (None, None))
    assert {"12万元", "不得低于"} <= {"".join(value.split()) for value in audit["key_constraints"]}


@pytest.mark.parametrize("quote", [
    "拟派项目负责人须提供连续16个月社会保险证明",
    "拟派项目负责人须提供连续6年社会保险证明",
    "拟派项目负责人不得提供连续6个月社会保险证明",
    "须提供资格证明",
    "须提交1234份材料",
])
def test_unverified_quote_degrades_one_model_candidate_and_preserves_coverage(quote):
    data = qualification_source(
        paragraph("ambiguous", "须提供资 格证明，须提供资格证明。"),
        paragraph("separate-numbers", "须提交12 34份材料。"),
    )
    valid = requirement(data, "other", "R-VALID")
    target = {"须提供资格证明": "ambiguous", "须提交1234份材料": "separate-numbers"}.get(quote, "independent")

    def gateway(ctx, task, unit, payload, validate):
        return validate({"items": [item(target, quote), item("other", OTHER)]})

    report = run(data, [valid], plan_for(valid), call_json=gateway)
    assert report["status"] == "ok_with_issues" and report["scope_status"] == "partial_scope"
    assert len(report["rejected_candidates"]) == 1
    assert [(row["source_block_ids"], row["status"]) for row in report["items"]] == [(["other"], "covered")]


def test_unverified_model_constraint_is_warned_and_original_hard_constraint_retained():
    text = "供应商不得提交低于12 \n万元的报价。"
    data = qualification_source(paragraph("price", text))

    def gateway(ctx, task, unit, payload, validate):
        candidate = item("price", "供应商不得提交低于12万元的报价",
                         kind="quotation_or_price_cap", constraints=["12万元", "21万元"])
        return validate({"items": [candidate]})

    report = run(data, [], {}, call_json=gateway)
    audit = report["items"][0]
    assert report["rejected_candidates"] == []
    assert {"不得", "12万元"} <= {"".join(value.split()) for value in audit["key_constraints"]}
    assert "21万元" not in audit["key_constraints"]
    assert report["warnings"]
    assert audit["status"] == "critical_gap"


@pytest.mark.parametrize(("candidate", "code"), [
    (item("missing", "须提供证明"), "HIGH_RISK_AUDIT_BLOCK_OUTSIDE_SCOPE"),
    (item("independent", MANDATORY, row=0, column=0), "HIGH_RISK_AUDIT_CELL_INVALID"),
    ({**item("independent", MANDATORY), "source_block_ids": ["other"]}, "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
    ({"risk_type": "invalid"}, "HIGH_RISK_AUDIT_SCHEMA_INVALID"),
])
def test_fabricated_source_coordinate_or_invalid_schema_stops_audit(candidate, code):
    def gateway(ctx, task, unit, payload, validate):
        return validate({"items": [item("other", OTHER), candidate]})

    with pytest.raises(HighRiskAuditError, match=code):
        run(qualification_source(), [], {}, call_json=gateway)


def test_invalid_first_quote_cannot_hide_a_later_cell_outside_request_scope(monkeypatch):
    table = {"block_id": "conditions", "kind": "table", "rows": [["技术负责人", "须提供2年证明"]]}
    data = qualification_source(table)
    selected = {"batch": 1, "sources": [["conditions", "T", 2, 0, 0, "技术负责人"]]}
    monkeypatch.setattr("company_bid.high_risk_audit._extraction_payloads", lambda *_: ([selected], []))
    candidate = item("conditions", "不存在的引文", row=0, column=0)
    candidate["source_spans"].append({"block_id": "conditions", "row": 0, "column": 1, "quote": "须提供2年证明"})

    def gateway(ctx, task, unit, payload, validate):
        return validate({"items": [candidate]})

    with pytest.raises(HighRiskAuditError, match="HIGH_RISK_AUDIT_PART_OUTSIDE_SCOPE"):
        run(data, [], {}, call_json=gateway)


def mixed_source_selection():
    supplement = "供应商须提供本地登记证明2份并加盖公章。"
    main = qualification_source()["documents"][0]
    annex = source("A", [[paragraph("annex-scope", "第一章 资格要求"),
                          {"block_id": "annex", "kind": "table", "rows": [["证明材料", supplement]]}]], docx=True)
    annex["sha256"] = "b" * 64
    data = parsed(main, annex)
    candidate = item("independent", MANDATORY, constraints=["连续6个月", "本地登记证明2份"])
    candidate["source_block_ids"].append("annex")
    candidate["source_spans"].extend(item("annex", supplement, row=0, column=1)["source_spans"])
    return data, candidate, supplement


def test_verified_mixed_source_proposal_remains_manual_even_with_an_independently_covered_clause():
    data, proposal, supplement = mixed_source_selection()
    req = requirement(data, "independent", "R-A")
    normal = item("independent", MANDATORY, constraints=["连续6个月"])

    def gateway(ctx, task, unit, payload, validate):
        assert task == "extract_high_risk_checklist"
        return validate({"items": [proposal, normal]})

    report = run(data, [req], plan_for(req), call_json=gateway, verify=True)
    assert report["independent_candidate_count"] == 2 and report["scope_status"] == "partial_scope"
    assert not report["rejected_candidates"] and not report["equivalence_called"]
    assert any(row["status"] == "covered" for row in report["items"])
    review, = report["cross_source_reviews"]
    assert review["proposal"] == proposal and review["candidate_index"] == 0 and review["batch"] == 1
    manual = [row for row in report["items"] if row["status"] == SOURCE_REVIEW_PENDING]
    assert [(row["source_id"], row["locations"][0]["quote"]) for row in manual] == [("T", MANDATORY), ("A", supplement)]
    assert all(row["proposal_sha256"] == review["proposal_sha256"] and not row["placements"]
               and not row["requirement_refs"] for row in manual)
    assert len({row["audit_item_id"] for row in report["items"]}) == len(report["items"])
    assert "本地登记证明2份" not in manual[0]["key_constraints"] and "连续6个月" not in manual[1]["key_constraints"]
    warning, = [row for row in report["warnings"] if row["code"] == "HIGH_RISK_AUDIT_MIXED_SOURCE_REVIEW_PENDING"]
    assert warning["audit_item_ids"] == [row["audit_item_id"] for row in manual]

    sources = {source_id: SimpleNamespace(kind="tender", title=title, sha256=sha, locator="整份")
               for source_id, title, sha in [("T", "招标主件", "a" * 64), ("A", "填报附件", "b" * 64)]}
    findings = _layered_findings(report["findings"], "risk", "G", {"sources": sources, "requirements": {}}, {})
    findings = [row for row in findings if row["status"] == SOURCE_REVIEW_PENDING]
    assert [row["source_refs"] for row in findings] == [["T"], ["A"]]
    assert findings[0]["locations"] == ["招标主件 第2页"]
    assert findings[1]["locations"][0].startswith("填报附件 ") and "第2列" in findings[1]["locations"][0]
    assert _front_risk_groups(findings) == [[findings[0]], [findings[1]]]


def test_unquoted_declared_blocks_keep_packet_source_and_do_not_count_as_covered():
    price = "报价总价与各项单价合计冲突时以单价计算为准。"
    exception = "单价小数点有明显错误时除外。"
    table = {"kind": "table", "block_id": "price-exception", "rows": [["修正报价", exception]]}
    data = qualification_source(paragraph("price", price), table)
    requirement_row = requirement(data, "independent", "R-A")
    complete = item("independent", MANDATORY)
    partial = item("price", price, kind="quotation_or_price_cap", constraints=["无原件支持的3万元", exception])
    partial["source_block_ids"] = ["price-exception", "price"]

    def gateway(ctx, task, unit, payload, validate):
        assert task == "extract_high_risk_checklist"
        return validate({"items": [complete, partial]})

    report = run(data, [requirement_row], plan_for(requirement_row), call_json=gateway)
    assert report["independent_candidate_count"] == 2 and report["scope_status"] == "partial_scope"
    assert any(row["status"] == "covered" for row in report["items"])
    assert not report["rejected_candidates"]
    review, = report["incomplete_source_reviews"]
    assert review["proposal"] == partial and review["missing_quote_block_ids"] == ["price-exception"]
    manual, = [row for row in report["items"] if row["status"] == SOURCE_REVIEW_PENDING]
    assert manual["proposal_sha256"] == review["proposal_sha256"]
    assert not manual["requirement_refs"] and not manual["placements"] and not manual["key_constraints"]
    assert [(loc["block_id"], loc["row"], loc["column"], loc["source_basis"]) for loc in manual["locations"]] == [
        ("price", None, None, "validated_model_quote"), ("price-exception", 0, 0, "unquoted_batch_source"),
        ("price-exception", 0, 1, "unquoted_batch_source")]
    origin = SimpleNamespace(kind="tender", title="招标主件", sha256="a" * 64, locator="整份")
    findings = _layered_findings(report["findings"], "risk", "G", {"sources": {"T": origin}, "requirements": {}}, {})
    finding, = [row for row in findings if row["status"] == SOURCE_REVIEW_PENDING]
    assert finding["source_refs"] == ["T"] and exception in finding["quote"] and "3万元" not in finding["quote"]
    assert "例外" in finding["action"] and "报价表" in finding["action"]
    assert [finding] in _front_risk_groups(findings)


@pytest.mark.parametrize(("fault", "code"), [
    ("unknown_block", "HIGH_RISK_AUDIT_BLOCK_OUTSIDE_SCOPE"),
    ("outside_batch", "HIGH_RISK_AUDIT_PART_OUTSIDE_SCOPE"),
    ("other_original", "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
    ("undeclared_quote", "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
    ("duplicate_selection", "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
    ("bad_quote", "HIGH_RISK_AUDIT_QUOTE_NOT_UNIQUE"),
    ("cut_amount", "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
])
def test_unquoted_declared_blocks_keep_original_and_packet_guards(fault, code, monkeypatch):
    from company_bid.high_risk_audit import _extraction_payloads

    price = "投标报价上限为15万元。"
    data = qualification_source(paragraph("price", price))
    proposal = item("price", price, kind="quotation_or_price_cap")
    proposal["source_block_ids"].append("other")
    if fault == "unknown_block":
        proposal["source_block_ids"][1] = "unknown"
    elif fault == "outside_batch":
        def omit_block(*args):
            requests, omitted = _extraction_payloads(*args)
            for payload in requests:
                payload["sources"] = [row for row in payload["sources"] if row[0] != "other"]
            return requests, omitted

        monkeypatch.setattr("company_bid.high_risk_audit._extraction_payloads", omit_block)
    elif fault == "other_original":
        data = parsed(data["documents"][0], source("A", [[paragraph("annex", "第一章 资格要求"),
            paragraph("foreign", "投标报价上限为21万元。")]]))
        proposal["source_block_ids"][1] = "foreign"
    elif fault == "undeclared_quote":
        proposal["source_block_ids"] = ["other"]
    elif fault == "duplicate_selection":
        proposal["source_spans"].append(dict(proposal["source_spans"][0]))
    elif fault in {"bad_quote", "cut_amount"}:
        proposal["source_spans"][0]["quote"] = "21万元" if fault == "bad_quote" else "15"

    def gateway(ctx, task, unit, payload, validate):
        return validate({"items": [proposal]})

    with pytest.raises(HighRiskAuditError, match=code):
        run(data, [], {}, call_json=gateway)


@pytest.mark.parametrize(("fault", "code"), [
    ("outside_batch", "HIGH_RISK_AUDIT_PART_OUTSIDE_SCOPE"),
    ("unknown_block", "HIGH_RISK_AUDIT_BLOCK_OUTSIDE_SCOPE"),
    ("wrong_cell", "HIGH_RISK_AUDIT_CELL_INVALID"),
    ("extra_id", "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
    ("duplicate_position", "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
    ("numeric_quote", "HIGH_RISK_AUDIT_QUOTE_NOT_UNIQUE"),
    ("ambiguous_quote", "HIGH_RISK_AUDIT_QUOTE_NOT_UNIQUE"),
    ("numeric_constraint", "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
    ("numeric_summary", "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
    ("numeric_summary_wrong_unit", "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
    ("amount_constraint_suffix", "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
    ("amount_quote_without_unit", "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
    ("amount_summary_suffix", "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
    ("amount_summary_reversed_range", "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
    ("amount_constraint_range_endpoint", "HIGH_RISK_AUDIT_SOURCE_SELECTION_INVALID"),
    ("missing_field", "HIGH_RISK_AUDIT_SCHEMA_INVALID"),
])
def test_mixed_source_proposal_with_invalid_evidence_stops(fault, code, monkeypatch):
    from company_bid.high_risk_audit import _extraction_payloads

    data, proposal, supplement = mixed_source_selection()
    if fault == "outside_batch":
        def omit_cell(*args):
            requests, omitted = _extraction_payloads(*args)
            for payload in requests:
                payload["sources"] = [row for row in payload["sources"] if (row[0], row[4]) != ("annex", 1)]
            return requests, omitted

        monkeypatch.setattr("company_bid.high_risk_audit._extraction_payloads", omit_cell)
    elif fault == "unknown_block":
        proposal["source_spans"][1]["block_id"] = "unregistered"
    elif fault == "wrong_cell":
        proposal["source_spans"][1]["column"] = 2
    elif fault == "extra_id":
        proposal["source_block_ids"].append("other")
    elif fault == "duplicate_position":
        proposal["source_spans"].append(proposal["source_spans"][1])
    elif fault == "numeric_quote":
        proposal["source_spans"][1]["quote"] = supplement.replace("2份", "3份")
    elif fault == "ambiguous_quote":
        block(data, "annex")["rows"][0][1] = supplement * 2
    elif fault == "numeric_constraint":
        proposal["key_constraints"][1] = "本地登记证明3份"
    elif fault == "numeric_summary":
        proposal["summary"] = "需提交3份证明"
    elif fault == "numeric_summary_wrong_unit":
        proposal["summary"] = "需派2人"
    elif fault.startswith("amount_"):
        cap = ("投标报价须在5万元至15万元范围内。" if "range" in fault else "投标报价上限为15万元。")
        block(data, "annex")["rows"][0][1] = cap
        proposal["source_spans"][1]["quote"] = "15" if fault == "amount_quote_without_unit" else cap
        proposal["key_constraints"][1] = {"amount_constraint_suffix": "5万元",
                                          "amount_constraint_range_endpoint": "15万元"}.get(fault, cap)
        if fault == "amount_summary_suffix":
            proposal["summary"] = "投标报价上限为5万元"
        elif fault == "amount_summary_reversed_range":
            proposal["summary"] = "投标报价须在15万元至5万元范围内"
    elif fault == "missing_field":
        del proposal["key_constraints"]

    def gateway(ctx, task, unit, payload, validate):
        return validate({"items": [proposal]})

    with pytest.raises(HighRiskAuditError, match=code):
        run(data, [], {}, call_json=gateway)


@pytest.mark.parametrize("code", ["PROVIDER_TRUNCATED_OR_INCOMPLETE", "PROVIDER_TRANSPORT_FAILED", "PROVIDER_RUN_BUDGET_EXCEEDED"])
def test_provider_failure_is_not_degraded_to_candidate_rejection(code):
    def gateway(ctx, task, unit, payload, validate):
        raise ProviderFailure(code)

    with pytest.raises(ProviderFailure, match=code):
        run(qualification_source(), [], {}, call_json=gateway)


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
    assert len(sent) == result["extraction_call_count"] == MAX_EXTRACT_CALLS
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


def test_verified_coordinates_are_deduplicated_and_compared_in_original_order():
    cells = [["岗位", "条件"], ["项目经理", "须提供2年证明"]]
    data = qualification_source({"block_id": "table-order", "kind": "table", "rows": cells})
    row = requirement(data, "table-order", "R-ordered", quote="\t".join(cells[1]), table_row=1)
    candidate = item("table-order", cells[1][1], row=1, column=1, constraints=["项目经理", "2年"])
    candidate["source_spans"].append({"block_id": "table-order", "row": 1, "column": 0, "quote": cells[1][0]})
    candidate["source_spans"].append(dict(candidate["source_spans"][0]))
    candidate["source_block_ids"].append("table-order")

    def gateway(ctx, task, unit, payload, validate):
        return validate({"items": [candidate]})

    report = run(data, [row], plan_for(row, placement="table"), call_json=gateway)
    assert report["rejected_candidates"] == []
    assert report["items"][0]["status"] == "covered"
    assert [location["column"] for location in report["items"][0]["locations"]] == [0, 1]
    assert [location["quote"] for location in report["items"][0]["locations"]] == cells[1]


@pytest.mark.parametrize("use_fallback", [False, True])
def test_contract_body_and_annex_are_excluded_even_if_map_flags_them(use_fallback):
    data = parsed(source("T", [
        [paragraph("notice", "第一章 采购公告"), paragraph("price", "最高投标限价为9万元。")],
        [paragraph("qualification", "第二章 资格要求"), paragraph("qualification-proof", OTHER)],
        [paragraph("evaluation", "第三章 评审办法"), paragraph("score", "评分最多5分。")],
        [paragraph("formats", "第四章 投标文件格式"), paragraph("signing", "供应商应在报价函上签章。"),
         paragraph("terms", "第五章 合同条款"), paragraph("terms-line", "合同双方必须签章。")],
        [paragraph("annex", "合同附件1"), paragraph("annex-line", "附件由双方盖章。")],
    ]))
    ctx = Context()
    outline = build_document_map(ctx, data)
    for zone in outline["document_zones"]:
        if zone["zone_role"] in {"contract_terms", "contract_annex", "response_format_section"}:
            zone["is_high_risk_audit_scope"] = True
        if use_fallback and zone["zone_role"] == "evaluation_scoring":
            zone.update(zone_role="other", is_high_risk_audit_scope=False)

    sent = set()

    def gateway(ctx, task, unit, payload, validate):
        sent.update(row[0] for row in payload["sources"])
        return validate({"items": [item("price", "最高投标限价为9万元。", kind="quotation_or_price_cap")]})

    report = run_high_risk_audit(ctx, data, outline, [], {}, call_json=gateway)
    assert set(report["scope_block_ids"]) == sent
    assert {"price", "qualification-proof", "score", "signing"} <= sent
    assert sent.isdisjoint({"terms", "terms-line", "annex", "annex-line"})
    assert report["omitted_source_parts"] == []
    assert report["audit_scope_fallback"] is use_fallback
    assert report["scope_status"] == ("partial_scope" if use_fallback else "selected_scope_audited")

    data["documents"][0]["units"][-1]["coverage"] = {"status": "needs_ocr"}
    with pytest.raises(HighRiskAuditError, match="TENDER_READING_INCOMPLETE"):
        run_high_risk_audit(ctx, data, outline, [], {}, call_json=gateway)


def test_tender_business_falsely_classified_as_contract_is_retained():
    data = parsed(source("T", [[paragraph("intro", "采购公告"), paragraph("bid", "商务要求"),
        paragraph("cap", "投标总价采用总价包干，不得低于企业成本。"), paragraph("other", "商务交付"),
        paragraph("duration", "服务期为12个月。"), paragraph("contract", "合同文本"),
        paragraph("later", "服务期和报价以合同签章为准。"), paragraph("annex", "合同附件"),
        paragraph("addendum", "约定低于企业成本的结算处理。")]]))
    ctx = Context()
    outline = build_document_map(ctx, data)
    outline["document_zones"] = [
        {"zone_id": f"zone-{i}", "zone_role": role, "title": title, "start_block_id": start, "end_block_id": end,
         "is_high_risk_audit_scope": True, "reading_incomplete": False}
        for i, (start, end, title, role) in enumerate([
            ("intro", "intro", "采购公告", "notice_or_bidder_info"),
            ("bid", "cap", "商务要求", "contract_terms"), ("other", "duration", "商务交付", "contract_terms"),
            ("contract", "later", "合同文本", "contract_terms"), ("annex", "addendum", "合同附件", "contract_annex"),
        ])]
    result = run_high_risk_audit(ctx, data, outline, [], {}, annotated_items=[])
    assert {"bid", "cap", "other", "duration"} <= set(result["scope_block_ids"])
    assert not {"contract", "later", "annex", "addendum"} & set(result["scope_block_ids"])


def test_appendix_only_review_action_never_counts_as_visible_coverage():
    text = "响应人报价不得超过最高投标限价。"
    data = qualification_source(paragraph("price", text))
    req = requirement(data, "price", "R-price", category="procedure", mode="procedure")
    plan = plan_for(req, placement="procedure")
    plan["prepared"]["review_actions"] = [{"action_id": "A", "requirement_refs": ["R-price"],
                                        "source_requirement": text, "instruction": "复核限价"}]
    result = run(data, [req], plan, annotated_items=[item("price", text, kind="quotation_or_price_cap")])
    proof = next(candidate for candidate in result["items"] if candidate["source_block_ids"] == ["price"])
    assert proof["status"] == "weakly_covered" and not proof["placements"]
    assert any(finding["audit_item_id"] == proof["audit_item_id"] for finding in result["findings"])


@pytest.mark.parametrize(("issue_title", "expected"), [
    ("按评分标准核对全部材料", "weakly_covered"), ("编制同类业绩及合同材料", "weakly_covered"),
    ("补交活动荣誉原件", "covered"),
])
def test_entire_table_citation_requires_this_rows_specific_placement(issue_title, expected):
    rows = [["类别", "说明"], ["活动荣誉", "证书核分"], ["同类业绩", "合同核分"], ["设备能力", "清单核分"]]
    data = qualification_source({"block_id": "wide-grid", "kind": "table", "rows": rows})
    req = requirement(data, "wide-grid", "R-whole", quote="\n".join("\t".join(row) for row in rows))
    plan = plan_for(req)
    plan["prepared"]["issues"][0].update(title=issue_title, source_requirement=req["text"], action="对照原件")
    result = run(data, [req], plan, annotated_items=[item("wide-grid", "活动荣誉", row=1, column=0,
                                                          kind="scoring_criterion")])
    proof = next(candidate for candidate in result["items"] if candidate["source_block_ids"] == ["wide-grid"])
    assert proof["status"] == expected


@pytest.mark.parametrize(("action", "expected"), [
    ("核对全部条件并补齐证件。", "weakly_covered"),
    ("核对并补交工程检验一级证，不符合时补设备检测许可证。", "weakly_covered"),
    ("核对并补交工程检验十一级证或设备检测二级许可证。", "weakly_covered"),
    ("核对一级用工许可及二级计量资质。", "weakly_covered"),
    ("核对并补交有效的工程检验一级证或设备检测二级许可证。", "covered"),
])
def test_certificate_issue_must_carry_same_items_thresholds_and_subject(action, expected):
    text = "（4）供应商须提交工程检验一级证或设备检测二级许可证，证件须在有效期内。"
    data = qualification_source(paragraph("license", text))
    req = requirement(data, "license", "R-license")
    other = requirement(data, "other", "R-other")
    plan = plan_for(req, other)
    issue = plan["prepared"]["issues"][0]
    issue.update(title="全部资质待核对及补充", action=action, requirement_refs=["R-license", "R-other"],
                 source_requirement=text, reason=text)
    annotation = item("license", text, kind="mandatory_certificate_or_screenshot",
                      constraints=["工程检验一级证", "设备检测二级许可证"])
    result = run(data, [req, other], plan, annotated_items=[annotation])
    audited = next(row for row in result["items"] if row["source_block_ids"] == ["license"])
    assert audited["status"] == expected
    assert any(finding["audit_item_id"] == audited["audit_item_id"] for finding in result["findings"]) == (expected != "covered")


def test_qualification_concrete_attachment_still_covers_explicit_threshold():
    text = "本项目须具有省级主管部门颁发的设备检测二级许可证。"
    data = qualification_source(paragraph("license", text))
    req = requirement(data, "license", "R-license")
    plan = plan_for(req, placement="attachment")
    plan["prepared"]["attachments"] = [{"attachment_id": "proof-license", "section_id": "section-R-license",
                                        "requirement_refs": ["R-license"], "title": "设备检测二级许可证"}]
    result = run(data, [req], plan, annotated_items=[item("license", text, kind="mandatory_certificate_or_screenshot")])
    assert result["items"][0]["status"] == "covered"
    assert [place["placement_id"] for place in result["items"][0]["placements"]] == ["proof-license"]


def test_generic_issue_does_not_cover_unnumbered_mandatory_clause_even_with_single_reference():
    text = "供应商须提交有效的营业执照。"
    data = qualification_source(paragraph("license", text))
    req = requirement(data, "license", "R-license")
    plan = plan_for(req)
    plan["prepared"]["issues"][0].update(title="资料待核", action="核对全部要求并补齐对应材料。")
    annotated = item("license", text, kind="mandatory_certificate_or_screenshot")
    result = run(data, [req], plan, annotated_items=[annotated])
    assert result["items"][0]["status"] == "weakly_covered"
    plan["prepared"]["issues"][0]["action"] = "确认营业执照有效且附原件扫描件。"
    result = run(data, [req], plan, annotated_items=[annotated])
    assert result["items"][0]["status"] == "covered"


def test_business_completion_deadline_from_native_source_needs_visible_complete_placement():
    rows = [["条款名称", "起算事件", "时长", "验收条件"],
            ["工期", "合同生效", "18个工作日", "内完成竣工验收。"]]
    data = qualification_source(paragraph("procurement", "第三部分 采购项目需求"),
                                paragraph("business", "I 商务要求"),
                                {"block_id": "duration", "kind": "table", "rows": rows},
                                paragraph("template", "拟签订的合同文本"),
                                {"block_id": "template-duration", "kind": "table", "rows": rows})
    ctx = Context()
    outline = build_document_map(ctx, data)
    outline["document_zones"] = [
        {"zone_id": "supply", "zone_role": "technical_spec", "title": "采购项目需求",
         "start_block_id": "procurement", "end_block_id": "duration", "is_high_risk_audit_scope": False,
         "reading_incomplete": False},
        {"zone_id": "contract", "zone_role": "contract_terms", "title": "拟签订的合同文本",
         "start_block_id": "template", "end_block_id": "template-duration", "is_high_risk_audit_scope": True,
         "reading_incomplete": False},
    ]
    text = "\t".join(rows[1])
    req = requirement(data, "duration", "R-deadline", quote=text, table_row=1,
                      category="commercial", mode="procedure")
    plan = plan_for(req)
    plan["prepared"]["review_actions"] = [{"action_id": "P-deadline", "requirement_refs": ["R-deadline"],
                                             "source_requirement": text, "instruction": "按合同开展。"}]
    issue, = plan["prepared"]["issues"]

    def finding(requirements, prepared):
        report = run_high_risk_audit(Context(), data, outline, requirements, prepared, annotated_items=[])
        selected, = [row for row in report["items"] if row.get("structured_source", {}).get("completion_deadline")]
        assert selected["source_block_ids"] == ["duration"]
        assert selected["structured_source"]["completion_deadline"] == {
            "trigger": "合同生效", "duration": "18个工作日", "finish": "完成竣工验收"}
        return selected

    assert finding([], {})["status"] == "critical_gap"
    issue.update(title="工期待核", action="复核18个工作日内完成竣工验收。")
    assert finding([req], plan)["status"] == "weakly_covered"
    issue["action"] = "复核合同生效后118个工作日内完成竣工验收。"
    assert finding([req], plan)["status"] == "weakly_covered"
    issue["action"] = "复核合同生效后18个工作日内完成竣工验收。"
    assert finding([req], plan)["status"] == "covered"


def test_structured_gate_rows_supplement_and_deduplicate_independent_response():
    first = "（1）使用同一设备提交不同响应文件。"
    second = "（2）将不同供应商的报价文件相互混装。"
    data = qualification_source(paragraph("gate-intro", "出现下列情形之一的，视为无效响应："),
                                paragraph("gate-first", first), paragraph("gate-second", second))

    def gateway(ctx, task, unit, payload, validate):
        return validate({"items": [item("gate-first", first)]})

    result = run(data, [], {}, call_json=gateway)
    gates = [finding for finding in result["findings"]
             if finding.get("structured_source", {}).get("basis") == "enumerated_gate"]
    assert result["independent_candidate_count"] == 1 and result["structured_candidate_count"] == 2
    assert [finding["quote"] for finding in gates] == [first, second]
    assert gates[0]["structured_source"]["group"] == gates[1]["structured_source"]["group"]
    assert len(result["findings"]) == len(gates)


@pytest.mark.parametrize(("title", "first_status"), [
    ("指定文字格式或签章待核", "weakly_covered"), ("核查是否使用同一设备提交不同响应文件", "covered"),
])
def test_one_generic_issue_cannot_cover_the_whole_numbered_gate_list(title, first_status):
    first = "（1）使用同一设备提交不同响应文件。"
    second = "（2）将不同供应商的报价文件相互混装。"
    text = f"出现下列情形之一的，视为无效响应：\n{first}\n{second}"
    data = qualification_source(paragraph("gate-list", text))
    req = requirement(data, "gate-list", "R-list")
    plan = plan_for(req)
    plan["prepared"]["issues"][0].update(title=title, source_requirement=text, action="按原格式核对")
    result = run(data, [req], plan, annotated_items=[])
    gates = [item for item in result["items"] if item.get("structured_source", {}).get("basis") == "enumerated_gate"]
    assert [item["status"] for item in gates] == [first_status, "weakly_covered"]


@pytest.mark.parametrize("price_rule", ["", "价格得分按下列计分办法计算。"])
def test_native_review_grids_override_unclassified_zones_with_only_verified_price_context(price_rule):
    def table(key, rows):
        return {"block_id": key, "kind": "table", "rows": rows}

    score = [["评分项目", "权重", "评分准则", "响应情况"], ["价格", "10", price_rule, ""],
             ["服务方案", "30", "提供设备台账得5分。", "待填写"]]
    qual = [["评审因素", "评审标准", "响应情况"], ["资格性审查标准", "", ""],
            ["营业执照", "须具备有效的营业执照。", "待填写"], ["报价有效性", "报价超出限价的视为无效。", ""]]
    data = qualification_source(
        paragraph("formula", "投标报价得分＝（评标基准价／投标报价）×100"),
        paragraph("unrelated", "不得忽略下一节内容。"), table("scores", score),
        paragraph("following-formula", "投标报价分根据调整系数计算。"),
        paragraph("boundary", "第四章 技术要求"), paragraph("later-formula", "投标报价分＝基本分×80%"),
        table("qual-check", qual), table("illustration", score), table("running", qual),
        table("blank", [qual[0], ["营业执照", "", ""]]),
        table("response-form", [["资格性审查应答表", "", ""], *qual]),
        table("contract-scores", score), table("contract-annex", qual), table("toc-grid", score),
    )
    ctx = Context()
    outline = build_document_map(ctx, data)
    entries = [
        ("notice", "intro", "notice_or_bidder_info"), ("qualification", "other", "qualification"),
        ("formula", "following-formula", "other"), ("boundary", "response-form", "technical_spec"),
        ("contract-scores", "contract-scores", "contract_terms"), ("contract-annex", "contract-annex", "contract_annex"),
        ("toc-grid", "toc-grid", "toc"), ("evaluation", "evaluation-note", "evaluation_scoring"),
    ]
    outline["document_zones"] = [
        {"zone_id": f"zone-{i}", "zone_role": role, "title": None, "start_block_id": start, "end_block_id": end,
         "is_high_risk_audit_scope": role in {"notice_or_bidder_info", "qualification", "evaluation_scoring"},
         "reading_incomplete": False}
        for i, (start, end, role) in enumerate(entries)
    ]
    outline["illustration_blocks"] = [{"block_id": "illustration", "role": "diagram", "related_requirement_block_ids": []}]
    report = run_high_risk_audit(ctx, data, outline, [], {}, annotated_items=[], safe_skips={"running"})
    scope = set(report["scope_block_ids"])
    assert {"scores", "formula", "following-formula", "qual-check"} <= scope
    assert not {"unrelated", "boundary", "later-formula", "illustration", "running", "blank", "response-form", "contract-scores",
                "contract-annex", "toc-grid"} & scope
    scores = [entry for entry in report["findings"] if entry["structured_source"]["basis"] == "scoring_row"]
    assert [entry["structured_source"]["row_anchor"]["row"] for entry in scores] == [1, 2]
    assert scores[0]["source_block_ids"] == (["scores"] if price_rule else ["formula", "scores", "following-formula"])
    assert scores[1]["source_block_ids"] == ["scores"]
    assert all(entry["column"] != 3 for score in scores for entry in score["locations"] if entry["row"] is not None)
    qualification = [entry for entry in report["findings"] if entry["structured_source"]["basis"] == "qualification_row"]
    assert [entry["risk_type"] for entry in qualification] == ["qualification_requirement", "disqualification_gate"]
    assert [entry["locations"][0]["row"] for entry in qualification] == [2, 3]


def test_labor_floors_are_reported_for_appendix_only_or_absent_placements():
    insurance = "供应商必须依法为拟派员工缴纳社会保险和住房公积金。"
    compensation = "派驻人员月平均应发工资不得低于人民币3400元/人。"
    unrelated = "拟派员工无需另行办理社会保险，费用已包含在报价测算中。"
    data = qualification_source(paragraph("insurance", insurance), paragraph("pay", compensation),
                                paragraph("incidental", unrelated),
                                paragraph("coverage", "工作人员需告知员工保险政策及缴费方式。"),
                                paragraph("exemption", "按有关规定，拟派人员无需另行办理社会保险。"))
    req = requirement(data, "insurance", "R-insurance", category="commercial", mode="procedure")
    plan = plan_for(req, placement="procedure")
    plan["prepared"]["review_actions"] = [{"action_id": "P", "requirement_refs": ["R-insurance"],
                                            "source_requirement": insurance, "instruction": "核对手续"}]
    report = run(data, [req], plan, annotated_items=[])
    findings = [entry for entry in report["findings"] if entry["risk_type"] == "personnel_or_social_security"]
    assert [(entry["source_block_ids"], entry["status"]) for entry in findings] == [
        (["insurance"], "weakly_covered"), (["pay"], "critical_gap"),
    ]
    assert "缴纳安排" in findings[0]["action"] and "应发工资底线" in findings[1]["action"]

    visible = plan_for(req)
    visible["prepared"]["review_actions"] = plan["prepared"]["review_actions"]
    report = run(data, [req], visible, annotated_items=[])
    assert not any(entry["source_block_ids"] == ["insurance"] for entry in report["findings"])


@pytest.mark.parametrize("insurance", ["雇主责任险", "雇主责任保险", "意外伤害险", "意外伤害保险"])
def test_mandatory_worker_insurance_names_are_retained_with_distinct_action(insurance):
    data = qualification_source(
        paragraph("worker", f"供应商须为本项目派驻工作人员投保{insurance}。"),
        paragraph("incidental", f"本项目预算已涵盖不同类型{insurance}的参考成本。"),
    )
    report = run(data, [], {}, annotated_items=[])
    finding, = [entry for entry in report["findings"] if entry["risk_type"] == "personnel_or_social_security"]
    assert finding["source_block_ids"] == ["worker"]
    assert insurance in finding["quote"] and "投保" in finding["action"]


@pytest.mark.parametrize("wording", ["供应商应为派驻员工缴纳社保。", "派驻人员社保须由供应商缴纳。",
                                     "派驻员工的社会保险由供应商足额缴纳。", "人员的雇主责任保险应由供应商购买。"])
def test_worker_insurance_accepts_both_word_orders_and_excludes_card_or_waiver(wording):
    data = qualification_source(
        paragraph("worker", wording), paragraph("exempt", "派驻人员社保无须由供应商另行缴纳。"),
        paragraph("card", "派驻人员应办理社保卡。"), paragraph("lookup", "派驻人员须办理社保查询。"),
    )
    report = run(data, [], {}, annotated_items=[])
    finding, = [entry for entry in report["findings"] if entry["risk_type"] == "personnel_or_social_security"]
    assert finding["source_block_ids"] == ["worker"]


def test_high_risk_extract_caps_batch_size_even_when_provider_max_input_is_80k():
    # Raising provider max_input_chars (e.g. 80K for semantic material catalogs) must not
    # pack 80K chars into a single high-risk audit extract call and trigger 32K output truncation.
    blocks = [paragraph(f"q-{i}", f"资格与废标条款第{i}条：" + "必须严格响应招标文件规定并提供证明。" * 25)
              for i in range(60)]
    data = qualification_source(*blocks)
    ctx = Context()
    outline = build_document_map(ctx, data)
    payloads = []

    def gateway(ctx, task, unit, payload, validate):
        payloads.append(payload)
        return validate({"items": []})

    gateway.options = {"max_input_chars": 80000}
    run_high_risk_audit(ctx, data, outline, [], {}, call_json=gateway)
    assert len(payloads) >= 2
    assert all(len(json.dumps(p, ensure_ascii=False)) <= 24000 for p in payloads)
