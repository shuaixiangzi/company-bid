from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from company_bid.platform.final_bid_audit import (
    AuditContext,
    DocParagraph,
    DocTable,
    DocumentView,
    _check_pricing_and_arithmetic,
)


def _para(index, text, *, page=1, chapter="其他"):
    return DocParagraph(index, chapter, "", text, False, "", page=page)


def _run(paragraphs=(), tables=()):
    view = DocumentView(
        list(paragraphs), list(tables), [], [], ["其他"], {}, 0
    )
    ctx = AuditContext(
        doc=None,
        view=view,
        raw_bytes=b"",
        filename="bid.pdf",
        source_format="pdf",
        price_terms={},
    )
    findings, summary = _check_pricing_and_arithmetic(ctx)
    return findings, summary, ctx


def _mismatch_findings(findings):
    return [f for f in findings if "大小写金额不一致" in f["title"]]


def test_pdf_same_page_split_uppercase_merges_without_false_mismatch():
    findings, _, ctx = _run([
        _para(1, "投标总报价（含税）：大写人民币壹拾柒万陆仟伍佰", chapter="投标函"),
        _para(2, "玖拾捌元壹角壹分）元（小写¥176598.11元）", chapter="投标函"),
    ])
    assert _mismatch_findings(findings) == []
    assert ctx.pricing_summary["uppercase_checked"] == 1
    assert ctx.pricing_summary["uppercase_mismatches"] == 0
    assert ctx.pricing_summary["canonical_total_yuan"] == 176598.11
    assert [t["yuan"] for t in ctx.pricing_summary["totals_found"]] == [176598.11]


def test_pdf_split_uppercase_does_not_mask_real_mismatch():
    for lower in ("98.11", "176598.12"):
        findings, _, ctx = _run([
            _para(1, "（大写人民币壹拾柒万陆仟伍佰"),
            _para(2, f"玖拾捌元壹角壹分）元（小写¥{lower}元）"),
        ])
        mismatches = _mismatch_findings(findings)
        assert len(mismatches) == 1
        assert "176,598.11" in mismatches[0]["detail"]
        assert ctx.pricing_summary["uppercase_checked"] == 1
        assert ctx.pricing_summary["uppercase_mismatches"] == 1


def test_pdf_split_preserves_adjacent_safety_fee_amount():
    findings, _, ctx = _run([
        _para(1, "投标总报价（含税）：大写人民币壹拾柒万陆仟伍佰", chapter="投标函"),
        _para(
            2,
            "玖拾捌元壹角壹分）元（小写¥176598.11元）；安全费（不含税）："
            "大写人民币壹万元整（小写¥10000.00元）",
            chapter="投标函",
        ),
    ])
    assert _mismatch_findings(findings) == []
    assert ctx.pricing_summary["uppercase_checked"] == 2
    assert ctx.pricing_summary["uppercase_mismatches"] == 0
    assert [(t["yuan"], t["tax_basis"]) for t in ctx.pricing_summary["totals_found"]] == [
        (176598.11, "incl")
    ]


def test_pdf_adjacent_labels_and_complete_amounts_not_merged():
    findings, _, ctx = _run([
        _para(1, "安全费（不含税）：大写人民币壹仟"),
        _para(2, "含税总价（大写人民币壹万元整，小写¥10000.00元）"),
        _para(3, "不含税价（大写人民币壹万元整，小写¥10000.00元）"),
    ])
    assert _mismatch_findings(findings) == []
    assert ctx.pricing_summary["uppercase_checked"] == 2
    assert ctx.pricing_summary["uppercase_mismatches"] == 0


def test_pdf_incomplete_tail_plus_adjacent_full_amount_not_merged():
    findings, _, ctx = _run([
        _para(1, "含税价（大写人民币壹仟"),
        _para(2, "壹万元整（小写¥10000.00元）"),
    ])
    assert _mismatch_findings(findings) == []
    assert ctx.pricing_summary["uppercase_checked"] == 1
    assert ctx.pricing_summary["uppercase_mismatches"] == 0


def test_pdf_split_does_not_merge_across_page_boundary():
    findings, _, ctx = _run([
        _para(1, "（大写人民币壹拾柒万陆仟伍佰", page=1),
        _para(2, "玖拾捌元壹角壹分）元（小写¥176598.11元）", page=2),
    ])
    mismatches = _mismatch_findings(findings)
    assert len(mismatches) == 1
    assert "98.11" in mismatches[0]["detail"]
    assert ctx.pricing_summary["uppercase_mismatches"] == 1


def test_pdf_split_does_not_merge_across_table_cells():
    table = DocTable(
        1,
        "其他",
        [
            ["项目", "金额"],
            ["含税总价（大写人民币壹拾柒万陆仟伍佰", ""],
            ["玖拾捌元壹角壹分）元（小写¥176598.11元）", ""],
        ],
        [],
        page=1,
    )
    findings, _, ctx = _run(tables=[table])
    mismatches = _mismatch_findings(findings)
    assert len(mismatches) == 1
    assert mismatches[0]["title"] == "表格内人民币大小写金额不一致"
    assert ctx.pricing_summary["uppercase_mismatches"] == 1


def test_docx_paragraphs_without_page_are_not_cross_merged():
    findings, _, ctx = _run([
        _para(1, "（大写人民币壹拾柒万陆仟伍佰", page=None),
        _para(2, "玖拾捌元壹角壹分）元（小写¥176598.11元）", page=None),
    ])
    assert len(_mismatch_findings(findings)) == 1
    assert ctx.pricing_summary["uppercase_mismatches"] == 1


def test_pdf_split_before_yuan_upper_unit_merges():
    findings, _, ctx = _run([
        _para(1, "投标总报价（含税）：大写人民币贰仟捌佰柒拾叁", chapter="投标函"),
        _para(2, "元叁角陆分元(¥2873.36)", chapter="投标函"),
    ])
    assert _mismatch_findings(findings) == []
    assert ctx.pricing_summary["uppercase_checked"] == 1
    assert ctx.pricing_summary["uppercase_mismatches"] == 0
    assert ctx.pricing_summary["canonical_total_yuan"] == 2873.36


def test_pdf_split_lowercase_across_lines_pairs_and_preserves_rest():
    findings, _, ctx = _run([
        _para(1, "愿意人民币(大写壹拾陆万叁仟陆佰陆拾柒元玖角玖分)元(小", chapter="响应函"),
        _para(
            2,
            "写¥163667.99元)不含增值税的响应总报价；安全费（不含税）："
            "大写人民币壹万元整（小写¥10000.00元）",
            chapter="响应函",
        ),
    ])
    assert _mismatch_findings(findings) == []
    assert ctx.pricing_summary["uppercase_checked"] == 2
    assert ctx.pricing_summary["uppercase_mismatches"] == 0
    assert [(t["yuan"], t["tax_basis"]) for t in ctx.pricing_summary["totals_found"]] == [
        (163667.99, "excl")
    ]


def test_pdf_split_lowercase_after_complete_bracket_merges():
    findings, _, ctx = _run([
        _para(1, "含税总价（大写人民币壹万元整）", chapter="报价汇总表"),
        _para(2, "（小写¥10000.00元）", chapter="报价汇总表"),
    ])
    assert _mismatch_findings(findings) == []
    assert ctx.pricing_summary["uppercase_checked"] == 1
    assert ctx.pricing_summary["uppercase_mismatches"] == 0


def test_response_letter_totals_and_safety_fee_same_paragraph():
    text = (
        "响应总报价（不含税）：大写人民币壹拾陆万叁仟陆佰陆拾柒元玖角玖分（小写¥163667.99元）；"
        "安全费（不含税）：大写人民币壹万元整（小写¥10000.00元）；"
        "响应总报价（含税）：大写人民币壹拾柒万陆仟伍佰玖拾捌元壹角壹分（小写¥176598.11元）"
    )
    findings, _, ctx = _run([_para(1, text, chapter="响应函")])
    assert _mismatch_findings(findings) == []
    assert ctx.pricing_summary["uppercase_checked"] == 3
    assert ctx.pricing_summary["uppercase_mismatches"] == 0
    assert [(t["yuan"], t["tax_basis"]) for t in ctx.pricing_summary["totals_found"]] == [
        (163667.99, "excl"),
        (176598.11, "incl"),
    ]


def test_one_cent_mismatch_blocked_in_paragraph_and_table():
    findings, _, ctx = _run([
        _para(1, "投标总报价（含税）：大写人民币壹万元整（小写¥10000.01元）", chapter="投标函"),
    ])
    mismatches = _mismatch_findings(findings)
    assert len(mismatches) == 1
    assert "0.01" in mismatches[0]["detail"]
    assert ctx.pricing_summary["uppercase_checked"] == 1
    assert ctx.pricing_summary["uppercase_mismatches"] == 1

    table = DocTable(
        1,
        "报价汇总表",
        [
            ["项目", "金额"],
            ["含税总价（大写人民币壹万元整）", "小写¥10000.01元"],
        ],
        [],
        page=1,
    )
    findings, _, ctx = _run(tables=[table])
    mismatches = _mismatch_findings(findings)
    assert len(mismatches) == 1
    assert mismatches[0]["title"] == "表格内人民币大小写金额不一致"
    assert ctx.pricing_summary["uppercase_mismatches"] == 1


def test_cross_line_lowercase_not_merged_across_page_or_table():
    findings, _, ctx = _run([
        _para(1, "愿意人民币(大写壹拾陆万叁仟陆佰陆拾柒元玖角玖分)元(小", page=1, chapter="响应函"),
        _para(2, "写¥163667.99元)不含增值税的响应总报价", page=2, chapter="响应函"),
    ])
    assert _mismatch_findings(findings) == []
    assert ctx.pricing_summary["uppercase_checked"] == 0
    assert ctx.pricing_summary["uppercase_mismatches"] == 0

    table = DocTable(
        1,
        "响应函",
        [
            ["项目", "金额"],
            ["响应总报价：大写人民币壹拾陆万叁仟陆佰陆拾柒元玖角玖分)元(小", ""],
            ["写¥163667.99元)不含增值税", ""],
        ],
        [],
        page=1,
    )
    findings, _, ctx = _run(tables=[table])
    assert _mismatch_findings(findings) == []
    assert ctx.pricing_summary["uppercase_checked"] == 0
    assert ctx.pricing_summary["uppercase_mismatches"] == 0


def test_chained_four_line_wrapped_response_letter_checks_all_three_without_safety_fee_total():
    findings, _, ctx = _run([
        _para(1, "工采购文件的全部内容,愿意人民币(大写壹拾陆万叁仟陆佰陆拾柒元玖角玖分)元(小", chapter="(一)响应函"),
        _para(2, "写¥163667.99元)不含增值税的响应总报价,其中安全生产费:人民币贰仟捌佰柒拾叁", chapter="(一)响应函"),
        _para(3, "元叁角陆分元(¥2873.36),含增值税的响应总报价:(大写人民币壹拾柒万陆仟伍佰", chapter="(一)响应函"),
        _para(4, "玖拾捌元壹角壹分)元(小写¥176598.11 元),工期 180 日历天", chapter="(一)响应函"),
    ])
    assert _mismatch_findings(findings) == []
    assert ctx.pricing_summary["uppercase_checked"] == 3
    assert ctx.pricing_summary["uppercase_mismatches"] == 0
    assert [(t["yuan"], t["tax_basis"]) for t in ctx.pricing_summary["totals_found"]] == [
        (163667.99, "excl"),
        (176598.11, "incl"),
    ]
