import copy

import pytest

from company_bid.extraction import PlanningError, _index, _windows, extract_requirements, validate_live_window
from company_bid.planning import plan_bid, verify_extraction_inputs
from test_source_selected_citations import Context, block, fixture, live_candidate, no_call


def test_bad_candidate_preserves_consecutive_original_and_other_valid_entries(tmp_path):
    manifest, parsed = fixture(tmp_path)
    for identity, text in (("PRE", "须同时满足以下约束。"), ("BODY", "时间不少于30日。"),
                           ("TAIL", "未满足的投标作无效处理。"), ("GOOD", "所有人员需按合同期限到岗。")):
        block(parsed, identity, text)
    context = Context()
    context.execution_config = {"run_purpose": "default_automatic_chain"}
    saved = []

    def call(ctx, task, identity, payload, validate):
        raw = live_candidate(payload, {"block_ids": ["PRE", "TAIL"]})
        raw["requirements"] += [{**raw["requirements"][0], "citation": {"block_ids": ["GOOD"]}},
                                {**raw["requirements"][0], "citation": {"block_ids": ["PRE"]}}]
        saved.append(copy.deepcopy(raw))
        return validate(raw)

    result = extract_requirements(context, parsed, manifest, call, {})
    assert result["status"] == "ok_with_issues"
    window, = result["window_results"]
    assert window["raw_model_candidate"] == saved[0]
    assert [r["citation"]["block_ids"] for r in window["validated"]["requirements"]] == [["GOOD"], ["PRE"]]
    rejected, = window["validated"]["candidate_source_review"]["rejected_candidates"]
    assert rejected == {"error_code": "CITATION_SPAN_NOT_CONTIGUOUS", "candidate_type": "requirement", "candidate_index": 0,
                        "original_selector": {"block_ids": ["PRE", "TAIL"]},
                        "target_block_ids": ["PRE", "BODY", "TAIL"]}
    assert [r["block_id"] for r in result["unresolved_source_review"]] == ["PRE", "BODY", "TAIL"]
    assert context.captures["n2-candidate-source-review"]["rejected_candidates"] == [rejected]
    verified = verify_extraction_inputs(result, parsed, manifest, degrade=True)
    assert verified.blocks["BODY"]["text"] == "时间不少于30日。"
    plan_bid(context, result, parsed, manifest, no_call, {})
    assert any("时间不少于30日" in finding["quote"]
               for finding in context.captures["n3-planning-report"]["format_review_findings"])
    forged = copy.deepcopy(result)
    forged["window_results"][0]["validated"]["candidate_source_review"]["rejected_candidates"].clear()
    with pytest.raises(PlanningError, match="EXTRACTION_VALIDATION_MISMATCH"):
        verify_extraction_inputs(forged, parsed, manifest, degrade=True)
    blocks, _, docs = _index(parsed, manifest)
    strict, = _windows(docs, blocks, {})[0]
    with pytest.raises(PlanningError, match="CITATION_SPAN_NOT_CONTIGUOUS"):
        validate_live_window({**saved[0], "window_id": strict["window_id"]}, strict)


def test_readable_format_normalizes_titles_order_duplicates_and_original_indexes(tmp_path):
    manifest, parsed = fixture(tmp_path)
    block(parsed, "TITLE", "Ａ （响应表）")
    block(parsed, "FORM", "由投标人填写。")
    block(parsed, "TASK", "要求提交本项目履约方案。")
    blocks, _, docs = _index(parsed, manifest)
    window, = _windows(docs, blocks, {"readable_source_review": True})[0]
    raw = live_candidate({"window": window}, {"block_ids": ["TASK", "MISSING"]})
    raw["requirements"] += [{**raw["requirements"][0], "citation": {"block_ids": ["TASK"]}}]
    row = {"title": "A(响应表)", "level": 2, "citation": {"block_ids": ["TITLE"]},
           "content_block_ids": ["FORM", "TITLE"], "requirement_indices": [0, 1], "status": "prescribed"}
    raw["format_chapters"] = [row, copy.deepcopy(row), {**row, "title": "来源中没有的标题"}]
    result = validate_live_window(raw, window)
    accepted, = result["format_chapters"]
    assert accepted["content_block_ids"] == ["TITLE", "FORM"]
    assert accepted["citation"]["quote"] == "Ａ （响应表）"
    assert accepted["requirement_indices"] == [0]
    assert result["format_status"] == "conflict"
    review = result["candidate_source_review"]
    assert [r["error_code"] for r in review["rejected_candidates"]] == [
        "FORMAT_HEADING_NOT_GROUNDED", "CITATION_SPAN_ID_INVALID"]
    assert {r["reason"] for r in review["normalization_warnings"]} >= {
        "format_heading_normalized", "format_content_source_order_normalized", "duplicate_format_chapter_removed",
        "window_format_status_normalized", "format_requirement_reference_rejected",
    }


@pytest.mark.parametrize("change,code", [
    ({"window_id": "FALSE"}, "LIVE_WINDOW_ID_MISMATCH"),
    ({"format_chapters": {}}, "EXTRACTION_SCHEMA_INVALID"),
    ({"unexpected": True}, "EXTRACTION_SCHEMA_INVALID"),
    ({"unresolved_block_ids": ["FALSE"]}, "LIVE_UNRESOLVED_BLOCK_IDS_INVALID"),
])
def test_readable_envelope_and_denominator_fail_closed(tmp_path, change, code):
    manifest, parsed = fixture(tmp_path)
    block(parsed, "SOURCE", "原文完整。")
    blocks, _, docs = _index(parsed, manifest)
    window, = _windows(docs, blocks, {"readable_source_review": True})[0]
    raw = live_candidate({"window": window}, {"block_ids": ["SOURCE"]})
    with pytest.raises(PlanningError, match=code):
        validate_live_window({**raw, **change}, window)
