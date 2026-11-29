from company_bid.contract_orphan_routing import ContractOrphanRouter, appendix_only, appendix_without_resolver
from company_bid.extraction import extract_requirements
from company_bid.format_review import retain_unplaced_findings
from company_bid.planning import plan_bid

from test_readable_source_degradation import auto_context
from test_source_selected_citations import block, fixture, live_candidate, selected


def routing_source(directive):
    blocks, units, zones = {}, {}, []

    def line(key, text, *, src="T", page=1, kind="paragraph", origin="native", **fields):
        unit = f"{src}-{page}"
        units.setdefault(unit, {"coverage": {"status": "read"}})
        blocks[key] = {"block_id": key, "text": text, "source_id": src, "unit_id": unit, "page": page,
                       "kind": kind, "origin": origin, "ordinal": len(blocks), "locator": f"page[{page}]/{key}", **fields}

    def zone(first, last, role):
        zones.append({"zone_id": first, "start_block_id": first, "end_block_id": last, "zone_role": role})

    line("D", directive)
    line("SIGN", "7 投标承诺书")
    line("SIG_FIELD", "响应人（盖章）：")
    zone("D", "SIG_FIELD", "response_format_section")
    line("C", "第四章 合同条款", page=2)
    line("CH", "第一条 履行安排", page=2)
    line("C1", "1.1 如采购方书面提出调整，则按以下方式另行约定：", page=2)
    line("C1A", "（1）甲方指定负责人：___。", page=2)
    line("F", "7", page=2, origin="ocr")
    line("C1B", "（2）乙方按双方协商结果办理。", page=3, origin="ocr")
    line("C2", "1.2 支付期限为签约后 7 天。", page=3)
    line("CO", "1.3 其他：___", page=3)
    zone("C", "CO", "contract_terms")
    line("A", "附件一：项目组人员表", page=4)
    line("AT", "7\t", page=4, kind="table", rows=[["7", ""]])
    zone("A", "AT", "contract_annex")
    line("OTHER", "合同附件一：项目组人员表", src="OTHER", page=1)
    line("OTHERT", "人员一栏：___", src="OTHER", page=1)
    zone("OTHER", "OTHERT", "contract_annex")
    return {"required_reading_complete": True, "document_zones": zones}, blocks, units


def test_contract_clause_context_preserves_cross_page_options_and_numeric_role():
    document, blocks, units = routing_source("投标文件如对合同条款有异议，须提交商务偏离表。")
    router = ContractOrphanRouter(document, blocks, units, [], [], {})
    route = router.decision("C1A")
    assert route == router.decision("C1B")
    assert route["source_block_ids"] == ["C1", "C1A", "C1B"]
    assert route["parent_block_ids"] == ["C", "CH"]
    assert route["next_boundary_block_id"] == "C2"
    assert appendix_only(route)
    assert router.decision("F")["reason"] == "contract_numeric_layout_pending"
    assert router.decision("AT")["reason"] == "contract_review_only"
    assert router.decision("SIG_FIELD") is None


def test_independent_audit_keeps_contract_scope_and_only_protects_current_bid_directive():
    document, blocks, units = routing_source("响应文件包括投标承诺书。")
    document["document_zones"][1]["is_high_risk_audit_scope"] = True
    # The next clause cites a bid document only after contract signing.
    blocks["C2"]["text"] = "1.2 投标人须随本次响应文件提交加盖印章的保函。"
    blocks["CO"]["text"] = "1.3 乙方须在合同签订后提交投标文件副本归档。"
    router = ContractOrphanRouter(document, blocks, units, [], [], {})
    ordinary = router.decision("C1A")
    assert ordinary["independent_audit_scope"] and ordinary["source_role"] == "numbered_clause"
    assert appendix_only(ordinary) and not appendix_without_resolver(ordinary)
    assert ordinary["parent_block_ids"] == ["C", "CH"] and ordinary["next_boundary"]["block_id"] == "C2"
    assert router.decision("C2")["response_evidence"]["direct_bid_use_within_contract"][0]["block_id"] == "C2"
    assert not appendix_only(router.decision("C2"))
    assert appendix_only(router.decision("CO")) and not router.decision("CO")["response_evidence"]


def test_invalid_article_chain_retains_excerpt_without_manufacturing_parent():
    document, blocks, units = routing_source("响应文件包括投标承诺书。")
    blocks["C2"]["text"] = "2.1 权属归属方式：由当事人选择。"
    router = ContractOrphanRouter(document, blocks, units, [], [], {})
    assert router.decision("C1A")["next_boundary"]["block_id"] == "C2"
    pending = router.decision("C2")
    assert pending["reason"] == "contract_clause_parent_pending" and appendix_only(pending)
    assert pending["parent_block_ids"] == ["C"] and pending["source_block_ids"] == ["C2"]
    assert "CH" not in router.decision("CO")["parent_block_ids"]


def test_structural_conflict_requires_manual_review_unless_prescribed_format_is_proven():
    document, blocks, units = routing_source("响应文件包括投标承诺书。")
    document["structural_findings"] = [{"block_ids": ["AT"]}]
    router = ContractOrphanRouter(document, blocks, units, [], [], {})
    pending = router.decision("AT")
    assert pending["reason"] == "contract_response_scope_pending" and appendix_only(pending)
    assert pending["response_evidence"]["document_map_role_conflict"][0]["locator"] == "page[4]/AT"
    formats = [{"citation": {"block_id": "A"}, "content_block_ids": ["AT"]}]
    router = ContractOrphanRouter(document, blocks, units, [], formats, {})
    protected = router.decision("AT")
    assert not appendix_only(protected) and "planned_response_format" in protected["response_evidence"]


def test_named_annex_and_whole_contract_have_separate_cross_chapter_evidence():
    document, blocks, units = routing_source("响应文件须提交盖章的附件一：项目组人员表。")
    router = ContractOrphanRouter(document, blocks, units, [], [], {})
    route = router.decision("AT")
    assert not appendix_only(route)
    assert route["response_evidence"]["named_annex_submission"][0]["block_id"] == "D"
    assert appendix_only(router.decision("C1A"))
    assert appendix_only(router.decision("OTHERT"))

    blocks["D"]["text"] = "随响应文件一并提交拟签订的合同，并逐页签章。"
    router = ContractOrphanRouter(document, blocks, units, [], [], {})
    assert not appendix_only(router.decision("C1A"))
    assert router.decision("C1A")["response_evidence"]["contract_submission_or_signing"][0]["locator"] == "page[1]/D"
    assert not appendix_only(router.decision("AT"))
    assert appendix_only(router.decision("OTHERT"))

    blocks["D"]["text"] = "代理人可代为签署、澄清、修改及递交响应文件、签订合同和处理有关事宜。"
    router = ContractOrphanRouter(document, blocks, units, [], [], {})
    assert appendix_only(router.decision("C1A"))


def test_conflicted_format_independent_requirement_and_reading_are_kept_pending():
    document, blocks, units = routing_source("响应文件包括投标承诺书。")
    formats = [{"citation": {"block_id": "A"}, "content_block_ids": ["AT"]}]
    reqs = [{"citations": [{"block_id": "C2"}], "response_mode": "writing", "category": "technical"}]
    router = ContractOrphanRouter(document, blocks, units, reqs, formats, {})
    for key, reason in [("AT", "planned_response_format"), ("C2", "existing_independent_response")]:
        assert router.decision(key)["response_evidence"][reason]
    assert appendix_only(router.decision("CO"))
    blocks["C1B"]["read_disposition"] = "needs_human_source_check"
    router = ContractOrphanRouter(document, blocks, units, reqs, formats, {})
    assert router.decision("C1A")["reason"] == "contract_reading_or_scope_pending"
    blocks["C"]["text"] = "第四章 项目技术要求"
    router = ContractOrphanRouter(document, blocks, units, reqs, formats, {})
    assert router.decision("C1A")["reason"] == "contract_reading_or_scope_pending"
    assert router.decision("C1A")["parent_block_ids"] == ["C"]


def test_multiple_bid_directives_keep_all_locations_and_require_adjacency():
    document, blocks, units = routing_source("随投标文件提交本合同。")
    blocks["SIG_FIELD"]["text"] = "响应文件须包含逐页签章的合同文本。"
    router = ContractOrphanRouter(document, blocks, units, [], [], {})
    assert [row["block_id"] for row in router.decision("C1A")["response_evidence"]["contract_submission_or_signing"]] == ["D", "SIG_FIELD"]

    blocks["D"]["text"] = "随投标文件提交："
    blocks["SIG_FIELD"]["text"] = "拟签订的合同"
    document["document_zones"][0].update(end_block_id="D")
    document["document_zones"].insert(1, {"zone_id": "F1", "start_block_id": "SIG_FIELD",
        "end_block_id": "SIG_FIELD", "zone_role": "response_format_section"})
    router = ContractOrphanRouter(document, blocks, units, [], [], {})
    assert appendix_only(router.decision("C1A"))


def test_mixed_finding_keeps_the_response_side_and_independent_requirements():
    row = {"reason": "unresolved_source_review", "requirement_refs": [], "source_block_ids": ["SIG_FIELD", "C1A"],
           "locations": [{"block_id": "SIG_FIELD", "text": "（盖章）"}, {"block_id": "C1A", "text": "合同空栏"}]}
    only_response, independently_required = retain_unplaced_findings([row, {**row, "requirement_refs": ["R-A"]}], {"C1A"})
    assert only_response["source_block_ids"] == ["SIG_FIELD"]
    assert only_response["quote"] == "（盖章）"
    assert independently_required["source_block_ids"] == ["SIG_FIELD", "C1A"]


def test_default_n3_places_contract_orphan_in_appendix_without_a_bid_marker(tmp_path):
    manifest, parsed = fixture(tmp_path)
    original = block(parsed, "T1", "递交前应核对投标文件份数。", origin="native")
    block(parsed, "H", "第四章 合同条款", origin="native")
    block(parsed, "A", "第一条 履行安排", origin="native")
    block(parsed, "C", "1.1 合同履行时适用双方书面同意的安排：", origin="native")
    orphan = block(parsed, "U", "甲方提供的文件：___。", origin="native")
    block(parsed, "E", "1.2 乙方按本章办理。", origin="native")

    def call(ctx, task, unit, payload, validate):
        keys = {row["block_id"] for row in payload["window"]["blocks"]}
        result = live_candidate(payload, selected(original))
        if "T1" not in keys:
            result["requirements"] = []
        else:
            result["requirements"][0].update(category="procedure", response_mode="procedure")
        if "U" in keys:
            result["unresolved_block_ids"] = ["U"]
        return validate(result)

    context = auto_context()
    extracted = extract_requirements(context, parsed, manifest, call, {})
    plan = plan_bid(context, extracted, parsed, manifest, None, {})
    route, = context.captures["n3-contract-orphan-routing"]["routes"]
    assert route["orphan_block_ids"] == ["U"]
    rid = route["requirement_id"]
    section = next(row for row in plan["sections"] if rid in row["requirement_refs"])
    assert section["document_role"] == "review" and not section["render_body"]
    assert section["title"].startswith("合同原文")
    assert not any(rid in issue["requirement_refs"] for issue in plan["issues"])
    action = next(row for row in plan["review_actions"] if rid in row["requirement_refs"])
    assert orphan["text"] in action["source_requirement"] and "双方书面同意的安排" in action["source_requirement"]
    assert not any("U" in row.get("source_block_ids", []) for row in context.captures["n3-planning-report"]["format_review_findings"])
