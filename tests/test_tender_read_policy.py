import hashlib
import inspect
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT / "src", ROOT / "experiments"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from company_bid.platform import tender_ocr
from company_bid.provider import ProviderFailure
from deepseek_harness import knowledge


def _classify_page(text):
    image = SimpleNamespace(get_bounds=lambda: (0, 0, 500, 700))

    def get_objects(filter=None):
        return [image]

    return SimpleNamespace(
        get_textpage=lambda: SimpleNamespace(get_text_bounded=lambda: text, close=lambda: None),
        get_size=lambda: (600, 800),
        get_objects=get_objects,
    )


def _write_pdf(path, kinds):
    canvas = Canvas(str(path))
    image = ImageReader(Image.new("RGB", (8, 8), "white"))
    for kind in kinds:
        canvas.drawImage(image, 50, 100, 480, 640)
        if kind == "header":
            canvas.drawString(50, 720, "Header")
        elif kind == "number":
            canvas.drawString(285, 30, "2")
        canvas.showPage()
    canvas.save()


def test_classify_pdf_page_versions_and_keyword_only():
    signature = inspect.signature(tender_ocr._classify_pdf_page).parameters
    assert signature["reading_version"].kind is inspect.Parameter.KEYWORD_ONLY
    assert signature["reading_version"].default == tender_ocr.PDF_READING_POLICY_CURRENT

    sparse = _classify_page("Header")
    assert tender_ocr._classify_pdf_page(sparse) == ("Header", True, 0, False)
    assert tender_ocr._classify_pdf_page(
        sparse, reading_version=tender_ocr.PDF_READING_POLICY_LEGACY) == ("Header", False, 0, False)
    assert tender_ocr.pdf_page_reading(sparse) == ("Header", False)

    symbols = _classify_page("正文可读内容" * 20 + "\uf052\uf053")
    text, image_only, count, blank = tender_ocr._classify_pdf_page(symbols)
    assert (image_only, count, blank) == (False, 2, False)
    assert text.count("□[符号待核原图]") == 2
    assert tender_ocr._classify_pdf_page(
        symbols, reading_version=tender_ocr.PDF_READING_POLICY_LEGACY)[1:] == (True, 0, False)

    for raw in ("", "2"):
        page = _classify_page(raw)
        for version in (tender_ocr.PDF_READING_POLICY_CURRENT, tender_ocr.PDF_READING_POLICY_LEGACY):
            assert tender_ocr._classify_pdf_page(page, reading_version=version) == (raw, True, 0, False)
    assert tender_ocr.pdf_page_reading(_classify_page("2")) == ("2", True)

    with pytest.raises(ProviderFailure):
        tender_ocr._classify_pdf_page(sparse, reading_version="unknown")


def test_pdf_pages_default_and_legacy_versions(tmp_path):
    signature = inspect.signature(tender_ocr.pdf_pages).parameters
    assert signature["reading_version"].kind is inspect.Parameter.KEYWORD_ONLY
    assert signature["reading_version"].default == tender_ocr.PDF_READING_POLICY_CURRENT

    path = tmp_path / "synthetic.pdf"
    _write_pdf(path, ("header", "number"))
    with tender_ocr.pdf_pages(path, lambda: None, render=False) as (total, pages):
        current = list(pages)
    assert total == 2
    assert [page.image_only for page in current] == [True, True]

    with tender_ocr.pdf_pages(path, lambda: None, render=False,
                              reading_version=tender_ocr.PDF_READING_POLICY_LEGACY) as (total, pages):
        legacy = list(pages)
    assert [page.image_only for page in legacy] == [False, True]
    assert legacy[0].has_native_text and "Header" in legacy[0].native_text

    with pytest.raises(ProviderFailure):
        with tender_ocr.pdf_pages(path, lambda: None, render=False, reading_version="unknown"):
            pass


def test_knowledge_verify_tender_pdf_versioned_classification(tmp_path):
    assert knowledge._pdf_reading_policy({}) == tender_ocr.PDF_READING_POLICY_LEGACY
    assert knowledge._pdf_reading_policy(
        {"pdf_reading_policy": tender_ocr.PDF_READING_POLICY_CURRENT}
    ) == tender_ocr.PDF_READING_POLICY_CURRENT
    with pytest.raises(knowledge.EvidenceError):
        knowledge._pdf_reading_policy({"pdf_reading_policy": "unknown"})

    path = tmp_path / "header.pdf"
    _write_pdf(path, ("header",))
    data = path.read_bytes()
    row = {"source_id": "tender-main", "sha256": hashlib.sha256(data).hexdigest(), "role": "tender"}
    native = knowledge.verify_tender_pdf(row, data, {})
    assert len(native) == 1 and "Header" in native[0]
    with pytest.raises(knowledge.EvidenceError):
        knowledge.verify_tender_pdf(
            {**row, "pdf_reading_policy": tender_ocr.PDF_READING_POLICY_CURRENT}, data, {})
    with pytest.raises(knowledge.EvidenceError):
        knowledge.verify_tender_pdf({**row, "pdf_reading_policy": "future"}, data, {})

    number_path = tmp_path / "number.pdf"
    _write_pdf(number_path, ("number",))
    number_data = number_path.read_bytes()
    number_row = {"source_id": "tender-main", "sha256": hashlib.sha256(number_data).hexdigest(), "role": "tender"}
    with pytest.raises(knowledge.EvidenceError):
        knowledge.verify_tender_pdf(number_row, number_data, {})
