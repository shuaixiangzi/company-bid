"""DOCX native source-table assembly and mixed-format guardrail regressions."""

from copy import deepcopy
from decimal import Decimal
from hashlib import sha256
import json
from types import SimpleNamespace

from docx import Document
from docx.enum.section import WD_ORIENT, WD_SECTION_START
from docx.enum.table import WD_ROW_HEIGHT_RULE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt
import pytest

from experiments.deepseek_harness import draft, guardrail, knowledge


def _binding(path, source_id=None, role="tender"):
    result = {"path": str(path), "sha256": sha256(path.read_bytes()).hexdigest()}
    if source_id is not None:
        result.update(source_id=source_id, title=path.name, role=role)
    return result


@pytest.fixture()
def source_manifest(tmp_path, monkeypatch):
    source = Document()
    source.add_heading("第二章 合同条款", 1)
    source.add_table(rows=1, cols=1).cell(0, 0).text = "合同附件原文"
    section = source.add_section(WD_SECTION_START.NEW_PAGE)
    section.orientation = WD_ORIENT.LANDSCAPE
    section.page_width, section.page_height = Cm(29.7), Cm(21)
    section.left_margin = Cm(3)
    source.add_heading("第三章 投标文件格式", 1)
    source.add_heading("报价响应", 2)
    quote = source.add_table(rows=3, cols=3)
    quote.style = "Table Grid"
    quote.cell(0, 0).text = "固定响应字段"
    quote.cell(0, 1).merge(quote.cell(0, 2))
    quote.cell(1, 0).text = "签章位"
    quote.cell(1, 1).merge(quote.cell(2, 1))
    quote.rows[0].height, quote.rows[0].height_rule = Pt(22), WD_ROW_HEIGHT_RULE.EXACTLY
    borders = OxmlElement("w:tblBorders")
    for name in ("left", "right", "top", "bottom", "insideH", "insideV"):
        edge = OxmlElement("w:" + name)
        edge.set(qn("w:val"), "double")
        borders.append(edge)
    quote._tbl.tblPr.append(borders)
    field = OxmlElement("w:fldSimple")
    field.set(qn("w:instr"), "DOCPROPERTY Project")
    para = quote.cell(2, 2).paragraphs[0]
    field.append(para.add_run("原表显示文字")._r)
    para._p.append(field)
    source.add_heading("合同条件", 1)
    source.add_table(rows=1, cols=1).cell(0, 0).text = "不应随标回复"
    main = tmp_path / "主件.docx"
    source.save(main)

    annex = Document()
    annex.add_table(rows=1, cols=2).cell(0, 0).text = "采购报价补充"
    annex_path = tmp_path / "开标一览表.docx"
    annex.save(annex_path)
    facts = tmp_path / "facts.json"
    facts.write_text("[]", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": 1, "main_tender": {"format": "docx", "source_id": "main"}, "pdf": None, "pdfs": [],
        "facts": _binding(facts), "docx": [_binding(main, "main"), _binding(annex_path, "annex")],
        "xlsx": [], "groups": [], "evidence": [],
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("DSH_BID_MANIFEST", str(manifest))
    loaded = knowledge._knowledge(manifest)
    (_, block), (_, annex_block) = list(guardrail.word_response_tables(loaded))
    return main, manifest, loaded, block, annex_block


def _source_table(source, block, fills=None):
    return {"type": "source_table", "source_id": source, "block": block, "fills": fills or []}


def test_word_source_table_uses_exact_body_block_and_keeps_source_geometry(source_manifest, tmp_path):
    main, _, loaded, block, _ = source_manifest
    native = loaded.docx_table_block("main", block)
    assert {(slot["row"], slot["column"]) for slot in native["fillable_slots"]} >= {(0, 1), (1, 1)}
    assert not {(0, 0), (0, 2), (2, 1)} & {(slot["row"], slot["column"]) for slot in native["fillable_slots"]}
    before = main.read_bytes()
    path = tmp_path / "render.docx"
    draft._render("bid", [
        ("toc", [{"type": "toc"}]),
        ("form", [{"type": "heading", "text": "投标响应原表"}, _source_table("main", block, [[0, 1, "已核填槽"]])]),
        ("after", [{"type": "heading", "text": "普通主稿页"}]),
    ], path, "示例", names=draft.SEMI_FINISHED_NAMES)
    rendered = Document(path)
    assert len(rendered.tables) == 1
    table = rendered.tables[0]
    assert table.cell(0, 0).text == "固定响应字段"
    assert table.cell(0, 1).text == table.cell(0, 2).text == "已核填槽"
    assert table.cell(1, 1)._tc is table.cell(2, 1)._tc
    assert table.cell(2, 2).text == "原表显示文字"
    assert table.rows[0].height == Pt(22) and table.rows[0].height_rule == WD_ROW_HEIGHT_RULE.EXACTLY
    assert table._tbl.xpath("./w:tblPr/w:tblBorders/w:insideH/@w:val") == ["double"]
    assert [c.width for c in table.columns] == [c.width for c in Document(main).tables[1].columns]
    assert "DOCPROPERTY" not in "\n".join(draft._field_instructions(rendered.element.body))
    assert [s.orientation for s in rendered.sections] == [WD_ORIENT.PORTRAIT, WD_ORIENT.LANDSCAPE, WD_ORIENT.PORTRAIT]
    assert rendered.sections[1].left_margin == Document(main).sections[1].left_margin
    assert main.read_bytes() == before


def test_official_annex_with_signature_and_date_outside_grid_requires_issued_form(source_manifest, tmp_path):
    _, manifest, _, main_block, annex_block = source_manifest
    frozen = json.loads(manifest.read_bytes())
    row = frozen["docx"][1]
    original = Document(row["path"])
    outside = ["投标人（电子签章）：________", "日期：____年__月__日"]
    for paragraph in outside:
        original.add_paragraph(paragraph)
    original.save(row["path"])
    row.update(sha256=sha256((tmp_path / row["title"]).read_bytes()).hexdigest(), parent_id="main")
    manifest.write_text(json.dumps(frozen, ensure_ascii=False), encoding="utf-8")
    form_blocks = [_source_table("main", main_block), _source_table("annex", annex_block)]
    docs = {"bid": [("toc", [{"type": "toc"}]), ("forms", form_blocks)],
            "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])]}
    review = guardrail.verify_semi_finished(manifest, docs, tmp_path, "示例")
    assert [(f["rule"], f["blocks"]) for f in review["findings"]] == [("missing_issued_form_signature", [2, 3])]
    form_blocks[1] = {"type": "issued_form", "source_id": "annex"}
    assert guardrail.verify_semi_finished(manifest, docs, tmp_path, "示例")["passed"]
    target = tmp_path / "complete-issued-form.docx"
    draft._render("bid", docs["bid"], target, "示例", names=draft.SEMI_FINISHED_NAMES)
    assert all(text in [p.text for p in Document(target).paragraphs] for text in outside)


@pytest.mark.parametrize("fill", [
    [[0, 0, "覆盖标签"]], [[0, 2, "合并占位"]], [[2, 1, "纵合并占位"]], [[50, 0, "越界"]],
    [[0, 1, "首个"], [0, 1, "重复"]], [[False, 1, "布尔坐标"]],
])
def test_word_source_table_rejects_unsafe_fills(source_manifest, fill):
    _, _, _, block, _ = source_manifest
    with pytest.raises(ValueError, match="DOCX 原表"):
        draft._block(Document(), _source_table("main", block, fill), draft.DocumentStyle())


def test_word_source_table_blocks_external_relationship_and_mixed_locator(source_manifest):
    main, _, loaded, block, _ = source_manifest
    original = Document(main)
    native = loaded.docx_table_block("main", block)
    original.element.body[native["body_index"]].set(qn("r:link"), "rIdExternal")
    with pytest.raises(ValueError, match="外部关系部件"):
        draft._block(Document(), _source_table("main", block), draft.DocumentStyle(),
                     original_form=original, native_form=native)
    with pytest.raises(ValueError, match="DOCX 原表"):
        draft._check_block({**_source_table("main", block), "page": 1, "table": 1})


def _row(sheet, number, values):
    return {"row": number, "cells": [
        {"cell": f"{chr(65 + col)}{number}", "coordinate": f"{sheet}!{chr(65 + col)}{number}",
         "column": col + 1, "value": value}
        for col, value in enumerate(values)
    ]}


def test_guardrail_docx_and_xlsx_source_locations_without_primary_pdf(source_manifest, monkeypatch):
    _, manifest, loaded, block, annex_block = source_manifest
    terms = {"name": "需求清单", "rows": [
        _row("需求清单", 1, ["服务期限", "最高投标限价", "估算价", "报价方式"]),
        _row("需求清单", 2, ["300天", "0.98", "90万元", "折扣率报价"]),
    ]}
    scores = {"name": "商务评审标准", "rows": [
        _row("商务评审标准", 1, ["评审项目", "评审标准", "分值"]),
        _row("商务评审标准", 2, ["业绩证明", "按原件评审", "10"]),
    ]}
    loaded.xlsx_rows = {"public": {"role": "tender"}, "private": {"role": "project_supplement"}}
    loaded.xlsx_sheets = {"public": [terms, scores], "private": [deepcopy(terms)]}
    monkeypatch.setattr(knowledge, "_knowledge", lambda _path: loaded)
    docs = {"bid": [("toc", [{"type": "toc"}])], "issues": [
        ("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])]}
    bad = guardrail.verify_semi_finished(manifest, docs, manifest.parent, "示例")
    by_rule = {}
    for finding in bad["findings"]:
        by_rule.setdefault(finding["rule"], []).append(finding["location"])
    assert by_rule["missing_native_docx_response_form"] == [f"tender:main:block:{block}", f"tender:annex:block:{annex_block}"]
    assert by_rule["missing_official_xlsx_commercial_term"] == [f"tender:public:cell:需求清单!{col}2" for col in "ABC"]
    assert by_rule["missing_evaluation_index_table"] == ["tender:public:cell:商务评审标准!A2"]
    assert "tender_source_unavailable" not in by_rule
    docs["bid"].extend([
        ("index", [{"type": "heading", "text": "商务评审索引表"},
                   {"type": "table", "rows": [["评审项目", "本稿对应位置与页码"],
                                              ["业绩证明", "[[link:perf|业绩证明]] 第 [[page:perf]] 页"]]}]),
        ("quote", [_source_table("main", block), _source_table("annex", annex_block),
                   {"type": "p", "text": "服务期限：300天。最高投标折扣率：0.98。估算金额：90万元。"}]),
        ("perf", [{"type": "heading", "text": "业绩证明"}]),
    ])
    assert guardrail.verify_semi_finished(manifest, docs, manifest.parent, "示例")["passed"]


def test_guardrail_prevents_bare_self_score_in_docx_native_fill():
    loaded = SimpleNamespace(docx_table_block=lambda *_: {"rows": [["项目", "自评分"], ["企业业绩", ""]]})
    docs = {"bid": [("score", [_source_table("main", 8, [[1, 1, "8"]])])]}
    findings = []
    guardrail._check_overreach(docs, "", "", findings, loaded)
    assert [row["rule"] for row in findings] == ["overreach_self_score_cell"]


def test_xlsx_commercial_terms_preserve_explicit_header_units_and_leave_ranges_unresolved():
    header = _row("报价条件", 1, ["估算价（万元）", "最高投标折扣率（%）", "工期（天）"])
    sheet = {"name": "报价条件", "rows": [header, _row("报价条件", 2, ["90", "98", "300"])]}
    assert list(guardrail.xlsx_commercial_terms(sheet)) == [
        ("估算价", ("amount", Decimal("900000")), "报价条件!A2", "90万元"),
        ("最高限价", ("rate", Decimal(".98")), "报价条件!B2", "98%"),
        ("服务期限", ("duration", "300天"), "报价条件!C2", "300天"),
    ]
    assert not guardrail._commercial_matches(["估算价：900000。"], "估算价", ("amount", Decimal("900000")))
    assert not guardrail._commercial_matches(["服务期限：200–300天。"], "服务期限", ("duration", "300天"))
    sheet["rows"][1] = _row("报价条件", 2, ["80至90万元", "80%～90%", "10–20天"])
    assert list(guardrail.xlsx_commercial_terms(sheet)) == []


def test_fixed_amount_guardrail_keeps_mixed_source_locator_types():
    loaded = SimpleNamespace(
        main_row={"source_id": "main"}, pdf_row=None,
        tender_pages=lambda: iter([("scan", 5, "暂估价 8,000 元，修改该金额将导致否决。")]),
        docx_rows={"main": {"role": "tender"}},
        docx_blocks={"main": [{"type": "paragraph", "block": 11, "text": "安全生产费 4 万元，不得更改，否则否决。"}]},
        xlsx_rows={"sheet": {"role": "tender"}},
        xlsx_sheets={"sheet": [{"name": "招标清单", "rows": [
            _row("招标清单", 8, ["暂列金额", "20万元", "不得更改，否则否决"]),
        ]}]},
    )
    findings = []
    docs = {"bid": [("quote", [{"type": "p", "text": "核对固定金额。"}])]}
    guardrail._check_mandatory_fixed_amounts(docs, loaded, findings)
    assert [row["location"] for row in findings] == [
        "tender:scan:page:5", "tender:main:block:11", "tender:sheet:cell:招标清单!A8",
    ]
    assert [row["matched"] for row in findings] == ["8,000元", "4万元", "20万元"]
