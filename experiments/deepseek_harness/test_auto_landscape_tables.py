"""Unit tests for conservative auto-landscape wide tables and proportional DOCX table scaling."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

from docx import Document
from docx.enum.section import WD_ORIENT
from docx.oxml.ns import qn
from docx.shared import Cm
from PIL import Image
import pytest
from reportlab.pdfgen.canvas import Canvas

from experiments.deepseek_harness import draft, knowledge


def _crowded_perf_rows():
    return [
        ["序号", "项目名称", "项目负责人", "发包人", "服务地点", "服务日期", "合同额（万元）", "本项目拟投入人员是否参与"],
        ["1", "长庆油田分公司第三输油处2025年阴极保护系统检测与维护项目", "【待办-P2：核填项目负责人】",
         "中国石油天然气股份有限公司长庆油田分公司第三输油处", "【待办-P2：核填服务地点】",
         "【待办-P2：核填实际服务起止日期】", "71.456007", "【待办-P1：经办确认后填写】"],
        ["2", "江西省天然气投资有限公司全线阴保有效性评价项目", "张胜国",
         "江西省天然气投资有限公司", "江西省", "2023.6.7-2023.9.30", "62.789611", "是（张胜国、卢少同、孙善飞、朱桂伟）"],
    ]


def test_crowded_wide_table_auto_switches_to_landscape_and_respects_explicit_false(tmp_path):
    blocks = [
        {"type": "p", "text": "前序竖向段落"},
        {"type": "heading", "level": 2, "text": "7.2 业绩材料"},
        {"type": "table", "rows": _crowded_perf_rows()},
        {"type": "p", "text": "后续竖向段落", "page_break_before": True},
    ]
    out = tmp_path / "auto-land.docx"
    draft._render("bid", [("ch7_perf", blocks)], out, "测试")
    doc = Document(out)
    assert [s.orientation for s in doc.sections] == [WD_ORIENT.PORTRAIT, WD_ORIENT.LANDSCAPE, WD_ORIENT.PORTRAIT]
    assert doc.sections[1].page_width.cm == pytest.approx(29.7, abs=0.03)
    assert doc.sections[1].page_height.cm == pytest.approx(21.0, abs=0.03)
    # Landscape table uses 9pt compact typography
    assert doc.tables[0].cell(1, 6).paragraphs[0].runs[0].font.size.pt == 9

    # Explicit landscape=False overrides auto-landscape and keeps Portrait
    blocks_forced = [
        {"type": "p", "text": "前序竖向段落"},
        {"type": "table", "rows": _crowded_perf_rows(), "landscape": False},
        {"type": "p", "text": "后续竖向段落"},
    ]
    out_forced = tmp_path / "forced-portrait.docx"
    draft._render("bid", [("ch7_perf", blocks_forced)], out_forced, "测试")
    doc_forced = Document(out_forced)
    assert [s.orientation for s in doc_forced.sections] == [WD_ORIENT.PORTRAIT]


def test_merged_kv_form_and_empty_seven_col_table_stay_portrait(tmp_path):
    # 9-column grid key-value form (e.g. 公司基本情况表) has <= 4 non-empty cells in header rows -> MUST stay Portrait
    kv_rows = [
        ["响应人名称", "青岛雅合科技发展有限公司", "", "", "", "", "", "", ""],
        ["注册地址", "山东省青岛市市北区洛阳路11号3层", "", "", "法定代表人", "王红军", "", "", ""],
        ["统一社会信用代码", "9137020076670639XH", "", "", "注册资本", "壹仟贰佰万元整", "", "", ""],
    ]
    # Blank 7-col deviation table -> sparse content, stays Portrait
    blank_dev = [
        ["序号", "名称", "条目号", "采购规格", "响应规格", "偏离", "说明"],
        ["1", "", "", "", "", "", ""],
        ["2", "", "", "", "", "", ""],
    ]
    assert draft._rows_want_auto_landscape(kv_rows) is False
    assert draft._rows_want_auto_landscape(blank_dev) is False

    out = tmp_path / "stay-portrait.docx"
    draft._render("bid", [("forms", [{"type": "table", "rows": kv_rows}, {"type": "table", "rows": blank_dev}])], out, "测试")
    doc = Document(out)
    assert [s.orientation for s in doc.sections] == [WD_ORIENT.PORTRAIT]


def test_two_back_to_back_wide_tables_share_one_landscape_section(tmp_path):
    blocks = [
        {"type": "p", "text": "纵向正文"},
        {"type": "heading", "level": 2, "text": "7.2 业绩材料"},
        {"type": "table", "rows": _crowded_perf_rows()},
        {"type": "p", "text": "上表为前3项业绩统计。"},
        {"type": "p", "text": "响应人业绩统计表（续表，与上表栏头一致）"},
        {"type": "table", "rows": _crowded_perf_rows()},
        {"type": "p", "text": "表后长段说明：" + "明" * 280},
    ]
    out = tmp_path / "shared-land.docx"
    draft._render("bid", [("ch7_perf", blocks)], out, "测试")
    doc = Document(out)
    # Exactly Portrait -> ONE shared Landscape section -> Portrait (no stray portrait page in between!)
    assert [s.orientation for s in doc.sections] == [WD_ORIENT.PORTRAIT, WD_ORIENT.LANDSCAPE, WD_ORIENT.PORTRAIT]


def test_portrait_docx_source_table_auto_scales_to_landscape_width(tmp_path, monkeypatch):
    # Build a portrait tender DOCX containing an 8-column performance table (~15cm wide)
    src = Document()
    sec = src.sections[0]
    sec.orientation = WD_ORIENT.PORTRAIT
    sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
    sec.left_margin = sec.right_margin = Cm(3.0)
    tbl = src.add_table(rows=3, cols=8)
    headers = ["序号", "项目名称", "项目负责人", "发包人", "服务地点", "服务日期", "合同额（万元）", "本项目拟投入人员是否参与"]
    col_cm = [1.0, 2.8, 1.5, 2.8, 1.5, 2.0, 1.6, 1.8]  # sum = 15.0cm (portrait)
    tbl_grid = tbl._tbl.find(qn("w:tblGrid"))
    for grid_col, width_cm in zip(tbl_grid.findall(qn("w:gridCol")), col_cm):
        grid_col.set(qn("w:w"), str(int(round(width_cm * 567))))
    for r_i, row in enumerate(tbl.rows):
        for c_i, cell in enumerate(row.cells):
            cell.width = Cm(col_cm[c_i])
            if r_i == 0:
                cell.paragraphs[0].text = headers[c_i]
    docx_path = tmp_path / "tender.docx"
    src.save(docx_path)
    docx_bytes = docx_path.read_bytes()

    pdf_buf = io.BytesIO()
    c = Canvas(pdf_buf, pagesize=(400, 400))
    c.drawString(20, 360, "Tender")
    c.showPage()
    c.save()
    pdf_path = tmp_path / "tender.pdf"
    pdf_path.write_bytes(pdf_buf.getvalue())

    facts_path = tmp_path / "facts.json"
    facts_path.write_text("[]", encoding="utf-8")
    ocr_path = tmp_path / "ocr.json"
    ocr_path.write_text("[]", encoding="utf-8")

    def bind(p: Path):
        return {"path": str(p), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}

    manifest = {
        "schema_version": 1,
        "pdf": {**bind(pdf_path), "source_id": "T1", "title": "tender.pdf"},
        "docx": [{**bind(docx_path), "source_id": "D1", "title": "tender.docx", "role": "tender"}],
        "groups": [],
        "evidence": [],
        "facts": bind(facts_path),
        "ocr": bind(ocr_path),
    }
    m_path = tmp_path / "manifest.json"
    m_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("DSH_BID_MANIFEST", str(m_path))
    knowledge._loaded.cache_clear()

    fills = [
        [1, 0, "1"],
        [1, 1, "长庆油田分公司第三输油处2025年阴极保护系统检测与维护项目"],
        [1, 2, "【待办-P2：核填项目负责人】"],
        [1, 3, "中国石油天然气股份有限公司长庆油田分公司第三输油处"],
        [1, 4, "【待办-P2：核填服务地点】"],
        [1, 5, "【待办-P2：核填实际服务起止日期】"],
        [1, 6, "71.456007"],
        [1, 7, "【待办-P1：经办确认后填写】"],
    ]
    blocks = [
        {"type": "p", "text": "前序竖向段落"},
        {"type": "heading", "level": 2, "text": "7.2 业绩材料"},
        {"type": "source_table", "source_id": "D1", "block": 1, "fills": fills},
        {"type": "p", "text": "表后竖向正文", "page_break_before": True},
    ]
    out = tmp_path / "docx-source-auto-land.docx"
    draft._render("bid", [("ch7_perf", blocks)], out, "测试")
    rendered = Document(out)
    assert [s.orientation for s in rendered.sections] == [WD_ORIENT.PORTRAIT, WD_ORIENT.LANDSCAPE, WD_ORIENT.PORTRAIT]
    # Verify copied DOCX table grid was proportionally expanded to fill A4 Landscape usable width (> 22cm, ~23.3-24.6cm)
    tbl_el = rendered.tables[0]._tbl
    grid_sum_twips = sum(int(col.get(qn("w:w"))) for col in tbl_el.find(qn("w:tblGrid")).findall(qn("w:gridCol")))
    grid_sum_cm = grid_sum_twips / 567.0
    assert grid_sum_cm > 22.0, f"Expected landscape-scaled table > 22cm, got {grid_sum_cm:.2f}cm"

    # Now test explicit append_rows AND adjacent matching continuation table auto-merge on the same DOCX source_table!
    cont_rows = [
        headers,
        ["4", "长庆油田分公司第三输油处2025年阴极保护系统检测与维护项目", "【待办-P2：核填项目负责人】",
         "中国石油天然气股份有限公司长庆油田分公司第三输油处", "【待办-P2：核填服务地点】",
         "【待办-P2：核填实际服务起止日期】", "27.136", "【待办-P1：经办确认后填写】"],
        ["5", "江西省天然气投资有限公司全线阴保有效性评价项目", "【待办-P2：核填项目负责人】",
         "江西省天然气投资有限公司", "【待办-P2：核填服务地点】",
         "【待办-P2：核填实际服务起止日期】", "62.289611", "【待办-P1：经办确认后填写】"],
    ]
    blocks_with_cont = [
        {"type": "p", "text": "前序竖向段落"},
        {"type": "heading", "level": 2, "text": "7.2 业绩材料"},
        {"type": "source_table", "source_id": "D1", "block": 1, "fills": fills},
        {"type": "break"},
        {"type": "p", "text": "响应人业绩统计表（续表，与上表栏头一致）"},
        {"type": "table", "rows": cont_rows},
        {"type": "p", "text": "表后说明"},
        {"type": "p", "text": "后续正文", "page_break_before": True},
    ]
    out_merged = tmp_path / "docx-merged-cont.docx"
    draft._render("bid", [("ch7_perf", blocks_with_cont)], out_merged, "测试")
    merged_doc = Document(out_merged)
    # Continuation table was absorbed into the single official source_table -> only ONE table total with 5 rows (3 template + 2 appended)
    assert len(merged_doc.tables) == 1
    assert len(merged_doc.tables[0].rows) == 5
    assert merged_doc.tables[0].cell(3, 0).text == "4"
    assert merged_doc.tables[0].cell(4, 6).text == "62.289611"
    # Repeating header row (<w:tblHeader/>) enabled on row 0
    assert merged_doc.tables[0]._tbl.findall(qn("w:tr"))[0].find(f"./{qn('w:trPr')}/{qn('w:tblHeader')}") is not None
    # No duplicate "续表" caption paragraph left behind
    assert not any("续表" in p.text for p in merged_doc.paragraphs)
    # Landscape section wraps the unified table cleanly
    assert [s.orientation for s in merged_doc.sections] == [WD_ORIENT.PORTRAIT, WD_ORIENT.LANDSCAPE, WD_ORIENT.PORTRAIT]


def test_source_table_append_rows_before_summary_row_and_guardrail_scans_appended_todos(tmp_path, monkeypatch):
    import sys
    from experiments.deepseek_harness import guardrail

    # 1. PDF source_table with trailing "合计" summary row & merge -> append_rows inserts BEFORE "合计" and shifts merge!
    native = {
        "rows": [
            ["序号", "名称", "金额"],
            ["1", "", ""],
            ["合计", "", ""],
        ],
        "merges": [[2, 0, 2, 1]],
        "row_heights_cm": [1.0, 0.9, 1.0],
    }
    monkeypatch.setattr(knowledge, "tender_table", lambda page, table, **kw: native)
    if "knowledge" in sys.modules:
        monkeypatch.setattr(sys.modules["knowledge"], "tender_table", lambda page, table, **kw: native)
    block = {
        "type": "source_table",
        "page": 1,
        "table": 1,
        "fills": [[1, 1, "项目一"], [1, 2, "100"]],
        "append_rows": [["2", "项目二", "【待办-P1：核填金额】"], ["3", "项目三", "200"]],
    }
    draft._check_block(block)
    out = tmp_path / "pdf-append.docx"
    draft._render("bid", [("quote", [block])], out, "测试")
    doc = Document(out)
    tbl = doc.tables[0]
    assert len(tbl.rows) == 5
    assert [tbl.cell(i, 0).text for i in range(5)] == ["序号", "1", "2", "3", "合计"]
    # Guardrail TODO scanner must inspect append_rows!
    findings = []
    counts = guardrail._check_todo_markers(
        {"bid": [("quote", [block])], "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])]},
        findings,
    )
    assert counts["P1"] == 1
    assert findings == []

