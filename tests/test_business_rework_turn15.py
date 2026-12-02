"""Turn-15 rework: receipt segment binding and proof-route dates.

The receipt must lend its readings only through the one section that passed the
run identity, source and page-order checks, and the period clause may only use a
date the presented proof route can actually carry.
"""

from company_bid.material_field_review import facts, validate
from company_bid.performance_conditions import CONFLICT, INSUFFICIENT, SATISFIED, evaluate, parse_conditions
from test_performance_conditions import DEADLINE

RUN = "a" * 32
N5 = "b" * 64
FIRST = "c" * 64
SECOND = "d" * 64
RECORD = {
    "校验范围": "仅本包原图",
    "来源": {"case": {
        "父run": RUN,
        "N5产物sha256": N5,
        "图片": [
            {"页": 1, "sha256": FIRST, "来源引用": ["S-1"], "原图": "page-1.png"},
            {"页": 2, "sha256": SECOND, "来源引用": ["S-2"], "原图": "page-2.png"},
        ],
        "页面角色": [
            {"角色": "合同首页", "页": 1, "结论": "待核", "说明": "现附是合同印刷第2页"},
        ]}},
    "已目视确认": [
        {"字段": "合同业务范围", "页": 1, "值": "管道阴保有效性检测"},
    ],
}
CORROSION_ROUTE = ("2023年1月1日至投标截止日，响应人至少有1项阴极保护检测业绩。需要提供以下证明文件之一："
                   "（1）合同主要页原件扫描件（包括但不限于合同首页、项目承包范围页、合同签署页等内容）；"
                   "（2）项目竣工（交工）验收文件的扫描件（需包含参与验收的单位及人员、验收的内容、验收的结论、"
                   "验收的时间等内容）；项目时间以合同签订时间或项目竣工（交工）验收文件签署时间为准。")


def pages(*roles):
    return [{"page_index": index, "label": "、".join(items), "roles": list(items), "source_refs": [f"S-{index}"]}
            for index, items in enumerate(roles, 1)]


def acceptance_facts(**values):
    return {"acceptance": True, "acceptance_date": True,
            "acceptance_details": ["验收单位及人员", "内容", "结论", "时间"],
            "field_review": {"fields": [], "states": []}, **values}


def test_a_rejected_copy_placed_first_cannot_lend_its_page_role():
    review = validate(RECORD)
    legal = review["sections"][0]
    deceptive = {**legal, "parent_run": "cafebabe" * 4,
                 "roles": [{"kind": "cover", "label": "合同首页", "page": 1, "status": "confirmed",
                            "image_sha256": FIRST, "note": ""}]}
    # The verified section is the only source of facts, even though the rejected
    # copy of the same images comes first in the record.
    result = facts({"sections": [deceptive, legal], "scope_note": ""}, {FIRST, SECOND}, section=legal)
    decided = {page: entry["roles"]["cover"]["status"] for page, entry in result["role_decisions"].items()
               if "cover" in entry["roles"]}
    assert decided == {1: "pending"}


def test_a_section_whose_images_differ_is_not_used_for_another_group():
    review = validate(RECORD)
    legal = review["sections"][0]
    assert facts(review, {FIRST}, section=legal) == {}


def test_an_acceptance_only_route_reads_the_acceptance_signing_date():
    parsed = parse_conditions(CORROSION_ROUTE)
    group_pages = pages(["contract", "scope"], ["signature"], ["acceptance"])
    passed = evaluate(parsed, acceptance_facts(contract_date="2022-12-31",
                                               acceptance_date_value="2025-11-20"), group_pages, deadline=DEADLINE)
    period = next(row for row in passed["conditions"] if row["kind"] == "period")
    credential = next(row for row in passed["conditions"] if row["kind"] == "credential")
    assert "已满足路径 P2" in credential["reason"] and period["status"] == SATISFIED
    assert "合同签订" not in period["reason"]

    failed = evaluate(parsed, acceptance_facts(contract_date="2024-05-14",
                                               acceptance_date_value="2022-12-31"), group_pages, deadline=DEADLINE)
    period = next(row for row in failed["conditions"] if row["kind"] == "period")
    assert period["status"] == CONFLICT and "验收签署日" in period["reason"]


def test_an_issuer_seal_date_is_not_an_acceptance_signing_date():
    parsed = parse_conditions(CORROSION_ROUTE)
    group_pages = pages(["contract", "scope"], ["signature"], ["acceptance"])
    facts_only = {"acceptance": True, "acceptance_issuer_date": "2025-11-20",
                  "field_review": {"fields": [], "states": []}}
    period = next(row for row in evaluate(parsed, facts_only, group_pages)["conditions"]
                  if row["kind"] == "period")
    assert period["status"] == INSUFFICIENT and "落款" in period["reason"]


def test_a_complete_contract_route_still_reads_the_contract_date():
    parsed = parse_conditions(CORROSION_ROUTE)
    group_pages = pages(["contract", "cover"], ["contract", "scope"], ["contract", "signature"])
    result = evaluate(parsed, acceptance_facts(contract_date="2024-05-14"), group_pages, deadline=DEADLINE)
    period = next(row for row in result["conditions"] if row["kind"] == "period")
    assert period["status"] == SATISFIED and "合同签订日 2024-05-14" in period["reason"]
