"""Shared material decisions must control the actual N3 attachment output."""
import copy
import json

import pytest

from company_bid.planning import _material_match_report, plan_bid
from company_bid.runtime import Executor, NodeSpec
from test_batch2_depth_and_materials import inventory
from test_planning import Context, add_unit, cite, extract, fixture, no_call, requirement, response


def proof_case(tmp_path, text, title, *, description="合成证明包", organize=False):
    manifest, parsed = fixture(tmp_path)
    block = add_unit(parsed, "U1", text)
    manifest["attachments"] = [{"attachment_id": "PROOF", "section_id": "unassigned", "title": title,
        "description": description, "path": str(tmp_path / "proof.png"), "sha256": "c" * 64,
        "source_refs": ["company"], "requirement_refs": ["unassigned"], "synthetic": True}]
    ctx = Context()
    extracted = extract(ctx, parsed, manifest, lambda p: response(p, [requirement(block,
                        category="qualification", mode="attachment")]))
    before = copy.deepcopy((extracted, parsed, manifest))
    output = plan_bid(ctx, extracted, parsed, manifest, no_call, {"organize_response": organize})
    assert (extracted, parsed, manifest) == before
    return output, ctx


@pytest.mark.parametrize("organize", [False, True])
@pytest.mark.parametrize("text,title", [
    ("须提供安许证。", "7.1 安全生产许可证复印件"),
    ("须提供有效的质量管理体系认证证书。", "质量管理体系认证证书"),
    ("须提供工商营业执照。", "营业执照"),
    ("须提供高企证书。", "高新技术企业资质"),
])
def test_synonym_match_reaches_real_planning_without_model(tmp_path, text, title, organize):
    output, ctx = proof_case(tmp_path, text, title, organize=organize)
    assert [a["attachment_id"] for a in output["attachments"]] == ["PROOF"]
    assert any("适用" in i["title"] for i in output["issues"])
    report = ctx.captures["n3-material-matching"]
    assert report["assembly_candidates"][0]["qualification_result"] == "not_determined"
    assert len(report["checkpoint_units"]) == 1
    assert ctx.captures["n3-planning-report"]["attachments"][0]["matching_policy"]["rule"] == "unified_source_bound_material_match"


def test_compound_scoring_reaches_only_matching_selected_images(tmp_path):
    text = ("技术评分：持有中国腐蚀控制设计资格证书得分。"
            "持有中国腐蚀控制贰级资质证书得分。"
            "持有质量管理体系认证证书得分、职业健康安全管理体\n系证证书得分，"
            "环境管理体系证书证证书得分；上述证书均须在有效期内。")
    manifest, parsed = fixture(tmp_path)
    block = add_unit(parsed, "U1", text)
    form = add_unit(parsed, "U2", "企业资质情况")
    fixed = add_unit(parsed, "U3", "此处附相应证书复印件。")
    labels = {"DESIGN": "中国腐蚀控制设计资格证书", "CORROSION": "中国腐蚀控制资质证书",
              "QUALITY": "质量管理体系认证证书", "HEALTH": "职业健康安全管理体系认证证书",
              "ENV": "环境管理体系认证证书", "OTHER": "安全生产许可证",
              "APPLICATION": "环境管理体系认证证书申请说明"}
    source = next(item for item in manifest["sources"] if item["source_id"] == "company")
    manifest["attachments"] = [{"attachment_id": group, "bundle_id": group, "section_id": "unassigned",
        "title": title, "description": "合成证明包", "path": str(tmp_path / f"{group}.png"), "sha256": "c" * 64,
        "source_refs": ["company"], "requirement_refs": ["unassigned"], "synthetic": True,
        "page_index": 1, "page_count": 1} for group, title in labels.items()]
    manifest["evidence_selections"] = [{"selection_id": group, "title": title, "source_id": "company",
        "source_sha256": source["sha256"], "format": "docx_images", "pages": [],
        "package_parts": [f"word/media/{group}.png"]} for group, title in labels.items()]
    ctx = Context()
    extracted = extract(ctx, parsed, manifest, lambda p: response(p, [
        requirement(block, category="commercial", mode="factual_response",
                    format_status="prescribed", format_title=form["text"])],
        [{"title": form["text"], "level": 1, "citation": cite(form),
          "content_block_ids": [fixed["block_id"]], "requirement_indices": [0]}]))
    output = plan_bid(ctx, extracted, parsed, manifest, no_call, {"organize_response": True})

    rid = next(item["requirement_id"] for item in output["requirements"] if item["text"] == text)
    assert {a["attachment_id"] for a in output["attachments"] if rid in a["requirement_refs"]} == {
        "DESIGN", "CORROSION", "QUALITY", "HEALTH", "ENV"}
    report = ctx.captures["n3-material-matching"]
    query = next(row for row in report["proof_queries"] if row["requirement_id"] == rid)
    assert query["request"]["original_text"] == text
    assert query["request"]["conditions"]["validation"] == "pending_original_evidence"
    assert query["request"]["conditions"]["dates_levels_and_standards"] == ["贰级", "有效期"]
    assert query["request"]["alternatives_operator"] == "and"
    assert query["read_scope_status"] == "incomplete"
    assert query["excluded_group_ids"] == ["APPLICATION"]
    by_group = {row["group_id"]: row for row in report["assembly_candidates"] if row["requirement_id"] == rid}
    assert set(by_group) == {"DESIGN", "CORROSION", "QUALITY", "HEALTH", "ENV"}
    for group, candidate in by_group.items():
        assert candidate["attachment_ids"] == [group]
        assert candidate["basis"]["origin"]["package_parts"] == [f"word/media/{group}.png"]
        assert candidate["qualification_result"] == "not_determined"
        assert candidate["project_assignment"] == "not_made"
    env, = [row for row in query["candidate_evaluations"] if row["group_id"] == "ENV"]
    assert env["read_text_hits"] == []
    assert any(rid in issue["requirement_refs"] and issue["title"] == "已附证明的适用条件仍待核对"
               for issue in output["issues"])


@pytest.mark.parametrize("organize", [False, True])
@pytest.mark.parametrize("certificate_clause,expected_names", [
    ("提供有效的质量管理体系认证证书。", {"质量管理体系认证证书"}),
    ("适用的管理体系认证按有效证明评分。", set()),
    ("持有质量管理体系认证证书、环境管理体系认证证书或职业健康安全管理体系认证证书，按相应条件得分。",
     {"质量管理体系认证证书", "环境管理体系认证证书", "职业健康安全管理体系认证证书"}),
])
def test_certificate_chapter_withholds_mixed_score_performance_without_losing_its_proper_route(
        tmp_path, organize, certificate_clause, expected_names):
    manifest, parsed = fixture(tmp_path)
    mixed = add_unit(parsed, "U1", "评分要求\n企业业绩：提供类似项目的合同；\n企业管理体系认证：" + certificate_clause)
    certificates = add_unit(parsed, "U2", "2.4 企业管理体系认证")
    certificate_proof = add_unit(parsed, "U3", "须提供有效的质量管理体系认证证书。")
    performance = add_unit(parsed, "U4", "2.5 同类项目业绩情况一览表")
    performance_proof = add_unit(parsed, "U5", "业绩材料：提供类似项目合同主要页。")
    proofs = inventory(tmp_path, [
        ("SYSTEM", "qualification_certificate", "质量管理体系认证证书", "证书名称：ISO 9001", ["证书"]),
        ("PAST", "performance_contract", "设备巡检合同", "", ["合同首页", "签署页"]),
    ])
    manifest["sources"].extend({**source, "synthetic": True, "provenance": "synthetic"} for source in proofs["sources"])
    manifest["source_roles"].update({source["source_id"]: "company_material" for source in proofs["sources"]})
    manifest["attachments"] = [{**item, "synthetic": True} for item in proofs["attachments"]]
    ctx = Context()
    extracted = extract(ctx, parsed, manifest, lambda payload: response(payload, [
        requirement(mixed, category="commercial", mode="attachment", format_status="prescribed", format_title=certificates["text"]),
        requirement(certificate_proof, category="commercial", mode="attachment", format_status="prescribed", format_title=certificates["text"]),
        requirement(performance_proof, category="commercial", mode="attachment", format_status="prescribed", format_title=performance["text"])], [
        {"title": certificates["text"], "level": 1, "citation": cite(certificates),
         "content_block_ids": [certificate_proof["block_id"]], "requirement_indices": [0, 1]},
        {"title": performance["text"], "level": 1, "citation": cite(performance),
         "content_block_ids": [performance_proof["block_id"]], "requirement_indices": [2]}]))
    output = plan_bid(ctx, extracted, parsed, manifest, no_call, {"organize_response": organize})

    requirement_ids = {record["text"]: record["requirement_id"] for record in output["requirements"]}
    mixed_id = requirement_ids[mixed["text"]]
    section_ids = {section["title"]: section["section_id"] for section in output["sections"]}
    cert_section = section_ids[certificates["text"]]
    performance_section = section_ids[performance["text"]]
    assert {item["attachment_id"]: item["section_id"] for item in output["attachments"]} == {
        "SYSTEM-1": cert_section, "PAST-1": performance_section, "PAST-2": performance_section}
    assert all(mixed_id not in item["requirement_refs"] for item in output["attachments"])
    warning, = [item for item in output["issues"] if item["section_id"] == cert_section and item["requirement_refs"] == [mixed_id]
                and item["severity"] == "warning" and "证明类别与本节不符" in item["title"]]
    certificate_names = ("质量管理体系认证证书", "环境管理体系认证证书", "职业健康安全管理体系认证证书")
    assert {label for label in certificate_names if label in warning["reason"]} == expected_names
    assert {label for label in certificate_names if label in warning["action"]} == expected_names
    assert "有效期" in warning["action"] and "评分材料按原评分条件" in warning["action"]
    assert "明确要求递交的证明" in warning["action"]
    if not expected_names:
        assert "按招标原文核对体系类别" in warning["action"]
    report = next(item for item in ctx.captures["n3-planning-report"]["attachments"] if item["requirement_id"] == mixed_id)
    withheld, = report["matching_policy"]["section_placement_review"]["withheld_groups"]
    assert report["matching_policy"]["section_placement_review"]["issue_id"] == warning["issue_id"]
    assert report["status"] == "placement_pending" and report["selected_ids"] == []
    assert withheld == {"group_id": "PAST", "proof_kind": "performance_contract",
                        "attachment_ids": ["PAST-1", "PAST-2"], "source_refs": ["source-PAST-1", "source-PAST-2"]}


@pytest.mark.parametrize("organize", [False, True])
@pytest.mark.parametrize("case", ["complete", "one_missing", "ambiguous", "changed_image", "joint_only",
                                   "one_named_only", "other_prescribed_owner"])
def test_optional_system_certificate_score_binds_candidates_without_mounting_unverified_dates(tmp_path, organize, case):
    manifest, parsed = fixture(tmp_path)
    scoring = ("证书处于有效期内的，每一个得 1 分。\n1.质量管理体系认证证书（ISO 9001）。\n"
               "2.环境管理体系认证证书（ISO 14001）。\n3.职业健康安全管理体系认证证书（ISO 45001）。")
    if case == "joint_only":
        scoring = "三证必须同时提交，齐全方可得3分。" + scoring
    if case == "one_named_only":
        scoring = "提供有效的质量管理体系认证证书，每一个得1分。"
    rows = [["评分项目", "评分因素", "评审内容", "分值"], ["商务评分", "企业业绩", "提供类似项目的合同。", "10"],
            ["", "企业管理体\n系认证（3分）", scoring, "3"]]
    mixed = add_unit(parsed, "U1", "", kind="table", origin="native", rows=rows,
                     column_widths=[1, 1, 4, 1], merges=[])
    if case == "other_prescribed_owner":
        qualification = add_unit(parsed, "UQ1", "1.7 质量管理体系认证证书")
        required = add_unit(parsed, "UQ2", "须在本资格证明栏粘贴质量管理体系认证证书。")
    heading = add_unit(parsed, "U2", "2.4 企业管理体系认证")
    instructions = add_unit(parsed, "U3", "请按本标评分标准提供对应材料。")
    entries = [("ISO-Q", "qualification_certificate", "ISO 9001 质量管理体系认证证书", "", ["证书"]),
               ("ISO-E", "qualification_certificate", "ISO 14001 环境管理体系认证证书", "", ["证书"]),
               ("ISO-H", "qualification_certificate", "ISO 45001 职业健康安全管理体系认证证书", "", ["证书"]),
               ("PAST", "performance_contract", "历史设备巡检合同", "", ["合同首页", "签署页"])]
    if case == "one_missing":
        entries.pop(1)
    if case == "ambiguous":
        entries.append(("ISO-E-2", "qualification_certificate", "环境管理体系认证证书", "", ["证书"]))
    proofs = inventory(tmp_path, entries)
    for item in proofs["attachments"]:
        if item["page_count"] == 1:
            item.pop("bundle_id")
    if case == "changed_image":
        (tmp_path / "ISO-E-1.png").write_bytes(b"changed after freezing")
    manifest["sources"].extend({**source, "synthetic": True, "provenance": "synthetic"} for source in proofs["sources"])
    manifest["source_roles"].update({source["source_id"]: "company_material" for source in proofs["sources"]})
    manifest["attachments"] = [{**item, "synthetic": True} for item in proofs["attachments"]]
    ctx = Context()
    requirements = [requirement(mixed, category="commercial", mode="attachment", format_status="prescribed", format_title=heading["text"])]
    formats = [{"title": heading["text"], "level": 1, "citation": cite(heading),
                "content_block_ids": [instructions["block_id"]], "requirement_indices": [0]}]
    if case == "other_prescribed_owner":
        requirements.append(requirement(required, category="qualification", mode="attachment", format_status="prescribed",
                                        format_title=qualification["text"]))
        formats.insert(0, {"title": qualification["text"], "level": 1, "citation": cite(qualification),
                           "content_block_ids": [required["block_id"]], "requirement_indices": [1]})
    extracted = extract(ctx, parsed, manifest, lambda payload: response(payload, requirements, formats))
    output = plan_bid(ctx, extracted, parsed, manifest, no_call, {"organize_response": organize})

    chapter = next(section for section in output["sections"] if section["title"] == heading["text"])
    policies = [item["matching_policy"] for item in ctx.captures["n3-planning-report"]["attachments"]]
    if case == "joint_only":
        assert all("system_certificate_score_review" not in policy for policy in policies)
        assert chapter["attachment_refs"] == []
        return
    assert chapter["attachment_refs"] == []
    review, = [policy["system_certificate_score_review"] for policy in policies if "system_certificate_score_review" in policy]
    assert review["source_row"]["row"] == 2 and review["source_row"]["column"] == 2
    assert review["score_status"] == "not_calculated" and review["eligibility_status"] == "not_determined"
    assert review["assembly_status"] == "candidate_only"
    if case == "one_named_only":
        assert len(review["items"]) == 1
    else:
        assert review["items"][1]["status"] == {"complete": "candidate_pending_dates_and_applicability", "one_missing": "not_located",
            "ambiguous": "ambiguous", "changed_image": "original_binding_pending",
            "other_prescribed_owner": "candidate_pending_dates_and_applicability"}[case]
    expected_candidates = {"complete": ["ISO-Q-1", "ISO-E-1", "ISO-H-1"], "one_named_only": ["ISO-Q-1"],
        "other_prescribed_owner": ["ISO-Q-1", "ISO-E-1", "ISO-H-1"]}.get(case, ["ISO-Q-1", "ISO-H-1"])
    assert [item["attachment_id"] for item in review["items"] if "attachment_id" in item] == expected_candidates
    issues = [item for item in output["issues"] if item["section_id"] == chapter["section_id"]]
    issue = next(item for item in issues if item["issue_id"] == review["issue_id"])
    assert issue["severity"] == "warning" and "评分按证书分别计算" in issue["reason"]
    assert all(field in issue["action"] for field in ("截止日", "本版签发日", "有效期"))
    assert not any(item["severity"] == "missing" for item in issues)
    if case == "other_prescribed_owner":
        prior = next(section for section in output["sections"] if section["title"] == qualification["text"])
        assert prior["attachment_refs"] == ["ISO-Q-1"]
    assert [item["attachment_id"] for item in output["attachments"]] == (["ISO-Q-1"] if case == "other_prescribed_owner" else [])


@pytest.mark.parametrize("organize", [False, True])
@pytest.mark.parametrize("title,description", [
    ("营业执照办理申请说明", "申请办理流程"),
    ("材料待补说明", "尚未提供营业执照"),
    ("安全生产许可证", "营业执照样本链接"),
])
def test_false_keyword_hit_never_reaches_attachment_output(tmp_path, title, description, organize):
    output, ctx = proof_case(tmp_path, "须提供营业执照。", title, description=description, organize=organize)
    assert output["attachments"] == []
    assert not ctx.captures["n3-material-matching"]["assembly_candidates"]
    assert any("未能唯一匹配" in issue["title"] for issue in output["issues"])


@pytest.mark.parametrize("organize", [False, True])
def test_negative_instruction_is_not_a_missing_material(tmp_path, organize):
    output, ctx = proof_case(tmp_path, "无需提供营业执照。", "营业执照", organize=organize)
    assert output["attachments"] == []
    assert not any("匹配" in issue["title"] or "内容待补" in issue["title"] for issue in output["issues"])
    assert ctx.captures["n3-planning-report"]["attachments"][0]["status"] == "not_required"


@pytest.mark.parametrize("organize", [False, True])
@pytest.mark.parametrize("include_safety", [False, True])
def test_complementary_and_proofs_are_not_competing_bundles(tmp_path, organize, include_safety):
    manifest, parsed = fixture(tmp_path)
    block = add_unit(parsed, "U1", "须提供营业执照及安许证。")
    titles = ["营业执照", "安全生产许可证"] if include_safety else ["营业执照"]
    manifest["attachments"] = [{"attachment_id": f"A{i}", "section_id": "unassigned", "title": title,
        "description": "合成证明包", "path": str(tmp_path / f"proof-{i}.png"), "sha256": "c" * 64,
        "source_refs": ["company"], "requirement_refs": ["unassigned"], "synthetic": True}
        for i, title in enumerate(titles)]
    ctx = Context()
    extracted = extract(ctx, parsed, manifest, lambda p: response(p, [requirement(block,
                        category="qualification", mode="attachment")]))
    output = plan_bid(ctx, extracted, parsed, manifest, no_call, {"organize_response": organize})
    assert {a["attachment_id"] for a in output["attachments"]} == {f"A{i}" for i in range(len(titles))}
    query = ctx.captures["n3-material-matching"]["proof_queries"][0]
    if include_safety:
        assert not query["missing_required_labels"]
        assert not any("未能唯一匹配" in issue["title"] for issue in output["issues"])
    else:
        assert "安全生产许可证" in query["missing_required_labels"]
        assert any("安全生产许可证" in issue["reason"] and issue["severity"] == "missing" for issue in output["issues"])


@pytest.mark.parametrize("organize", [False, True])
@pytest.mark.parametrize("damage,reason", [
    ("incomplete", "页码或页数不完整"),
    ("unbound", "未绑定完整冻结来源"),
])
def test_and_proof_with_unusable_candidate_keeps_specific_missing_issue(tmp_path, organize, damage, reason):
    manifest, parsed = fixture(tmp_path)
    block = add_unit(parsed, "U1", "须提供营业执照及安许证。")
    license_page = {"attachment_id": "BUS", "section_id": "unassigned", "title": "营业执照",
        "description": "合成证明包", "path": str(tmp_path / "license.png"), "sha256": "c" * 64,
        "source_refs": ["company"], "requirement_refs": ["unassigned"], "synthetic": True}
    safety_page = {**license_page, "attachment_id": "SAFE", "title": "安全生产许可证",
        "path": str(tmp_path / "safety.png"), "bundle_id": "SAFETY", "page_index": 1, "page_count": 1}
    if damage == "incomplete":
        safety_page["page_count"] = 2
    else:
        safety_page["source_refs"] = ["UNKNOWN_SOURCE"]
    manifest["attachments"] = [license_page, safety_page]
    ctx = Context()
    extracted = extract(ctx, parsed, manifest, lambda p: response(p, [requirement(block,
                        category="qualification", mode="attachment")]))
    output = plan_bid(ctx, extracted, parsed, manifest, no_call, {"organize_response": organize})
    assert [a["attachment_id"] for a in output["attachments"]] == ["BUS"]
    query, = ctx.captures["n3-material-matching"]["proof_queries"]
    assert query["assembly_selection"]["selection_status"] == "partial"
    # A found but unusable proof is distinct from no candidate in the library.
    assert query["missing_required_labels"] == []
    assert query["unavailable_required_labels"] == ["安全生产许可证"]
    assert ctx.captures["n3-planning-report"]["attachments"][0]["status"] == "partial"
    issue, = [i for i in output["issues"] if i["title"] == "本条证明材料尚未配齐"]
    assert issue["severity"] == "missing"
    assert "安全生产许可证" in issue["reason"] and reason in issue["reason"]


def test_match_query_checkpoint_survives_failure_and_process_restart(tmp_path, monkeypatch):
    import company_bid.material_matching as matching
    manifest, parsed = fixture(tmp_path)
    queries = [{"requirement_id": "R1", "response_mode": "attachment", "text": "须提供安许证。"},
               {"requirement_id": "R2", "response_mode": "attachment", "text": "须提供高企证书。"}]
    original = matching.material_candidate_report
    calls = []
    fail_second = True

    def flaky(requirements, *args, **kwargs):
        rid = requirements[0]["requirement_id"] if requirements else "index"
        calls.append(rid)
        if rid == "R2" and fail_second:
            raise RuntimeError("SYNTHETIC_TRANSIENT")
        return original(requirements, *args, **kwargs)

    monkeypatch.setattr(matching, "material_candidate_report", flaky)
    def handler(ctx, value):
        return _material_match_report(ctx, value["requirements"], manifest, parsed)
    nodes = [NodeSpec("N3", "matching-test-v1", handler)]
    first = Executor(tmp_path / "runtime", nodes, {})
    run = first.create_run({"requirements": queries})
    assert first.execute(run)["status"] == "failed"
    first_state = first.inspect(run)
    successful = {key: unit["output_hash"] for key, unit in first_state["nodes"][0]["units"].items()
                  if unit["status"] == "succeeded"}
    fail_second = False
    restarted = Executor(tmp_path / "runtime", nodes, {})
    resumed = restarted.resume(run)
    assert resumed["status"] == "succeeded"
    assert calls == ["index", "R1", "R2", "R2"]
    units = resumed["nodes"][0]["units"]
    assert all(units[key]["output_hash"] == value for key, value in successful.items())
    assert sorted(len(unit["attempts"]) for unit in units.values()) == [1, 1, 2]
    events = (tmp_path / "runtime" / "runs" / run / "events.jsonl").read_text(encoding="utf-8")
    assert "安许证" not in events and "高企证书" not in events
    assert any(json.loads(line)["event"] == "unit.checkpointed" for line in events.splitlines())
