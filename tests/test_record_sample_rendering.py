from pathlib import Path
from hashlib import sha256

import pytest
from docx import Document
from docx.oxml.ns import qn
from docx.shared import Pt

from company_bid.models import DocumentPackage, DocumentStyle, TableSpec, file_sha256
from company_bid.rendering import (_keep_written_record_together, _plain, _record_sample_tables, _render_table,
                                   render_package)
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


def _auxiliary_roster(tmp_path, rows, *, source_text="现场填写《检查主表》，逐项核对后移交。",
                      proposal="《检查主表》作为主件，配套测量与复核记录、异常清单和移交记录。",
                      split_scope=False, scope="记录交接", proposal_role="proposal", proposal_source="S-TENDER"):
    package = _record_package(tmp_path, source_text, ["记录名称", "填写字段", "记录用途"], rows)
    data = package.model_dump()
    section = next(item for item in data["sections"] if item["section_id"] == "S2")
    proposed_record = {
        "kind": "paragraph", "text": proposal, "content_role": proposal_role,
        "source_refs": [proposal_source], "requirement_refs": ["R-002"],
    }
    heading = {"kind": "heading", "text": scope, "level": 2, "requirement_refs": ["R-002"]}
    section["blocks"][-1:-1] = [heading, proposed_record]
    if split_scope:
        section["blocks"].insert(-1, {**heading, "text": "其他项目资料"})
    return data, section


def _record_samples(bid):
    return {table._tbl.getprevious().xpath(".//w:t/text()")[0]: table for table in bid.tables
            if table._tbl.xpath("./w:tblPr/w:tblDescription")}


def _written_package(tmp_path, *, proposal=None, change=None):
    name = "装置校验记录表"
    source = f"按照《装置使用手册》现场核对，填写《{name}》。"
    fields = ("工作区域、对象与编号、检查日期、检查项目、实测值及单位、"
              "运行状态、是否异常、检查人和复核人")
    package = _record_package(tmp_path, source, ["对象", "记录字段"], [["装置", "日期、仪器"]])
    data = package.model_dump()
    source_row = next(row for row in data["sources"] if row["source_id"] == "S-TENDER")
    digest = sha256(source.encode()).hexdigest()
    source_row["locator"] = f"paragraph:1; quote_sha256={digest}" if change != "no_exact_quote" else "paragraph:1"
    section = next(item for item in data["sections"] if item["section_id"] == "S2")
    section["blocks"].extend([
        {"kind": "heading", "text": "装置校验", "level": 2, "requirement_refs": ["R-002"]},
        {"kind": "paragraph", "text": proposal or f"检查结果填入《{name}》，字段至少包括{fields}，数值按现场填写。",
         "content_role": "proposal", "source_refs": ["S-TENDER"], "requirement_refs": ["R-002"]},
        {"kind": "heading", "text": "交接复核", "level": 2 if change == "different_branch" else 3,
         "requirement_refs": ["R-002"]},
        {"kind": "paragraph", "text": (f"《{name}》现场填写，保持原始记录可追溯。字段包括检查日期、检查项目、检查人。"
                                      if change != "conflict" else f"填写《{name}》，字段包括设备厂家、开工日期。"),
         "content_role": "proposal", "source_refs": ["S-TENDER"], "requirement_refs": ["R-002"]},
    ])
    if proposal is not None:
        section["blocks"].pop()
    if change == "fixed_form":
        data["sections"][0]["blocks"].append({"kind": "table", "table": {
            "table_id": "OFFICIAL", "section_id": "S1", "title": f"《{name}》", "columns": ["原表范围", "实际情况"],
            "rows": [[{}, {}]], "source_refs": ["S-TENDER"], "requirement_refs": ["R-001"],
        }})
    return DocumentPackage.model_validate(data)


def test_wide_narrative_declaration_yields_one_same_task_field_value_form(tmp_path):
    package = _written_package(tmp_path)
    snapshot = package.model_dump()
    files = render_package(package, tmp_path / "out", review_document_mode="layered")
    bid = Document(files["bid_docx"]["path"])
    table, = _record_samples(bid).values()
    expected = ["工作区域", "对象与编号", "检查日期", "检查项目", "实测值及单位", "运行状态", "是否异常", "检查人", "复核人"]
    assert len(table.columns) == 4 and len(table.rows) == 6
    assert [c.text for row in table.rows[1:] for c in row.cells[::2] if c.text] == expected
    assert all(c.text == "" for row in table.rows[1:] for c in row.cells[1::2])
    assert table.rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    assert all(row._tr.xpath("./w:trPr/w:cantSplit") for row in table.rows)
    assert all(p.paragraph_format.keep_with_next for row in table.rows for c in row.cells for p in c.paragraphs)
    assert table._tbl.getnext().pPr.keepNext.val
    assert "核对《装置使用手册》及是否另有专表" in "\n".join(p.text for p in bid.paragraphs)
    assert files["review_document_index"]["written_record_samples"][0]["fields"] == expected
    assert _record_samples(bid).keys() == {"装置校验记录表（拟用样表）"}
    assert package.model_dump() == snapshot
    table.cell(1, 1).text = "现场填写"
    path = tmp_path / "edited.docx"
    bid.save(path)
    assert _record_samples(Document(path))["装置校验记录表（拟用样表）"].cell(1, 1).text == "现场填写"


def test_tall_writable_record_repeats_header_without_chaining_data_rows():
    document = Document()
    document.sections[-1].page_height = Pt(245)
    style = DocumentStyle()
    spec = TableSpec(table_id="FORM", section_id="TEST", title="设备核验表（拟用样表）",
                     columns=["字段", "实际填写"], rows=[[{"text": "设备所在区域"}, {}] for _ in range(8)],
                     source_refs=["S-REVIEW"], requirement_refs=["R-REVIEW"])
    table = _render_table(document, spec, {}, style)
    note = _plain(document, "按现场数据填写。", style)
    _keep_written_record_together(document, table, spec.title, note, style)
    assert table.rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    assert all(row._tr.xpath("./w:trPr/w:cantSplit") for row in table.rows[1:])
    assert all(not p.paragraph_format.keep_with_next for row in table.rows[1:] for c in row.cells for p in c.paragraphs)


@pytest.mark.parametrize("change", ["no_exact_quote", "different_branch", "conflict", "fixed_form"])
def test_narrative_forms_require_one_proven_scope_and_no_official_form(tmp_path, change):
    bid = Document(render_package(_written_package(tmp_path, change=change), tmp_path / "out")["bid_docx"]["path"])
    assert not _record_samples(bid)


@pytest.mark.parametrize("proposal", [
    "不需要填写《装置校验记录表》，字段包括时间、日期。",
    "填入《装置校验记录表》，另建《原始记录》，字段包括日期、单位。",
    "填入《装置校验记录表》，随后处理异常。字段包括日期、单位。",
    "填入《装置校验记录表》，字段包括日期、温度（℃）。",
    "填入《装置校验记录表》，字段包括日期、四十天。",
    "填写《装置校验记录表》，交付异常清单和复测记录。",
])
def test_narrative_form_cannot_borrow_other_fields_or_project_unverified_values(tmp_path, proposal):
    bid = Document(render_package(_written_package(tmp_path, proposal=proposal), tmp_path / "out")["bid_docx"]["path"])
    assert not _record_samples(bid)


def test_auxiliary_samples_keep_their_own_fields_and_declared_use(tmp_path):
    rows = [
        ["检查主表", "对象、位置", "随服务报告归档"],
        ["测量与复核记录", "点位、测量值、单位、测量人及日期", "随检查主表归档"],
        ["异常清单", "原因、初测值、复测值、复核人及日期", "经指定岗位确认后继续跟踪"],
        ["异常清单", "原因、初测值、复测值、复核人及日期", "经指定岗位确认后继续跟踪"],
        ["移交记录", "接收人、签收日期", "已归档"],
    ]
    data, _ = _auxiliary_roster(tmp_path, rows)
    package = DocumentPackage.model_validate(data)
    snapshot = package.model_dump()
    word_path = render_package(package, tmp_path / "out")["bid_docx"]["path"]
    bid = Document(word_path)
    samples = _record_samples(bid)

    assert package.model_dump() == snapshot
    assert [[cell.text for cell in row.cells] for row in bid.tables[1].rows[1:]] == rows
    assert list(samples) == ["检查主表（拟用样表）", "测量与复核记录（拟用样表）", "异常清单（拟用样表）"]
    assert "记录名称见原件" in samples["检查主表（拟用样表）"]._tbl.xpath(
        "./w:tblPr/w:tblDescription")[0].get(qn("w:val"))
    assert len([p for p in bid.paragraphs if p.text == "本技术方案拟用辅助记录，供实施时填写。"]) == 2
    for name, fields, purpose in rows[1:3]:
        sample = samples[f"{name}（拟用样表）"]
        assert sample.rows[0]._tr.xpath("./w:trPr/w:tblHeader")
        assert [cell.text for cell in sample.rows[0].cells] == fields.split("、")
        assert len(sample.rows) == 3 and all(row.height.pt == 24 for row in sample.rows[1:])
        assert all(not cell.text for row in sample.rows[1:] for cell in row.cells)
        description = sample._tbl.xpath("./w:tblPr/w:tblDescription")[0].get(qn("w:val"))
        assert description == "名称和字段见本节拟用记录指导表。相关原件依据 R-002、S-TENDER"
        assert sample._tbl.getprevious().getprevious().xpath(".//w:t/text()") == ["本技术方案拟用辅助记录，供实施时填写。"]
        sample.cell(1, 0).text = purpose
    assert not bid.settings.element.xpath("./w:documentProtection")
    edited = tmp_path / "edited.docx"
    bid.save(edited)
    reopened = _record_samples(Document(edited))
    assert reopened["异常清单（拟用样表）"].cell(1, 0).text == rows[2][2]


@pytest.mark.parametrize(("rows", "plan_changes"), [
    ([["测量与复核记录", "", "随检查主表归档"], ["其他记录", "对象、位置", "随检查主表归档"]], {}),
    ([["测量与复核记录", "测点、单位（mV）", "随检查主表归档"]], {}),
    ([["测量与复核记录", "测点、位置", "未经授权不得调整运行状态"]], {}),
    ([["测量与复核记录", "测点、位置", "已填写并归档"]], {}),
    ([["测量与复核记录", "测点、位置", "归档"], ["测量与复核记录", "测点、接收人", "归档"]], {}),
    ([["测量与复核记录", "测点、位置", "归档"], ["测量与复核记录", "测点、位置", "办理用途待核"]], {}),
    ([["复核记录", "对象、位置", "随检查主表归档"]], {"proposal": "《检查主表》作为主件，配套测量与复核记录。"}),
    ([["测量与复核记录", "测点、位置", "随检查主表归档"]], {"split_scope": True}),
    ([["测量与复核记录", "测点、位置", "随检查主表归档"]], {"scope": "技术评分"}),
    ([["测量与复核记录", "测点、位置", "随检查主表归档"]], {"scope": "合同履约事项"}),
    ([["测量与复核记录", "测点、位置", "随检查主表归档"]], {"proposal_role": "neutral"}),
    ([["测量与复核记录", "测点、位置", "随检查主表归档"]], {"proposal_source": "S-COMPANY"}),
    ([["测量与复核记录", "测点、位置", "随检查主表归档"]], {"source_text": "测量与复核记录须采用附件一既定格式。"}),
    ([["测量与复核记录", "测点、位置", "随检查主表归档"]], {"source_text": "测量与复核记录按附件一填写。"}),
])
def test_unverified_auxiliary_routes_leave_the_guidance_as_received(tmp_path, rows, plan_changes):
    data, _ = _auxiliary_roster(tmp_path, rows, **plan_changes)
    bid = Document(render_package(DocumentPackage.model_validate(data), tmp_path / "out")["bid_docx"]["path"])
    assert not _record_samples(bid)
    assert [[cell.text for cell in row.cells] for row in bid.tables[1].rows[1:]] == rows


def test_auxiliary_sample_obeys_document_role_and_fixed_titles_across_sections(tmp_path):
    data, section = _auxiliary_roster(tmp_path, [["测量与复核记录", "测点、位置", "随检查主表归档"]])
    package = DocumentPackage.model_validate(data)
    response = next(item for item in package.sections if item.section_id == section["section_id"])
    sources = {source.source_id: source for source in package.sources}
    assert list(_record_sample_tables(response, package.requirements, sources, set(), set(), []))
    review = response.model_copy(update={"document_role": "review"})
    assert not list(_record_sample_tables(review, package.requirements, sources, set(), set(), []))

    data["sections"][0]["blocks"].append({"kind": "table", "table": {
        "table_id": "FIXED-AUXILIARY", "title": "《测量与复核记录》", "section_id": "S1",
        "columns": ["原表测点", "原表位置"], "rows": [[{}, {}]],
        "source_refs": ["S-TENDER"], "requirement_refs": ["R-001"],
    }})
    bid = Document(render_package(DocumentPackage.model_validate(data), tmp_path / "out")["bid_docx"]["path"])
    assert not _record_samples(bid)
    assert any([cell.text for cell in table.rows[0].cells] == ["原表测点", "原表位置"] for table in bid.tables)
