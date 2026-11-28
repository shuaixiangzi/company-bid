from hashlib import sha256
from types import SimpleNamespace

from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_ROW_HEIGHT_RULE
from docx.enum.text import WD_TAB_LEADER
from docx.oxml.ns import qn
import pdfplumber
from PIL import Image
import pytest
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen.canvas import Canvas

from company_bid.pdf_table_geometry import discover_pdf_tables
from company_bid.pdf_text_lines import pdf_page_text_lines
from company_bid.reading import _pdf_table
from company_bid.rendering import _render_bid
from company_bid.source_format_rendering import prescribed_response_tables
from test_batch5_parity import _document_package, _paragraph, _section, _table
from test_planning import fixture


def paste_area_fixture(root, *, occupied=False):
    root.mkdir(exist_ok=True, parents=True)
    path = root / "source-proof-form.pdf"
    canvas = Canvas(str(path), pagesize=(677, 907))
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    canvas.setFont("STSong-Light", 11)
    xs = [55, 205, 373, 511]
    ys = [713, 537, 506, 385]
    for x in xs:
        canvas.line(x, ys[-1], x, ys[0])
    for y in ys:
        canvas.line(xs[0], y, xs[-1], y)
    for row, labels in enumerate([
        ("附：配置证明（正反面）", "作业现场照片粘贴处", "安全票据附件粘贴区"),
        ("照片粘贴处", "", "须提供身份证复印件"),
        ("", "须提供真实证明材料", "其他说明"),
    ]):
        for x, label in zip(xs[:-1], labels, strict=True):
            canvas.drawString(x + 9, ys[row] - 17, label)
            if occupied and row == 0:
                canvas.drawInlineImage(Image.new("RGB", (15, 10), "black"), x + 30, ys[row] - 95, 70, 42)
    canvas.drawString(92, 352, "负责人：")
    canvas.line(136, 352, 277, 352)
    canvas.drawString(277, 352, "（签字）")
    for x, part in zip([220, 320, 370, 416], ["填写日期：", "年", "月", "日"], strict=True):
        canvas.drawString(x, 318, part)
    canvas.save()
    digest = sha256(path.read_bytes()).hexdigest()
    source = {"title": "原始表式", "kind": "tender", "path": path, "sha256": digest}
    sources = list(fixture(root)[0]["sources"])
    with pdfplumber.open(path) as pdf:
        page, = pdf.pages
        native, = discover_pdf_tables(page).tables
        locator = "pdf/page[1]/table[0]"
        measured = _pdf_table(SimpleNamespace(source_id="original-grid", path=None), page, native, locator)
        quote = "\n".join("\t".join(row) for row in measured.rows)
        cells = ",".join(f"r{r}c{c}" for r, row in enumerate(measured.rows) for c, text in enumerate(row) if text)
        sources.append({**source, "source_id": "original-grid", "locator":
                        f"{locator}; basis=table_rows_tsv_v1; chars[0:{len(quote)}]; "
                        f"quote_sha256={sha256(quote.encode()).hexdigest()}; cells={cells}"})
        signatures = []
        for index, text, _, _, _ in pdf_page_text_lines(page, [native.bbox]):
            identity = f"original-line-{index}"
            sources.append({**source, "source_id": identity, "locator":
                            f"pdf/page[1]/line[{index}]; basis=native_block_text_v1; chars[0:{len(text)}]; "
                            f"quote_sha256={sha256(text.encode()).hexdigest()}"})
            signatures.append(_paragraph(text, source_refs=[identity]))
    table = _table("Form", "ProofGrid", "证明记录", [f"列{index}" for index in range(len(xs) - 1)], measured.rows,
                   source_refs=["original-grid"],
                   column_widths=measured.column_widths, header_from_columns=False, repeat_header_rows=0)
    section = _section("Form", "证明记录", [
        _paragraph("同章节表前说明。"), table, *signatures, _paragraph("同章节表后说明。")])
    return path, sources, [section]


def test_authoritative_paste_rows_labels_and_signing_blanks_stay_editable(tmp_path):
    _, sources, sections = paste_area_fixture(tmp_path)
    package = _document_package(tmp_path, sections, sources=sources, synthetic=False)
    snapshot = package.model_dump()
    _, paste_areas, signing = prescribed_response_tables(package.sections, {source.source_id: source for source in package.sources})
    area = paste_areas["ProofGrid"]
    assert area.page_width_pt == 677 and area.left_pt == 55
    assert area.rows == ((0, 176),)
    assert [label.column for label in area.labels] == [0, 1, 2]
    assert [label.inset_left_pt for label in area.labels] == [9, 9, 9]
    assert len(signing) == 2

    document = _render_bid(package)
    table, = document.tables
    assert [column.width.pt for column in table.columns] == [150, 168, 138]
    indent = table._tbl.tblPr.find(qn("w:tblInd"))
    page = document.sections[-1]
    physical_grid_left = 55 + (page.page_width.pt - 677) / 2
    # The table indent refers to the measured 9-point first-cell text inset.
    assert int(indent.get(qn("w:w"))) == round((physical_grid_left - page.left_margin.pt + 9) * 20)
    assert table.rows[0].height.pt == 176
    assert table.rows[0].height_rule == WD_ROW_HEIGHT_RULE.AT_LEAST
    assert table.rows[0]._tr.xpath("./w:trPr/w:cantSplit")
    assert all(cell.vertical_alignment == WD_CELL_VERTICAL_ALIGNMENT.TOP for cell in table.rows[0].cells)
    assert all(row.height is None for row in table.rows[1:])
    assert table.cell(2, 0).text == ""
    assert not document.inline_shapes
    parsed_lines = [p for p in document.paragraphs if p.text.startswith(("负责人：", "填写日期："))]
    assert [p.text for p in parsed_lines] == ["负责人：\t（签字）", "填写日期：\t年\t月\t日"]
    assert parsed_lines[0].paragraph_format.tab_stops[0].leader == WD_TAB_LEADER.LINES
    assert all(stop.leader == WD_TAB_LEADER.SPACES for stop in parsed_lines[1].paragraph_format.tab_stops)
    assert table._tbl.getprevious().xpath(".//w:t[text()='同章节表前说明。']")
    assert parsed_lines[-1]._p.getnext().xpath(".//w:t[text()='同章节表后说明。']")
    assert all(p._p.find("./" + qn("w:pPr") + "/" + qn("w:pageBreakBefore")) is None for p in parsed_lines)
    assert package.model_dump() == snapshot


@pytest.mark.parametrize("change", ["file_hash", "wrong_cells", "ordinary_text", "occupied", "not_tender", "signature_hash"])
def test_unproved_blank_grid_cannot_expand_or_recover_a_signing_line(tmp_path, change):
    path, sources, sections = paste_area_fixture(tmp_path, occupied=change == "occupied")
    grid = next(source for source in sources if source["source_id"] == "original-grid")
    if change == "file_hash":
        with path.open("ab") as stream:
            stream.write(b"% source changed")
    elif change == "wrong_cells":
        grid["locator"] = grid["locator"].replace("r0c0,", "")
    elif change == "ordinary_text":
        sections[0]["blocks"][1]["table"]["rows"][0][0]["text"] = "表中项目情况"
    elif change == "not_tender":
        grid["kind"] = "company_material"
    elif change == "signature_hash":
        line = next(source for source in sources if source["source_id"] == "original-line-0")
        line["locator"] = line["locator"].split("quote_sha256=")[0] + "0" * 64
    package = _document_package(tmp_path, sections, sources=sources, synthetic=False)
    _, paste_areas, signing = prescribed_response_tables(package.sections, {source.source_id: source for source in package.sources})
    assert bool(paste_areas) == (change == "signature_hash")
    assert not signing
    document = _render_bid(package)
    assert (document.tables[0].rows[0].height is not None) == (change == "signature_hash")
    assert not any("\t" in p.text for p in document.paragraphs)
