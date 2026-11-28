from pathlib import Path

import pytest
from docx import Document
from docx.oxml.ns import qn

from company_bid.models import DocumentPackage, file_sha256
from company_bid.rendering import render_package
from company_bid.sample import create_synthetic_sample
from test_rendering import package_for


def _record_package(tmp_path, source_text, columns, rows, *, source_refs=("S-TENDER",), extra_tables=()):
    data = package_for(create_synthetic_sample(tmp_path / "input")).model_dump()
    source = next(item for item in data["sources"] if item["source_id"] == "S-TENDER")
    path = Path(source["path"])
    with path.open("a", encoding="utf-8") as stream:
        stream.write(source_text + "\n")
    source.update(sha256=file_sha256(path), locator="合成招标文件最后一行")
    requirement = next(item for item in data["requirements"] if item["requirement_id"] == "R-002")
    requirement["text"] = source_text
    section = next(item for item in data["sections"] if item["section_id"] == "S2")
    base = dict(section_id="S2", source_refs=list(source_refs), requirement_refs=["R-002"])
    guide = dict(table_id="PLAN-TBL-EXAMPLE", title="记录和移交安排", columns=columns,
                 rows=[[{"text": cell} for cell in row] for row in rows], proposal_note="按现场条件核对。")
    section["blocks"].extend({"kind": "table", "table": {**base, **table}} for table in (guide, *extra_tables))
    return DocumentPackage.model_validate(data)


@pytest.mark.parametrize(("name", "name_column", "fields_column", "field_list", "expected"), [
    ("机房环境观测表", "记录名称", "采集字段", "房间、点位编号、观测值、单位、复测情况、移交编号",
     ["房间", "点位编号", "观测值", "单位", "复测情况", "移交编号"]),
    ("文献交接记录", "表单名称", "填写字段", "文献号，载体，完整性情况，移交批次，接收人及日期",
     ["文献号", "载体", "完整性情况", "移交批次", "接收人及日期"]),
])
def test_named_record_roster_yields_an_editable_blank_sample(tmp_path, name, name_column, fields_column, field_list, expected):
    package = _record_package(tmp_path, f"现场填写《{name}》，逐项记录后移交。",
        ["交接要求", fields_column, name_column],
        [["按指定路径移交。", field_list, name], ["供参考。", "数量、备注", "其他核对表"]])
    snapshot = package.model_dump()
    word_path = render_package(package, tmp_path / "out")["bid_docx"]["path"]
    bid = Document(word_path)

    assert package.model_dump() == snapshot
    assert len(bid.tables) == 4
    assert [cell.text for cell in bid.tables[1].rows[1].cells] == ["按指定路径移交。", field_list, name]
    sample = bid.tables[2]
    assert sample._tbl.getprevious().xpath(".//w:t/text()") == [f"{name}（拟用样表）"]
    assert [cell.text for cell in sample.rows[0].cells] == expected
    assert sample.rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    description = sample._tbl.xpath("./w:tblPr/w:tblDescription")[0].get(qn("w:val"))
    assert "记录名称见原件。表列为本方案拟用字段" in description
    assert description.endswith("R-002、S-TENDER")
    assert len(sample.rows) == 3
    for row in sample.rows[1:]:
        assert row.height.pt >= 24
        assert [cell.text for cell in row.cells] == [""] * len(expected)
    assert not bid.settings.element.xpath("./w:documentProtection")

    sample.cell(1, 0).text = "填写一"
    sample.cell(2, 0).text = "填写二"
    edited = tmp_path / "edited.docx"
    bid.save(edited)
    reopened = Document(edited).tables[2]
    assert [reopened.cell(i, 0).text for i in (1, 2)] == ["填写一", "填写二"]


@pytest.mark.parametrize(("source_text", "source_refs", "name_column", "rows", "extra_tables"), [
    ("现场作业，参考《取样记录表》表式。", ("S-TENDER",), "记录名称", [["取样记录表", "批次、点位"]], ()),
    ("现场无需填写《取样记录表》。", ("S-TENDER",), "记录名称", [["取样记录表", "批次、点位"]], ()),
    ("按附件一规定格式，现场填写《取样记录表》。", ("S-TENDER",), "记录名称", [["取样记录表", "批次、点位"]], ()),
    ("现场填写《取样记录表》。", ("S-COMPANY",), "记录名称", [["取样记录表", "批次、点位"]], ()),
    ("现场填写《取样记录表》。", ("S-TENDER",), "工序", [["取样记录表", "批次、点位"]], ()),
    ("现场填写《取样记录表》。", ("S-TENDER",), "记录名称", [["取样记录表", "批次、距离（mm）、阈值≥五"]], ()),
    ("现场填写《取样记录表》。", ("S-TENDER",), "记录名称", [["取样记录表", "批次、点位"], ["取样记录表", "批次、日期"]], ()),
    ("现场填写《取样记录表》。", ("S-TENDER",), "记录名称", [["取样记录表", "批次、点位"]],
     (dict(table_id="SOURCE-TABLE", title="取样记录表", columns=["批次", "点位"], rows=[[{}, {}]]),)),
])
def test_ambiguous_or_already_supplied_record_stays_in_original_guidance(
        tmp_path, source_text, source_refs, name_column, rows, extra_tables):
    package = _record_package(tmp_path, source_text, [name_column, "必填字段"], rows,
                              source_refs=source_refs, extra_tables=extra_tables)
    bid = Document(render_package(package, tmp_path / "out")["bid_docx"]["path"])
    assert len(bid.tables) == 3 + len(extra_tables)
    assert not any("拟用样表" in p.text for p in bid.paragraphs)
    assert [[cell.text for cell in row.cells] for row in bid.tables[1].rows[1:]] == rows


def test_fixed_form_in_another_response_section_suppresses_sample(tmp_path):
    package = _record_package(tmp_path, "现场填写《取样记录表》。", ["记录名称", "必填字段"],
                              [["取样记录表", "批次、点位"]])
    data = package.model_dump()
    data["sections"][0]["blocks"].append({"kind": "table", "table": {
        "table_id": "FIXED-RECORD", "title": "《取样记录表》", "section_id": "S1",
        "columns": ["原表批次", "原表对象"], "rows": [[{}, {}]],
        "source_refs": ["S-TENDER"], "requirement_refs": ["R-001"],
    }})
    bid = Document(render_package(DocumentPackage.model_validate(data), tmp_path / "out")["bid_docx"]["path"])
    assert len(bid.tables) == 4
    assert not any("拟用样表" in p.text for p in bid.paragraphs)
    assert [cell.text for cell in bid.tables[1].rows[0].cells] == ["原表批次", "原表对象"]
