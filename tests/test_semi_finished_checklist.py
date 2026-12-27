"""Unit tests for deterministic P0-P3 checklist detail extraction."""

from __future__ import annotations

from io import BytesIO

from docx import Document

from company_bid.platform.semi_finished_checklist import extract_priority_details, priority_counts


def _docx_bytes(doc: Document) -> bytes:
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_extract_priority_details_preserves_subgroups_under_heading_1():
    doc = Document()
    doc.add_heading("待办与风险清单", level=0)
    doc.add_paragraph("测试项目（NO-2026-01）")
    doc.add_paragraph("递交截止 2026-05-01 10:00")

    doc.add_heading("P0 否决红线", level=1)
    doc.add_paragraph("任一不符即否决。")
    t0 = doc.add_table(rows=2, cols=4)
    for col, txt in enumerate(["序号", "事项", "原件依据", "经办动作"]):
        t0.cell(0, col).text = txt
    for col, txt in enumerate(["1", "营业执照", "P4", "补盖章扫描件"]):
        t0.cell(1, col).text = txt

    doc.add_heading("P2 合同缺页与审计补页", level=1)
    doc.add_heading("（一）业绩套包缺页", level=2)
    t2a = doc.add_table(rows=3, cols=3)
    for col, txt in enumerate(["序", "项目名称", "库内未见"]):
        t2a.cell(0, col).text = txt
    for r, row_vals in enumerate([["1", "甲项目", "发票"], ["2", "乙项目", "签章页"]], 1):
        for col, txt in enumerate(row_vals):
            t2a.cell(r, col).text = txt

    doc.add_heading("（二）财务审计补页", level=2)
    t2b = doc.add_table(rows=2, cols=3)
    for col, txt in enumerate(["类别", "库内已有", "库内未见"]):
        t2b.cell(0, col).text = txt
    for col, txt in enumerate(["2024审计", "报表", "附注、执业证"]):
        t2b.cell(1, col).text = txt
    doc.add_paragraph("签字盖章提醒：封面与响应函均需盖章。")

    doc.add_heading("P3 待澄清清单", level=1)
    doc.add_paragraph("P3-1 确认履约保证金是否免交")

    raw = _docx_bytes(doc)
    details = extract_priority_details(raw)
    assert details["counts"] == {"P0": 1, "P1": 0, "P2": 3, "P3": 1}
    assert priority_counts(raw) == {"P0": 1, "P1": 0, "P2": 3, "P3": 1}
    assert len(details["intro"]) == 2
    assert details["sections"]["P0"]["notes"] == ["任一不符即否决。"]
    assert details["sections"]["P0"]["items"][0]["title"] == "营业执照"
    assert details["sections"]["P0"]["items"][0]["fields"] == [
        {"label": "原件依据", "value": "P4"},
        {"label": "经办动作", "value": "补盖章扫描件"},
    ]
    p2_items = details["sections"]["P2"]["items"]
    assert [it["title"] for it in p2_items] == ["甲项目", "乙项目", "2024审计"]
    assert [it["subgroup"] for it in p2_items] == ["（一）业绩套包缺页", "（一）业绩套包缺页", "（二）财务审计补页"]
    assert details["sections"]["P2"]["notes"] == ["签字盖章提醒：封面与响应函均需盖章。"]
    assert details["sections"]["P3"]["items"][0]["code"] == "P3-1"
    assert "履约保证金" in details["sections"]["P3"]["items"][0]["title"]


def test_extract_priority_details_supports_legacy_degraded_high_risk_tables():
    doc = Document()
    doc.add_heading("发稿检查未自动消解项（需人工复核）", level=1)
    doc.add_paragraph("【待办-P0：本次为带高危警示保底出稿，共 2 项。】")
    t0 = doc.add_table(rows=3, cols=6)
    headers = ["序号", "级别", "规则", "章节/位置", "问题说明", "建议处理"]
    for col, txt in enumerate(headers):
        t0.cell(0, col).text = txt
    for r, row_vals in enumerate([
        ["1", "P0 高危", "missing_native_docx_response_form", "bid (block:1)", "缺少原表", "恢复原表"],
        ["2", "P0 高危", "overreach_qualification", "bid (block:2)", "越权结论", "改为待核"],
    ], 1):
        for col, txt in enumerate(row_vals):
            t0.cell(r, col).text = txt

    doc.add_paragraph("【待办-P2：另有 1 项软性格式或评审索引提示未消解。】")
    t2 = doc.add_table(rows=2, cols=6)
    for col, txt in enumerate(headers):
        t2.cell(0, col).text = txt
    for col, txt in enumerate(["1", "软性提示", "review_navigation", "issues (document)", "缺少索引", "补充索引"]):
        t2.cell(1, col).text = txt

    details = extract_priority_details(_docx_bytes(doc))
    assert details["counts"] == {"P0": 2, "P1": 0, "P2": 1, "P3": 0}
    assert priority_counts(_docx_bytes(doc)) == {"P0": 2, "P1": 0, "P2": 1, "P3": 0}
    assert details["intro"] == []
    p0_items = details["sections"]["P0"]["items"]
    assert [item["code"] for item in p0_items] == ["1", "2"]
    assert p0_items[0]["title"] == "P0 高危"
    assert [field["label"] for field in p0_items[0]["fields"]] == ["规则", "章节/位置", "问题说明", "建议处理"]
    assert details["sections"]["P2"]["items"][0]["fields"][0] == {"label": "规则", "value": "review_navigation"}


def test_extract_priority_details_does_not_misparse_ordinary_checklist_tables():
    doc = Document()
    doc.add_heading("待办与风险清单", level=0)
    doc.add_paragraph("本清单说明")

    # A dangling legacy-looking table outside any legacy degraded section must be ignored.
    t_ignored = doc.add_table(rows=2, cols=3)
    for col, txt in enumerate(["序号", "级别", "规则"]):
        t_ignored.cell(0, col).text = txt
    for col, txt in enumerate(["1", "P0 高危", "应当忽略"]):
        t_ignored.cell(1, col).text = txt

    doc.add_heading("P2 合同缺页", level=1)
    t2 = doc.add_table(rows=3, cols=3)
    for col, txt in enumerate(["序号", "项目名称", "库内未见"]):
        t2.cell(0, col).text = txt
    for r, row_vals in enumerate([["1", "甲项目", "发票"], ["2", "乙项目", "签章页"]], 1):
        for col, txt in enumerate(row_vals):
            t2.cell(r, col).text = txt

    doc.add_heading("P1 报价与决策", level=1)
    t1 = doc.add_table(rows=2, cols=4)
    for col, txt in enumerate(["序号", "审核项", "级别", "说明"]):
        t1.cell(0, col).text = txt
    for col, txt in enumerate(["1", "报价口径", "P1 决策", "经办确认"]):
        t1.cell(1, col).text = txt

    details = extract_priority_details(_docx_bytes(doc))
    assert details["intro"] == ["本清单说明"]
    assert details["counts"] == {"P0": 0, "P1": 1, "P2": 2, "P3": 0}
    assert [item["title"] for item in details["sections"]["P2"]["items"]] == ["甲项目", "乙项目"]
    assert details["sections"]["P1"]["items"][0]["title"] == "报价口径"
