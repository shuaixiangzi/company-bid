"""Whitespace normalization stays inside the selected paragraph or native cell."""
import pytest

from company_bid.extraction import extract_requirements
from company_bid.grounding import match_grounded_span_normalized
from test_readable_source_degradation import auto_context
from test_source_selected_citations import block, fixture, live_candidate, selected


def test_original_offsets_and_all_matches_are_preserved():
    raw = "参见安\r\n全　许可证，另一处安全许可证。"
    matches = match_grounded_span_normalized(raw, "安全许可证")
    assert [(raw[item.raw_start:item.raw_end], item.match_basis) for item in matches] == [
        ("安\r\n全　许可证", "normalized_whitespace_wrap"), ("安全许可证", "exact")]


@pytest.mark.parametrize("changed", ["至少20万元", "至少10元", "至多10万元", "至少1 0万元", "至少１０万元"])
def test_amount_units_and_negation_keep_their_meaning(changed):
    assert not match_grounded_span_normalized("至少 10　万元", changed)


@pytest.mark.parametrize("raw,fragment", [("110万元", "10万元"), ("1.50万元", "50万元"), ("1,200元", "200元"),
                                             ("合计15.6", "合计15"), ("至少　110　万元", "10万元")])
def test_numeric_fragment_cannot_borrow_part_of_a_different_amount(raw, fragment):
    assert not match_grounded_span_normalized(raw, fragment)


def test_multiple_labels_are_verified_within_original_table_cells(tmp_path):
    manifest, parsed = fixture(tmp_path)
    table = block(parsed, "TAB", "")
    table.update(kind="table", rows=[["安全\n许可证", "邻格"], ["第三格", "至少 10 万元"]],
                 merges=[], column_widths=[1.0, 1.0])

    def call(ctx, task, unit, payload, validate):
        raw = live_candidate(payload, selected(table))
        raw["requirements"][0].update(category="qualification", response_mode="attachment",
            attachment_keywords=["安全许可证", "许可证邻格", "邻格第三格", "至少20万元"])
        return validate(raw)

    output = extract_requirements(auto_context(), parsed, manifest, call, {})
    candidate = output["window_results"][0]["validated"]["requirements"][0]
    citation = candidate["citation"]
    assert candidate["attachment_keywords"] == ["安全许可证"]
    assert [value["label"] for value in citation["ungrounded_label_warnings"]] == ["许可证邻格", "邻格第三格", "至少20万元"]
    span = citation["label_grounding"][0]["matches"][0]
    assert citation["quote"][span["raw_start"]:span["raw_end"]] == "安全\n许可证"
    assert output["window_config"]["contract_window_packing"] == "whole_clauses_v1"


@pytest.mark.parametrize("duplicate", [False, True])
def test_common_parent_context_remains_a_separate_frozen_quote(tmp_path, duplicate):
    from company_bid.extraction import PlanningError

    manifest, parsed = fixture(tmp_path)
    block(parsed, "P", "下列要求均适用于夜间作业。")
    block(parsed, "OTHER", "其他义务由采购方另行说明。")
    body = block(parsed, "B", "投标人应说明作业区巡查方法。")

    def call(ctx, task, unit, payload, validate):
        raw = live_candidate(payload, selected(body))
        raw["requirements"][0]["citation"] = {"parent_context_block_ids": ["P", "P"] if duplicate else ["P"],
                                             "body_block_ids": ["B"]}
        return validate(raw)

    if duplicate:
        with pytest.raises(PlanningError, match="CITATION_SPAN_ID_INVALID"):
            extract_requirements(auto_context(), parsed, manifest, call, {})
    else:
        output = extract_requirements(auto_context(), parsed, manifest, call, {})
        requirement = output["requirements"][0]
        assert requirement["citations"][0]["parent_context"]["quote"] == "下列要求均适用于夜间作业。"
        assert requirement["text"] == body["text"]
        from company_bid.planning import plan_bid

        plan = plan_bid(auto_context(), output, parsed, manifest, None, {})
        assert any([item["text"] for item in section["fixed_content"]] == ["下列要求均适用于夜间作业。", body["text"]]
                   and not section["writing_tasks"] for section in plan["sections"])
