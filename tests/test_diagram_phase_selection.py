from types import SimpleNamespace

from docx import Document
import pytest

from company_bid.models import DocumentStyle, HeadingBlock, ListBlock, ParagraphBlock, Section, TableBlock, TableCell, TableSpec
from company_bid.proposal_diagrams import section_diagram_specs, select_bid_diagrams, use_editable_progress_table
from company_bid.rendering import _render_proposal_diagrams


def _table(table_id, title, columns, rows, *, proposal_note="拟定"):
    return TableBlock(table=TableSpec(table_id=table_id, section_id="S", title=title,
                                     columns=columns, rows=[[TableCell(text=value) for value in row] for row in rows],
                                     requirement_refs=["R"], source_refs=["source"], proposal_note=proposal_note))


def test_schedule_prefers_explicit_phase_column_and_anchors_to_source_table():
    section = Section(section_id="S", title="施工组织设计", requirement_refs=["R"], blocks=[
        HeadingBlock(text="进度计划", level=3),
        HeadingBlock(text="质量检查与纠偏", level=3),
        _table("Q", "例行检查记录", ["阶段"], [
            ("施工前检查",), ("施工中检查",), ("施工后检查",), ("检查记录复核",),
        ]),
        HeadingBlock(text="实施阶段安排", level=3),
        _table("P", "实施阶段", ["工作内容", "阶段/里程碑"], [
            ("设备检查", "进场准备"), ("施工复核", "基础施工"), ("现场复核", "设备质量检查"),
            ("检查记录", "竣工移交"), ("设备复核", "阶段性质量检查"),
            ("施工安排", "进度检查与纠偏"),
        ]),
        ListBlock(items=["踏勘", "施工交底", "现场检测", "整改复核", "设备安装", "联合验收"]),
    ])

    kind, _, _, _, labels, options = next(section_diagram_specs(section))
    assert kind == "schedule_gantt"
    assert labels == ["进场准备", "基础施工", "设备质量检查", "竣工移交"]
    assert options == {"_after_block": 4}


def test_workflow_uses_one_complete_sequence_and_ignores_control_text():
    section = Section(section_id="S", title="技术实施方案", requirement_refs=["R"], blocks=[
        _table("short", "施工步骤", ["施工步骤"], [("室内试验",), ("现场巡检",), ("交工检验",)]),
        HeadingBlock(text="施工工序", level=3),
        ParagraphBlock(content_role="proposal", text=(
            "（一）现场踏勘：明确现场接口。\n"
            "（二）安装调试：按拟定工序逐项执行。\n"
            "（三）设备检验：复核记录。\n"
            "（四）联合验收：整理验收资料。")),
        ListBlock(items=["拆除检查", "进场巡检"], ordered=False),
        HeadingBlock(text="过程质量控制", level=3),
        ListBlock(items=["进度检查", "偏差整改", "资料复核", "停工整改", "完工复核"]),
    ])

    kind, _, _, _, labels, options = next(section_diagram_specs(section))
    assert kind == "workflow_diagram"
    assert labels == ["现场踏勘", "安装调试", "设备检验", "联合验收"]
    assert options == {"_after_block": 2}


def test_schedule_does_not_promote_company_table_or_proposed_dates_to_source_facts():
    table = _table("P", "进度计划", ["阶段"], [("进场准备",), ("交付验收",)], proposal_note=None)
    section = Section(section_id="S", title="进度计划", requirement_refs=["R"], blocks=[
        table,
        ParagraphBlock(content_role="proposal", text="服务期限自合同签订日起至2099年3月4日。"),
    ])
    assert list(section_diagram_specs(section, {"source": SimpleNamespace(kind="company_material")})) == []

    requirements = [
        SimpleNamespace(text="服务期限自合同签订日起至2099年4月5日。", source_refs=["company"]),
        SimpleNamespace(text="服务期限自合同签订日起至2099年5月6日。", source_refs=["source"]),
    ]
    selected = select_bid_diagrams([section], {"source": SimpleNamespace(kind="tender"),
                                               "company": SimpleNamespace(kind="company_material")}, requirements)
    _, _, labels, options = selected["S"][0]
    assert labels == ["进场准备", "交付验收"]
    assert options == {"_after_block": 0, "start_anchor": "T0（合同签订日）", "deadline": "2099年5月6日"}


def test_schedule_preserves_type_of_written_start_instruction():
    section = Section(section_id="S", title="进度计划", requirement_refs=["R"], blocks=[
        _table("P", "进度计划", ["阶段"], [("进场准备",), ("交付验收",)]),
    ])
    spec, = section_diagram_specs(section, schedule_sources=["工期自书面开工通知之日起计算。"])
    assert spec[-1] == {"_after_block": 0, "start_anchor": "D0（书面开工通知）"}


@pytest.mark.parametrize("condition", ["confirmed", "no_finding", "different_tender", "another_duration",
                                       "alternative_in_row", "existing_timing_table"])
def test_use_relative_schedule_only_with_one_tender_deadline_and_draft_phases(condition):
    scope = {"source_id": "original", "source_sha256": "sha", "locator": "pdf/page[5]/table[0]",
             "block_id": "TERM", "page": 5, "row": 2}
    source = SimpleNamespace(kind="tender", provenance="original", synthetic=False, sha256="sha", path="tender.pdf")
    sources = {"original": source, "source": SimpleNamespace(**source.__dict__, source_id="source",
               locator=scope["locator"] + "; basis=table_rows_tsv_v1")}
    values = ["完工期", "合同签订生效后", "45", "日历天", "内完成", "竣工验收"]
    req = SimpleNamespace(requirement_id="R", text="2\t" + "\t".join(values), source_refs=["source"])
    finding = {"risk_type": "business_completion_deadline", "requirement_refs": ["R"],
               "structured_source": {"basis": "hard_business", "row_anchor": {"block_id": "TERM", "row": 2},
                   "completion_deadline": {"trigger": "合同签订生效后", "duration": "45日历天", "finish": "完成竣工验收"}},
               "locations": [{**scope, "column": column, "quote": value} for column, value in enumerate(values)]}
    block = _table("P", "施工进度安排", ["阶段", "控制点"], [
        ("施工准备", "范围和作业许可"), ("竣工预验收", "完成整改并备齐验收资料")])
    section = Section(section_id="S", title="施工进度计划", requirement_refs=["R"], blocks=[block])
    package = SimpleNamespace(project=SimpleNamespace(source_refs=["source"]), requirements=[req], sections=[section])
    findings = [finding]
    if condition == "no_finding":
        findings = []
    elif condition == "different_tender":
        sources["source"].path = "another-tender.pdf"
    elif condition == "another_duration":
        package.requirements.append(SimpleNamespace(requirement_id="R2", text="计划工期：60日历天", source_refs=["source"]))
    elif condition == "alternative_in_row":
        req.text += "；另一个标段的工期为60日历天"
    elif condition == "existing_timing_table":
        section.blocks.append(_table("T", "进度计划表", ["阶段", "开始日期", "完成日期"], [("施工准备", "", "")]))
    diagrams = select_bid_diagrams([section], sources, package.requirements)
    use_editable_progress_table(package, sources, diagrams, findings)
    _, _, _, options = diagrams["S"][0]
    if condition != "confirmed":
        assert "_editable_progress" not in options
        return
    document = Document()
    _render_proposal_diagrams(document, DocumentStyle(), diagrams["S"])
    assert len(document.tables) == 1 and len(document.inline_shapes) == 0
    assert document.paragraphs[0].text == "招标原件第5页完工期：合同签订生效后45日历天内完成竣工验收。"
    cells = document.tables[0]
    assert [cell.text for cell in cells.rows[1].cells] == ["施工准备", "范围和作业许可", "待填", "待填", "待填", "待确认"]
    assert [cell.text for cell in cells.rows[-1].cells] == ["招标要求终点", "完成竣工验收", "待填", "待填", "待填", "待确认"]
