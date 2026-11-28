from copy import deepcopy

import pytest

from company_bid.models import PreparedBid
from company_bid.planning import plan_bid
from company_bid.writing_plan import _clean_writing_title
from test_planning import Context, add_unit, cite, extract, fixture, no_call, requirement, response


@pytest.mark.parametrize(("source", "expected"), [
    ("2）对照《电子资料归档规则》所列2018\n至2021年的记录逐批验证", "2）技术响应"),
    ("（三）按照《冷链监测规程》内\n容，逐一检查探头并形成记录。", "（三）技术响应"),
    ("4）对本批样品进行复检，重点\n确认：运输封识及交接记录。", "4）对本批样品进行复检"),
    ("（五）按现场规程安排作业，开展废水在线\n监测仪比对测试，填写监测台账。", "（五）开展废水在线监测仪比对测试"),
    ("6）按照档案室消防管理制度内\n容，检查防火门闭锁状态，形成记录。", "6）检查防火门闭锁状态"),
    ("7）如遇停电，按照备用电源启用\n流程，检查应急照明并填写记录。", "7）技术响应"),
    ("8）依据科室设备保养规程的内\n容，检查仪器标签，复核设备运行日志。", "8）技术响应"),
    ("9）经甲方书面批准\n后，开展雨水口水质检测。", "9）技术响应"),
    ("10）依据样品流转要求，开展胶片\n静态曝光测试，未获授权时只核对封签。", "10）技术响应"),
    ("11）可根据库存情况，依据物料储\n存条件，检查温度记录。", "11）技术响应"),
    ("12）按照工单要求进行处理，开展本\n地数据恢复测试，或可由用户选择云端演练。", "12）技术响应"),
    ("13）对上期抽取的作业记录进行复核，重点\n检查：范围是否齐全。复核结果纳入全年考核。", "13）对上期抽取的作业记录进行复核"),
    ("1.2. 每台终端必须保持\n在线，异常时切换备用链路。", "1.2.技术响应"),
    ("12）历史泄漏记录覆盖2016\n—2022年", "12）技术响应"),
    ("设备运行与\n异常处理方案", "设备运行与异常处理方案"),
    ("现场仪表\n检定安排：每月复核记录。", "现场仪表检定安排"),
    ("按照项目数据分类\n制定的安全管理方案", "按照项目数据分类制定的安全管理方案"),
    ("阶段验收\n本表用于登记全部测试结果。", "阶段验收"),
    ("培训安排\n说明：汇总各班次人员。", "培训安排"),
    ("服务接口\n1. 核对角色权限。", "服务接口"),
    ("《设备规范：接\n口篇》核查表\t核对字段", "《设备规范：接口篇》核查表"),
    ("可用性测试：按清单验证\n各项告警设置", "可用性测试"),
    ("机构设置\t人员、职责\n逐项核对", "机构设置"),
    ("设备台账", "设备台账"),
])
def test_writing_title_distinguishes_layout_wrap_from_a_label(source, expected):
    assert _clean_writing_title(source, "技术响应") == expected


def test_ambiguous_writing_title_uses_a_complete_trusted_fallback():
    raw = "9）按照受控维护记录对\n备件库存及故障频次进行交叉检查。"
    assert _clean_writing_title(raw, "维护响应") == "9）维护响应"
    assert _clean_writing_title(raw, "替代说明" * 12) == "9）技术响应"


def test_planning_preserves_fixed_title_and_complete_writing_source(tmp_path):
    manifest, parsed = fixture(tmp_path)
    heading = add_unit(parsed, "FORM", "一、技术服务方案")
    fixed = add_unit(parsed, "FIXED", "应保留此次试验的记录。")
    permission = add_unit(parsed, "OPEN", "（响应人自行编制）")
    clause = add_unit(parsed, "CLAUSE", "2）按照化验人员交接记录及作业指导书\n内容核对留样期限并报告异常。")

    def candidate(payload):
        return response(payload, [requirement(clause, format_status="prescribed", format_title=heading["text"])],
                        [{"title": heading["text"], "level": 1, "citation": cite(heading),
                          "content_block_ids": [fixed["block_id"], permission["block_id"]],
                          "requirement_indices": [0]}])

    ctx = Context()
    extracted = extract(ctx, parsed, manifest, candidate)
    frozen = deepcopy(extracted)
    prepared = PreparedBid.model_validate(plan_bid(ctx, extracted, parsed, manifest, no_call, {}))
    assert extracted == frozen
    section, = prepared.sections
    task, = section.writing_tasks
    requirement_ref, = task.requirement_refs
    planned_source = next(item for item in prepared.requirements if item.requirement_id == requirement_ref)
    assert section.title == heading["text"]
    assert section.fixed_content[0].text == fixed["text"]
    assert all(block.text != permission["text"] for block in section.fixed_content)
    assert task.title == "2）技术响应"
    assert task.must_cover == [planned_source.text] == [clause["text"]]
    assert planned_source.source_refs
