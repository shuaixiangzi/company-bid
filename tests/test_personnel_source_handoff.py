"""Offline N2 selections through N3, the review form and the answered child."""
from copy import deepcopy
from hashlib import sha256

import pytest
from docx import Document

from company_bid.extraction import _index, extract_requirements
from company_bid.personnel_source_handoff import build_personnel_source_items, register_personnel_proof_issues
from company_bid.planning import plan_bid
from company_bid.pipeline import build_executor
from company_bid.project_review import ProjectReviewExecutor, review_form, review_summary, submit_answers
from company_bid.runtime import NodeSpec
from test_project_personnel_roles import MANAGER, SCORING
from test_source_selected_citations import Context, block, fixture, live_candidate, no_call, selected


def source_case(tmp_path):
    manifest, parsed = fixture(tmp_path)
    parsed["documents"][0]["format"] = "pdf"
    clause = "拟派项目经理与安全总监均须为本单位员工，提供劳动合同或社保证明。"
    block(parsed, "heading", "3. 投标人资格要求", page=4, origin="native")
    duty = block(parsed, "qual", "3.1 " + clause, page=4, origin="native")
    block(parsed, "end", "4. 招标文件的获取", page=4, origin="native")
    score = block(parsed, "scores", "", page=6, kind="table", origin="native", rows=[
        ["评审因素", "评分标准", "分值"], SCORING.split("\t")])
    score["locator"] = "pdf/page[6]/table[0]"
    source_bytes = (clause + "\n" + SCORING).encode()
    (tmp_path / "source.txt").write_bytes(source_bytes)
    parsed["documents"][0]["sha256"] = manifest["sources"][0]["sha256"] = sha256(source_bytes).hexdigest()

    def caller(ctx, task, unit, payload, validate):
        answer = live_candidate(payload, selected(score))
        answer["requirements"][0].update(mandatory=False, response_mode="attachment", attachment_keywords=["证书"])
        answer["requirements"].append({"category": "qualification", "mandatory": True, "response_mode": "attachment",
            "format_status": "not_prescribed", "citation": selected(duty), "attachment_keywords": ["劳动合同"]})
        return validate(answer)

    extracted = extract_requirements(None, parsed, manifest, caller, {})
    return manifest, parsed, extracted, clause


def test_unplaced_personnel_proof_keeps_original_section_and_visible_issue():
    hidden = {"section_id": "PROC", "title": "原始事项", "requirement_refs": ["R1"],
              "render_body": False, "source_refs": ["ORIGINAL"], "document_role": "review"}
    sections, issues = [deepcopy(hidden)], []
    item = {"item_id": "PERSONNEL", "text": "应核对人员证明。", "native_refs": [{"page": 2}]}
    route = {"item_id": "PERSONNEL", "kind": "personnel_roster", "title": "人员证明待核",
             "requirement_ids": ["R1"], "source_refs": ["QUOTE"], "action": "逐项核对。", "candidates": []}

    def section(identity, title, refs):
        section = {"section_id": identity, "title": title, "requirement_refs": refs, "render_body": True,
                   "source_refs": []}
        sections.append(section)
        return section

    def issue(owner, refs, title, reason, action):
        marker = f"M-{len(issues) + 1:03}"
        issues.append({"issue_id": marker, "section_id": owner["section_id"], "requirement_refs": refs,
                       "title": title, "reason": reason, "action": action})
        return marker

    with pytest.raises(ValueError, match="PERSONNEL_PROOF_SECTION_MISSING"):
        register_personnel_proof_issues([deepcopy(route)], [item], sections, [], [], issues, issue)
    second = deepcopy(route)
    register_personnel_proof_issues([route, second], [item], sections, [], [], issues, issue, create_pending_section=section)
    assert sections[0] == hidden and len(sections) == 2
    pending = sections[1]
    assert pending["requirement_refs"] == ["R1"] and pending["source_refs"] == ["QUOTE", "ORIGINAL"]
    assert all(case["unplaced_requirement_ids"] == ["R1"] and
               case["issue_locations"][0]["original_section_ids_by_requirement"] == {"R1": ["PROC"]}
               for case in (route, second))
    assert all(mark["section_id"] == pending["section_id"] and item["text"] in mark["reason"] and
               "章节待确认" in mark["reason"] for mark in issues)


@pytest.mark.parametrize("review_mode", ["full_trace", "task_list"])
def test_actual_review_checkpoint_and_answered_child_refresh_the_same_proof_issues(tmp_path, review_mode):
    manifest, parsed, extracted, clause = source_case(tmp_path)
    root = tmp_path / "runtime"
    def plan(ctx, value):
        return {"prepared": plan_bid(ctx, extracted, parsed, value["manifest"], no_call, {}),
                "proposals": {}, "source_artifacts": [], "input_kind": "automatic"}
    nodes = [NodeSpec(f"N{i}", "fixture", lambda ctx, value: value, config_keys=()) for i in range(3)]
    nodes.append(NodeSpec("N3", "planning", plan, config_keys=()))
    nodes.extend(node for node in build_executor(root, {}).nodes if node.key in {"N4", "N5", "N6"})
    executor = ProjectReviewExecutor(root, nodes, {"pipeline": "automatic", "review_before_writing": True,
                                                  "review_document_mode": review_mode})
    parent = executor.create_run({"manifest": manifest, "parsed": parsed, "extracted": extracted})
    state = executor.execute(parent)
    assert state["cursor"] == 4, state
    unit = next(node for node in state["nodes"] if node["key"] == "N3")["units"]["plan-assemble"]
    frozen = executor._checkpoint_data(unit)
    before = frozen["prepared"]
    report = frozen["report"]
    assert len(report["personnel_proof_routes"]) == 3
    form = review_form(executor, parent)
    assert MANAGER in {row["key"] for row in form["questions"]}
    assert not {"manager_name", "payment_evidence"}.intersection(row["key"] for row in form["questions"])
    notice, = form["personnel_role_reviews"]
    assert notice["source_text"] == clause and notice["roles"] == ["项目经理", "安全总监"]
    assert notice["source_refs"] and notice["issue_locations"] and "原件第 4 页" in review_summary(form)
    assert clause in review_summary(form)
    assert all(not row["candidates"] and row["issue_locations"] for row in report["personnel_proof_routes"])
    form.update(reviewed_by="合成测试", answers={MANAGER: {"people": [{"name": "王小明"}]}})
    child, config = submit_answers(executor, parent, form)
    runner = ProjectReviewExecutor(root, nodes, config)
    final = runner.resume(child)
    assert final["status"] == "succeeded", final.get("error_code")
    after = runner.output(child, "N5")["package"]
    issues = {row["issue_id"]: row for row in after["issues"]}
    for route in report["personnel_proof_routes"]:
        loc, = route["issue_locations"]
        issue = issues[loc["issue_id"]]
        assert ("王小明" in issue["action"]) == (route["subject"] == "项目负责人")
        assert issue["section_id"] == loc["section_id"]
        assert route["source_text"] in issue["reason"] and issue["severity"] == "warning"
    assert after["attachments"] == before["attachments"] == []
    rendered = runner.output(child, "N6")
    files = rendered.get("files") or rendered["diagnostic_files"]
    document = Document(runner.store.resolve(files["issues_docx"]["path"]))
    text = "\n".join(p.text for p in document.paragraphs)
    for route in report["personnel_proof_routes"]:
        assert route["title"] in text
    assert "王小明" in text and notice["title"] in text
    assert executor.output(parent, "N3")["prepared"] == before


@pytest.mark.parametrize("mutation", ["wrong_page", "wrong_document", "wrong_cell", "ignored", "scope_gap"])
def test_equal_words_or_incomplete_context_cannot_replace_a_personnel_row(tmp_path, mutation):
    manifest, parsed, extracted, _ = source_case(tmp_path)
    blocks, _, _ = _index(parsed, manifest)
    row = deepcopy(next(item for item in extracted["source_item_review"]["items"] if item["kind"] == "staff_score"))
    if mutation == "wrong_page":
        row["refs"][0]["page"] += 1
    elif mutation == "wrong_document":
        row["source_id"] = "elsewhere"
    elif mutation == "wrong_cell":
        row["refs"][0]["row"] = 0
    elif mutation == "ignored":
        blocks["scores"]["read_disposition"] = {"status": "ignored"}
    else:
        row["context_status"] = "partially_or_not_cited"
    items = build_personnel_source_items({"items": [row]}, blocks, lambda c: c["quote_sha256"], extracted["requirements"])
    assert items == []
