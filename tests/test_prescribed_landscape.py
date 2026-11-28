from hashlib import sha256
from types import SimpleNamespace

from docx.enum.section import WD_ORIENT
from docx.oxml.ns import qn
import pdfplumber
import pytest
from reportlab.pdfgen.canvas import Canvas

from company_bid.pdf_table_geometry import discover_pdf_tables
from company_bid.reading import _pdf_table
from company_bid.rendering import _render_bid
from company_bid.source_format_rendering import landscape_response_tables
from test_batch5_parity import _document_package, _paragraph, _section, _table
from test_planning import fixture


def _grid(canvas, page_size, left, widths, label, row_count=3):
    canvas.setPageSize(page_size)
    top = page_size[1] - 60
    bottom = top - row_count * 22
    for index in range(row_count + 1):
        canvas.line(left, top - index * 22, left + sum(widths), top - index * 22)
    x = left
    for column, width in enumerate(widths, 1):
        canvas.line(x, top, x, bottom)
        for row in range(row_count):
            # Leave the rightmost entry blank as a normal quote cell.
            if column < len(widths) or not row:
                text = f"{label} {column}" if not row else f"Value {row}.{column}"
                canvas.drawString(x + 5, top - row * 22 - 15, text)
        x += width
    canvas.line(x, top, x, bottom)
    canvas.showPage()


def prescribed_fixture(root):
    root.mkdir(exist_ok=True, parents=True)
    path = root / "original.pdf"
    canvas = Canvas(str(path))
    _grid(canvas, (530, 760), 45, [110, 120, 150], "Portrait")
    _grid(canvas, (735, 490), 55, [142, 214, 204], "Landscape", row_count=3)
    _grid(canvas, (970, 665), 92, [223, 217, 159, 311], "Cropped", row_count=4)
    canvas.save()
    digest = sha256(path.read_bytes()).hexdigest()
    sources = []
    tables = []
    with pdfplumber.open(path) as pdf:
        for number, page in enumerate(pdf.pages, 1):
            reference = f"quote-{number}"
            locator = f"pdf/page[{number}]/table[0]"
            native, = discover_pdf_tables(page).tables
            measured = _pdf_table(SimpleNamespace(source_id=reference, path=None), page, native, locator)
            quote = "\n".join("\t".join(row) for row in measured.rows)
            cells = [f"r{r}c{c}" for r, row in enumerate(measured.rows) for c, text in enumerate(row) if text]
            sources.append({"source_id": reference, "title": "Original grid", "kind": "tender", "path": path,
                            "sha256": digest, "locator": f"{locator}; basis=table_rows_tsv_v1; chars[0:{len(quote)}]; "
                            f"quote_sha256={sha256(quote.encode()).hexdigest()}; cells={','.join(cells)}"})
            title = ("Portrait", "Landscape", "Cropped")[number - 1]
            tables.append(_table(f"S{number}", f"T{number}", title, [f"C{c}" for c in range(len(measured.rows[0]))],
                                 measured.rows, source_refs=[reference], column_widths=measured.column_widths,
                                 merges=[m.model_dump() for m in measured.merges], header_from_columns=False))
    fixture_sources = fixture(root)[0]["sources"]
    sections = [_section("S1", "Ordinary front", [_paragraph("Before source pages"), tables[0]]),
                _section("S2", "Landscape", [tables[1]]),
                _section("S3", "Cropped", [tables[2]]),
                _section("S4", "Ordinary after", [_paragraph("After source pages")])]
    return path, [*fixture_sources, *sources], sections


def _page_dimensions(section):
    return section.orientation, section.page_width.pt, section.page_height.pt


def test_prescribed_landscape_uses_exact_columns_and_restores_surrounding_sections(tmp_path):
    path, sources, sections = prescribed_fixture(tmp_path)
    package = _document_package(tmp_path, sections, sources=sources, synthetic=False)
    document = _render_bid(package)
    landscape, translated, after = document.sections[-3:]
    assert _page_dimensions(landscape) == (WD_ORIENT.LANDSCAPE, 735, 490)
    assert (landscape.left_margin.pt, landscape.right_margin.pt) == (55, 120)
    assert _page_dimensions(translated) == (WD_ORIENT.LANDSCAPE, 970, 665)
    assert (translated.left_margin.pt, translated.right_margin.pt) == (30, 30)
    assert _page_dimensions(after) == _page_dimensions(document.sections[-4])
    assert _page_dimensions(after)[0] == WD_ORIENT.PORTRAIT
    for output, expected in zip(document.tables[1:], [[142, 214, 204], [223, 217, 159, 311]], strict=True):
        assert [column.width.pt for column in output.columns] == expected
        assert output.rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    assert [heading.text for heading in document.paragraphs if heading.style.name == "Heading 1"] == [
        "Ordinary front", "Landscape", "Cropped", "Ordinary after"]
    assert "Before source pages" in [p.text for p in document.paragraphs]
    assert "After source pages" in [p.text for p in document.paragraphs]
    assert all(section._sectPr.find(qn("w:pgNumType")).get(qn("w:start")) is None
               for section in document.sections[-3:])
    assert path.exists()


def test_landscape_table_inside_response_section_resumes_ordinary_prose(tmp_path):
    _, sources, sections = prescribed_fixture(tmp_path)
    inside = sections[1]
    inside["blocks"] = [_paragraph("Notes in portrait"), *inside["blocks"], _paragraph("Resume portrait")]
    document = _render_bid(_document_package(tmp_path, [inside], sources=sources, synthetic=False))
    assert [section.orientation for section in document.sections[-3:]] == [
        WD_ORIENT.PORTRAIT, WD_ORIENT.LANDSCAPE, WD_ORIENT.PORTRAIT]
    assert document.tables[0].columns[0].width.pt == 142
    assert [p.text for p in document.paragraphs if "portrait" in p.text] == ["Notes in portrait", "Resume portrait"]


@pytest.mark.parametrize("change", ["file_hash", "quote_hash", "wrong_page", "wrong_table", "cell_scope", "column_width",
                                     "table_content", "claim_other_source", "portrait_only"])
def test_unverified_source_never_changes_page_geometry(tmp_path, change):
    path, sources, sections = prescribed_fixture(tmp_path)
    quote = next(source for source in sources if source["source_id"] == "quote-2")
    scope = quote["locator"]
    table = sections[1]["blocks"][0]["table"]
    if change == "file_hash":
        with path.open("ab") as output:
            output.write(b"% invalid relative to manifest")
    elif change == "quote_hash":
        preceding, after = scope.split("quote_sha256=")
        quote["locator"] = preceding + "quote_sha256=" + "0" * 64 + after[64:]
    elif change == "wrong_page":
        quote["locator"] = scope.replace("page[2]", "page[3]")
    elif change == "wrong_table":
        quote["locator"] = scope.replace("table[0]", "table[1]")
    elif change == "cell_scope":
        quote["locator"] = scope.replace("r0c0,", "")
    elif change == "column_width":
        table["column_widths"][0] += 20
        table["column_widths"][1] -= 20
    elif change == "table_content":
        table["rows"][1][0]["text"] = "Unverified"
    elif change == "claim_other_source":
        quote["kind"] = "company_material"
    else:
        sections[1] = sections[0]
    package = _document_package(tmp_path, [sections[1]], sources=sources, synthetic=False)
    assert not landscape_response_tables(package.sections, {s.source_id: s for s in package.sources})
    assert all(section.orientation == WD_ORIENT.PORTRAIT for section in _render_bid(package).sections)
