"""A readable clause may await review. Reading and checkpoint integrity still gate N3."""
import copy
import hashlib

import pytest

from company_bid.extraction import PlanningError, extract_requirements
from company_bid.models import DocumentPackage
from company_bid.pipeline import build_executor
from company_bid.planning import plan_bid
from company_bid.rendering import _render_bid
from company_bid.review_document import render_layered_review
from test_source_selected_citations import Context, block, fixture, live_candidate, selected


def auto_context():
    context = Context()
    context.execution_config = {"run_purpose": "default_automatic_chain"}
    return context


def test_planning_keeps_disputed_form_and_unclassified_readable_source(tmp_path):
    manifest, parsed = fixture(tmp_path)
    requirement = block(parsed, "R", "请按《服务承诺书》提交本项确认内容。")
    orphan = block(parsed, "U", "维护周期及异常条件应经采购方书面确认。")

    def call(ctx, task, unit, payload, validate):
        raw = live_candidate(payload, selected(requirement))
        raw["requirements"][0].update(category="commercial", response_mode="fixed_text", format_status="conflict", format_title="服务承诺书")
        raw["unresolved_block_ids"] = ["U"]
        return validate(raw)

    extracted = extract_requirements(auto_context(), parsed, manifest, call, {})
    assert extracted["status"] == "ok_with_issues"
    assert [row["block_id"] for row in extracted["unresolved_source_review"]] == ["U"]
    context = auto_context()
    prepared = plan_bid(context, extracted, parsed, manifest, None, {})
    assert any(entry["text"] == orphan["text"] for section in prepared["sections"] for entry in section["fixed_content"])
    report = context.captures["n3-planning-report"]
    assert report["status"] == "ok_with_issues"
    assert {row["reason"] for row in report["format_review_findings"]} >= {
        "required_response_format_unresolved", "unresolved_source_review"}
    assert "material_matching" in report
    assert all(row["source_refs"] and row["quote"] for row in report["format_review_findings"]
               if row["reason"] in {"required_response_format_unresolved", "unresolved_source_review"})

    changed = copy.deepcopy(extracted)
    changed["unresolved_source_review"] = []
    with pytest.raises(PlanningError, match="EXTRACTION_SOURCE_REVIEW_MISMATCH"):
        plan_bid(auto_context(), changed, parsed, manifest, None, {})


def test_unread_tender_still_stops_before_any_model_callback(tmp_path):
    manifest, parsed = fixture(tmp_path)
    block(parsed, "Q", "资格门槛示例。")
    parsed["documents"][0]["units"][0]["coverage"]["status"] = "failed"
    with pytest.raises(PlanningError, match="TENDER_READING_INCOMPLETE"):
        extract_requirements(auto_context(), parsed, manifest, lambda *_: pytest.fail("unexpected request"), {})


def test_readable_source_without_model_selections_remains_visible(tmp_path):
    manifest, parsed = fixture(tmp_path)
    original = block(parsed, "Q", "请逐项核实维护人员与进场时间。")

    def call(ctx, task, unit, payload, validate):
        candidate = live_candidate(payload, selected(original))
        candidate["requirements"] = []
        return validate(candidate)

    extracted = extract_requirements(auto_context(), parsed, manifest, call, {})
    assert extracted["status"] == "ok_with_issues"
    plan = plan_bid(auto_context(), extracted, parsed, manifest, None, {})
    assert any(item["text"] == original["text"] for section in plan["sections"] for item in section["fixed_content"])
    assert plan["issues"]


def test_ocr_degradations_flow_from_frozen_n1_into_compact_l1_and_page_level_appendix(tmp_path):
    manifest, parsed = fixture(tmp_path)
    line = block(parsed, "Q", "合成项目须核对进场时间。")
    tender, = parsed["documents"]
    first, = tender["units"]

    def warning(coverage, locator, *, page_only=False):
        code = "OCR_NO_TEXT" if page_only else "OCR_MARKUP_INVALID"
        kind = "ocr_page_non_text_degraded" if page_only else "ocr_local_image_degraded"
        prefix = "PAGE_OCR_NON_TEXT_UNCONFIRMED" if page_only else "LOCAL_IMAGE_OCR_UNCONFIRMED"
        coverage.setdefault("warnings", []).append(f"{prefix}:{locator}:{code}")
        coverage.setdefault("transformations", []).append({"kind": kind, "locator": locator, "error_code": code,
            "disposition": "needs_human_source_check"})

    for locator in ("pdf/page[1]/image[0]", "pdf/page[1]/image[1]", "pdf/page[1]/image[0]", "pdf/page[8]/image[2]"):
        warning(first["coverage"], locator)
    first["coverage"]["warnings"].append("LOCAL_IMAGE_OCR_UNCONFIRMED:pdf/page[1]/image[7]:OCR_MARKUP_INVALID")
    second = {"unit_id": "U2", "source_id": "T", "locator": "pdf/page[2]", "page": 2,
              "coverage": {"status": "empty"}, "blocks": []}
    warning(second["coverage"], second["locator"], page_only=True)
    tender["units"].append(second)

    supplement = {"source_id": "T-SUPPLEMENT", "role": "project_supplement", "format": "pdf", "units": [
        {"unit_id": "PS1", "source_id": "T-SUPPLEMENT", "locator": "pdf/page[1]", "page": 1,
         "coverage": {"status": "read"}, "blocks": []}]}
    warning(supplement["units"][0]["coverage"], "pdf/page[1]/image[0]")
    parsed["documents"].append(supplement)
    manifest["source_roles"]["T-SUPPLEMENT"] = "project_supplement"
    manifest["sources"].append({**manifest["sources"][0], "source_id": "T-SUPPLEMENT", "title": "规范附件",
                                "path": str(tmp_path / "supplement.txt"), "kind": "manual_input"})
    for source, document in zip(manifest["sources"], parsed["documents"], strict=True):
        content = source["title"].encode()
        (tmp_path / source["path"]).write_bytes(content)
        source["sha256"] = document["sha256"] = hashlib.sha256(content).hexdigest()

    def no_requirements(ctx, task, unit, payload, validate):
        wire = live_candidate(payload, selected(line))
        wire["requirements"] = []
        return validate(wire)

    ctx = auto_context()
    extracted = extract_requirements(ctx, parsed, manifest, no_requirements, {})
    prepared = plan_bid(ctx, extracted, parsed, manifest, None, {})
    findings = [row for row in ctx.captures["n3-planning-report"]["format_review_findings"]
                if row["reason"] == "source_image_ocr_review"]
    assert [(item["source_refs"], item["ocr_review"]["page"], len(item["locations"])) for item in findings] == [
        (["T"], 1, 2), (["T"], 2, 1), (["T-SUPPLEMENT"], 1, 1)]
    assert all(not row["quote"] for row in findings)

    executor = build_executor(tmp_path / "assembly", {"provider": {"mode": "prepared"}})
    run_id = executor.create_run({"prepared": prepared})
    executor.execute(run_id, stop_after="N5")
    package = DocumentPackage.model_validate(executor.output(run_id, "N5")["package"])
    main, appendix, index = render_layered_review(package, _render_bid(package), format_findings=findings)
    table = next(table for table in main.tables if table.cell(0, 0).text == "格式核对事项")
    assert len(table.rows) == 3
    assert "2处嵌入图、1页图像内容待核" in table.cell(1, 0).text
    assert "虚构招标资料 第1–2页" in table.cell(1, 1).text
    assert "规范附件 第1页" in table.cell(2, 1).text
    assert [[row["finding_id"] for row in findings[:2]], [findings[2]["finding_id"]]] == index["front_format_groups"]
    appendix_text = "\n".join(p.text for p in appendix.paragraphs)
    assert "虚构招标资料 第1页 嵌入图2" in appendix_text
    assert "虚构招标资料 第2页" in appendix_text
    assert "规范附件 第1页 嵌入图1" in appendix_text
