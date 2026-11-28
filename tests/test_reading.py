"""Native reading and coverage with synthetic documents; no real OCR/provider."""
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from PIL import Image
import pytest
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, DecodedStreamObject, RectangleObject

from company_bid.reading import ReadingConfig, ReadingFailure, SourceDocument, _read_pdf_page, read_documents
from company_bid.runtime import Executor, NodeSpec


class Context:
    def __init__(self):
        self.outputs = {}
        self.calls = Counter()
        self.captures = []

    def run_unit(self, unit_id, inputs, fn):
        key = json.dumps(inputs, sort_keys=True)
        if unit_id in self.outputs:
            assert self.outputs[unit_id][0] == key
            return deepcopy(self.outputs[unit_id][1])
        self.calls[unit_id] += 1
        value = fn()
        self.outputs[unit_id] = (key, deepcopy(value))
        return value

    def capture(self, name, payload, **kwargs):
        self.captures.append((name, payload, kwargs))
        return {"status": "captured"}


def source(path, role="tender", source_id="SRC-1"):
    return {"source_id": source_id, "path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "role": role, "title": "Synthetic input"}


def pdf(path, contents, password=None, *, separator_font=False, page_origin=(0, 0)):
    writer = PdfWriter()
    for content in contents:
        page = writer.add_blank_page(width=300, height=220)
        origin_x, origin_y = page_origin
        if page_origin != (0, 0):
            page.mediabox = RectangleObject((origin_x, origin_y, origin_x + 300, origin_y + 220))
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
        if separator_font:
            # Different font bounds at the same text matrix baseline reproduce
            # the ownership conflict without changing the drawing coordinates.
            descriptor = DictionaryObject({NameObject("/Type"): NameObject("/FontDescriptor"),
                NameObject("/FontName"): NameObject("/SyntheticSeparator"), NameObject("/Descent"): NumberObject(-1000),
                NameObject("/FontBBox"): ArrayObject([NumberObject(x) for x in [0, -1000, 500, 0]])})
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/SyntheticSeparator"), NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
                NameObject("/FirstChar"): NumberObject(47), NameObject("/LastChar"): NumberObject(47),
                NameObject("/Widths"): ArrayObject([NumberObject(500)]), NameObject("/FontDescriptor"): writer._add_object(descriptor)})
            page["/Resources"]["/Font"][NameObject("/F2")] = writer._add_object(font)
        if content == "IMAGE":
            image = DecodedStreamObject()
            image.set_data(bytes([100, 140, 180]) * 64 * 64)
            image.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Image"),
                          NameObject("/Width"): NumberObject(64), NameObject("/Height"): NumberObject(64),
                          NameObject("/ColorSpace"): NameObject("/DeviceRGB"), NameObject("/BitsPerComponent"): NumberObject(8)})
            page["/Resources"][NameObject("/XObject")] = DictionaryObject({NameObject("/Im1"): writer._add_object(image)})
            command = "q 150 0 0 150 20 20 cm /Im1 Do Q"
        else:
            command = f"q 1 0 0 1 {origin_x} {origin_y} cm\n{content}\nQ" if page_origin != (0, 0) else content
        stream = DecodedStreamObject(); stream.set_data(command.encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    if password:
        writer.encrypt(password)
    writer.write(path)
    return path


def text(value, x=30, y=170):
    return f"BT /F1 11 Tf {x} {y} Td ({value}) Tj ET\n"


def echo_ocr(request):
    return {k: request[k] for k in ("source_id", "unit_id", "locator", "page")} | {"text": "Scanned requirement."}


def test_pdf_table_grid_and_native_text_are_not_counted_twice(tmp_path):
    commands = "30 70 m 270 70 l S\n30 110 m 270 110 l S\n30 150 m 270 150 l S\n30 70 m 30 150 l S\n150 70 m 150 150 l S\n270 70 m 270 150 l S\n"
    commands += text("Label", 40, 125) + text("Value", 160, 125) + text("Row", 40, 85) + text("", 160, 85) + text("Outside", 30, 190)
    path = pdf(tmp_path / "frozen-object", [commands])
    result = read_documents(Context(), [source(path)], {})
    unit = result["documents"][0]["units"][0]
    table = next(b for b in unit["blocks"] if b["kind"] == "table")
    assert table["rows"] == [["Label", "Value"], ["Row", ""]]
    assert len(table["column_widths"]) == 2 and all(w > 0 for w in table["column_widths"])
    assert [b["text"] for b in unit["blocks"] if b["kind"] == "paragraph"] == ["Outside"]
    assert unit["page"] == 1 and result["coverage"]["complete"]


def separator_table_pdf(path, *, ambiguous=False, page_origin=(0, 0)):
    edges = "30 70 m 270 70 l S\n30 110 m 270 110 l S\n30 150 m 270 150 l S\n30 70 m 30 150 l S\n150 70 m 150 150 l S\n270 70 m 270 150 l S\n"
    header = "BT /F1 11 Tf 165 114 Td (A) Tj /F2 11 Tf (/) Tj"
    if not ambiguous:
        header += " /F1 11 Tf (B) Tj"
    return pdf(path, [edges + text("Name", 40, 125) + header + " ET\n" + text("/", 40, 85)],
               separator_font=True, page_origin=page_origin)


@pytest.mark.parametrize("page_origin", [(0, 0), (17, 23)])
def test_cross_row_separator_follows_bracketing_glyphs_on_its_native_baseline(tmp_path, page_origin):
    path = separator_table_pdf(tmp_path / "source.pdf", page_origin=page_origin)
    unit = read_documents(Context(), [source(path)], {})["documents"][0]["units"][0]
    table = next(block for block in unit["blocks"] if block["kind"] == "table")
    assert table["rows"] == [["Name", "A/B"], ["/", ""]]
    decision, = unit["coverage"]["transformations"]
    assert decision["kind"] == "native_pdf_table_separator_ownership"
    assert decision["center_cell_bbox"][1] == decision["owning_cell_bbox"][3] == 110 - page_origin[1]
    assert decision["baseline_top"] == 106 - page_origin[1]


def test_cross_row_separator_with_one_unproven_neighbor_fails_required_read(tmp_path):
    path = separator_table_pdf(tmp_path / "ambiguous.pdf", ambiguous=True)
    with pytest.raises(ReadingFailure) as failure:
        read_documents(Context(), [source(path)], {})
    unresolved, = failure.value.result["coverage"]["required_unresolved_units"]
    assert unresolved["error_code"] == "PDF_TABLE_CELL_OWNERSHIP_AMBIGUOUS"


def test_pdf_horizontal_merge_is_preserved(tmp_path):
    commands = "30 70 m 270 70 l S\n30 110 m 270 110 l S\n30 150 m 270 150 l S\n30 70 m 30 150 l S\n150 70 m 150 110 l S\n270 70 m 270 150 l S\n"
    commands += text("Merged", 40, 125) + text("A", 40, 85) + text("B", 160, 85)
    p = pdf(tmp_path / "merge.pdf", [commands])
    data = read_documents(Context(), [source(p)], {})
    table = next(b for b in data["documents"][0]["units"][0]["blocks"] if b["kind"] == "table")
    assert table["rows"] == [["Merged", ""], ["A", "B"]]
    assert table["merges"] == [{"row": 0, "column": 0, "row_span": 1, "col_span": 2}]


def test_docx_order_merges_headers_and_footer_keep_native_locators(tmp_path):
    d = Document(); d.add_paragraph("Before table")
    t = d.add_table(rows=3, cols=3)
    t.cell(0, 0).merge(t.cell(0, 1)).text = "Wide header"
    t.cell(1, 0).merge(t.cell(2, 0)).text = "Vertical"
    t.cell(1, 1).text = "A"; t.cell(2, 2).text = "B"
    repeat = OxmlElement("w:tblHeader");t.rows[0]._tr.get_or_add_trPr().append(repeat)
    d.add_paragraph("After table");d.sections[0].header.paragraphs[0].text = "Header requirement"
    d.sections[0].footer.paragraphs[0].text = "Footer requirement"
    path = tmp_path / "input.docx"; d.save(path)
    result = read_documents(Context(), [source(path)], {})
    units = result["documents"][0]["units"]
    assert all(u["page"] is None for u in units)
    body = [u for u in units if u["locator"].startswith("word/document.xml")]
    assert [u["blocks"][0]["kind"] for u in body] == ["paragraph", "table", "paragraph"]
    table = body[1]["blocks"][0]
    assert table["rows"][0] == ["Wide header", "", ""]
    assert table["rows"][2][0] == ""
    assert {tuple(m.values()) for m in table["merges"]} == {(0, 0, 1, 2), (1, 0, 2, 1)}
    assert table["header_rows"] == [0]
    assert any("header" in u["locator"] and u["blocks"][0]["text"] == "Header requirement" for u in units)
    assert any("footer" in u["locator"] and u["blocks"][0]["text"] == "Footer requirement" for u in units)


def test_missing_ocr_keeps_complete_denominator_and_successful_later_pages(tmp_path):
    path = pdf(tmp_path / "mixed.pdf", [text("First native page"), "IMAGE", text("Third native page")])
    ctx = Context()
    with pytest.raises(ReadingFailure, match="OCR_REQUIRED") as failure:
        read_documents(ctx, [source(path)], {})
    result = failure.value.result
    assert result["coverage"]["unit_count"] == 3
    assert result["coverage"]["counts"] == {"read": 2, "empty": 0, "needs_ocr": 1, "failed": 0, "unsupported": 0}
    assert len(ctx.outputs) == 2 and ctx.captures[-1][0] == "reading-coverage"
    assert result["documents"][0]["units"][1]["coverage"]["unread_objects"] == ["pdf/page[2]/image[0]"]


def test_ocr_failure_retries_only_failed_page(tmp_path):
    path = pdf(tmp_path / "mixed.pdf", [text("First native page"), "IMAGE", text("Third native page")])
    calls = []
    def ocr(request):
        calls.append(request["page"])
        if len(calls) == 1:
            raise TimeoutError("Sensitive provider details must not escape")
        return echo_ocr(request)
    ctx = Context(); config = {"ocr_version": "stub-v1"}
    with pytest.raises(ReadingFailure) as failed:
        read_documents(ctx, [source(path)], config, ocr)
    assert "Sensitive" not in str(failed.value)
    succeeded = read_documents(ctx, [source(path)], config, ocr)
    assert succeeded["coverage"]["complete"] and calls == [2, 2]
    units = succeeded["documents"][0]["units"]
    assert [ctx.calls[u["unit_id"]] for u in units] == [1, 2, 1]
    assert units[1]["coverage"]["origin"] == "ocr"


@pytest.mark.parametrize("changed", ["source_id", "unit_id", "locator", "page"])
def test_ocr_identity_cannot_change(changed, tmp_path):
    path = pdf(tmp_path / "scan.pdf", ["IMAGE"])
    def ocr(request):
        result = echo_ocr(request);result[changed] = 99 if changed == "page" else "WRONG"
        return result
    with pytest.raises(ReadingFailure) as failure:
        read_documents(Context(), [source(path)], {"ocr_version": "stub"}, ocr)
    assert failure.value.result["coverage"]["counts"]["failed"] == 1


def test_blank_native_page_skips_ocr_and_remains_empty(tmp_path):
    p = pdf(tmp_path / "empty.pdf", [""])
    calls = []
    data = read_documents(Context(), [source(p)], {}, lambda req: calls.append(req))
    assert data["coverage"]["counts"]["empty"] == 1 and calls == []


def test_optional_reference_images_remain_partial_without_spending_ocr(tmp_path):
    tender = pdf(tmp_path / "tender.pdf", [text("Tender native requirement")])
    ref = pdf(tmp_path / "reference.pdf", ["IMAGE"])
    calls = []
    output = read_documents(Context(), [source(tender), source(ref, "reference_bid", "REF")], {}, lambda req: calls.append(req))
    assert output["coverage"]["required_complete"] and not output["coverage"]["complete"]
    assert output["coverage"]["status"] == "partial" and calls == []
    assert output["documents"][1]["units"][0]["coverage"]["status"] == "needs_ocr"


def test_explicit_decorative_ignore_is_scoped_and_keeps_reason(tmp_path):
    p = pdf(tmp_path / "logo.pdf", ["IMAGE"])
    cfg = {"ignored_objects": {source(p)["sha256"] + "::SRC-1::pdf/page[1]/image[0]": "Verified decorative logo only"}}
    output = read_documents(Context(), [source(p)], cfg)
    coverage = output["documents"][0]["units"][0]["coverage"]
    assert output["coverage"]["complete"] and coverage["status"] == "empty"
    assert coverage["ignored_objects"][0]["reason"] == "Verified decorative logo only"


def test_docx_image_and_unrecognized_object_are_not_silently_read(tmp_path):
    image = tmp_path / "image.png";Image.new("RGB", (20, 30), "white").save(image)
    d = Document();d.add_paragraph("Native before");d.add_picture(str(image));d.add_paragraph("Native after")
    path = tmp_path / "scan.docx";d.save(path)
    with pytest.raises(ReadingFailure) as failure:
        read_documents(Context(), [source(path)], {})
    assert failure.value.result["coverage"]["counts"]["read"] == 2
    output = read_documents(Context(), [source(path)], {"ocr_version": "stub"}, echo_ocr)
    unit = next(u for u in output["documents"][0]["units"] if u["coverage"]["image_count"])
    assert unit["page"] is None and unit["blocks"][0]["image_ref"]["package_part"].startswith("word/media/")
    d = Document();d.add_paragraph("Readable");d.element.body.insert(1, OxmlElement("w:altChunk"));d.save(path)
    with pytest.raises(ReadingFailure) as failure:
        read_documents(Context(), [source(path)], {})
    assert failure.value.result["coverage"]["counts"]["unsupported"] == 1


@pytest.mark.parametrize("kind", ["hash", "password", "corrupt"])
def test_bad_or_changed_sources_fail_closed(tmp_path, kind):
    path = pdf(tmp_path / "input.pdf", [text("Test")], password="secret" if kind == "password" else None)
    document = source(path)
    if kind == "hash":document["sha256"] = "0" * 64
    if kind == "corrupt":path.write_bytes(b"%PDF-1.7\nbroken");document = source(path)
    with pytest.raises(ReadingFailure):read_documents(Context(), [document], {})


def test_runtime_checkpoint_and_normal_events_do_not_contain_source_text(tmp_path):
    path = pdf(tmp_path / "input.pdf", [text("READING_SOURCE_CANARY")])
    runner = Executor(tmp_path / "runtime", [NodeSpec("N1", "native-test", lambda ctx, value: read_documents(ctx, value["documents"], {}))], execution_config={"debug_capture": True})
    run = runner.create_run({"documents": [source(path)]})
    assert runner.execute(run)["status"] == "succeeded"
    assert runner.output(run)["coverage"]["complete"]
    events = (tmp_path / "runtime/runs" / run / "events.jsonl").read_text(encoding="utf-8")
    assert "READING_SOURCE_CANARY" not in events


class GlyphPage:
    def __init__(self, symbol="\uf0a3", font="FAAAFE+Wingdings2"):
        self.chars = [{"text": symbol, "fontname": font, "x0": 10, "x1": 20, "top": 30, "bottom": 40}]
        self.images = []; self.curves = []; self.lines = []; self.rects = []

    def find_tables(self, **kwargs):
        return []

    def extract_words(self, *, return_chars=False):
        return [{**self.chars[0], **({"chars": self.chars} if return_chars else {})}]


def glyph_config(document, **changes):
    rule = {"source_sha256": document["sha256"], "font": "FAAAFE+Wingdings2", "codepoint": "U+F0A3",
            "replacement": "□", "pages": [1], "reason": "Synthetic visual decision: unchecked box"}
    return ReadingConfig(glyph_maps=[{**rule, **changes}])


def test_scoped_glyph_conversion_retains_exact_evidence_and_source_bytes(tmp_path):
    path = pdf(tmp_path / "glyph-source.pdf", [text("Native")]);document = source(path);original = path.read_bytes()
    unit = _read_pdf_page(SourceDocument.model_validate(document), GlyphPage(), 1, glyph_config(document), None)
    assert unit.coverage.status == "read" and unit.blocks[0].text == "□"
    evidence = unit.coverage.transformations[0]
    assert evidence["codepoint"] == "U+F0A3" and evidence["font"] == "FAAAFE+Wingdings2"
    assert evidence["source_sha256"] == document["sha256"] and evidence["bbox"] == [10, 30, 20, 40]
    assert evidence["original_symbol"] == "\uf0a3" and evidence["replacement"] == "□"
    assert path.read_bytes() == original


@pytest.mark.parametrize("change", [{"source_sha256": "0" * 64}, {"font": "AnotherFont"}, {"pages": [2]}, {"codepoint": "U+F0A4"}])
def test_unknown_or_mismatched_glyph_rule_never_becomes_read(tmp_path, change):
    path = pdf(tmp_path / "input.pdf", [text("Native")]);document = source(path)
    with pytest.raises(ReadingFailure, match="OCR_REQUIRED"):
        _read_pdf_page(SourceDocument.model_validate(document), GlyphPage(), 1, glyph_config(document, **change), None)


def test_full_page_ocr_replaces_native_text_instead_of_double_counting(tmp_path):
    path = pdf(tmp_path / "input.pdf", [text("Native")]);document = SourceDocument.model_validate(source(path))
    unit = _read_pdf_page(document, GlyphPage(), 1, ReadingConfig(ocr_version="stub"), echo_ocr)
    assert [b.text for b in unit.blocks if b.kind == "paragraph"] == ["Scanned requirement."]
    assert unit.coverage.origin == "ocr"


def test_standard_symbol_mt_pua_decodes_natively_while_wingdings_still_requires_ocr(tmp_path):
    path = pdf(tmp_path / "symbol.pdf", [text("Native")]);document = SourceDocument.model_validate(source(path))
    unit = _read_pdf_page(document, GlyphPage(symbol="\uf03d", font="TZCMBP+SymbolMT"), 1, ReadingConfig(), None)
    assert unit.coverage.status == "read"
    assert unit.coverage.unmapped_glyphs == []
    assert unit.blocks[0].text == "="
    assert unit.coverage.transformations[0]["kind"] == "standard_symbol_font_map"
    assert unit.coverage.transformations[0]["codepoint"] == "U+F03D"
    with pytest.raises(ReadingFailure, match="OCR_REQUIRED"):
        _read_pdf_page(document, GlyphPage(symbol="\uf03d", font="FAAAFE+Wingdings2"), 1, ReadingConfig(), None)


def test_docx_safe_fields_nested_tables_and_unsafe_fields(tmp_path):
    from docx.oxml import parse_xml
    doc = Document()
    p = doc.add_paragraph("目录 ")
    fld = parse_xml(
        '<w:fldSimple xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'w:instr=" PAGEREF _Toc123 \\h "><w:r><w:t>12</w:t></w:r></w:fldSimple>'
    )
    p._p.append(fld)
    outer = doc.add_table(rows=1, cols=2)
    outer.cell(0, 0).text = "主项"
    nested = outer.cell(0, 1).add_table(rows=1, cols=2)
    nested.cell(0, 0).text = "子项A"
    nested.cell(0, 1).text = "子项B"
    ok_path = tmp_path / "safe-docx.docx"
    doc.save(ok_path)
    parsed = read_documents(Context(), [source(ok_path)], {})
    assert parsed["coverage"]["complete"]
    tbl_block = next(b for u in parsed["documents"][0]["units"] for b in u["blocks"] if b["kind"] == "table")
    assert "子项A | 子项B" in tbl_block["rows"][0][1]

    unsafe_doc = Document()
    up = unsafe_doc.add_paragraph()
    up._p.append(parse_xml(
        '<w:fldSimple xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'w:instr=" INCLUDETEXT external.docx "><w:r><w:t>x</w:t></w:r></w:fldSimple>'
    ))
    bad_path = tmp_path / "unsafe-field.docx"
    unsafe_doc.save(bad_path)
    with pytest.raises(ReadingFailure, match="READING_INCOMPLETE") as caught:
        read_documents(Context(), [source(bad_path)], {})
    assert caught.value.result["coverage"]["required_unresolved_units"][0]["error_code"] == "DOCX_OBJECT_UNSUPPORTED"


def _docx_field_control(paragraph, field_type):
    node = OxmlElement("w:fldChar")
    node.set(qn("w:fldCharType"), field_type)
    paragraph.add_run()._r.append(node)


def _docx_complex_field(paragraph, instruction_parts, cached_parts, *, separate=True, close=True):
    _docx_field_control(paragraph, "begin")
    for fragment in instruction_parts:
        node = OxmlElement("w:instrText")
        node.text = fragment
        paragraph.add_run()._r.append(node)
    if separate:
        _docx_field_control(paragraph, "separate")
    for fragment in cached_parts:
        paragraph.add_run(fragment)
    if close:
        _docx_field_control(paragraph, "end")


def _docx_simple_field(paragraph, instruction, cached_text):
    node = OxmlElement("w:fldSimple")
    node.set(qn("w:instr"), instruction)
    run = paragraph.add_run(cached_text)
    node.append(run._r)
    paragraph._p.append(node)
    return run


def test_docx_platform_input_keeps_source_spans_and_removes_only_proven_values(tmp_path):
    doc = Document()
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "项目识别码"
    first = table.cell(0, 1).paragraphs[0]
    first.add_run(" 📄 项目标识 input315：")
    instruction = (" AUTO", 'TEXT "input315" ', r"\* MERGEFORMAT ")
    _docx_complex_field(first, instruction, ("in", "put315"))
    first.add_run("／招标人备注")
    _docx_simple_field(first, r"PAGEREF _Toc1 \h", "12")
    first.add_run("／补充")
    _docx_simple_field(first, "AUTOTEXT input987", "input987")
    first.add_run("（由经办填写） ")
    second = table.cell(0, 1).add_paragraph()
    _docx_complex_field(second, ("AUTOTEXT input41",), ("input41",))
    doc.add_paragraph("原文型号 input41")
    third = doc.add_paragraph()
    _docx_simple_field(third, 'autotext "input882"', "input882")
    path = tmp_path / "project-template.docx"
    doc.save(path)
    item = source(path)

    ctx = Context()
    # Use the same native checkpoint batching as the normal executor.
    ctx.node_record_snapshot = lambda: {"units": ctx.outputs}
    result = read_documents(ctx, [item], {})
    assert read_documents(ctx, [item], {}) == result
    assert sum(ctx.calls.values()) == 1
    assert result["coverage"]["counts"] == {"read": 3, "empty": 0, "needs_ocr": 0, "failed": 0, "unsupported": 0}
    table_unit, text_unit, field_unit = result["documents"][0]["units"]
    table_block, = table_unit["blocks"]
    assert table_block["rows"] == [["项目识别码", "📄 项目标识 input315： ／招标人备注／补充 （由经办填写）"]]
    assert text_unit["blocks"][0]["text"] == "原文型号 input41"
    assert text_unit["coverage"]["transformations"] == []
    assert field_unit["blocks"][0]["text"] == ""
    first_field, next_field, second_field = table_unit["coverage"]["transformations"]
    third_field, = field_unit["coverage"]["transformations"]
    assert [(field["slot_key"], field["storage"]) for field in [first_field, next_field, second_field, third_field]] == [
        ("input315", "complex"), ("input987", "simple"), ("input41", "complex"), ("input882", "simple")]
    assert first_field["instruction"] == "".join(instruction)
    assert first_field["raw_paragraph_text"] == next_field["raw_paragraph_text"] == (
        " 📄 项目标识 input315：input315／招标人备注12／补充input987（由经办填写） ")
    assert first_field["cached_text_span"][0] == first_field["raw_paragraph_text"].rindex("input315")
    assert first_field["locator"] == table_block["locator"] + "/row[0]/cell[1]/paragraph[0]/field[0]"
    assert next_field["locator"] == first_field["paragraph_locator"] + "/field[2]"
    assert second_field["locator"] == table_block["locator"] + "/row[0]/cell[1]/paragraph[1]/field[0]"
    assert third_field["locator"] == field_unit["locator"] + "/field[0]"
    for field in [first_field, next_field, second_field, third_field]:
        assert field["kind"] == "docx_autotext_platform_input"
        assert field["version"] == "docx-autotext-platform-input-v1"
        assert field["disposition"] == "pending_platform_input"
        assert field["field_type"] == "AUTOTEXT"
        assert (field["source_id"], field["source_sha256"]) == (item["source_id"], item["sha256"])
        start, end = field["cached_text_span"]
        assert field["raw_paragraph_text"][start:end] == field["cached_text"] == field["slot_key"]


@pytest.mark.parametrize("scenario,cache", [
    ("different_display", "已登记企业"),
    ("ordinary_autotext", "已登记企业"),
    ("ordinary_simple", "已登记企业"),
    ("no_cache", ""),
    ("no_separator", "input725"),
    ("incomplete", "input725"),
    ("no_instruction", "input725"),
    ("unknown_switch", "input725"),
    ("nested_complex", "input725"),
    ("nested_simple", "input725"),
    ("hidden_cache", "input725"),
    ("unknown_field", "input725"),
])
def test_docx_platform_input_keeps_unproved_fields_unread(tmp_path, scenario, cache):
    doc = Document()
    paragraph = doc.add_paragraph("材料标识：")
    options = {}
    instruction = "AUTOTEXT input725"
    if scenario == "ordinary_autotext":
        instruction = "AUTOTEXT 企业名称"
    if scenario == "no_separator":
        options["separate"] = False
    if scenario in {"incomplete", "hidden_cache"}:
        options["close"] = False
    if scenario == "unknown_switch":
        instruction += r" \* CHARFORMAT"
    if scenario == "nested_complex":
        _docx_complex_field(paragraph, ("REF template",), (), close=False)
    if scenario == "unknown_field":
        instruction = "INCLUDETEXT external.docx"
    if scenario == "ordinary_simple":
        _docx_simple_field(paragraph, "AUTOTEXT 企业名称", cache)
    elif scenario == "nested_simple":
        core = _docx_simple_field(paragraph, "REF template", "")
        nested = _docx_simple_field(paragraph, instruction, cache)
        core._r.getparent().append(nested._r.getparent())
    else:
        _docx_complex_field(paragraph, () if scenario == "no_instruction" else (instruction,), (cache,), **options)
    if scenario == "hidden_cache":
        paragraph.runs[-1].font.hidden = True
    if scenario in {"nested_complex", "hidden_cache"}:
        _docx_field_control(paragraph, "end")
    path = tmp_path / "unresolved-input.docx"
    doc.save(path)

    with pytest.raises(ReadingFailure, match="READING_INCOMPLETE") as caught:
        read_documents(Context(), [source(path)], {})
    unit, = caught.value.result["documents"][0]["units"]
    assert unit["coverage"]["status"] == "unsupported"
    assert unit["coverage"]["error_code"] == "DOCX_OBJECT_UNSUPPORTED"
    assert unit["coverage"]["unread_objects"] == [unit["locator"] + "/uninterpreted-field"]
    assert unit["coverage"]["transformations"] == []
    if scenario in {"different_display", "ordinary_autotext", "ordinary_simple"}:
        assert unit["blocks"][0]["text"] == "材料标识：" + cache


def test_automatic_chain_degrades_small_local_image_ocr_failure_with_warning(tmp_path):
    from pypdf import PdfWriter
    from company_bid.chain_purpose import DEFAULT_AUTOMATIC_CHAIN
    from company_bid.provider import ProviderFailure

    base = pdf(tmp_path / "base.pdf", ["IMAGE"])
    out = tmp_path / "mixed-small-sig.pdf"
    writer = PdfWriter(clone_from=base)
    content = text("Tendering agent contact info", 25, 180) + "q 40 0 0 30 200 100 cm /Im1 Do Q\n"
    writer.pages[0]["/Contents"].set_data(content.encode("ascii"))
    writer.write(out)

    def bad_markup(_req):
        raise ProviderFailure("OCR_MARKUP_INVALID")

    strict_ctx = Context()
    with pytest.raises(ReadingFailure, match="OCR_MARKUP_INVALID"):
        read_documents(strict_ctx, [source(out)], {"ocr_version": "stub"}, bad_markup)

    auto_ctx = Context()
    auto_ctx.execution_config = {"run_purpose": DEFAULT_AUTOMATIC_CHAIN}
    parsed = read_documents(auto_ctx, [source(out)], {"ocr_version": "stub"}, bad_markup)
    assert parsed["coverage"]["required_complete"]
    unit = parsed["documents"][0]["units"][0]
    assert any(w.startswith("LOCAL_IMAGE_OCR_UNCONFIRMED:pdf/page[1]/image[0]:OCR_MARKUP_INVALID")
               for w in unit["coverage"]["warnings"])
    assert any(t.get("kind") == "ocr_local_image_degraded" for t in unit["coverage"]["transformations"])


def test_ignore_cannot_carry_over_to_changed_bytes_same_source_id(tmp_path):
    old = pdf(tmp_path / "old.pdf", ["IMAGE"]);new = pdf(tmp_path / "new.pdf", ["IMAGE", ""])
    config = {"ignored_objects": {source(old)["sha256"] + "::SRC-1::pdf/page[1]/image[0]": "Decorative in old source only"}}
    with pytest.raises(ReadingFailure, match="OCR_REQUIRED"):
        read_documents(Context(), [source(new)], config)


def test_real_executor_restart_only_retries_failed_ocr_unit(tmp_path, monkeypatch):
    import company_bid.reading as reading
    path = pdf(tmp_path / "mixed.pdf", [text("First"), "IMAGE", text("Third")])
    native_calls = Counter();ocr_calls = []
    original = reading._read_pdf_page
    def counted(source, page, number, config, ocr):
        native_calls[number] += 1
        return original(source, page, number, config, ocr)
    monkeypatch.setattr(reading, "_read_pdf_page", counted)
    def ocr(request):
        ocr_calls.append(request["page"])
        if len(ocr_calls) == 1:raise TimeoutError("transient")
        return echo_ocr(request)
    def runner():
        return Executor(tmp_path / "runtime", [NodeSpec("N1", "restart-native-test",
            lambda ctx, value: read_documents(ctx, value["documents"], {"ocr_version": "stub"}, ocr))], execution_config={"debug_capture": True})
    first = runner();run = first.create_run({"documents": [source(path)]});failed = first.execute(run)
    assert failed["status"] == "failed"
    units = failed["nodes"][0]["units"]
    saved = {key: value["output_ref"] for key, value in units.items() if value["status"] == "succeeded"}
    assert len(saved) == 2
    assert any(c["name"] == "reading-coverage" for a in failed["nodes"][0]["attempts"] for c in a.get("captures", []))
    restarted = runner();done = restarted.resume(run)
    assert done["status"] == "succeeded" and ocr_calls == [2, 2] and native_calls == {1: 1, 2: 2, 3: 1}
    assert all(done["nodes"][0]["units"][key]["output_ref"] == value for key, value in saved.items())


def test_docx_batched_checkpoints_preserve_reading_and_retry_only_failed_image(tmp_path):
    document = Document()
    for index in range(260):
        document.add_paragraph(f"Native paragraph {index}")
    image = tmp_path / "image.png"
    Image.new("RGB", (30, 30), "white").save(image)
    document.add_picture(str(image))
    document.add_paragraph("Final paragraph")
    document.add_table(rows=1, cols=1).cell(0, 0).text = "Native table"
    document.sections[0].header.paragraphs[0].text = "Native header"
    path = tmp_path / "mixed.docx"
    document.save(path)
    src = source(path)
    config = {"ocr_version": "stub"}
    expected = read_documents(Context(), [src], config, echo_ocr)
    calls = []

    def ocr(request):
        calls.append((request["unit_id"], request["locator"], request["image_sha256"]))
        if len(calls) == 1:
            raise TimeoutError
        return echo_ocr(request)

    def runner():
        return Executor(tmp_path / "runtime", [NodeSpec("N1", "docx-restart-test",
            lambda ctx, value: read_documents(ctx, [value], config, ocr))], execution_config={})

    first = runner()
    run = first.create_run(src)
    failed = first.execute(run)
    units = failed["nodes"][0]["units"]
    assert failed["status"] == "failed"
    assert len(units) == 4 and failed["error_code"] == "OCR_FAILED_OR_IDENTITY_INVALID"
    saved = {key: unit["output_ref"] for key, unit in units.items() if unit["status"] == "succeeded"}
    batches = [first.store.read_json(unit["input_ref"]) for key, unit in units.items()
               if "-docx-native-batch-" in key]
    assert [len(batch["members"]) for batch in batches] == [256, 4, 3]
    assert calls[0][0] == expected["documents"][0]["units"][260]["unit_id"]

    restarted = runner()
    done = restarted.resume(run)
    assert done["status"] == "succeeded" and calls == [calls[0], calls[0]]
    assert restarted.output(run) == expected
    assert all(done["nodes"][0]["units"][key]["output_ref"] == ref for key, ref in saved.items())


def test_docx_resume_with_single_block_checkpoint_keeps_legacy_layout(tmp_path):
    document = Document()
    for index in range(10):
        document.add_paragraph(f"Paragraph {index}")
    path = tmp_path / "legacy.docx"
    document.save(path)
    calls = []

    class LegacyContext:
        def __init__(self, ctx):
            self.capture = ctx.capture
            self.ctx = ctx

        def run_unit(self, unit_id, identity, fn):
            if calls:
                raise RuntimeError("Interrupt after initial legacy checkpoint")
            calls.append(unit_id)
            return self.ctx.run_unit(unit_id, identity, fn)

    def runner(*, legacy=False):
        return Executor(tmp_path / "runtime", [NodeSpec("N1", "docx-restart-test",
            lambda ctx, value: read_documents(LegacyContext(ctx) if legacy else ctx, [value], {}))], execution_config={})

    first = runner(legacy=True)
    run = first.create_run(source(path))
    failed = first.execute(run)
    assert failed["status"] == "failed"
    old_unit = failed["nodes"][0]["units"][calls[0]]

    restarted = runner()
    done = restarted.resume(run)
    assert done["status"] == "succeeded"
    units = restarted.output(run)["documents"][0]["units"]
    assert set(done["nodes"][0]["units"]) == {unit["unit_id"] for unit in units}
    assert done["nodes"][0]["units"][calls[0]] == old_unit


def test_docx_failed_native_batch_preserves_all_logical_reading_units(tmp_path):
    document = Document()
    document.add_paragraph("Before the unresolved object")
    paragraph = document.add_paragraph("Contains an unsupported object")
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "INCLUDETEXT external.docx")
    paragraph._element.append(field)
    document.add_paragraph("After the unresolved object")
    path = tmp_path / "unread.docx"
    document.save(path)
    src = source(path)

    class BatchContext(Context):
        def node_record_snapshot(self):
            return {"units": self.outputs}

    prior = Context()
    grouped = BatchContext()
    with pytest.raises(ReadingFailure) as old_failure:
        read_documents(prior, [src], {})
    with pytest.raises(ReadingFailure) as new_failure:
        read_documents(grouped, [src], {})

    assert len(prior.calls) == 3 and len(grouped.calls) == 1 and not grouped.outputs
    assert new_failure.value.code == old_failure.value.code
    assert new_failure.value.result == old_failure.value.result
    assert grouped.captures == prior.captures


def test_empty_ocr_response_cannot_complete_a_scanned_page(tmp_path):
    path = pdf(tmp_path / "scan.pdf", ["IMAGE"])
    def ocr(request):return {key: request[key] for key in ("source_id", "unit_id", "locator", "page")} | {"text": ""}
    with pytest.raises(ReadingFailure):read_documents(Context(), [source(path)], {"ocr_version": "stub"}, ocr)


def test_unknown_glyph_cannot_be_hidden_with_ignore_rule(tmp_path):
    path = pdf(tmp_path / "input.pdf", [text("Native")]);document = source(path)
    with pytest.raises(ValueError, match="never an ignore"):
        ReadingConfig(ignored_objects={document["sha256"] + "::SRC-1::pdf/page[1]/unmapped-glyphs": "not allowed"})


def test_docx_empty_body_has_an_explicit_empty_unit(tmp_path):
    path = tmp_path / "empty.docx";Document().save(path)
    result = read_documents(Context(), [source(path)], {})
    assert result["coverage"]["unit_count"] == 1 and result["coverage"]["counts"]["empty"] == 1
    assert result["documents"][0]["expected_units"] == 1


def test_unknown_content_in_docx_table_cell_is_not_silently_lost(tmp_path):
    d = Document();table = d.add_table(rows=1, cols=1)
    control = OxmlElement("w:sdt");content = OxmlElement("w:sdtContent")
    paragraph = OxmlElement("w:p");run = OxmlElement("w:r");text_node = OxmlElement("w:t");text_node.text = "Hidden requirement"
    run.append(text_node);paragraph.append(run);content.append(paragraph);control.append(content);table.cell(0, 0)._tc.append(control)
    path = tmp_path / "cell-control.docx";d.save(path)
    with pytest.raises(ReadingFailure) as failure:read_documents(Context(), [source(path)], {})
    assert failure.value.result["coverage"]["counts"]["unsupported"] == 1


def test_ocr_boolean_page_identity_is_invalid(tmp_path):
    path = pdf(tmp_path / "scan.pdf", ["IMAGE"])
    def ocr(request):return {**echo_ocr(request), "page": True}
    with pytest.raises(ReadingFailure):read_documents(Context(), [source(path)], {"ocr_version": "stub"}, ocr)


@pytest.mark.parametrize("application_code,expected", [
    ("PROVIDER_RUN_BUDGET_EXCEEDED", "PROVIDER_RUN_BUDGET_EXCEEDED"),
    ("PROVIDER_AUTH_FAILED", "PROVIDER_AUTH_FAILED"),
    ("DIAGNOSTICS_CAPTURE_FAILED", "DIAGNOSTICS_CAPTURE_FAILED"),
    ("OCR_CONTENT_UNREADABLE", "OCR_CONTENT_UNREADABLE"),
    ("OTHER_PRIVATE_VALUE", "OCR_FAILED_OR_IDENTITY_INVALID"),
    ("OCR_private_text", "OCR_FAILED_OR_IDENTITY_INVALID"),
    ("OCR_PRIVATE VALUE", "OCR_FAILED_OR_IDENTITY_INVALID"),
    ("OCR_" + "X" * 80, "OCR_FAILED_OR_IDENTITY_INVALID"),
    (401, "OCR_FAILED_OR_IDENTITY_INVALID"),
])
def test_ocr_preserves_only_bounded_application_codes_and_complete_ledger(tmp_path, application_code, expected):
    path = pdf(tmp_path / "mixed.pdf", [text("Readable first"), "IMAGE", text("Readable third")])
    class AdapterError(Exception):
        code = application_code
    def fail(request):
        raise AdapterError("EXCEPTION-BODY-PRIVATE-CANARY")
    ctx = Context()
    with pytest.raises(ReadingFailure) as failure:
        read_documents(ctx, [source(path)], {"ocr_version": "stub"}, fail)
    assert failure.value.code == expected
    coverage = failure.value.result["coverage"]
    assert coverage["unit_count"] == 3 and coverage["counts"]["read"] == 2
    assert coverage["required_unresolved_units"][0]["error_code"] == expected
    assert ctx.captures[-1][0] == "reading-coverage"
    assert "EXCEPTION-BODY-PRIVATE-CANARY" not in str(ctx.captures)
    assert "EXCEPTION-BODY-PRIVATE-CANARY" not in str(failure.value)


def _observed_ocr_failure(tmp_path, monkeypatch, *, authentication):
    import io
    from urllib.error import HTTPError
    from company_bid.ocr import OCR_VERSION, create_ocr
    from company_bid.provider import ChatProposalProvider
    from company_bid.diagnostics import inspect_diagnostics
    monkeypatch.setenv("TEST_READING_OCR_KEY", "reading-credential-canary")
    path = pdf(tmp_path / "scan.pdf", ["IMAGE"])
    calls = []
    def transport(endpoint, payload, secret, timeout):
        calls.append(payload)
        if authentication:
            raise HTTPError(endpoint, 401, "private reason", {}, io.BytesIO(b"reading-credential-canary PRIVATE-HTTP-BODY"))
        pytest.fail("Budget exhaustion must happen before transport")
    original = ChatProposalProvider.__init__
    monkeypatch.setattr(ChatProposalProvider, "__init__", lambda self, config, **kwargs:
                        original(self, config, transport=transport, sleep=lambda _: None))
    common = {"mode": "chat_completions", "endpoint": "https://example.invalid/chat", "model": "synthetic-vision",
              "auth_env": "TEST_READING_OCR_KEY", "max_attempts": 1, "max_run_calls": 2,
              "max_run_usd": 1 if authentication else 0.000000001}
    def run(ctx, value):
        return read_documents(ctx, [source(path)], {"ocr_version": OCR_VERSION}, create_ocr(ctx, {"provider": common}))
    executor = Executor(tmp_path / "runtime", [NodeSpec("N1", "observed-ocr-errors", run)],
                        {"provider": common, "debug_capture": True})
    rid = executor.create_run({}); state = executor.execute(rid)
    report = inspect_diagnostics(executor.store.root, rid)
    return executor, rid, state, report, calls


def test_ocr_budget_exhaustion_is_explicit_at_node_with_zero_http_attempts(tmp_path, monkeypatch):
    executor, rid, state, report, calls = _observed_ocr_failure(tmp_path, monkeypatch, authentication=False)
    assert state["error_code"] == "PROVIDER_RUN_BUDGET_EXCEEDED" and calls == []
    assert report["actual_call_attempts"] == 0
    assert next(iter(state["nodes"][0]["units"].values()))["attempts"][-1]["error_code"] == state["error_code"]
    captures = state["nodes"][0]["attempts"][0]["captures"]
    reasons = [executor.store.read_json(capture["ref"]) for capture in captures if capture["name"] == "ocr-failure"]
    assert reasons[0]["error_code"] == state["error_code"]
    assert any(capture["name"] == "reading-coverage" for capture in captures)


def test_ocr_auth_failure_matches_actual_call_unit_and_node_code(tmp_path, monkeypatch):
    executor, rid, state, report, calls = _observed_ocr_failure(tmp_path, monkeypatch, authentication=True)
    assert state["error_code"] == "PROVIDER_AUTH_FAILED" and len(calls) == 1
    assert report["actual_call_attempts"] == 1
    assert report["calls"][0]["error_code"] == state["error_code"]
    assert report["calls"][0]["outcome"] == "failed"
    assert next(iter(state["nodes"][0]["units"].values()))["attempts"][-1]["error_code"] == state["error_code"]
    directory = executor.store.run_dir(rid)
    for name in ("events.jsonl", "spans.jsonl"):
        ordinary = (directory / name).read_text(encoding="utf-8")
        assert "reading-credential-canary" not in ordinary and "PRIVATE-HTTP-BODY" not in ordinary
    assert not any(b"reading-credential-canary" in path.read_bytes() for path in directory.rglob("*") if path.is_file())


def test_sparse_unmapped_glyph_blank_ocr_degrades_on_native_text_page_only_when_allowed(tmp_path):
    class DenseNativeWithCheckboxesPage:
        def __init__(self, *, dense_chars: int = 80, unmapped_count: int = 2):
            base = "合同违约条款正文内容明确约定质量保证金和履约保证金扣减条件及通知时限。" * 3
            text_chars = base[:dense_chars]
            self.chars = [
                {"text": ch, "fontname": "SimSun", "x0": 10 + i * 5, "x1": 15 + i * 5, "top": 30, "bottom": 42}
                for i, ch in enumerate(text_chars)
            ]
            for j in range(unmapped_count):
                self.chars.append({
                    "text": "\uf0a3", "fontname": "FAAAFE+Wingdings2",
                    "x0": 10 + (dense_chars + j) * 5, "x1": 15 + (dense_chars + j) * 5, "top": 30, "bottom": 42,
                })
            self.images = []; self.curves = []; self.lines = []; self.rects = []

        def find_tables(self, **kwargs):
            return []

        def extract_words(self, *, return_chars=False):
            return [{
                "text": "".join(c["text"] for c in self.chars),
                "x0": 10, "x1": 500, "top": 30, "bottom": 42,
                **({"chars": self.chars} if return_chars else {}),
            }]

    class BlankOcrError(Exception):
        code = "OCR_BLANK_UNCONFIRMED"

    def blank_ocr(_request):
        raise BlankOcrError()

    path = pdf(tmp_path / "sparse-glyphs.pdf", [text("Native")])
    document = SourceDocument.model_validate(source(path))
    config = ReadingConfig(ocr_version="stub")

    # Degrades cleanly when automatic degradation is enabled and unmapped glyphs are sparse.
    unit = _read_pdf_page(document, DenseNativeWithCheckboxesPage(), 1, config, blank_ocr,
                          allow_local_ocr_degradation=True)
    assert unit.coverage.status == "read"
    assert unit.coverage.unmapped_glyphs == []
    assert unit.coverage.unread_objects == []
    assert any(w.startswith("PAGE_UNMAPPED_GLYPH_OCR_UNCONFIRMED:") for w in unit.coverage.warnings)
    tr = next(t for t in unit.coverage.transformations if t["kind"] == "ocr_unmapped_glyph_degraded")
    assert tr["unmapped_glyph_count"] == 2 and tr["replaced_private_use_chars"] == 2
    assert tr["disposition"] == "needs_human_source_check"
    assert "[符号待核]" in unit.blocks[0].text and "\uf0a3" not in unit.blocks[0].text

    # Still fails closed when automatic degradation is disabled.
    with pytest.raises(ReadingFailure, match="OCR_BLANK_UNCONFIRMED"):
        _read_pdf_page(document, DenseNativeWithCheckboxesPage(), 1, config, blank_ocr,
                       allow_local_ocr_degradation=False)

    # Still fails closed when native text is too short or unmapped glyphs dominate.
    with pytest.raises(ReadingFailure, match="OCR_BLANK_UNCONFIRMED"):
        _read_pdf_page(document, DenseNativeWithCheckboxesPage(dense_chars=20, unmapped_count=2), 1, config,
                       blank_ocr, allow_local_ocr_degradation=True)
    with pytest.raises(ReadingFailure, match="OCR_BLANK_UNCONFIRMED"):
        _read_pdf_page(document, DenseNativeWithCheckboxesPage(dense_chars=60, unmapped_count=15), 1, config,
                       blank_ocr, allow_local_ocr_degradation=True)
