from hashlib import sha256
from types import SimpleNamespace

from docx import Document
import pytest

from company_bid.models import Fact, ParagraphBlock, Section, SourceRef
from company_bid.source_format_rendering import (
    _deviation_line_slots, _docx_original_form_blocks, filled_form_line, source_form_fills,
)


def _issuer_docx(tmp_path, *, duration="2.4 工期：231日。", validity="自递交投标文件截止日起73日历日",
                 clause="3.3.1 除投标人须知前附表另有规定外，投标文件有效期应为73日，从招标文件规定的递交投标文件的截止时间开始计算。",
                 notice=(), validity_label="投标文件有效期", row_order=None):
    doc = Document()
    doc.add_paragraph("采购工程完整版名称")
    doc.add_paragraph("第一章  招标公告")
    doc.add_paragraph("采购工程简称")
    for line in (*notice, duration):
        doc.add_paragraph(line)
    doc.add_paragraph("第二章 投标人须知")
    doc.add_paragraph("投标人须知前附表")
    front = doc.add_table(rows=3, cols=3)
    for row, texts in zip(front.rows, [("条款编号", "条款名称", "编列内容"),
                      ("3.2.1", "报价有效期", "由投标人自行申报"), ("3.3.1", validity_label, validity)], strict=True):
        for cell, text in zip(row.cells, texts, strict=True):
            cell.text = text
    doc.add_paragraph("3.3 投标文件有效期")
    doc.add_paragraph(clause)
    doc.add_paragraph("第七章 投标文件格式")
    doc.add_paragraph("×××工程项目")
    doc.add_paragraph("投标文件")
    doc.add_paragraph("项目编号：")
    doc.add_paragraph("一、投标函")
    letter_lines = ("2．承诺投标有效期为____天内不撤销。", "1．我方承诺，建设工期为  日历天，报价____元。",
                    "（签字人）签字：____", "报价有效期：____天", "保修期：____天")
    for text in letter_lines:
        doc.add_paragraph(text)
    doc.add_paragraph("（二）投标函附录")
    doc.add_paragraph("")
    rows = [("施工工期", ""), ("保修期", ""), ("投标有效期", ""), ("采购文件编号", ""), ("工程名称", ""),
            ("投标人全称", ""), ("报价", "人民币____元"), ("签字", "")]
    rows = [rows[index] for index in row_order] if row_order else rows
    table = doc.add_table(rows=len(rows), cols=2)
    for row, texts in zip(table.rows, rows, strict=True):
        for cell, text in zip(row.cells, texts, strict=True):
            cell.text = text
    doc.add_paragraph("三、其他表格")
    wrong = doc.add_table(rows=len(rows), cols=2)
    for row, texts in zip(wrong.rows, rows, strict=True):
        for cell, text in zip(row.cells, texts, strict=True):
            cell.text = text
    path = tmp_path / "原件.docx"
    doc.save(path)
    file_hash = sha256(path.read_bytes()).hexdigest()
    original = SourceRef(source_id="issuer", title="原件", path=path, sha256=file_hash, locator="全文", kind="tender")
    company = original.model_copy(update={"source_id": "company", "kind": "company_material"})
    sources = [original, company]
    locations = _docx_original_form_blocks(path)

    def scope(text, loc, ident, basis="native_block_text_v1", suffix=""):
        source = original.model_copy(update={"source_id": ident, "locator": (
            f"{loc}; basis={basis}; chars[0:{len(text)}]; quote_sha256={sha256(text.encode()).hexdigest()}{suffix}")})
        sources.append(source)
        return ident

    paragraphs = [ParagraphBlock(kind="paragraph", text=text, content_role="neutral", source_refs=[scope(text, loc, f"B{i}")])
                  for i, (loc, (_, _, text)) in enumerate(locations.items()) if text in letter_lines]
    quote = "\n".join("\t".join(row) for row in rows)
    inventory = ",".join(f"r{r}c{c}" for r, row in enumerate(rows) for c, cell in enumerate(row) if cell)
    table_locations = [loc for loc, (node, _, _) in locations.items() if node.tag.endswith("}tbl")]
    widths = [float(node.w.twips) for node in table._tbl.tblGrid.gridCol_lst]

    def section(section_id, loc):
        ref = scope(quote, loc, section_id, "table_rows_tsv_v1", f"; cells={inventory}")
        return Section(section_id=section_id, title="补充响应表格", level=1, requirement_refs=["R"], blocks=[{
            "kind": "table", "table": {"table_id": f"T-{section_id}", "title": "原表", "section_id": section_id,
            "columns": ["项目", "内容"], "header_from_columns": False, "repeat_header_rows": 0, "column_widths": widths,
            "rows": [[{"text": cell} for cell in row] for row in rows], "source_refs": [ref],
            "requirement_refs": ["R"]}}])

    letter = Section(section_id="LETTER", title="一、投标函", level=1, requirement_refs=["R"], blocks=paragraphs)
    appendix = section("APPENDIX", table_locations[-2])
    copied = section("OTHER", table_locations[-1])
    package = SimpleNamespace(sources=sources, requirements=[], company=SimpleNamespace(name="某公司"),
        project=SimpleNamespace(name="采购工程完整版名称", source_refs=["issuer"]), facts=[
        Fact(fact_id="name", label="项目名称", value="采购工程完整版名称", source_refs=["issuer"]),
        Fact(fact_id="number", label="project_number", value="BID-2026-1", source_refs=["issuer"]),
        Fact(fact_id="bidder", label="公司名称", value="某公司", source_refs=["company"])])
    return package, letter, appendix, copied


def test_issuer_terms_fill_reordered_original_slots_only(tmp_path):
    package, letter, appendix, copied = _issuer_docx(tmp_path, row_order=[3, 4, 6, 2, 0, 7, 5, 1])
    fills = source_form_fills(package, letter)
    final = [filled_form_line(block.text, fills.get(index, ())) for index, block in enumerate(letter.blocks)]
    assert final[0] == "2．承诺投标有效期为73天内不撤销。"
    assert final[1] == "1．我方承诺，建设工期为231日历天，报价【待补】元。"
    assert final[2:] == [letter.blocks[2].text, "报价有效期：____天", "保修期：____天"]
    fills = source_form_fills(package, appendix)[0]
    assert {appendix.blocks[0].table.rows[r][0].text: value[0][2] for (r, c), value in fills.items() if c == 1} == {
        "施工工期": "231日历天", "投标有效期": "73日历日", "采购文件编号": "BID-2026-1",
        "工程名称": "采购工程完整版名称", "投标人全称": "某公司",
    }
    assert source_form_fills(package, copied) == {}


@pytest.mark.parametrize("overrides, unaffected", [
    ({"validity": "自递交投标文件截止日起74日历日"}, {1}),
    ({"validity": "自发出中标通知书起73日历日"}, {1}),
    ({"validity_label": "报价有效期"}, {1}),
    ({"duration": "2.4 工期：不超过231日。"}, {0}),
    ({"duration": "2.4 工期：231日（自合同签订日起，冬季停工另计）。"}, {0}),
    ({"notice": ("本项目共划分为两个标段。",)}, set()),
])
def test_conflicting_conditional_or_wrong_owned_terms_stay_blank(tmp_path, overrides, unaffected):
    package, letter, _, _ = _issuer_docx(tmp_path, **overrides)
    assert {index for index, fills in source_form_fills(package, letter).items()
            if any(value in {"73", "231"} for _, _, value in fills)} == unaffected


def test_cover_requires_original_range_for_project_placeholder(tmp_path):
    package, _, _, _ = _issuer_docx(tmp_path)
    cover_title = "×××工程项目"
    original = package.sources[0]
    by_text = {text: locator for locator, (_, _, text) in _docx_original_form_blocks(original.path).items()}
    quote = "\n".join((cover_title, "投标文件", "项目编号："))
    locator = (f"{by_text[cover_title]}; basis=consecutive_blocks_lf_v1; chars[0:{len(quote)}]; "
               f"quote_sha256={sha256(quote.encode()).hexdigest()}; through={by_text['项目编号：']}; blocks=b-1,b-2,b-3")
    package.sources.append(original.model_copy(update={"source_id": "cover", "locator": locator}))
    package.requirements.append(SimpleNamespace(requirement_id="R-FORM-COVER", text=quote, source_refs=["cover"]))
    cover = Section(section_id="COVER", title=cover_title, level=1, requirement_refs=["R-FORM-COVER"], blocks=[
        ParagraphBlock(kind="paragraph", text="投标文件", content_role="neutral", source_refs=["cover"])])
    fills = source_form_fills(package, cover, cover=True)[-1]
    assert filled_form_line(cover.title, fills) == package.project.name
    package.requirements[0].text += "伪造内容"
    assert not source_form_fills(package, cover, cover=True).get(-1)


def test_deviation_metadata_keeps_original_signing_and_declared_status():
    line = "招标文件编号：______   工程名称：_________"
    slots = _deviation_line_slots(line, metadata=True)
    assert [(line[start:end], field) for start, end, field, _ in slots] == [
        ("______", "project_number"), ("_________", "project_name")]
    declaration = "____（投标人名称）  已仔细审阅了招标文件。"
    assert _deviation_line_slots(declaration, metadata=False) == [(0, 11, "company_name", False)]
    assert _deviation_line_slots("项目名称：____ 项目编号：____ 已确认无偏离", metadata=True) == []
    assert _deviation_line_slots("代表签字：______", metadata=False) == []
    assert _deviation_line_slots("投标人：（盖章）", metadata=False) == []
    assert _deviation_line_slots("日 期：______", metadata=False) == []
