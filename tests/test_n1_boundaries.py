"""Offline N1 coverage with synthetic originals and transport responses."""

import io
import struct
from types import SimpleNamespace

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import RectangleObject
import pytest

from company_bid import material_deepseek_ocr as official
from company_bid.chain_purpose import DEFAULT_AUTOMATIC_CHAIN
from company_bid.ocr import DEEPSEEK_OCR_VERSION, create_ocr
from company_bid.pdf_table_geometry import pdf_visible_bounds
from company_bid.reading import read_documents
from company_bid.runtime import Executor, NodeSpec, call_budget_summary
from company_bid.storage import json_bytes
from test_ocr import _pdf_with_images, pdf as scan_pdf, source
from test_reading import Context, pdf as native_pdf, text
from test_tender_deepseek_ocr import options, payload, region, rendered_image, stub


def run_n1(tmp_path, path, config=None):
    config = options() if config is None else config

    def read(ctx, _):
        return read_documents(ctx, [source(path)], {"ocr_version": DEEPSEEK_OCR_VERSION}, create_ocr(ctx, config))

    executor = Executor(tmp_path / "runtime", [NodeSpec("N1", "boundaries-v1", read)],
                        {"pipeline": "automatic", "run_purpose": DEFAULT_AUTOMATIC_CHAIN,
                         "ocr": config, "debug_capture": True})
    run_id = executor.create_run({})
    return executor, run_id, executor.execute(run_id)


def units(executor, run_id):
    return executor.output(run_id)["documents"][0]["units"]


def capture_values(executor, state, name):
    entries = state["nodes"][0]["attempts"][-1]["captures"]
    return [executor.store.read_json(entry["ref"]) for entry in entries if entry["name"].startswith(name)]


@pytest.mark.parametrize(("rotation", "relative"), [
    (0, [5.0, 30.0, 155.0, 180.0]),
    (90, [10.0, 5.0, 160.0, 155.0]),
    (180, [120.0, 10.0, 270.0, 160.0]),
    (270, [30.0, 120.0, 180.0, 270.0]),
])
def test_asymmetric_crop_and_rotation_render_exact_pdf_image(tmp_path, monkeypatch, rotation, relative):
    baseline = scan_pdf(tmp_path / "baseline.pdf", image=True)
    path = tmp_path / "rotated-crop.pdf"
    writer = PdfWriter(clone_from=baseline)
    page = writer.pages[0]
    page.cropbox = RectangleObject((15, 10, 290, 200))
    page.rotate(rotation)
    writer.write(path)
    calls = stub(monkeypatch, json_bytes(payload(region("Cropped image"))))

    executor, run_id, state = run_n1(tmp_path, path, options(render_dpi=72))
    assert state["status"] == "succeeded", state.get("error_code")
    assert len(calls) == 1
    assert rendered_image(calls[0]) == ((150, 150), (0, 120, 180))
    prepared, = capture_values(executor, state, "ocr-preparation")
    raster = prepared["renderer"]
    assert raster["region"]["viewport_relative_bbox"] == relative
    assert raster["region"]["pixel_crop"] == relative
    assert raster["image_sha256"] == prepared["identity"]["image_sha256"]
    image, transcription = units(executor, run_id)[0]["blocks"]
    assert transcription["text"] == "Cropped image" and transcription["bbox"] == image["bbox"]
    assert raster["region"]["bbox"] == image["bbox"]


PDF_RECTANGLE_ORDERS = (
    pytest.param((0, 1, 2, 3), id="lower-left"),
    pytest.param((0, 3, 2, 1), id="upper-left"),
    pytest.param((2, 1, 0, 3), id="lower-right"),
    pytest.param((2, 3, 0, 1), id="upper-right"),
)


@pytest.mark.parametrize("origin", [(40, 65), (-35, -50)])
@pytest.mark.parametrize("media_order", PDF_RECTANGLE_ORDERS)
@pytest.mark.parametrize("crop_order", PDF_RECTANGLE_ORDERS)
@pytest.mark.parametrize(("rotation", "page_pixels", "crop_pixels"), [
    (0, [255, 145], [0, 10, 140, 130]),
    (90, [145, 255], [15, 0, 135, 140]),
    (180, [255, 145], [115, 15, 255, 135]),
    (270, [145, 255], [10, 115, 130, 255]),
])
def test_pdf_diagonal_box_orders_render_the_same_clipped_region(
        tmp_path, monkeypatch, origin, media_order, crop_order, rotation, page_pixels, crop_pixels):
    x, y = origin
    # The crop extends beyond the right of the media. The image crosses the
    # crop's left edge and leaves space on the other three sides.
    baseline = _pdf_with_images(tmp_path / "baseline.pdf", [(165, 120, x + 20, y + 30)])
    writer = PdfWriter(clone_from=baseline)
    page = writer.pages[0]
    media = (x, y, x + 300, y + 220)
    crop = (x + 45, y + 15, x + 320, y + 160)
    page.mediabox = RectangleObject(tuple(media[index] for index in media_order))
    page.cropbox = RectangleObject(tuple(crop[index] for index in crop_order))
    page.rotate(rotation)
    path = tmp_path / "diagonal-boxes.pdf"
    writer.write(path)
    calls = stub(monkeypatch, json_bytes(payload(region("Visible synthetic region"))))

    executor, run_id, state = run_n1(tmp_path, path, options(render_dpi=72))
    assert state["status"] == "succeeded", state.get("error_code")
    assert len(calls) == 1
    assert rendered_image(calls[0]) == (
        (crop_pixels[2] - crop_pixels[0], crop_pixels[3] - crop_pixels[1]), (30, 140, 200),
    )
    prepared, = capture_values(executor, state, "ocr-preparation")
    raster = prepared["renderer"]
    assert raster["full_page_pixels"] == page_pixels
    assert raster["region"]["pixel_crop"] == crop_pixels
    unit, = units(executor, run_id)
    assert not unit["coverage"]["unread_objects"]
    native_image, transcription = unit["blocks"]
    assert native_image["kind"] == "image" and transcription["text"] == "Visible synthetic region"
    assert native_image["bbox"] == transcription["bbox"] == raster["region"]["bbox"]


@pytest.mark.parametrize(("media", "crop"), [
    ((float("nan"), 0, 300, 220), (10, 20, 250, 200)),
    ((0, 0, 300, 220), (float("nan"), 20, 250, 200)),
    ((0, 0, 300, 220), (10, 20, float("inf"), 200)),
    ((100, 0, 100, 220), (10, 20, 250, 200)),
    ((0, 0, 300, 220), (250, 90, 10, 90)),
    ((0, 0, 300, 220), (350, 200, 320, 20)),
    ((0, 0, 300, 220), (350, 200, 300, 20)),
])
def test_pdf_rejects_invalid_visible_bounds(media, crop):
    page = SimpleNamespace(page_obj=SimpleNamespace(mediabox=media, cropbox=crop),
                           rotation=0, mediabox=(0, 0, 300, 220))
    with pytest.raises(ValueError, match="invalid visible page bounds"):
        pdf_visible_bounds(page)


@pytest.mark.parametrize("rotation", [90, 180, 270])
def test_rotated_native_text_preserves_line_and_glyph_order(tmp_path, rotation):
    path = tmp_path / "rotated-text.pdf"
    baseline = native_pdf(tmp_path / "native.pdf", [text("ABC DEF", 30, 180) + text("GHI JKL", 30, 140)])
    writer = PdfWriter(clone_from=baseline)
    writer.pages[0].rotate(rotation)
    writer.write(path)
    parsed = read_documents(Context(), [source(path)], {})
    first, second = parsed["documents"][0]["units"][0]["blocks"]
    assert [first["text"], second["text"]] == ["ABC DEF", "GHI JKL"]
    assert all(block["origin"] == "native" and block["bbox"] for block in (first, second))


def test_cross_page_native_table_retains_merge_and_open_continuation_cell(tmp_path):
    page_one = (
        "30 70 m 270 70 l S\n30 110 m 270 110 l S\n30 150 m 270 150 l S\n"
        "30 70 m 30 150 l S\n150 70 m 150 110 l S\n270 70 m 270 150 l S\n"
        + text("Merged heading", 45, 125) + text("First", 45, 85) + text("10", 165, 85)
    )
    page_two = (
        "30 70 m 270 70 l S\n30 110 m 270 110 l S\n30 150 m 150 150 l S\n"
        "30 70 m 30 150 l S\n150 70 m 150 150 l S\n270 70 m 270 150 l S\n"
        + text("Second", 45, 125) + text("20", 165, 125) + text("Third", 45, 85) + text("30", 165, 85)
    )
    path = native_pdf(tmp_path / "table-pages.pdf", [page_one, page_two, ""])
    parsed = read_documents(Context(), [source(path)], {})
    first, second, blank = parsed["documents"][0]["units"]
    table, = first["blocks"]
    continuation, = second["blocks"]
    assert table["rows"] == [["Merged heading", ""], ["First", "10"]]
    assert table["merges"] == [{"row": 0, "column": 0, "row_span": 1, "col_span": 2}]
    assert continuation["rows"] == [["Second", "20"], ["Third", "30"]]
    assert any(item["kind"] == "native_pdf_table_open_border_cell" for item in second["coverage"]["transformations"])
    assert first["page"] == 1 and second["page"] == 2
    assert blank["coverage"]["status"] == "empty" and blank["blocks"] == []


def test_rotated_table_uses_whole_page_layout_without_transposed_native_grid(tmp_path, monkeypatch):
    commands = ("30 70 m 270 70 l S\n30 150 m 270 150 l S\n"
                "30 70 m 30 150 l S\n150 70 m 150 150 l S\n270 70 m 270 150 l S\n"
                + text("Label", 45, 125) + text("Value", 165, 125))
    baseline = native_pdf(tmp_path / "table.pdf", [commands])
    path = tmp_path / "rotated-table.pdf"
    writer = PdfWriter(clone_from=baseline)
    writer.pages[0].rotate(90)
    writer.write(path)
    calls = stub(monkeypatch, json_bytes(payload(region("<table><tr><th>Label</th><th>Value</th></tr></table>", "table"))))

    executor, run_id, state = run_n1(tmp_path, path)
    assert state["status"] == "succeeded", state.get("error_code")
    assert len(calls) == 1
    prepared, = capture_values(executor, state, "ocr-preparation")
    assert prepared["identity"]["object_kind"] == "pdf_page"
    unit, = units(executor, run_id)
    block, = unit["blocks"]
    assert block["rows"] == [["Label", "Value"]] and block["origin"] == "ocr"
    assert unit["coverage"]["transformations"][0]["kind"] == "native_pdf_rotated_grid_requires_ocr"


def add_docx_picture(paragraph, data, media_type, extension):
    buffer = io.BytesIO()
    Image.new("RGB", (16, 12), (15, 90, 160)).save(buffer, format="PNG")
    drawing = paragraph.add_run().add_picture(io.BytesIO(buffer.getvalue()), width=Inches(1))
    part = Part(PackURI(f"/word/media/synthetic.{extension}"), media_type, data)
    rid = paragraph.part.relate_to(part, RELATIONSHIP_TYPE.IMAGE)
    next(drawing._inline.iter(qn("a:blip"))).set(qn("r:embed"), rid)


def image_bytes(fmt, *, animated=False):
    stream = io.BytesIO()
    image = Image.new("RGB", (16, 12), (15, 90, 160))
    extra = {"save_all": True, "append_images": [Image.new("RGB", image.size, "white")]} if animated else {}
    if fmt == "WEBP":
        extra["lossless"] = True
    image.save(stream, format=fmt, **extra)
    return stream.getvalue()


def test_docx_nested_images_comments_bookmark_and_page_chrome_use_original_parts(tmp_path, monkeypatch):
    document = Document()
    paragraph = document.add_paragraph()
    bookmark = OxmlElement("w:bookmarkStart")
    bookmark.set(qn("w:id"), "4")
    bookmark.set(qn("w:name"), "TenderAnchor")
    paragraph._p.append(bookmark)
    run = paragraph.add_run("Body text")
    closing = OxmlElement("w:bookmarkEnd")
    closing.set(qn("w:id"), "4")
    paragraph._p.append(closing)
    comment = document.add_comment(run, "Separate comment", author="Tester")
    add_docx_picture(comment.paragraphs[0], image_bytes("GIF"), "image/gif", "gif")
    outer_cell = document.add_table(rows=1, cols=1).cell(0, 0)
    outer_cell.text = "Before nested"
    nested_cell = outer_cell.add_table(rows=1, cols=1).cell(0, 0)
    nested_cell.text = "Nested table cell"
    add_docx_picture(nested_cell.paragraphs[0], image_bytes("WEBP"), "image/webp", "webp")
    outer_cell.paragraphs[-1].text = "After nested"
    section = document.sections[0]
    for part in (section.header, section.footer):
        part.paragraphs[0].add_run().add_picture(io.BytesIO(image_bytes("PNG")), width=Inches(1))
    path = tmp_path / "parts.docx"
    document.save(path)
    calls = stub(monkeypatch, json_bytes(payload(region("Image transcription"))))

    executor, run_id, state = run_n1(tmp_path, path)
    assert state["status"] == "succeeded", state.get("error_code")
    assert [rendered_image(call) for call in calls] == [((16, 12), (15, 90, 160))] * 4
    blocks = [block for unit in units(executor, run_id) for block in unit["blocks"]]
    table, = [block for block in blocks if block["kind"] == "table"]
    assert table["rows"] == [["Before nested\nNested table cell\nAfter nested"]]
    assert [block["text"] for block in blocks if block["kind"] == "paragraph" and block["origin"] == "native"] == [
        "Body text", "Separate comment",
    ]
    images = [block for block in blocks if block["kind"] == "image"]
    assert [block["locator"] for block in images] == [
        "word/document.xml/body/block[1]/row[0]/cell[0]/nested-table[0]/row[0]/cell[0]/paragraph[0]/image[0]",
        "word/comments.xml/note[0]/block[0]/image[0]",
        "word/footer1.xml/block[0]/image[0]",
        "word/header1.xml/block[0]/image[0]",
    ]
    prepared = capture_values(executor, state, "ocr-preparation")
    assert [item["identity"]["embedded_image_sha256"] for item in prepared] == [item["image_ref"]["sha256"] for item in images]


@pytest.mark.parametrize("revision", ["ins", "del"])
def test_unresolved_docx_revision_is_visible_and_stops_n1(tmp_path, monkeypatch, revision):
    document = Document()
    paragraph = document.add_paragraph("Existing text")
    change = OxmlElement(f"w:{revision}")
    run = OxmlElement("w:r")
    change_text = OxmlElement("w:t" if revision == "ins" else "w:delText")
    change_text.text = "Unaccepted edit"
    run.append(change_text)
    change.append(run)
    paragraph._p.append(change)
    path = tmp_path / "revision.docx"
    document.save(path)
    calls = stub(monkeypatch, b"")

    executor, _, state = run_n1(tmp_path, path)
    assert state["status"] == "failed" and state["error_code"] == "READING_INCOMPLETE"
    ledger, = capture_values(executor, state, "reading-coverage")
    assert ledger["coverage"]["required_unresolved_units"][0]["error_code"] == "DOCX_OBJECT_UNSUPPORTED"
    unit, = ledger["documents"][0]["units"]
    assert unit["coverage"]["unread_objects"] == [f"word/document.xml/body/block[0]/{revision}"]
    assert unit["coverage"]["native_text_chars"] == len("Existing text")
    assert calls == []


@pytest.mark.parametrize("ext", ["wmf", "emf", "gif", "webp"])
def test_docx_vector_and_multiframe_media_cannot_silently_choose_a_frame(tmp_path, monkeypatch, ext):
    if ext == "wmf":
        data = struct.pack("<IHhhhhHIH", 0x9AC6CDD7, 0, 0, 0, 16, 12, 72, 0, 0)
        data += b"\x01\x00\t\x00" + bytes(18)
    elif ext == "emf":
        data = struct.pack("<II8i4s", 1, 88, 0, 0, 16, 12, 0, 0, 1600, 1200, b" EMF") + bytes(44)
    else:
        data = image_bytes(ext.upper(), animated=True)
    document = Document()
    add_docx_picture(document.add_paragraph("Photo appendix"), data, f"image/{ext}", ext)
    path = tmp_path / f"{ext}.docx"
    document.save(path)
    calls = stub(monkeypatch, b"")

    executor, _, state = run_n1(tmp_path, path)
    assert state["status"] == "failed" and state["error_code"] == "OCR_DOCX_IMAGE_FORMAT_UNSUPPORTED"
    ledger, = capture_values(executor, state, "reading-coverage")
    unit, = ledger["documents"][0]["units"]
    assert unit["coverage"]["unread_objects"] == ["word/document.xml/body/block[0]/image[0]"]
    assert calls == []


def test_layout_ocr_preserves_subtitle_formula_and_merged_table_without_stamp_text(tmp_path, monkeypatch):
    path = scan_pdf(tmp_path / "rich-layout.pdf")
    raw = (region("报价计算", "sub_title", (10, 10, 900, 70))
           + region("P = A × B", "equation", (10, 80, 900, 140))
           + region('<table><tr><th colspan="2">合并题头</th></tr><tr><td rowspan="2">项目</td><td>10</td></tr>'
                    '<tr><td>20</td></tr></table>', "table", (10, 200, 650, 850))
           + region("", "image", (720, 700, 940, 950)))
    calls = stub(monkeypatch, json_bytes(payload(raw)))

    executor, run_id, state = run_n1(tmp_path, path)
    assert state["status"] == "succeeded", state.get("error_code")
    assert len(calls) == 1
    first, second, table = units(executor, run_id)[0]["blocks"]
    assert [first["text"], second["text"]] == ["报价计算", "P = A × B"]
    assert table["rows"] == [["合并题头", ""], ["项目", "10"], ["", "20"]]
    assert table["header_rows"] == [0]
    assert table["merges"] == [{"row": 0, "column": 0, "row_span": 1, "col_span": 2},
                               {"row": 1, "column": 0, "row_span": 2, "col_span": 1}]


@pytest.mark.parametrize(("raw", "code"), [
    (b"", "OCR_RESPONSE_NOT_JSON"),
    (json_bytes(payload("")), "OCR_BLANK_UNCONFIRMED"),
    (json_bytes(payload(region("", "image"))), "OCR_IMAGE_ONLY_UNCONFIRMED"),
    (json_bytes(payload("<｜ref｜>")), "OCR_MARKUP_INVALID"),
    (json_bytes(payload(region("A"), "length")), "OCR_OUTPUT_INCOMPLETE"),
    (json_bytes(payload(region("A" * 100_001))), "OCR_TEXT_LIMIT"),
])
def test_unread_whole_raster_page_stays_hard_in_production(tmp_path, monkeypatch, raw, code):
    path = _pdf_with_images(tmp_path / "composite.pdf", [(300, 220, 0, 0), (30, 20, 60, 40)])
    calls = stub(monkeypatch, raw)
    executor, _, state = run_n1(tmp_path, path)
    assert state["status"] == "failed" and state["error_code"] == code
    assert len(calls) == 1
    ledger, = capture_values(executor, state, "reading-coverage")
    unit, = ledger["documents"][0]["units"]
    assert unit["coverage"]["status"] == "failed" and "pdf/page[1]" in unit["coverage"]["unread_objects"]
    assert unit["coverage"]["origin"] == "native" and unit["coverage"]["image_count"] == 2
    assert unit["coverage"]["native_text_chars"] == 0 and unit["coverage"]["warnings"] == ["LOW_NATIVE_TEXT_WITH_IMAGES"]
    captured, = capture_values(executor, state, "response-")
    assert executor.store.read_bytes(captured["raw_response_ref"]) == raw


@pytest.mark.parametrize("scan", [False, True])
def test_all_white_pdf_page_has_frozen_blank_proof_and_no_transport(tmp_path, monkeypatch, scan):
    if scan:
        baseline = _pdf_with_images(tmp_path / "synthetic.pdf", [(300, 220, 0, 0)])
        writer = PdfWriter(clone_from=baseline)
        writer.pages[0]["/Resources"]["/XObject"]["/Im1"].set_data(bytes([255]) * 16 * 16 * 3)
        path = tmp_path / "white.pdf"
        writer.write(path)
    else:
        path = native_pdf(tmp_path / "white.pdf", ["1 1 1 rg 0 0 300 220 re f"])
    calls = stub(monkeypatch, b"")

    executor, run_id, state = run_n1(tmp_path, path)
    assert state["status"] == "succeeded", state.get("error_code")
    unit, = units(executor, run_id)
    assert unit["coverage"]["status"] == "empty" and not unit["coverage"]["unread_objects"]
    assert not any(block["origin"] == "ocr" for block in unit["blocks"])
    assert unit["coverage"]["transformations"][0]["kind"] == "pdf_renderer_confirmed_blank"
    proof, = capture_values(executor, state, "ocr-blank-render-confirmed")
    assert proof["identity"]["image_sha256"] == proof["image"]["sha256"]
    with Image.open(io.BytesIO(executor.store.read_bytes(proof["image"]))) as image:
        assert image.getextrema() == ((255, 255), (255, 255), (255, 255))
    assert not calls and not state.get("call_budget")


def test_local_pdf_image_warning_preserves_cropped_source_and_native_text(tmp_path, monkeypatch):
    baseline = native_pdf(tmp_path / "synthetic.pdf", ["IMAGE"])
    writer = PdfWriter(clone_from=baseline)
    page = writer.pages[0]
    page.cropbox = RectangleObject((95, 35, 290, 210))
    commands = text("Tender contact", 110, 180) + "q 35 0 0 22 200 100 cm /Im1 Do Q"
    page["/Contents"].set_data(commands.encode("ascii"))
    path = tmp_path / "cropped-local-image.pdf"
    writer.write(path)
    raw = json_bytes(payload("<｜ref｜>"))
    calls = stub(monkeypatch, raw)

    executor, run_id, state = run_n1(tmp_path, path)
    assert state["status"] == "succeeded" and len(calls) == 1
    unit, = units(executor, run_id)
    native, image = unit["blocks"]
    assert native["text"] == "Tender contact" and image["kind"] == "image"
    assert all(block["origin"] == "native" for block in unit["blocks"])
    assert any(warning == "LOCAL_IMAGE_OCR_UNCONFIRMED:pdf/page[1]/image[0]:OCR_MARKUP_INVALID"
               for warning in unit["coverage"]["warnings"])
    captured, = capture_values(executor, state, "response-")
    assert executor.store.read_bytes(captured["raw_response_ref"]) == raw


@pytest.mark.parametrize("location", ["standalone", "body", "table", "header", "footer"])
@pytest.mark.parametrize(("provider_response", "expected"), [
    (payload("<｜ref｜>"), "OCR_MARKUP_INVALID"),
    (payload(region("", "image")), "OCR_IMAGE_ONLY_UNCONFIRMED"),
    (payload(region("500 mm"), "length"), "OCR_OUTPUT_INCOMPLETE"),
])
def test_small_unreviewed_docx_image_remains_unread(tmp_path, monkeypatch, location, provider_response, expected):
    document = Document()
    if location == "header":
        paragraph = document.sections[0].header.paragraphs[0]
    elif location == "footer":
        paragraph = document.sections[0].footer.paragraphs[0]
    elif location == "table":
        paragraph = document.add_table(rows=1, cols=1).cell(0, 0).paragraphs[0]
        paragraph.add_run("Nearby native table text")
    else:
        paragraph = document.add_paragraph("Nearby native requirement" if location == "body" else "")
    paragraph.add_run().add_picture(io.BytesIO(image_bytes("PNG")), width=Inches(1))
    path = tmp_path / "local-image.docx"
    document.save(path)
    calls = stub(monkeypatch, json_bytes(provider_response))

    executor, _, state = run_n1(tmp_path, path)
    assert len(calls) == 1
    assert state["status"] == "failed" and state["error_code"] == expected
    report, = capture_values(executor, state, "reading-coverage")
    assert not report["coverage"]["required_complete"]
    unit, = [row for row in report["documents"][0]["units"] if row["coverage"]["image_count"]]
    coverage = unit["coverage"]
    assert coverage["status"] == "failed" and coverage["unread_objects"]
    assert not any(item["kind"] == "ocr_local_image_degraded" for item in coverage["transformations"])


@pytest.mark.parametrize(("scenario", "code", "expected_calls"), [
    ("timeout", "OCR_TIMEOUT_OUTCOME_UNKNOWN", 1),
    ("budget", "PROVIDER_RUN_BUDGET_EXCEEDED", 1),
    ("credentials", "OCR_CREDENTIAL_MISSING", 0),
])
def test_default_ocr_timeout_budget_and_missing_credentials_stop_at_n1(tmp_path, monkeypatch, scenario, code, expected_calls):
    path = scan_pdf(tmp_path / "two-scans.pdf", pages=2)
    raw = (official.MaterialDeepSeekOCRFailure("MATERIAL_OCR_TIMEOUT_OUTCOME_UNKNOWN") if scenario == "timeout"
           else json_bytes(payload(region("First page"))))
    calls = stub(monkeypatch, raw)
    config = options(max_run_calls=1) if scenario == "budget" else options()
    if scenario == "credentials":
        monkeypatch.delenv("COMPANY_BID_DEEPSEEK_API_KEY")
    executor, run_id, state = run_n1(tmp_path, path, config)

    assert state["status"] == "failed" and state["error_code"] == code
    assert len(calls) == expected_calls
    before = call_budget_summary(state.get("call_budget", {}))
    assert before["reservation_count"] == expected_calls
    ledger, = capture_values(executor, state, "reading-coverage")
    assert not ledger["coverage"]["required_complete"]
    if scenario == "timeout":
        resumed = executor.resume(run_id)
        assert resumed["error_code"] == "OCR_PURCHASE_ALREADY_RESERVED" and len(calls) == 1


def test_native_pdf_vector_diagram_page_image_only_ocr_degrades_for_human_check(tmp_path, monkeypatch):
    # A native PDF page with page-number/caption text plus a vector-annotated screenshot
    # triggers full-page OCR (`pdf/page[1]/vector-content`). When official OCR confirms
    # only non-text image regions, automatic runs degrade with an explicit human check
    # rather than aborting the whole tender, while 0-text raster pages stay hard-stop.
    from company_bid.format_review import ocr_review_findings

    baseline = native_pdf(tmp_path / "vector-diagram.pdf", ["IMAGE"])
    writer = PdfWriter(clone_from=baseline)
    page = writer.pages[0]
    commands = (
        text("44", 145, 20)
        + " q 220 0 0 150 40 45 cm /Im1 Do Q"
        + " 1 0 0 RG 2 w 50 100 m 80 120 180 120 220 100 c S"
    )
    page["/Contents"].set_data(commands.encode("ascii"))
    path = tmp_path / "vector-diagram-native.pdf"
    writer.write(path)
    raw = json_bytes(payload(region("", "image")))
    calls = stub(monkeypatch, raw)

    executor, run_id, state = run_n1(tmp_path, path)
    assert state["status"] == "succeeded", state.get("error_code")
    assert len(calls) == 1
    unit, = units(executor, run_id)
    assert unit["coverage"]["status"] == "read"
    assert not unit["coverage"]["unread_objects"]
    assert unit["coverage"]["error_code"] is None
    assert "PAGE_OCR_NON_TEXT_UNCONFIRMED:pdf/page[1]/vector-content:OCR_IMAGE_ONLY_UNCONFIRMED" in unit["coverage"]["warnings"]
    assert any(
        t.get("kind") == "ocr_page_non_text_degraded"
        and t.get("locator") == "pdf/page[1]/vector-content"
        and t.get("disposition") == "needs_human_source_check"
        for t in unit["coverage"]["transformations"]
    )
    findings = ocr_review_findings(executor.output(run_id)["documents"], offset=0)
    assert len(findings) == 1
    assert findings[0]["ocr_review"]["page"] == 1
    assert findings[0]["ocr_review"]["non_text_page_count"] == 1


def test_native_pdf_large_screenshot_region_image_only_ocr_degrades_for_human_check(tmp_path, monkeypatch):
    baseline = native_pdf(tmp_path / "large-shot.pdf", ["IMAGE"])
    writer = PdfWriter(clone_from=baseline)
    page = writer.pages[0]
    commands = text("44", 145, 20) + " q 240 0 0 170 30 35 cm /Im1 Do Q"
    page["/Contents"].set_data(commands.encode("ascii"))
    path = tmp_path / "large-shot-native.pdf"
    writer.write(path)
    calls = stub(monkeypatch, json_bytes(payload(region("", "image"))))

    executor, run_id, state = run_n1(tmp_path, path)
    assert state["status"] == "succeeded", state.get("error_code")
    assert len(calls) == 1
    unit, = units(executor, run_id)
    assert unit["coverage"]["status"] == "read"
    assert not unit["coverage"]["unread_objects"]
    assert "LOCAL_IMAGE_OCR_UNCONFIRMED:pdf/page[1]/image[0]:OCR_IMAGE_ONLY_UNCONFIRMED" in unit["coverage"]["warnings"]
