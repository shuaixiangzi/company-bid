"""Readable selectors retain exact original source and report uncertain joins."""

import hashlib

import pytest

from company_bid.extraction import PlanningError, _citation, _index, _window_source_catalogs, _windows
from test_cross_page_table_citations import sources as front_matter_sources
from test_scoring_table_continuations import fixture as scoring_sources
from test_source_selected_citations import block, fixture, selected


@pytest.mark.parametrize("mixed", [False, True])
def test_docx_consecutive_unproved_grids_keep_separate_source_parts(tmp_path, mixed):
    manifest, parsed = fixture(tmp_path)
    document = parsed["documents"][0]
    document["format"] = "docx"
    paragraph = block(parsed, "INTRO", "按以下表格准备。", page=None)
    first = block(parsed, "FIRST", "", kind="table", page=None,
                  rows=[["原表名称", ""], ["条件", "甲"]],
                  merges=[{"row": 0, "column": 0, "col_span": 2}])
    second = block(parsed, "SECOND", "", kind="table", page=None, rows=[["响应项", "乙", "丙"]])
    for ordinal, value in enumerate([paragraph, first, second]):
        value["locator"] = f"docx/body[{ordinal}]"
    available, _, _ = _index(parsed, manifest)
    source = [paragraph, first, second] if mixed else [first, second]
    wire = selected(*source)
    with pytest.raises(PlanningError, match="TABLE_CONTINUATION_NOT_PROVEN"):
        _citation(wire, available)
    cite = _citation(wire, available, readable_source_review=True)
    assert cite["quote"] == "\n".join(available[row["block_id"]]["text"] for row in source)
    assert cite["pages"] == [None]
    assert cite["source_review_warnings"] == [{"reason": "table_continuation_unproven_source_review",
                                                "block_ids": ["FIRST", "SECOND"]}]
    assert "table_continuation_proof_sha256" not in cite
    assert [part["block_id"] for part in cite["block_parts"]] == [row["block_id"] for row in source]
    assert all(hashlib.sha256(cite["quote"][part["quote_start"]:part["quote_end"]].encode()).hexdigest() == part["text_sha256"]
               for part in cite["block_parts"])
    assert {cell["block_id"] for cell in cite["cell_refs"]} == {"FIRST", "SECOND"}
    assert {(cell["row"], cell["column"]) for cell in cite["cell_refs"] if cell["block_id"] == "FIRST"} == {
        (0, 0), (1, 0), (1, 1),
    }
    available["SECOND"]["text"] += "篡改"
    with pytest.raises(PlanningError, match="CITATION_TABLE_SOURCE_VIEW_MISMATCH"):
        _citation(wire, available, readable_source_review=True)


def test_explicit_page_chrome_is_removed_from_anchored_citation(tmp_path):
    manifest, parsed = fixture(tmp_path)
    header = block(parsed, "HEADER", "页眉", page=1)
    left = block(parsed, "LEFT", "前置条件：", page=1)
    footer = block(parsed, "FOOTER", "第 1 页 / 共 3 页", page=1)
    right = block(parsed, "RIGHT", "应按原文要求办理。", page=2)
    available, _, _ = _index(parsed, manifest)
    safe = {"HEADER": {"status": "skipped_page_header"}, "FOOTER": {"status": "skipped_page_footer"}}
    wire = selected(header, left, footer, right)
    with pytest.raises(PlanningError, match="CITATION_SPAN_CONTAINS_PAGE_FOOTER"):
        _citation(wire, available, safe)
    cite = _citation(wire, available, safe, readable_source_review=True)
    assert cite["block_id"] == "LEFT" and cite["locator"] == left["locator"]
    assert cite["block_ids"] == ["LEFT", "RIGHT"]
    assert cite["skipped_block_ids"] == ["HEADER", "FOOTER"]
    assert cite["source_review_warnings"] == [{"reason": "safe_running_chrome_removed_from_citation",
                                                "block_ids": ["HEADER", "FOOTER"]}]
    assert cite["quote"] == left["text"] + "\n" + right["text"]
    with pytest.raises(PlanningError, match="CITATION_SPAN_NOT_CONTIGUOUS"):
        _citation(selected(header, footer, right), available, safe, readable_source_review=True)


@pytest.mark.parametrize("scoring", [False, True])
def test_preflight_reports_unproved_table_sources_without_relaxing_strict_mode(tmp_path, scoring):
    if scoring:
        manifest, parsed = fixture(tmp_path)
        document, [left, footer, right], _ = scoring_sources()
        source_id = document["source_id"]
        manifest["sources"][0]["source_id"] = source_id
        manifest["project"]["source_refs"] = manifest["company"]["source_refs"] = [source_id]
        manifest["source_roles"] = {source_id: "tender"}
        parsed["documents"][0].update(document)
        for page, values in ((4, [left, footer]), (5, [right])):
            parsed["documents"][0]["units"].append({"unit_id": str(page), "source_id": source_id,
                "locator": f"pdf/page[{page}]", "page": page, "coverage": {"status": "read"}, "blocks": values})
        expected, affected = "SCORING_TABLE_CONTINUATION_UNPROVEN", "L"
    else:
        manifest, parsed, _, tail = front_matter_sources(tmp_path)
        tail["column_widths"][0] += .01
        expected, affected = "TABLE_CONTINUATION_UNPROVEN", tail["block_id"]
    available, _, documents = _index(parsed, manifest)
    windows, _ = _windows(documents, available, {})
    window = next(window for window in windows if affected in {row["block_id"] for row in window["blocks"]})
    with pytest.raises(PlanningError, match=expected):
        _window_source_catalogs(window)
    diagnostics = []
    _window_source_catalogs({**window, "readable_source_review": True}, source_review_diagnostics=diagnostics)
    assert any(row["error_code"] == expected and affected in row["block_ids"] for row in diagnostics)
