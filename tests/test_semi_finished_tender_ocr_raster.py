"""Keep the frozen default tender OCR raster and fingerprint stable."""

from contextlib import closing
from hashlib import sha256
from io import BytesIO

from PIL import Image, ImageDraw
import pypdfium2
import pytest
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from company_bid.material_deepseek_ocr import MaterialDeepSeekOCRFailure
from company_bid.platform import tender_ocr
from company_bid.provider import ProviderFailure
from company_bid.storage import digest


@pytest.fixture
def scans():
    output = BytesIO()
    canvas = Canvas(output, pagesize=(160, 240))
    with Image.new("RGB", (60, 100), "white") as original:
        draw = ImageDraw.Draw(original)
        draw.rectangle((0, 0, 19, 67), fill="maroon")
        draw.rectangle((25, 47, 59, 99), fill="navy")
        for number in range(3):
            canvas.drawImage(ImageReader(original), 10 + 5 * number, 20, 130, 190)
            canvas.showPage()
    canvas.save()
    return output.getvalue()


def test_each_layout_policy_matches_its_frozen_serialization():
    # v1/v2 were recorded at 68d15d3c with the repository's pinned runtime.
    v2 = tender_ocr.ocr_configuration(version=2)
    assert digest(v2) == "5d18eb79dc0add1630145cb7c76a4b0bbeeaee6d1ce063e427665b077ced3b14"
    assert v2["engine_fingerprint_sha256"] == "d293eaaf6e12f886c8b0acd74f7728a83938f8086cc28ee1a9d925cc110e50cf"
    old = tender_ocr.ocr_configuration(legacy=True)
    assert digest(old) == "d3fbb81a67df9c8e6e4dc66980fa46b5da41d0562da8e804686684753d8a7578"
    v3 = tender_ocr.ocr_configuration(version=3)
    assert digest(v3) == "22733b60c50956174be0b1e84df49e0cb078cc4c6eff5159ff426d09f92024b0"
    assert v3["engine_fingerprint_sha256"] == "0320e157bf4daeb06325d3aac587c9a0e27dfaebd969d2c8adfde607907f5fb6"
    assert tender_ocr.ocr_config_version(v3) == 3
    v4 = tender_ocr.ocr_configuration(version=4)
    assert v4["engine_fingerprint_sha256"] != v3["engine_fingerprint_sha256"]
    assert tender_ocr.ocr_config_version(v4) == 4
    v5 = tender_ocr.ocr_configuration()
    assert v5 == tender_ocr.ocr_configuration(version=5)
    assert v5["engine_fingerprint_sha256"] != v4["engine_fingerprint_sha256"]
    assert tender_ocr.ocr_config_version(v5) == 5


def test_text_recognition_has_its_own_fingerprint_without_the_layout_policy():
    text = tender_ocr.ocr_configuration(purpose="text_recognition")
    default = tender_ocr.ocr_configuration()
    assert text["adapter"]["purpose"] == text["adapter"]["expected_engine_fingerprint"]["purpose"] == "text_recognition"
    assert text["engine_fingerprint_sha256"] != default["engine_fingerprint_sha256"]
    for version in (1, 2, 3, 4, 5):
        assert text == tender_ocr.ocr_configuration(version=version, purpose="text_recognition")
    with pytest.raises(MaterialDeepSeekOCRFailure, match="MATERIAL_OCR_PURPOSE_INVALID"):
        tender_ocr.ocr_configuration(purpose="unknown")


def test_zero_rotation_keeps_prior_pdfium_png_bytes(scans):
    old = BytesIO()
    with pypdfium2.PdfDocument(scans) as pdf, closing(pdf[0]) as page:
        # A small page encodes on the first 200-DPI attempt of the frozen renderer.
        with closing(page.render(scale=200 / 72, rev_byteorder=True)) as bitmap, bitmap.to_pil() as image:
            image.save(old, format="PNG")
        assert tender_ocr.render_png(page) == tender_ocr.render_png(page, rotate_cw=0) == old.getvalue()


@pytest.mark.parametrize("angle", [90, 180, 270])
def test_rotation_is_clockwise_and_matches_only_the_selected_physical_page(scans, angle):
    with tender_ocr.pdf_pages(scans, lambda: None, render=True) as (total, iterator):
        originals = [page.png for page in iterator]
    with tender_ocr.pdf_pages(scans, lambda: None, render={1, 2}, rotations={2: angle}) as (_, iterator):
        first, second, third = list(iterator)

    assert total == 3 and first.png == originals[0] and third.png is None
    assert second.png != originals[1]
    with Image.open(BytesIO(originals[1])) as original, Image.open(BytesIO(second.png)) as rotated:
        with original.rotate(-angle, expand=True) as expected:
            assert rotated.size == expected.size
            assert sha256(rotated.tobytes()).digest() == sha256(expected.tobytes()).digest()


@pytest.mark.parametrize("rotations", [{1: 45}, {1: False}, {0: 90}, {4: 90}, {True: 90}, {"1": 90}])
def test_invalid_page_rotation_map_fails_before_reading(scans, rotations):
    with pytest.raises(ProviderFailure, match="SEMI_FINISHED_TENDER_OCR_ROTATION_INVALID"):
        with tender_ocr.pdf_pages(scans, lambda: None, render=True, rotations=rotations):
            pytest.fail("An invalid rotation map must be rejected before yielding pages.")
