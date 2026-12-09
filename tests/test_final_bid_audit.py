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
    assert any("未渲染的内部引用语法" in t for t in blockers)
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
    assert any("第 4 页仍有域错误" in t for t in blockers)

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
