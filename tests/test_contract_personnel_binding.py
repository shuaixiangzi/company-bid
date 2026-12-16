"""Focused regression tests for multi-role contract-to-personnel binding, disambiguation, and 3-tier search."""
from __future__ import annotations

from company_bid.models import SourceRef
from company_bid.personnel_roles import (
    is_non_technical_signatory_role,
    normalize_personnel_role_category,
    role_matches_requirement,
)
from company_bid.platform.archive_batch_enricher import (
    ContractEnrichmentOutput,
    ExtractedPersonnelRole,
    verify_enrichment_against_text,
)
from company_bid.platform.archive_retrieval import _evaluate_personal_role_tier, _finalize_results
from company_bid.platform.semi_finished_inputs import proof_groups
from experiments.deepseek_harness import knowledge
from experiments.deepseek_harness.package_index import PackageIndex


def test_role_normalization_signatory_guard_and_hierarchy_compatibility():
    # Commercial signatories must be rejected from technical delivery roles
    assert is_non_technical_signatory_role("业务员") is True
    assert is_non_technical_signatory_role("委托代理人") is True
    assert is_non_technical_signatory_role("法定代表人") is True
    assert is_non_technical_signatory_role("甲方联系人") is True
    assert is_non_technical_signatory_role("项目经理") is False
    assert is_non_technical_signatory_role("技术负责人") is False

    assert normalize_personnel_role_category("项目总负责") == ("project_manager", "项目总负责")
    assert normalize_personnel_role_category("项目总工") == ("technical_lead", "项目总工")
    assert normalize_personnel_role_category("安全负责人") == ("specialist", "安全负责人")
    assert normalize_personnel_role_category("项目组成员") == ("participant", "项目组成员")

    # Downward compatibility: PM / TechLead / Specialist all satisfy "any" or "参与"
    for cat, title in (
        ("project_manager", "项目经理"),
        ("technical_lead", "技术负责人"),
        ("specialist", "阴保工程师"),
        ("participant", "项目组成员"),
    ):
        assert role_matches_requirement(cat, title, "") is True
        assert role_matches_requirement(cat, title, "参与") is True

    # Upward strictness: participant / tech_lead CANNOT impersonate project_manager
    assert role_matches_requirement("project_manager", "项目负责人", "项目经理") is True
    assert role_matches_requirement("technical_lead", "技术负责人", "项目经理") is False
    assert role_matches_requirement("participant", "项目组成员", "项目经理") is False
    assert role_matches_requirement("participant", "项目组成员", "技术负责人") is False
    assert role_matches_requirement("specialist", "安全负责人", "安全员") is True
    assert role_matches_requirement("specialist", "质量员", "安全员") is False


def test_ai_enricher_verifies_multi_role_personnel_and_filters_signatories():
    source_text = (
        "高压燃气管道阴极保护技术服务合同\n"
        "甲方：青岛能源华润燃气有限公司\n"
        "合同总价：169.50万元，签订日期：2026年03月10日\n"
        "法定代表人：赵大明\n"
        "委托代理人：孙商务\n"
        "拟派关键人员：项目负责人：王力志；技术负责人：高桂飞；安全负责人：卢少同；项目组成员：付春辉。\n"
    )
    extracted = ContractEnrichmentOutput(
        client_name="青岛能源华润燃气有限公司",
        contract_amount_wan=169.5,
        signed_year=2026,
        personnel_roles=[
            ExtractedPersonnelRole(person_name="王力志", role_category="project_manager", role_name="项目负责人", source_pages=[4]),
            ExtractedPersonnelRole(person_name="高桂飞", role_category="technical_lead", role_name="技术负责人", source_pages=[4]),
            ExtractedPersonnelRole(person_name="卢少同", role_category="specialist", role_name="安全负责人", source_pages=[4]),
            ExtractedPersonnelRole(person_name="付春辉", role_category="participant", role_name="项目组成员", source_pages=[4]),
            # Commercial signatory MUST be dropped even if model emits it
            ExtractedPersonnelRole(person_name="孙商务", role_category="participant", role_name="委托代理人", source_pages=[1]),
            # Hallucinated name NOT in source_text MUST be dropped
            ExtractedPersonnelRole(person_name="凭空捏造", role_category="project_manager", role_name="项目经理", source_pages=[1]),
        ],
    )
    verified = verify_enrichment_against_text(extracted, source_text, valid_doc_pages={"doc-1": 10}, existing_facts={})
    roles = verified["verified_personnel_roles"]
    assert [(r["person_name"], r["role_category"], r["role_name"]) for r in roles] == [
        ("王力志", "project_manager", "项目负责人"),
        ("高桂飞", "technical_lead", "技术负责人"),
        ("卢少同", "specialist", "安全负责人"),
        ("付春辉", "participant", "项目组成员"),
    ]
    assert verified["verified_facts"]["project_manager_name"] == "王力志"


def test_source_ref_and_proof_groups_propagate_personnel_roles():
    gid = "library-group-performance_contract-ht-26-47"
    roles = [
        {"person_entity_id": "library-group-personnel_social_security-wang", "person_name": "王力志",
         "role_category": "project_manager", "role_name": "项目经理", "binding_status": "confirmed",
         "evidence_source": "document_attested", "source_pages": [4]},
        {"person_entity_id": "library-group-personnel_social_security-gao", "person_name": "高桂飞",
         "role_category": "technical_lead", "role_name": "技术负责人", "binding_status": "confirmed",
         "evidence_source": "manual_claimed", "source_pages": []},
    ]
    ref = SourceRef.model_validate({
        "source_id": "SRC-1", "kind": "company_material", "title": "燃气阴保合同",
        "path": "x/c.pdf", "sha256": "1" * 64, "locator": "pdf/page[1]",
        "library_group_id": gid, "library_personnel_roles": roles,
    })
    assert len(ref.library_personnel_roles or []) == 2

    sources = [{
        "source_id": "SRC-1", "sha256": "1" * 64, "path": "x/c.pdf", "locator": "pdf/page[1]",
        "library_category": "performance_contract", "library_group_id": gid,
        "library_personnel_roles": roles,
        "library_structured_facts": {"page_role": "合同首页", "contract_amount_wan": 169.5},
    }]
    attachments = [{
        "attachment_id": "ATT-1", "title": "燃气阴保合同", "path": "p1.png", "sha256": "a" * 64,
        "source_refs": ["SRC-1"], "bundle_id": "library-proof-1", "page_index": 1, "description": "合同首页",
    }]
    groups, _ = proof_groups(sources, attachments)
    assert len(groups) == 1
    assert len(groups[0]["personnel_roles"]) == 2


def test_package_index_three_tier_personal_performance_and_duplicate_disambiguation():
    groups = {
        "c-attested": {
            "group_id": "c-attested", "category": "performance_contract",
            "title": "青岛高压燃气阴极保护改造项目", "evidence_ids": ["e1"],
            "personnel_roles": [
                {"person_entity_id": "p-wang", "person_name": "王力志", "role_category": "project_manager",
                 "role_name": "项目经理", "binding_status": "confirmed", "evidence_source": "document_attested", "source_pages": [4]},
            ],
        },
        "c-claimed": {
            "group_id": "c-claimed", "category": "performance_contract",
            "title": "烟台管道阴极保护测试项目", "evidence_ids": ["e2"],
            "personnel_roles": [
                {"person_entity_id": "p-wang", "person_name": "王力志", "role_category": "project_manager",
                 "role_name": "项目负责人", "binding_status": "confirmed", "evidence_source": "manual_claimed", "source_pages": []},
            ],
        },
        "c-participant": {
            "group_id": "c-participant", "category": "performance_contract",
            "title": "济南管道杂散电流阴极保护治理项目", "evidence_ids": ["e3"],
            "personnel_roles": [
                {"person_entity_id": "p-wang", "person_name": "王力志", "role_category": "participant",
                 "role_name": "项目组成员", "binding_status": "confirmed", "evidence_source": "document_attested", "source_pages": [2]},
                {"person_entity_id": "p-other", "person_name": "高桂飞", "role_category": "project_manager",
                 "role_name": "项目经理", "binding_status": "confirmed", "evidence_source": "document_attested", "source_pages": [2]},
            ],
        },
        "c-unassigned": {
            "group_id": "c-unassigned", "category": "performance_contract",
            "title": "潍坊管道阴极保护材料采购合同", "evidence_ids": ["e4"],
        },
        "c-dup": {
            "group_id": "c-dup", "category": "performance_contract",
            "title": "储罐阴极保护检测工程", "evidence_ids": ["e5"],
            "personnel_roles": [
                {"person_entity_id": None, "person_name": "张伟", "role_category": "project_manager",
                 "role_name": "项目经理", "binding_status": "unlinked", "evidence_source": "document_attested", "source_pages": [1]},
            ],
        },
        "p-wang": {"group_id": "p-wang", "category": "personnel_social_security", "title": "王力志", "evidence_ids": ["ep1"]},
        "p-zhang-1": {"group_id": "p-zhang-1", "category": "personnel_social_security", "title": "张伟(高级)", "evidence_ids": ["ep2"]},
        "p-zhang-2": {"group_id": "p-zhang-2", "category": "personnel_social_security", "title": "张伟(中级)", "evidence_ids": ["ep3"]},
    }
    evidence = {
        "e1": {"evidence_id": "e1", "group_id": "c-attested", "sha256": "1" * 64, "page_role": "合同首页", "description": "", "structured_facts": {"signed_year": "2026", "contract_amount_wan": 169.5}},
        "e2": {"evidence_id": "e2", "group_id": "c-claimed", "sha256": "2" * 64, "page_role": "合同首页", "description": "", "structured_facts": {"signed_year": "2025", "contract_amount_wan": 50.0}},
        "e3": {"evidence_id": "e3", "group_id": "c-participant", "sha256": "3" * 64, "page_role": "合同首页", "description": "", "structured_facts": {"signed_year": "2025", "contract_amount_wan": 80.0}},
        "e4": {"evidence_id": "e4", "group_id": "c-unassigned", "sha256": "4" * 64, "page_role": "合同首页", "description": "", "structured_facts": {"signed_year": "2026", "contract_amount_wan": 20.0}},
        "e5": {"evidence_id": "e5", "group_id": "c-dup", "sha256": "5" * 64, "page_role": "合同首页", "description": "", "structured_facts": {"signed_year": "2026", "contract_amount_wan": 30.0}},
        "ep1": {"evidence_id": "ep1", "group_id": "p-wang", "sha256": "6" * 64, "page_role": "职称证书", "description": "", "structured_facts": {"person_name": "王力志", "employment_status": "active", "dispatch_status": "available"}},
        "ep2": {"evidence_id": "ep2", "group_id": "p-zhang-1", "sha256": "7" * 64, "page_role": "职称证书", "description": "", "structured_facts": {"person_name": "张伟", "employment_status": "active", "dispatch_status": "available"}},
        "ep3": {"evidence_id": "ep3", "group_id": "p-zhang-2", "sha256": "8" * 64, "page_role": "职称证书", "description": "", "structured_facts": {"person_name": "张伟", "employment_status": "active", "dispatch_status": "available"}},
    }

    idx = PackageIndex(groups, evidence)
    # Cross-link checks: 王力志 gets both PM & participant contracts in related_performances, only PM in pm_performance_groups
    wang = idx.cards["p-wang"]
    assert set(wang["pm_performance_groups"]) == {"c-attested", "c-claimed"}
    assert len(wang["related_performances"]) == 3
    # Duplicate name 张伟 auto-flagged ambiguous on c-dup
    assert idx.cards["c-dup"]["personnel_roles"][0]["binding_status"] == "ambiguous"

    # 1. Company performance query (NO person_name): unassigned contract is cleanly confirmed with ZERO personnel warnings!
    comp = idx.search_performances(query="阴极保护")
    unassigned_comp = next(it for it in comp["items"] if it["group_id"] == "c-unassigned")
    assert unassigned_comp["match_tier"] == "confirmed"
    assert "personal_match_tier" not in unassigned_comp
    assert "personnel_todo_hint" not in unassigned_comp

    # 2. Personal PM query (include_unknown): exact 3-tier ordering!
    pm_res = idx.search_performances(query="阴极保护", person_name="王力志", person_role="项目经理", filter_mode="include_unknown")
    gids = [it["group_id"] for it in pm_res["items"]]
    # c-participant (PM is 高桂飞, 王力志 only participant) MUST be excluded; c-dup (PM is 张伟) MUST be excluded!
    assert gids == ["c-attested", "c-claimed", "c-unassigned"]
    assert [it["personal_match_tier"] for it in pm_res["items"]] == [
        "attested_personal",
        "claimed_needs_proof",
        "unassigned_potential",
    ]
    assert pm_res["items"][0]["match_tier"] == "confirmed"
    assert pm_res["items"][1]["match_tier"] == "needs_verification"
    assert "业主盖章业绩证明" in pm_res["items"][1]["personnel_todo_hint"]
    assert pm_res["items"][2]["match_tier"] == "needs_verification"
    assert "暂不可直接作为" in pm_res["items"][2]["personnel_todo_hint"]

    # 3. Personal PM query (strict): ONLY document-attested confirmed contract passes!
    pm_strict = idx.search_performances(query="阴极保护", person_name="王力志", person_role="项目经理", filter_mode="strict")
    assert [it["group_id"] for it in pm_strict["items"]] == ["c-attested"]

    # 4. Personal ANY / participant query: includes c-attested + c-participant + c-claimed!
    any_strict = idx.search_performances(query="阴极保护", person_name="王力志", person_role="参与", filter_mode="strict")
    assert set(it["group_id"] for it in any_strict["items"]) == {"c-attested", "c-participant"}

    # 5. Ambiguous duplicate name triggers disambiguation hint on attested contract
    dup_res = idx.search_performances(query="阴极保护", person_name="张伟", person_role="项目经理", filter_mode="include_unknown")
    dup_item = next(it for it in dup_res["items"] if it["group_id"] == "c-dup")
    assert dup_item["match_tier"] == "needs_verification"
    assert "重名" in dup_item["personnel_todo_hint"]


def test_archive_retrieval_three_tier_and_knowledge_tool_schema():
    specs = {s["name"]: s for s in knowledge.tool_specs()}
    props = specs["bid_company_search_performances"]["inputSchema"]["properties"]
    assert "person_name" in props and "person_role" in props and "include_unassigned_candidates" in props

    # Offline verification of archive_retrieval._finalize_results 3-tier personal search
    rows = [
        {"entity_id": "c1", "group_key": "g1", "category": "performance_contract", "sub_type": "single_contract",
         "title": "A阴保项目", "summary_text": "", "contract_code": "HT-1", "client_name": "业主A",
         "sign_year": 2026, "amount_wan": 100.0, "person_name": None, "employment_status": None,
         "dispatch_status": None, "discipline_tags": [], "structured_facts": {}, "evidence_flags_mask": 0,
         "missing_flags": [], "page_count": 2},
        {"entity_id": "c2", "group_key": "g2", "category": "performance_contract", "sub_type": "single_contract",
         "title": "B阴保项目", "summary_text": "", "contract_code": "HT-2", "client_name": "业主B",
         "sign_year": 2025, "amount_wan": 80.0, "person_name": None, "employment_status": None,
         "dispatch_status": None, "discipline_tags": [], "structured_facts": {}, "evidence_flags_mask": 0,
         "missing_flags": [], "page_count": 2},
        {"entity_id": "c3", "group_key": "g3", "category": "performance_contract", "sub_type": "single_contract",
         "title": "C阴保采购", "summary_text": "", "contract_code": "HT-3", "client_name": "业主C",
         "sign_year": 2026, "amount_wan": 40.0, "person_name": None, "employment_status": None,
         "dispatch_status": None, "discipline_tags": [], "structured_facts": {}, "evidence_flags_mask": 0,
         "missing_flags": [], "page_count": 1},
    ]
    roles_by_contract = {
        "c1": [{"person_name": "王力志", "role_category": "project_manager", "role_name": "项目经理",
                "binding_status": "confirmed", "evidence_source": "document_attested", "source_pages": [3]}],
        "c2": [{"person_name": "王力志", "role_category": "project_manager", "role_name": "项目负责人",
                "binding_status": "confirmed", "evidence_source": "manual_claimed", "source_pages": []}],
        "c3": [],
    }
    res = _finalize_results(
        rows, query="阴保", active_filters=[], year_from=None, year_to=None, amount_min=None, amount_max=None,
        min_title=None, min_cp_level=None, req_flag_set=set(), filter_mode="prefer_confirmed", limit=10,
        retrieval_mode="structured_filter", degraded_reason=None, low_confidence=False, low_confidence_hint=None,
        exact_ids=set(), maxsim_by_eid={}, rerank_scores={}, elapsed_ms=1.0, catalog_revision=1,
        person_name="王力志", person_role="项目经理", include_unassigned_candidates=True,
        roles_by_contract=roles_by_contract,
    )
    assert [it["entity_id"] for it in res["items"]] == ["c1", "c2", "c3"]
    assert [it["personal_match_tier"] for it in res["items"]] == [
        "attested_personal", "claimed_needs_proof", "unassigned_potential"
    ]
    assert res["personal_search_summary"] == {
        "person_name": "王力志", "person_role": "项目经理",
        "attested_personal": 1, "claimed_needs_proof": 1, "unassigned_potential": 1,
    }
    assert _evaluate_personal_role_tier(
        roles_by_contract["c2"], target_person="王力志", person_role="项目经理",
        include_unassigned_candidates=True, filter_mode="strict",
    )[0] == "excluded"
