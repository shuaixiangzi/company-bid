"""Rework cases from the second-round review: subject, counting, scope and paths."""

from company_bid.performance_conditions import (CONFLICT, INSUFFICIENT, SATISFIED, evaluate, group_facts,
                                                parse_conditions, summarize)
from test_performance_conditions import CORROSION_SCORING, DEADLINE, EAST_QUALIFICATION, complete_acceptance, pages


def test_subject_hint_makes_a_numbered_clause_a_project_manager_requirement():
    text = ("（3）2023年1月1日至投标截止日，至少具有1项类似项目业绩或同类项目业绩。"
            "注：证明材料应提供合同；如姓名在合同中不能体现，须提供业主出具的其在项目中担任项目经理或副经理的盖章证明文件。")
    parsed = parse_conditions(text, subject_hint="project_manager")
    subject = next(condition for condition in parsed["conditions"] if condition["kind"] == "subject")
    assert subject["params"]["subject"] == "project_manager"
    result = evaluate(parsed, complete_acceptance(), pages(["contract", "cover"]))
    subject_row = next(row for row in result["conditions"] if row["kind"] == "subject")
    assert subject_row["status"] == INSUFFICIENT and "尚未确认拟派人" in subject_row["reason"]


def test_a_company_clause_under_a_qualification_heading_stays_company_scoped():
    parsed = parse_conditions(EAST_QUALIFICATION, subject_hint="company")
    subject = next(condition for condition in parsed["conditions"] if condition["kind"] == "subject")
    assert subject["params"]["subject"] == "company"


def test_the_same_project_split_into_two_packages_counts_once():
    parsed = parse_conditions(EAST_QUALIFICATION)
    facts = complete_acceptance()
    result = evaluate(parsed, facts, pages(["contract", "cover"], ["contract", "signature"], ["acceptance"]),
                      deadline=DEADLINE)
    groups = [{"facts": facts, "result": result},
              {"facts": {**facts, "title": facts["title"] + "（副本）"}, "result": result}]
    summary = summarize(parsed, groups, attached_count=2)
    assert summary["attached_count"] == 2 and summary["eligible_count"] == 1
    assert summary["duplicates_removed"] == 1 and summary["pending_count"] == 0


def test_a_cleaning_project_cannot_satisfy_cathodic_protection_scope():
    parsed = parse_conditions("2023年1月1日至投标截止日，至少1项阴极保护检测业绩，提供合同签署页。")
    group_pages = pages(["contract", "cover"], ["contract", "signature"])
    facts = group_facts(["签订年份：2024 | 服务范围/专业：办公区保洁"], "保洁项目", group_pages)
    result = evaluate(parsed, facts, group_pages)
    scope = next(row for row in result["conditions"] if row["kind"] == "scope")
    assert scope["status"] == CONFLICT and "保洁" in scope["reason"]
    assert not result["eligible"]


def test_a_historical_name_cannot_replace_the_confirmed_project_manager():
    parsed = parse_conditions("项目经理自2023年1月1日以来至少1项类似项目业绩，提供合同签署页。")
    group_pages = pages(["contract", "signature"])
    facts = group_facts(["签订年份：2024 | 项目经理：李四"], "历史项目", group_pages)
    result = evaluate(parsed, facts, group_pages, confirmed_person="张三")
    subject = next(row for row in result["conditions"] if row["kind"] == "subject")
    assert subject["status"] == CONFLICT and "李四" in subject["reason"] and "张三" in subject["reason"]


def test_missing_one_of_three_joint_numbered_credentials_is_insufficient():
    parsed = parse_conditions("业绩：2023年1月1日至投标截止日，须同时提交（1）合同签署页；（2）对应发票一张；（3）验收文件。")
    group_pages = pages(["contract", "signature"])
    facts = group_facts(["签订年份：2024 | 含验收报告：否"], "项目乙", group_pages)
    result = evaluate(parsed, facts, group_pages)
    credential = next(row for row in result["conditions"] if row["kind"] == "credential")
    assert credential["status"] == INSUFFICIENT
    assert "发票" in credential["reason"] and "验收文件" in credential["reason"]


def test_two_required_invoices_but_only_one_is_insufficient():
    parsed = parse_conditions("业绩：2023年1月1日至投标截止日，须提供合同首页、合同签署页及对应发票扫描件（至少两张）。")
    group_pages = pages(["contract", "cover"], ["contract", "signature"])
    facts = {**group_facts(["签订年份：2024 | 发票张数：1"], "项目丙", group_pages), "invoice": True,
             "invoice_count": 1}
    result = evaluate(parsed, facts, group_pages)
    credential = next(row for row in result["conditions"] if row["kind"] == "credential")
    assert credential["status"] == INSUFFICIENT and "发票2张" in credential["reason"]


def test_an_acceptance_label_without_contents_or_date_is_not_countable():
    parsed = parse_conditions(EAST_QUALIFICATION)
    group_pages = pages(["contract", "cover"], ["contract", "scope"], ["contract", "signature"],
                        ["acceptance", "项目验收证明"], labels=["合同首页", "范围页", "签署页", "项目验收证明"])
    facts = group_facts(["签订年份：2024 | 含验收报告：是"], "项目丁", group_pages)
    result = evaluate(parsed, facts, group_pages)
    credential = next(row for row in result["conditions"] if row["kind"] == "credential")
    assert credential["status"] == INSUFFICIENT
    assert "验收内容" in credential["reason"] and "验收日期" in credential["reason"]


def test_an_explicit_alternative_with_complete_evidence_still_passes():
    parsed = parse_conditions(EAST_QUALIFICATION)
    facts = complete_acceptance()
    result = evaluate(parsed, facts, pages(["contract", "cover"], ["contract", "signature"],
                                           ["acceptance", "验收证明"]), deadline=DEADLINE)
    assert result["eligible"]
    credential = next(row for row in result["conditions"] if row["kind"] == "credential")
    assert credential["status"] == SATISFIED and "P2" in credential["reason"]


def test_score_increment_of_two_items_needs_five_projects_for_full_marks():
    parsed = parse_conditions("自2023年1月1日起至少1项类似业绩。每增加2项得3分，最多6分。")
    count = next(condition for condition in parsed["conditions"] if condition["kind"] == "count")
    assert count["params"]["minimum"] == 1 and count["params"]["required_for_full"] == 5


def test_corrosion_style_contract_path_still_counts_with_scope_and_signature():
    parsed = parse_conditions(CORROSION_SCORING)
    group_pages = pages(["contract", "cover"], ["contract", "scope"], ["contract", "signature"])
    facts = {**group_facts(["服务范围/专业：阴极保护检测"], "项目戊", group_pages),
             "contract_date": "2024-05-14"}
    assert evaluate(parsed, facts, group_pages, deadline=DEADLINE)["eligible"]
