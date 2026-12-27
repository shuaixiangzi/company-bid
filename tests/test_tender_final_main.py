"""Verify the finally selected main tender is readable on its own pages."""

from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

from docx import Document
from PIL import Image, ImageDraw
import pytest
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from company_bid import material_deepseek_ocr as official
from company_bid.platform import tender_file_roles, tender_ocr

from test_semi_finished_runner import _manifest, _source
from test_semi_finished_tender_ocr import _forbid_network, _freeze, _reply, _scan_pdf


def _main_source(manifest, path):
    return next(row for row in manifest["sources"]
                if Path(row["path"]).resolve() == Path(path).resolve())


def _varied_image():
    image = Image.new("RGB", (240, 320), (210, 220, 230))
    ImageDraw.Draw(image).rectangle([0, 0, 120, 320], fill=(20, 40, 60))
    return image


def _empty_reply(*args, purpose, **kwargs):
    return _reply("", purpose)


def _ocr_error_captures(executor, result):
    return [
        executor.store.read_json(item["ref"])
        for node in result["nodes"]
        for attempt in node.get("attempts", [])
        for item in attempt.get("captures", [])
        if item["name"] == "semi-finished-tender-ocr-error"
    ]


@pytest.mark.parametrize("image", ["solid", "varied"])
def test_main_pdf_cannot_borrow_readable_attachment_pages(tmp_path, monkeypatch, image):
    main, annex = tmp_path / "main.pdf", tmp_path / "annex.pdf"
    picture = Image.new("RGB", (240, 320), (70, 190, 210)) if image == "solid" else _varied_image()
    canvas = Canvas(str(main))
    canvas.drawImage(ImageReader(picture), 50, 100, 480, 640)
    canvas.drawString(285, 30, "1")
    canvas.showPage()
    canvas.save()
    _scan_pdf(annex, native=True, scans=0)
    manifest = _manifest(tmp_path, main, [_source(annex, "tender-attachment")])
    main_row = _main_source(manifest, main)

    monkeypatch.setattr(official, "_transport", _forbid_network)
    executor, run = _freeze(tmp_path, manifest, _empty_reply)
    result = executor.execute(run)
    assert result["error_code"] == "SEMI_FINISHED_TENDER_OCR_FAILED"
    captures = _ocr_error_captures(executor, result)
    assert len(captures) == 1
    capture = captures[0]
    assert (capture["source_id"], capture["source_sha256"], capture["page"], capture["error_code"]) == (
        main_row["source_id"], main_row["sha256"], 1, tender_ocr.TEXT_UNREADABLE)


@pytest.mark.parametrize("case", ["varied", "extra_text", "vector_path"])
def test_unconfirmed_unread_main_page_stops_with_localized_capture(tmp_path, monkeypatch, case):
    main = tmp_path / "main.pdf"
    canvas = Canvas(str(main))
    canvas.drawString(50, 650, "Native tender deadline 15 March 2028")
    canvas.showPage()
    picture = _varied_image() if case == "varied" else Image.new("RGB", (240, 320), (70, 190, 210))
    canvas.drawImage(ImageReader(picture), 50, 100, 480, 640)
    canvas.drawString(285, 30, "2")
    if case == "extra_text":
        canvas.drawString(50, 720, "额外正文")
    if case == "vector_path":
        canvas.line(50, 60, 120, 60)
    canvas.showPage()
    canvas.save()
    manifest = _manifest(tmp_path, main)
    main_row = _main_source(manifest, main)

    monkeypatch.setattr(official, "_transport", _forbid_network)
    executor, run = _freeze(tmp_path, manifest, _empty_reply)
    result = executor.execute(run)
    assert result["error_code"] == "SEMI_FINISHED_TENDER_OCR_FAILED"
    captures = _ocr_error_captures(executor, result)
    assert len(captures) == 1
    capture = captures[0]
    assert (capture["source_id"], capture["source_sha256"], capture["page"], capture["error_code"]) == (
        main_row["source_id"], main_row["sha256"], 2, tender_ocr.TEXT_UNREADABLE)


def test_readable_main_with_solid_placeholder_unread_page_stays_pending(tmp_path, monkeypatch):
    main = tmp_path / "main.pdf"
    _scan_pdf(main, native=True, scans=1)
    manifest = _manifest(tmp_path, main)
    main_row = _main_source(manifest, main)

    monkeypatch.setattr(official, "_transport", _forbid_network)
    executor, run = _freeze(tmp_path, manifest, _empty_reply)
    state = executor.execute(run)
    assert state["status"] == "succeeded", state.get("error_code")
    data = executor.store.read_json(state["nodes"][0]["output_ref"])["data"]
    binding, summary = data["manifest"], data["stats"]
    assert summary["native_text_pages"] == 1 and summary["ocr_unread_pages"] == 1
    frozen = json.loads(Path(binding["path"]).read_bytes())
    with tender_ocr.pdf_pages(main, lambda: None, render={2}) as (_, pages):
        rendered_png = next(page.png for page in pages if page.number == 2)
    assert rendered_png is not None
    assert frozen["unread_ocr_pages"] == [{
        "source_id": main_row["source_id"], "source_sha256": main_row["sha256"], "page": 2,
        "rendered_png_sha256": sha256(rendered_png).hexdigest(),
        "reason": tender_ocr.TEXT_UNREADABLE,
    }]


@pytest.mark.parametrize("paragraph", [None, "", "   "])
def test_empty_docx_main_cannot_borrow_attachment_pages(tmp_path, paragraph):
    main, annex = tmp_path / "main.docx", tmp_path / "annex.pdf"
    document = Document()
    if paragraph is not None:
        document.add_paragraph(paragraph)
    document.save(main)
    _scan_pdf(annex, native=True, scans=0)
    manifest = _manifest(tmp_path, main, [_source(annex, "tender-attachment")])

    executor, run = _freeze(tmp_path, manifest)
    result = executor.execute(run)
    assert result["error_code"] == "SEMI_FINISHED_TENDER_NATIVE_TEXT_REQUIRED"


def test_classification_selected_unread_main_pdf_cannot_borrow_original_main(tmp_path, monkeypatch):
    original, selected = tmp_path / "original.pdf", tmp_path / "selected.pdf"
    _scan_pdf(original, native=True, scans=0)
    canvas = Canvas(str(selected))
    canvas.drawImage(ImageReader(_varied_image()), 50, 100, 480, 640)
    canvas.drawString(285, 30, "1")
    canvas.showPage()
    canvas.save()
    manifest = _manifest(tmp_path, original, [_source(selected, "tender-selected")])
    selected_row = _main_source(manifest, selected)

    def choose_selected(entries, **kwargs):
        return {
            "classification_source": "llm",
            "main_source_id": selected_row["source_id"],
            "file_roles": [{"source_id": selected_row["source_id"], "role": "tender"}],
            "excluded_source_ids": [],
        }

    monkeypatch.setattr(tender_file_roles, "classify_tender_bundle_roles", choose_selected)
    monkeypatch.setattr(official, "_transport", _forbid_network)
    executor, run = _freeze(tmp_path, manifest, _empty_reply)
    result = executor.execute(run)
    assert result["error_code"] == "SEMI_FINISHED_TENDER_OCR_FAILED"
    captures = _ocr_error_captures(executor, result)
    assert len(captures) == 1
    capture = captures[0]
    assert (capture["source_id"], capture["source_sha256"], capture["page"]) == (
        selected_row["source_id"], selected_row["sha256"], 1)


def test_sparse_native_header_with_large_image_is_ocr_only(tmp_path, monkeypatch):
    main = tmp_path / "main.pdf"
    canvas = Canvas(str(main))
    canvas.drawString(50, 650, "Native tender deadline 15 March 2028")
    canvas.showPage()
    canvas.drawImage(ImageReader(_varied_image()), 50, 100, 480, 640)
    canvas.drawString(285, 30, "2")
    canvas.drawString(50, 720, "Header 2")
    canvas.showPage()
    canvas.save()
    manifest = _manifest(tmp_path, main)

    def reply(*args, purpose, **kwargs):
        return _reply("扫描页识别正文", purpose)

    monkeypatch.setattr(official, "_transport", _forbid_network)
    executor, run = _freeze(tmp_path, manifest, reply)
    state = executor.execute(run)
    assert state["status"] == "succeeded", state.get("error_code")
    data = executor.store.read_json(state["nodes"][0]["output_ref"])["data"]
    summary = data["stats"]
    assert summary["native_text_pages"] == 1
    assert summary["ocr_read_pages"] == 1
    assert summary["unread_native_pages"] == 0
    frozen = json.loads(Path(data["manifest"]["path"]).read_bytes())
    scans = json.loads(Path(frozen["tender_ocr"]["path"]).read_bytes())
    assert [(row["page"], row["text"]) for row in scans] == [(2, "扫描页识别正文")]


def test_sufficient_native_text_with_large_image_remains_native(tmp_path, monkeypatch):
    main = tmp_path / "main.pdf"
    canvas = Canvas(str(main))
    canvas.drawString(40, 720, "Native tender deadline 15 March 2028 and submission address")
    canvas.drawImage(ImageReader(_varied_image()), 50, 100, 480, 640)
    canvas.showPage()
    canvas.save()
    manifest = _manifest(tmp_path, main)

    monkeypatch.setattr(official, "_transport", _forbid_network)
    executor, run = _freeze(tmp_path, manifest)
    state = executor.execute(run)
    assert state["status"] == "succeeded", state.get("error_code")
    data = executor.store.read_json(state["nodes"][0]["output_ref"])["data"]
    assert data["stats"]["native_text_pages"] == 1
    assert data["stats"]["ocr_read_pages"] == 0
    frozen = json.loads(Path(data["manifest"]["path"]).read_bytes())
    assert "tender_ocr" not in frozen


def test_native_symbol_text_with_large_image_is_not_demoted_to_scan():
    image = SimpleNamespace(get_bounds=lambda: (0, 0, 500, 700))
    page = SimpleNamespace(
        get_textpage=lambda: SimpleNamespace(
            get_text_bounded=lambda: "正文可读内容" * 20 + "\uf052\uf053", close=lambda: None),
        get_size=lambda: (600, 800),
        get_objects=lambda **_: iter((image,)),
    )
    text, image_only, symbol_count, blank = tender_ocr._classify_pdf_page(page)
    assert (image_only, symbol_count, blank) == (False, 2, False)
    assert text.count("□[符号待核原图]") == 2


def test_painted_unread_no_ocr_main_page_blocks_with_localized_capture(tmp_path, monkeypatch):
    main = tmp_path / "main.pdf"
    canvas = Canvas(str(main))
    canvas.drawString(50, 650, "Native tender deadline 15 March 2028")
    canvas.showPage()
    canvas.line(50, 60, 120, 60)
    canvas.showPage()
    canvas.save()
    manifest = _manifest(tmp_path, main)
    main_row = _main_source(manifest, main)

    monkeypatch.setattr(official, "_transport", _forbid_network)
    executor, run = _freeze(tmp_path, manifest, _empty_reply)
    result = executor.execute(run)
    assert result["error_code"] == "SEMI_FINISHED_TENDER_OCR_FAILED"
    captures = _ocr_error_captures(executor, result)
    assert len(captures) == 1
    capture = captures[0]
    assert (capture["source_id"], capture["source_sha256"], capture["page"], capture["error_code"]) == (
        main_row["source_id"], main_row["sha256"], 2, tender_ocr.TEXT_UNREADABLE)


def test_attachment_painted_unread_page_remains_without_blocking_main(tmp_path, monkeypatch):
    main, annex = tmp_path / "main.pdf", tmp_path / "annex.pdf"
    canvas = Canvas(str(main))
    canvas.drawString(50, 650, "Native tender deadline 15 March 2028")
    canvas.showPage()
    canvas.save()
    canvas = Canvas(str(annex))
    canvas.drawString(50, 650, "Attachment terms and conditions reference 2028")
    canvas.showPage()
    canvas.line(50, 60, 120, 60)
    canvas.showPage()
    canvas.save()
    manifest = _manifest(tmp_path, main, [_source(annex, "tender-attachment")])
    annex_row = _main_source(manifest, annex)

    monkeypatch.setattr(official, "_transport", _forbid_network)
    executor, run = _freeze(tmp_path, manifest, _empty_reply)
    state = executor.execute(run)
    assert state["status"] == "succeeded", state.get("error_code")
    data = executor.store.read_json(state["nodes"][0]["output_ref"])["data"]
    assert data["stats"]["unread_native_pages"] == 1
    frozen = json.loads(Path(data["manifest"]["path"]).read_bytes())
    assert [row["sha256"] for row in frozen["pdfs"]] == [annex_row["sha256"]]


def test_plain_scan_placeholder_rejects_oversized_source_image_before_decoding(monkeypatch):
    page = SimpleNamespace(close=lambda: None)

    class FakePdf:
        def __len__(self):
            return 1
        def __getitem__(self, index):
            return page
        def close(self):
            pass

    text_page = SimpleNamespace(get_text_bounded=lambda: "1", close=lambda: None)
    image = SimpleNamespace(
        type=tender_ocr.FPDF_PAGEOBJ_IMAGE,
        get_metadata=lambda: {"width": 40, "height": 30},
        get_bitmap=lambda **_: pytest.fail("oversized source image must not be decoded"),
    )
    page.get_textpage = lambda: text_page
    page.get_objects = lambda: iter((image,))
    monkeypatch.setattr(tender_ocr.pdfium, "PdfDocument", lambda _: FakePdf())
    monkeypatch.setattr(tender_ocr.official, "MAX_IMAGE_PIXELS", 1000)
    assert tender_ocr.is_plain_scan_placeholder("fixture.pdf", 1) is False
