"""Offline deterministic regression tests for 2026-12-18 final-bid audit Wave 1 & Wave 2 fixes.

All fixtures are constructed in-memory (DOCX/PNG/plain text) with fake stores and mocked
LLM/vision transports. No network, database, or private company files are used.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from io import BytesIO
import json
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from PIL import Image
import pytest

from company_bid.platform import audit_harvest
from company_bid.platform import bid_proof_auditor
from company_bid.platform import final_bid_ai_review
from company_bid.platform import final_bid_audit as fba
from company_bid.platform import standalone_audit_progress as sap
from company_bid.platform import standalone_bid_audit
from company_bid.platform import standalone_bid_audit_api as api
from company_bid.platform import standalone_llm_auditor as sla


class _FakeStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def resolve(self, rel: str) -> Path:
        return self.root / rel


def _atomic_json(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _para(
    index: int,
    chapter: str,
    text: str,
    *,
    style: str = "Normal",
    has_yellow: bool = False,
    yellow_text: str = "",
) -> fba.DocParagraph:
    return fba.DocParagraph(
        index=index,
        chapter=chapter,
        style=style,
        text=text,
        has_yellow_highlight=has_yellow,
        yellow_text=yellow_text,
    )


def _make_view(paragraphs, *, tables=None, extras=None) -> fba.DocumentView:
    paras = list(paragraphs)
    tables = list(tables or [])
    extras = list(extras or [])
    chapters = ["封面/前置"]
    for p in paras:
        if p.chapter not in chapters:
            chapters.append(p.chapter)
    stats = {
        ch: {"paragraphs": 0, "tables": 0, "chars": 0, "images": 0}
        for ch in chapters
    }
    for p in paras:
        stats[p.chapter]["paragraphs"] += 1
        stats[p.chapter]["chars"] += len(p.text)
    return fba.DocumentView(
        paragraphs=paras,
        tables=tables,
        extras=extras,
        images=[],
        chapter_order=chapters,
        chapter_stats=stats,
        total_chars=sum(len(p.text) for p in paras),
        unaccepted_revisions=0,
    )


def _ctx(view: fba.DocumentView, **kwargs) -> fba.AuditContext:
    return fba.AuditContext(
        doc=None,
        view=view,
        raw_bytes=b"",
        filename="bid.docx",
        source_format="docx",
        **kwargs,
    )


def _redact_pricing(text: str, **kwargs):
    fn = getattr(
        final_bid_ai_review,
        "_redact_bid_pricing_text",
        final_bid_ai_review.redact_bid_pricing_text,
    )
    return fn(text, **kwargs)


def _png_bytes(width: int = 1600, height: int = 900) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), "white").save(buf, format="PNG")
    return buf.getvalue()


def _tender_criteria_from_text(text: str, filename: str = "tender.txt") -> dict:
    return bid_proof_auditor.extract_tender_bundle_criteria(
        [(filename, text.encode("utf-8"))],
        run_ocr=False,
    )


# ---------------------------------------------------------------------------
# W1-A: parameter validation & precision source
# ---------------------------------------------------------------------------


def test_parse_ceiling_rejects_invalid_values():
    for raw in ("NaN", "Infinity", "-1", "0", "1e5", "12.1234567", "abc"):
        val, err = api._parse_ceiling(raw)
        assert val is None, raw
        assert err is not None and err.status_code == 422, raw


def test_parse_ceiling_accepts_six_decimal_precision():
    for raw, expected in (("89.999999", "89.999999"), ("95.123456", "95.123456")):
        val, err = api._parse_ceiling(raw)
        assert err is None
        assert val == Decimal(expected)
        assert val.as_tuple().exponent == -6
    assert api._parse_ceiling("")[0] is None
    assert api._parse_ceiling("   ")[1] is None


def test_parse_deadline_validation():
    for raw in ("2026-02-30", "2026-13-01", "2026/05/01", "2026-5-1"):
        dt, err = api._parse_deadline(raw)
        assert dt is None, raw
        assert err is not None and err.status_code == 422, raw
    dt, err = api._parse_deadline("2026-06-15")
    assert err is None
    assert dt == date(2026, 6, 15)


def test_merge_proof_checks_preserves_uncomparable_warning():
    report = {
        "pricing": {"within_ceiling": None},
        "checks": [
            {
                "check_id": "pricing_and_arithmetic",
                "label": "报价大小写、三处一致、限价与算术",
                "category": "pricing",
                "status": "fail",
                "blocker_count": 1,
                "warning_count": 0,
                "info_count": 0,
                "summary": "检出 1 项报价/限价/算术异常",
            }
        ],
        "findings": [
            {
                "check_id": "pricing_and_arithmetic",
                "category": "pricing",
                "severity": "blocker",
                "title": "分项报价单价×数量≠合价",
                "location": "分项报价表 · 第 2 行",
                "detail": "算术错误",
                "snippet": "",
                "suggestion": "核对",
            }
        ],
    }
    proof_audit = {"findings": [], "ocr": {"status": "completed"}}
    merged = standalone_bid_audit._merge_proof_checks_into_report(report, proof_audit)
    titles = [(f.get("severity"), f.get("title")) for f in merged["findings"]]
    assert ("warning", "报价与限价无法比较，待人工复核") in titles
    assert any(f.get("severity") == "blocker" and f.get("title") == "分项报价单价×数量≠合价" for f in merged["findings"])


def test_pricing_six_decimal_ceiling_comparison_and_ceiling_wan():
    view = _make_view([_para(1, "投标函", "投标总报价：900,000.00元")])
    ctx = _ctx(
        view,
        ceiling_yuan=Decimal("899999.99"),
        ceiling_source="招标文件",
    )
    findings, _ = fba._check_pricing_and_arithmetic(ctx)
    assert ctx.pricing_summary["within_ceiling"] is False
    assert ctx.pricing_summary["ceiling_wan"] == pytest.approx(89.999999)
    assert any(
        f["severity"] == "blocker" and "超过最高投标限价" in f["title"]
        for f in findings
    )


# ---------------------------------------------------------------------------
# W1-B: pricing, DOCX parsing, dates, codes, placeholders
# ---------------------------------------------------------------------------


def test_normal_style_pseudo_headings_split_chapters_and_body_sentence_keeps_chapter():
    doc = Document()
    doc.add_paragraph("一、投标函")
    doc.add_paragraph("投标总报价：900,000.00元")
    doc.add_paragraph("二、开标一览表")
    doc.add_paragraph("1. 投标总报价：900,000元")
    doc.add_paragraph("投标总报价：800,000.00元")
    view = fba._extract_document_view(doc)
    chapters = [p.chapter for p in view.paragraphs]
    assert chapters == [
        "一、投标函",
        "一、投标函",
        "二、开标一览表",
        "二、开标一览表",
        "二、开标一览表",
    ]
    assert view.chapter_order == ["封面/前置", "一、投标函", "二、开标一览表"]
    assert "1. 投标总报价：900,000元" not in view.chapter_order


def test_word_revisions_ignore_deleted_price_extract_inserted_and_warn_unaccepted():
    doc = Document()
    doc.add_paragraph("一、投标函")
    p = doc.add_paragraph()
    p.add_run("投标总报价：")

    del_el = OxmlElement("w:del")
    del_el.set(qn("w:id"), "1")
    del_el.set(qn("w:author"), "tester")
    del_el.set(qn("w:date"), "2026-01-01T00:00:00Z")
    r_del = OxmlElement("w:r")
    dt = OxmlElement("w:delText")
    dt.text = "旧高价 1,500,000.00 元"
    r_del.append(dt)
    del_el.append(r_del)
    p._p.append(del_el)

    ins_el = OxmlElement("w:ins")
    ins_el.set(qn("w:id"), "2")
    ins_el.set(qn("w:author"), "tester")
    ins_el.set(qn("w:date"), "2026-01-01T00:00:00Z")
    r_ins = OxmlElement("w:r")
    t_ins = OxmlElement("w:t")
    t_ins.text = "新有效价 800,000.00 元"
    r_ins.append(t_ins)
    ins_el.append(r_ins)
    p._p.append(ins_el)

    view = fba._extract_document_view(doc)
    para = view.paragraphs[1]
    assert "1,500,000.00" not in para.text
    assert "800,000.00" in para.text
    assert view.unaccepted_revisions == 2

    ctx = _ctx(view)
    todo_findings, _ = fba._check_todo_and_highlight(ctx)
    assert any(
        f["severity"] == "warning" and "修订痕迹" in f["title"]
        for f in todo_findings
    )

    fba._check_pricing_and_arithmetic(ctx)
    assert ctx.pricing_summary["canonical_total_yuan"] == pytest.approx(800000.0)
    assert ctx.pricing_summary["totals_found"]
    assert all(abs(t["yuan"] - 1500000.0) > 0.01 for t in ctx.pricing_summary["totals_found"])


def test_tax_basis_comma_postfix_incl():
    view = _make_view([_para(1, "投标函", "投标总报价为 900,000.00 元，含税。")])
    ctx = _ctx(view)
    fba._check_pricing_and_arithmetic(ctx)
    assert len(ctx.pricing_summary["totals_found"]) == 1
    assert ctx.pricing_summary["totals_found"][0]["tax_basis"] == "incl"


def test_pricing_parallel_incl_excl_totals_classified_separately():
    view = _make_view(
        [_para(1, "投标函", "投标总报价：不含税 800,000.00 元，含税 848,000.00 元")]
    )
    ctx = _ctx(view)
    fba._check_pricing_and_arithmetic(ctx)
    by_yuan = {round(t["yuan"], 2): t["tax_basis"] for t in ctx.pricing_summary["totals_found"]}
    assert by_yuan.get(800000.0) == "excl"
    assert by_yuan.get(848000.0) == "incl"


def test_negative_total_is_blocker_and_not_registered_as_positive_total():
    view = _make_view([_para(1, "投标函", "投标总报价：-50,000.00元")])
    ctx = _ctx(view)
    findings, _ = fba._check_pricing_and_arithmetic(ctx)
    assert any(
        f["severity"] == "blocker" and "负数" in f["title"] and "异常负数报价" in f["title"]
        for f in findings
    )
    assert ctx.pricing_summary["totals_found"] == []
    assert ctx.pricing_summary["canonical_total_yuan"] is None


def test_zero_total_reports_warning_without_valid_pos_total():
    view = _make_view([_para(1, "投标函", "投标总报价：0.00元")])
    ctx = _ctx(view)
    findings, _ = fba._check_pricing_and_arithmetic(ctx)
    assert any(
        f["severity"] == "warning" and "零元总报价" in f["title"]
        for f in findings
    )
    assert ctx.pricing_summary["totals_found"] == []


def test_strict_lower_than_ceiling_equal_price_is_blocker():
    facts = fba.extract_reference_facts_from_texts([
        ("招标文件", "最高投标限价为 900,000.00 元，投标报价应严格低于最高投标限价。")
    ])
    assert facts["ceiling_yuan"] == Decimal("900000.00")
    assert facts["price_terms"]["comparison"] == "lt"
    view = _make_view([_para(1, "投标函", "投标总报价：900,000.00元")])
    ctx = _ctx(
        view,
        ceiling_yuan=facts["ceiling_yuan"],
        ceiling_source=facts["ceiling_source"],
        price_terms=facts["price_terms"],
    )
    findings, _ = fba._check_pricing_and_arithmetic(ctx)
    assert ctx.pricing_summary["within_ceiling"] is False
    assert any(
        f["severity"] == "blocker" and "严格低于限价" in f["title"]
        for f in findings
    )


def test_itemized_table_unit_wan_ignores_max_unit_price_and_merged_subtotals():
    doc = Document()
    doc.add_paragraph("三、分项报价表")
    doc.add_paragraph("单位：万元")
    table = doc.add_table(rows=7, cols=6)
    headers = ["序号", "项目名称", "数量", "最高单价", "单价", "合价"]
    for c, val in enumerate(headers):
        table.cell(0, c).text = val
    table.cell(1, 1).text = "单位：万元"
    for r, vals in (
        (2, ["1", "设备A", "2", "9999.00", "0.5", "1"]),
        (3, ["2", "设备B", "1", "8888.00", "1", "1"]),
        (5, ["3", "设备C", "1", "7777.00", "0.5", "0.5"]),
    ):
        for c, val in enumerate(vals):
            table.cell(r, c).text = val
    table.cell(4, 0).merge(table.cell(4, 4)).text = "小计"
    table.cell(4, 5).text = "2"
    table.cell(6, 0).merge(table.cell(6, 4)).text = "合计"
    table.cell(6, 5).text = "2.5"

    view = fba._extract_document_view(doc)
    assert len(view.tables) == 1
    assert view.tables[0].merged_ranges
    ctx = _ctx(view)
    findings, _ = fba._check_pricing_and_arithmetic(ctx)
    assert ctx.pricing_summary["arithmetic_errors"] == 0
    assert ctx.pricing_summary["canonical_total_yuan"] == pytest.approx(25000.0)
    assert not [f for f in findings if f["severity"] in {"blocker", "warning"}]


def test_extract_reference_facts_explicit_ceiling_wins_over_budget_and_returns_price_terms():
    facts = fba.extract_reference_facts_from_texts([
        ("预算表", "项目预算金额：100万元。"),
        ("招标公告", "最高投标限价为 200 万元，不得超过。"),
    ])
    assert facts["ceiling_yuan"] == Decimal("2000000.00")
    assert facts["ceiling_source"] == "招标公告"
    assert facts["price_terms"]
    assert facts["price_terms"]["ceiling_yuan"] == facts["ceiling_yuan"]
    assert facts["price_terms"]["comparison"] == "lte"
    assert {"ceiling_yuan", "basis", "comparison", "quote"} <= set(facts["price_terms"])


def test_invalid_calendar_date_reports_blocker():
    view = _make_view([_para(1, "投标函", "落款日期：2027年2月30日")])
    ctx = _ctx(view, bid_deadline=date(2027, 3, 1), bid_deadline_source="招标文件")
    findings, _ = fba._check_dates_and_deadline(ctx)
    assert any(
        f["severity"] == "blocker" and "非法日期" in f["title"]
        for f in findings
    )


def test_bid_letter_bond_and_validity_dates_not_taken_as_sign_date():
    view = _make_view([
        _para(1, "投标函", "日期：2027年1月5日"),
        _para(2, "投标函", "投标保证金到账日期：2027年2月1日"),
        _para(3, "投标函", "投标有效期：2027年3月1日"),
    ])
    ctx = _ctx(view, bid_deadline=date(2027, 1, 10), bid_deadline_source="招标文件")
    findings, _ = fba._check_dates_and_deadline(ctx)
    assert findings == []


def test_cross_year_late_december_sign_date_for_early_january_bid_no_warning():
    view = _make_view([_para(1, "投标函", "日期：2026年12月28日")])
    ctx = _ctx(view, bid_deadline=date(2027, 1, 5), bid_deadline_source="招标文件")
    findings, _ = fba._check_dates_and_deadline(ctx)
    assert findings == []


def test_previous_year_sign_date_still_warns_cross_year_old_template():
    view = _make_view([_para(1, "投标函", "日期：2025年12月28日")])
    ctx = _ctx(view, bid_deadline=date(2027, 1, 5), bid_deadline_source="招标文件")
    findings, _ = fba._check_dates_and_deadline(ctx)
    assert any(
        f["severity"] == "warning" and "跨年旧日期（2025年）" in f["title"]
        for f in findings
    )


def test_tender_code_normalization_and_chinese_code_do_not_false_mismatch():
    assert fba._normalize_tender_code("SCUT-HW-ZB20260031号") == fba._normalize_tender_code("SCUT-HW-ZB20260031")
    assert fba._normalize_tender_code("中大招(货)[2026]317 号") == fba._normalize_tender_code("中大招(货)[2026]317")

    v1 = _make_view([_para(1, "封面", "项目编号：SCUT-HW-ZB20260031号")])
    f1, _ = fba._check_identity_consistency(
        _ctx(v1, tender_code="SCUT-HW-ZB20260031")
    )
    assert f1 == []

    v2 = _make_view([_para(1, "封面", "招标编号：中大招(货)[2026]317 号")])
    f2, _ = fba._check_identity_consistency(
        _ctx(v2, tender_code="中大招(货)[2026]317 号")
    )
    assert f2 == []


def test_pending_placeholder_markers_are_blockers():
    view = _make_view([
        _para(1, "投标函", "补充材料【待补】"),
        _para(2, "资格证明", "资质编号【待核】"),
        _para(3, "投标函", "投标人名称：待填写"),
        _para(4, "投标函", "日期：待确认。"),
    ])
    findings, _ = fba._check_placeholders_and_refs(_ctx(view))
    blockers = [f for f in findings if f["severity"] == "blocker"]
    assert len(blockers) == 4
    joined = "\n".join(f.get("snippet", "") for f in blockers)
    for token in ("【待补】", "【待核】", "待填写", "待确认"):
        assert token in joined


# ---------------------------------------------------------------------------
# W1-C: pricing redaction & AI JSON tolerance
# ---------------------------------------------------------------------------


def test_redact_pricing_text_does_not_cross_newline_into_sequence_number():
    masked, count = _redact_pricing("总报价：\n1. 设备清单")
    assert "\n1. 设备清单" in masked
    assert final_bid_ai_review.REDACTED_BID_AMOUNT not in masked
    assert count == 0


def test_redact_table_rows_preserves_non_price_duration_columns():
    rows = [
        ["序号", "项目名称", "服务期限", "工期", "单价"],
        ["1", "设备A", "2 年", "45日历天", "100.00"],
    ]
    cleaned, masked_count, was_pricing = final_bid_ai_review.redact_bid_table_rows("报价表", rows)
    assert was_pricing is True
    assert cleaned[1][0] == "1"
    assert cleaned[1][2] == "2 年"
    assert cleaned[1][3] == "45日历天"
    assert cleaned[1][4] == final_bid_ai_review.REDACTED_BID_AMOUNT
    assert masked_count >= 1


def test_redact_table_rows_masks_merged_summary_row_in_first_column():
    rows = [
        ["序号", "项目名称", "数量", "单价", "合价"],
        ["1", "设备A", "1", "100.00", "100.00"],
        ["投标总价 1,500,000.00", "", "", "", ""],
    ]
    cleaned, masked_count, was_pricing = final_bid_ai_review.redact_bid_table_rows("报价表", rows)
    assert was_pricing is True
    assert "1,500,000.00" not in " ".join(" ".join(r) for r in cleaned)
    assert any(final_bid_ai_review.REDACTED_BID_AMOUNT in c for c in cleaned[2])
    assert masked_count >= 1


def test_redact_uppercase_percentage_and_keeps_public_tender_ceiling_budget():
    masked_pct, count_pct = _redact_pricing("下浮率：百分之叁拾壹点零零")
    assert final_bid_ai_review.REDACTED_BID_DISCOUNT in masked_pct
    assert "百分之" not in masked_pct
    assert "叁拾壹" not in masked_pct
    assert count_pct >= 1

    tender_text = "本项目最高限价为 200 万元，预算金额为 250 万元。"
    masked_tender, count_tender = _redact_pricing(tender_text)
    assert "200 万元" in masked_tender
    assert "250 万元" in masked_tender
    assert "已脱敏" not in masked_tender
    assert count_tender == 0


def test_parse_ai_review_json_tolerates_control_chars_inside_strings():
    payload = {
        "overall_assessment": "第一行\n第二行\t结束",
        "risk_level": "low",
        "dimension_summaries": [],
        "findings": [],
        "coverage_note": "",
    }
    raw = json.dumps(payload, ensure_ascii=False)
    raw_with_ctrl = raw.replace("\\n", "\n").replace("\\t", "\t")
    parsed = final_bid_ai_review._parse_ai_review_json(raw_with_ctrl)
    assert parsed.overall_assessment == "第一行\n第二行\t结束"
    assert parsed.risk_level == "low"


def test_parse_ai_review_json_rejects_malformed_chinese_closing_quote():
    raw = '{"overall_assessment": "已完成复核”, "risk_level": "low", "dimension_summaries": [], "findings": [], "coverage_note": ""}'
    with pytest.raises(final_bid_ai_review.FinalBidAiReviewError) as exc_info:
        final_bid_ai_review._parse_ai_review_json(raw)
    assert exc_info.value.status == 502
    assert exc_info.value.code == "final_audit_ai_response_invalid"


# ---------------------------------------------------------------------------
# W1-D: tender parsing & OCR cache
# ---------------------------------------------------------------------------


def test_tender_code_regex_extracts_full_codes_and_skips_reference_text():
    rx = bid_proof_auditor._TENDER_CODE_RE
    m1 = rx.search("招标编号：中大招(货)[2026]317 号")
    assert m1 is not None and m1.group(1).strip() == "中大招(货)[2026]317 号"
    m2 = rx.search("项目编号：SCUT-HW-ZB20260031号")
    assert m2 is not None and m2.group(1).strip() == "SCUT-HW-ZB20260031号"
    m3 = rx.search("采购编号：310000000251112151504-00300331")
    assert m3 is not None and m3.group(1).strip() == "310000000251112151504-00300331"
    assert rx.search("项目编号：见采购公告第1条") is None


def test_addendum_order_independent_latest_ceiling_and_deadline():
    main = (
        "项目名称：测试项目\n"
        "招标编号：TEST-2026-001\n"
        "最高投标限价：100万元\n"
        "投标截止时间：2026年6月1日 09:30\n"
    )
    addendum = (
        "补遗文件（第1号）\n"
        "原最高投标限价 100 万元，现更正为 120 万元；"
        "原投标截止时间 2026年6月1日，现延期至 2026年6月15日 10:00。\n"
    )
    items_main_first = [
        ("招标文件.txt", main.encode("utf-8")),
        ("补遗文件1号.txt", addendum.encode("utf-8")),
    ]
    items_addendum_first = [
        ("补遗文件1号.txt", addendum.encode("utf-8")),
        ("招标文件.txt", main.encode("utf-8")),
    ]
    for items in (items_main_first, items_addendum_first):
        criteria = bid_proof_auditor.extract_tender_bundle_criteria(items, run_ocr=False)
        assert criteria["ceiling_yuan"] == pytest.approx(1200000.0)
        assert criteria["ceiling_wan"] == pytest.approx(120.0)
        assert criteria["bid_deadline"] == "2026-06-15"
        assert criteria["bid_deadline_time"] == "10:00"


def test_multi_lot_detected_from_multiple_lot_ceilings():
    text = (
        "项目名称：多标段项目\n"
        "第1标段 最高投标限价：100万元\n"
        "第2标段 最高投标限价：200万元\n"
        "投标截止时间：2026年6月1日\n"
    )
    criteria = _tender_criteria_from_text(text)
    assert len(criteria["lot_ceilings"]) == 2
    assert criteria["is_multi_lot"] is True
    assert {row["ceiling_wan"] for row in criteria["lot_ceilings"]} == {100.0, 200.0}


def test_multi_lot_detected_from_beijing_package_range_header():
    text = (
        "项目名称：北京市多包采购项目\n"
        "本项目共 1-12包，最高投标限价详见附件。\n"
        "最高限价：500万元\n"
    )
    criteria = _tender_criteria_from_text(text)
    assert criteria["is_multi_lot"] is True


def test_single_lot_project_not_marked_multi_lot():
    text = (
        "项目名称：普通单标段项目\n"
        "最高投标限价：100万元\n"
        "投标截止时间：2026年6月1日\n"
    )
    criteria = _tender_criteria_from_text(text)
    assert criteria["is_multi_lot"] is False


def test_deepseek_vision_cache_isolated_by_tender_credit_and_proof_buckets(tmp_path, monkeypatch):
    store = _FakeStore(tmp_path)
    calls: list[str] = []
    responses = [
        "营业执照扫描件内容清晰完整，企业登记事项与原件一致，页面未见遮挡或缺页。",
        "招标公告正文识别结果，项目名称、资格条件和递交截止时间均以公告原件为准。",
        "信用查询截图文字清晰，查询企业名称、查询日期与查询结果均显示在截图页面中。",
    ]

    def fake_transport(url, key, body, timeout):
        idx = len(calls)
        calls.append(url)
        content = responses[min(idx, len(responses) - 1)]
        resp = {"choices": [{"message": {"content": content}}]}
        return 200, json.dumps(resp, ensure_ascii=False).encode("utf-8")

    monkeypatch.setattr(bid_proof_auditor, "_resolve_deepseek_credential", lambda: "sk-test-key")
    monkeypatch.setattr(bid_proof_auditor, "admit", lambda *a, **k: None)
    monkeypatch.setattr(bid_proof_auditor, "finish", lambda *a, **k: None)
    monkeypatch.setattr(bid_proof_auditor, "deepseek_cost_cny", lambda *a, **k: None)
    monkeypatch.setattr(bid_proof_auditor, "atomic_json", _atomic_json)

    image = _png_bytes(1600, 900)

    proof1 = bid_proof_auditor.ocr_image_bytes_deepseek_vision(
        image, store=store, transport=fake_transport, bucket_hint="proof", label="proof.png"
    )
    proof2 = bid_proof_auditor.ocr_image_bytes_deepseek_vision(
        image, store=store, transport=fake_transport, bucket_hint="proof", label="proof.png"
    )
    assert proof1["status"] == "ok" and proof1["cached"] is False
    assert proof2["cached"] is True and proof2["text"] == proof1["text"]
    assert len(calls) == 1

    tender1 = bid_proof_auditor.ocr_image_bytes_deepseek_vision(
        image, store=store, transport=fake_transport, bucket_hint="tender", label="tender.png"
    )
    tender2 = bid_proof_auditor.ocr_image_bytes_deepseek_vision(
        image, store=store, transport=fake_transport, bucket_hint="tender", label="tender.png"
    )
    assert tender1["status"] == "ok" and tender1["cached"] is False
    assert tender2["cached"] is True and tender2["text"] == tender1["text"]
    assert len(calls) == 2
    assert tender1["text"] != proof1["text"]

    credit1 = bid_proof_auditor.ocr_image_bytes_deepseek_vision(
        image, store=store, transport=fake_transport, bucket_hint="credit", label="credit.png"
    )
    credit2 = bid_proof_auditor.ocr_image_bytes_deepseek_vision(
        image, store=store, transport=fake_transport, bucket_hint="credit", label="credit.png"
    )
    assert credit1["status"] == "ok" and credit1["cached"] is False
    assert credit2["cached"] is True and credit2["text"] == credit1["text"]
    assert len(calls) == 3
    assert credit1["text"] != tender1["text"]

    base = store.resolve("standalone-audit-ocr")
    assert len(list((base / "deepseek-vision").rglob("*.json"))) == 1
    assert len(list((base / "deepseek-vision-tender").rglob("*.json"))) == 1
    assert len(list((base / "deepseek-vision-credit").rglob("*.json"))) == 1


# ---------------------------------------------------------------------------
# W2-A: smart verification, social security, handwriting, native declaration, cache
# ---------------------------------------------------------------------------


def test_social_security_consecutive_months_and_valid_ym():
    assert sla._max_consecutive_months(["2025-01", "2025-02", "2026-01"]) == 2
    ref = date(2026, 6, 15)
    assert sla._valid_social_security_ym("2026-07", ref) is None
    assert sla._valid_social_security_ym("2026-13", ref) is None
    assert sla._valid_social_security_ym("1988-05", ref) is None
    assert sla._valid_social_security_ym("2026-06", ref) == "2026-06"
    assert sla._valid_social_security_ym("2025-03", ref) == "2025-03"


def test_single_char_cn_name_diff_generic_without_lookup_table():
    assert sla._is_single_char_cn_name_diff("张伟", "张敏") is True
    assert sla._is_single_char_cn_name_diff("郑亮", "郑南") is True
    assert sla._is_single_char_cn_name_diff("谢超", "张超") is True
    assert sla._is_single_char_cn_name_diff("于文鹏", "于文明") is True
    assert sla._is_single_char_cn_name_diff("郑亮", "邹广") is False
    assert sla._is_single_char_cn_name_diff("王明", "李强") is False


def test_audit_qual_and_credit_passes_native_sme_declaration_excerpts(tmp_path, monkeypatch):
    captured: list[dict] = []

    def fake_call(**kwargs):
        captured.append(kwargs)
        return sla.QualAndCreditLLMOutput(), {
            "status": "completed",
            "model": "test-model",
            "cost_cny": 0.0,
            "duration_ms": 0,
            "cached": False,
        }

    monkeypatch.setattr(sla, "_call_scoped_deepseek", fake_call)
    view = SimpleNamespace(
        paragraphs=[
            SimpleNamespace(text="中小企业声明函", chapter="资格证明", page=None),
            SimpleNamespace(text="本公司郑重声明，参加本次采购活动，属于中型企业。", chapter="资格证明", page=None),
        ]
    )
    result = sla.audit_qual_and_credit_llm(
        [],
        {},
        date(2026, 6, 15),
        date(2026, 6, 1),
        view=view,
        store=_FakeStore(tmp_path),
    )
    assert len(captured) == 1
    assert captured[0]["operation"] == "qual_and_credit"
    excerpts = captured[0]["payload"]["native_declaration_excerpts"]
    assert excerpts
    joined = "\n".join(excerpts)
    assert "中小企业声明函" in joined
    assert "中型企业" in joined
    assert result[3]["status"] == "completed"


def test_extract_tender_criteria_clears_scoring_only_min_count_and_hits_store_cache(tmp_path, monkeypatch):
    full_text = "项目名称：测试项目\n评分标准：每提供1个类似业绩得1分，最高5分。\n"
    base = {
        "project_name": "旧项目",
        "source_files": [],
        "performance_requirements": {
            "has_requirement": True,
            "min_count": 2,
            "excerpts": ["每提供1个类似业绩得1分"],
        },
        "_per_file_texts": [("招标文件.txt", "main", full_text)],
    }
    calls: list[dict] = []

    def fake_call(**kwargs):
        calls.append(kwargs)
        parsed = sla.TenderCriteriaLLMOutput(
            perf_has_requirement=True,
            perf_excerpts=["评分标准：每提供1个类似业绩得1分，最高5分。"],
            perf_min_count=None,
        )
        return parsed, {
            "status": "completed",
            "model": "deepseek-test",
            "cost_cny": 0.123,
            "duration_ms": 12,
            "cached": False,
        }

    monkeypatch.setattr(sla, "_call_scoped_deepseek", fake_call)
    store = _FakeStore(tmp_path)

    first = sla.extract_tender_criteria_llm(full_text, base, store=store)
    assert len(calls) == 1
    assert "min_count" not in first["performance_requirements"]
    assert first["llm_extraction"]["cached"] is False
    assert first["llm_extraction"]["cost_cny"] == pytest.approx(0.123)

    base2 = {
        **base,
        "project_name": "另一案件项目",
        "performance_requirements": {
            "has_requirement": True,
            "min_count": 3,
            "excerpts": ["每提供1个类似业绩得1分"],
        },
    }
    second = sla.extract_tender_criteria_llm(full_text, base2, store=store)
    assert len(calls) == 1
    assert "min_count" not in second["performance_requirements"]
    assert second["llm_extraction"]["cached"] is True
    assert second["llm_extraction"]["cost_cny"] == 0.0


def test_enhance_proof_audit_sends_non_technical_scans_to_company_pages_for_pure_scan(tmp_path, monkeypatch):
    view = _make_view([])
    assert view.total_chars == 0
    pages = [
        {
            "bucket": "performance",
            "page_no": 1,
            "location": "业绩 第1页",
            "redacted_text": "业绩合同扫描页：合同金额与验收信息。",
            "doc_kind": "contract",
        },
        {
            "bucket": "other",
            "page_no": 2,
            "location": "其他 第2页",
            "redacted_text": "其他证明扫描页：企业信息。",
        },
        {
            "bucket": "technical_spec",
            "page_no": 3,
            "location": "技术 第3页",
            "redacted_text": "技术参数扫描页：压力等级。",
        },
    ]

    def fake_qual(*args, **kwargs):
        return [], [], [], {"status": "completed", "cost_cny": 0.0, "model": "test"}

    def fake_pers(*args, **kwargs):
        return [], [], {"status": "completed", "cost_cny": 0.0, "model": "test"}

    def fake_perf(*args, **kwargs):
        return [], {"total": 0, "preliminary_pass": 0, "needs_review": 0, "likely_unqualified": 0}, [], {
            "status": "completed",
            "cost_cny": 0.0,
            "model": "test",
        }

    monkeypatch.setattr(sla, "audit_qual_and_credit_llm", fake_qual)
    monkeypatch.setattr(sla, "audit_personnel_llm", fake_pers)
    monkeypatch.setattr(sla, "audit_performance_llm", fake_perf)

    llm_calls: list[dict] = []

    def fake_scoped(**kwargs):
        llm_calls.append(kwargs)
        schema = kwargs["schema"]
        return schema(), {
            "status": "completed",
            "model": "test",
            "cost_cny": 0.0,
            "duration_ms": 0,
            "cached": False,
        }

    monkeypatch.setattr(sla, "_call_scoped_deepseek", fake_scoped)

    result = sla.enhance_proof_audit_with_llm(
        {},
        pages,
        view,
        {"technical_spec_requirements": {"has_product_param_requirements": False}},
        date(2026, 6, 15),
        date(2026, 6, 1),
        store=_FakeStore(tmp_path),
        source_format="pdf",
        http_caller=lambda *a, **k: (200, b"{}"),
    )
    modules = result["llm_audit"]["modules"]
    assert modules["body_semantics"]["status"] == "completed"
    assert modules["body_semantics"]["company_proof_pages_sent"] == 2
    assert result["llm_audit"]["status"] == "completed"

    body_call = next(c for c in llm_calls if c.get("operation") == "body_semantics")
    sent_pages = body_call["payload"]["company_proof_pages"]
    assert len(sent_pages) == 2
    assert {p["page_no"] for p in sent_pages} == {1, 2}
    joined = "\n".join(p["text"] for p in sent_pages)
    assert "业绩合同扫描页" in joined
    assert "其他证明扫描页" in joined
    assert "技术参数扫描页" not in joined


def test_enhance_proof_audit_partial_and_warning_when_qual_or_personnel_fail(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("mock module failure")

    def fake_perf(*args, **kwargs):
        return [], {"total": 0, "preliminary_pass": 0, "needs_review": 0, "likely_unqualified": 0}, [], {
            "status": "completed",
            "cost_cny": 0.0,
            "model": "test",
        }

    def fake_body(*args, **kwargs):
        return [], {"status": "completed", "cost_cny": 0.0, "model": "test"}

    monkeypatch.setattr(sla, "audit_qual_and_credit_llm", boom)
    monkeypatch.setattr(sla, "audit_personnel_llm", boom)
    monkeypatch.setattr(sla, "audit_performance_llm", fake_perf)
    monkeypatch.setattr(sla, "audit_body_semantics_llm", fake_body)

    result = sla.enhance_proof_audit_with_llm(
        {"findings": []},
        [],
        _make_view([]),
        {},
        date(2026, 6, 15),
        date(2026, 6, 1),
        store=_FakeStore(tmp_path),
        http_caller=lambda *a, **k: (200, b"{}"),
    )
    findings = result["findings"]
    failures = [f for f in findings if f.get("source") == "module_failure"]
    by_check = {f["check_id"]: f for f in failures}
    assert "proof_qual_and_credit" in by_check
    assert "proof_personnel_consistency" in by_check
    assert all(f["severity"] == "warning" for f in failures)
    llm = result["llm_audit"]
    assert llm["status"] == "partial"
    assert llm["modules_failed"] >= 1
    assert llm["modules"]["qual_and_credit"]["status"] == "failed"
    assert llm["modules"]["personnel"]["status"] == "failed"


# ---------------------------------------------------------------------------
# W2-B: progress & harvest persistence
# ---------------------------------------------------------------------------


def test_progress_id_collision_allocates_new_non_conflicting_id(tmp_path, monkeypatch):
    owner = f"user-{uuid4().hex[:10]}"
    pid = "progress_collision_001"
    first = sap.StandaloneAuditProgress(owner, pid, store=None)
    second = sap.StandaloneAuditProgress(owner, pid, store=None)
    assert first.progress_id == pid
    assert second.progress_id != pid
    assert sap.is_valid_progress_id(second.progress_id)
    assert (owner, second.progress_id) in sap._REGISTRY

    monkeypatch.setattr(sap, "atomic_json", _atomic_json)
    store = _FakeStore(tmp_path)
    disk_owner = f"disk-{uuid4().hex[:10]}"
    disk_pid = "progress_disk_001"
    disk_path = sap._progress_path(store, disk_owner, disk_pid)
    disk_path.parent.mkdir(parents=True, exist_ok=True)
    disk_path.write_text(
        json.dumps(
            {
                "progress_id": disk_pid,
                "status": "running",
                "_owner_user_id": disk_owner,
                "_updated_epoch": time.time(),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    third = sap.StandaloneAuditProgress(disk_owner, disk_pid, store=store)
    assert third.progress_id != disk_pid
    assert sap._progress_path(store, disk_owner, third.progress_id).is_file()


def test_recover_interrupted_progress_skips_alive_pid_and_recovers_exited_and_legacy(tmp_path, monkeypatch):
    monkeypatch.setattr(sap, "atomic_json", _atomic_json)
    monkeypatch.setattr(sap, "_pid_is_alive", lambda pid: int(pid) == 424242)
    store = _FakeStore(tmp_path)
    owner = "owner-recover"
    now = time.time()
    base = {
        "status": "running",
        "phase": "running",
        "_owner_user_id": owner,
        "_pid": 999999,
        "_instance_id": "old-process",
        "_created_epoch": now,
        "_updated_epoch": now,
        "_finished_epoch": None,
        "label": "运行中",
    }
    records = [
        ("aliveprogress01", {**base, "progress_id": "aliveprogress01", "owner_pid": 424242}),
        ("exitedprogress01", {**base, "progress_id": "exitedprogress01", "owner_pid": 424243}),
        ("legacyprogress01", {**base, "progress_id": "legacyprogress01"}),
    ]
    paths: dict[str, Path] = {}
    for pid, rec in records:
        path = sap._progress_path(store, owner, pid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        paths[pid] = path

    recovered = sap.recover_interrupted_standalone_audit_progress(store)
    assert recovered == 2

    alive = json.loads(paths["aliveprogress01"].read_text(encoding="utf-8"))
    assert alive["status"] == "running"
    for pid in ("exitedprogress01", "legacyprogress01"):
        rec = json.loads(paths[pid].read_text(encoding="utf-8"))
        assert rec["status"] == "failed"
        assert rec["phase"] == "failed"
        assert "服务重启" in rec["label"]
        assert "服务重启" in rec["error"]
        assert rec["_finished_epoch"] is not None


def test_safe_float_value_tolerates_dirty_audit_fields():
    assert audit_harvest._safe_float_value("约500万") == pytest.approx(500.0)
    assert audit_harvest._safe_float_value("100000元") == pytest.approx(10.0)
    assert audit_harvest._safe_float_value("非法") is None
    assert audit_harvest._safe_float_value(None) is None
    assert audit_harvest._safe_float_value(True) is None


def test_logical_dedup_key_versions_certificate_and_performance_contracts():
    k_old = audit_harvest._logical_dedup_key(
        "qualification", "business_license", "营业执照", valid_through="2027-06-30"
    )
    k_new = audit_harvest._logical_dedup_key(
        "qualification", "business_license", "营业执照", valid_through="2029-06-30"
    )
    k_old_again = audit_harvest._logical_dedup_key(
        "qualification", "business_license", "营业执照", valid_through="2027-06-30"
    )
    assert k_old == k_old_again
    assert k_old != k_new

    p_base = audit_harvest._logical_dedup_key(
        "performance", "performance", "某管线工程施工合同", client_name="甲方A", amount_wan=100
    )
    p_other_client = audit_harvest._logical_dedup_key(
        "performance", "performance", "某管线工程施工合同", client_name="甲方B", amount_wan=100
    )
    p_other_amount = audit_harvest._logical_dedup_key(
        "performance", "performance", "某管线工程施工合同", client_name="甲方A", amount_wan=200
    )
    assert p_base is not None
    assert p_base != p_other_client
    assert p_base != p_other_amount
    assert p_other_client != p_other_amount
    assert p_base == audit_harvest._logical_dedup_key(
        "performance", "performance", "某管线工程施工合同", client_name="甲方A", amount_wan=100
    )
