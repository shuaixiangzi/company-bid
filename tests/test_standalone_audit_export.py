"""Tests for standalone bid audit Word (.docx) and Excel (.xlsx) exporters and API route."""

from __future__ import annotations

from io import BytesIO
import xml.etree.ElementTree as ET
import zipfile

from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient

from company_bid.platform import standalone_bid_audit_api as api_mod
from company_bid.platform.standalone_audit_export import (
    DOCX_MEDIA_TYPE,
    XLSX_MEDIA_TYPE,
    build_export_filename,
    render_standalone_audit_docx,
    render_standalone_audit_xlsx,
)


def _sample_case_detail() -> dict:
    return {
        "case": {
            "case_id": "case_exp_1",
            "owner_user_id": "user_1",
            "owner_username": "admin",
            "title": "广西公司2027年阴极保护技术服务项目",
            "tender_filename": "采购文件.docx",
            "has_tender": True,
            "tender_file_count": 2,
            "ceiling_wan": 39.75,
            "ceiling_yuan": 397500.0,
            "bid_deadline_date": "2026-12-25",
            "tender_criteria": {
                "project_name": "广西公司2027年阴极保护技术服务项目",
                "tender_code": "GX-2027-001",
                "ceiling_wan": 39.75,
                "ceiling_yuan": 397500.0,
                "bid_deadline": "2026-12-25",
                "performance_requirements": {
                    "has_requirement": True,
                    "since_date": "2023-01-01",
                    "min_count": 2,
                    "min_amount_wan": 30.0,
                    "required_proof_labels": ["合同首页及签章页", "验收证明"],
                    "scope_summary": "长输管道阴极保护技术服务",
                },
                "qualification_requirements": {"keywords": ["防水防腐保温工程专业承包一级"]},
                "personnel_requirements": {
                    "required_roles": ["项目经理", "技术负责人"],
                    "social_security_months": 3,
                },
                "credit_requirements": {"required_sites": ["信用中国", "国家企业信用信息公示系统"]},
                "disqualification_excerpts": ["报价超过最高含税限价39.75万元将被否决。"],
            },
        },
        "versions": [],
        "active_audit": {
            "audit_id": "aud_exp_1",
            "case_id": "case_exp_1",
            "version_no": 2,
            "uploaded_by": "admin",
            "original_filename": "12.25投标文件.docx",
            "source_format": "docx",
            "wps_status": "skipped",
            "wps_error_reason": "本轮未执行 WPS 刷目录",
            "ceiling_wan": 39.75,
            "ceiling_yuan": 397500.0,
            "bid_deadline_date": "2026-12-25",
            "ocr_recognized_count": 42,
            "created_at": "2026-12-25T02:00:00+00:00",
            "report": {
                "schema_version": "final_bid_audit_v1",
                "overall_status": "fail",
                "context": {"filename": "12.25投标文件.docx", "source_format": "docx"},
                "checks": [
                    {"check_id": "pricing_and_arithmetic", "label": "报价与算术", "status": "fail", "summary": "存在报价偏差"},
                    {"check_id": "identity_consistency", "label": "主体与编号", "status": "pass", "summary": "主体名称与编号一致"},
                    {"check_id": "wps_and_layout", "label": "目录与页码", "status": "pass", "summary": "跳过"},
                ],
                "findings": [
                    {
                        "check_id": "ai_body_semantics",
                        "category": "正文内容与条款",
                        "severity": "warning",
                        "title": "【技术参数】参比电极下限温度未达招标要求",
                        "location": "二、技术响应文件 › 技术偏离表",
                        "chapter_label": "二、技术响应文件",
                        "section_label": "技术偏离表",
                        "page_no": 128,
                        "page_estimated": True,
                        "detail": "招标要求-12°C，标书填报-10°C。\n招标依据：DEC-1「工作温度-12°C～+50°C」",
                        "snippet": "工作温度：-10°C～+50°C | 招标要求：-12°C～+50°C",
                        "suggestion": "请核对设备参数并更正技术偏离表。",
                        "tender_citations": [{"source_id": "DEC-1", "quote": "工作温度-12°C～+50°C"}],
                    },
                    {
                        "check_id": "pricing_and_arithmetic",
                        "category": "报价与算术",
                        "severity": "blocker",
                        "title": "报价函大小写金额不一致",
                        "location": "一、商务响应文件 › 报价响应函",
                        "chapter_label": "一、商务响应文件",
                        "section_label": "报价响应函",
                        "page_no": 4,
                        "page_estimated": True,
                        "detail": "大写为叁拾陆万壹仟柒佰元，小写为361,800.00元。",
                        "snippet": "报价：叁拾陆万壹仟柒佰元（￥361,800.00）",
                        "suggestion": "统一修正为 361,700.00 元，避免废标风险。",
                    },
                    {
                        "check_id": "todo_and_highlight",
                        "category": "待办与高亮",
                        "severity": "info",
                        "title": "正文残留 4 处黄色荧光高亮",
                        "location": "二、技术响应文件",
                        "chapter_label": "二、技术响应文件",
                        "page_no": 140,
                        "page_end": 145,
                        "page_estimated": True,
                        "detail": "检测到 4 处黄色突出显示文字。",
                        "snippet": "待现场确认后补充",
                        "suggestion": "定稿前清除黄色高亮底色。",
                    },
                ],
                "unverified_items": ["技术部分共 3 张示意图已跳过 OCR"],
            },
            "proof_audit": {
                "ocr": {
                    "enabled": True,
                    "status": "completed",
                    "recognized_count": 42,
                    "failed_count": 0,
                    "skipped_technical_diagrams": 3,
                },
                "llm_audit": {"enabled": True, "status": "ok", "modules": {"body_semantics": {"status": "ok"}}},
                "performance": {
                    "counts": {"total": 1, "preliminary_pass": 0, "needs_review": 1, "likely_unqualified": 0},
                    "items": [
                        {
                            "item_id": "p1",
                            "title": "华南管道2025年阴保维护项目",
                            "client": "国家管网华南公司",
                            "effective_amount_wan": 52.8,
                            "effective_date": "2025-05-10",
                            "proof_labels": ["合同首页及签章页"],
                            "missing_proof_labels": ["验收证明"],
                            "verdict": "needs_review",
                            "fail_reasons": [],
                            "warn_reasons": ["缺少验收证明扫描件"],
                            "locations": ["一、商务响应文件 · 业绩1"],
                        }
                    ],
                },
                "qualifications": [
                    {
                        "doc_label": "安全生产许可证",
                        "doc_category": "expiring_cert",
                        "location": "资格证明第 6 项",
                        "valid_through": "2027-08-31",
                        "status": "pass",
                        "note": "在有效期内",
                    }
                ],
                "credit_screenshots": [
                    {
                        "site": "信用中国",
                        "location": "资格证明 4.2",
                        "query_date": "2026-12-20",
                        "status": "pass",
                        "note": "未见失信记录",
                    }
                ],
                "personnel": [
                    {
                        "role": "项目经理",
                        "name": "付春辉",
                        "location": "人员证明",
                        "matched_cert_count": 2,
                        "matched_ss_count": 3,
                        "ss_months": ["2026-09", "2026-10", "2026-11"],
                        "status": "pass",
                        "notes": ["社保连续 3 个月满足要求"],
                    }
                ],
            },
        },
    }


def test_render_docx_contains_all_sections_and_clean_ordering() -> None:
    detail = _sample_case_detail()
    blob = render_standalone_audit_docx(detail)
    assert blob[:2] == b"PK"

    doc = Document(BytesIO(blob))
    all_para_text = "\n".join(p.text for p in doc.paragraphs)
    all_tbl_text = "\n".join(
        cell.text
        for tbl in doc.tables
        for row in tbl.rows
        for cell in row.cells
    )
    full_text = all_para_text + "\n" + all_tbl_text

    assert "成品标书智能审核报告" in full_text
    assert "广西公司2027年阴极保护技术服务项目" in full_text
    assert "红线阻断 1 项" in full_text
    assert "报价函大小写金额不一致" in full_text
    assert "参比电极下限温度未达招标要求" in full_text
    assert "DEC-1「工作温度-12°C～+50°C」" in full_text
    assert "约第 128 页" in full_text
    assert "华南管道2025年阴保维护项目" in full_text
    assert "安全生产许可证" in full_text
    assert "信用中国" in full_text
    assert "付春辉" in full_text
    assert "WPS 目录与页码" in full_text
    assert "主体与编号" in full_text
    # Blocker must be ordered before warning before info
    assert full_text.index("报价函大小写金额不一致") < full_text.index("参比电极下限温度未达招标要求")
    assert full_text.index("参比电极下限温度未达招标要求") < full_text.index("正文残留 4 处黄色荧光高亮")


def test_render_xlsx_valid_ooxml_structure_and_sheets() -> None:
    detail = _sample_case_detail()
    blob = render_standalone_audit_xlsx(detail)
    assert blob[:2] == b"PK"

    with zipfile.ZipFile(BytesIO(blob)) as zf:
        names = set(zf.namelist())
        assert {
            "[Content_Types].xml",
            "xl/workbook.xml",
            "xl/styles.xml",
            "xl/worksheets/sheet1.xml",
            "xl/worksheets/sheet2.xml",
            "xl/worksheets/sheet3.xml",
            "xl/worksheets/sheet4.xml",
        }.issubset(names)

        # Verify every XML part parses cleanly
        for name in names:
            if name.endswith(".xml") or name.endswith(".rels"):
                ET.fromstring(zf.read(name))

        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        sheet_names = [el.attrib["name"] for el in wb.findall(".//m:sheet", ns)]
        assert sheet_names == [
            "1-待处理问题整改表",
            "2-业绩与证明明细",
            "3-招标对照条件",
            "4-审标概览与边界",
        ]

        # Verify strict OOXML child order on sheet1 (sheetViews -> cols -> sheetData -> autoFilter -> mergeCells)
        s1_xml = zf.read("xl/worksheets/sheet1.xml")
        s1 = ET.fromstring(s1_xml)
        child_tags = [c.tag.split("}")[-1] for c in list(s1)]
        assert child_tags == ["sheetViews", "cols", "sheetData", "autoFilter", "mergeCells"]

        s1_txt = s1_xml.decode("utf-8")
        assert "红线阻断" in s1_txt
        assert "报价函大小写金额不一致" in s1_txt
        assert "待整改" in s1_txt
        assert 's="5"' in s1_txt  # red blocker cell style
        assert 's="6"' in s1_txt  # amber warning cell style


def test_render_empty_findings_and_filename_sanitization() -> None:
    minimal = {
        "case": {"case_id": "c0", "title": "测试/标书:v1*.docx", "has_tender": False},
        "versions": [],
        "active_audit": {
            "audit_id": "a0",
            "version_no": 1,
            "original_filename": "clean.pdf",
            "source_format": "pdf",
            "report": {"findings": [], "checks": []},
            "proof_audit": {},
        },
    }
    assert build_export_filename(minimal, "docx") == "测试_标书_v1_v1_审标报告.docx"
    assert build_export_filename(minimal, "xlsx") == "测试_标书_v1_v1_审标整改清单.xlsx"

    docx_bytes = render_standalone_audit_docx(minimal)
    xlsx_bytes = render_standalone_audit_xlsx(minimal)
    assert docx_bytes[:2] == b"PK"
    assert xlsx_bytes[:2] == b"PK"
    assert "未检出待处理问题" in "\n".join(p.text for p in Document(BytesIO(docx_bytes)).paragraphs)


def test_export_api_route_docx_xlsx_and_invalid_format(monkeypatch) -> None:
    sample = _sample_case_detail()

    class _FakeDB:
        pass

    class _FakeLib:
        store = object()

    monkeypatch.setattr(api_mod, "get_standalone_audit_case", lambda db, uid, cid, audit_id=None: sample)

    app = FastAPI()
    api_mod.install_standalone_bid_audit_routes(
        app,
        _FakeDB(),
        _FakeLib(),
        lambda: {"user_id": "user_1", "username": "admin", "role": "superadmin"},
    )
    client = TestClient(app)

    r_docx = client.get("/standalone-audits/cases/case_exp_1/versions/aud_exp_1/export?format=docx")
    assert r_docx.status_code == 200
    assert r_docx.headers["content-type"].startswith(DOCX_MEDIA_TYPE)
    assert "attachment;" in r_docx.headers["content-disposition"]
    assert r_docx.content[:2] == b"PK"

    r_xlsx = client.get("/standalone-audits/cases/case_exp_1/versions/aud_exp_1/export?format=xlsx")
    assert r_xlsx.status_code == 200
    assert r_xlsx.headers["content-type"].startswith(XLSX_MEDIA_TYPE)
    assert "attachment;" in r_xlsx.headers["content-disposition"]
    assert r_xlsx.content[:2] == b"PK"

    r_bad = client.get("/standalone-audits/cases/case_exp_1/versions/aud_exp_1/export?format=pdf")
    assert r_bad.status_code == 422


def test_docx_fast_locate_index_verifies_anchors_and_doc_order(tmp_path) -> None:
    """Exporting with a real unpaginated WPS-style DOCX verifies Ctrl+F terms, chapter paths, and doc order."""
    src_docx = tmp_path / "bid.docx"
    d = Document()
    d.add_heading("一、商务响应文件", level=1)
    d.add_heading("（一）法人代表授权委托书", level=2)
    d.add_paragraph("本授权书于2026年12月25日签字生效，有效期至2027年6月30日特此声明。")
    d.add_heading("（二）资格证明文件", level=2)
    t1 = d.add_table(rows=2, cols=2)
    t1.rows[0].cells[0].text = "技术负责人"
    t1.rows[0].cells[1].text = "孙勤"
    d.add_heading("二、技术响应文件", level=1)
    d.add_heading("2.4 供电系统排查", level=2)
    d.add_paragraph("针对河西走廊沙尘高发特点，重点检测积灰对发电效率的影响。")
    d.add_heading("3.5 人员资证明", level=2)
    t2 = d.add_table(rows=2, cols=2)
    t2.rows[0].cells[0].text = "姓名"
    t2.rows[0].cells[1].text = "职务"
    t2.rows[1].cells[0].text = "韩涛"
    t2.rows[1].cells[1].text = "技术员"
    d.save(src_docx)

    detail = _sample_case_detail()
    detail["active_audit"]["report"]["findings"] = [
        {
            "check_id": "ai_body_semantics",
            "category": "正文内容与条款",
            "severity": "warning",
            "title": "残留外省地域表述",
            "location": "技术方案2.4节",
            "detail": "写有“针对河西走廊沙尘高发特点”。",
            "snippet": "针对河西走廊沙尘高发特点，重点检测积灰对发电效率的影响。",
            "suggestion": "改为广西本地气候特点。",
        },
        {
            "check_id": "ai_body_semantics",
            "category": "正文内容与条款",
            "severity": "info",
            "title": "技术负责人填报不一致",
            "location": "公司基本情况表第8页",
            "page_no": 8,
            "page_estimated": False,
            "detail": "公司基本情况表技术负责人填写为孙勤。",
            "snippet": "",
            "suggestion": "核对口径。",
        },
        {
            "check_id": "proof_personnel_consistency",
            "category": "proof_ocr",
            "severity": "warning",
            "title": "韩涛名下未见劳动合同",
            "location": "人员资质证明（韩涛）",
            "detail": "未见劳动合同扫描页。",
            "snippet": "表2 人员资证明(韩涛)所附材料清单未见劳动合同",
            "suggestion": "补充劳动合同。",
        },
    ]
    blob = render_standalone_audit_docx(detail, source_path=src_docx)
    doc = Document(BytesIO(blob))
    full_text = "\n".join(p.text for p in doc.paragraphs) + "\n" + "\n".join(
        c.text for tbl in doc.tables for r in tbl.rows for c in r.cells
    )
    assert "1.1 按标书先后顺序 · 逐章改稿导航表" in full_text
    assert "孙勤" in full_text
    assert "针对河西走廊沙尘高发特点" in full_text
    assert "3.5 人员资证明" in full_text
    assert "已在原标书核实可搜到" in full_text
    # Must NOT leak fabricated "第 8 页" on an unpaginated WPS DOCX
    assert "第 8 页" not in full_text


def test_enrich_locators_blocks_fabricated_docx_pages_and_matches_snippet_table() -> None:
    from company_bid.platform.final_bid_audit import (
        DocParagraph,
        DocTable,
        DocumentView,
        enrich_findings_with_document_locators,
    )

    view = DocumentView(
        paragraphs=[
            DocParagraph(index=0, text="一、商务响应文件", style="Heading 1", chapter="一、商务响应文件", has_yellow_highlight=False, yellow_text="", page=None),
            DocParagraph(index=1, text="二、技术响应文件", style="Heading 1", chapter="二、技术响应文件", has_yellow_highlight=False, yellow_text="", page=None),
        ],
        tables=[
            DocTable(index=5, chapter="1.公司基本情况", rows=[["技术负责人", "孙勤"]], yellow_cells=[], page=None),
            DocTable(index=31, chapter="3.5人员资证明", rows=[["姓名", "职务"], ["韩涛", "技术员"]], yellow_cells=[], page=None),
        ],
        extras=[],
        images=[],
        chapter_order=["一、商务响应文件", "1.公司基本情况", "二、技术响应文件", "3.5人员资证明"],
        chapter_stats={},
        total_chars=100,
        chapter_parents={
            "1.公司基本情况": {"major": "一、商务响应文件", "chapter_label": "一、商务响应文件", "path": "一、商务响应文件 › 1.公司基本情况"},
            "3.5人员资证明": {"major": "二、技术响应文件", "chapter_label": "二、技术响应文件", "path": "二、技术响应文件 › 3.5人员资证明"},
        },
        has_estimated_pages=False,
    )
    findings = [
        {
            "check_id": "ai_body_semantics",
            "severity": "info",
            "title": "技术负责人不一致",
            "location": "公司基本情况表第8页",
            "table_id": 5,
            "snippet": "",
        },
        {
            "check_id": "proof_personnel_consistency",
            "severity": "warning",
            "title": "韩涛未见劳动合同",
            "location": "人员资质证明（韩涛）",
            "snippet": "表31 人员资证明(韩涛)所附材料清单未见劳动合同",
        },
    ]
    out = enrich_findings_with_document_locators(findings, view)
    assert out[0].get("page_no") is None
    assert "第8页" not in out[0]["location"]
    assert out[0]["chapter_path"] == "一、商务响应文件 › 1.公司基本情况"
    assert out[1]["chapter_label"] == "二、技术响应文件"
    assert "3.5人员资证明" in out[1]["section_label"]
    assert out[1]["doc_order"] > out[0]["doc_order"]

