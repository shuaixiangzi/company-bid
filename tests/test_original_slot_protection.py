"""Protection of fixed template text, slot edits, and run formatting in source forms."""

from __future__ import annotations

from pathlib import Path
import sys

from docx import Document
from docx.oxml.ns import qn
from docx.shared import Cm
import pytest

HARNESS_DIR = Path(__file__).resolve().parents[1] / "experiments" / "deepseek_harness"
if str(HARNESS_DIR) not in sys.path:
    sys.path.insert(0, str(HARNESS_DIR))

import draft  # noqa: E402


ALLOWED = [
    ("报价：________元", "报价：100元"),
    ("____年__月__日", "2026年12月26日"),
    ("XX工程（项目名称）", "XX工程"),
    ("□是  □否", "☑是  □否"),
    ("地址：", "地址：青岛市黄岛区"),
    ("备注：", "备注：【待办-P1：填写】"),
    ("年毕业于                  学校            专业", "2015年毕业于中国石油大学油气储运专业"),
    ("    台", "6台"),
    ("小写              元", "小写600元"),
    (
        "1、***项目，合同额***万元；\n2、***项目，合同额***万元；",
        "1、海南管网项目，合同额38.99万元；\n2、云南阴保整改项目，合同额116.21万元。",
    ),
]

FORBIDDEN = [
    ("工期：30日内", "工期：90日内"),
    ("合同额：30万元", "合同额：30元"),
    ("工期30日内完成", "工期90日内完成"),
    ("安全生产费：不含税10674.89元（不可竞争费）。", "安全生产费：不含税10674.89元。"),
    ("固定承诺条款", "修改后条款"),
    ("税率：13%", "税率：9%"),
    ("30  日内", "300日内"),
]


@pytest.mark.parametrize(("before", "after"), ALLOWED)
def test_validate_template_edit_allows_slots_and_prompts(before, after):
    assert draft._validate_template_edit(before, after) is True


@pytest.mark.parametrize(("before", "after"), FORBIDDEN)
def test_validate_template_edit_rejects_fixed_text_units_and_numbers(before, after):
    with pytest.raises(ValueError, match="固定文字"):
        draft._validate_template_edit(before, after)


def test_validate_template_edit_allows_blank_grade_slot_but_keeps_fixed_grade():
    assert draft._validate_template_edit("      级", "      二级") is True
    with pytest.raises(ValueError, match="固定文字"):
        draft._validate_template_edit("二级", "三级")
    with pytest.raises(ValueError, match="固定文字"):
        draft._validate_template_edit("等级：二级", "等级：三级")


def _prepared_table(doc, block):
    return draft._prepared_docx_table(block, doc, {"body_index": 0, "fillable_slots": []})


def test_docx_cell_edits_preserve_runs_formats_and_todo_and_reject_fixed_changes():
    doc = Document()
    table = doc.add_table(rows=1, cols=2)
    cell = table.cell(0, 0)
    p1 = cell.paragraphs[0]
    r1 = p1.add_run("甲方：")
    r1.bold = True
    blank = p1.add_run("____")
    blank.underline = True
    p1.add_run("；乙方：")
    p1.add_run("____")
    p2 = cell.add_paragraph()
    p2.paragraph_format.left_indent = Cm(1)
    todo = p2.add_run("【待办-P1：原待办保留】")
    draft._style_todo_run(todo)
    table.cell(0, 1).text = "固定：30日内，____万元"

    block = {
        "type": "source_table", "source_id": "t", "block": 1,
        "cell_edits": [
            [0, 0, "甲方：____", "甲方：甲公司"],
            [0, 0, "乙方：____", "乙方：乙公司"],
        ],
    }
    rendered = _prepared_table(doc, block)
    out = Document()
    out.element.body.sectPr.addprevious(rendered)
    out_cell = out.tables[0].cell(0, 0)
    assert out_cell.text == "甲方：甲公司；乙方：乙公司\n【待办-P1：原待办保留】"
    assert len(out_cell.paragraphs) == 2
    first_p = out_cell.paragraphs[0]
    assert first_p.runs[0].text == "甲方：" and first_p.runs[0].bold is True
    assert out_cell.paragraphs[1].paragraph_format.left_indent == p2.paragraph_format.left_indent
    todo_runs = out_cell.paragraphs[1].runs
    assert any("【待办-P1：原待办保留】" in r.text and r.bold and r.font.highlight_color is not None
               for r in todo_runs)

    with pytest.raises(ValueError, match="固定文字"):
        _prepared_table(doc, {
            "type": "source_table", "source_id": "t", "block": 1,
            "cell_edits": [[0, 1, "30日内", "90日内"]],
        })
    with pytest.raises(ValueError, match="固定文字"):
        _prepared_table(doc, {
            "type": "source_table", "source_id": "t", "block": 1,
            "cell_edits": [[0, 1, "万元", "元"]],
        })
    with pytest.raises(ValueError, match="未找到原文片段"):
        _prepared_table(doc, {
            "type": "source_table", "source_id": "t", "block": 1,
            "cell_edits": [
                [0, 1, "____", "【待办-P1：占位】"],
                [0, 1, "占位", "已填"],
            ],
        })
    with pytest.raises(ValueError, match="DOCX 原表"):
        _prepared_table(doc, {
            "type": "source_table", "source_id": "t", "block": 1,
            "fills": [[0, 1, "覆盖固定文字"]],
        })


def test_docx_cell_edit_todo_replacement_gets_todo_style():
    doc = Document()
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "备注：____"
    rendered = _prepared_table(doc, {
        "type": "source_table", "source_id": "t", "block": 1,
        "cell_edits": [[0, 0, "____", "【待办-P1：核填】"]],
    })
    out = Document()
    out.element.body.sectPr.addprevious(rendered)
    runs = out.tables[0].cell(0, 0).paragraphs[0].runs
    assert any("【待办-P1：核填】" in r.text and r.bold and r.font.highlight_color is not None for r in runs)


def test_docx_source_section_edits_protect_fixed_text_and_keep_paragraph_format():
    doc = Document()
    p1 = doc.add_paragraph()
    p1.paragraph_format.left_indent = Cm(1)
    p1.paragraph_format.line_spacing = 1.5
    bold = p1.add_run("承诺：30日内完成，")
    bold.bold = True
    p1.add_run("响应人（盖章）：")
    p1.add_run("____").underline = True
    p2 = doc.add_paragraph()
    p2.paragraph_format.first_line_indent = Cm(2)
    p2.add_run("地址：")
    section_info = {
        "blocks": [
            {"block": 1, "body_index": 0, "text": "承诺：30日内完成，响应人（盖章）：____"},
            {"block": 2, "body_index": 1, "text": "地址："},
        ]
    }

    def wrap(edits):
        return draft._prepared_docx_section(
            {"type": "source_section", "source_id": "t", "start_block": 1, "end_block": 2, "edits": edits},
            doc, section_info,
        )

    with pytest.raises(ValueError, match="固定文字"):
        wrap([[1, "30日内", "90日内"]])
    with pytest.raises(ValueError, match="固定文字"):
        wrap([[1, "____", "90日内"], [1, "30日内", "90日内"]])

    wrapper = wrap([[1, "____", "青岛公司"], [2, "地址：", "地址：青岛市"]])
    paras = wrapper.findall(qn("w:p"))
    assert draft._paragraph_plain_text(paras[0]) == "承诺：30日内完成，响应人（盖章）：青岛公司"
    assert paras[0].xpath("./w:pPr/w:ind/@w:left")
    assert paras[0].xpath("./w:pPr/w:spacing/@w:line") == ["360"]
    first_run = paras[0].find(qn("w:r"))
    assert first_run.find(f"./{qn('w:rPr')}/{qn('w:b')}") is not None
    assert draft._paragraph_plain_text(paras[1]) == "地址：青岛市"
    assert paras[1].xpath("./w:pPr/w:ind/@w:firstLine")


def test_pdf_source_table_protects_fixed_cells_and_allows_slot_edits(monkeypatch):
    import knowledge

    rows = [["工期", "30日内"], ["说明", "____万元"], ["备注", ""]]
    monkeypatch.setattr(knowledge, "tender_table", lambda *a, **k: {"rows": [list(r) for r in rows]})

    def render(block):
        document = Document()
        draft._table(document, {"type": "source_table", "page": 1, "table": 1, **block}, draft.DocumentStyle())
        return document

    with pytest.raises(ValueError, match="固定文字"):
        render({"cell_edits": [[0, 1, "30日内", "90日内"]]})
    with pytest.raises(ValueError, match="固定文字"):
        render({"cell_edits": [[1, 1, "万元", "元"]]})
    with pytest.raises(ValueError, match="固定文字"):
        render({"fills": [[0, 1, "90日内"]]})

    out = render({"cell_edits": [[1, 1, "____", "100"]], "fills": [[2, 1, "待补"]]})
    assert out.tables[0].cell(1, 1).text == "100万元"
    assert out.tables[0].cell(2, 1).text == "待补"


def test_validate_template_edit_allows_todo_after_label_with_blank_lines():
    before = "近年受上级奖励和处罚情况：\n\n\n"
    after = "近年受上级奖励和处罚情况：\n【待办-P2-#1】\n\n\n"
    assert draft._validate_template_edit(before, after) is True


@pytest.mark.parametrize(("before", "after"), [
    ("工期 交货期 30日", "工期 服务期 30日"),
    ("报价 不含税 100元", "报价 含税 100元"),
    ("响应人 承诺 30日", "响应人 保证 30日"),
    ("金额：3.0万元", "金额：30万元"),
    ("工期：30 日内", "工期：30 0日内"),
])
def test_validate_template_edit_rejects_fixed_blank_words_and_number_corruption(before, after):
    with pytest.raises(ValueError, match="固定文字"):
        draft._validate_template_edit(before, after)


def test_validate_template_edit_keeps_school_slots_and_retained_seal_marker():
    assert draft._validate_template_edit(
        "年毕业于        学校        专业",
        "2015年毕业于中国石油大学油气储运专业",
    ) is True
    assert draft._validate_template_edit("投标人：（盖公章）", "投标人：青岛公司（盖公章）") is True
    assert draft._validate_template_edit("投标人：____（盖公章）", "投标人：青岛公司（盖公章）") is True
    with pytest.raises(ValueError, match="固定文字"):
        draft._validate_template_edit("投标人：（盖公章）", "投标人：青岛公司")
    with pytest.raises(ValueError, match="固定文字"):
        draft._validate_template_edit("投标人：（盖公章）", "投标人：（盖公章）青岛公司")
    with pytest.raises(ValueError, match="固定文字"):
        draft._validate_template_edit("承诺：30日内完成", "承诺：30日内完成并补充正文")


@pytest.mark.parametrize(("before", "after"), [
    ("投标人（盖章）：          ", "投标人（盖章）：甲公司          "),
    ("投标人：          （盖章）", "投标人：甲公司          （盖章）"),
    (
        "本人        （姓名）系            （投标人名称）的代表",
        "本人 张甲 系 测试公司 的代表",
    ),
    ("投标人：\t\t（盖章）", "投标人：甲公司\t\t（盖章）"),
    ("名称：", "名称：甲公司"),
])
def test_validate_template_edit_allows_spaced_slot_insertions(before, after):
    assert draft._validate_template_edit(before, after) is True


@pytest.mark.parametrize(("before", "after"), [
    ("工期：30 日内", "工期：30 0日内"),
    ("工期：30  日内", "工期：300日内"),
    ("报价：10.50万元", "报价：100.50万元"),
    ("报价：10.50万元", "报价：10.5万元"),
    ("报价：10.50  万元", "报价：10.500  万元"),
    ("报价：100  元", "报价：100  万元"),
    ("工期  交货期", "工期  服务期交货期"),
    ("合同自双方签字  盖章之日起生效", "合同自双方签字  （1）盖章之日起生效"),
    ("合同生效后  双方应履行", "合同生效后  并补充条款双方应履行"),
])
def test_validate_template_edit_rejects_spaced_slots_and_fixed_text_misuse(before, after):
    with pytest.raises(ValueError, match="固定文字"):
        draft._validate_template_edit(before, after)


@pytest.mark.parametrize(("before", "after"), [
    ("姓名：资质等级", "姓名：韦永勇\u3000资质等级：二级注册建造师（机电工程）"),
    ("3、***项目，合同额***万元", "3、固阳-白云鄂博输气管道工程阴极保护，合同额185.0752万元"),
    ("……", "5、长春分公司站内阴极保护低标准治理及维修，合同额56.68万元"),
    ("年毕业于                  学校            专业", "2016年毕业于 哈尔滨理工大学 电气工程及其自动化 专业"),
    ("      年毕业于            学校        专业", "2013年毕业于 淄博职业学院 电力系统自动化技术 专业"),
    ("      年毕业于            学校        专业", "【待办-P1-#11】"),
])
def test_validate_template_edit_allows_real_bid_slot_patterns(before, after):
    assert draft._validate_template_edit(before, after) is True


def test_source_section_strips_sectpr_footer_reference_before_rel_check():
    from docx.oxml import OxmlElement

    doc = Document()
    p = doc.add_paragraph("日期：____年__月__日")
    p_pr = p._p.get_or_add_pPr()
    sect_pr = OxmlElement("w:sectPr")
    footer_ref = OxmlElement("w:footerReference")
    footer_ref.set(qn("w:type"), "default")
    footer_ref.set(qn("r:id"), "rIdFooter99")
    sect_pr.append(footer_ref)
    p_pr.append(sect_pr)

    wrapper = draft._prepared_docx_section(
        {
            "type": "source_section", "source_id": "t", "start_block": 1, "end_block": 1,
            "edits": [[1, "____年__月__日", "2026年12月27日"]],
        },
        doc,
        {"blocks": [{"block": 1, "body_index": 0, "text": "日期：____年__月__日"}]},
    )
    paras = wrapper.findall(qn("w:p"))
    assert len(paras) == 1
    assert draft._paragraph_plain_text(paras[0]) == "日期：2026年12月27日"
    assert not paras[0].xpath(".//w:sectPr | .//w:footerReference")
