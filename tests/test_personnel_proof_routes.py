from copy import deepcopy

from company_bid.material_matching import material_candidate_report
from company_bid.personnel_proof_routes import build_personnel_proof_routes


LOWER = "项目负责人具有AMPP（原NACE）阴极保护认证体系中CP1级证书或中国阴极保护协会CPL1级证书得2分；"
HIGHER = "具有AMPP（原NACE）阴极保\n护认证体系中CP2级证书或中国阴极保护协会CPL2级及以上证书得3\n分，满分3分；"
TECHNICAL = "配备1名具有中级及以上职称证书的技术负责人得1分，每多配备1名满足上述要求的技术负责人加1分，满分2分。"
ROSTER = "需列明项目组全部成员信息，后附人员证书（无需重复）。"
SUPPLEMENT = {"source_id": "MANUAL", "sha256": "0" * 64, "kind": "manual_input", "provenance": "manual_input"}
REQS = [
    {"requirement_id": "R-SCORE", "category": "technical", "response_mode": "attachment"},
    {"requirement_id": "R-ROSTER", "category": "fixed_table", "response_mode": "table"},
]


def item(identity, text, *, subject="项目负责人", kind="staff_score", req="R-SCORE", section="人员配置评分"):
    return {
        "item_id": identity, "kind": kind, "subject": subject, "text": text, "section": section,
        "condition": "逐页核对扫描件", "condition_refs": ["C-" + identity],
        "requirement_ids": [req], "source_refs": ["F-" + identity],
    }


def roster(text=ROSTER):
    return item("roster", text, subject="项目人员", kind="qualification_note",
                req="R-ROSTER", section="项目人员明细表及资质证书")


def direct(identity, title, sha):
    source_id = "S-" + identity
    path = identity + ".png"
    return ({"source_id": source_id, "sha256": sha, "kind": "attachment", "path": path},
            {"attachment_id": identity, "title": title, "source_refs": [source_id],
             "sha256": sha, "path": path})


def manifest(*proofs, facts=()):
    return {"sources": [SUPPLEMENT, *(source for source, _ in proofs)],
            "attachments": [attachment for _, attachment in proofs],
            "source_roles": {"MANUAL": "project_supplement"},
            "facts": [{"fact_id": str(index), "label": label, "value": value,
                       "source_refs": [ref]} for index, (label, value, ref) in enumerate(facts)],
            "material_records": [], "evidence_selections": []}


def routes(items, frozen, *, project_people=None, material_report=None):
    if material_report is None:
        material_report = material_candidate_report(
            [], frozen["material_records"], attachments=frozen["attachments"], sources=frozen["sources"],
            evidence_selections=frozen["evidence_selections"],
        )
    return {row["item_id"]: row for row in build_personnel_proof_routes(
        items, REQS, material_report, frozen, project_people=project_people,
    )}


def test_source_rows_route_independent_points_alternatives_and_roster_without_staff():
    active = [
        item("lower", LOWER), item("higher", HIGHER), item("technical", TECHNICAL, subject="技术负责人"),
        item("listed", "现场工作人员须在项目组成员表中逐人列明。", subject="现场工作人员"), roster(),
    ]
    result = routes(active, manifest(direct("P", "张三CP2级证书", "a" * 64)))
    assert list(result) == ["lower", "higher", "technical", "roster"]
    assert all(row["status"] == "pending" and row["candidates"] == [] for row in result.values())
    assert result["lower"]["certificate_operator"] == result["higher"]["certificate_operator"] == "or"
    assert result["lower"]["score_terms"] == ["得2分"]
    assert result["higher"]["score_terms"] == ["得3分", "满分3分"]
    assert result["technical"]["score_terms"] == ["得1分", "加1分", "满分2分"]
    assert result["higher"]["source_refs"] == ["F-higher"]
    assert result["higher"]["condition_refs"] == ["C-higher"]
    assert result["higher"]["source_text"] == HIGHER
    assert result["higher"]["certificate_options"] == [
        {"family": "CP", "level": "2", "comparison": "exact", "label": "CP2级证书"},
        {"family": "CPL", "level": "2", "comparison": "at_least", "label": "CPL2级及以上证书"},
    ]
    assert "CP2级证书或CPL2级及以上证书" in result["higher"]["title"]
    assert "得3分、满分3分" in result["higher"]["action"]
    assert "只附一次" in result["roster"]["action"]
    assert result["roster"]["requirement_ids"] == ["R-ROSTER"]
    assert "张三" not in str(result)


def test_score_checks_only_eligible_level_and_person_and_reuses_roster_original():
    frozen = manifest(
        direct("A-low", "张三CP1级证书", "a" * 64),
        direct("B-higher", "张三CP2级证书", "b" * 64),
        direct("C-duplicate", "CP2级证书（张三）", "b" * 64),
        direct("D-cpl3", "张三CPL3级证书", "c" * 64),
        direct("E-cp3", "张三CP3级证书", "d" * 64),
        direct("F-wrong", "李四CP2级证书", "e" * 64),
        direct("G-unrecognized", "张三CPL20级证书", "f" * 64),
        facts=[("本项目拟派项目负责人", "张三", "MANUAL"), ("本项目拟派项目组成员", "张三、李四", "MANUAL")],
    )
    result = routes([item("lower", LOWER), item("higher", HIGHER), roster()], frozen)
    assert result["lower"]["candidate_attachment_ids"] == ["A-low"]
    assert result["higher"]["candidate_attachment_ids"] == ["B-higher", "D-cpl3"]
    assert result["roster"]["candidate_attachment_ids"] == ["A-low", "B-higher", "D-cpl3", "E-cp3", "F-wrong"]
    higher = result["higher"]["candidates"]
    assert [candidate["person_name"] for candidate in higher] == ["张三", "张三"]
    assert higher[1]["matching_options"] == ["CPL2级及以上证书"]
    assert higher[1]["person_source_refs"] == ["MANUAL"]
    assert higher[0]["original_key"] == result["roster"]["candidates"][1]["original_key"]
    assert result["higher"]["qualification_result"] == result["higher"]["scoring_result"] == "not_determined"


def test_foreign_role_and_historical_fact_do_not_appraise_current_manager():
    frozen = manifest(
        direct("A", "张三CP2级证书", "a" * 64), direct("B", "李四CP2级证书", "b" * 64),
        facts=[("本项目拟派项目负责人", "张三", "S-A"), ("本项目拟派技术负责人", "李四", "MANUAL")],
    )
    result = routes([item("higher", HIGHER)], frozen)
    assert result["higher"]["candidates"] == []
    assert "请先确认" in result["higher"]["action"]
    current = routes([item("higher", HIGHER)], frozen, project_people={"personnel_scoring_manager": {"张三": ["MANUAL"]}})
    assert current["higher"]["candidate_attachment_ids"] == ["A"]
    unauthenticated = routes([item("higher", HIGHER)], frozen,
                             project_people={"personnel_scoring_manager": {"张三": ["S-A"]}})
    assert unauthenticated["higher"]["candidate_attachment_ids"] == []


def test_named_missing_and_mixed_certificates_remain_pending_individually():
    mixed = "项目负责人具有CP2级证书或CPL2级及以上证书且须提供一级注册建造师证书得4分，未提供者不得分。"
    frozen = manifest(direct("A", "张三CP2级证书", "a" * 64))
    result = routes([item("mixed", mixed), roster()], frozen,
                    project_people={"personnel_scoring_manager": {"张三": ["MANUAL"]},
                                    "personnel_roster": {"张三": ["MANUAL"], "李四": ["MANUAL"]}})
    assert result["mixed"]["certificate_operator"] == "mixed_or_unresolved"
    assert result["mixed"]["candidate_attachment_ids"] == ["A"]
    assert result["mixed"]["candidates"][0]["matching_options"] == ["CP2级证书"]
    assert result["mixed"]["scoring_result"] == "not_determined"
    assert "替代关系" in result["mixed"]["action"]
    assert "李四" in result["roster"]["action"] and "暂未定位" in result["roster"]["action"]


def test_unknown_ranking_in_named_family_retains_original_terms_without_guess():
    text = "项目负责人须提供二级及以上注册建造师证书方可得3分。"
    frozen = manifest(direct("A", "张三一级注册建造师证书", "a" * 64))
    result = routes([item("named", text)], frozen, project_people={"personnel_scoring_manager": {"张三": ["MANUAL"]}})
    row = result["named"]
    assert row["certificate_options"] == [{"family": "建造师证书", "level": "二级", "comparison": "requires_review",
                                           "label": "二级及以上注册建造师证书"}]
    assert row["candidate_attachment_ids"] == [] and row["status"] == "pending"
    assert "等级顺序" in row["action"]


def test_incomplete_unbound_negative_and_ambiguous_person_are_excluded():
    frozen = manifest(direct("A", "张三CP2级证书", "a" * 64), direct("B", "李四CP2级证书", "a" * 64))
    report = material_candidate_report([], [], attachments=frozen["attachments"], sources=frozen["sources"],
                                       evidence_selections=[])
    named = {"personnel_scoring_manager": {"张三": ["MANUAL"]},
             "personnel_roster": {"李四": ["MANUAL"], "张三": ["MANUAL"]}}
    result = routes([item("higher", HIGHER), roster(), roster("无需提供任何人员证书。"),
                     roster("仅填报项目组全员名单。无需重复提供人员证书。")], frozen,
                    project_people=named, material_report=report)
    assert list(result) == ["higher", "roster"]
    assert result["roster"]["candidates"] == [] and result["higher"]["candidates"] == []
    changed = deepcopy(frozen)
    changed["attachments"][0]["path"] = "separate-file.png"
    result = routes([item("higher", HIGHER)], changed, project_people=named, material_report=report)
    assert result["higher"]["candidates"] == []
    result = routes([item("higher", HIGHER)], frozen,
                    project_people={"personnel_scoring_manager": {"张三": ["MANUAL"], "李四": ["MANUAL"]}},
                    material_report=report)
    assert result["higher"]["candidates"] == []


def test_current_scoped_answer_supersedes_conflicting_registration_for_that_role_only():
    frozen = manifest(
        direct("A", "张三CP2级证书", "a" * 64),
        direct("B", "李四CP2级证书", "b" * 64),
        direct("C", "王五CP2级证书", "c" * 64),
        facts=[("本项目拟派项目负责人", "张三", "MANUAL")],
    )
    result = routes([item("higher", HIGHER, subject="项目经理"), roster()], frozen,
                    project_people={"personnel_scoring_manager": {"李四": ["MANUAL"]},
                                    "personnel_qualification_manager": {"王五": ["MANUAL"]}})
    assert result["higher"]["candidate_attachment_ids"] == ["B"]
    assert result["higher"]["personnel_scope_conflicts"] == {"项目负责人": "latest_answer_differs"}
    assert "本次补录与冻结登记不同" in result["higher"]["action"]
    assert result["roster"]["candidate_attachment_ids"] == ["B", "C"]
    assert "其余成员" in result["roster"]["action"]


def test_conflicting_levels_on_same_asset_and_tender_role_do_not_yield_candidates():
    frozen = manifest(
        direct("A", "张三CP2级证书", "a" * 64),
        direct("B", "张三CP1级证书", "a" * 64),
        direct("T", "张三CP2级证书", "b" * 64),
        facts=[("本项目拟派项目负责人", "张三", "MANUAL")],
    )
    frozen["source_roles"]["S-T"] = "tender"
    result = routes([item("lower", LOWER), item("higher", HIGHER), roster()], frozen)
    assert all(row["candidate_attachment_ids"] == [] for row in result.values())


def test_same_original_with_other_holder_label_is_withheld_even_if_other_holder_is_not_proposed():
    frozen = manifest(
        direct("A", "张三CP2级证书", "a" * 64),
        direct("B", "CP2级证书（李四）", "a" * 64),
        facts=[("本项目拟派项目负责人", "张三", "MANUAL")],
    )
    result = routes([item("higher", HIGHER), roster()], frozen)
    assert all(row["candidate_attachment_ids"] == [] for row in result.values())


def test_middle_title_minimum_matches_documented_senior_titles_only():
    frozen = manifest(
        direct("A", "李四高级工程师证书", "a" * 64),
        direct("B", "李四初级职称证书", "b" * 64),
        direct("C", "张三正高级职称证书", "c" * 64),
    )
    result = routes([item("technical", TECHNICAL, subject="项目技术负责人")], frozen,
                    project_people={"personnel_scoring_technical_lead": {"李四": ["MANUAL"]}})
    assert result["technical"]["candidate_attachment_ids"] == ["A"]


def test_incomplete_short_alternative_does_not_claim_single_option_and_strict_minimum_needs_review():
    frozen = manifest(direct("A", "张三CP2级证书", "a" * 64))
    result = routes([item("shared", "项目负责人具有CP1或CPL2及以上证书得3分。"),
                     item("strict", "项目负责人须提供高于CP2级证书的相关材料得3分。")], frozen,
                    project_people={"personnel_scoring_manager": {"张三": ["MANUAL"]}})
    assert result["shared"]["certificate_operator"] == "mixed_or_unresolved"
    assert result["shared"]["certificate_options"][0]["label"] == "CPL2及以上证书"
    assert result["strict"]["certificate_options"][0]["comparison"] == "requires_review"
    assert result["strict"]["candidate_attachment_ids"] == []


def value(text):
    return {"value": text, "status": "declared" if text else "missing"}


def test_linked_selected_historical_package_reuses_declared_level_as_review_lead():
    source = {"source_id": "BID", "sha256": "2" * 64, "kind": "company_material", "path": "bid.pdf"}
    proof = {"attachment_id": "PROOF", "title": "张三", "source_refs": ["BID"], "sha256": "3" * 64,
             "path": "select.png", "bundle_id": "SEL"}
    frozen = manifest((source, proof))
    frozen["evidence_selections"] = [{"selection_id": "SEL", "source_id": "BID", "source_sha256": "2" * 64,
                                      "title": "张三", "format": "pdf_pages", "pages": [21], "package_parts": []}]
    refs = [{"source_id": "BID", "source_sha256": "2" * 64, "block_id": "B", "locator": "table[1]"}]
    declarations = [
        {"declaration_id": "LOW", "status": "usable_provisional", "certificate_name": value("CP1级证书"),
         "level": value("一级"), "citations": refs},
        {"declaration_id": "HIGH", "status": "usable_provisional", "certificate_name": value("阴极保护证书"),
         "level": value("CPL3"), "citations": refs},
        {"declaration_id": "CONFLICT", "status": "usable_provisional", "certificate_name": value("CP2级证书"),
         "level": value("1级"), "citations": refs},
        {"declaration_id": "NO-LINEAGE", "status": "usable_provisional", "certificate_name": value("CP2级证书"),
         "level": value(""), "citations": [{"source_sha256": "3" * 64}]},
    ]
    frozen["material_records"] = [{"record_id": "PERSON-1", "kind": "personnel_declaration",
                                   "status": "usable_provisional", "citations": refs,
                                   "fields": {"name": value("张三"), "certificate_declarations": declarations}}]
    result = routes([item("lower", LOWER), item("higher", HIGHER), roster()], frozen,
                    project_people={"personnel_scoring_manager": {"张三": ["MANUAL"]}})
    assert result["lower"]["candidate_attachment_ids"] == result["higher"]["candidate_attachment_ids"] == ["PROOF"]
    high = result["higher"]["candidates"][0]
    assert high["declaration_id"] == "HIGH" and high["person_name"] == "张三"
    assert high["origin"]["pages"] == [21] and high["declaration_refs"] == refs
    assert high["review_status"] == "pending_original_check"
    assert [candidate["declaration_id"] for candidate in result["roster"]["candidates"]] == ["LOW", "HIGH"]
