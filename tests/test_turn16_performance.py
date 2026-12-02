from hashlib import sha256

import pytest

from company_bid.models import DocumentPackage, Requirement, SourceRef
from company_bid.performance_conditions import CONFLICT, INSUFFICIENT, SATISFIED, evaluate, parse_conditions, summarize
from company_bid.project_questions import frozen_submission_deadline
from company_bid.review_document import performance_condition_report
from test_business_rework_turn15 import CORROSION_ROUTE, acceptance_facts, pages
from test_performance_conditions import DEADLINE
from test_performance_review_document import performance_package


def _conditions(result, row=0):
    return {condition["kind"]: condition for condition in result["conditions"] if condition["row_index"] == row}


def _proof_pages():
    return pages(["contract", "cover"], ["contract", "scope"], ["contract", "signature"], ["acceptance"])


def _proof_dates(contract, acceptance):
    return acceptance_facts(
        contract_date=contract, acceptance_date_value=acceptance,
        scope="阴保有效性检测",
        field_review={"fields": [{"kind": "contract_date", "page": 3, "value": contract},
                                  {"kind": "acceptance_signed_date", "page": 4, "value": acceptance}]},
    )


@pytest.mark.parametrize(("contract", "acceptance", "option", "page"), [
    ("2022-12-31", "2023-01-01", "P2", 4),
    ("2023-01-01", "2022-12-31", "P1", 3),
    ("2026-04-21", "2026-04-20", "P2", 4),
    ("2026-04-20", "2026-04-21", "P1", 3),
])
def test_one_path_owns_the_adopted_proof_date_and_evidence(contract, acceptance, option, page):
    result = evaluate(parse_conditions(CORROSION_ROUTE), _proof_dates(contract, acceptance), _proof_pages(),
                      deadline=DEADLINE)
    condition = _conditions(result)
    period, proof = condition["period"], condition["credential"]
    assert result["eligible"] and period["status"] == SATISFIED
    assert period["path_option_id"] == proof["path_detail"]["selected_option_id"] == option
    assert period["start"] == "2023-01-01" and period["end"] == "2026-04-20"
    assert [p["page_index"] for p in period["evidence"]] == [page]
    assert [p["page_index"] for p in proof["evidence"]] == ([1, 2, 3] if option == "P1" else [4])
    assert period["deadline_source_refs"] == ["S-submission"]


@pytest.mark.parametrize(("option", "date_page"), [("P1", 3), ("P2", 4)])
def test_proof_after_verified_cutoff_never_borrows_the_other_paths_date(option, date_page):
    proof = _proof_pages()
    contract, acceptance = "2024-05-14", "2024-08-02"
    if option == "P1":
        proof.pop()
        contract = "2026-04-21"
    else:
        proof[0]["roles"].remove("cover")
        acceptance = "2026-04-21"
    conditions = _conditions(evaluate(parse_conditions(CORROSION_ROUTE), _proof_dates(contract, acceptance), proof,
                                      deadline=DEADLINE))
    assert conditions["count"]["status"] == INSUFFICIENT
    assert conditions["period"]["status"] == CONFLICT
    assert conditions["period"]["path_option_id"] == option
    assert conditions["credential"]["path_detail"]["selected_option_id"] is None
    assert conditions["credential"]["path_detail"]["evaluated_option_id"] == option
    assert [entry["page_index"] for entry in conditions["period"]["evidence"]] == [date_page]


def test_missing_official_cutoff_incomplete_path_and_maintained_year_remain_pending():
    parsed = parse_conditions(CORROSION_ROUTE)
    full_proof = _proof_pages()
    facts = _proof_dates("2024-05-14", "2025-11-20")
    incomplete_proof = full_proof[1:3]
    missing = _conditions(evaluate(parsed, facts, full_proof))
    assert missing["period"]["status"] == INSUFFICIENT and "正式递交截止" in missing["period"]["reason"]
    assert missing["credential"]["path_detail"]["selected_option_id"] is None
    assert missing["count"]["status"] == INSUFFICIENT
    incomplete = _conditions(evaluate(parsed, facts, incomplete_proof, deadline=DEADLINE))
    assert incomplete["credential"]["status"] == INSUFFICIENT
    assert incomplete["period"]["status"] == INSUFFICIENT and not incomplete["period"]["evidence"]
    year_only = _conditions(evaluate(parsed, {"year": 2024}, full_proof, deadline=DEADLINE))
    assert year_only["period"]["status"] == INSUFFICIENT and not year_only["period"]["evidence"]


@pytest.mark.parametrize(("event_reading", "signature_reading"), [
    ("2025-11-19", "2025-11-20"), ("2025 年 11 月 19 日", "2025 年 11 月 20 日"),
])
def test_acceptance_checks_from_contract_image_do_not_complete_acceptance_path(event_reading, signature_reading):
    parsed = parse_conditions(CORROSION_ROUTE)
    proof = _proof_pages()
    proof[0]["roles"].remove("cover")
    facts = _proof_dates("2024-05-14", "2025-11-20")
    facts.update(acceptance_event_date="2025-11-19", field_values={"acceptance_units_and_people": "测试单位及验收人员"})
    checks = [
        {"kind": "acceptance_units_and_people", "label": "参与验收单位及人员", "value": "测试单位及验收人员"},
        {"kind": "acceptance_content_and_conclusion", "label": "验收内容和结论", "value": "测试服务验收合格"},
        {"kind": "acceptance_event_date", "label": "验收的时间", "value": event_reading},
    ]
    fields = facts["field_review"]["fields"]
    next(field for field in fields if field["kind"] == "acceptance_signed_date")["value"] = signature_reading
    for page, expected in ((3, INSUFFICIENT), (4, SATISFIED)):
        facts["field_review"]["fields"] = fields + [{**check, "page": page} for check in checks]
        conditions = _conditions(evaluate(parsed, facts, proof, deadline=DEADLINE))
        assert conditions["credential"]["status"] == conditions["period"]["status"] == expected


def test_explicit_end_is_inclusive_and_preserves_period_without_platform_date():
    parsed = parse_conditions("业绩：自2023年1月1日至2026年4月19日，至少1项类似项目业绩。须提供合同签署页。")
    proof = pages(["contract", "signature"])
    passed = _conditions(evaluate(parsed, {"contract_date": "2026-04-19"}, proof))
    failed = _conditions(evaluate(parsed, {"contract_date": "2026-04-20"}, proof))
    assert passed["period"]["status"] == SATISFIED and passed["period"]["end"] == "2026-04-19"
    assert failed["period"]["status"] == CONFLICT


def test_each_scoring_row_counts_only_its_own_credential():
    text = (
        "1\t响应人业绩甲\t" + CORROSION_ROUTE + "\n"
        "2\t响应人业绩乙\t2023年1月1日至投标截止日，响应人至少有1项阴极保护检测业绩。"
        "须同时提供合同首页、项目承包范围页、合同签署页及发票。项目时间以合同签订时间为准。"
    )
    parsed = parse_conditions(text)
    facts = {**_proof_dates("2024-05-14", "2025-11-20"), "title": "测试项目", "invoice_count": 1}
    result = evaluate(parsed, facts, _proof_pages(), deadline=DEADLINE)
    first = _conditions(result)
    second = _conditions(result, 1)
    assert first["credential"]["status"] == SATISFIED and first["count"]["status"] == SATISFIED
    assert second["credential"]["status"] == INSUFFICIENT and "发票" in second["credential"]["reason"]
    assert second["period"]["status"] == INSUFFICIENT and second["count"]["status"] == INSUFFICIENT
    assert len(second["credential"]["path_detail"]["paths"]) == 1
    assert [row["eligible_count"] for row in summarize(parsed, [{"facts": facts, "result": result}])["rows"]] == [1, 0]


def test_extra_score_scope_needs_the_base_scope_project_first():
    text = (
        "业绩要求：2023年1月1日至投标截止日，至少有1项阴极保护检测业绩。"
        "在此基础上每额外增加一项防腐专业巡检或阴极保护检测或阴极保护巡查业绩，得2分，最高得12分。"
        "须提供合同签署页。"
    )
    parsed = parse_conditions(text)
    proof = pages(["contract", "signature"])
    groups = []
    for work in ("防腐专业巡检", "阴保有效性检测"):
        facts = {"title": f"测试{work}", "scope": work, "contract_date": "2024-05-10"}
        groups.append({"facts": facts, "result": evaluate(parsed, facts, proof, deadline=DEADLINE)})
    assert summarize(parsed, groups[:1])["eligible_count"] == 0
    assert summarize(parsed, groups)["eligible_count"] == 2


def test_manager_proofs_resolve_to_announcement_under_the_real_report_entry(tmp_path):
    package = performance_package(tmp_path).model_dump(mode="json")
    requirements = {item["requirement_id"]: item for item in package["requirements"]}
    requirements["R-WEST"]["text"] = (
        "3.6.1 项目经理业绩：2023年1月1日至投标截止日，至少具有1项类似项目业绩。"
        "注：证明材料应提供合同（包括合同首页、合同主要内容相关页、交易双方盖章页等），"
        "合同未体现业绩主要信息的，需建设单位出具的相关证明文件；如姓名在合同中不能体现，"
        "须提供业主出具的其在项目中担任项目经理或副经理的盖章证明文件，时间以合同签订日期为准。"
    )
    requirements["R-EAST"]["text"] = (
        "1\t响应人业绩\t" + CORROSION_ROUTE + "每增加一项得2分，最多得4分。\n"
        "2\t项目经理（项目负责人）\n业绩\t2023年1月1日至投标截止日，至少1项类似项目业绩，"
        "每增加一项得1分，最多得3分。注：证明材料同询比公告项目经理业绩要求的证明材料。"
    )
    requirements["R-ARCHIVE"]["text"] = "3.5 企业业绩：近三年至少2项类似工程业绩。须提交竣工验收文件。"
    report = performance_condition_report(DocumentPackage.model_validate(package))["R-EAST"]
    parsed = report["parsed"]
    assert parsed["rows"][1]["label"] == "项目经理（项目负责人）业绩"
    manager = _conditions(parsed, 1)
    assert manager["reference"]["params"]["target_requirement_id"] == "R-WEST"
    assert manager["credential"]["source_refs"] == ["S-R-WEST"]
    adopted, = manager["credential"]["params"]["options"]
    assert set(adopted["required"]) == {"contract", "contract_cover", "contract_main_content", "contract_signature"}
    assert manager["period"]["params"]["basis"] == ["contract_signature"]
    assert manager["person_identity"]["source_refs"] == ["S-R-WEST"]

    receipt = _proof_dates("2022-12-31", "2025-11-20")
    receipt.update(person="张三", labels="文件名：业主任职证明")
    only_acceptance = _proof_pages()[-1:]
    result = evaluate(parsed, receipt, only_acceptance, confirmed_person="张三", deadline=DEADLINE)
    assert _conditions(result)["count"]["status"] == SATISFIED
    assert _conditions(result, 1)["credential"]["status"] == INSUFFICIENT
    assert _conditions(result, 1)["person_identity"]["status"] == INSUFFICIENT
    assert _conditions(result, 1)["count"]["status"] == INSUFFICIENT


def _deadline_input(text, *, bound=True):
    digest = sha256(text.encode()).hexdigest()
    source = SourceRef(source_id="SRC", kind="tender", title="测试招标", path="unused.docx", sha256=digest,
                       locator=f"word/document.xml/body/block[20]; quote_sha256={digest}" if bound else "原件")
    requirement = Requirement(requirement_id="R-DATE", text=text, category="procedure", source_refs=["SRC"])
    return [requirement], {"SRC": source}


@pytest.mark.parametrize(("text", "expected"), [
    ("评审时间：2026年4月29日8:30（北京时间）", None),
    ("递交响应文件截止时间详见采购公告。", None),
    ("投标截止日期为2026年4月20日。", {"submitted_before": "2026-04-20", "source_refs": ["SRC"]}),
    ("响应文件递交截止时间：2026年4月20日11:00（北京时间）",
     {"submitted_before": "2026-04-20T11:00:00+08:00", "source_refs": ["SRC"]}),
])
def test_frozen_deadline_accepts_only_exactly_bound_submission_dates(text, expected):
    assert frozen_submission_deadline(*_deadline_input(text)) == expected
    assert frozen_submission_deadline(*_deadline_input(text, bound=False)) is None
