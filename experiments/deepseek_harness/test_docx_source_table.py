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


def test_word_source_table_clones_internal_embedded_image_and_keeps_external_link_blocked(tmp_path, monkeypatch):
    from io import BytesIO
    from PIL import Image as PILImage

    png_buf = BytesIO()
    PILImage.new("RGB", (24, 12), "navy").save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    source = Document()
    source.add_heading("第五章 响应文件格式", 1)
    tbl = source.add_table(rows=2, cols=2)
    tbl.cell(0, 0).paragraphs[0].add_run().add_picture(BytesIO(png_bytes), width=Cm(2))
    tbl.cell(0, 1).text = "数值"
    tbl.cell(1, 0).text = "项目"
    main = tmp_path / "embedded-img-form.docx"
    source.save(main)

    facts = tmp_path / "facts.json"
    facts.write_text("[]", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": 1, "main_tender": {"format": "docx", "source_id": "main"}, "pdf": None, "pdfs": [],
        "facts": _binding(facts), "docx": [_binding(main, "main")],
        "xlsx": [], "groups": [], "evidence": [],
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("DSH_BID_MANIFEST", str(manifest))
    loaded = knowledge._knowledge(manifest)
    ((_, block),) = list(guardrail.word_response_tables(loaded))

    out = tmp_path / "out.docx"
    draft._render("bid", [
        ("toc", [{"type": "toc"}]),
        ("form", [
            {"type": "heading", "text": "带图原表"},
            _source_table("main", block, [[1, 1, "100"]]),
            _source_table("main", block, [[1, 1, "200"]]),
        ]),
    ], out, "带图原表测试", names=draft.SEMI_FINISHED_NAMES)

    rendered = Document(out)
    assert len(rendered.tables) == 2
    assert rendered.tables[0].cell(1, 1).text == "100"
    assert rendered.tables[1].cell(1, 1).text == "200"
    blips = list(rendered.element.body.iter(qn("a:blip")))
    assert len(blips) == 2
    for blip in blips:
        rid = blip.get(qn("r:embed"))
        assert rid in rendered.part.rels
        assert not rendered.part.rels[rid].is_external
        assert rendered.part.rels[rid].target_part.blob == png_bytes
    doc_pr_ids = [n.get("id") for n in rendered.element.body.iter(qn("wp:docPr"))]
    assert len(doc_pr_ids) == 2 and len(set(doc_pr_ids)) == 2


def test_word_response_tables_ignores_prose_composition_and_unmountable_tables(tmp_path, monkeypatch):
    source = Document()
    source.add_heading("第二章 采购须知", 1)
    source.add_paragraph("本采购文件包括：")
    source.add_paragraph("（1）采购公告；")
    source.add_paragraph("第五章响应文件格式。")
    source.add_paragraph("（6）投标文件格式。")
    false_tbl = source.add_table(rows=2, cols=2)
    false_tbl.cell(0, 0).text = "否决情形"
    false_tbl.cell(0, 1).text = "否决事项"
    source.add_heading("第五章 响应文件格式", 1)
    source.add_paragraph("响应文件目录参考以下格式")
    real_tbl = source.add_table(rows=2, cols=2)
    real_tbl.cell(0, 0).text = "投标人名称"
    real_tbl.cell(0, 1).text = ""
    # Prose sentence referencing Chapter 1 must NOT terminate Chapter 5.
    source.add_paragraph("第一章投标人项目经理（项目负责人）资格要求。")
    after_prose_tbl = source.add_table(rows=2, cols=2)
    after_prose_tbl.cell(0, 0).text = "项目经理姓名"
    after_prose_tbl.cell(0, 1).text = ""
    # Table with external r:link must be excluded from word_response_tables and rejected by guardrail.
    ext_tbl = source.add_table(rows=2, cols=2)
    ext_tbl.cell(0, 0).text = "外链原表"
    ext_tbl._tbl.set(qn("r:link"), "rIdExternal")
    main = tmp_path / "prose-and-ext.docx"
    source.save(main)

    facts = tmp_path / "facts.json"
    facts.write_text("[]", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": 1, "main_tender": {"format": "docx", "source_id": "main"}, "pdf": None, "pdfs": [],
        "facts": _binding(facts), "docx": [_binding(main, "main")],
        "xlsx": [], "groups": [], "evidence": [],
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("DSH_BID_MANIFEST", str(manifest))
    loaded = knowledge._knowledge(manifest)

    found_blocks = [blk for _, blk in guardrail.word_response_tables(loaded)]
    table_by_header = {
        b["rows"][0][0]: b["block"]
        for b in loaded.docx_blocks["main"]
        if b["type"] == "table" and b.get("rows")
    }
    assert table_by_header["否决情形"] not in found_blocks
    assert table_by_header["外链原表"] not in found_blocks
    assert found_blocks == [table_by_header["投标人名称"], table_by_header["项目经理姓名"]]

    docs = {
        "bid": [
            ("toc", [{"type": "toc"}]),
            ("forms", [
                _source_table("main", table_by_header["投标人名称"]),
                _source_table("main", table_by_header["项目经理姓名"]),
                _source_table("main", table_by_header["外链原表"]),
            ]),
        ],
        "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])],
    }
    findings = []
    guardrail._check_docx_response_tables(loaded, docs, findings)
    assert [(f["rule"], f["blocks"]) for f in findings] == [
        ("docx_source_table_invalid", [table_by_header["外链原表"]]),
    ]


def test_evaluation_navigation_skips_locked_example_cell_in_docx_source_table(tmp_path, monkeypatch):
    source = Document()
    source.add_heading("第六章 投标文件格式", 1)
    tbl = source.add_table(rows=3, cols=3)
    tbl.cell(0, 0).text = "条款号"
    tbl.cell(0, 1).text = "评审因素"
    tbl.cell(0, 2).text = "投标文件对应页码"
    tbl.cell(1, 0).text = "1"
    tbl.cell(1, 1).text = "投标人名称"
    tbl.cell(1, 2).text = "示例：商务第2页"
    tbl.cell(2, 0).text = "2"
    tbl.cell(2, 1).text = "营业执照"
    tbl.cell(2, 2).text = ""
    main = tmp_path / "nav-example.docx"
    source.save(main)

    facts = tmp_path / "facts.json"
    facts.write_text("[]", encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": 1, "main_tender": {"format": "docx", "source_id": "main"}, "pdf": None, "pdfs": [],
        "facts": _binding(facts), "docx": [_binding(main, "main")],
        "xlsx": [], "groups": [], "evidence": [],
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("DSH_BID_MANIFEST", str(manifest))
    loaded = knowledge._knowledge(manifest)
    ((_, block),) = list(guardrail.word_response_tables(loaded))

    docs = {
        "bid": [
            ("toc", [{"type": "toc"}]),
            ("forms", [
                _source_table("main", block, [[2, 2, "[[link:qual|营业执照]]（第[[page:qual]]页）"]]),
            ]),
            ("qual", [{"type": "heading", "text": "营业执照", "anchor": "qual"}]),
        ],
        "issues": [("todo", [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])],
    }
    findings = []
    guardrail._evaluation_navigation(docs, loaded, {}, findings)
    assert findings == []

    # Leaving the fillable row (2, 2) empty must still be flagged by review_navigation.
    docs["bid"][1][1][0] = _source_table("main", block, [])
    guardrail._evaluation_navigation(docs, loaded, {}, findings)
    assert [(f["rule"], f["matched"]) for f in findings] == [("review_navigation", "营业执照")]


def test_cloned_docx_forms_and_tables_strip_outline_levels_to_protect_toc(tmp_path, monkeypatch):
    source = Document()
    source.add_heading("第五章 响应文件格式", 1)
    tbl = source.add_table(rows=2, cols=2)
    # Simulate tender authors putting direct w:outlineLvl=0 and Heading 1 style on table cells.
    cell_a = tbl.cell(0, 0).paragraphs[0]
    cell_a.text = "√"
    ol_a = OxmlElement("w:outlineLvl")
    ol_a.set(qn("w:val"), "0")
    cell_a._p.get_or_add_pPr().append(ol_a)

    cell_b = tbl.cell(0, 1).paragraphs[0]
    cell_b.style = "Heading 1"
    cell_b.text = "表头标题样式"

    cell_fill = tbl.cell(1, 0).paragraphs[0]
    ol_fill = OxmlElement("w:outlineLvl")
    ol_fill.set(qn("w:val"), "0")
    cell_fill._p.get_or_add_pPr().append(ol_fill)

    main = tmp_path / "toc-leak.docx"
    source.save(main)

    annex = Document()
    annex.add_heading("外附表内标题", 1)
    annex_p = annex.add_paragraph("带大纲级别段落")
    ol_p = OxmlElement("w:outlineLvl")
    ol_p.set(qn("w:val"), "1")
    annex_p._p.get_or_add_pPr().append(ol_p)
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
    ((_, block),) = list(guardrail.word_response_tables(loaded))

    out = tmp_path / "clean-toc.docx"
    draft._render("bid", [
        ("toc", [{"type": "heading", "text": "目录"}, {"type": "toc"}]),
        ("ch1", [
            {"type": "heading", "level": 1, "text": "一、价格文件"},
            _source_table("main", block, [[1, 0, "【待办-P1：填写包号】"]]),
            {"type": "issued_form", "source_id": "annex"},
        ]),
    ], out, "目录洁净测试", names=draft.SEMI_FINISHED_NAMES)

    rendered = Document(out)
    # Zero w:outlineLvl anywhere inside any table or inside any imported CBForm* style!
    for tbl_el in rendered.element.body.iter(qn("w:tbl")):
        assert list(tbl_el.iter(qn("w:outlineLvl"))) == []
    for style_el in rendered.styles.element.findall(qn("w:style")):
        sid = style_el.get(qn("w:styleId")) or ""
        if sid.startswith("CBForm"):
            assert list(style_el.iter(qn("w:outlineLvl"))) == []
    # Only the genuine bid heading ("一、价格文件") should have a Heading style; issued_form paragraphs must not.
    heading_texts = [p.text for p in rendered.paragraphs if p.style and p.style.name.startswith("Heading")]
    assert heading_texts == ["一、价格文件"]
    # And no direct w:outlineLvl should remain on any body paragraph from issued_form either.
    for p_el in rendered.element.body.findall(qn("w:p")):
        assert list(p_el.iter(qn("w:outlineLvl"))) == []
