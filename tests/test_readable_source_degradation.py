"""A readable clause may await review. Reading and checkpoint integrity still gate N3."""
import copy

import pytest

from company_bid.extraction import PlanningError, extract_requirements
from company_bid.planning import plan_bid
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
