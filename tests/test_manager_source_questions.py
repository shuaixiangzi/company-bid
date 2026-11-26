from copy import deepcopy
from hashlib import sha256

import pytest

from company_bid.models import PreparedBid
from company_bid.project_answers import ProjectAnswerError, apply_project_answers, validate_project_answer_values
from company_bid.project_questions import PERSONNEL_ROLES, QUALIFICATION_PERSONNEL, build_project_questions
from company_bid.project_review import review_summary
from test_project_personnel_roles import MONTH_RULE, sample


_PARENT = "拟派项目经理（负责人）资格要求：1人，"
_EXPERIENCE = "作为项目经理（负责人）参与同类项目业绩，须提供证明材料：合同主要页；"
_LABOR = "提供本单位劳动合同；"
_PAYMENT = "需提供" + MONTH_RULE.replace("近 6 个月", "近 9 个月")
_RETIREMENT = "（如为退休返聘人员，需提供退休证明和返聘劳务合同）；"
_SECTION = "4.7 投标人资格条件"


def _quoted_source(origin, ref, text, line):
    locator = f"pdf/page[57]/line[{line}]; quote_sha256={sha256(text.encode()).hexdigest()}"
    return {**origin, "source_id": ref, "locator": locator}


def _plan(*, retirement=True, months_to_prove=1):
    plan = sample()
    old = next(req for req in plan["requirements"] if req["requirement_id"] == "QUAL")
    plan["requirements"].remove(old)
    origin = {**plan["sources"][0], "source_id": "TENDER-A", "locator": "pdf"}
    plan["sources"].append(origin)
    payment = _PAYMENT if months_to_prove == 1 else _PAYMENT.replace("任意一个月", f"任意{months_to_prove}个月")
    body = payment + (_RETIREMENT if retirement else "；")
    fragments = {"QUAL": (f"4.7 {_PARENT}①{_EXPERIENCE}", 2), "LABOR": ("②" + _LABOR, 4),
                 "PAY": ("③" + body, 5), "PAY-DUP": ("③" + body, 5)}
    for rid, (text, line) in fragments.items():
        quote_id = "QUOTE-" + rid
        plan["sources"].append(_quoted_source(origin, quote_id, text, line))
        plan["requirements"].append({**old, "requirement_id": rid, "text": text, "source_refs": [quote_id]})
        if rid not in {"QUAL", "PAY-DUP"}:
            plan["sections"].append({"section_id": rid, "title": rid, "kind": "facts", "requirement_refs": [rid]})
    next(section for section in plan["sections"] if section["section_id"] == "PAY")["requirement_refs"].append("PAY-DUP")
    plan = PreparedBid.model_validate(plan).model_dump(mode="json")
    plan["personnel_source_items"] = [{
        "item_id": item, "kind": "qualification", "subject": "项目经理", "subjects": ["项目经理"],
        "text": text, "section": _SECTION, "source_id": "TENDER-A", "span_id": "span-" + item,
        "condition": "" if item == "parent" else _PARENT,
        "condition_span_id": "" if item == "parent" else "span-parent",
        "condition_refs": [] if item == "parent" else ["QUOTE-QUAL"],
        "requirement_ids": requirements, "source_refs": ["QUOTE-" + rid for rid in requirements],
        "source_status": "covered", "context_status": "not_needed" if item == "parent" else "covered",
        "role_scope_status": "not_reported",
    } for item, text, requirements in [
        ("parent", _PARENT, ["QUAL"]), ("experience", _EXPERIENCE, ["QUAL"]),
        ("labor", _LABOR, ["LABOR"]), ("payment", body, ["PAY", "PAY-DUP"]),
    ]]
    return plan


def _question(plan):
    return next(row for row in build_project_questions(plan) if row["key"] == QUALIFICATION_PERSONNEL)


def test_split_qualification_keeps_duplicate_links_and_separate_scoring():
    plan = _plan()
    rows = {row["key"]: row for row in build_project_questions(plan)}
    row = rows[QUALIFICATION_PERSONNEL]
    assert row["conditions"]["source_item_status"] == "covered"
    assert row["requirement_ids"] == ["QUAL", "LABOR", "PAY", "PAY-DUP"]
    assert row["source_refs"] == ["QUOTE-QUAL", "QUOTE-LABOR", "QUOTE-PAY", "QUOTE-PAY-DUP"]
    assert row["source_item_ids"] == ["parent", "experience", "labor", "payment"]
    assert row["conditions"]["window_months"] == 9
    assert row["conditions"]["requires_similar_project_experience_proof"]
    assert row["conditions"]["requires_labor_contract"]
    before = {row["key"]: row for row in build_project_questions(sample())}
    assert all(rows[key] == before[key] for key in PERSONNEL_ROLES if key != QUALIFICATION_PERSONNEL)
    assert "payment_evidence" not in rows


def test_retirement_fields_activate_only_for_the_individual_retired_selection():
    plan = _plan()
    rows = build_project_questions(plan)
    row = _question(plan)
    fields = row["answer_fields"]["people"][0]
    assert "retirement_proof_source_ref" not in fields and "rehire_contract_source_ref" not in fields
    assert row["conditional_answer_fields"] == [{
        "depends_on": {"field": "employment_status", "value": "retired_rehire"},
        "fields": {"retirement_proof_source_ref": "退休证明来源编号", "rehire_contract_source_ref": "返聘劳务合同来源编号"},
    }]
    for person in ({}, {"name": "合成甲", "employment_status": "employee"}):
        answers = {QUALIFICATION_PERSONNEL: {"people": [person] if person else []}}
        summary = review_summary({"questions": rows, "answers": answers})
        assert "退休证明" not in summary and "返聘劳务合同" not in summary
    retired = {QUALIFICATION_PERSONNEL: {"people": [{"name": "合成乙", "employment_status": "retired_rehire",
                                                     "retirement_proof_source_ref": "RET"}]}}
    summary = review_summary({"questions": rows, "answers": retired})
    assert "退休证明候选 RET 待核" in summary and "返聘劳务合同待核" in summary
    retired[QUALIFICATION_PERSONNEL]["people"][0]["employment_status"] = "employee"
    with pytest.raises(ProjectAnswerError, match="EMPLOYMENT_INVALID"):
        validate_project_answer_values(rows, retired)


def test_sources_without_a_retirement_branch_do_not_offer_retired_status():
    plan = _plan(retirement=False)
    row = _question(plan)
    assert row["conditions"]["source_item_status"] == "covered"
    assert "retirement_rehire" not in row["conditions"]
    assert "employment_status" not in row["answer_fields"]["people"][0]
    assert "conditional_answer_fields" not in row


@pytest.mark.parametrize(("mutation", "expected"), [
    ("missing_parent", "parent_clause"),
    ("missing_labor", "labor_contract"),
    ("wrong_role", "source_scope"),
    ("role_mismatch", "source_scope"),
    ("wrong_section", "source_scope"),
    ("wrong_document", "source_scope"),
    ("wrong_parent_span", "source_scope"),
    ("wrong_condition_source", "source_scope"),
    ("truncated_retirement", "source_scope"),
    ("unrelated_quote", "source_scope"),
    ("duplicate_parent", "parent_clause"),
])
def test_incomplete_or_ambiguous_sources_remain_pending(mutation, expected):
    plan = _plan()
    items = plan["personnel_source_items"]
    payment = items[-1]
    if mutation == "missing_parent":
        items.pop(0)
    elif mutation == "missing_labor":
        items.pop(2)
    elif mutation == "wrong_role":
        payment.update(subject="技术负责人", subjects=["技术负责人"])
    elif mutation == "role_mismatch":
        payment["role_scope_status"] = "role_mismatch"
    elif mutation == "wrong_section":
        payment["section"] = "4.8 投标人资格条件"
    elif mutation == "wrong_document":
        source = next(src for src in plan["sources"] if src["source_id"] == "TENDER-A")
        other = {**source, "source_id": "TENDER-B", "path": "second-tender.pdf", "sha256": "2" * 64}
        plan["sources"].append(other)
        payment["source_id"] = "TENDER-B"
        for source in plan["sources"]:
            if source["source_id"] in payment["source_refs"]:
                source.update(path=other["path"], sha256=other["sha256"])
    elif mutation == "wrong_parent_span":
        payment["condition_span_id"] = "another-location-with-same-text"
    elif mutation == "wrong_condition_source":
        payment["condition_refs"].append("QUOTE-LABOR")
    elif mutation == "truncated_retirement":
        payment["text"] = _PAYMENT
    elif mutation == "unrelated_quote":
        payment["source_refs"] = ["QUOTE-LABOR"]
        payment["requirement_ids"] = ["LABOR"]
    elif mutation == "duplicate_parent":
        items.append({**items[0], "item_id": "parent-repeated", "span_id": "span-elsewhere"})
    row = _question(plan)
    assert row["conditions"]["source_item_status"] == "pending_review"
    assert expected in row["conditions"]["source_review_reasons"]
    assert "answer_fields" not in row and "conditional_answer_fields" not in row
    assert "资格项目经理条款待核" in review_summary({"questions": [row], "answers": {}})
    with pytest.raises(ProjectAnswerError, match="PERSONNEL_SOURCE_PENDING_REVIEW"):
        validate_project_answer_values([row], {QUALIFICATION_PERSONNEL: {"people": [{"name": "某人"}]}})


def test_answer_follows_its_requirements_across_sections_without_certifying_a_person():
    plan = _plan()
    rows = build_project_questions(plan)
    original = deepcopy(plan)
    answers = {QUALIFICATION_PERSONNEL: {"people": [{"name": "合成甲", "employment_status": "employee"}]}}
    prepared = {key: value for key, value in plan.items() if key != "personnel_source_items"}
    result = apply_project_answers(prepared, rows, answers, "SNAP")
    assert plan == original
    PreparedBid.model_validate(result)
    assert {issue["section_id"]: issue["requirement_refs"] for issue in result["issues"]} == {
        "QUAL": ["QUAL"], "LABOR": ["LABOR"], "PAY": ["PAY", "PAY-DUP"],
    }
    assert all(issue["severity"] == "warning" and "人员关系待核" in issue["reason"] for issue in result["issues"])
    assert all(not any(term in issue["action"] for term in ("退休证明", "返聘劳务合同")) for issue in result["issues"])
    assert result["facts"] == prepared["facts"]
    assert result["issues"][-1]["source_requirement"] == _PAYMENT + _RETIREMENT


def test_retired_answer_keeps_the_separate_labor_contract_clause_pending():
    plan = _plan()
    rows = build_project_questions(plan)
    answers = {QUALIFICATION_PERSONNEL: {"people": [{"name": "合成甲", "employment_status": "retired_rehire",
                                                      "rehire_contract_source_ref": "RET"}]}}
    summary = review_summary({"questions": rows, "answers": answers})
    assert "请核对原文单列的本单位劳动合同条款" in summary
    assert "确认返聘劳务合同能否作为劳动合同条款的证明" in summary
    assert "本单位劳动合同待核" in summary
    prepared = {key: value for key, value in plan.items() if key != "personnel_source_items"}
    result = apply_project_answers(prepared, rows, answers, "SNAP")
    labor_issue = next(issue for issue in result["issues"] if issue["requirement_refs"] == ["LABOR"])
    assert labor_issue["source_requirement"] == _LABOR and labor_issue["severity"] == "warning"
    assert "本单位劳动合同待核" in labor_issue["reason"]
    assert "返聘劳务合同候选 RET 待核" in labor_issue["reason"]
    assert "确认返聘劳务合同能否作为劳动合同条款的证明" in labor_issue["action"]


def test_one_reported_month_leaves_the_remaining_source_required_months_pending():
    plan = _plan(months_to_prove=2)
    rows = build_project_questions(plan)
    row = next(row for row in rows if row["key"] == QUALIFICATION_PERSONNEL)
    assert row["conditions"]["months_to_prove"] == 2
    answers = {QUALIFICATION_PERSONNEL: {"people": [{"name": "合成甲", "employment_status": "employee",
                                                      "paid_month": "2026-04"}]}}
    summary = review_summary({"questions": rows, "answers": answers})
    assert "任意 2 个月" in summary
    assert "本表每人只登记一个已知缴费月份，其余月份及凭证仍待核" in summary
    prepared = {key: value for key, value in plan.items() if key != "personnel_source_items"}
    result = apply_project_answers(prepared, rows, answers, "SNAP")
    pay_issue = next(issue for issue in result["issues"] if "PAY" in issue["requirement_refs"])
    assert "本表只登记一个已知缴费月份，其余月份及凭证待核" in pay_issue["reason"]
