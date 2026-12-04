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
