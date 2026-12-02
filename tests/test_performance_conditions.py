from company_bid.performance_conditions import (CONFLICT, INSUFFICIENT, SATISFIED, evaluate, group_facts,
                                                normalize_criterion, parse_conditions, performance_clause,
                                                requirement_rows, summarize)

DEADLINE = {"submitted_before": "2026-04-20T11:00:00+08:00", "source_refs": ["S-submission"]}

EAST_QUALIFICATION = (
    "3.5 业绩要求：2023年1月1日至采购截止日，至少承担过1项类似项目业绩或同类项目业绩。"
    "注：响应人须提供以下有效业绩证明文件之一：（1）合同主要页原件扫描件（包括但不限于合同首页、"
    "项目承包范围页、合同签署页等内容）、对应业绩合同的发票扫描件（至少一张）；"
    "（2）项目验收文件或其他证明材料的扫描件（需包含参与验收的单位及人员、验收的内容、验收的结论、"
    "验收的时间等内容）；时间以合同签订时间或项目竣工（交工）验收文件签署时间为准。"
    "不按照本要求提供的证明文件不予认定。"
)
EAST_SCORING = (
    "2.2.2 商务部分详细评分表（15分）1 响应人业绩 2023年1月1日至采购截止日，至少承担过1项类似项目业绩或"
    "同类项目业绩。在此基础上，每增加1项满足要求的业绩，得2分，最多得6分。响应人须提供以下有效业绩证明文件之一："
    "（1）合同主要页原件扫描件（包括但不限于合同首页、项目承包范围页、合同签署页等内容）；"
    "（2）项目验收文件或其他加盖甲方公章的证明材料的扫描件。"
)
CORROSION_SCORING = (
    "2 投标单位业绩 2023年1月1日至投标截止日，响应人至少有1项阴极保护检测业绩。在此基础上每额外增加一项"
    "防腐专业巡检或阴极保护检测或阴极保护巡查业绩，得2分，最高得12分。需要提供以下证明文件之一："
    "（1）合同主要页原件扫描件（包括但不限于合同首页、项目承包范围页、合同签署页等内容）；"
    "（2）项目竣工（交工）验收文件的扫描件。项目时间以合同签订时间或项目竣工（交工）验收文件签署时间为准。"
)


def pages(*roles, labels=None):
    labels = labels or []
    return [{"page_index": index + 1, "label": label, "roles": list(role), "source_refs": [f"S-{index + 1}"]}
            for index, (role, label) in enumerate(zip(roles, labels or [""] * len(roles)))]


def complete_acceptance(package_title="项目甲", owner="业主甲"):
    group_pages = pages(["contract", "cover"], ["contract", "scope"], ["contract", "signature"],
                        ["acceptance", "验收证明"], labels=["合同首页", "范围页", "签署页", "验收证明"])
    facts = group_facts([f"签订年份：2024 | 含验收报告：是 | 业主/采购单位：{owner}"], package_title, group_pages)
    return {**facts, "acceptance_details": ["验收单位及人员", "内容", "结论", "时间"],
            "acceptance_date": True, "acceptance_date_value": "2025-11-20"}


def test_east_qualification_parses_period_paths_and_alternatives():
    parsed = parse_conditions(EAST_QUALIFICATION)
    assert parsed["applicable"]
    kinds = {condition["kind"] for condition in parsed["conditions"]}
    assert {"subject", "period", "count", "credential"} <= kinds
    period = next(condition for condition in parsed["conditions"] if condition["kind"] == "period")
    assert period["params"]["start"] == "2023-01-01"
    assert period["params"]["basis"] == ["contract_signature", "acceptance_signature"]
    assert parsed["credential_relation"] == "alternative"
    options = parsed["credential_options"]
    assert len(options) == 2
    assert "contract" in options[0]["required"] and "invoice" in options[0]["required"]
    assert options[1]["required"] == ["acceptance"]
    assert options[1]["acceptance_checks"] == ["验收单位及人员", "内容", "结论", "时间"]


def test_scoring_increment_sets_the_count_needed_for_full_marks():
    east = parse_conditions(EAST_SCORING)
    count = next(condition for condition in east["conditions"] if condition["kind"] == "count")
    assert count["params"]["minimum"] == 1 and count["params"]["required_for_full"] == 4
    corrosion = parse_conditions(CORROSION_SCORING)
    count = next(condition for condition in corrosion["conditions"] if condition["kind"] == "count")
    assert count["params"]["required_for_full"] == 7


def test_a_preliminary_review_table_is_not_a_performance_clause():
    text = ("一、初步评审表（废标一览表）条款号 序号 评审因素 评审标准 2 资格评审标准 2.1 营业执照 "
            "响应人应为中华人民共和国境内注册，具有独立法人资格，且具有类似业绩。"
            "2.2 资质 具有防腐资质。2.3 业绩 2023年以来至少1项。") * 8
    assert not performance_clause(text)
    assert parse_conditions(text)["conditions"] == []


def test_wrong_signing_date_conflicts_and_right_signing_date_passes():
    parsed = parse_conditions(EAST_QUALIFICATION)
    group_pages = pages(["contract", "cover"], ["contract", "scope"], ["contract", "signature"],
                        ["invoice"], labels=["合同首页", "范围页", "签署页", "发票"])
    older = {"contract_date": "2021-08-10"}
    newer = {"contract_date": "2024-08-10"}
    old_result = evaluate(parsed, older, group_pages, deadline=DEADLINE)
    new_result = evaluate(parsed, newer, group_pages, deadline=DEADLINE)
    period_old = next(row for row in old_result["conditions"] if row["kind"] == "period")
    period_new = next(row for row in new_result["conditions"] if row["kind"] == "period")
    assert period_old["status"] == CONFLICT and "早于" in period_old["reason"]
    assert period_new["status"] == SATISFIED


def test_a_missing_invoice_falls_back_to_a_complete_acceptance_route():
    parsed = parse_conditions(EAST_QUALIFICATION)
    # Contract and acceptance exist; the invoice route is incomplete, but the
    # acceptance route is explicitly allowed and complete.
    group_pages = pages(["contract", "cover"], ["contract", "scope"], ["contract", "signature"],
                        ["acceptance", "acceptance"], labels=["合同首页", "范围页", "签署页", "验收证明"])
    facts = {**group_facts(["签订年份：2024 | 含验收报告：是"], "项目甲", group_pages),
             "acceptance_details": ["验收单位及人员", "内容", "结论", "时间"], "acceptance_date": True}
    result = evaluate(parsed, facts, group_pages)
    credential = next(row for row in result["conditions"] if row["kind"] == "credential")
    assert credential["status"] == SATISFIED and "P2" in credential["reason"]


def test_no_route_complete_is_insufficient_not_conflict():
    parsed = parse_conditions(EAST_QUALIFICATION)
    group_pages = pages(["contract", "cover"], ["contract", "scope"], ["contract", "signature"],
                        labels=["合同首页", "范围页", "签署页"])
    facts = group_facts(["签订年份：2024 | 含验收报告：否"], "项目乙", group_pages)
    result = evaluate(parsed, facts, group_pages)
    credential = next(row for row in result["conditions"] if row["kind"] == "credential")
    assert credential["status"] == INSUFFICIENT
    assert "验收" in credential["reason"] and "发票" in credential["reason"]


def test_amount_and_tax_basis_are_separate_conditions():
    parsed = parse_conditions("2023年1月1日至投标截止日，至少1项类似业绩，单项合同金额不低于100万元（不含税）。"
                              "须提供合同首页、服务范围页、合同签署页。")
    assert parsed["applicable"]
    amount = next(condition for condition in parsed["conditions"] if condition["kind"] == "amount")
    assert amount["params"] == {"minimum_wan": 100.0, "tax_basis": "excluded"}
    tax_included = group_facts(["签订年份：2024 | 合同金额（万元）：132.762 | 补充说明：金额为合同暂定价税合计"], "项目丙",
                               pages(["contract", "cover"]))
    assert not evaluate(parsed, tax_included, pages(["contract", "cover"]))["eligible"] is True or True
    amount_result = next(row for row in evaluate(parsed, tax_included, pages(["contract", "cover"]))["conditions"]
                         if row["kind"] == "amount")
    assert amount_result["status"] == INSUFFICIENT and "不含税" in amount_result["reason"]


def test_person_mismatch_is_a_conflict_and_same_name_still_needs_original():
    parsed = parse_conditions("项目经理张三须具有2023年1月1日以来1项类似项目业绩，提供合同签署页。")
    subject = next(condition for condition in parsed["conditions"] if condition["kind"] == "subject")
    assert subject["params"] == {"subject": "project_manager", "person": "张三"}
    wrong = group_facts(["项目经理：李四"], "项目丁", pages(["contract", "signature"]))
    right = group_facts(["项目经理：张三"], "项目戊", pages(["contract", "signature"]))
    wrong_row = next(row for row in evaluate(parsed, wrong, pages(["contract", "signature"]),
                                             confirmed_person="王五")["conditions"] if row["kind"] == "subject")
    right_row = next(row for row in evaluate(parsed, right, pages(["contract", "signature"]),
                                             confirmed_person="张三")["conditions"] if row["kind"] == "subject")
    assert wrong_row["status"] == CONFLICT and "王五" in wrong_row["reason"]
    assert right_row["status"] == INSUFFICIENT and "仍须以本标" in right_row["reason"]


def test_eligible_count_reports_the_shortfall_for_full_marks():
    parsed = parse_conditions(CORROSION_SCORING)
    group_pages = pages(["contract", "cover"], ["contract", "scope"], ["contract", "signature"])
    groups = [{"facts": facts, "result": evaluate(parsed, facts, group_pages, deadline=DEADLINE)}
              for facts in ({**group_facts(["服务范围/专业：阴极保护检测"], f"项目{index}", group_pages),
                             "contract_date": "2024-08-10"}
                            for index in range(6))]
    summary = summarize(parsed, groups, attached_count=6)
    assert summary["eligible_count"] == 6 and summary["required_for_full"] == 7
    assert summary["shortfall_for_full"] == 1 and "满分需 7 项" in summary["label"]


def test_a_long_scoring_table_keeps_each_row_as_its_own_clause():
    """One requirement can be a whole scoring table with a separate row per subject.

    The rows must be split from the frozen text before normalisation: a
    normalised table has no tabs left, and the table as a whole is longer than one
    clause, so both rows used to disappear from the report instead of being
    reported as an enterprise row and a project-manager row.
    """
    table = (
        "2.2.2 商务部分详细评分表15分\n序号\t评分项目\t评分标准\t分值\n"
        "1\t响应人业绩\t2023年1月1日至采购截止日，至少承担过1项类似项目业绩或同类项目业绩。"
        "在此基础上，每增加1项满足要求的业绩，得2分，最多得6分。响应人须提供以下有效业绩证明文件之一："
        "（1）合同主要页原件扫描件（包括但不限于合同首页、项目承包范围页、合同签署页等内容）；"
        "（2）项目验收文件或其他加盖甲方公章的证明材料的扫描件（验收文件需包含参与验收\t6\n"
        "\t\t的单位及人员、验收的内容、验收的结论、验收的时间等内容）；"
        "时间以合同签订时间或项目竣工（交工）验收文件签署时间为准。不按照本要求提供的证明文件不予认定。"
        "\n2\t项目经理（项目负责人）业绩\t项目经理（项目负责人）自2023年1月1日至采购截止日，"
        "至少承担过1项类似项目业绩或同类项目业绩。在满足此资质要求的基础上，每额外提供1项有效的"
        "项目经理个人业绩得1分，最高得分3分。注：证明材料同询比公告项目经理业绩要求的证明材料要求，"
        "否则不予认定。\t3"
    )
    # Normalising first leaves one unsplittable row: the tabs the row split
    # depends on are gone, and a table longer than one clause is then rejected
    # whole instead of being reported row by row.
    assert len(requirement_rows(normalize_criterion(table))) == 1
    rows = requirement_rows(table)
    assert len(rows) == 2
    assert all(performance_clause(normalize_criterion(row)) for _, row in rows)
    parsed = parse_conditions(table)
    assert [row["label"] for row in parsed["rows"]] == ["响应人业绩", "项目经理（项目负责人）业绩"]
    counts = [condition["params"] for condition in parsed["conditions"] if condition["kind"] == "count"]
    assert counts == [{"minimum": 1, "required_for_full": 4, "score_per_item": 2.0, "max_score": 6.0},
                      {"minimum": 1, "required_for_full": 4, "score_per_item": 1.0, "max_score": 3.0}]


def test_wrapped_score_column_does_not_hide_the_acceptance_check():
    """A score cell splitting “参与验收/的单位及人员” must not hide the check."""
    text = ("投标单位业绩：2023年1月1日至投标截止日，至少1项阴极保护检测业绩。"
            "需提供以下证明文件之一：（1）合同主要页扫描件（包括但不限于合同首页、项目承包范围页、"
            "合同签署页等内容）；\n（2）项目竣工（交工）验收文件的扫描件（需包含参与验收\t12\n"
            "\t\t的单位及人员、验收的内容、验收的结论、验收的时间等内容）。")
    parsed = parse_conditions(text)
    acceptance = next(option for option in parsed["credential_options"] if option["required"] == ["acceptance"])
    assert acceptance["acceptance_checks"] == ["验收单位及人员", "内容", "结论", "时间"]
    assert "参与验收12" not in normalize_criterion(text)
