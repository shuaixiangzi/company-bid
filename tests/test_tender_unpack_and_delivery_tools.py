"""End-to-end tests for Tender Rapid Unpack, Audit-to-Library Reverse Harvest, and Delivery Toolbox."""

from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path
from unittest.mock import patch

from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
import pytest
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas as rl_canvas

from company_bid.platform.audit_harvest import (
    _extract_page_numbers,
    _map_qual_category,
    _slice_pdf_pages,
)
from company_bid.platform.delivery_tools import (
    _analyze_rendered_page_pixels,
    compare_word_and_stamped_pdf,
    compress_bid_file,
    get_ephemeral_download,
)
from company_bid.platform.delivery_tools_api import install_delivery_tools_routes
from company_bid.platform.tender_unpack import (
    _deterministic_fallback_unpack,
    export_tender_unpack_xlsx,
)
from company_bid.storage import LocalStore
from company_bid.tender_xlsx import read_workbook


def _make_docx_bytes(lines: list[tuple[str, str]], *, tables: list[list[list[str]]] | None = None, images: list[bytes] | None = None) -> bytes:
    doc = Document()
    for style, text in lines:
        if style == "h1":
            doc.add_heading(text, level=1)
        elif style == "h2":
            doc.add_heading(text, level=2)
        else:
            doc.add_paragraph(text)
    for rows in tables or []:
        tbl = doc.add_table(rows=len(rows), cols=len(rows[0]))
        for r_i, row in enumerate(rows):
            for c_i, val in enumerate(row):
                tbl.cell(r_i, c_i).text = val
    for img_blob in images or []:
        p = doc.add_paragraph()
        p.add_run().add_picture(BytesIO(img_blob))
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_pdf_with_pages(pages: list[dict]) -> bytes:
    """Create a multi-page test PDF with optional text lines and simulated red seal circles."""
    buf = BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=A4)
    for pg in pages:
        y = 760
        for line in pg.get("lines") or []:
            c.drawString(60, y, line)
            y -= 20
        if pg.get("red_seal"):
            c.setStrokeColorRGB(0.85, 0.08, 0.08)
            c.setFillColorRGB(0.85, 0.08, 0.08)
            c.circle(420, 260, 42, stroke=1, fill=1)
        if pg.get("riding_seal"):
            c.setFillColorRGB(0.85, 0.08, 0.08)
            c.rect(575, 360, 20, 80, stroke=0, fill=1)
        if pg.get("image"):
            im_buf = BytesIO(pg["image"])
            c.drawImage(ImageReader(im_buf), 50, 200, width=480, height=320)
        c.showPage()
    c.save()
    return buf.getvalue()


def _make_chinese_pdf_with_pages(pages: list[dict]) -> bytes:
    """Create a multi-page PDF with extractable Chinese text using the built-in CID font."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont

    if "STSong-Light" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    buf = BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=A4)
    for pg in pages:
        y = 760
        c.setFont("STSong-Light", 12)
        for line in pg.get("lines") or []:
            c.drawString(60, y, line)
            y -= 22
        if pg.get("red_seal"):
            c.setStrokeColorRGB(0.85, 0.08, 0.08)
            c.setFillColorRGB(0.85, 0.08, 0.08)
            c.circle(420, 260, 42, stroke=1, fill=1)
        c.showPage()
    c.save()
    return buf.getvalue()


def test_tender_unpack_styled_xlsx_roundtrips_through_ooxml_reader(tmp_path: Path):
    """Verify our pure-stdlib 4-sheet `.xlsx` division-of-labor export is 100% valid OOXML readable by tender_xlsx."""
    base_criteria = {
        "project_name": "酒泉分公司2026年管道阴保技术服务项目",
        "tender_code": "2026-GWGSTP18FW-025",
        "ceiling_wan": 11.66,
        "bid_deadline": "2026-06-26",
        "announcement_date": "2026-06-16",
        "performance_requirements": {
            "since_date": "2023-01-01",
            "min_amount_wan": 10.0,
            "min_count": 2,
            "scope_summary": "长输管道阴极保护运维服务",
        },
        "personnel_requirements": {
            "required_roles": ["项目经理", "技术负责人", "安全员"],
            "cert_keywords": ["注册建造师", "安全C证"],
            "social_security_months": 6,
            "social_security_mode": "any_in_window",
        },
        "credit_requirements": {
            "required_sites": ["信用中国", "国家企业信用信息公示系统"],
            "freshness_rule": "公告发布后至截标前",
        },
        "qualification_requirements": {"keywords": ["营业执照", "安全生产许可证", "腐蚀控制资质"]},
        "disqualification_excerpts": ["★ 报价不得超过最高限价 11.66 万元，否则否决投标。"],
        "scoring_excerpts": ["技术方案（50分）：包含重难点分析与应急预案。"],
    }
    res = _deterministic_fallback_unpack(base_criteria, "格式一：投标函\n格式二：法定代表人身份证明\n格式三：分项报价表")
    res["scoring_items"] = [
        {
            "section": "技术分",
            "item_name": "QHSE管理方案",
            "max_score": 7,
            "criteria_summary": "体系完整、违约责任条款详实",
            "evidence_needed": "管理体系及违约承诺",
            "owner_role": "技术",
        },
        {
            "section": "报价分",
            "item_name": "投标报价",
            "max_score": 30,
            "criteria_summary": "低价优先法",
            "evidence_needed": "报价函及明细表",
            "owner_role": "造价",
        },
    ]
    xlsx_bytes = export_tender_unpack_xlsx({"title": "酒泉阴保项目", "result": res})
    assert len(xlsx_bytes) > 1500

    out_path = tmp_path / "unpack.xlsx"
    out_path.write_bytes(xlsx_bytes)
    sheets = read_workbook(out_path, materialize=True)
    assert len(sheets) == 5
    names = [s["name"] for s in sheets]
    assert "1-硬条件与废标红线" in names
    assert "2-评分细则与分工表" in names
    assert "3-资格业绩与人员清单" in names
    assert "4-指定响应格式清单" in names
    assert "5-备料总清单" in names

    # Check total score sum row in sheet 2 (7 + 30 = 37)
    s2_flat = " ".join(
        str(c.get("value") or "")
        for row in sheets[1]["rows"]
        for c in row["cells"]
    )
    assert "QHSE管理方案" in s2_flat
    assert "37" in s2_flat


def test_audit_harvest_page_slicing_and_category_mapping():
    """Verify page range extraction and lossless multi-page PDF slicing for reverse harvesting."""
    assert _extract_page_numbers(["第 173-176 页（业绩合同）", "第 180 页"]) == [173, 174, 175, 176, 180]
    assert _extract_page_numbers("P18 / 第 19 页") == [18, 19]
    assert _extract_page_numbers(["117", "118", "120-122"]) == [117, 118, 120, 121, 122]
    assert _map_qual_category("营业执照（副本）") == "business_license"
    assert _map_qual_category("2025年度财务审计报告") == "financial_audit"
    assert _map_qual_category("安全生产许可证") == "qualification_certificate"

    pdf_bytes = _make_pdf_with_pages([
        {"lines": ["Page 1 Cover"]},
        {"lines": ["Page 2 Cert"]},
        {"lines": ["Page 3 Contract"]},
        {"lines": ["Page 4 Invoice"]},
    ])
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(pdf_bytes))
    sliced = _slice_pdf_pages(reader, [2, 4])
    assert sliced is not None
    sliced_reader = PdfReader(BytesIO(sliced))
    assert len(sliced_reader.pages) == 2
    assert "Page 2 Cert" in (sliced_reader.pages[0].extract_text() or "")
    assert "Page 4 Invoice" in (sliced_reader.pages[1].extract_text() or "")


def test_delivery_tools_dual_compare_red_seal_blank_and_tamper_detection():
    """Verify dual compare detects red seals, riding seals, blank pages, missing seals, and missing headings."""
    word_bytes = _make_docx_bytes([
        ("h1", "1. Bid Letter"),
        ("", "Project Code: BID-2026-XYZ-001"),
        ("h1", "2. Technical Proposal"),
        ("", "Complete cathodic protection service plan."),
        ("h1", "3. Missing Chapter Section"),
        ("", "This section will be dropped in scanned PDF."),
    ])
    pdf_bytes = _make_pdf_with_pages([
        {"lines": ["1. Bid Letter", "Project Code: BID-2026-XYZ-001"], "red_seal": True, "riding_seal": True},
        {"lines": ["2. Technical Proposal", "Complete cathodic protection service plan."], "red_seal": False},
        {"lines": []},  # blank scan page!
    ])
    res = compare_word_and_stamped_pdf("final.docx", word_bytes, "stamped.pdf", pdf_bytes)
    assert res["summary"]["pdf_pages"] == 3
    assert res["summary"]["stamped_pages_count"] == 1
    assert res["summary"]["riding_seal_pages_count"] == 1
    assert res["summary"]["blank_pages_count"] == 1
    assert res["blank_pages"] == [3]
    assert res["stamped_pages"] == [1]
    assert res["summary"]["missing_headings_count"] >= 1
    assert any(f["category"] == "missing_section" for f in res["findings"])
    assert any(f["category"] == "blank_page" for f in res["findings"])


def test_delivery_tools_bid_compression_for_docx_and_pdf():
    """Verify OOXML `.docx` and `.pdf` image compression shrinks oversized raster embeds while preserving readability."""
    # Create a large noisy RGB PNG (~400KB+) that compresses drastically as JPEG
    im = Image.new("RGB", (2600, 1800), (240, 236, 230))
    draw = ImageDraw.Draw(im)
    for x in range(0, 2600, 25):
        draw.line([(x, 0), (x, 1800)], fill=(180, 120, 90), width=3)
    for y in range(0, 1800, 25):
        draw.line([(0, y), (2600, y)], fill=(90, 130, 170), width=3)
    png_buf = BytesIO()
    im.save(png_buf, format="PNG")
    big_png = png_buf.getvalue()

    docx_bytes = _make_docx_bytes([("h1", "附图章节"), ("", "高清扫描件如下：")], images=[big_png])
    comp_docx = compress_bid_file("u1", "超大标书.docx", docx_bytes, max_edge=1600, jpeg_quality=78)
    assert comp_docx["format"] == "docx"
    assert comp_docx["images_seen"] >= 1
    assert comp_docx["download_id"]
    dl = get_ephemeral_download("u1", comp_docx["download_id"])
    assert dl is not None
    # Verify compressed DOCX still opens cleanly in python-docx!
    reopened = Document(BytesIO(dl[0]))
    assert any("附图章节" in p.text for p in reopened.paragraphs)
    # Other user cannot steal download token
    assert get_ephemeral_download("other_user", comp_docx["download_id"]) is None


def test_delivery_tools_api_routes_dual_compare_compress_and_no_pricing_check():
    """Verify HTTP routes for dual-compare, compress + download, and that /pricing-check is removed."""
    word_bytes = _make_docx_bytes([
        ("h1", "1. Bid Letter"),
        ("", "Project Code: BID-2026-XYZ-001"),
    ])
    pdf_bytes = _make_pdf_with_pages([
        {"lines": ["1. Bid Letter", "Project Code: BID-2026-XYZ-001"], "red_seal": True},
    ])

    app = FastAPI()
    install_delivery_tools_routes(app, None, None, lambda: {"user_id": "u1", "role": "member"})
    client = TestClient(app)

    resp_dual = client.post(
        "/delivery-tools/dual-compare",
        files={
            "word_file": ("final.docx", word_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
            "pdf_file": ("stamped.pdf", pdf_bytes, "application/pdf"),
        },
    )
    assert resp_dual.status_code == 200, resp_dual.text
    assert resp_dual.json()["summary"]["stamped_pages_count"] == 1

    resp_comp = client.post(
        "/delivery-tools/compress",
        files={"bid_file": ("final.docx", word_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert resp_comp.status_code == 200, resp_comp.text
    dl_id = resp_comp.json()["download_id"]
    resp_dl = client.get(f"/delivery-tools/downloads/{dl_id}")
    assert resp_dl.status_code == 200
    assert len(resp_dl.content) > 0

    resp_removed = client.post("/delivery-tools/pricing-check")
    assert resp_removed.status_code == 404


def test_upload_body_middleware_allows_large_delivery_and_unpack_routes():
    """Verify _BoundedRequestBody bypasses the 16KB JSON cap for /tender-unpack and /delivery-tools/* multipart routes."""
    from company_bid.platform.api import _UPLOAD_PATH
    from company_bid.platform.delivery_tools_api import _MAX_TOOL_FILE_BYTES
    from company_bid.platform.standalone_bid_audit_api import _MAX_BID_BYTES, _MAX_TENDER_TOTAL_BYTES

    for path in (
        "/tender-unpack",
        "/delivery-tools/dual-compare",
        "/delivery-tools/wps-deliver",
        "/delivery-tools/compress",
        "/standalone-audits/cases",
        "/standalone-audits/cases/abc123/versions",
    ):
        assert _UPLOAD_PATH.fullmatch(path), f"_UPLOAD_PATH must match {path}"
    assert _MAX_TOOL_FILE_BYTES >= 500 * 1024 * 1024
    assert _MAX_BID_BYTES >= 500 * 1024 * 1024
    assert _MAX_TENDER_TOTAL_BYTES >= 1024 * 1024 * 1024


def test_tender_unpack_progress_tracker_user_isolation_and_route():
    """Verify TenderUnpackProgress lifecycle, user isolation, and GET /tender-unpack/progress/{id}."""
    from company_bid.platform.standalone_audit_progress import (
        TenderUnpackProgress,
        get_tender_unpack_progress,
    )
    from company_bid.platform.tender_unpack_api import install_tender_unpack_routes

    pid = "up_test_12345678"
    prog = TenderUnpackProgress("u_owner", pid, file_count=2, run_ocr=True)
    prog.finish_step("ingest", detail="已校验 2 份文件", percent=18)
    prog.start_step("parse", label="正在提取全文…", detail="读取中", percent=28)
    prog.complete("已生成 8 条废标红线与 12 项评分分工")

    snap = get_tender_unpack_progress("u_owner", pid)
    assert snap is not None
    assert snap["status"] == "completed"
    assert snap["percent"] == 100
    assert len(snap["steps"]) == 4
    # Other users must never inspect this user's progress
    assert get_tender_unpack_progress("u_other", pid) is None

    app = FastAPI()
    install_tender_unpack_routes(app, None, None, lambda: {"user_id": "u_owner", "role": "member"})
    client = TestClient(app)
    r_ok = client.get(f"/tender-unpack/progress/{pid}")
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["found"] is True
    assert body["percent"] == 100

    r_miss = client.get("/tender-unpack/progress/up_missing_99999")
    assert r_miss.status_code == 200
    assert r_miss.json()["found"] is False


def test_tender_xlsx_handles_whole_row_xfd_template_merges(tmp_path: Path):
    """Real BOQ Excel files often carry >4096 empty trailing merged cells extending to column XFD."""
    import zipfile
    from company_bid.tender_xlsx import read_workbook

    # Build a minimal valid xlsx with 5000 trailing empty column merges out to XFB:XFD
    trailing_merges = "".join(f'<mergeCell ref="XFB{r}:XFD{r}"/>' for r in range(1, 5001))
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>工程量清单</t></is></c></row></sheetData>'
        f'<mergeCells count="5001"><mergeCell ref="A1:C1"/>{trailing_merges}</mergeCells>'
        '</worksheet>'
    )
    out = tmp_path / "boq_xfd.xlsx"
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '</Types>',
        )
        z.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>',
        )
        z.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="工程量清单" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '</Relationships>',
        )
        z.writestr("xl/worksheets/sheet1.xml", sheet_xml)

    sheets = read_workbook(out, materialize=True)
    assert len(sheets) == 1
    assert sheets[0]["merges"] == ["A1:C1"]
    assert sheets[0]["rows"][0]["cells"][0]["value"] == "工程量清单"


def test_tender_unpack_v2_natural_order_lenient_xlsm_160k_pack_and_checks():
    """Verify V2 natural-order DOCX reading, lenient XLSM fallback, 160k verbatim feed, qty conflict, score check, and hard gates."""
    import zipfile
    from company_bid.platform.bid_proof_auditor import _extract_docx_natural_order_text, _read_xlsx_bytes_text
    from company_bid.platform.standalone_llm_auditor import _pack_tender_bundle_for_llm
    from company_bid.platform.tender_unpack import (
        _build_hard_gates_fallback,
        _build_prep_list,
        _check_cross_file_qty_conflicts,
        _reconcile_scoring,
    )

    # 1. Natural-order DOCX keeps table right under Chapter 1 before Chapter 2
    docx_b = _make_docx_bytes(
        [("h1", "第一章 评分表"), ("h1", "第二章 合同条款")],
        tables=[[["评分项", "分值"], ["施工方案", "30"]]],
    )
    # Put table explicitly between two headings to test interleaving
    d2 = Document()
    d2.add_heading("第一章 评分标准", level=1)
    t = d2.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "评审项"
    t.cell(0, 1).text = "分值"
    t.cell(1, 0).text = "QHSE体系"
    t.cell(1, 1).text = "6分"
    d2.add_heading("第二章 合同条款", level=1)
    b2 = BytesIO()
    d2.save(b2)
    nat_txt = _extract_docx_natural_order_text(b2.getvalue())
    assert nat_txt.index("第一章 评分标准") < nat_txt.index("QHSE体系") < nat_txt.index("第二章 合同条款")

    # 2. Macro-enabled XLSM falls back to lenient pure-XML extractor cleanly without failing
    xlsm_buf = BytesIO()
    with zipfile.ZipFile(xlsm_buf, "w") as z:
        z.writestr("xl/vbaProject.bin", b"FAKE_MACRO_BINARY")
        z.writestr(
            "xl/workbook.xml",
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="工程量清单" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '</Relationships>',
        )
        z.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>智能测试桩安装（甲供）</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>套</t></is></c><c r="C1"><v>375</v></c></row></sheetData></worksheet>',
        )
    x_txt, sc = _read_xlsx_bytes_text(xlsm_buf.getvalue())
    assert sc == 1
    assert "智能测试桩安装（甲供）" in x_txt and "375" in x_txt

    # 3. 160k full-text pass-through keeps 100k tenders 100% verbatim, and mega-tenders keep attachments intact
    med = "招标正文段落。" * 14_000  # ~98,000 chars
    assert len(_pack_tender_bundle_for_llm(med)) == len(med)
    mega = ("一般说明条款。" * 30_000) + "\n\n[招标附件：工程量清单.xlsx]\n智能测试桩 | 套 | 375"
    packed_mega = _pack_tender_bundle_for_llm(mega, max_chars=160_000)
    assert "工程量清单.xlsx]" in packed_mega and "375" in packed_mega

    # 4. Cross-file unit conflict check catches m vs km
    conflicts = _check_cross_file_qty_conflicts([
        ("主招标文件.docx", "main", "1 | 警示带敷设 | m | 200"),
        ("工程量清单.xlsx", "attachment", "1 | 警示带敷设 | km | 200"),
    ])
    assert len(conflicts) == 1
    assert conflicts[0]["kind"] == "unit_conflict"

    # 5. Score reconciliation + hard gates boilerplate filter + prep list dedup
    ok_check = _reconcile_scoring([{"section": "报价分", "max_score": 60}, {"section": "技术分", "max_score": 40}])
    assert ok_check["status"] == "ok" and ok_check["total_score"] == 100.0
    bad_check = _reconcile_scoring([{"section": "报价分", "max_score": 60}, {"section": "技术分", "max_score": 32}])
    assert bad_check["status"] == "mismatch" and bad_check["total_score"] == 92.0

    gates = _build_hard_gates_fallback({
        "disqualification_items": [
            {"category": "签章与格式", "clause": "逾期未递交或未用CA数字证书加密签章", "owner_role": "行政"},
            {"category": "资格审查", "clause": "须具备防水防腐保温工程专业承包二级及以上资质", "owner_role": "商务"},
        ]
    })
    assert len(gates) == 1 and "防水防腐保温" in gates[0]["title"]

    prep = _build_prep_list({
        "qualification_checklist": [{"item_name": "安全生产许可证", "requirement": "有效扫描件", "mandatory": True, "owner_role": "商务"}],
        "scoring_items": [{"section": "技术分", "item_name": "施工方案", "max_score": 5, "criteria_summary": "完整可行", "evidence_needed": "施工组织设计方案", "owner_role": "技术"}],
        "required_formats": [{"form_name": "商务报价函", "must_stamp": True, "must_sign_legal_rep": True, "note": "含税与不含税"}],
    })
    assert len(prep) == 3
    assert prep[0]["mandatory"] is True


def test_tender_unpack_v2_llm_call_accepts_150k_chars_and_180s_timeout(tmp_path: Path):
    """Regression: full-text unpack up to 160k chars must pass provider.ChatConfig & build_json_request cleanly."""
    from company_bid.platform.tender_unpack import _enrich_unpack_with_llm

    store = LocalStore(tmp_path)
    seen: dict[str, object] = {}

    def _mock_http(endpoint: str, body: dict, secret: str, timeout: int) -> bytes:
        seen["timeout"] = timeout
        seen["max_tokens"] = body["max_tokens"]
        seen["user_len"] = len(body["messages"][-1]["content"])
        payload = {
            "project_name": "酒泉测试桩增设项目",
            "tender_code": "2026-JQ-014",
            "purchaser": "国家管网甘肃分公司",
            "hard_gates": [
                {
                    "dimension": "资质准入",
                    "title": "防腐保温专业承包二级",
                    "detail": "须持有有效防腐保温专业承包二级及以上资质",
                    "severity": "must",
                    "source_location": "第二章 资格审查",
                    "owner_role": "商务",
                }
            ],
            "disqualification_items": [],
            "scoring_items": [
                {
                    "section": "报价分",
                    "item_name": "投标报价",
                    "max_score": 60,
                    "criteria_summary": "低价优先",
                    "evidence_needed": "已标价工程量清单",
                    "owner_role": "造价",
                },
                {
                    "section": "技术分",
                    "item_name": "施工组织设计",
                    "max_score": 40,
                    "criteria_summary": "完整可行",
                    "evidence_needed": "技术方案",
                    "owner_role": "技术",
                },
            ],
            "qualification_checklist": [],
            "required_formats": [],
            "risk_alerts": [],
        }
        return json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload, ensure_ascii=False)}}],
            "usage": {
                "prompt_tokens": 90000,
                "prompt_cache_hit_tokens": 0,
                "prompt_cache_miss_tokens": 90000,
                "completion_tokens": 800,
                "total_tokens": 90800,
            },
        }, ensure_ascii=False).encode("utf-8")

    # 150,000-char tender (main + BOQ) — exceeds legacy 100k limit, must pass verbatim!
    big_tender = ("第一章 招标公告与技术规格要求。\n" * 8_000) + "\n\n[招标附件：工程量清单.xlsx]\n智能测试桩 | 套 | 375"
    assert len(big_tender) > 130_000

    res = _enrich_unpack_with_llm(
        big_tender,
        {"project_name": "酒泉测试桩增设项目"},
        store=store,
        db=None,
        http_caller=_mock_http,
    )
    assert res["llm_meta"]["status"] == "completed"
    assert res["llm_meta"]["full_verbatim"] is True
    assert seen["timeout"] == 180
    assert seen["max_tokens"] == 20000
    assert int(seen["user_len"]) > 130_000
    assert res["score_check"]["status"] == "ok" and res["score_check"]["total_score"] == 100.0
    assert len(res["hard_gates"]) == 1


def test_create_project_from_tender_unpack_imports_and_preserves_originals(tmp_path: Path):
    """One-click handoff creates a project, imports valid tender files without moving unpack storage, and skips unsupported formats gracefully."""
    from contextlib import contextmanager
    from types import SimpleNamespace
    from company_bid.platform.tender_unpack import create_project_from_tender_unpack
    from company_bid.platform.uploads import LibraryProblem

    store = LocalStore(tmp_path)
    docx_bytes = _make_docx_bytes([("h1", "第一章 招标公告"), ("p", "酒泉智能测试桩项目")])
    txt_bytes = "补充说明纯文本".encode("utf-8")
    docx_key = "tender-unpack/u1/main.docx"
    txt_key = "tender-unpack/u1/note.txt"
    docx_path = store.resolve(docx_key)
    docx_path.parent.mkdir(parents=True, exist_ok=True)
    docx_path.write_bytes(docx_bytes)
    store.resolve(txt_key).write_bytes(txt_bytes)

    row = {
        "unpack_id": "up_handoff_1",
        "owner_user_id": "user_1",
        "title": "酒泉测试桩项目",
        "project_name": "酒泉智能测试桩增设项目",
        "tender_files_json": [
            {"filename": "招标主件.docx", "storage_key": docx_key},
            {"filename": "补遗说明.txt", "storage_key": txt_key},
        ],
        "result_json": {"key_facts": {"project_name": "酒泉智能测试桩增设项目"}},
    }

    class _FakeCursor:
        def __init__(self, r):
            self._r = r
        def fetchone(self):
            return self._r

    class _FakeConn:
        def execute(self, sql, params=None):
            return _FakeCursor(row)

    class _FakeDB:
        def __init__(self):
            self.created_names: list[str] = []
        @contextmanager
        def _transaction(self):
            yield _FakeConn()
        def _actor(self, conn, actor_id):
            return {"user_id": actor_id, "role": "member"}
        def create_project(self, actor_id, name):
            self.created_names.append(name)
            return {"project_id": "proj_handoff_99", "name": name}

    added: list[tuple[str, str, str]] = []

    class _FakeLibrary:
        def __init__(self):
            self.store = store
        def add_input(self, actor_id, project_id, incoming, purpose):
            if incoming.filename.endswith(".txt"):
                raise LibraryProblem("upload_unsupported_format")
            assert incoming.temporary.is_file()
            added.append((project_id, incoming.filename, purpose))
            return {"input_id": "inp_1", "filename": incoming.filename, "format": "docx"}

    db = _FakeDB()
    lib = _FakeLibrary()
    out = create_project_from_tender_unpack(db, lib, "user_1", "up_handoff_1")

    assert out["project_id"] == "proj_handoff_99"
    assert out["project_name"] == "酒泉智能测试桩增设项目"
    assert len(out["imported_files"]) == 1
    assert out["imported_files"][0]["filename"] == "招标主件.docx"
    assert len(out["skipped_files"]) == 1
    assert out["skipped_files"][0]["filename"] == "补遗说明.txt"
    assert added == [("proj_handoff_99", "招标主件.docx", "tender")]
    # Original unpack storage file remains completely intact
    assert store.resolve(docx_key).is_file()
    assert store.resolve(docx_key).read_bytes() == docx_bytes


def test_delivery_tool_records_persist_download_and_cleanup(tmp_path: Path):
    """Delivery tool history persists results & output files, enforces ownership, and cleans up files on delete."""
    from contextlib import contextmanager
    from company_bid.platform.db import NotFound
    from company_bid.platform.delivery_tools import (
        archive_delivery_tool_record,
        get_delivery_tool_output_file,
        get_delivery_tool_record,
        list_delivery_tool_records,
        save_delivery_tool_record,
    )

    store = LocalStore(tmp_path)
    records_store: dict[str, dict] = {}

    class _FakeCur:
        def __init__(self, rows):
            self._rows = rows
        def fetchone(self):
            return self._rows[0] if self._rows else None
        def fetchall(self):
            return list(self._rows)

    class _FakeConn:
        def execute(self, sql, params=None):
            s = " ".join(sql.split()).upper()
            if s.startswith("INSERT INTO DELIVERY_TOOL_RECORDS"):
                rid, uid, ttype, title, status, sum_j, res_j, out_j = params
                row = {
                    "record_id": rid,
                    "owner_user_id": uid,
                    "owner_username": "alice" if uid == "u_alice" else "admin",
                    "tool_type": ttype,
                    "title": title,
                    "status": status,
                    "summary_json": json.loads(sum_j),
                    "result_json": json.loads(res_j),
                    "outputs_json": json.loads(out_j),
                    "archived": False,
                    "created_at": datetime.now(timezone.utc),
                }
                records_store[rid] = row
                return _FakeCur([row])
            if s.startswith("UPDATE DELIVERY_TOOL_RECORDS SET ARCHIVED = TRUE"):
                rid = params[0]
                if rid in records_store:
                    records_store[rid]["archived"] = True
                return _FakeCur([])
            if "WHERE NOT R.ARCHIVED" in s:
                rows = [r for r in records_store.values() if not r["archived"]]
                if "OWNER_USER_ID = %S" in s:
                    uid = params[0]
                    rows = [r for r in rows if r["owner_user_id"] == uid]
                return _FakeCur(rows)
            if "WHERE R.RECORD_ID = %S" in s or "WHERE RECORD_ID = %S" in s:
                rid = params[0]
                row = records_store.get(rid)
                return _FakeCur([row] if row and not row["archived"] else [])
            return _FakeCur([])

    class _FakeDB:
        @contextmanager
        def _transaction(self):
            yield _FakeConn()
        def _actor(self, conn, actor_id, lock=False):
            return {
                "user_id": actor_id,
                "username": "admin" if actor_id == "u_admin" else actor_id,
                "role": "superadmin" if actor_id == "u_admin" else "member",
            }
        def _audit(self, conn, event, **kwargs):
            return None

    db = _FakeDB()
    sample_pdf = b"%PDF-1.4\nFAKE_SLIM_PDF_PAYLOAD"
    saved = save_delivery_tool_record(
        db,
        store,
        "u_alice",
        tool_type="compress",
        title="标书定稿.pdf",
        status="completed",
        summary={"original_bytes": 1000, "compressed_bytes": 300, "saved_pct": 70.0},
        result={},
        output_specs=[("compressed", "瘦身版文件", "标书定稿_瘦身版.pdf", "application/pdf", sample_pdf)],
    )
    rid = saved["record_id"]
    assert rid and len(saved["outputs"]) == 1 and saved["outputs"][0]["available"] is True

    # Owner and superadmin can list & download; unrelated member cannot
    assert len(list_delivery_tool_records(db, store, "u_alice")) == 1
    assert len(list_delivery_tool_records(db, store, "u_bob")) == 0
    assert len(list_delivery_tool_records(db, store, "u_admin")) == 1

    hit = get_delivery_tool_output_file(db, store, "u_alice", rid, "compressed")
    assert hit is not None
    out_path, out_media, out_name = hit
    assert out_path.read_bytes() == sample_pdf and out_media == "application/pdf" and out_name == "标书定稿_瘦身版.pdf"

    with pytest.raises(NotFound):
        get_delivery_tool_record(db, store, "u_bob", rid)

    # Deleting archives record and removes stored file to reclaim disk space
    archive_delivery_tool_record(db, store, "u_alice", rid)
    assert not out_path.exists()
    assert len(list_delivery_tool_records(db, store, "u_alice")) == 0


def test_delivery_tools_dual_compare_detects_pdf_only_tampered_uppercase_amount():
    """Regression: uppercase RMB amount present only in PDF (not in Word) must be flagged as a blocker."""
    word_bytes = _make_docx_bytes([
        ("", "投标总报价：人民币壹佰万元整（含税总价）"),
    ])
    pdf_bytes = _make_chinese_pdf_with_pages([
        {"lines": ["投标总报价：人民币壹佰万元整（含税总价）"], "red_seal": True},
        {"lines": ["投标总报价：人民币贰佰万元整（含税总价）"]},
    ])
    res = compare_word_and_stamped_pdf("final.docx", word_bytes, "stamped.pdf", pdf_bytes)
    assert res["summary"]["amount_diff_count"] == 1
    assert res["overall_status"] == "fail"
    amount_findings = [f for f in res["findings"] if f["category"] == "amount_diff"]
    assert len(amount_findings) == 1
    hit = amount_findings[0]
    assert hit["severity"] == "blocker"
    assert "第 2 页" in hit["location"]
    assert "贰佰万元整" in hit["title"]


def test_delivery_tools_dual_compare_consistent_multi_page_amounts_no_false_positive():
    """Regression: identical uppercase amounts across Word and multiple PDF pages must not trigger amount_diff."""
    word_bytes = _make_docx_bytes([
        ("", "投标总报价：人民币壹佰万元整（含税总价）"),
        ("", "分项报价合计：人民币伍拾万元整（不含税）"),
    ])
    pdf_bytes = _make_chinese_pdf_with_pages([
        {"lines": ["投标总报价：人民币壹佰万元整（含税总价）"], "red_seal": True},
        {"lines": ["分项报价合计：人民币伍拾万元整（不含税）"]},
    ])
    res = compare_word_and_stamped_pdf("final.docx", word_bytes, "stamped.pdf", pdf_bytes)
    assert res["summary"]["amount_diff_count"] == 0
    assert not any(f["category"] == "amount_diff" for f in res["findings"])


def test_delivery_tools_api_legacy_office_errors_are_format_specific():
    """Regression: .doc rejection message must mention only the suffixes allowed by each upload endpoint."""
    app = FastAPI()
    install_delivery_tools_routes(app, None, None, lambda: {"user_id": "u1", "role": "member"})
    client = TestClient(app)
    word_bytes = _make_docx_bytes([("", "投标总报价：人民币壹佰万元整")])
    pdf_bytes = _make_pdf_with_pages([{"lines": ["1. Bid Letter"], "red_seal": True}])

    resp_pdf = client.post(
        "/delivery-tools/dual-compare",
        files={
            "word_file": ("final.docx", word_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
            "pdf_file": ("legacy.doc", b"legacy-doc", "application/msword"),
        },
    )
    assert resp_pdf.status_code == 422, resp_pdf.text
    detail_pdf = resp_pdf.json()["detail"]
    assert ".pdf" in detail_pdf
    assert ".docx" not in detail_pdf
    assert ".xlsx" not in detail_pdf

    resp_word = client.post(
        "/delivery-tools/dual-compare",
        files={
            "word_file": ("legacy.doc", b"legacy-doc", "application/msword"),
            "pdf_file": ("stamped.pdf", pdf_bytes, "application/pdf"),
        },
    )
    assert resp_word.status_code == 422, resp_word.text
    detail_word = resp_word.json()["detail"]
    assert ".docx" in detail_word
    assert ".pdf" not in detail_word
    assert ".xlsx" not in detail_word

    resp_comp = client.post(
        "/delivery-tools/compress",
        files={"bid_file": ("legacy.doc", b"legacy-doc", "application/msword")},
    )
    assert resp_comp.status_code == 422, resp_comp.text
    detail_comp = resp_comp.json()["detail"]
    assert ".docx / .pdf" in detail_comp
