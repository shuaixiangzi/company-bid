"""Exercise source-backed self-check fills through the editable bid renderer."""
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pdfplumber
import pytest
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

from company_bid.pdf_table_geometry import discover_pdf_tables
from company_bid.reading import _pdf_table
from company_bid.rendering import _render_bid, _review_after_page_refs, render_package
from test_batch5_parity import _document_package, _paragraph, _section, _table
from test_planning import fixture


REVIEW_TITLE = "12 符合性审查表"
FORM_TITLE = "2.5 符合性审查自查表"
FORM_HEADER = ("序号", "采购文件要求审查内容详见第三章：《符合性审查表》", "自查结论", "证明资料")
NOTE = "注：投标人须按照采购文件《符合性审查表》中的内容逐条在上表中填写。"
CHECKS = "□通过 □不通过"
PROOF = "见投标文件第（）页"
RESULTS = ("检查项目周期是否符合采购文件的要求。", "检查附件是否按规定签章。")


def _grid(canvas, title, rows, x_values, *, note=""):
    canvas.setFont("STSong-Light", 10)
    canvas.drawString(74, 770, title)
    ys = [733 - 42 * n for n in range(len(rows) + 1)]
    for y in ys:
        canvas.line(x_values[0], y, x_values[-1], y)
    for x in x_values:
        canvas.line(x, ys[-1], x, ys[0])
    for row_no, row in enumerate(rows):
        for x, value in zip(x_values, row):
            if value:
                canvas.drawString(x + 4, ys[row_no] - 15, value)
    if note:
        canvas.drawString(74, ys[-1] - 30, note)
    canvas.showPage()


def _scope(original, grid, caption, *, suffix=""):
    grid_text = "\n".join("\t".join(row) for row in grid.rows)
    cells = [f"r{r}c{c}" for r, row in enumerate(grid.rows) for c, value in enumerate(row) if value]
    text = caption + "\n" + grid_text + suffix
    page = grid.locator.split("/table")[0]
    combined = (f"{page}/line[0]; basis=consecutive_mixed_blocks_lf_v1; chars[0:{len(text)}]; "
                f"quote_sha256={sha256(text.encode()).hexdigest()}; "
                f"cells={','.join(grid.block_id + ':' + coordinate for coordinate in cells)}; "
                f"through={grid.locator}; blocks={grid.block_id}")
    whole = (f"{grid.locator}; basis=table_rows_tsv_v1; chars[0:{len(grid_text)}]; "
             f"quote_sha256={sha256(grid_text.encode()).hexdigest()}; cells={','.join(cells)}")
    return text, [{**original, "source_id": grid.locator + key, "locator": locator}
                  for key, locator in ((":combined", combined), (":whole", whole))]


def _package(tmp_path, change=None):
    path = tmp_path / "native-self-check.pdf"
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    canvas = Canvas(str(path), pagesize=(677, 846))
    source_rows = [("序号", "评审内容"), ("1", RESULTS[0]),
                   ("1" if change == "duplicate_row" else "2", RESULTS[1])]
    if change == "insufficient_capacity":
        source_rows.extend([("3", "第三项要求"), ("4", "第四项要求")])
    _grid(canvas, REVIEW_TITLE, source_rows, [70, 105, 640])
    heading_note = NOTE.replace("符合性", "资格性") if change in {"mismatched_instruction", "changed_note"} else NOTE
    form_rows = [FORM_HEADER, ("1", "", CHECKS, PROOF), ("2", "", CHECKS, PROOF),
                 ("3", "", CHECKS, PROOF), ("…", "", "", "")]
    _grid(canvas, FORM_TITLE, form_rows, [70, 110, 425, 535, 640], note=heading_note)
    if change == "duplicate_heading":
        _grid(canvas, REVIEW_TITLE, source_rows, [70, 105, 640])
    canvas.save()
    original = {"source_id": "native-check", "title": "合成采购原件", "kind": "tender", "path": path,
                "sha256": sha256(path.read_bytes()).hexdigest(), "locator": "original"}
    sources = [*fixture(tmp_path)[0]["sources"], original]
    for source in sources[:-1]:
        data = source["title"].encode()
        Path(source["path"]).write_bytes(data)
        source["sha256"] = sha256(data).hexdigest()
    scope_source = SimpleNamespace(source_id=original["source_id"], path=None)
    with pdfplumber.open(path) as pdf:
        grids = [_pdf_table(scope_source, page, discover_pdf_tables(page).tables[0], f"pdf/page[{index}]/table[0]")
                 for index, page in enumerate(pdf.pages[:2], 1)]
    source_grid, form_grid = grids
    criterion_text, criterion_sources = _scope(original, source_grid, REVIEW_TITLE)
    note_for_citation = NOTE if change == "changed_note" else heading_note
    form_text, form_sources = _scope(original, form_grid, FORM_TITLE, suffix="\n" + note_for_citation)
    if change == "broken_digest":
        criterion_sources[0]["locator"] = criterion_sources[0]["locator"].replace(
            sha256(criterion_text.encode()).hexdigest(), "0" * 64)
    requirements = [
        {"requirement_id": "R", "text": form_text, "category": "fixed_table", "response_mode": "table",
         "source_refs": [form_sources[0]["source_id"]]},
        {"requirement_id": "EVAL", "text": criterion_text, "category": "qualification", "response_mode": "procedure",
         "source_refs": [criterion_sources[0]["source_id"]]},
    ]
    rows = [[{"text": value} for value in row] for row in form_grid.rows]
    issues = []
    for row, col in [(1, 1), (1, 3), (2, 1), (3, 1), (3, 3), (4, 1), (4, 2), (4, 3)]:
        identity = f"M-{len(issues) + 1:03d}"
        rows[row][col]["issue_refs"] = [identity]
        issues.append(dict(issue_id=identity, section_id="INDEX", requirement_refs=["R"],
                           title=f"{FORM_TITLE}原表第{row + 1}行第{col + 1}列待填写",
                           reason="原表空白格无唯一、允许使用的明确事实值。",
                           action="补充本项目明确输入；保持原表标签、单位和行列结构。",
                           source_requirement=form_text))
    if change == "business_issue":
        issues[0]["reason"] = "待经办确认工期与实际盖章情况。"
    table = _table("INDEX", "SELF-CHECK", FORM_TITLE, ["C1", "C2", "C3", "C4"], rows,
                   header_from_columns=False, source_refs=[form_sources[1]["source_id"]],
                   column_widths=form_grid.column_widths)
    sections = [_section("INDEX", FORM_TITLE, [table, _paragraph(heading_note), _paragraph("经办人签章：____")]),
                {**_section("REVIEW", REVIEW_TITLE, []), "document_role": "review", "render_body": False,
                 "requirement_refs": ["EVAL"]}]
    return _document_package(tmp_path, sections, requirements=requirements, issues=issues,
                             sources=[*sources, *form_sources, *criterion_sources], synthetic=False)


def test_explicit_numbered_self_check_fills_only_original_criteria(tmp_path, monkeypatch):
    from company_bid import prescribed_self_check

    package = _package(tmp_path)
    frozen = package.model_dump()
    with monkeypatch.context() as baseline:
        baseline.setattr(prescribed_self_check, "prescribed_self_checks", lambda *args: ())
        original, = _render_bid(package).tables
    bid = _render_bid(package)
    table, = bid.tables
    assert len(table.rows) == 5
    assert table._tbl.tblGrid.xml == original._tbl.tblGrid.xml
    assert [item.xml for item in table._tbl.xpath(".//w:tcPr")] == [
        item.xml for item in original._tbl.xpath(".//w:tcPr")]
    assert [row._tr.trPr.xml for row in table.rows[1:]] == [row._tr.trPr.xml for row in original.rows[1:]]
    assert table.rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    assert all(p.paragraph_format.keep_with_next for cell in table.rows[0].cells for p in cell.paragraphs)
    assert [table.cell(i, 1).text for i in (1, 2)] == list(RESULTS)
    assert table.cell(1, 2).text == CHECKS
    assert table.cell(1, 3).text.endswith("【待补 M-002】")
    assert table.cell(3, 1).text == "" and table.cell(3, 3).text == PROOF
    assert table.cell(4, 0).text == "…"
    assert all(table.cell(4, i).text == "" for i in (1, 2, 3))
    assert not table._tbl.xpath(".//w:instrText | .//w:gridSpan | .//w:vMerge")
    assert "经办人签章：____" in [p.text for p in bid.paragraphs]
    assert bid.part._prescribed_self_check_proofs[0]["criteria"]["source_rows"] == [0, 1, 2]
    assert bid.part._prescribed_self_check_proofs[0]["reserved_rows"] == [3]
    projected = _review_after_page_refs(package, set(), self_check_slots=bid.part._resolved_self_check_slots)
    assert [issue.issue_id for issue in projected.issues] == ["M-002"]
    assert package.model_dump() == frozen


@pytest.mark.parametrize("change", ["duplicate_heading", "duplicate_row", "mismatched_instruction",
                                    "changed_note", "insufficient_capacity", "broken_digest"])
def test_self_check_requires_unique_exact_original_and_capacity(tmp_path, change):
    bid = _render_bid(_package(tmp_path, change))
    table, = bid.tables
    assert table.cell(1, 1).text == "【待补 M-001】"
    assert table.cell(3, 1).text == "【待补 M-004】"
    assert not bid.part._prescribed_self_check_proofs


def test_specific_business_issue_remains_open_in_filled_cell(tmp_path):
    bid = _render_bid(_package(tmp_path, "business_issue"))
    assert bid.tables[0].cell(1, 1).text == RESULTS[0] + " 【待补 M-001】"
    assert ("SELF-CHECK", 1, 1) not in bid.part._resolved_self_check_slots


def test_document_packages_record_provenance_and_retain_only_open_checklist_slots(tmp_path):
    out = render_package(_package(tmp_path), tmp_path / "documents", review_document_mode="task_list")
    proof, = out["review_document_index"]["prescribed_self_check"]
    assert proof["criteria"]["locator"] == "pdf/page[1]/table[0]"
    assert proof["template"]["locator"] == "pdf/page[2]/table[0]"
    assert proof["page_reference_status"] == "not_bound" and proof["conclusion_status"] == "not_checked"
    assert out["issue_ids"] == ["M-002"]
