from hashlib import sha256

from docx import Document
from docx.oxml.ns import qn
import pytest

from company_bid.models import DocumentPackage, file_sha256
from company_bid.rendering import render_package
from test_record_sample_rendering import _written_package


def inspection_package(tmp_path, *, variant=None):
    data = _written_package(tmp_path, change="fixed_form" if variant == "fixed_form" else None).model_dump()
    requirement = next(row for row in data["requirements"] if row["requirement_id"] == "R-002")
    scope = {
        "unlisted": "涵盖气压探头、校验表台。",
        "negative": "本次不涉及气压探头、液位探头。",
    }.get(variant, "涵盖气压探头、液位探头。")
    requirement["text"] = scope + requirement["text"]
    source = next(row for row in data["sources"] if row["source_id"] == "S-TENDER")
    with source["path"].open("a", encoding="utf8") as stream:
        stream.write(requirement["text"] + "\n")
    source["sha256"] = file_sha256(source["path"])
    source["locator"] = "paragraph:2; quote_sha256=" + sha256(requirement["text"].encode()).hexdigest()
    section = next(row for row in data["sections"] if row["section_id"] == "S2")
    common = {"section_id": "S2", "source_refs": ["S-TENDER"], "requirement_refs": ["R-002"]}
    guide = {
        "table_id": "GUIDE", "title": "对象检查要点", "columns": ["巡检对象", "检查方法", "记录字段", "异常处置"],
        "rows": [[{"text": text} for text in row] for row in [
            ["气压探头", "核对仪表状态，按作业手册记录读数", "位号、实测值及单位、复核人", "在原表登记并报设备管理员"],
            ["液位探头", "观察安装状态，记录可辨读数", "位号、实测值、安装状态", "条件不满足时交负责人复核"],
        ]],
        "proposal_note": "按适用手册确认检查条件。",
    }
    stages = {
        "table_id": "FLOW", "title": "记录交接步骤", "columns": ["阶段", "输出记录"],
        "rows": [[{"text": text} for text in row] for row in [
            ["检查准备", "点位清单"], ["现场检查", "装置校验记录表"], ["记录移交", "复核后归档记录"],
        ]],
        "proposal_note": "依各环节记录交接。",
    }
    if variant == "different_branch":
        section["blocks"].append({"kind": "heading", "text": "其他工作", "level": 2, "requirement_refs": ["R-002"]})
    if variant == "unknown_method":
        guide["rows"][0][1]["text"] = "采用【待确认】方法。"
    if variant == "row_conflict":
        guide["rows"][1][0]["text"] = guide["rows"][0][0]["text"]
    if variant == "unrelated_flow":
        section["blocks"].append({"kind": "table", "table": {**common, **guide}})
        section["blocks"].append({"kind": "heading", "text": "下一项工作", "level": 2})
    section["blocks"].extend({"kind": "table", "table": {**common, **spec}}
                             for spec in ([stages] if variant == "unrelated_flow" else [guide, stages]))
    if variant == "duplicate":
        section["blocks"].append({"kind": "table", "table": {**common, **guide, "table_id": "GUIDE2"}})
    return DocumentPackage.model_validate(data)


def object_tables(document):
    return [table for table in document.tables if any(
        "本节拟用分对象记录" in desc.get(qn("w:val"))
        for desc in table._tbl.xpath("./w:tblPr/w:tblDescription"))]


def test_object_record_and_flow_use_only_scoped_proposal_fields(tmp_path):
    package = inspection_package(tmp_path)
    original = package.model_dump()
    result = render_package(package, tmp_path / "out", review_document_mode="layered")
    doc = Document(result["bid_docx"]["path"])
    first, second = object_tables(doc)
    proofs = result["review_document_index"]["object_inspection_records"]
    assert [item["fields"] for item in proofs] == [
        ["位号", "实测值", "单位", "复核人"], ["位号", "实测值", "安装状态"],
    ]
    assert all(item["source_refs"] == ["S-TENDER"] and item["flow_table_id"] == "FLOW" for item in proofs)
    assert [item["proposal_row"] for item in proofs] == [1, 2]
    assert first.cell(0, 0).text == "拟用检查要点"
    assert "气压探头检查记录（拟用）" in [p.text for p in doc.paragraphs]
    assert first.cell(0, 1).text == "核对仪表状态，按作业手册记录读数"
    assert first.cell(3, 1).text == "在原表登记并报设备管理员"
    assert second.cell(0, 1).text == "观察安装状态，记录可辨读数"
    assert second.cell(3, 1).text == "条件不满足时交负责人复核"
    assert all(not row.cells[i].text for table in (first, second) for row in list(table.rows)[1:-1] for i in (1, 3))
    assert second.cell(2, 1)._tc is second.cell(2, 3)._tc
    flow, = [table for table in doc.tables if table.cell(0, 0).text == "检查准备"]
    assert [cell.text for cell in flow.rows[0].cells] == ["检查准备", "→", "现场检查", "→", "记录移交"]
    assert [cell.text for cell in flow.rows[1].cells] == ["点位清单", "", "装置校验记录表", "", "复核后归档记录"]
    first.cell(1, 1).text = "现场填报"
    edited = tmp_path / "edited.docx"
    doc.save(edited)
    assert object_tables(Document(edited))[0].cell(1, 1).text == "现场填报"
    assert package.model_dump() == original


@pytest.mark.parametrize("variant", [
    "unlisted", "negative", "different_branch", "unknown_method", "row_conflict", "fixed_form", "duplicate",
])
def test_ambiguous_or_unbound_matrix_does_not_publish_device_records(tmp_path, variant):
    result = render_package(inspection_package(tmp_path, variant=variant), tmp_path / "out", review_document_mode="layered")
    assert "object_inspection_records" not in result["review_document_index"]
    assert not object_tables(Document(result["bid_docx"]["path"]))


def test_nonadjacent_flow_cannot_supply_object_record_stages(tmp_path):
    result = render_package(inspection_package(tmp_path, variant="unrelated_flow"), tmp_path / "out",
                            review_document_mode="layered")
    doc = Document(result["bid_docx"]["path"])
    assert len(object_tables(doc)) == 2
    assert not any(p.text == "现场记录流向" for p in doc.paragraphs)
