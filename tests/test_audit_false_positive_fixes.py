"""Regression tests for standalone audit false-positive fixes and multi-line cell pricing."""

from __future__ import annotations

from decimal import Decimal
from io import BytesIO

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from PIL import Image

from company_bid.platform import bid_proof_auditor as bpa
from company_bid.platform import final_bid_ai_review as ai_mod
from company_bid.platform import final_bid_audit as fba
from company_bid.platform import standalone_llm_auditor as sla


def _png_bytes(width: int = 800, height: int = 600, color: tuple[int, int, int] = (230, 235, 240)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def test_docx_toc_sdt_keeps_image_paragraph_index_aligned_and_blocks_cross_chapter_bleed():
    """TOC w:sdt paragraphs must not shift proof image paragraph_index vs DocumentView."""
    doc = Document()

    # Build a Word TOC w:sdt containing 5 TOC paragraphs before actual chapters.
    sdt = OxmlElement("w:sdt")
    sdt_pr = OxmlElement("w:sdtPr")
    doc_part_obj = OxmlElement("w:docPartObj")
    gallery = OxmlElement("w:docPartGallery")
    gallery.set(qn("w:val"), "Table of Contents")
    doc_part_obj.append(gallery)
    sdt_pr.append(doc_part_obj)
    sdt.append(sdt_pr)
    sdt_content = OxmlElement("w:sdtContent")
    for line in ("目录", "7.4 信誉材料\t10", "7.5 人员资质\t12", "7.6.3 企业技术实力\t20", "8.4 质量管理\t30"):
        p_el = OxmlElement("w:p")
        r_el = OxmlElement("w:r")
        t_el = OxmlElement("w:t")
        t_el.text = line
        r_el.append(t_el)
        p_el.append(r_el)
        sdt_content.append(p_el)
    sdt.append(sdt_content)
    doc.element.body.append(sdt)

    doc.add_heading("7.4 信誉材料", level=2)
    doc.add_paragraph("国家企业信用信息公示系统截图说明")
    doc.add_heading("7.6.3 企业技术实力", level=2)
    doc.add_paragraph("(2) 中国腐蚀控制设计资格证书")
    doc.add_picture(BytesIO(_png_bytes(900, 650, (200, 210, 220))))

    view = fba._extract_document_view(doc)
    cands, _ = bpa.extract_bid_proof_candidates(b"", "docx", doc=doc)
    assert len(cands) == 1
    cand = cands[0]
    para_map = {p.index: p for p in view.paragraphs}
    assert cand.paragraph_index in para_map
    assert para_map[cand.paragraph_index].chapter == "7.6.3 企业技术实力"

    scans = [{"paragraph_index": cand.paragraph_index, "chapter": cand.chapter, "text": "证书扫描件"}]
    sla._attach_adjacent_text(scans, view, "docx", sla.SensitivePseudonymizer())
    assert "中国腐蚀控制设计资格证书" in scans[0].get("native_before", "")
    assert "信用信息公示系统" not in scans[0].get("native_before", "")


def test_heading2_splits_chapter_8_and_digest_marks_sampled_omission_gaps():
    """Heading 2 sections like 8.4/8.5 split cleanly and mid-sampling marks non-contiguous gaps."""
    doc = Document()
    doc.add_heading("8.4、质量管理体系与保证措施", level=2)
    for i in range(1, 35):
        doc.add_paragraph(f"8.4.{i} 质量控制细则说明" + ("质量检验流程与记录要求。" * 8))
    doc.add_heading("8.5、安全管理体系与保证措施", level=2)
    doc.add_paragraph("（1）组织机构设置：成立项目安全生产领导小组。")
    doc.add_paragraph("（2）安全岗位职责：落实安全生产责任制。")

    view = fba._extract_document_view(doc)
    assert "8.4、质量管理体系与保证措施" in view.chapter_order
    assert "8.5、安全管理体系与保证措施" in view.chapter_order

    digest = ai_mod._pack_final_bid_digest(view, source_format="docx", max_body_chars=2200)
    sec_84 = next(s for s in digest["sections"] if "8.4" in s["chapter"])
    assert sec_84["truncated"] is True
    assert "此处抽样省略" in sec_84["text"]
    assert "非连续原文" in sec_84["text"]


def test_declared_key_roles_and_pm_credit_convergence_prevent_false_missing_warning():
    """Confirmed PM from tables/personnel module converges false 'missing PM credit screenshot' warnings."""
    doc = Document()
    tbl = doc.add_table(rows=3, cols=2)
    tbl.rows[0].cells[0].text = "项目名称"
    tbl.rows[0].cells[1].text = "2026年管道防腐专业巡检"
    tbl.rows[1].cells[0].text = "项目负责人"
    tbl.rows[1].cells[1].text = "朱桂伟"
    tbl.rows[2].cells[0].text = "法定代表人"
    tbl.rows[2].cells[1].text = "姓名"  # header noise must be filtered out

    view = fba._extract_document_view(doc)
    roles = sla._extract_declared_key_roles(view)
    assert roles == {"项目负责人": ["朱桂伟"]}

    raw_findings = [
        {
            "check_id": "proof_qual_and_credit",
            "severity": "warning",
            "title": "疑似缺少招标要求的企业资质/文件：项目负责人2023年至2025年无行贿犯罪（裁判文书网截图）",
            "detail": "已见第123张查询朱桂伟的检索结果为0篇，但截图未见明确标注朱桂伟为本项目项目负责人。",
        },
        {
            "check_id": "proof_qual_and_credit",
            "severity": "warning",
            "title": "疑似缺少招标要求的企业资质/文件：安全生产许可证",
            "detail": "未在扫描件中检出安全生产许可证。",
        },
    ]
    credit_items = [
        {
            "site": "中国裁判文书网",
            "note": "查询日期 2026-04-27（时效正常）",
            "redacted_excerpt": "当事人：朱桂伟 行贿罪 0 篇",
        }
    ]
    converged = sla._converge_pm_credit_findings(
        raw_findings,
        personnel_items=[{"role": "项目负责人", "name": "朱桂伟"}],
        credit_items=credit_items,
        ocr_pages=[],
        declared_roles=roles,
    )
    assert len(converged) == 1
    assert "安全生产许可证" in converged[0]["title"]


def test_personnel_cross_contradiction_sanitizer_drops_conflicting_parenthetical():
    """Never let one personnel finding claim XX has an attachment while another flags XX missing it."""
    findings = [
        {
            "check_id": "proof_personnel_consistency",
            "severity": "warning",
            "title": "付春辉表列腐蚀与防护工程师（检测）证书未见扫描附件",
            "detail": "表11付春辉行证号B34230430071未见扫描页（同批孙善飞B34230430073、谢超B34230430074均有附件），请补充核对。",
            "snippet": "证号:B34230430071",
        },
        {
            "check_id": "proof_personnel_consistency",
            "severity": "warning",
            "title": "谢超表列腐蚀与防护工程师（检测）证书未见扫描附件",
            "detail": "表11谢超行证号B34230430074未见该证书扫描页，请核对是否漏附。",
            "snippet": "证号:B34230430074",
        },
    ]
    cleaned = sla._sanitize_personnel_cross_contradictions(findings)
    assert "谢超B34230430074均有附件" not in cleaned[0]["detail"]
    assert "B34230430071" in cleaned[0]["detail"]
    assert len(cleaned) == 2


def test_multiline_single_cell_pricing_checks_uppercase_vat_and_missing_tax_amount():
    """Single-cell multiline excl/incl bid quotes with semicolon before lowercase must verify both and flag missing VAT tax amount."""
    doc = Document()
    doc.add_heading("3 报价表", level=1)
    tbl = doc.add_table(rows=4, cols=2)
    tbl.rows[0].cells[0].text = "项目名称"
    tbl.rows[0].cells[1].text = "2026年管道防腐专业巡检"
    tbl.rows[1].cells[0].text = "报价"
    tbl.rows[1].cells[1].text = (
        "总报价：（不包含增值税）\n"
        "（大写）：叁拾玖万肆仟玖佰元；（小写）394900.00 元；\n\n"
        "总报价：（含增值税）\n"
        "（大写）：肆拾壹万捌仟伍佰玖拾肆元；（小写）418594.00元；"
    )
    tbl.rows[2].cells[0].text = "项目负责人"
    tbl.rows[2].cells[1].text = "朱桂伟"
    tbl.rows[3].cells[0].text = "备注"
    tbl.rows[3].cells[1].text = "税率6%"

    view = fba._extract_document_view(doc)
    ctx = fba.AuditContext(
        doc=doc,
        view=view,
        raw_bytes=b"",
        filename="bid.docx",
        source_format="docx",
        ceiling_yuan=Decimal("450000"),
        ceiling_source="上传招标文件自动识别",
        price_terms={
            "basis": "excl",
            "comparison": "lt",
            "ceiling_yuan": 450000.0,
            "separate_tax_amount_quote": "响应函中报价应为包含国家规定的增值税在内的含税价格，同时应列明不含税价格和增值税税额",
        },
    )
    findings, _ = fba._check_pricing_and_arithmetic(ctx)
    assert ctx.pricing_summary["uppercase_checked"] == 2
    assert ctx.pricing_summary["uppercase_mismatches"] == 0
    assert ctx.pricing_summary["tax_checks_done"] == 1
    assert ctx.pricing_summary["tax_amount_checks"] == 1
    assert ctx.pricing_summary["within_ceiling"] is True
    assert any("单列增值税税额" in f["title"] for f in findings)


def test_anonymous_pricing_auditor_strips_identity_keeps_full_tables_and_enforces_guard(tmp_path):
    """Anonymous pricing window sends full untruncated pricing tables with zero identity/PII leak."""
    import json
    from datetime import date
    from company_bid.storage import LocalStore

    doc = Document()
    doc.add_heading("3 报价表", level=1)
    t1 = doc.add_table(rows=5, cols=2)
    t1.rows[0].cells[0].text = "项目名称"
    t1.rows[0].cells[1].text = "2026年管道防腐专业巡检"
    t1.rows[1].cells[0].text = "响应人名称"
    t1.rows[1].cells[1].text = "青岛雅合科技发展有限公司"
    t1.rows[2].cells[0].text = "报价"
    t1.rows[2].cells[1].text = (
        "总报价：（不包含增值税）\n"
        "（大写）：叁拾玖万肆仟玖佰元；（小写）394900.00 元；\n"
        "总报价：（含增值税）\n"
        "（大写）：肆拾壹万捌仟伍佰玖拾肆元；（小写）418594.00元；"
    )
    t1.rows[3].cells[0].text = "项目负责人"
    t1.rows[3].cells[1].text = "朱桂伟"
    t1.rows[4].cells[0].text = "备注"
    t1.rows[4].cells[1].text = "税率6%，联系人电话13800138000，信用代码9137020076670639XH"

    doc.add_heading("4 分项报价明细表", level=1)
    t2 = doc.add_table(rows=25, cols=4)
    t2.rows[0].cells[0].text = "序号"
    t2.rows[0].cells[1].text = "内容"
    t2.rows[0].cells[2].text = "不含税报价(万元)"
    t2.rows[0].cells[3].text = "备注"
    for r_i in range(1, 24):
        t2.rows[r_i].cells[0].text = str(r_i)
        t2.rows[r_i].cells[1].text = f"检测子项 {r_i}"
        t2.rows[r_i].cells[2].text = "1.50"
        t2.rows[r_i].cells[3].text = "按实结算"
    t2.rows[24].cells[0].text = "合计总价"
    t2.rows[24].cells[1].text = "合计总价"
    t2.rows[24].cells[2].text = "39.49"
    t2.rows[24].cells[3].text = "税率6%"

    view = fba._extract_document_view(doc)
    captured_req: dict = {}

    def _mock_http(_endpoint: str, req_body: dict, _secret: str, _timeout: int) -> bytes:
        captured_req["body"] = req_body
        reply = {
            "checked_summary": "已核对[投标单位]的两张完整报价表，发现清单项缺失风险。",
            "findings": [
                {
                    "dimension": "boq_completeness_and_alignment",
                    "severity": "warning",
                    "basis": "bid",
                    "tender_citations": [{"source_id": "招标第13页", "quote": "同时应列明不含税价格和增值税税额"}],
                    "title": "分项报价表明细合计与合计总价不一致",
                    "location": "表2（4 分项报价明细表）",
                    "snippet": "23项×1.50=34.50万元，合计总价填写39.49万元",
                    "detail": "[投标单位]在[本项目]分项表中前23项小计34.50万元，与底部合计总价39.49万元不符。",
                    "suggestion": "请核对是否漏列分项行或合计公式错误。",
                },
                {
                    "dimension": "tax_and_required_components",
                    "severity": "warning",
                    "basis": "bid",
                    "tender_citations": [],
                    "title": "未单列增值税税额",
                    "location": "表1",
                    "snippet": "",
                    "detail": "未单列增值税税额。",
                    "suggestion": "补充税额。",
                },
            ],
        }
        return json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(reply, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 1200, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 1200, "completion_tokens": 220},
        }, ensure_ascii=False).encode("utf-8")

    tender_criteria = {
        "project_name": "2026年管道防腐专业巡检",
        "tender_code": "GWSDFW-2026XB-YWBZZX-89",
        "price_terms": {
            "basis": "excl",
            "comparison": "lt",
            "ceiling_yuan": 450000.0,
            "separate_tax_amount_quote": "同时应列明不含税价格和增值税税额",
        },
        "_per_file_texts": [
            ("tender.pdf", "main", "[招标第13页]\n响应函中报价应为包含国家规定的增值税在内的含税价格，同时应列明不含税价格和增值税税额。项目编号：GWSDFW-2026XB-YWBZZX-89。"),
            ("清单.xlsx", "attachment", "[工作表：工程量清单]\n序号 | 内容 | 数量 | 单位\n1 | 巡检前技术培训 | 1 | 项"),
        ],
    }

    store = LocalStore(tmp_path / "store")
    findings, meta = sla.audit_pricing_anonymous_llm(
        view,
        "docx",
        tender_criteria,
        project_name="2026年管道防腐专业巡检",
        company_name="青岛雅合科技发展有限公司",
        pricing_meta={"canonical_total_yuan": 394900.0, "ceiling_yuan": 450000.0, "within_ceiling": True},
        existing_pricing_findings=[{"check_id": "pricing_and_arithmetic", "title": "请核对报价是否单列增值税税额", "detail": "未定位独立税额"}],
        store=store,
        http_caller=_mock_http,
    )

    assert meta["status"] == "completed"
    assert meta["mode"] == "anonymous_full"
    assert meta["tables_sent"] == 2
    sent_wire = json.dumps(captured_req["body"], ensure_ascii=False)
    # 1. Zero identity or PII leaked to external LLM!
    for forbidden in ("青岛雅合", "朱桂伟", "GWSDFW-2026XB-YWBZZX-89", "2026年管道防腐专业巡检", "13800138000", "9137020076670639XH"):
        assert forbidden not in sent_wire, f"Identity token leaked: {forbidden}"
    # 2. Full untruncated pricing structure & all 25 rows + XLSX BOQ sent intact!
    assert "394900.00" in sent_wire
    assert "418594.00" in sent_wire
    assert "检测子项 23" in sent_wire
    assert "39.49" in sent_wire
    assert "工程量清单" in sent_wire
    # 3. Duplicate of deterministic '单列增值税税额' suppressed, new finding kept & placeholders humanized!
    assert len(findings) == 1
    assert findings[0]["check_id"] == "pricing_and_arithmetic"
    assert findings[0]["source"] == "anonymous_pricing_llm"
    assert "[投标单位]" not in findings[0]["detail"]
    assert "投标人" in findings[0]["detail"]

    # 4. Strict mode skips anonymous pricing LLM with 0 calls
    strict_called = {"n": 0}
    def _never_price(_endpoint, req_body, _secret, _timeout):
        msg = json.dumps(req_body, ensure_ascii=False)
        if "独立匿名报价直审窗口" in msg:
            strict_called["n"] += 1
        return json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"findings": [], "checked_summary": ""})}}],
            "usage": {"prompt_tokens": 500, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 500, "completion_tokens": 40},
        }).encode("utf-8")

    enhanced = sla.enhance_proof_audit_with_llm(
        {}, [], view, tender_criteria, date(2026, 4, 29), None,
        store=store, source_format="docx", company_name="青岛雅合科技发展有限公司",
        strict_pricing_redaction=True, http_caller=_never_price,
    )
    assert strict_called["n"] == 0
    assert enhanced["llm_audit"]["modules"]["pricing_audit"]["status"] == "skipped"
    assert enhanced["llm_audit"]["modules"]["pricing_audit"]["reason"] == "strict_pricing_redaction"


def test_identity_leak_guard_blocks_outbound_pricing_call_if_company_remains():
    """Hard identity leak gate must abort before HTTP if bidder name or PII ever slips through."""
    import pytest

    with pytest.raises(sla.ScopedAuditLLMError) as exc_info:
        sla.verify_no_identity_leaked_in_pricing_payload(
            {"anonymized_pricing_tables": [{"rows": [["响应人", "青岛雅合科技发展有限公司"]]}]},
            {"bidder_names": ["青岛雅合科技发展有限公司"], "bidder_stems": ["青岛雅合"]},
        )
    assert exc_info.value.code == "identity_leak_guard"


def test_fit_first_packer_eliminates_silent_table_truncation_and_guards_omissions():
    """Pillars 1 & 2: 36-row table stays 100% intact when fitting; oversized table emits explicit sentinel & post-guard blocks omission FP."""
    from company_bid.platform.audit_text_packer import (
        filter_truncated_omission_findings,
        pack_table_bounded,
    )
    from company_bid.platform.final_bid_ai_review import _pack_final_bid_digest
    from company_bid.platform.final_bid_audit import DocParagraph, DocTable, DocumentView

    # 1. 36-row personnel table (like real Table 11) MUST NOT be chopped at row 18!
    rows_36 = [["层级", "职务", "姓名", "职称", "证书名称"]]
    names = ["朱桂伟", "高桂飞", "孙善飞", "张胜国", "姜刚", "卢少同", "付春辉", "张照东", "黄振萌", "王力志", "谢超"]
    for i in range(35):
        nm = names[i % len(names)]
        rows_36.append(["项目组", "技术员", nm, "中级工程师", f"证书-{i+1}"])

    view = DocumentView(
        paragraphs=[DocParagraph(1, "7.5.1拟投入项目人员汇总表", "", "人员汇总说明", False, "", page=None)],
        tables=[DocTable(11, "7.5.1拟投入项目人员汇总表", rows_36, yellow_cells=[], page=None)],
        extras=[],
        images=[],
        chapter_order=["7.5.1拟投入项目人员汇总表"],
        chapter_stats={"7.5.1拟投入项目人员汇总表": {"paragraphs": 1, "tables": 1, "chars": 6, "images": 0, "todos": 0}},
        total_chars=6,
    )
    digest = _pack_final_bid_digest(view, source_format="docx")
    t11 = digest["key_tables"][0]
    assert t11["truncated"] is False
    assert t11["total_rows"] == 36 and t11["shown_rows"] == 36
    assert "谢超" in t11["rows"] and "证书-35" in t11["rows"]
    assert digest["stats"]["truncation_notices"] == []

    # 2. Genuinely oversized 200-row table -> whole-row head+tail trim + explicit sentinel + post-guard blocks omission FP!
    big_rows = [["序号", "姓名", "证书", "备注"]] + [
        [str(i), f"成员{i}", f"执业资格证书编号-CERT-{i:04d}", "说明文本" * 10]
        for i in range(1, 201)
    ]
    packed_big = pack_table_bounded(
        big_rows,
        location="表11（7.5.1拟投入项目人员汇总表）",
        table_index=11,
        chapter="7.5.1拟投入项目人员汇总表",
        max_chars=1800,
        prefer_head_tail=True,
    )
    assert packed_big is not None
    assert packed_big["truncated"] is True
    assert packed_big["total_rows"] == 201
    assert packed_big["omitted_rows"] > 0
    assert "严禁据此断言本表漏列条目" in packed_big["rows"]
    assert "成员200" in packed_big["rows"]  # head+tail preserves bottom row!

    # Double-lock post-guard intercepts LLM "漏列/未列全" false positive targeting truncated Table 11
    llm_findings = [
        {
            "check_id": "ai_body_semantics",
            "severity": "warning",
            "title": "【填报与表证核验】表11拟投入人员汇总表未列全后面4人",
            "location": "表11（7.5.1拟投入项目人员汇总表）",
            "detail": "表11只列了前7人，遗漏了谢超等人。",
        },
        {
            "check_id": "ai_body_semantics",
            "severity": "warning",
            "title": "【填报与表证核验】表5账号栏填成了营业执照号",
            "location": "表5 公司基本情况",
            "detail": "账号栏与营业执照号完全相同。",
        },
    ]
    kept, guard_notes = filter_truncated_omission_findings(
        llm_findings,
        [{"kind": "table", "label": "表11（7.5.1拟投入项目人员汇总表）", "table_index": 11}],
    )
    assert len(kept) == 1
    assert "表5账号栏" in kept[0]["title"]
    assert len(guard_notes) == 1 and "表11" in guard_notes[0]


def test_dual_window_body_split_cross_module_fact_digest_and_long_tech_chunking(tmp_path):
    """Pillars 3 & 4: multi-chapter bid splits into parallel body_commercial + body_technical with full roster digest & bounded tech chunking."""
    import json
    from datetime import date
    from docx import Document
    from company_bid.platform.final_bid_audit import _extract_document_view
    from company_bid.storage import LocalStore

    doc = Document()
    doc.add_heading("2 公司基本情况", level=1)
    doc.add_paragraph("本公司严格响应本项目各项商业及资格条件，保证所填基本情况真实准确。" * 10)
    t_info = doc.add_table(rows=2, cols=2)
    t_info.rows[0].cells[0].text, t_info.rows[0].cells[1].text = "营业执照号", "9137020076670639XH"
    t_info.rows[1].cells[0].text, t_info.rows[1].cells[1].text = "账号", "9137020076670639XH"

    doc.add_heading("7.5.1拟投入项目人员汇总表", level=1)
    t_pers = doc.add_table(rows=6, cols=5)
    t_pers.rows[0].cells[0].text = "层级"
    t_pers.rows[0].cells[1].text = "职务"
    t_pers.rows[0].cells[2].text = "姓名"
    t_pers.rows[0].cells[3].text = "职称"
    t_pers.rows[0].cells[4].text = "证书名称"
    for idx, (role, nm, cert) in enumerate([
        ("项目负责人", "朱桂伟", "AMPP CP3"),
        ("技术负责人", "高桂飞", "AMPP CP3"),
        ("安全负责人", "孙善飞", "CPL2"),
        ("技术员", "张照东", "AMPP CP2"),
        ("资料员", "谢超", "CPL2"),
    ], 1):
        t_pers.rows[idx].cells[0].text = "项目组"
        t_pers.rows[idx].cells[1].text = role
        t_pers.rows[idx].cells[2].text = nm
        t_pers.rows[idx].cells[3].text = "中级工程师"
        t_pers.rows[idx].cells[4].text = cert

    doc.add_heading("11 承诺函", level=1)
    doc.add_paragraph("14. 本项目经理  在本项目服务期间，不在其他项目中担任项目经理。" * 4)

    doc.add_heading("8.1 专业现场巡检方案", level=1)
    doc.add_paragraph("本项目组建3个巡检小组开展埋地管道阴极保护与杂散电流系统巡检作业。" * 25)
    doc.add_heading("8.4.5 关键技术服务质量保证措施", level=1)
    doc.add_paragraph("关键岗位持有AMPP CP2/CP3/CP4及高级工程师以上资质，确保现场检测质量达标。" * 20)

    view = _extract_document_view(doc)
    store = LocalStore(tmp_path / "store")
    seen_ops: dict[str, dict] = {}
    sub_events: list[tuple[str, str]] = []

    def _mock_caller(_endpoint, req_body, _secret, _timeout):
        sys_txt = req_body["messages"][0]["content"]
        usr_obj = json.loads(req_body["messages"][1]["content"])
        if "商务函件、填报与表证" in sys_txt:
            seen_ops["body_commercial"] = usr_obj
            resp_obj = {
                "findings": [{
                    "dimension": "form_and_fact_consistency",
                    "severity": "warning",
                    "basis": "bid",
                    "title": "表5账号栏填成营业执照号",
                    "location": "表5 公司基本情况",
                    "snippet": "账号:9137020076670639XH",
                    "detail": "账号栏与营业执照号一致。",
                    "suggestion": "请改为银行账号。",
                }],
                "checked_summary": "",
            }
        else:
            seen_ops["body_technical"] = usr_obj
            resp_obj = {
                "findings": [{
                    "dimension": "form_and_fact_consistency",
                    "severity": "warning",
                    "basis": "bid",
                    "title": "8.4.5宣称持有CP4但人员表最高仅CP3",
                    "location": "8.4.5 关键技术服务质量保证措施",
                    "snippet": "关键岗位持有AMPP CP2/CP3/CP4",
                    "detail": "全员证书清单未见CP4。",
                    "suggestion": "修正为实际持证等级。",
                }],
                "checked_summary": "",
            }
        return json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(resp_obj, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 1200, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 1200, "completion_tokens": 180},
        }).encode("utf-8")

    findings, meta = sla.audit_body_semantics_llm(
        view,
        "docx",
        {"project_name": "2026年管道防腐专业巡检"},
        project_name="2026年管道防腐专业巡检",
        company_name="青岛雅合科技发展有限公司",
        store=store,
        http_caller=_mock_caller,
        on_sub_module_event=lambda k, st, _d: sub_events.append((k, st)),
    )

    assert meta["split_mode"] == "dual_window"
    assert set(seen_ops) == {"body_commercial", "body_technical"}
    assert len(findings) == 2
    # Both windows receive the COMPLETE 5-person structured roster & cert set, and neither receives raw personnel table dump!
    for op_name, pay in seen_ops.items():
        roster = pay["cross_module_fact_digest"]["personnel_roster_full"]
        assert roster["total_persons"] == 5, op_name
        assert "谢超" in " ".join(roster["persons"])
        assert "AMPP CP3" in roster["all_declared_certificates"]
        assert "AMPP CP4" not in roster["all_declared_certificates"]
        raw_tbl_locs = [t["location"] for t in pay["final_bid_body"]["key_tables"]]
        assert not any("拟投入项目人员汇总表" in loc for loc in raw_tbl_locs), op_name
    # Commercial window sees 表5 & 11承诺函, technical window sees 8.1 & 8.4.5
    assert any("公司基本情况" in t["location"] for t in seen_ops["body_commercial"]["final_bid_body"]["key_tables"])
    assert any("8.4.5" in s["chapter"] for s in seen_ops["body_technical"]["final_bid_body"]["sections"])
    assert ("body_commercial", "done") in sub_events and ("body_technical", "done") in sub_events


def test_blank_role_slot_rule_intentional_wps_boundary_and_non_pricing_xlsx_filter():
    """Review fixes: deterministic blank PM name check + dedupe, intentional WPS skip to boundary strip, and filtering non-pricing XLSX."""
    from company_bid.platform.final_bid_audit import AuditContext, DocParagraph, DocumentView, _check_placeholders_and_refs
    from company_bid.platform.standalone_bid_audit import _merge_proof_checks_into_report

    # 1. Deterministic blank PM slot catches missing name without false-positiving on filled name or signature lines
    view = DocumentView(
        paragraphs=[
            DocParagraph(1, "11 承诺函", "", "14. 本项目经理  在本项目服务期间，不在其他项目中担任项目经理。", False, "", page=None),
            DocParagraph(2, "11 承诺函", "", "15. 本项目经理朱桂伟在本项目服务期间，履职尽责。", False, "", page=None),
            DocParagraph(3, "3 报价表", "", "项目负责人：          （签字）", False, "", page=None),
        ],
        tables=[],
        extras=[],
        images=[],
        chapter_order=["11 承诺函", "3 报价表"],
        chapter_stats={},
        total_chars=80,
    )
    ctx = AuditContext(doc=None, view=view, raw_bytes=b"", filename="bid.docx", source_format="docx")
    ph_findings, _ = _check_placeholders_and_refs(ctx)
    assert len(ph_findings) == 1
    assert ph_findings[0]["title"] == "承诺条款中拟任项目经理/负责人姓名留空"
    assert ph_findings[0]["severity"] == "warning"

    # 2. Intentional WPS skip (moved to Delivery Tools) records into unverified_items without adding a warning finding,
    #    and truncation_notices propagate into unverified_items while ai_body_semantics count matches actual findings!
    base_report = {
        "overall_status": "warning",
        "checks": [
            {"check_id": "placeholders_and_refs", "label": "占位符", "category": "placeholders", "status": "warning", "blocker_count": 0, "warning_count": 1, "info_count": 0, "summary": "检出 1 处人名空槽"},
            {"check_id": "wps_and_layout", "label": "目录与图片", "category": "layout_fields", "status": "pass", "blocker_count": 0, "warning_count": 0, "info_count": 0, "summary": "图片清晰度未见低清异常"},
        ],
        "findings": list(ph_findings),
        "pricing": {"within_ceiling": True},
    }
    proof_audit = {
        "ocr": {"status": "completed", "message": "完成"},
        "performance": {"counts": {"total": 0}},
        "qualifications": [],
        "credit_screenshots": [],
        "personnel": [],
        "findings": [
            {
                "check_id": "ai_body_semantics",
                "severity": "warning",
                "title": "【填报与表证核验】11承诺函项目经理姓名未填",
                "location": "11 承诺函 第14条",
                "detail": "项目经理姓名留空。",
            }
        ],
        "llm_audit": {
            "status": "completed",
            "truncation_notices": ["表99 共 240 行，超长折叠省略 80 行，请人工核对省略行内容"],
            "modules": {
                "body_semantics": {"status": "completed", "finding_count": 5},  # stale pre-dedupe count
            },
        },
    }
    merged = _merge_proof_checks_into_report(
        base_report,
        proof_audit,
        wps_result={"status": "skipped", "error_reason": None, "intentional_out_of_scope": True},
        source_format="docx",
    )
    # No spurious WPS warning finding!
    assert not any(f["check_id"] == "wps_and_layout" for f in merged["findings"])
    # Blank PM name deduplicated cleanly (keeps richer LLM one, drops duplicate rule one)
    assert len(merged["findings"]) == 1
    assert merged["findings"][0]["check_id"] == "ai_body_semantics"
    # ai_body_semantics summary reflects ACTUAL post-dedupe count (1, not stale 5!)
    body_chk = next(c for c in merged["checks"] if c["check_id"] == "ai_body_semantics")
    assert "检出 1 项" in body_chk["summary"]
    # Both WPS boundary and truncation notice surface in unverified_items!
    assert any("交标工具" in x for x in merged["unverified_items"])
    assert any("表99" in x for x in merged["unverified_items"])

    # 3. Non-pricing internal signoff Excel sheet filtered out of anonymous pricing tender sources
    tender_sources, _ = sla._pack_anonymous_pricing_tender(
        {
            "_per_file_texts": [
                ("终审汇总签字表.xlsx", "attachment", "[工作表：终审汇总签字表]\n项目终审签字表\n项目名称：其他项目\n开标时间：2025年12月31日\n评审委员签字：张三"),
                ("工程量清单.xlsx", "attachment", "[工作表：分项报价清单]\n序号 | 名称 | 计量单位 | 数量 | 综合单价 | 合价 | 不含税总价\n1 | 巡检 | 项 | 1 | 1000 | 1000"),
            ]
        },
        {"bidder_names": [], "bidder_stems": [], "purchaser_names": [], "project_names": [], "tender_codes": [], "person_names": []},
    )
    joined_tender = "\n".join(tender_sources.values())
    assert "终审汇总签字表" not in joined_tender
    assert "分项报价清单" in joined_tender


def test_standalone_audit_v3_polish_dedupe_fin_audit_filter_and_strict_signoff_xlsx():
    """Verify V3 polish: cross-window subset merge (#16/#26), fin-audit filter (#15), and strict signoff XLSX filter."""
    # 1. Cross-window subset/superset merge (8.4.8+10 lifetime warranty absorbs standalone 8.4.8 lifetime warranty)
    merged = sla._dedupe_body_window_findings([
        {
            "dimension": "risky_overcommitments",
            "severity": "warning",
            "title": "【高风险承诺】“终身负责/终身技术支持”等承诺超出合同12个月质量保证期",
            "location": "8.4.8 质量承诺第(5)条；10 售后服务承诺第(3)(7)条",
            "detail": "合同质保期12个月，投标承诺终身负责与终身技术支持，超出合同约定。",
            "snippet": "对全部成果提供终身技术支持",
        },
        {
            "dimension": "risky_overcommitments",
            "severity": "warning",
            "title": "【高风险承诺】「对项目质量终身负责」超出合同12个月质量保证期",
            "location": "8.4.8 质量承诺 第(5)条",
            "detail": "8.4.8 终身负责超出合同12个月质保期。",
            "snippet": "(5)对项目质量终身负责",
        },
    ])
    assert len(merged) == 1
    assert "10 售后服务承诺" in merged[0]["location"]

    # 2. Financial audit statement inline scans filtered out of body_commercial, while bank permit & floating letter stay!
    assert sla._is_financial_audit_statement_scan({
        "chapter": "7.3.2 财务审计报告",
        "docx_placement": "inline",
        "redacted_text": "现金流量表\n2025年度\n编制单位：青岛[模糊]维康科技发展有限公司\n经营活动产生的现金流量净额",
    }) is True
    assert sla._is_financial_audit_statement_scan({
        "chapter": "7.3.1 财务承诺函",
        "docx_placement": "in_front_of_text",
        "redacted_text": "财务承诺函 资产负债表承诺真实有效",
    }) is False
    assert sla._is_financial_audit_statement_scan({
        "chapter": "2 公司基本情况",
        "docx_placement": "inline",
        "redacted_text": "开户许可证 基本存款账户 账号 37101985110051003781",
    }) is False

    # 3. Internal signoff Excel sheet with `含税`/`不含税` text is STILL filtered out when lacking itemized BOQ columns!
    sources, _ = sla._pack_anonymous_pricing_tender(
        {
            "_per_file_texts": [
                (
                    "终审表.xlsx",
                    "attachment",
                    "[工作表：终审汇总签字表]\n项目终审签字表\n项目限价：| 935.3820 万元(R含税 £不含税)\n"
                    "审核项 | 审核内容 | 审核意见 | 备注\n废标项(详见sheet2废标项) | 价格形式",
                ),
            ]
        },
        {"bidder_names": [], "bidder_stems": [], "purchaser_names": [], "project_names": [], "tender_codes": [], "person_names": []},
    )
    assert "终审汇总签字表" not in "\n".join(sources.values())


def test_cross_module_anti_truncation_tender_unpack_final_review_intake_and_enricher(tmp_path):
    """Verify Plan A rollout across Tender Unpack, XLSX reader, Final Bid AI Review, Archive Intake, and Batch Enricher."""
    import io
    import json
    import zipfile
    from company_bid.platform.archive_assistant_intake import _model_payload
    from company_bid.platform.archive_batch_enricher import MAX_PROMPT_CHARS, PlannedEntity, _assemble_prompt_payload
    from company_bid.platform.bid_proof_auditor import _read_xlsx_bytes_text
    from company_bid.platform.final_bid_ai_review import _extract_targeted_tender_digest
    from company_bid.platform.tender_unpack import _enrich_unpack_with_llm
    from company_bid.storage import LocalStore

    # 1. XLSX reader: 800-row sheet stays 100% intact (no old 600-row silent drop!)
    rows_xml = "".join(
        f'<row r="{i}"><c r="A{i}" t="inlineStr"><is><t>分项-{i}</t></is></c><c r="B{i}"><v>{i * 10}</v></c></row>'
        for i in range(1, 801)
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="工程量清单" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>{rows_xml}</sheetData></worksheet>')
    x_text, sc = _read_xlsx_bytes_text(buf.getvalue())
    assert sc == 1
    assert "分项-800" in x_text and "8000" in x_text

    # 2. Tender Unpack mega-tender (>155K chars) triggers dual-window supplement and merges tail ★ redlines!
    pages_txt = []
    for pno in range(1, 121):
        if pno <= 5:
            pages_txt.append(f"[招标第{pno}页]\n项目名称：超长招标项目测试 最高限价：100万元 资格要求：二级资质。")
        elif pno == 118:
            pages_txt.append(f"[招标第{pno}页]\n★ 合同违约条款：交付延期每日扣款千分之五，且含甲供材料清单。")
        else:
            pages_txt.append(f"[招标第{pno}页]\n一般技术说明与标准规范条文第{pno}页。" + ("详细技术要求说明内容。" * 150))
    mega_tender = "\n\n".join(pages_txt)
    assert len(mega_tender) > 165_000
    seen_ops: list[str] = []

    def _mock_unpack_caller(_ep, req_body, _sec, _to):
        sys_txt = req_body["messages"][0]["content"]
        if "后半本/合同与技术规范补充窗口" in sys_txt:
            seen_ops.append("tender_unpack_tail")
            out = {
                "disqualification_items": [{
                    "category": "工期与商务",
                    "clause": "★ 合同违约条款：交付延期每日扣款千分之五",
                    "owner_role": "商务",
                    "source_location": "招标第118页",
                    "source_quote": "交付延期每日扣款千分之五",
                }],
                "required_formats": [],
                "risk_alerts": ["第118页存在甲供材料清单，报价严禁重复计价"],
            }
        else:
            seen_ops.append("tender_unpack")
            out = {
                "project_name": "超长招标项目测试",
                "ceiling_wan": 100.0,
                "disqualification_items": [{
                    "category": "资格审查",
                    "clause": "须具备二级资质",
                    "owner_role": "商务",
                    "source_location": "招标第1页",
                    "source_quote": "资格要求：二级资质",
                }],
                "scoring_items": [],
                "qualification_checklist": [],
                "required_formats": [],
                "risk_alerts": ["最高限价100万元"],
            }
        return json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(out, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 1000, "completion_tokens": 200},
        }).encode("utf-8")

    unpack_res = _enrich_unpack_with_llm(
        mega_tender,
        {"source_files": ["mega.pdf"]},
        store=LocalStore(tmp_path / "unpack_store"),
        http_caller=_mock_unpack_caller,
    )
    assert set(seen_ops) == {"tender_unpack", "tender_unpack_tail"}
    assert unpack_res["llm_meta"]["dual_window"] is True
    assert any("千分之五" in d["clause"] for d in unpack_res["disqualification_items"])
    assert any("甲供材料" in r for r in unpack_res["risk_alerts"])

    # 3. Final Bid AI Review tender digest: 35K tender passes 100% verbatim without [:650] micro-chopping!
    medium_tender = "招标条款全文。" * 4500 + "\n结尾关键条款：质保期24个月。"
    td = _extract_targeted_tender_digest([("主招标文件", medium_tender)], max_chars=56_000)
    assert td["truncated"] is False
    assert td["truncation_notices"] == []
    assert "质保期24个月" in td["overview"]

    # 4. Archive Assistant Intake: 3500-char social security sheet stays 100% intact (bottom recent month + branch footnote survive!)
    ss_long = (
        "甘肃省社会保险个人参保证明\n参保人：吴宗祥\n"
        + "\n".join(f"2024{m:02d} | 养老保险 | 4600 | 正常缴费 | 单位编号6210000246296 | 缴费明细记录" for m in range(1, 13))
        + "\n"
        + ("历史明细行补充内容数据表格。" * 180)
        + "\n202605 | 6210000246296 | 企业养老 | 正常缴费\n说明：6210000246296为青岛雅合科技发展有限公司甘肃分公司（参保）"
    )
    intake_payload = _model_payload(
        [{"page_id": "p1", "filename": "ss.pdf", "relative_path": "ss.pdf", "physical_page": 1}],
        {"p1": {"text": ss_long}},
        [],
        "归组入库",
    )
    assert "202605" in intake_payload["pages"][0]["text"]
    assert "甘肃分公司" in intake_payload["pages"][0]["text"]
    assert intake_payload["pages"][0].get("truncated") is None

    # 5. Archive Batch Enricher: 6000-char contract page stays 100% verbatim when fitting inside MAX_PROMPT_CHARS,
    #    and preserves bottom red-seal/date via head+tail when genuinely exceeding MAX_PROMPT_CHARS!
    pe = PlannedEntity(
        entity_id="e1", group_key="k1", title="测试合同", contract_code="HT-01",
        sign_year=2025, verification_status="auto_indexed", ledger_facts={}, doc_count=1,
    )
    long_page = "合同第一条 服务范围\n" + ("条款正文内容说明。" * 650) + "\n甲方盖章 乙方盖章 签订日期：2025-11-18"
    p_str, _ = _assemble_prompt_payload(pe, [{
        "document_id": "d1", "filename": "c.pdf", "page_no": 1, "total_doc_pages": 1,
        "has_red_seal": True, "text": long_page, "pre_role": "合同签章页", "pre_priority": 99,
    }])
    p_obj = json.loads(p_str)
    assert "2025-11-18" in p_obj["pages"][0]["text"]
    assert p_obj["pages"][0].get("truncated") is None
    assert "omitted_pages_count" not in p_obj

    # Force genuine overflow > MAX_PROMPT_CHARS -> head+tail preserves tail seal date + explicit omitted_pages_count!
    overflow_pages = [
        {
            "document_id": "d1", "filename": "huge.pdf", "page_no": i, "total_doc_pages": 60,
            "has_red_seal": i == 60,
            "text": (f"第{i}页首部 " + ("条款正文。" * 1500) + f" 第{i}页尾部落款2025-12-01"),
            "pre_role": "合同签章页" if i == 60 else "通用/专用条款",
            "pre_priority": 99 if i == 60 else 20,
        }
        for i in range(1, 61)
    ]
    over_str, _ = _assemble_prompt_payload(pe, overflow_pages)
    over_obj = json.loads(over_str)
    assert len(over_str) <= MAX_PROMPT_CHARS + 8000
    assert over_obj.get("omitted_pages_count", 0) > 0
    p60 = next(blk for blk in over_obj["pages"] if blk["page_no"] == 60)
    assert "第60页尾部落款2025-12-01" in p60["text"]
    assert p60.get("truncated") is True


def test_multi_round_qa_bugfixes_buckets_privacy_credit_url_and_unpack_fallback(tmp_path):
    """Regression suite for real bugs caught during multi-round live E2E verification."""
    import pytest
    from company_bid.platform.bid_proof_auditor import _classify_bucket
    from company_bid.platform.tender_unpack import _enrich_unpack_with_llm
    from company_bid.storage import LocalStore

    # 1. Bucket routing: HSE负责人 / 竣工资料负责人 / 姓名+职务 inside 施工方案 -> personnel;
    #    全国建筑市场监管公共服务平台 -> credit; 项目经理同类业绩 -> performance!
    assert _classify_bucket("5.2HSE负责人-邵辰硕", "299 / 5.2HSE负责人-邵辰硕", top_chapter="六、施工方案") == "personnel"
    assert _classify_bucket("5.2HSE负责人-邵辰硕", "300 / 姓名 职务", top_chapter="六、施工方案") == "personnel"
    assert _classify_bucket("5.5 竣工资料负责人-谢超", "321 / 姓名 职务", top_chapter="六、施工方案") == "personnel"
    assert _classify_bucket('5.“全国建筑市场监管公共服务平台”网站查询截图', "279 / 查询截图", top_chapter="五、其他材料") == "credit"
    assert _classify_bucket("6.3项目经理近年完成的同类项目", "", top_chapter="六、业绩") == "performance"

    # 2. Credit site canonicalization strips parenthetical URLs
    assert (
        sla._canonical_credit_site("全国建筑市场监管公共服务平台（http://jzsc.mohurd.gov.cn/asite/jsbpp/index）")
        == "全国建筑市场监管公共服务平台"
    )
    assert sla._canonical_credit_site("某市信用平台(https://credit.example.gov.cn)") == "某市信用平台"

    # 3. Pricing anonymization strips URL, address, postcode, contacts & team names without over-masking BOQ terms
    terms = {
        "bidder_names": ["示范科技有限公司"],
        "bidder_stems": ["示范科技"],
        "purchaser_names": [],
        "project_names": [],
        "tender_codes": [],
        "person_names": ["孙善飞", "谢超"],
    }
    raw_txt = (
        "地址:山东省青岛市城阳区双桥路7号 网址:http://www.yahecp.com 邮编:266000 "
        "联系人:庞洪晨 5.技术员—孙善飞 8.技术员--谢超 "
        "项目特征：阴保改造；注册造价工程师核对综合单价。"
    )
    anon = sla._anonymize_pricing_text(raw_txt, terms)
    for bad in ("双桥路", "yahecp", "266000", "庞洪晨", "孙善飞", "谢超"):
        assert bad not in anon
    for good in ("项目特征", "注册造价工程师", "综合单价"):
        assert good in anon
    sla.verify_no_identity_leaked_in_pricing_payload({"text": anon}, terms)
    # Hard gate rejects leaked URL!
    with pytest.raises(sla.ScopedAuditLLMError) as exc_info:
        sla.verify_no_identity_leaked_in_pricing_payload({"text": "网址:https://www.yahecp.com"}, terms)
    assert exc_info.value.code == "identity_leak_guard"

    # 4. Tender unpack fallback surfaces explicit warning in coverage_notices (never silent!)
    def _failing_caller(_ep, _body, _sec, _to):
        import json as _json
        return _json.dumps({
            "choices": [{"finish_reason": "length", "message": {"content": "{\"project_name\": \"trunc"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 32000},
        }).encode("utf-8")

    fb = _enrich_unpack_with_llm(
        "项目名称：测试项目\n最高限价：100万元",
        {"source_files": ["t.docx"]},
        store=LocalStore(tmp_path / "fb_store"),
        http_caller=_failing_caller,
    )
    assert fb["llm_meta"]["status"] != "completed"
    assert fb.get("coverage_notices") and any("未完成" in n for n in fb["coverage_notices"])

    # 5. Hydrated _per_file_texts on 720-row XLSX feeds straight into anonymous pricing tender sources (no 600-row drop!)
    import io
    import zipfile
    rows_xml = "".join(
        f'<row r="{i}"><c r="A{i}" t="inlineStr"><is><t>IT服务分项-{i}</t></is></c>'
        f'<c r="B{i}" t="inlineStr"><is><t>项</t></is></c>'
        f'<c r="C{i}"><v>1</v></c><c r="D{i}"><v>1000</v></c><c r="E{i}"><v>1000</v></c></row>'
        for i in range(2, 722)
    )
    hdr_xml = '<row r="1"><c r="A1" t="inlineStr"><is><t>项目名称</t></is></c><c r="B1" t="inlineStr"><is><t>单位</t></is></c><c r="C1" t="inlineStr"><is><t>数量</t></is></c><c r="D1" t="inlineStr"><is><t>综合单价</t></is></c><c r="E1" t="inlineStr"><is><t>合价</t></is></c></row>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="工程量清单" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>{hdr_xml}{rows_xml}</sheetData></worksheet>')
    from company_bid.platform.bid_proof_auditor import extract_tender_bundle_criteria
    hyd = extract_tender_bundle_criteria([("it_boq_720rows.xlsx", buf.getvalue())], store=LocalStore(tmp_path / "hyd_store"), run_ocr=False, include_full_text=True)
    assert hyd.get("_per_file_texts")
    pr_sources, pr_trunc = sla._pack_anonymous_pricing_tender(
        {"_per_file_texts": hyd["_per_file_texts"]},
        {"bidder_names": [], "bidder_stems": [], "purchaser_names": [], "project_names": [], "tender_codes": [], "person_names": []},
    )
    pr_joined = "\n".join(pr_sources.values())
    assert "IT服务分项-721" in pr_joined
    assert pr_trunc is False





