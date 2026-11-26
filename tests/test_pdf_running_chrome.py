"""Frozen PDF running chrome and its use by citations and table proofs."""
from __future__ import annotations

from copy import deepcopy

import pytest

from company_bid.chain_purpose import DEFAULT_AUTOMATIC_CHAIN
from company_bid.extraction import PlanningError, _citation, _index, _pdf_footer_skips, _source_safe_skips
from company_bid.pdf_running_chrome import FOOTER_STATUS, HEADER_STATUS
from company_bid.reading import read_documents
from company_bid.table_continuations import build_table_continuations, build_table_row_catalog
from test_reading import Context, pdf, source, text
from test_table_continuations import fixture as table_fixture


def paragraph(identity, page, ordinal, text, box):
    return {"source_id": "source", "block_id": identity, "kind": "paragraph", "origin": "native",
            "unit_id": f"unit{page}",
            "locator": f"pdf/page[{page}]/line[{ordinal}]", "page": page, "ordinal": ordinal,
            "text": text, "bbox": box}


def document(footer, *, geometries=None):
    geometries = geometries or [[0, 0, 400, 300] for _ in range(4)]
    item = {"source_id": "source", "sha256": "a" * 64, "format": "pdf", "page_geometry": geometries}
    blocks = {}
    for page, (x, y, right, bottom) in enumerate(geometries, 1):
        width, height = right - x, bottom - y

        def position(left, top, end, low):
            return [x + width * left, y + height * top, x + width * end, y + height * low]

        for prefix, value, box in (
                ("header", "  Generic repeated header ", position(.25, .035, .60, .06)),
                ("body", f"Required content {page}", position(.16, .22, .60, .25)),
                ("tail", f"Additional condition {page}", position(.16, .78, .62, .812)),
                ("footer", footer.format(n=page, total=len(geometries)), position(.40, .94, .57, .972))):
            identity = f"{prefix}{page}"
            blocks[identity] = paragraph(identity, page, len(blocks), value, box)
    return item, blocks


@pytest.mark.parametrize("template", (
    "{n}", "- {n} -", "— {n} —", "第 {n} 页 / 共 {total} 页", "第{n}页 共{total}页",
    "第{n}页（共{total}页）", "第 {n} 页/总 {total} 页", "第 {n} 页",
    "{n}/{total}", "{n} / {total}", "Page {n} of {total}", "Page {n} / {total}", "P. {n}",
))
def test_common_pagination_families_and_headers_across_page_sizes(template):
    dimensions = [[0, 0, 400, 300], [2, 3, 844, 598], [1, 2, 320, 240], [0, 0, 595, 842]]
    item, blocks = document(template, geometries=dimensions)
    frozen = deepcopy((item, blocks))
    proofs = _source_safe_skips(blocks, [item], readable_source_review=True)
    assert (item, blocks) == frozen
    assert set(proofs) == {f"{side}{page}" for side in ("header", "footer") for page in range(1, 5)}
    for page in range(1, 5):
        assert proofs[f"header{page}"]["status"] == HEADER_STATUS
        proof = proofs[f"footer{page}"]
        assert (proof["status"], proof["printed_page"], proof["evidence_pages"]) == (FOOTER_STATUS, page, [1, 2, 3, 4])
        assert proof["page_bbox"] == dimensions[page - 1]


@pytest.mark.parametrize("case", (
    "different_total", "impossible_total", "wrong_offset", "x_outlier", "y_outlier", "has_text_below",
    "middle_body", "ocr", "is_table", "wrong_text", "two_pages",
))
def test_bottom_text_with_incomplete_proof_is_preserved(case):
    item, blocks = document("Page {n} of {total}")
    suspect = blocks["footer2"]
    if case == "different_total":
        suspect["text"] = "Page 2 of 3"
    elif case == "impossible_total":
        for page in range(1, 5):
            blocks[f"footer{page}"]["text"] = f"Page {page} of 5"
    elif case == "wrong_offset":
        suspect["text"] = "Page 3 of 4"
    elif case == "x_outlier":
        suspect["bbox"] = [20, 282, 100, 292]
    elif case == "y_outlier":
        suspect["bbox"] = [160, 276, 228, 286]
    elif case == "has_text_below":
        blocks["tail2"]["bbox"] = [150, 294, 380, 299]
    elif case == "middle_body":
        suspect["bbox"] = [160, 195, 228, 208]
        del blocks["tail2"]
    elif case == "ocr":
        suspect["origin"] = "ocr"
    elif case == "is_table":
        suspect["kind"] = "table"
    elif case == "wrong_text":
        suspect["text"] = "Page 2 of 4 applies to this clause"
    elif case == "two_pages":
        del blocks["footer3"], blocks["footer4"]
    assert "footer2" not in _source_safe_skips(blocks, [item], readable_source_review=True)


def test_local_body_gap_cannot_be_skipped_with_a_proven_header_and_footer():
    item, blocks = document("第{n}页 共{total}页")
    proof = _source_safe_skips(blocks, [item], readable_source_review=True)
    selected = {"source_id": "source", "block_id": "tail1", "locator": blocks["tail1"]["locator"],
                "block_ids": ["tail1", "body2"]}
    citation = _citation(selected, blocks, proof)
    assert citation["skipped_block_ids"] == ["footer1", "header2"]
    assert citation["quote"] == blocks["tail1"]["text"] + "\n" + blocks["body2"]["text"]
    with pytest.raises(PlanningError, match="CITATION_SPAN_NOT_CONTIGUOUS"):
        _citation({**selected, "block_ids": ["tail1", "tail2"]}, blocks, proof)
    assert _source_safe_skips(blocks, [item]) == _pdf_footer_skips(blocks) == {}
    item.pop("page_geometry")
    assert _source_safe_skips(blocks, [item], readable_source_review=True) == {}


def test_repeated_body_line_and_variant_header_are_preserved():
    item, blocks = document("Page {n} of {total}")
    for page in range(1, 5):
        blocks[f"body{page}"]["text"] = "Repeated binding instruction"
    blocks["header1"]["text"] = "A different header"
    blocks["header2"]["bbox"] = [100, 51, 240, 60]  # outside top margin
    blocks["body3"]["bbox"] = [100, 21, 240, 30]  # no separation from the possible header
    proofs = _source_safe_skips(blocks, [item], readable_source_review=True)
    assert not any(key.startswith(("body", "header")) for key in proofs)


def test_bound_cross_page_table_keeps_both_grids_and_rebuilds_with_header_footer_proofs():
    item, table_blocks, _ = table_fixture()
    left, _, right = table_blocks
    original, blocks = document("第{n}页（共{total}页）", geometries=[[0, 0, 400, 300] for _ in range(5)])
    item["page_geometry"] = original["page_geometry"]
    footer, header = blocks["footer4"], blocks["header5"]
    left.update(ordinal=30, bbox=[30, 82, 370, 260])
    right.update(ordinal=33, bbox=[30, 44, 370, 240])
    footer.update(ordinal=31)
    header.update(ordinal=32)
    blocks["left"], blocks["right"] = left, right
    proofs = _source_safe_skips(blocks, [item], readable_source_review=True)
    members = [left, footer, header, right]
    continuation, = build_table_continuations(item, members, proofs)
    assert continuation["quote"] == left["text"] + "\n" + right["text"]
    first, second = continuation["skipped_blocks"]
    assert first["footer_proof"]["printed_total"] == 5
    assert second["header_proof"]["status"] == HEADER_STATUS
    context = [{key: value for key, value in block.items() if key != "bbox"} for block in members]
    assert build_table_continuations(item, context, proofs) == [continuation]
    assert any(row["block_ids"] == ["left", "right"]
               for row in build_table_row_catalog(item, context, [continuation]))
    footer["text"] = "Page 4 of 5"
    assert build_table_continuations(item, members, proofs) == []


def test_native_reader_freezes_small_page_geometry_for_default_chain_only(tmp_path):
    path = pdf(tmp_path / "frozen-source.pdf",
               [text("Common header", y=204) + text(f"Body {page}", y=150) + text(f"Page {page} of 3", y=8)
                for page in range(1, 4)])
    specification = source(path)
    manifest = {"sources": [specification]}
    historical = read_documents(Context(), [specification], {})
    context = Context()
    context.execution_config = {"run_purpose": DEFAULT_AUTOMATIC_CHAIN}
    current = read_documents(context, [specification], {})
    blocks, _, documents = _index(current, manifest)
    assert documents[0]["page_geometry"] == [[0., 0., 300., 220.]] * 3
    assert {row["status"] for row in _source_safe_skips(blocks, documents, readable_source_review=True).values()} == {
        HEADER_STATUS, FOOTER_STATUS}
    dimensions = documents[0].pop("page_geometry")
    assert dimensions and current == historical
