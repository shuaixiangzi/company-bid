"""Unit & PostgreSQL API integration tests for V1 pre-submission final bid audit."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from docx import Document
from docx.enum.text import WD_COLOR_INDEX
from PIL import Image
import pytest

from company_bid.platform import final_bid_audit as fba
from company_bid.platform.library_m3 import Library
from test_archive_assistant_export import _png, _source, actors  # noqa: F401
from test_m2_platform import platform, web  # noqa: F401


def _png_sized(w: int, h: int, color: tuple[int, int, int] = (20, 90, 160)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def _to_bytes(doc: Document) -> bytes:
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_cn_upper_to_decimal_parses_standard_amounts():
    assert fba.cn_upper_to_decimal("壹佰肆拾捌万伍仟元整") == Decimal("1485000.00")
    assert fba.cn_upper_to_decimal("壹佰伍拾伍万捌仟肆佰元伍角陆分") == Decimal("1558400.56")
    assert fba.cn_upper_to_decimal("贰仟万元正") == Decimal("20000000.00")
    assert fba.cn_upper_to_decimal("叁拾万零伍拾元整") == Decimal("300050.00")
    assert fba.cn_upper_to_decimal("壹亿零伍佰万元整") == Decimal("105000000.00")
    assert fba.cn_upper_to_decimal("拾贰万叁仟肆佰伍拾陆元柒角捌分") == Decimal("123456.78")
    assert fba.cn_upper_to_decimal("随意文字") is None


def test_final_bid_audit_catches_all_redlines_and_computes_draft_diff():
    # Baseline AI draft with 2 todos and 1 image
    draft_doc = Document()
    draft_doc.add_heading("一、投标函", level=1)
    draft_doc.add_paragraph("投标报价：【待办-P1：核填报价】")
    draft_doc.add_heading("七、服务方案", level=1)
    draft_doc.add_paragraph("【待办-P1：补写技术方案】")
    draft_doc.add_picture(BytesIO(_png_sized(1000, 800, (10, 20, 30))))
    draft_bytes = _to_bytes(draft_doc)

    # Flawed final bid uploaded by operator
    doc = Document()
    doc.add_paragraph("项目名称：南昌管道外腐蚀分析项目")
    doc.add_paragraph("招标编号：WRONG-CODE-99999")
    doc.add_paragraph("投标人：青岛雅合科技发展有限公司")
    doc.add_paragraph("____年__月__日")

    doc.add_heading("一、投标函", level=1)
    # Uppercase = 160万 vs lowercase = 165万 (both > ceiling 155.84万 AND mismatched!)
    doc.add_paragraph(
        "愿意以人民币（大写）壹佰陆拾万元整（￥1650000.00元）（不含税的投标总报价）完成本项目。"
    )
    p_hl = doc.add_paragraph()
    r_hl = p_hl.add_run("这里忘了取消黄色荧光底色")
    r_hl.font.highlight_color = WD_COLOR_INDEX.YELLOW
    doc.add_paragraph("日期：2026年11月5日")

    doc.add_heading("三、授权委托书", level=1)
    # Auth date AFTER bid letter date AND AFTER deadline 2026-11-09!
    doc.add_paragraph("签署日期：2026年11月12日")

    doc.add_heading("五、服务费用清单", level=1)
    t_sum = doc.add_table(rows=2, cols=3)
    t_sum.cell(0, 0).text = "项目"
    t_sum.cell(0, 1).text = "投标总价（元）"
    t_sum.cell(0, 2).text = "备注"
    t_sum.cell(1, 0).text = "投标总价"
    t_sum.cell(1, 1).text = "1500000.00"  # differs from bid letter!
    t_sum.cell(1, 2).text = "【待办-P0：漏删的表格待办】"

    t_arith = doc.add_table(rows=4, cols=4)
    for ci, h in enumerate(("分项", "数量", "单价（元）", "合价（元）")):
        t_arith.cell(0, ci).text = h
    for ci, v in enumerate(("现场测试", "2", "10000", "25000")):  # 2 * 10000 != 25000
        t_arith.cell(1, ci).text = v
    for ci, v in enumerate(("数据分析", "1", "30000", "30000")):
        t_arith.cell(2, ci).text = v
    for ci, v in enumerate(("合计", "", "", "99999")):  # 25000 + 30000 != 99999
        t_arith.cell(3, ci).text = v

    doc.add_heading("6.6 项目部人员配置", level=2)
    t_staff = doc.add_table(rows=3, cols=3)
    t_staff.cell(0, 0).text = "姓名"
    t_staff.cell(0, 1).text = "职务"
    t_staff.cell(0, 2).text = "备注"
    t_staff.cell(1, 0).text = "周国栋"  # resigned!
    t_staff.cell(1, 1).text = "项目负责人"
    t_staff.cell(1, 2).text = "[[page:ch6_perf]]"  # raw ref leak!
    t_staff.cell(2, 0).text = "孙善飞"  # assigned!
    t_staff.cell(2, 1).text = "安全负责人"
    t_staff.cell(2, 2).text = "附安全生产许可证"  # expired company qual!

    doc.add_heading("6.7 信誉查询截图", level=2)
    doc.add_paragraph("此处应贴截图但未贴图。")

    doc.add_heading("七、服务方案", level=1)
    doc.add_paragraph("经办人已完整补写技术方案正文。" * 25)
    # Add 1 low-res image (300x200) -> triggers low-res warning AND counts as 1 new unique image vs draft
    doc.add_picture(BytesIO(_png_sized(300, 200, (180, 40, 40))))

    raw = _to_bytes(doc)
    parsed = Document(BytesIO(raw))
    ctx = fba.AuditContext(
        doc=parsed,
        view=fba._extract_document_view(parsed),
        raw_bytes=raw,
        filename="脏终稿.docx",
        project_name="南昌管道外腐蚀分析项目",
        company_name="青岛雅合科技发展有限公司",
        ceiling_yuan=Decimal("1558400.00"),
        ceiling_source="招标原件自动识别",
        bid_deadline=date(2026, 11, 9),
        bid_deadline_source="招标原件自动识别",
        tender_code="FAGF-DBCY-26090446",
        draft_docx_bytes=draft_bytes,
        archive_personnel=[
            {"person_name": "周国栋", "employment_status": "resigned", "dispatch_status": "restricted", "certs": []},
            {
                "person_name": "孙善飞",
                "employment_status": "active",
                "dispatch_status": "assigned",
                "current_project": "西部管道项目",
                "certs": [{"cert_name": "专职安全员C证", "valid_through": "2026-10-01"}],
            },
        ],
        archive_qualifications=[
            {"title": "02_安全生产许可证_已过期_2026-10-16", "valid_through": "2026-10-16", "missing_flags": ["expired"]},
        ],
        wps_result={
            "status": "refreshed",
            "page_count": 10,
            "toc_entry_count": 5,
            "has_toc_field": True,
            "field_errors": [{"page": 4, "snippet": "错误!未定义书签"}],
            "docx_field_placeholders": False,
            "blank_pages": [9],
        },
    )
    report = fba.evaluate_final_bid(ctx)
    assert report["overall_status"] == "fail"

    titles = [f["title"] for f in report["findings"]]
    blockers = {f["title"] for f in report["findings"] if f["severity"] == "blocker"}
    warnings = {f["title"] for f in report["findings"] if f["severity"] == "warning"}

    assert any("表格残留【待办】标记" in t for t in blockers)
    assert any("未替换的内部页码/链接标记" in t for t in blockers)
    assert any("人民币大小写金额不一致" in t for t in blockers)
    assert any("多处投标总报价不一致" in t for t in blockers)
    assert any("超过最高投标限价" in t for t in blockers)
    assert any("单价×数量≠合价" in t for t in blockers)
    assert any("纵向加总不一致" in t for t in blockers)
    assert any("授权委托书落款日期晚于开标截止时间" in t for t in blockers)
    assert any("授权委托书日期晚于投标函签署日期" in t for t in blockers)
    assert any("误用已离职人员：周国栋" in t for t in blockers)
    assert any("证书已过期：孙善飞" in t for t in blockers)
    assert any("所引企业证照已过期：安全生产许可证" in t for t in blockers)
    assert any("第 4 页仍存在引用错误" in t for t in blockers)

    assert any("黄色荧光高亮" in t for t in warnings)
    assert any("未填日期空槽" in t for t in warnings)
    assert any("在建占用/受限：孙善飞" in t for t in warnings)
    assert any("不一致的招标编号" in t for t in warnings)
    assert any("疑似意外空白页" in t for t in warnings)
    assert any("低分辨率嵌入图片" in t for t in warnings)
    assert any("信誉查询截图" in t for t in warnings)

    diff = report["diff_summary"]
    assert diff["has_baseline_draft"] is True
    assert diff["deltas"]["images_added_unique"] == 1
    assert diff["deltas"]["chars"] > 200
    assert any("七、服务方案" in c["chapter"] for c in diff["chapters_changed"])
    assert titles  # non-empty sanity check


def test_final_bid_audit_passes_clean_submission_with_zero_issues():
    doc = Document()
    doc.add_paragraph("项目名称：南昌管道外腐蚀分析项目")
    doc.add_paragraph("招标编号：FAGF-DBCY-26090446")
    doc.add_paragraph("投标人：青岛雅合科技发展有限公司")
    doc.add_paragraph("2026年11月8日")

    doc.add_heading("一、投标函", level=1)
    doc.add_paragraph("愿意以人民币（大写）壹佰肆拾捌万伍仟元整（￥1485000.00元）（不含税的投标总报价）完成服务。")
    doc.add_paragraph("日期：2026年11月8日")

    doc.add_heading("三、授权委托书", level=1)
    doc.add_paragraph("日期：2026年11月6日")

    doc.add_heading("五、服务费用清单", level=1)
    t_sum = doc.add_table(rows=2, cols=2)
    t_sum.cell(0, 0).text = "项目"
    t_sum.cell(0, 1).text = "金额（元）"
    t_sum.cell(1, 0).text = "投标总价"
    t_sum.cell(1, 1).text = "1485000.00"

    t_item = doc.add_table(rows=4, cols=4)
    for ci, h in enumerate(("服务项", "数量", "综合单价（元）", "合价（元）")):
        t_item.cell(0, ci).text = h
    for ci, v in enumerate(("现场检测", "10", "100000", "1000000")):
        t_item.cell(1, ci).text = v
    for ci, v in enumerate(("分析报告", "1", "485000", "485000")):
        t_item.cell(2, ci).text = v
    for ci, v in enumerate(("合计", "", "", "1485000")):
        t_item.cell(3, ci).text = v

    doc.add_heading("6.6 项目部人员配置", level=2)
    t_p = doc.add_table(rows=2, cols=2)
    t_p.cell(0, 0).text = "姓名"
    t_p.cell(0, 1).text = "岗位"
    t_p.cell(1, 0).text = "沈浩然"
    t_p.cell(1, 1).text = "项目负责人"

    doc.add_heading("6.7 信誉查询截图", level=2)
    doc.add_picture(BytesIO(_png_sized(1200, 900, (40, 120, 60))))

    raw = _to_bytes(doc)
    parsed = Document(BytesIO(raw))
    ctx = fba.AuditContext(
        doc=parsed,
        view=fba._extract_document_view(parsed),
        raw_bytes=raw,
        filename="完美终稿.docx",
        project_name="南昌管道外腐蚀分析项目",
        company_name="青岛雅合科技发展有限公司",
        ceiling_yuan=Decimal("1558400.00"),
        ceiling_source="经办本次填报",
        bid_deadline=date(2026, 11, 9),
        bid_deadline_source="经办本次填报",
        tender_code="FAGF-DBCY-26090446",
        archive_personnel=[
            {
                "person_name": "沈浩然",
                "employment_status": "active",
                "dispatch_status": "available",
                "certs": [{"cert_name": "AMPP CP4", "valid_through": "2028-12-31"}],
            }
        ],
        wps_result={
            "status": "refreshed",
            "page_count": 20,
            "toc_entry_count": 12,
            "has_toc_field": True,
            "field_errors": [],
            "docx_field_placeholders": False,
            "blank_pages": [],
        },
    )
    report = fba.evaluate_final_bid(ctx)
    assert report["overall_status"] == "pass"
    assert report["counts"]["blocker"] == 0
    assert report["counts"]["warning"] == 0
    assert report["pricing"]["within_ceiling"] is True
    assert report["pricing"]["canonical_total_wan"] == 148.5


def test_final_bid_audit_api_versioning_downloads_and_isolation(actors, monkeypatch):
    """End-to-end PostgreSQL + FastAPI test: upload v1 (fail) -> v2 (pass with WPS artifacts)
    + file downloads + owner/superadmin isolation."""
    db, store_root, _, (admin_user, admin), (member_user, member) = actors

    # Seed a resigned employee in company archive to verify live DB cross-check
    _source(
        admin,
        key="resigned-joe",
        title="已离职老王 · 人员资质",
        name="证.png",
        data=_png("gray"),
        category="personnel_social_security",
        facts={"person_name": "已离职老王", "employment_status": "resigned", "dispatch_status": "restricted"},
    )

    # Member creates a project
    proj_resp = member.post(
        "/projects",
        json={"name": "终稿体检联调项目"},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert proj_resp.status_code == 201
    project_id = proj_resp.json()["project_id"]

    # v1: dirty DOCX containing 【待办】 and resigned employee, run_wps=false
    d1 = Document()
    d1.add_heading("一、投标函", level=1)
    d1.add_paragraph("投标报价：【待办-P1：核填报价】")
    d1.add_heading("6.6 项目部人员", level=2)
    t = d1.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "姓名"
    t.cell(0, 1).text = "职务"
    t.cell(1, 0).text = "已离职老王"
    t.cell(1, 1).text = "项目负责人"
    b1 = _to_bytes(d1)

    r1 = member.post(
        f"/projects/{project_id}/final-audits",
        data={"ceiling_wan": "155.84", "bid_deadline": "2026-11-09", "run_wps": "false", "notes": "第一版自查"},
        files={"file": ("终稿_v1.docx", b1, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert r1.status_code == 201, r1.text
    a1 = r1.json()
    assert a1["version_no"] == 1
    assert a1["overall_status"] == "fail"
    assert a1["blocker_count"] >= 2
    assert a1["wps_status"] == "skipped"
    assert any("已离职老王" in f["title"] for f in a1["report"]["findings"])

    # Mock WPS refresh for v2 so test runs deterministically without invoking COM
    d2 = Document()
    d2.add_heading("一、投标函", level=1)
    d2.add_paragraph("愿意以人民币（大写）壹佰伍拾万元整（￥1500000.00元）投标总报价。")
    d2.add_paragraph("日期：2026年11月8日")
    b2 = _to_bytes(d2)
    fake_pdf = b"%PDF-1.4\n%mock delivery pdf\n%%EOF\n"
    monkeypatch.setattr(
        fba,
        "_run_wps_refresh",
        lambda raw: {
            "status": "refreshed",
            "error_reason": None,
            "page_count": 18,
            "toc_entry_count": 9,
            "has_toc_field": True,
            "field_errors": [],
            "docx_field_placeholders": False,
            "blank_pages": [],
            "refreshed_docx_bytes": raw,
            "refreshed_pdf_bytes": fake_pdf,
        },
    )

    r2 = member.post(
        f"/projects/{project_id}/final-audits",
        data={"ceiling_wan": "155.84", "bid_deadline": "2026-11-09", "run_wps": "true", "notes": "已清待办"},
        files={"file": ("终稿_v2.docx", b2, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert r2.status_code == 201, r2.text
    a2 = r2.json()
    assert a2["version_no"] == 2
    assert a2["overall_status"] == "pass"
    assert a2["blocker_count"] == 0
    assert a2["wps_status"] == "refreshed"
    assert a2["page_count"] == 18 and a2["toc_entry_count"] == 9
    assert a2["has_refreshed_docx"] is True and a2["has_refreshed_pdf"] is True

    # List returns v2 first, then v1
    lst = member.get(f"/projects/{project_id}/final-audits")
    assert lst.status_code == 200
    assert [it["version_no"] for it in lst.json()["items"]] == [2, 1]

    # Detail and file downloads work for owner AND superadmin (read-only)
    for client in (member, admin):
        det = client.get(f"/projects/{project_id}/final-audits/{a2['audit_id']}")
        assert det.status_code == 200
        assert det.json()["report"]["pricing"]["canonical_total_wan"] == 150.0
        dl_pdf = client.get(f"/projects/{project_id}/final-audits/{a2['audit_id']}/files/refreshed_pdf")
        assert dl_pdf.status_code == 200 and dl_pdf.content == fake_pdf
        dl_docx = client.get(f"/projects/{project_id}/final-audits/{a2['audit_id']}/files/refreshed_docx")
        assert dl_docx.status_code == 200 and dl_docx.content == b2

    # Superadmin cannot upload on member's project (owner-only writes preserved)
    denied = admin.post(
        f"/projects/{project_id}/final-audits",
        data={"run_wps": "false"},
        files={"file": ("x.docx", b2, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert denied.status_code == 404

    # Real validation error message is surfaced directly (never erased to generic "invalid_request")
    legacy_doc_bytes = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 512
    bad_resp = member.post(
        f"/projects/{project_id}/final-audits",
        data={"run_wps": "false"},
        files={"file": ("4.29-【投标文件】.docx", legacy_doc_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert bad_resp.status_code == 422, bad_resp.text
    err_body = bad_resp.json()
    assert err_body["error"]["code"] == "final_audit_invalid_docx"
    assert "旧版二进制 .doc" in err_body["error"]["message"]


def test_external_image_relationship_does_not_crash_view():
    """Manually edited Word/WPS bids with linked/external images must not raise ValueError on target_part."""
    import zipfile

    d = Document()
    d.add_heading("一、投标函", level=1)
    d.add_paragraph("报价：人民币（大写）壹佰万元整（￥1000000.00元）")
    raw = _to_bytes(d)

    # Inject an external image relationship into word/_rels/document.xml.rels
    out = BytesIO()
    with zipfile.ZipFile(BytesIO(raw), "r") as zin, zipfile.ZipFile(out, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "word/_rels/document.xml.rels":
                xml = data.decode("utf-8")
                ext_rel = (
                    '<Relationship Id="rId999" '
                    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                    'Target="http://example.com/logo.png" TargetMode="External"/>'
                )
                xml = xml.replace("</Relationships>", ext_rel + "</Relationships>")
                data = xml.encode("utf-8")
            zout.writestr(info, data)

    doc, _ = fba._load_docx_with_rescue(out.getvalue(), run_wps=False)
    view = fba._extract_document_view(doc)
    assert view.total_chars > 10


def test_rels_backslash_and_null_target_repaired_in_memory():
    """WPS/older Word docx with Target='NULL' or backslash rel paths should auto-repair and parse."""
    import zipfile

    d = Document()
    d.add_paragraph("测试正文内容")
    raw = _to_bytes(d)

    out = BytesIO()
    with zipfile.ZipFile(BytesIO(raw), "r") as zin, zipfile.ZipFile(out, "w") as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "word/_rels/document.xml.rels":
                xml = data.decode("utf-8")
                bad_rel = (
                    '<Relationship Id="rId998" '
                    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                    'Target="NULL"/>'
                )
                xml = xml.replace("</Relationships>", bad_rel + "</Relationships>")
                data = xml.encode("utf-8")
            zout.writestr(info, data)

    doc, wps = fba._load_docx_with_rescue(out.getvalue(), run_wps=False)
    assert wps is None
    assert "测试正文内容" in "\n".join(p.text for p in doc.paragraphs)


def test_ole2_encrypted_and_legacy_doc_raise_clear_validation_error():
    legacy = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 512
    try:
        fba._load_docx_with_rescue(legacy, run_wps=False)
        assert False, "expected FinalBidValidationError"
    except fba.FinalBidValidationError as exc:
        assert "旧版二进制 .doc" in str(exc)

    encrypted = (
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        + b"\x00" * 128
        + b"E\x00n\x00c\x00r\x00y\x00p\x00t\x00e\x00d\x00P\x00a\x00c\x00k\x00a\x00g\x00e"
        + b"\x00" * 256
    )
    try:
        fba._load_docx_with_rescue(encrypted, run_wps=False)
        assert False, "expected FinalBidValidationError"
    except fba.FinalBidValidationError as exc:
        assert "加密" in str(exc)


def _register_cn_font() -> str:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont

    font_name = "STSong-Light"
    if font_name not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(UnicodeCIDFont(font_name))
    return font_name


def _draw_pdf_table(c, font: str, x: float, top_y: float, col_widths: list[float], row_h: float, rows: list[list[str]]) -> None:
    """Draw a simple bordered table on a ReportLab canvas so pdfplumber extracts exact rows."""
    c.setFont(font, 9)
    c.setStrokeColorRGB(0, 0, 0)
    c.setFillColorRGB(0, 0, 0)
    total_w = sum(col_widths)
    n_rows = len(rows)
    for r_i in range(n_rows + 1):
        y = top_y - r_i * row_h
        c.line(x, y, x + total_w, y)
    cur_x = x
    for w in [*col_widths, 0.0]:
        c.line(cur_x, top_y, cur_x, top_y - n_rows * row_h)
        cur_x += w
    for r_i, row in enumerate(rows):
        cur_x = x
        text_y = top_y - (r_i + 1) * row_h + 6
        for c_i, cell in enumerate(row):
            c.drawString(cur_x + 4, text_y, cell)
            cur_x += col_widths[c_i]


def test_final_bid_audit_pdf_catches_redlines_highlights_tables_and_blank_pages():
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    font = _register_cn_font()
    buf = BytesIO()
    c = canvas.Canvas(buf)

    # Page 1: Cover + wrong tender code + blank date
    c.setFont(font, 12)
    c.drawString(50, 760, "项目名称：南昌管道外腐蚀分析项目")
    c.drawString(50, 735, "招标编号：WRONG-PDF-99999")
    c.drawString(50, 710, "投标人：青岛雅合科技发展有限公司")
    c.drawString(50, 685, "____年__月__日")
    c.showPage()

    # Page 2: Bid letter with uppercase/lowercase mismatch, ceiling breach, yellow highlight, and late auth date
    c.setFont(font, 12)
    c.drawString(50, 760, "一、投标函")
    c.drawString(50, 735, "愿意以人民币（大写）壹佰陆拾万元整（￥1650000.00元）（不含税的投标总报价）完成本项目。")
    c.setFillColorRGB(1, 1, 0)
    c.rect(48, 704, 180, 16, fill=1, stroke=0)
    c.setFillColorRGB(0, 0, 0)
    c.drawString(50, 708, "这里忘了取消黄色荧光底色")
    c.drawString(50, 680, "日期：2026年11月5日")
    c.drawString(50, 650, "三、授权委托书")
    c.drawString(50, 625, "签署日期：2026年11月12日")
    c.drawString(50, 595, "【待办-P0：漏删的正文待办】")
    c.drawString(50, 570, "引用残余 [[page:ch6_perf]] 与 错误!未定义书签")
    c.showPage()

    # Page 3: Pricing table with arithmetic errors + resigned staff + low-res image
    c.setFont(font, 12)
    c.drawString(50, 770, "五、服务费用清单")
    _draw_pdf_table(
        c, font, 50, 750, [110, 70, 90, 90], 22,
        [
            ["分项", "数量", "单价（元）", "合价（元）"],
            ["现场测试", "2", "10000", "25000"],
            ["数据分析", "1", "30000", "30000"],
            ["合计", "", "", "99999"],
        ],
    )
    c.setFont(font, 12)
    c.drawString(50, 620, "6.6 项目部人员配置")
    _draw_pdf_table(
        c, font, 50, 600, [100, 120, 140], 22,
        [
            ["姓名", "职务", "备注"],
            ["周国栋", "项目负责人", "负责实施"],
            ["孙善飞", "安全负责人", "附安全生产许可证"],
        ],
    )
    c.drawImage(ImageReader(BytesIO(_png_sized(260, 180, (180, 40, 40)))), 50, 380, width=120, height=80)
    c.showPage()

    # Page 4: Unexpected blank page
    c.showPage()
    c.save()

    raw_pdf = buf.getvalue()
    reader = fba._load_pdf_with_validation(raw_pdf)
    view, pdf_metrics = fba._extract_pdf_document_view(raw_pdf, reader)
    assert pdf_metrics["page_count"] == 4
    assert pdf_metrics["blank_pages"] == [4]
    assert pdf_metrics["is_mostly_scanned"] is False

    ctx = fba.AuditContext(
        doc=None,
        view=view,
        raw_bytes=raw_pdf,
        filename="脏终稿.pdf",
        source_format="pdf",
        project_name="南昌管道外腐蚀分析项目",
        company_name="青岛雅合科技发展有限公司",
        ceiling_yuan=Decimal("1558400.00"),
        ceiling_source="经办本次填报",
        bid_deadline=date(2026, 11, 9),
        bid_deadline_source="经办本次填报",
        tender_code="FAGF-DBCY-26090446",
        archive_personnel=[
            {"person_name": "周国栋", "employment_status": "resigned", "dispatch_status": "restricted", "certs": []},
            {
                "person_name": "孙善飞",
                "employment_status": "active",
                "dispatch_status": "assigned",
                "current_project": "西部管道项目",
                "certs": [{"cert_name": "专职安全员C证", "valid_through": "2026-10-01"}],
            },
        ],
        archive_qualifications=[
            {"title": "02_安全生产许可证_已过期_2026-10-16", "valid_through": "2026-10-16", "missing_flags": ["expired"]},
        ],
        pdf_metrics=pdf_metrics,
    )
    report = fba.evaluate_final_bid(ctx)
    assert report["overall_status"] == "fail"
    assert report["context"]["source_format"] == "pdf"
    layout_chk = next(ch for ch in report["checks"] if ch["check_id"] == "wps_and_layout")
    assert layout_chk["label"] == "PDF 版面、目录页码、空白页与图片清晰度"

    blockers = {f["title"] for f in report["findings"] if f["severity"] == "blocker"}
    warnings = {f["title"] for f in report["findings"] if f["severity"] == "warning"}
    assert any("残留【待办】标记" in t for t in blockers)
    assert any("未替换的内部页码/链接标记" in t for t in blockers)
    assert any("目录或页码引用存在错误" in t for t in blockers)
    assert any("人民币大小写金额不一致" in t for t in blockers)
    assert any("超过最高投标限价" in t for t in blockers)
    assert any("单价×数量≠合价" in t for t in blockers)
    assert any("纵向加总不一致" in t for t in blockers)
    assert any("授权委托书落款日期晚于开标截止时间" in t for t in blockers)
    assert any("授权委托书日期晚于投标函签署日期" in t for t in blockers)
    assert any("误用已离职人员：周国栋" in t for t in blockers)
    assert any("证书已过期：孙善飞" in t for t in blockers)
    assert any("所引企业证照已过期：安全生产许可证" in t for t in blockers)
    assert any("黄色荧光高亮" in t for t in warnings)
    assert any("未填日期空槽" in t for t in warnings)
    assert any("不一致的招标编号" in t for t in warnings)
    assert any("意外空白页" in t for t in warnings)
    assert any("低分辨率嵌入图片" in t for t in warnings)
    assert any(f["location"].startswith("PDF 第 2 页") for f in report["findings"])


def test_final_bid_audit_pdf_clean_pass_and_scanned_warning_and_validation():
    from pypdf import PdfWriter
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    font = _register_cn_font()

    # 1) Clean searchable PDF (with TOC dot-leaders + high-res attachment page) passes cleanly
    buf = BytesIO()
    c = canvas.Canvas(buf)
    c.setFont(font, 12)
    c.drawString(50, 760, "项目名称：南昌管道外腐蚀分析项目")
    c.drawString(50, 735, "招标编号：FAGF-DBCY-26090446")
    c.drawString(50, 710, "投标人：青岛雅合科技发展有限公司")
    c.drawString(50, 685, "2026年11月8日")
    c.showPage()

    c.setFont(font, 12)
    c.drawString(50, 760, "目录")
    c.drawString(50, 735, "一、投标函 .................................... 3")
    c.drawString(50, 715, "二、授权委托书 ................................ 3")
    c.showPage()

    c.setFont(font, 12)
    c.drawString(50, 760, "一、投标函")
    c.drawString(50, 735, "愿意以人民币（大写）壹佰肆拾捌万伍仟元整（￥1485000.00元）投标总报价。")
    c.drawString(50, 710, "日期：2026年11月8日")
    c.drawString(50, 680, "三、授权委托书")
    c.drawString(50, 655, "日期：2026年11月6日")
    c.showPage()

    # Page 4: High-res scanned proof attachment (image-only page at back should NOT trigger scanned warning)
    c.drawImage(ImageReader(BytesIO(_png_sized(1200, 900, (40, 110, 70)))), 50, 200, width=480, height=360)
    c.showPage()
    c.save()

    clean_pdf = buf.getvalue()
    reader = fba._load_pdf_with_validation(clean_pdf)
    view, pm = fba._extract_pdf_document_view(clean_pdf, reader)
    assert pm["page_count"] == 4
    assert pm["text_pages"] == 3 and pm["scanned_pages"] == 1
    assert pm["toc_entry_count"] == 2
    assert pm["is_mostly_scanned"] is False

    report = fba.evaluate_final_bid(fba.AuditContext(
        doc=None, view=view, raw_bytes=clean_pdf, filename="完美终稿.pdf", source_format="pdf",
        company_name="青岛雅合科技发展有限公司", ceiling_yuan=Decimal("1558400.00"), ceiling_source="经办本次填报",
        bid_deadline=date(2026, 11, 9), bid_deadline_source="经办本次填报", tender_code="FAGF-DBCY-26090446",
        pdf_metrics=pm,
    ))
    assert report["overall_status"] == "pass"
    assert report["counts"]["blocker"] == 0 and report["counts"]["warning"] == 0
    assert report["pricing"]["canonical_total_wan"] == 148.5

    # 2) Pure-scanned image-only PDF emits explicit scanned-PDF readability warning
    scan_buf = BytesIO()
    sc = canvas.Canvas(scan_buf)
    for _ in range(3):
        sc.drawImage(ImageReader(BytesIO(_png_sized(1200, 1600, (240, 240, 240)))), 30, 30, width=530, height=760)
        sc.showPage()
    sc.save()
    scan_pdf = scan_buf.getvalue()
    s_reader = fba._load_pdf_with_validation(scan_pdf)
    s_view, s_pm = fba._extract_pdf_document_view(scan_pdf, s_reader)
    assert s_pm["is_mostly_scanned"] is True
    s_report = fba.evaluate_final_bid(fba.AuditContext(
        doc=None, view=s_view, raw_bytes=scan_pdf, filename="纯扫描终稿.pdf", source_format="pdf",
        pdf_metrics=s_pm,
    ))
    assert s_report["overall_status"] == "warning"
    assert any("纯扫描图片版" in f["title"] for f in s_report["findings"])

    # 3) Encrypted PDF and fake/renamed DOCX bytes raise clear FinalBidValidationError
    writer = PdfWriter(clone_from=BytesIO(clean_pdf))
    writer.encrypt(user_password="secret-password", owner_password="owner-password")
    enc_buf = BytesIO()
    writer.write(enc_buf)
    with pytest.raises(fba.FinalBidValidationError, match="密码加密"):
        fba._load_pdf_with_validation(enc_buf.getvalue())

    with pytest.raises(fba.FinalBidValidationError, match=".docx 或 ZIP"):
        fba._load_pdf_with_validation(_to_bytes(Document()))

    with pytest.raises(fba.FinalBidValidationError, match="不是标准的 PDF"):
        fba._load_pdf_with_validation(b"plain text pretending to be a pdf file " * 10)


def test_final_bid_audit_api_pdf_upload_download_and_validation_without_pg(tmp_path):
    """Verify FastAPI route accepts .pdf, returns PDF bytes on download, and surfaces clear 422 errors."""
    from contextlib import contextmanager
    from datetime import datetime, timezone
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from reportlab.pdfgen import canvas
    from company_bid.platform.final_bid_audit_api import install_final_bid_audit_routes
    from company_bid.storage import LocalStore

    font = _register_cn_font()
    buf = BytesIO()
    c = canvas.Canvas(buf)
    c.setFont(font, 12)
    c.drawString(50, 760, "一、投标函")
    c.drawString(50, 735, "愿意以人民币（大写）壹佰万元整（￥1000000.00元）投标总报价。")
    c.drawString(50, 710, "日期：2026年11月8日")
    c.showPage()
    c.save()
    pdf_bytes = buf.getvalue()

    stored_rows: dict[str, dict] = {}

    class _FakeCursor:
        def __init__(self, row=None, rows=None):
            self._row = row
            self._rows = rows or []

        def fetchone(self):
            return self._row

        def fetchall(self):
            return self._rows

    class _FakeConn:
        def execute(self, sql, params=()):
            s = " ".join(str(sql).split())
            if s.startswith("SELECT project_id, name, owner_user_id FROM projects"):
                return _FakeCursor({"project_id": params[0], "name": "PDF体检测试项目", "owner_user_id": "u1"})
            if "to_regclass" in s:
                return _FakeCursor({"ok": False})
            if "COALESCE(MAX(version_no)" in s:
                return _FakeCursor({"next_ver": len(stored_rows) + 1})
            if s.startswith("INSERT INTO project_final_audits"):
                cols = [
                    "audit_id", "project_id", "owner_user_id", "source_run_id", "version_no", "uploaded_by",
                    "original_filename", "source_storage_key", "source_sha256", "source_size_bytes",
                    "refreshed_docx_key", "refreshed_docx_sha256", "refreshed_docx_bytes",
                    "refreshed_pdf_key", "refreshed_pdf_sha256", "refreshed_pdf_bytes",
                    "wps_status", "wps_error_reason", "page_count", "toc_entry_count",
                    "overall_status", "blocker_count", "warning_count", "info_count",
                    "ceiling_wan", "bid_deadline_date", "notes", "report_json", "diff_summary_json",
                ]
                row = dict(zip(cols, params))
                row["report_json"] = __import__("json").loads(row["report_json"])
                row["diff_summary_json"] = __import__("json").loads(row["diff_summary_json"])
                row["created_at"] = datetime.now(timezone.utc)
                stored_rows[row["audit_id"]] = row
                return _FakeCursor(row)
            if "FROM project_final_audits WHERE project_id" in s and "audit_id" in s:
                return _FakeCursor(stored_rows.get(params[1]))
            return _FakeCursor(None, [])

    class _FakeDb:
        @contextmanager
        def _transaction(self):
            yield _FakeConn()

        def _project(self, conn, actor_id, project_id, *, write=False):
            return {"project_id": project_id, "owner_user_id": actor_id}

        def _audit(self, *args, **kwargs):
            return None

    class _FakeLib:
        def __init__(self, root: Path):
            self.store = LocalStore(root)
            self.temporary_root = root / "tmp"
            self.temporary_root.mkdir(parents=True, exist_ok=True)
            self.max_upload_bytes = 50 * 1024 * 1024

    app = FastAPI()
    install_final_bid_audit_routes(app, _FakeDb(), _FakeLib(tmp_path), lambda: {"user_id": "u1"})
    client = TestClient(app)

    # 1) Valid PDF upload succeeds
    resp = client.post(
        "/projects/proj1/final-audits",
        data={"ceiling_wan": "120", "bid_deadline": "2026-11-09", "run_wps": "true", "notes": "PDF版终稿"},
        files={"file": ("最终交标版.pdf", pdf_bytes, "application/pdf")},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["source_format"] == "pdf"
    assert body["overall_status"] == "pass"
    assert body["page_count"] == 1
    assert body["wps_status"] == "skipped"
    assert body["report"]["pricing"]["canonical_total_wan"] == 100.0

    # 2) Download source_file & source_pdf both serve original PDF with application/pdf
    for kind in ("source_file", "source_pdf", "source_docx"):
        dl = client.get(f"/projects/proj1/final-audits/{body['audit_id']}/files/{kind}")
        assert dl.status_code == 200
        assert dl.headers["content-type"].startswith("application/pdf")
        assert dl.content == pdf_bytes
        assert ".pdf" in dl.headers["content-disposition"]

    # 3) Unsupported extension returns 422 mentioning both .docx and .pdf
    bad_ext = client.post(
        "/projects/proj1/final-audits",
        files={"file": ("note.txt", b"hello", "text/plain")},
    )
    assert bad_ext.status_code == 422
    assert bad_ext.json()["error"]["code"] == "final_audit_invalid_ext"
    assert ".pdf" in bad_ext.json()["error"]["message"]

    # 4) Corrupt .pdf returns 422 final_audit_invalid_pdf
    bad_pdf = client.post(
        "/projects/proj1/final-audits",
        files={"file": ("broken.pdf", b"not a real pdf " * 20, "application/pdf")},
    )
    assert bad_pdf.status_code == 422
    assert bad_pdf.json()["error"]["code"] == "final_audit_invalid_pdf"


def test_pricing_lump_sum_row_and_table_instruction_no_false_positives():
    """Lump-sum rows (blank qty), subtotal/grand-total separation, and tender table notes (`注：...请填写...`) must not false-positive."""
    d = Document()
    d.add_heading("2.1 报价明细表", level=1)
    tbl = d.add_table(rows=5, cols=6)
    headers = ["序号", "工作内容", "单位", "数量", "单价（元）", "总价（元）"]
    for i, h in enumerate(headers):
        tbl.cell(0, i).text = h
    rows = [
        ["1", "阴极保护系统运行维护与测试（包干项）", "项", "", "10000", "10000"],
        ["2", "防腐层检测（一）", "公里", "208", "240", "49920"],
        ["3", "防腐层检测（二）", "公里", "265", "185", "49025"],
        ["总价合计（元/含税）", "", "", "", "", "108945"],
    ]
    for r_idx, r_vals in enumerate(rows, 1):
        for c_idx, val in enumerate(r_vals):
            tbl.cell(r_idx, c_idx).text = val
    d.add_paragraph("注：本表中投标人请填写各项单价及合价，如有空缺视为已包含在其他项目中。")

    raw = _to_bytes(d)
    view = fba._extract_document_view(d)
    ctx = fba.AuditContext(
        doc=d,
        view=view,
        raw_bytes=raw,
        filename="jiuquan_like.docx",
        project_name="酒泉阴保项目",
        company_name="",
        ceiling_yuan=Decimal("120000.00"),
        ceiling_source="招标文件",
        bid_deadline=date(2026, 7, 10),
        bid_deadline_source="招标文件",
        tender_code=None,
        draft_docx_bytes=None,
        issues_docx_bytes=None,
        archive_personnel=[],
        archive_qualifications=[],
        wps_result={"status": "skipped", "error_reason": None},
    )
    report = fba.evaluate_final_bid(ctx)
    pricing_findings = [f for f in report["findings"] if f["check_id"] == "pricing_and_arithmetic"]
    placeholder_findings = [f for f in report["findings"] if f["check_id"] == "placeholders_and_refs"]
    assert pricing_findings == [], pricing_findings
    assert placeholder_findings == [], placeholder_findings


def test_pricing_hierarchical_table_downgrades_to_warning_with_formula():
    """Ambiguous hierarchical pricing tables (一/1.1) downgrade vertical mismatch to warning and print the formula."""
    d = Document()
    d.add_heading("三、分项报价表", level=1)
    tbl = d.add_table(rows=5, cols=5)
    for i, h in enumerate(["序号", "项目名称", "数量", "单价", "合价"]):
        tbl.cell(0, i).text = h
    data = [
        ["一", "主体工程大类", "1", "10000", "10000"],
        ["1.1", "子项A", "1", "6000", "6000"],
        ["1.2", "子项B", "1", "4000", "4000"],
        ["合计", "", "", "", "10000"],
    ]
    for r_idx, r_vals in enumerate(data, 1):
        for c_idx, val in enumerate(r_vals):
            tbl.cell(r_idx, c_idx).text = val
    raw = _to_bytes(d)
    view = fba._extract_document_view(d)
    ctx = fba.AuditContext(
        doc=d,
        view=view,
        raw_bytes=raw,
        filename="hier.docx",
        project_name="层级报价测试",
        company_name="",
        ceiling_yuan=None,
        ceiling_source="",
        bid_deadline=None,
        bid_deadline_source="",
        tender_code=None,
        draft_docx_bytes=None,
        issues_docx_bytes=None,
        archive_personnel=[],
        archive_qualifications=[],
        wps_result={"status": "skipped", "error_reason": None},
    )
    report = fba.evaluate_final_bid(ctx)
    pf = [f for f in report["findings"] if f["check_id"] == "pricing_and_arithmetic"]
    assert len(pf) == 1
    assert pf[0]["severity"] == "warning"
    assert "第2行 10,000.00 + 第3行 6,000.00 + 第4行 4,000.00" in pf[0]["detail"]


@pytest.mark.parametrize("unit, divisor", [("元", 1), ("万元", 10_000)])
@pytest.mark.parametrize("incorrect", [False, True])
def test_double_uppercase_vat_and_lump_sum_service_breakdown(unit, divisor, incorrect):
    doc = Document()
    doc.add_heading("一、开标一览表", level=1)
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "投标总报价"
    table.cell(0, 1).text = (
        "不含税总价：人民币大写壹拾万元整（小写￥100000.00元）\n"
        "含税总价：人民币大写壹拾万陆仟元整（小写￥" + ("106500" if incorrect else "106000") + ".00元）"
    )
    table.cell(1, 0).text = "增值税税率"
    table.cell(1, 1).text = "6%"
    doc.add_heading("二、分项报价明细表", level=1)
    breakdown = doc.add_table(rows=0, cols=3)
    for row in [
        ["序号", "项目", f"不含税报价（{unit}）"],
        ["1", "设计", str(30000 / divisor)], ["2", "实施", str(70000 / divisor)],
        ["", "合计", str((101000 if incorrect else 100000) / divisor)],
    ]:
        for cell, txt in zip(breakdown.add_row().cells, row):
            cell.text = txt
    ctx = fba.AuditContext(doc, fba._extract_document_view(doc), _to_bytes(doc), "服务报价.docx")
    findings, summary = fba._check_pricing_and_arithmetic(ctx)
    meta = ctx.pricing_summary
    assert meta["uppercase_checked"] == 2 and meta["uppercase_mismatches"] == int(incorrect)
    assert meta["tax_checks_done"] == 1 and meta["arithmetic_tables_checked"] == 1
    assert meta["cross_table_ok"] is not incorrect
    if incorrect:
        assert meta["arithmetic_errors"] == 2
        assert all(any(k in f["title"] for f in findings) for k in ("大小写", "税率", "纵向加总", "多处不含税"))
    else:
        assert not findings and "2 处同口径一致" in summary
        assert [t["tax_basis"] for t in meta["totals_found"]] == ["excl", "incl", "excl"]


def test_pdf_section_map_ignores_front_toc_and_link_citations():
    from reportlab.pdfgen import canvas

    doc = Document()
    doc.add_heading("三、资格审查", 1)
    doc.add_heading("3.1 营业执照", 2)
    doc.add_heading("3.2 财务资料", 2)
    buf = BytesIO()
    pdf = canvas.Canvas(buf)
    for lines in [
        ["目录", "三、资格审查", "3.1 营业执照........4", "3.2 财务资料........5"],
        ["初步评审索引", "链接：3.1 营业执照", "链接：3.2 财务资料"],
        [], ["三、资格审查", "3.1营业执照"], ["3.2 财务资料"],
    ]:
        pdf.setFont(_register_cn_font(), 12)
        for idx, txt in enumerate(lines):
            pdf.drawString(52, 750 - idx * 35, txt)
        pdf.showPage()
    pdf.save()
    view = fba._extract_document_view(doc)
    assert fba.extract_pdf_section_page_map(None, view) is None
    actual = fba.extract_pdf_section_page_map(buf.getvalue(), view, blank_pages=[3])
    assert actual == {"total_pages": 5, "blank_pages": [3], "sections": [
        {"heading": "三、资格审查", "pdf_page": 4}, {"heading": "3.1 营业执照", "pdf_page": 4},
        {"heading": "3.2 财务资料", "pdf_page": 5},
    ]}


def test_pdf_page_image_layers_detects_full_page_raster_over_text():
    from pypdf import PdfReader
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    full_img = _png_sized(64, 48, (210, 220, 230))
    small_img = _png_sized(90, 60, (30, 40, 50))
    buf = BytesIO()
    c = canvas.Canvas(buf)
    c.setFont("Helvetica", 12)
    c.drawString(50, 700, "Full page scanned background text")
    c.drawImage(ImageReader(BytesIO(full_img)), 0, 0, width=612, height=792)
    c.showPage()
    c.setFont("Helvetica", 12)
    c.drawString(50, 700, "Normal vector text with a small image")
    c.drawImage(ImageReader(BytesIO(small_img)), 40, 300, width=100, height=80)
    c.showPage()
    c.save()
    pdf_bytes = buf.getvalue()

    reader = PdfReader(BytesIO(pdf_bytes))
    text_full, layer_full = fba._pdf_page_text_and_layers(reader.pages[0])
    text_normal, layer_normal = fba._pdf_page_text_and_layers(reader.pages[1])
    assert "Full page" in text_full
    assert layer_full is not None
    assert layer_full["image_px"] == [64, 48]
    assert layer_full["coverage"] >= 0.90
    assert layer_full["text_ops_before"] > 0
    assert layer_full["text_ops_after"] == 0
    assert "Normal vector" in text_normal
    assert layer_normal is None

    view = fba._extract_document_view(Document())
    page_map = fba.extract_pdf_section_page_map(pdf_bytes, view)
    assert page_map is not None
    assert page_map["total_pages"] == 2
    layers = page_map.get("page_image_layers") or []
    assert [layer["pdf_page"] for layer in layers] == [1]
    assert layers[0]["image_px"] == [64, 48]
    assert layers[0]["coverage"] >= 0.90
    assert layers[0]["text_ops_before"] > 0
    assert layers[0]["text_ops_after"] == 0


def _make_simple_pricing_ctx(
    bid_total: str,
    *,
    ceiling_yuan: Decimal | None,
    price_terms: dict | None = None,
    header: str = "投标总报价（不含税，元）",
):
    doc = Document()
    doc.add_heading("一、开标一览表", level=1)
    tbl = doc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "项目"
    tbl.cell(0, 1).text = header
    tbl.cell(1, 0).text = "投标总报价"
    tbl.cell(1, 1).text = bid_total
    raw = _to_bytes(doc)
    ctx = fba.AuditContext(
        doc=doc,
        view=fba._extract_document_view(doc),
        raw_bytes=raw,
        filename="pricing.docx",
        project_name="报价测试",
        company_name="",
        ceiling_yuan=ceiling_yuan,
        ceiling_source="招标文件" if ceiling_yuan is not None else "",
        bid_deadline=date(2026, 7, 10),
        bid_deadline_source="招标文件",
        tender_code=None,
        draft_docx_bytes=None,
        issues_docx_bytes=None,
        archive_personnel=[],
        archive_qualifications=[],
        wps_result={"status": "skipped", "error_reason": None},
    )
    if price_terms is not None:
        ctx.price_terms = price_terms
    return ctx


def test_pricing_terms_strict_equal_and_lte_comparison():
    base_terms = {
        "ceiling_yuan": 100000.0,
        "basis": "excl",
        "comparison": "lt",
        "quote": "必须低于不含税10万元",
    }
    ctx_lt = _make_simple_pricing_ctx(
        "100000.00", ceiling_yuan=Decimal("100000.00"), price_terms=base_terms
    )
    findings_lt, _ = fba._check_pricing_and_arithmetic(ctx_lt)
    assert ctx_lt.pricing_summary["within_ceiling"] is False
    assert any(
        f["severity"] == "blocker" and "严格低于限价" in f["title"]
        for f in findings_lt
    )

    terms_lte = {**base_terms, "comparison": "lte", "quote": "不得超过不含税10万元"}
    ctx_lte = _make_simple_pricing_ctx(
        "100000.00", ceiling_yuan=Decimal("100000.00"), price_terms=terms_lte
    )
    findings_lte, _ = fba._check_pricing_and_arithmetic(ctx_lte)
    assert ctx_lte.pricing_summary["within_ceiling"] is True
    assert not findings_lte


def test_pricing_terms_incl_basis_without_comparable_quote_warns():
    terms = {
        "ceiling_yuan": 100000.0,
        "basis": "incl",
        "comparison": "lte",
        "quote": "不得超过含税10万元",
    }
    ctx = _make_simple_pricing_ctx(
        "100000.00", ceiling_yuan=Decimal("100000.00"), price_terms=terms
    )
    findings, _ = fba._check_pricing_and_arithmetic(ctx)
    assert ctx.pricing_summary["within_ceiling"] is None
    assert any(
        f["severity"] == "warning" and "限价税口径缺少可比报价" in f["title"]
        for f in findings
    )


def test_pricing_terms_ignored_when_manual_ceiling_overrides_extracted():
    old_terms = {
        "ceiling_yuan": 100000.0,
        "basis": "excl",
        "comparison": "lt",
        "quote": "必须低于不含税10万元",
    }
    ctx = _make_simple_pricing_ctx(
        "120000.00", ceiling_yuan=Decimal("120000.00"), price_terms=old_terms
    )
    findings, _ = fba._check_pricing_and_arithmetic(ctx)
    assert ctx.pricing_summary["within_ceiling"] is True
    assert ctx.pricing_summary["ceiling_basis"] == "unspecified"
    assert ctx.pricing_summary["ceiling_comparison"] == "unspecified"
    assert not any("严格低于限价" in f["title"] for f in findings)


def _make_vat_quote_ctx(tax_header: str | None, tax_cell: str | None):
    doc = Document()
    doc.add_heading("一、开标一览表", level=1)
    cols = 3 if tax_header is not None else 2
    tbl = doc.add_table(rows=3, cols=cols)
    tbl.cell(0, 0).text = "项目"
    tbl.cell(0, 1).text = "投标总报价"
    if tax_header is not None:
        tbl.cell(0, 2).text = tax_header
    tbl.cell(1, 0).text = "投标总报价"
    tbl.cell(1, 1).text = (
        "不含税总价：人民币大写壹拾万元整（小写￥100000.00元）\n"
        "含税总价：人民币大写壹拾万陆仟元整（小写￥106000.00元）"
    )
    if tax_header is not None:
        tbl.cell(1, 2).text = tax_cell or ""
    tbl.cell(2, 0).text = "增值税税率"
    tbl.cell(2, 1).text = "6%"
    if tax_header is not None:
        tbl.cell(2, 2).text = ""
    raw = _to_bytes(doc)
    return fba.AuditContext(
        doc=doc,
        view=fba._extract_document_view(doc),
        raw_bytes=raw,
        filename="vat.docx",
        project_name="增值税测试",
        company_name="",
        ceiling_yuan=None,
        ceiling_source="",
        bid_deadline=None,
        bid_deadline_source="",
        tender_code=None,
        draft_docx_bytes=None,
        issues_docx_bytes=None,
        archive_personnel=[],
        archive_qualifications=[],
        wps_result={"status": "skipped", "error_reason": None},
        price_terms={"separate_tax_amount_quote": "报价另列增值税税额"},
    )


def test_pricing_separate_tax_amount_missing_in_quote_zone_warns():
    ctx = _make_vat_quote_ctx(None, None)
    findings, _ = fba._check_pricing_and_arithmetic(ctx)
    assert ctx.pricing_summary["tax_amount_checks"] == 1
    assert any(
        f["severity"] == "warning" and "请核对报价是否单列增值税税额" in f["title"]
        for f in findings
    )


@pytest.mark.parametrize(
    "tax_header, tax_cell",
    [("增值税税额（元）", "6000"), ("增值税税额（万元）", "0.6")],
)
def test_pricing_separate_tax_amount_found_in_yuan_and_wan_tables(tax_header, tax_cell):
    ctx = _make_vat_quote_ctx(tax_header, tax_cell)
    findings, _ = fba._check_pricing_and_arithmetic(ctx)
    assert ctx.pricing_summary["tax_amount_checks"] == 1
    assert not any("请核对报价是否单列增值税税额" in f["title"] for f in findings)


def test_archive_personnel_findings_use_chinese_labels_without_english_enums():
    doc = Document()
    doc.add_heading("三、项目管理机构人员", level=1)
    tbl = doc.add_table(rows=4, cols=2)
    tbl.cell(0, 0).text = "姓名"
    tbl.cell(0, 1).text = "拟任职务"
    tbl.cell(1, 0).text = "周离职"
    tbl.cell(1, 1).text = "项目经理"
    tbl.cell(2, 0).text = "孙占用"
    tbl.cell(2, 1).text = "技术负责人"
    tbl.cell(3, 0).text = "李受限"
    tbl.cell(3, 1).text = "安全员"
    ctx = fba.AuditContext(
        doc=doc,
        view=fba._extract_document_view(doc),
        raw_bytes=_to_bytes(doc),
        filename="staff.docx",
        bid_deadline=date(2026, 12, 31),
        archive_personnel=[
            {"person_name": "周离职", "employment_status": "resigned", "dispatch_status": "unknown", "certs": []},
            {
                "person_name": "孙占用",
                "employment_status": "active",
                "dispatch_status": "assigned",
                "current_project": "西部管道项目",
                "certs": [],
            },
            {"person_name": "李受限", "employment_status": "active", "dispatch_status": "restricted", "certs": []},
        ],
    )
    findings, _ = fba._check_archive_personnel_and_certs(ctx)
    assert len(findings) == 3
    text = "\n".join(
        f"{f['title']} {f['detail']} {f['suggestion']} {f['location']}" for f in findings
    )
    for enum_token in ("resigned", "assigned", "restricted"):
        assert enum_token not in text
    assert any("已离职" in f["detail"] for f in findings)
    assert any("在建项目占用" in f["detail"] for f in findings)
    assert any("暂不可派驻" in f["detail"] for f in findings)


@pytest.mark.parametrize(
    "status, error_reason",
    [
        ("unavailable", "RuntimeError: COM unavailable"),
        ("failed", "转换超时"),
    ],
)
def test_wps_unavailable_findings_hide_technical_jargon(status, error_reason):
    doc = Document()
    doc.add_paragraph("正文内容")
    ctx = fba.AuditContext(
        doc=doc,
        view=fba._extract_document_view(doc),
        raw_bytes=_to_bytes(doc),
        filename="bid.docx",
        wps_result={"status": status, "error_reason": error_reason},
    )
    findings, _ = fba._check_wps_and_layout(ctx)
    text = "\n".join(f"{f['title']} {f['detail']} {f['suggestion']}" for f in findings)
    assert "本次未执行自动更新目录与导出 PDF" in text
    assert "unavailable" not in text
    assert "RuntimeError" not in text
    assert "刷域" not in text


def test_extract_bid_proof_candidates_paragraph_image_location_omits_paragraph_index():
    from company_bid.platform.bid_proof_auditor import extract_bid_proof_candidates

    doc = Document()
    doc.add_heading("五、业绩证明", level=1)
    doc.add_paragraph("合同扫描件：")
    doc.add_picture(BytesIO(_png_sized(1000, 800)))
    raw = _to_bytes(doc)
    candidates, _ = extract_bid_proof_candidates(raw, "docx", doc=doc, max_candidates=10)
    assert candidates
    for cand in candidates:
        assert "（段落" not in cand.location
        assert "段落" not in cand.location
        assert cand.paragraph_index is not None
