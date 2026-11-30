from zipfile import ZipFile

import pytest

from company_bid import decision_trace
from company_bid.models import DocumentPackage, ParagraphBlock, file_sha256
from company_bid.rendering import render_package
from test_batch5_parity import _section, _table
from test_l1_high_risk_rendering import _finding
from test_operator_summary import _package
from test_prescribed_cover_rendering import package_data, prepared_data
from test_review_proof_navigation import _package as proof_package, _proof


@pytest.fixture
def decisions():
    rows = []
    token = decision_trace._active.set(rows)
    try:
        yield rows
    finally:
        decision_trace._active.reset(token)


def _select(rows, rule, subject=None):
    return [row for row in rows if row["rule"] == rule and (subject is None or row["subject"] == subject)]


def test_index_trace_distinguishes_attached_target_protected_value_and_unresolved_slot(tmp_path, decisions):
    row_values = [
        ["营业执照", "须提供营业执照", "", ""],
        ["营业执照", "须提供营业执照", "人工说明", "17"],
        ["营业执照", "无需提供", "", ""],
    ]
    spec = _table("INDEX", "T-INDEX", "初步评审应答表", ["评审项目", "评审标准", "应答情况", "页码"],
                  row_values, column_widths=[6, 5, 4, 1])
    section = _section("INDEX", "初步评审应答表", [spec])
    proof = _proof(tmp_path, "LICENSE", "营业执照", provenance="user_authorized_fact")
    package = proof_package(tmp_path, [proof], index=section)
    for source in package.sources:
        if not source.path.exists():
            source.path.write_text("合成来源文件", encoding="utf-8")
    package = package.model_copy(update={"sources": [
        source.model_copy(update={"sha256": file_sha256(source.path)}) for source in package.sources
    ]})
    traced = render_package(package, tmp_path / "traced", review_document_mode="layered")
    token = decision_trace._active.set(None)
    try:
        untraced = render_package(package, tmp_path / "untraced", review_document_mode="layered")
    finally:
        decision_trace._active.reset(token)
    for role in ("bid_docx", "issues_docx", "review_appendix_docx"):
        with ZipFile(traced[role]["path"]) as left, ZipFile(untraced[role]["path"]) as right:
            assert left.read("word/document.xml") == right.read("word/document.xml")

    rows = _select(decisions, "review_index_row")
    assert [row["outcome"] for row in rows] == ["linked", "protected", "unresolved"]
    assert rows[0]["details"]["attachment_ids"] == ["LICENSE"]
    saved, = _select(decisions, "review_index_saved_word", "T-INDEX:r0c3")
    assert saved["outcome"] == "verified"
    details = saved["details"]
    target, = details["verified_targets"].values()
    assert target["contains_drawing"] and target["ooxml_locator"].startswith("word/document.xml/body/")
    assert details["word_wps_page"] == "unknown"


def test_quote_scope_and_risk_compression_show_which_actions_reached_saved_word(tmp_path, decisions):
    package = _package(tmp_path,
        ("须填写报价并注明增值税税额。", "commercial", "factual_response", "商务参数"),
        ("须递交报价电子表格及配套报价软件文件。", "qualification", "attachment", "报价附件"))
    findings = [_finding(number, f"核对条款{number}的提交要求", f"word/document.xml/body/block[{number}]",
                         risk_type="disqualification_gate", basis="hard_business")
                for number in (1, 2)]
    findings.append(_finding(3, "须递交报价电子表格及配套报价软件文件", "word/document.xml/body/block[3]",
                             risk_type="disqualification_gate", basis="hard_business"))
    findings[-1]["requirement_refs"] = ["R-2"]
    render_package(package, tmp_path / "published", review_document_mode="layered", high_risk_findings=findings)
    tax, = _select(decisions, "quotation_requirement_projection", "R-1")
    assert tax["outcome"] == "selected"
    assert tax["details"]["signals_without_step_wording"] == ["tax_amount"]
    electronic, = _select(decisions, "quotation_requirement_projection", "R-2")
    assert electronic["reason"] == "category_or_response_mode_outside_quotation_rule"
    compressed, = _select(decisions, "high_risk_front_row", "G-003")
    assert compressed["reason"] == "criterion_count_limit"
    assert compressed["details"]["signals_without_row_wording"] == ["spreadsheet", "software_export"]
    saved, = _select(decisions, "high_risk_front_saved_word", "G-003")
    appendix, = _select(decisions, "high_risk_appendix_saved_word", "G-003")
    assert saved["outcome"] == appendix["outcome"] == "verified"
    assert saved["details"]["artifact_role"] == "issues_docx"
    assert appendix["details"]["artifact_role"] == "review_appendix_docx"


def test_cover_trace_distinguishes_missing_binding_and_unrecognized_title_slot(tmp_path, decisions):
    data = prepared_data(tmp_path)
    package = DocumentPackage.model_validate(package_data(data))
    render_package(package, tmp_path / "published", review_document_mode="layered")
    title, = _select(decisions, "source_form_slot", "COVER:title")
    assert title["reason"] == "no_recognized_project_name_title_slot"
    assert title["details"]["fact_evidence"]["status"] == "fact_absent"
    number, = [row for row in _select(decisions, "source_form_slot") if row["details"]["field"] == "project_number"]
    assert number["outcome"] == "retained" and number["reason"] == "fact_absent"
    assert _select(decisions, "source_form_saved_word", "COVER:title")[0]["reason"] == "saved_ooxml_location_present"


def test_source_form_scan_records_declined_candidates_zero_candidates_and_saved_blank_cells(tmp_path, decisions):
    grid = _table("SEC-1", "SUPPLEMENT", "补充表", ["字段", "填报值"],
                  [["项目编号", ""], ["计划完成时间", " "]], source_refs=["SRC-1"], requirement_refs=["R-1"])
    package = _package(tmp_path, ("按招标原文编制。", "commercial", "fixed_text", "响应函"),
                       tables=[(1, grid["table"], [])])
    data = package.model_dump(mode="json")
    data["sources"][0]["locator"] += "; blocks=B-source"
    paragraphs = [
        ParagraphBlock(text="谨就（项目名称）提交函件，约定完成时间另填。", source_refs=["SRC-1"]),
        ParagraphBlock(text="响应在约定日期起保持____天有效。", source_refs=["SRC-1"]),
        ParagraphBlock(text="只作设想。", source_refs=["SRC-1"], content_role="proposal"),
    ]
    data["sections"][0]["blocks"][0:0] = [block.model_dump() for block in paragraphs]
    render_package(DocumentPackage.model_validate(data), tmp_path / "published", review_document_mode="layered")

    first, = _select(decisions, "source_form_scan", "SEC-1:b0")
    assert first["outcome"] == "candidates_found"
    assert first["details"]["candidate_fields"] == ["project_name"]
    assert first["details"]["replacement_count"] == 0
    assert _select(decisions, "source_form_slot")[0]["reason"] == "fact_absent"
    second, = _select(decisions, "source_form_scan", "SEC-1:b1")
    assert second["outcome"] == "no_candidates"
    assert second["details"]["source_block_ids"] == ["B-source"]
    assert second["details"]["source_locators"] == ["pdf/page[1]/line[0]"]
    third, = _select(decisions, "source_form_scan", "SEC-1:b2")
    assert third["outcome"] == "not_scanned"
    assert third["details"]["candidate_count"] is None

    row, = _select(decisions, "source_form_scan", "SUPPLEMENT:r0")
    assert row["outcome"] == "no_candidates"
    assert row["details"]["cells"][-1] == {"subject": "SUPPLEMENT:r0c1", "column": 1, "source_is_empty": True,
        "left_cell_has_text": True, "candidate_count": 0, "candidate_fields": [], "tender_field_count": 0,
        "eligible_count": 0, "replacement_count": 0}
    for subject in ("SUPPLEMENT:r0c1", "SUPPLEMENT:r1c1"):
        saved, = _select(decisions, "source_form_saved_word", subject)
        assert saved["details"]["artifact_role"] == "bid_docx"
        assert saved["details"]["section_id"] == "SEC-1"
        assert saved["details"]["saved_text_state"] == "empty"
        assert saved["details"]["ooxml_locator"].startswith("word/document.xml/body/")
