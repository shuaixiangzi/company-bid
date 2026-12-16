"""Offline tests for short scanned tender routing and unread-body validation."""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
import pytest
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas as rl_canvas

import company_bid.platform.bid_proof_auditor as bpa
from company_bid.platform.tender_unpack import (
    FinalBidValidationError,
    _run_unpack_analysis_core,
    _tender_text_has_readable_chars,
)


def _image_png_bytes() -> bytes:
    img = Image.new("RGB", (160, 220), "white")
    ImageDraw.Draw(img).text((12, 12), "scanned", fill="black")
    img_buf = BytesIO()
    img.save(img_buf, format="PNG")
    return img_buf.getvalue()


def _image_only_pdf(pages: int) -> bytes:
    img_bytes = _image_png_bytes()
    buf = BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=A4)
    for _ in range(pages):
        c.drawImage(ImageReader(BytesIO(img_bytes)), 60, 260, width=420, height=320)
        c.showPage()
    c.save()
    return buf.getvalue()


def _header_image_pdf(header: str, pages: int = 1) -> bytes:
    img_bytes = _image_png_bytes()
    buf = BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=A4)
    for _ in range(pages):
        c.setFont("Helvetica", 12)
        c.drawString(72, 800, header)
        c.drawImage(ImageReader(BytesIO(img_bytes)), 60, 260, width=420, height=320)
        c.showPage()
    c.save()
    return buf.getvalue()


def _text_only_pdf(text: str, pages: int = 1) -> bytes:
    buf = BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=A4)
    for _ in range(pages):
        c.setFont("Helvetica", 12)
        c.drawString(72, 760, text)
        c.showPage()
    c.save()
    return buf.getvalue()


def _ok_ocr(raw: bytes, **kwargs):
    return {"status": "ok", "text": f"识别正文 {kwargs.get('label', '')}"}


@pytest.mark.parametrize("pages", [1, 2, 3])
def test_short_image_only_pdf_routes_to_explicit_ocr(pages: int):
    pdf = _image_only_pdf(pages)
    with (
        patch.object(bpa, "configured_archive_ocr_engine", return_value="intranet_paddle"),
        patch.object(bpa, "intranet_ocr_url", return_value="http://ocr.invalid"),
        patch.object(bpa, "ocr_image_bytes_intranet", side_effect=_ok_ocr) as ocr,
    ):
        text, meta = bpa._read_tender_text(pdf, f"scan{pages}.pdf", run_ocr=True)
    assert ocr.call_count == pages
    assert meta["pages"] == pages
    assert meta["ocr_pages"] == pages
    assert meta["ocr_attempted_pages"] == pages
    assert meta["ocr_status"] == "ok"
    assert meta["ocr_unread_pages"] == []
    assert f"[招标第{pages}页]" in text
    assert "识别正文" in text


def test_short_header_with_embedded_scan_image_always_triggers_ocr():
    pdf = _header_image_pdf("Tender header", pages=2)
    with (
        patch.object(bpa, "configured_archive_ocr_engine", return_value="intranet_paddle"),
        patch.object(bpa, "intranet_ocr_url", return_value="http://ocr.invalid"),
        patch.object(bpa, "ocr_image_bytes_intranet", side_effect=_ok_ocr) as ocr,
    ):
        text, meta = bpa._read_tender_text(pdf, "header_scan.pdf", run_ocr=True)
    assert ocr.call_count == 2
    assert meta["ocr_attempted_pages"] == 2
    assert meta["ocr_pages"] == 2
    assert meta["ocr_status"] == "ok"
    assert meta["ocr_unread_pages"] == []
    assert "识别正文" in text


def test_text_only_short_cover_does_not_trigger_ocr_or_unread_error():
    pdf = _text_only_pdf("Cover")
    with (
        patch.object(bpa, "configured_archive_ocr_engine", return_value="intranet_paddle"),
        patch.object(bpa, "intranet_ocr_url", return_value="http://ocr.invalid"),
        patch.object(bpa, "ocr_image_bytes_intranet", side_effect=AssertionError("must not call OCR")) as ocr,
    ):
        text, meta = bpa._read_tender_text(pdf, "cover.pdf", run_ocr=True)
    assert ocr.call_count == 0
    assert "Cover" in text
    assert meta["ocr_pages"] == 0
    assert meta["ocr_attempted_pages"] == 0
    assert meta["ocr_unread_pages"] == []
    assert meta["ocr_status"] == "not_needed"
    base = {
        "source_files": [{
            "filename": "cover.pdf",
            "role": "main",
            "pages": 1,
            "ocr_pages": 0,
            "ocr_attempted_pages": 0,
            "ocr_status": "not_needed",
            "ocr_reason": meta.get("ocr_reason") or "",
            "ocr_unread_pages": [],
            "ocr_failures": [],
        }],
        "_full_text": "",
        "_per_file_texts": [("cover.pdf", "main", text)],
    }
    with pytest.raises(AssertionError, match="LLM called"):
        _run_with_bundle(base, [("cover.pdf", pdf)])


def test_image_only_pdf_disabled_keeps_pages_and_reason():
    pdf = _image_only_pdf(2)
    with patch.object(bpa, "ocr_image_bytes_intranet", side_effect=AssertionError("must not call OCR")):
        text, meta = bpa._read_tender_text(pdf, "scan.pdf", run_ocr=False)
    assert text == ""
    assert meta["ocr_pages"] == 0
    assert meta["ocr_attempted_pages"] == 0
    assert meta["ocr_status"] == "not_needed"
    assert meta["ocr_reason"] == "ocr_disabled"
    assert meta["ocr_unread_pages"] == [1, 2]


def test_image_only_pdf_unconfigured_engine_reports_reason_without_cloud_fallback():
    pdf = _image_only_pdf(1)
    with (
        patch.object(bpa, "configured_archive_ocr_engine", return_value="intranet_paddle"),
        patch.object(bpa, "intranet_ocr_url", return_value=""),
        patch.object(bpa, "ocr_image_bytes_dashscope", side_effect=AssertionError("no cloud fallback")),
        patch.object(bpa, "ocr_image_bytes_deepseek_vision", side_effect=AssertionError("no cloud fallback")),
    ):
        text, meta = bpa._read_tender_text(pdf, "scan.pdf", run_ocr=True, ocr_transport=None)
    assert text == ""
    assert meta["ocr_status"] == "unconfigured"
    assert meta["ocr_reason"] == "ocr_engine_unconfigured"
    assert meta["ocr_unread_pages"] == [1]


def test_image_only_pdf_empty_ocr_text_recorded_as_unread_failure():
    pdf = _image_only_pdf(2)
    with (
        patch.object(bpa, "configured_archive_ocr_engine", return_value="intranet_paddle"),
        patch.object(bpa, "intranet_ocr_url", return_value="http://ocr.invalid"),
        patch.object(bpa, "ocr_image_bytes_intranet", return_value={"status": "ok", "text": "[招标第1页]\n"}) as ocr,
    ):
        text, meta = bpa._read_tender_text(pdf, "scan.pdf", run_ocr=True)
    assert ocr.call_count == 2
    assert text == ""
    assert meta["ocr_pages"] == 0
    assert meta["ocr_attempted_pages"] == 2
    assert meta["ocr_status"] == "attempted"
    assert meta["ocr_reason"] == "ocr_no_readable_text"
    assert meta["ocr_unread_pages"] == [1, 2]
    assert all(f["error_code"] == "OCR_EMPTY_TEXT" for f in meta["ocr_failures"])


@pytest.mark.parametrize(
    ("bad_res", "expected_code", "expected_reason"),
    [
        ({"status": "ok", "text": ""}, "OCR_EMPTY_TEXT", "OCR 未返回有效正文"),
        ({"status": "ok", "text": "第2页 / 共2页\n2"}, "OCR_EMPTY_TEXT", "OCR 未返回有效正文"),
        ({"status": "failed", "error_code": "OCR_FAILED"}, "OCR_FAILED", "OCR 识别失败"),
        ({"status": "unreachable", "error_code": "OCR_UNREACHABLE"}, "OCR_UNREACHABLE", "OCR 服务不可达"),
    ],
)
def test_partial_ocr_two_pages_never_ok_and_unpack_reports_page2(
    bad_res: dict, expected_code: str, expected_reason: str
):
    pdf = _image_only_pdf(2)
    with (
        patch.object(bpa, "configured_archive_ocr_engine", return_value="intranet_paddle"),
        patch.object(bpa, "intranet_ocr_url", return_value="http://ocr.invalid"),
        patch.object(bpa, "ocr_image_bytes_intranet", side_effect=[_ok_ocr(b"", label="p1"), bad_res]),
    ):
        text, meta = bpa._read_tender_text(pdf, "scan2.pdf", run_ocr=True)
    assert meta["ocr_pages"] == 1
    assert meta["ocr_attempted_pages"] == 2
    assert meta["ocr_status"] == "partial"
    assert meta["ocr_reason"] == "ocr_partial_unread"
    assert meta["ocr_unread_pages"] == [2]
    assert meta["ocr_failures"][0]["page"] == 2
    assert meta["ocr_failures"][0]["error_code"] == expected_code
    assert "识别正文" in text
    assert "[招标第2页]" not in text
    base = {
        "source_files": [{
            "filename": "scan2.pdf",
            "role": "main",
            "pages": 2,
            "ocr_pages": 1,
            "ocr_attempted_pages": 2,
            "ocr_status": meta["ocr_status"],
            "ocr_reason": meta["ocr_reason"],
            "ocr_unread_pages": meta["ocr_unread_pages"],
            "ocr_failures": meta["ocr_failures"],
        }],
        "_full_text": "",
        "_per_file_texts": [("scan2.pdf", "main", text)],
    }
    with pytest.raises(FinalBidValidationError) as exc:
        _run_with_bundle(base, [("scan2.pdf", pdf)])
    err = exc.value
    msg = str(err)
    assert "scan2.pdf" in msg
    assert "第2页" in msg
    assert expected_reason in msg
    assert "部分页面未识别到可读正文" in msg
    assert "ocr_partial_unread" not in msg
    assert expected_code not in msg
    assert err.ocr_reason == "ocr_partial_unread"
    assert err.error_code == expected_code
    assert err.error_codes == [expected_code]
    assert err.ocr_failures == meta["ocr_failures"]


def test_failed_ocr_pages_consume_budget_for_later_files():
    pdf1 = _image_only_pdf(2)
    pdf2 = _image_only_pdf(1)
    with (
        patch.object(bpa, "DEFAULT_MAX_TENDER_OCR_PAGES", 2),
        patch.object(bpa, "configured_archive_ocr_engine", return_value="intranet_paddle"),
        patch.object(bpa, "intranet_ocr_url", return_value="http://ocr.invalid"),
        patch.object(
            bpa,
            "ocr_image_bytes_intranet",
            return_value={"status": "failed", "error_code": "OCR_FAILED"},
        ) as ocr,
    ):
        base = bpa.extract_tender_bundle_criteria([("a.pdf", pdf1), ("b.pdf", pdf2)], run_ocr=True)
    assert ocr.call_count == 2
    sfs = base["source_files"]
    assert sfs[0]["ocr_attempted_pages"] == 2
    assert sfs[0]["ocr_pages"] == 0
    assert sfs[0]["pages"] == 2
    assert sfs[1]["ocr_attempted_pages"] == 0
    assert sfs[1]["ocr_pages"] == 0
    assert sfs[1]["ocr_status"] == "not_needed"


class _Progress:
    def finish_step(self, *args, **kwargs):
        pass

    def start_step(self, *args, **kwargs):
        pass

    def update_step(self, *args, **kwargs):
        pass


def _run_with_bundle(base: dict, prepared: list[tuple[str, bytes]]):
    with (
        patch("company_bid.platform.tender_unpack.extract_tender_bundle_criteria", return_value=base),
        patch("company_bid.platform.tender_unpack._enrich_unpack_with_llm", side_effect=AssertionError("LLM called")),
    ):
        return _run_unpack_analysis_core(
            object(),
            object(),
            prepared,
            [{"filename": n} for n, _ in prepared],
            run_ocr=False,
            progress=_Progress(),
        )


def test_unpack_raises_for_separator_only_main_before_llm():
    base = {
        "source_files": [{
            "filename": "main.pdf",
            "role": "main",
            "pages": 2,
            "ocr_status": "unconfigured",
            "ocr_reason": "ocr_engine_unconfigured",
            "ocr_unread_pages": [1, 2],
            "ocr_failures": [{"page": 1, "error_code": "OCR_UNCONFIGURED"}],
        }],
        "_full_text": "",
        "_per_file_texts": [("main.pdf", "main", "[招标第1页]\n[招标第2页]\n，。")],
    }
    with pytest.raises(FinalBidValidationError) as exc:
        _run_with_bundle(base, [("main.pdf", b"x")])
    err = exc.value
    msg = str(err)
    assert "main.pdf" in msg
    assert "第1页" in msg and "第2页" in msg
    assert "人工核实" in msg
    assert "OCR 引擎未配置" in msg
    assert "ocr_engine_unconfigured" not in msg
    assert "OCR_UNCONFIGURED" not in msg
    assert err.ocr_reason == "ocr_engine_unconfigured"
    assert err.error_code == "OCR_UNCONFIGURED"
    assert err.error_codes == ["OCR_UNCONFIGURED"]
    assert err.ocr_failures == [{"page": 1, "error_code": "OCR_UNCONFIGURED"}]


def test_unpack_raises_for_unreadable_attachment_after_readable_main():
    base = {
        "source_files": [
            {"filename": "main.pdf", "role": "main", "pages": 1, "ocr_unread_pages": []},
            {"filename": "attach.pdf", "role": "attachment", "pages": 1, "ocr_unread_pages": [1],
             "ocr_failures": [{"page": 1, "reason": "OCR 返回空文或仅含分隔符"}]},
        ],
        "_full_text": "[招标主文件：main.pdf]",
        "_per_file_texts": [
            ("main.pdf", "main", "[招标第1页]\n封面"),
            ("attach.pdf", "attachment", "[招标第1页]\n"),
        ],
    }
    with pytest.raises(FinalBidValidationError) as exc:
        _run_with_bundle(base, [("main.pdf", b"x"), ("attach.pdf", b"y")])
    err = exc.value
    msg = str(err)
    assert "attach.pdf" in msg
    assert "第1页" in msg
    assert "人工核实" in msg
    assert "OCR 返回空文或仅含分隔符" in msg
    assert err.error_code == ""
    assert err.error_codes == []
    assert err.ocr_failures == [{"page": 1, "reason": "OCR 返回空文或仅含分隔符"}]


def test_empty_tender_body_error_lists_first_four_pages_and_keeps_codes():
    failures = [
        {
            "page": p,
            "status": "empty",
            "error_code": "OCR_EMPTY_TEXT",
            "reason": "OCR 返回空文或仅含分隔符",
        }
        for p in range(1, 6)
    ]
    base = {
        "source_files": [{
            "filename": "main.pdf",
            "role": "main",
            "pages": 5,
            "ocr_status": "partial",
            "ocr_reason": "ocr_partial_unread",
            "ocr_unread_pages": [1, 2, 3, 4, 5],
            "ocr_failures": failures,
        }],
        "_full_text": "",
        "_per_file_texts": [("main.pdf", "main", "封面")],
    }
    with pytest.raises(FinalBidValidationError) as exc:
        _run_with_bundle(base, [("main.pdf", b"x")])
    err = exc.value
    msg = str(err)
    assert "第1页、第2页、第3页、第4页等共5页" in msg
    assert "第5页" not in msg
    assert "部分页面未识别到可读正文" in msg
    assert "OCR 未返回有效正文" in msg
    assert "ocr_partial_unread" not in msg
    assert "OCR_EMPTY_TEXT" not in msg
    assert "empty" not in msg
    assert err.ocr_reason == "ocr_partial_unread"
    assert err.error_code == "OCR_EMPTY_TEXT"
    assert err.error_codes == ["OCR_EMPTY_TEXT"]
    assert err.ocr_failures == failures


def test_readable_char_check_ignores_separators_but_keeps_low_text_cover():
    for text in (
        "[招标第1页]\n[招标附件：a.pdf]\n \n，。",
        "[招标主文件：a.pdf]\n第1页/共2页",
        "第 1 页 / 共 2 页",
        "共2页",
        "页码：1",
        "页数 1/2",
        "Page 1 of 2",
        "1/2",
        "12",
    ):
        assert not _tender_text_has_readable_chars(text)
        assert not bpa._tender_ocr_has_readable(text)
    assert _tender_text_has_readable_chars("[招标第1页]\n封面")
    assert _tender_text_has_readable_chars("[招标第1页]\nA")
    assert bpa._tender_ocr_has_readable("[招标第1页]\n封面")
    assert bpa._tender_ocr_has_readable("[招标第1页]\nA")


class _FakeVisionStore:
    def __init__(self, root: Path):
        self.root = root

    def resolve(self, rel: str) -> Path:
        return self.root / rel


def test_deepseek_vision_tender_bucket_uses_tender_prompt_and_isolated_cache(tmp_path):
    png = _image_png_bytes()
    store = _FakeVisionStore(tmp_path)
    prompts: list[str] = []

    def transport(url, key, payload, timeout):
        body = json.loads(payload.decode("utf-8"))
        prompt = "\n".join(
            str(part.get("text") or "")
            for part in body["messages"][0]["content"]
            if isinstance(part, dict) and part.get("type") == "text"
        )
        prompts.append(prompt)
        content = (
            "招标文件正文\n投标截止时间：2025年6月20日 14:30"
            if len(prompts) == 1
            else "投标证明证书正文"
        )
        resp = {
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30},
        }
        return 200, json.dumps(resp, ensure_ascii=False).encode("utf-8")

    with (
        patch.object(bpa, "_resolve_deepseek_credential", return_value="test-key"),
        patch.object(bpa, "admit"),
        patch.object(bpa, "finish"),
    ):
        tender_res = bpa.ocr_image_bytes_deepseek_vision(
            png, store=store, label="tender_p1.png", bucket_hint="tender", transport=transport
        )
        proof_res = bpa.ocr_image_bytes_deepseek_vision(
            png, store=store, label="proof.png", bucket_hint="", transport=transport
        )
    assert tender_res["status"] == "ok"
    assert proof_res["status"] == "ok"
    assert len(prompts) == 2
    assert bpa._DEEPSEEK_VISION_TENDER_PROMPT in prompts[0]
    assert "红色公章" not in prompts[0]
    assert "手写签名" not in prompts[0]
    assert bpa._DEEPSEEK_VISION_PROMPT in prompts[1]

    image_sha = sha256(bpa._normalize_image_to_png(png)[0]).hexdigest()
    tender_cache = (
        tmp_path / "standalone-audit-ocr" / "deepseek-vision-tender" / image_sha[:2] / f"{image_sha}.json"
    )
    proof_cache = (
        tmp_path / "standalone-audit-ocr" / "deepseek-vision" / image_sha[:2] / f"{image_sha}.json"
    )
    assert tender_cache.is_file()
    assert proof_cache.is_file()
    assert json.loads(tender_cache.read_text(encoding="utf-8"))["text"].startswith("招标文件正文")
    assert json.loads(proof_cache.read_text(encoding="utf-8"))["text"] == "投标证明证书正文"


def test_tender_pdf_vision_ocr_passes_tender_bucket_hint():
    pdf = _image_only_pdf(1)
    with (
        patch.object(bpa, "configured_archive_ocr_engine", return_value="deepseek"),
        patch.object(bpa, "deepseek_vision_status", return_value={"ok": True}),
        patch.object(
            bpa,
            "ocr_image_bytes_deepseek_vision",
            return_value={"status": "ok", "text": "招标正文 投标截止时间：2025年6月20日 14:30"},
        ) as ocr,
    ):
        text, meta = bpa._read_tender_text(pdf, "scan.pdf", run_ocr=True)
    assert ocr.call_count == 1
    assert ocr.call_args.kwargs.get("bucket_hint") == "tender"
    assert "招标正文" in text
    assert meta["ocr_engine"] == "deepseek"
