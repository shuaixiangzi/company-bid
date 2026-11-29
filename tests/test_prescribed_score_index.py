"""Prove blank score-index geometry and operator actions at the N6 boundary."""
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pdfplumber
import pytest
from docx import Document
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

from company_bid.pdf_table_geometry import discover_pdf_tables
from company_bid.prescribed_self_check import project_prescribed_score_indexes
from company_bid.reading import _pdf_table
from company_bid.rendering import render_package
from test_batch5_parity import _document_package, _paragraph, _section, _table
from test_planning import fixture
from test_prescribed_self_check import _scope


TITLE = "2.4 评分索引表"
LOCATION = "投标文件对应页码"
NOTE = "注：投标人应按照采购文件《评分办法》中的要求，列明评分分项在投标文件中的所在位置。"


def _package(root, change=None):
    path = root / "native-score-index.pdf"
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    canvas = Canvas(str(path), pagesize=(677, 846))
    canvas.setFont("STSong-Light", 10)
    canvas.drawString(74, 790, TITLE)
    # White filled areas are solid backgrounds without a stroke. Their
    # edges must never become thin printable columns or additional blank rows.
    canvas.setFillGray(1)
    canvas.rect(95, 665, 244, 32, stroke=0, fill=1)
    canvas.setFillGray(0)
    canvas.setStrokeGray(0)
    canvas.setLineWidth(.5)
    for y in (745, 705, 660, 615, 570):
        canvas.line(70, y, 640, y)
    for x in (70, 640):
        canvas.line(x, 570, x, 745)
    canvas.line(350, 745, 350, 660)
    canvas.line(350, 615, 350, 570)
    canvas.drawString(84, 716, "评分项目")
    canvas.drawString(370, 716, LOCATION)
    if change == "original_has_factor":
        canvas.drawString(118, 675, "项目实施方案")
    canvas.drawString(74, 535, NOTE if change != "wrong_note" else "其他说明：依原件核对。")
    canvas.save()

    original = {"source_id": "original-score", "title": "合成评分原件", "kind": "tender", "path": path,
                "sha256": sha256(path.read_bytes()).hexdigest(), "locator": "original"}
    with pdfplumber.open(path) as document:
        page, = document.pages
        physical = discover_pdf_tables(page).tables[0]
        native = _pdf_table(SimpleNamespace(source_id=original["source_id"], path=None), page, physical,
                            "pdf/page[1]/table[0]")
    # This frozen plan records an old padded grid. Its texts and locator are
    # scoped; N6 must obtain printed geometry again from the immutable original.
    raw_rows = [["评分项目", "", LOCATION], ["", "", ""], ["", "", ""], ["", "", ""]]
    if change == "original_has_factor":
        raw_rows[1][0] = "项目实施方案"
    prior = native.model_copy(update={"rows": raw_rows})
    source_text, refs = _scope(original, prior, TITLE, suffix="\n" + NOTE)
    if change == "wrong_hash":
        refs[1]["sha256"] = "0" * 64
    req = {"requirement_id": "R", "category": "fixed_table", "response_mode": "table",
           "text": source_text, "source_refs": [refs[0]["source_id"]]}

    rows = [[{"text": value} for value in row] for row in raw_rows]
    issues = []
    for r, c in [(1, 1), (1, 2), (2, 0), (3, 0)]:
        identity = f"M-{len(issues) + 1:03d}"
        rows[r][c]["issue_refs"] = [identity]
        issues.append(dict(issue_id=identity, section_id="SCORE", requirement_refs=["R"],
                           title=f"{TITLE}原表第{r + 1}行第{c + 1}列待填写",
                           reason="原表空白格无唯一、允许使用的明确事实值。",
                           action="补充本项目明确输入；保持原表标签、单位和行列结构。",
                           source_requirement=source_text))
    if change == "specific_issue":
        issues[0]["reason"] = "需要核对实际资格与评分附件条件。"
    form = _table("SCORE", "SCORE-GRID", TITLE, ["C1", "C2", "C3"], rows, header_from_columns=False,
                  column_widths=[264, 16, 290], source_refs=[refs[1]["source_id"]])
    blocks = [form, _paragraph(NOTE)]
    if change == "external_issue":
        blocks.append(_paragraph("本项目另有独立待办。", issue_refs=["M-001"]))
    sources = fixture(root)[0]["sources"]
    for source in sources:
        data = source["title"].encode()
        Path(source["path"]).write_bytes(data)
        source["sha256"] = sha256(data).hexdigest()
    return _document_package(root, [_section("SCORE", TITLE, blocks)], requirements=[req], issues=issues,
                             sources=[*sources, original, *refs], synthetic=False)


def test_prescribed_empty_grid_recovers_visible_strokes_and_one_pending_action(tmp_path):
    package = _package(tmp_path)
    snapshot = package.model_dump()
    files = render_package(package, tmp_path / "output", review_document_mode="layered")
    doc = Document(files["bid_docx"]["path"])
    table, = doc.tables
    assert len(table.rows) == 4 and len(table.columns) == 2
    assert [cell.text for cell in table.rows[0].cells] == ["评分项目", LOCATION]
    assert table.rows[2].cells[0]._tc is table.rows[2].cells[1]._tc
    assert [int(row.height.pt) for row in table.rows] == [40, 45, 45, 45]
    assert not table._tbl.xpath(".//w:instrText | .//w:hyperlink")
    assert all(not cell.text for row in table.rows[1:] for cell in row.cells)
    paragraphs = "\n".join(p.text for p in doc.paragraphs)
    assert NOTE in paragraphs
    assert sum(paragraphs.count(f"M-{n:03d}") for n in range(1, 5)) == 1
    assert files["issue_ids"] == ["M-001"]
    proof, = files["review_document_index"]["prescribed_score_indexes"]
    assert len(proof["original_slot_coordinates"]) == 4
    assert proof["factor_and_page_status"] == "pending_manual"
    assert package.model_dump() == snapshot


@pytest.mark.parametrize("change", ["original_has_factor", "wrong_hash", "wrong_note", "specific_issue", "external_issue"])
def test_incomplete_evidence_or_specific_business_work_preserves_original_plan(tmp_path, change):
    package = _package(tmp_path, change)
    projected, repairs = project_prescribed_score_indexes(package)
    assert projected is package and not repairs
