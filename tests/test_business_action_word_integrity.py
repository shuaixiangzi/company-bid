from types import SimpleNamespace

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
import pytest

from company_bid.rendering import RenderingError, _verify_business_action_rows


HEADERS = ("办理编号", "责任人与办理动作", "填写或递交位置", "招标依据与适用条件")


def task():
    return SimpleNamespace(action_id="B-001", contact="报价经办人", requirement_id="R-source",
                           source_refs=("SRC-file",), source_contexts=(),
                           instruction="一并提交两个版本。", fields=("开放格式", "签名版"),
                           destinations=("平台附件区",), source_requirement="应将开放格式、签名版一并作为附件提交。")


def write_checklist(path, rows, *, marked=True):
    doc = Document()
    doc.add_paragraph("招标原文与说明")
    doc.add_paragraph(task().source_requirement)
    table = doc.add_table(rows=0, cols=len(HEADERS))
    if marked:
        caption = OxmlElement("w:tblCaption")
        caption.set(qn("w:val"), "business_actions_v1")
        table._tbl.tblPr.append(caption)
    for values in [HEADERS, *rows]:
        for cell, value in zip(table.add_row().cells, values, strict=True):
            cell.text = value
    doc.save(path)


def test_checks_the_action_and_destination_in_the_serialized_checklist(tmp_path):
    expected = task()
    row = ["B-001", "报价经办人\n一并提交两个版本。\n开放格式、签名版", "平台附件区", expected.source_requirement]
    path = tmp_path / "清单.docx"
    write_checklist(path, [row])
    evidence, = _verify_business_action_rows(path, [expected])
    assert evidence["requirement_id"] == "R-source"
    assert evidence["ooxml_locator"] == "word/document.xml/body/block[2]/tr[1]"
    assert evidence["task_fields_present"] and evidence["destinations_present"]


@pytest.mark.parametrize("defect", ["lost_row", "duplicate_row", "truncated_action", "missing_target",
                                    "only_in_source", "missing_source", "missing_condition", "only_in_another_table"])
def test_refuses_to_publish_if_the_checklist_loses_the_action(tmp_path, defect):
    expected = task()
    row = ["B-001", "报价经办人\n一并提交两个版本。\n开放格式、签名版", "平台附件区", expected.source_requirement]
    rows = [row]
    if defect == "lost_row":
        rows.clear()
    elif defect == "duplicate_row":
        rows.append(row)
    elif defect == "truncated_action":
        row[1] = row[1].replace("、签名版", "")
    elif defect == "missing_target":
        row[2] = "按要求处理"
    elif defect == "only_in_source":
        row[1] = "参阅原文"
        row[3] += "\n报价经办人一并提交两个版本。开放格式、签名版"
    elif defect == "missing_source":
        row[3] = "见附录"
    elif defect == "missing_condition":
        expected.source_contexts = (("仅在允许线下投递时适用。", ("SRC-condition",)),)
    path = tmp_path / "清单.docx"
    write_checklist(path, rows, marked=defect != "only_in_another_table")
    with pytest.raises(RenderingError):
        _verify_business_action_rows(path, [expected])


def test_form_labels_and_explicit_cross_document_obligations_have_distinct_decisions(tmp_path):
    from company_bid import decision_trace
    from company_bid.operator_summary import project_business_actions
    from test_operator_summary import _package

    package = _package(tmp_path,
        ("总报价：（不包含增值税）\n总报价：（含增值税）", "fixed_table", "table", "报价表"),
        ("投标人须将接口说明与数据字典作为响应文件附件一并提交。", "technical", "attachment", "投标附件"))
    decisions = []
    token = decision_trace._active.set(decisions)
    try:
        actions = project_business_actions(package)
    finally:
        decision_trace._active.reset(token)
    assert [item.fields for item in actions] == [("接口说明", "数据字典")]
    assert [(item["subject"], item["outcome"]) for item in decisions
            if item["rule"] == "business_action_projection"] == [("R-1", "not_projected"), ("R-2", "projected")]


def test_quotation_handoff_names_issuer_form_and_related_bid_section(tmp_path):
    from company_bid.operator_summary import project_business_actions
    from test_operator_summary import _package

    package = _package(tmp_path,
        ("投标函的报价应列明含税价格和增值税税额。", "commercial", "table", "五、开标一览表"))
    action, = project_business_actions(package)
    assert any("投标函" in label for label in action.destinations)
    assert "本次主稿《五、开标一览表》" in action.destinations
