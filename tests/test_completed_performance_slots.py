from hashlib import sha256
from pathlib import Path

from docx import Document
import pytest

from company_bid.models import TableSpec
from company_bid.rendering import _render_bid, render_package
from company_bid.review_document import _body_issue_ids
from company_bid.source_format_contracts import NativeTableLayout, format_digest
from test_batch5_parity import _document_package, _paragraph, _section, _table
from test_batch6_parity import _issue
from test_layered_review_document import visible
from test_performance_summary_table_scope import _fact, _proofs, _requirement
from test_planning import fixture


TITLE = "类似项目业绩汇总表"


def _slot(number, row, column):
    return _issue("S", number, title=f"{TITLE}原表第{row}行第{column}列待填写",
                  reason="原表空白格无唯一、允许使用的明确事实值。",
                  action="补充本项目明确输入；保持原表标签、单位和行列结构。")


def _pending(*numbers):
    return {"text": "", "issue_refs": [f"M-{number:03d}" for number in numbers]}


def _native_layout(table, source):
    heading_locator, table_locator = "pdf/page[1]/line[1]", "pdf/page[1]/table[1]"
    grid = TableSpec.model_validate(table["table"]).rows
    raw_rows = [[cell.text for cell in row] for row in grid]
    row_count, columns = len(grid), len(grid[0])
    element = NativeTableLayout(fixed_index=0, source_block_id="TABLE", source_locator=table_locator,
        table_id="PERF", bbox=[40., 110., 440., 110. + 28 * row_count], column_widths_pt=[400. / columns] * columns,
        row_heights_pt=[28.] * row_count, cells=[dict(row=r, column=c, font_family="SimSun", font_size_pt=10.,
        bold=r == 0, alignment="center", vertical_alignment="center") for r in range(row_count) for c in range(columns)],
        source_rows=raw_rows, source_merges=[], source_grid_sha256=format_digest(raw_rows),
        output_grid_sha256=format_digest([[cell.model_dump(mode="json") for cell in row] for row in grid]))
    layout = dict(schema_version="source-response-format-v1", source_id="tender", source_sha256=source["sha256"],
        physical_page=1, page_width_pt=600., page_height_pt=800., heading_text=TITLE, heading_source_ref="Q-HEADING",
        heading_source_block_id="HEADING", heading_source_locator=heading_locator, heading_bbox=[40., 70., 440., 90.],
        heading_font_family="SimSun", heading_font_size_pt=14., heading_bold=True, heading_alignment="center",
        elements=[element.model_dump(mode="json")], bindings=[], native_read_sha256="a" * 64, frozen_blocks_sha256="b" * 64)
    layout["proof_sha256"] = format_digest(layout)
    quotes = []
    for identity, locator, block, text in [
        ("Q-HEADING", heading_locator, "HEADING", TITLE),
        ("Q-TABLE", table_locator, "TABLE", "\n".join("\t".join(row) for row in raw_rows)),
    ]:
        quotes.append({**source, "source_id": identity, "locator":
                       f"{locator}; blocks={block}; quote_sha256={sha256(text.encode()).hexdigest()}"})
    table["table"]["source_refs"] = ["Q-TABLE"]
    return layout, quotes


@pytest.mark.parametrize("native", [False, True])
def test_completed_issue_slots_agree_across_three_documents(tmp_path, native):
    proof, blocks = _proofs(tmp_path, ("a", "S", ["R"], ["合同首页", "验收证明"]))
    manifest, _ = fixture(tmp_path)
    for source in manifest["sources"]:
        content = source["title"].encode()
        Path(source["path"]).write_bytes(content)
        source["sha256"] = sha256(content).hexdigest()
    sources = [*manifest["sources"], *proof["sources"]]
    headers = ["序号", "项目名称", "附件索引", "合同金额", "备注"]
    table = _table("S", "PERF", TITLE, [f"C{i}" for i in range(5)],
        [headers, [_pending(1, 3), _pending(4), _pending(2, 5), _pending(3, 6), ""],
         [_pending(7), "", "", "", ""]], header_from_columns=False)
    issues = [_slot(1, 2, 1), _slot(2, 2, 3), _slot(3, 2, 1), _slot(4, 2, 2),
              _issue("S", 5, title="核对合同证明的适用性", severity="warning"), _slot(6, 2, 4), _slot(7, 3, 1)]
    mirrors = [{"kind": "issue", "issue_id": issue["issue_id"], "requirement_refs": ["R"]} for issue in issues]
    section = _section("S", TITLE, [table, *blocks["S"], *mirrors])
    if native:
        section["native_format"], quotes = _native_layout(table, sources[0])
        sources += quotes
    package = _document_package(tmp_path, [section], sources=sources, attachments=proof["attachments"], synthetic=False,
        issues=issues, facts=[_fact("price", "合同金额", "7万元", "source-a-1")])
    frozen = package.model_dump()
    result = render_package(package, tmp_path / "result", review_document_mode="layered")
    bid = Document(result["bid_docx"]["path"])
    checklist = Document(result["issues_docx"]["path"])
    appendix = Document(result["review_appendix_docx"]["path"])
    summary = bid.tables[0]
    assert len(summary.rows) == 3 and summary.cell(1, 0).text == "1"
    assert "待经办核对" in summary.cell(1, 1).text and "M-004" in summary.cell(1, 1).text
    assert summary.cell(1, 2).text.startswith("详见后附第 1 组业绩证明（共 2 页）")
    assert "M-005" in summary.cell(1, 2).text
    assert summary.cell(1, 3).text.startswith("7万元") and "M-003" in summary.cell(1, 3).text
    assert "M-006" in summary.cell(1, 3).text and "M-007" in summary.cell(2, 0).text
    assert "M-003" not in summary.cell(1, 0).text
    assert len(bid.inline_shapes) == 2
    if native:
        assert [col.width.pt for col in summary.columns] == [80.] * 5
        assert len(summary.cell(1, 3)._tc.xpath(".//w:r[w:rPr/w:color[@w:val='A80000']]")) == 2

    expected = {"M-003", "M-004", "M-005", "M-006", "M-007"}
    assert set(result["issue_ids"]) == expected
    assert {row["issue_id"] for row in result["review_document_index"]["issues"]} == expected
    for identity in ("M-001", "M-002"):
        assert all(identity not in visible(document) for document in (bid, checklist, appendix))
    for issue in result["review_document_index"]["issues"]:
        assert issue["issue_id"] in visible(bid) and issue["issue_id"] in visible(checklist)
        assert issue["appendix_id"] in visible(appendix)
    assert package.model_dump() == frozen


@pytest.mark.parametrize(("index_label", "condition", "complete", "index_complete"), [
    ("证明材料索引", "ordered", True, True),
    ("对应页码", "ordered", True, False),
    ("附件索引", "reversed", True, False),
    ("附件索引", "split", False, False),
])
def test_index_requires_explicit_label_and_complete_ordered_group(tmp_path, index_label, condition, complete, index_complete):
    proof, blocks = _proofs(tmp_path, ("a", "S", ["R"], ["合同首页", "验收证明"]))
    manifest, _ = fixture(tmp_path)
    sources = [*manifest["sources"], *proof["sources"]]
    table = _table("S", "PERF", TITLE, ["序号", "项目名称", index_label], [[_pending(1), "", _pending(2)]])
    attachment_blocks = blocks["S"]
    if condition == "reversed":
        attachment_blocks.reverse()
    others = []
    if condition == "split":
        proof["attachments"][1]["section_id"] = "OTHER"
        others.append(_section("OTHER", "其他证明", [attachment_blocks.pop()]))
    # A separate body reference must keep the issue alive after the sequence cell is filled.
    paragraph = _paragraph("本节另有待办。", issue_refs=["M-001"])
    package = _document_package(tmp_path, [_section("S", TITLE, [table, paragraph, *attachment_blocks]), *others],
        requirements=[_requirement("R", "逐组填写业绩表并附证明。")], sources=sources,
        attachments=proof["attachments"], synthetic=False, issues=[_slot(1, 2, 1), _slot(2, 2, 3)])
    bid = _render_bid(package)
    summary = bid.tables[0]
    assert summary.cell(1, 0).text == ("1" if complete else "【待补 M-001】")
    assert "M-001" in "\n".join(p.text for p in bid.paragraphs)
    assert ("M-002" not in summary.cell(1, 2).text) == index_complete
    if complete:
        assert "详见后附第 1 组业绩证明（共 2 页）" in summary.cell(1, 2).text
    assert _body_issue_ids(bid, package.model_copy(update={"issues": [
        issue for issue in package.issues if not index_complete or issue.issue_id == "M-001"]})) == (
        {"M-001"} if index_complete else {"M-001", "M-002"})
