from pathlib import Path
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments.deepseek_harness import guardrail


def _run(bid_blocks, issue_blocks):
    docs = {
        "bid": [("main", bid_blocks)],
        "issues": [("todo", issue_blocks)],
    }
    loaded = SimpleNamespace(
        package_index=SimpleNamespace(cards={}),
        groups={},
        evidence={},
        docx_rows={},
    )
    findings = []
    guardrail._check_evidence_and_gaps(docs, loaded, findings)
    return [f for f in findings if f.get("rule") == "missing_p0_in_checklist"]


def _full_p0_bid():
    return [{"type": "p", "text": "报价文件须附保证金凭证【待办-P0：保证金需办理】。"}]


def test_full_p0_marker_with_only_clearance_notice_flags():
    findings = _run(_full_p0_bid(), [{"type": "p", "text": guardrail.TODO_CLEAR_NOTICE}])
    assert len(findings) == 1
    finding = findings[0]
    assert finding["doc"] == "issues"
    assert finding["key"] == "todo"
    assert finding["issue"] and finding["action"]
    assert guardrail.rule_tier("missing_p0_in_checklist") == "soft_high_risk"


def test_empty_p0_heading_and_clearance_notice_still_flags():
    issues = [
        {"type": "heading", "level": 2, "text": "P0 必须完成事项"},
        {"type": "p", "text": guardrail.TODO_CLEAR_NOTICE},
    ]
    assert len(_run(_full_p0_bid(), issues)) == 1


def test_p0_marker_with_only_p1_or_p2_items_flags():
    for heading, item in (("P1 应补正事项", "补充联系人电话。"), ("P2 一般完善事项", "统一页码格式。")):
        issues = [
            {"type": "heading", "level": 2, "text": heading},
            {"type": "p", "text": item},
        ]
        assert len(_run(_full_p0_bid(), issues)) == 1


def test_no_p0_obligation_or_short_anchor_not_flagged():
    p1_marker = [{"type": "p", "text": "补充业绩证明【待办-P1：补扫合同签章页】。"}]
    short_anchor = [{"type": "p", "text": "表格窄格标记【待办-P0-#1】。"}]
    p1_issues = [
        {"type": "heading", "level": 2, "text": "P1 应补正事项"},
        {"type": "p", "text": "补扫合同签章页。"},
    ]
    ordinary = [{"type": "p", "text": "我公司按招标文件要求编制投标文件。"}]
    assert _run(ordinary, p1_issues) == []
    assert _run(p1_marker, p1_issues) == []
    assert _run(short_anchor, p1_issues) == []


def test_p0_heading_with_substantive_item_passes():
    issues = [
        {"type": "heading", "level": 2, "text": "P0 废标风险事项"},
        {"type": "p", "text": "1. 保证金：在投标截止前办理并附缴纳凭证。"},
    ]
    assert _run(_full_p0_bid(), issues) == []


def test_p0_description_with_content_passes():
    issues = [{"type": "p", "text": "P0：保证金须在投标截止前缴纳并附凭证。"}]
    assert _run(_full_p0_bid(), issues) == []


def test_p0_heading_table_data_row_passes_but_header_only_flags():
    heading = {"type": "heading", "level": 2, "text": "P0 必须完成事项"}
    data_table = {"type": "table", "rows": [
        ["序号", "事项", "办理要求"],
        ["1", "投标保证金", "办理并附缴纳凭证"],
    ]}
    header_only = {"type": "table", "rows": [["序号", "事项", "办理要求"]]}
    assert _run(_full_p0_bid(), [heading, data_table]) == []
    assert len(_run(_full_p0_bid(), [heading, header_only])) == 1


def test_table_with_p0_column_or_valid_p0_row_passes():
    priority_column = {"type": "table", "rows": [
        ["序号", "优先级", "待办事项"],
        ["1", "P0", "办理投标保证金"],
        ["2", "P2", "统一页码格式"],
    ]}
    p0_header_column = {"type": "table", "rows": [
        ["序号", "P0", "P1"],
        ["1", "办理投标保证金", "补充联系人电话"],
    ]}
    assert _run(_full_p0_bid(), [priority_column]) == []
    assert _run(_full_p0_bid(), [p0_header_column]) == []


def test_table_with_only_p1_row_does_not_satisfy_p0():
    p1_table = {"type": "table", "rows": [
        ["序号", "优先级", "待办事项"],
        ["1", "P1", "补充联系人电话"],
    ]}
    assert len(_run(_full_p0_bid(), [p1_table])) == 1
