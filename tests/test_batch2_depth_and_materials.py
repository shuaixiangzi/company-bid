"""Offline coverage for registered proof bundles and deeper editable drafting."""

import copy
import hashlib
import json
from pathlib import Path

import pytest
from docx import Document
from docx.oxml.ns import qn
from PIL import Image
from pydantic import ValidationError

from company_bid.material_matching import material_candidate_report
from company_bid.models import ProposalContent, SectionPlan, SourceRef, WritingTask, file_sha256
from company_bid.pipeline import build_executor
from company_bid.provider import ChatConfig
from company_bid.rendering import render_package
from company_bid.runtime import Executor, NodeSpec
from company_bid.semantic_materials import build_catalog, semantic_probe
from company_bid.writing_generation import tender_context_pool, tender_technical_context, writing_payload
from company_bid.writing_plan import _identity, structure_technical_scoring
from test_attachment_heading_and_compact_markers import proof_package
from test_writing_tasks import input_with_tasks


def inventory(tmp_path, groups):
    sources, attachments = [], []
    for identity, category, title, description, roles in groups:
        for index, role in enumerate(roles, 1):
            aid = f"{identity}-{index}"
            path = tmp_path / f"{aid}.png"
            Image.new("RGB", (16, 20), (10, len(attachments) % 255, 50)).save(path)
            sha = file_sha256(path)
            sources.append({"source_id": "source-" + aid, "kind": "company_material", "path": str(path),
                            "sha256": sha, "title": role, "locator": "原件", "library_category": category,
                            "library_summary": description + f" | 页面/文件角色：{role}"})
            attachments.append({"attachment_id": aid, "bundle_id": identity, "title": title,
                                "path": str(path), "sha256": sha, "page_index": index, "page_count": len(roles),
                                "description": f"固定资料库成套原件图像（第{index}/{len(roles)}页：{role}）。{description}",
                                "source_refs": ["source-" + aid]})
    return {"sources": sources, "attachments": attachments}


def proof_request(identity, text):
    return {"requirement_id": identity, "text": text, "category": "qualification", "response_mode": "attachment"}


def test_classification_assembly_provenance_and_reusable_index(tmp_path):
    entries = [
        ("lic", "business_license", "工商登记原件", "标签：工商登记", ["正本"]),
        ("iso-q", "qualification_certificate", "ISO 9001 质量管理体系认证证书", "标签：体系认证", ["证书"]),
        ("iso-e", "qualification_certificate", "ISO 14001", "证书名称：环境管理体系认证证书", ["证书"]),
        ("iso-s", "qualification_certificate", "体系资质扫描", "证书名称：ISO 45001", ["证书"]),
        ("q1", "qualification_certificate", "工程资质登记", "证书名称：建筑机电安装工程专业承包壹级", ["正本"]),
        ("q2", "qualification_certificate", "消防设施工程专业承包贰级", "标签：工程承包", ["正本"]),
        ("audit-new", "financial_audit", "财务审计报告", "审计年度：2025", ["报告", "附注"]),
        ("audit-old", "financial_audit", "年度审计报告", "审计年度：2024", ["报告", "附注"]),
        ("credit", "other", "信用中国查询截图", "标签：信用查询", ["截图"]),
        ("staff-a", "personnel_social_security", "人员证明甲", "证书名称：高级工程师", ["职称", "社保"]),
        ("staff-b", "personnel_social_security", "人员证明乙", "证书名称：中级工程师", ["职称", "社保"]),
        *((f"project-{i}", "performance_contract", f"工程合同组{i}",
           f"签订年份：{2018 + i} | 服务范围/专业：{scope} | 含验收报告：是", ["合同首页", "交工验收报告"])
          for i, scope in enumerate(["道路养护"] * 7 + ["泵站机电安装"], start=1)),
    ]
    scope = inventory(tmp_path, entries)
    requirements = [proof_request("audit", "提供近两年财务审计报告。"),
                    proof_request("trade", "投标人须具有建筑机电安装工程专业承包壹级资质。"),
                    proof_request("history", "提供2020年以来泵站机电安装类似项目业绩的合同及验收材料。"),
                    proof_request("staff", "项目负责人提供高级工程师证书。"),
                    proof_request("credit", "提供信用中国查询截图。")]
    baseline = material_candidate_report(requirements, [], **scope)
    groups = material_candidate_report([], [], **scope)["proof_groups"]
    snapshot = copy.deepcopy(groups)
    assert material_candidate_report(requirements, [], precomputed_groups=groups, **scope) == baseline
    assert groups == snapshot
    by_id = {group["group_id"]: group for group in groups}
    assert {group["proof_kind"] for group in groups} == {
        "business_license", "quality_management_certificate", "environment_management_certificate",
        "occupational_health_safety_certificate", "enterprise_qualification", "financial_audit_report",
        "personnel_proof_package", "performance_contract", "credit_query_screenshot",
    }
    assert by_id["project-8"]["secondary_kinds"] == ["performance_acceptance"]
    queries = {query["requirement_id"]: query for query in baseline["proof_queries"]}
    assert queries["audit"]["assemblable_group_ids"] == ["audit-new", "audit-old"]
    assert queries["trade"]["assemblable_group_ids"] == ["q1"]
    assert queries["staff"]["candidate_group_ids"] == ["staff-a"]
    assert queries["credit"]["assemblable_group_ids"] == ["credit"]
    history = queries["history"]
    assert history["assemblable_group_ids"][0] == "project-8" and len(history["assemblable_group_ids"]) == 6
    assert "project-1" not in history["candidate_group_ids"]
    assert any("评分扣重" in check for check in history["pending_checks"])
    assert all(row["qualification_result"] == "not_determined" and row["project_assignment"] == "not_made"
               for row in baseline["assembly_candidates"])


def test_compact_catalog_and_sharded_resume_never_resend_success(tmp_path):
    scope = inventory(tmp_path, [(f"bundle-{index:03}", "performance_contract", f"设备安装施工合同组{index}",
                                 "签订年份：2025 | 服务范围/专业：" + "设备接线、调试与联动验收" * 20,
                                 ["合同首页", "签章页", "交工验收报告"]) for index in range(55)])
    requirement = proof_request("REQ", "请查找与采购包相关的证明材料。")
    report = material_candidate_report([requirement], [], **scope)
    catalog = build_catalog(report)
    assert len(catalog["items"]) == 55
    assert len(json.dumps(catalog, ensure_ascii=False)) < 24000
    assert all(sum(map(len, row["maintained_notes"])) <= 600 for row in report["proof_groups"])
    assert all("合同首页、签章页、交工验收报告" in row["maintained_notes"][0] for row in report["proof_groups"])

    calls = []

    class RecordedTransport:
        config = ChatConfig(endpoint="https://offline.invalid/chat", model="synthetic", max_input_chars=5500)

        def generate_json(self, ctx, payload, *, unit_id, validate, **kwargs):
            assert len(json.dumps(payload, ensure_ascii=False)) <= self.config.max_input_chars
            calls.append((unit_id, [item["group_id"] for item in payload["catalog"]]))
            if len(calls) == 2:
                raise TimeoutError("synthetic transport error")
            first = payload["catalog"][0]
            return validate({"query_id": payload["query_id"], "catalog_sha256": payload["catalog_sha256"],
                             "candidates": [{"group_id": first["group_id"], "item_sha256": first["item_sha256"],
                                             "reason": "登记相关，待核", "evidence": [first["evidence"][0]]}],
                             "unresolved_conditions": ["核对盖章页"]})

    def execute(ctx, data):
        return semantic_probe(ctx, data, RecordedTransport(), matching_report=report, concurrency=4)

    runner = Executor(tmp_path / "runtime", [NodeSpec("N3", "batch2-test", execute)], {"debug_capture": True})
    run = runner.create_run({"manifest": scope, "requirements": [requirement]})
    assert runner.execute(run)["status"] == "failed"
    assert runner.resume(run)["status"] == "succeeded"
    assert sum(unit == calls[0][0] for unit, _ in calls) == 1
    assert calls[1] == calls[2]
    assert {gid for _, ids in calls for gid in ids} == {item["group_id"] for item in catalog["items"]}
    assert runner.output(run)["queries"][0]["qualification_result"] == "not_determined"


def test_technical_score_rows_preserve_full_source_and_use_open_chapter():
    text = ("序号\t评分因素\t评分标准\t分值\n"
            "1\t项目组织机构\t职责和协调接口完整得5分，职责遗漏扣1分\t5\n"
            "2\t主要施工方案\t有工序控制与调试得15分\t15\n"
            "\t\t未给出临时供电安排扣2分\t\n"
            "3\t工期计划\t节点与纠偏安排完整得8分\t8\n"
            "4\t作业面移交\t明确移交条件与记录得4分\t4\n"
            "5\t拟投入机具\t给出使用和替补计划得4分\t4\n"
            "6\t安全与应急\t分区写危险源和响应措施得6分\t6")
    citation = {"source_id": "tender", "block_id": "score", "locator": "native/table", "quote": text,
                "quote_sha256": hashlib.sha256(text.encode()).hexdigest()}
    detail = {"SCORE": {"category": "technical", "response_mode": "writing", "text": text, "citations": [citation]},
              "FORMAT": {"text": "五、施工组织设计", "citations": [{"source_id": "tender"}]}}
    task = WritingTask(unit_id="WRITE-ORIGINAL", title="评标办法拟实施技术响应", objective="落实评分要求",
                       must_cover=[text], requirement_refs=["SCORE"], forbidden_fields=["不得虚构公司事实"],
                       completion_criteria=["覆盖原文"], operation="bounded_new_draft", no_reference_reason="无参考")
    root = SectionPlan(section_id=_identity("SEC-", "F"), title="五、施工组织设计", kind="technical",
                       requirement_refs=["FORMAT"]).model_dump(mode="json")
    root.pop("document_role")  # N3 assigns this default after drafting placement.
    standalone = SectionPlan(section_id="score-section", title="评分表", kind="technical",
                             requirement_refs=["SCORE"], writing_tasks=[task], source_refs=["tender"]).model_dump(mode="json")
    sections = [root, standalone]
    blocks = {"score": {"block_id": "score", "locator": "native/table", "source_id": "tender",
                        "unit_id": "page", "ordinal": 1, "text": text}}
    units = {"page": {"role": "tender", "coverage": {"status": "read"}}}
    forms = [{"format_id": "F", "title": root["title"], "document_map_role": "self_drafted_technical",
              "citation": {"source_id": "tender"}}]
    issue = {"section_id": standalone["section_id"]}
    report = structure_technical_scoring(sections, detail, blocks, units, {"tender": {"sha256": "a" * 64}}, forms, [issue])
    assert sections == [root] and issue["section_id"] == root["section_id"]
    assert [item["title"] for item in root["writing_tasks"]] == ["项目组织机构", "主要施工方案", "工期计划", "作业面移交", "拟投入机具", "安全与应急"]
    assert "\n".join(item["must_cover"][0] for item in root["writing_tasks"]) == text
    assert all(item["source_citations"] == [citation] and item["requirement_refs"] == ["SCORE"]
               for item in report["score_rows"])
    assert SectionPlan.model_validate(root).level == 1


def test_tender_background_uses_only_frozen_technical_inputs(tmp_path):
    def source(identity, kind):
        return SourceRef(source_id=identity, title=identity, path=tmp_path / identity, sha256="a" * 64,
                         locator="source", kind=kind)

    sources = {key: source(key, kind) for key, kind in (("T", "tender"), ("P", "manual_input"), ("C", "company_material"))}
    roles = {"T": "tender", "P": "project_supplement", "C": "company_material"}
    texts = {"T": ["招标范围：安装12台设备。", "工期：45日历天。"], "P": ["技术标准：GB/T 1234—2025。", "我公司已有20套设备。"],
             "C": ["技术参数：最大压差8MPa。"]}
    documents = [{"role": roles[key], "source_id": key, "sha256": "a" * 64, "units": [{"coverage": {"status": "read"},
                  "blocks": [{"source_id": key, "locator": f"line/{i}", "block_id": f"{key}/{i}", "text": text}
                             for i, text in enumerate(values)]}]} for key, values in texts.items()]
    pool = tender_context_pool({"manifest": {"source_roles": roles}, "parsed": {"documents": documents}}, sources)
    initial = input_with_tasks(tmp_path)
    task = WritingTask.model_validate(initial["prepared"]["sections"][1]["writing_tasks"][0])
    context = tender_technical_context(pool, task)
    payload = writing_payload({"writing_task": task.model_dump(), "tender_technical_context": context}, [])
    assert [item["quote"] for item in payload["tender_technical_context"]] == [*texts["T"], texts["P"][0]]
    assert len(json.dumps(context, ensure_ascii=False)) <= 4000


def test_structured_proposal_runs_n4_through_n6_and_keeps_old_json(tmp_path):
    initial = input_with_tasks(tmp_path)
    old = initial["proposals"]["UNIT-2"]
    assert not ProposalContent.model_validate(old).subsections and not ProposalContent.model_validate(old).proposed_tables
    initial["proposals"]["UNIT-1"].update(subsections=[{
        "heading": "工序交接与检验", "paragraphs": ["到货交接先逐件核对设备标识和交接记录。"],
        "steps": ["对差异单独登记，复核后方可入场。"],
    }], proposed_tables=[{
        "title": "拟定工序检验计划", "columns": ["工序", "控制措施", "负责人姓名"],
        "rows": [["到货", "核验设备标识和验收记录", "【待本项目确认】"]], "note": "开工前核定接口。",
    }])
    runner = build_executor(tmp_path / "runtime", {"provider": {"mode": "prepared"}})
    run = runner.create_run(initial)
    state = runner.execute(run)
    assert state["status"] == "succeeded", state.get("error_code")
    assert all(node["status"] == "succeeded" for node in state["nodes"] if node["key"] in {"N4", "N5", "N6"})
    output = runner.output(run)
    document = Document(runner.store.resolve(output["files"]["bid_docx"]["path"]))
    assert any(p.text == "工序交接与检验" and p.style.name == "Heading 3" for p in document.paragraphs)
    table = next(table for table in document.tables if table.cell(0, 0).text == "工序")
    assert table.rows[0]._tr.xpath("./w:trPr/w:tblHeader")
    assert table.cell(1, 2).text == "【待本项目确认】"
    run_font = table.cell(1, 0).paragraphs[0].runs[0]
    assert run_font.font.size.pt == 10.5 and run_font._r.rPr.rFonts.get(qn("w:eastAsia")) == "宋体"
    assert any(p.text == "开工前核定接口。" for p in document.paragraphs)
    table.cell(1, 0).text = "修改后的工序"
    document.save(tmp_path / "edited.docx")
    assert any(t.cell(1, 0).text == "修改后的工序" for t in Document(tmp_path / "edited.docx").tables)


@pytest.mark.parametrize("columns,rows", [(["阶段", "说明"], [["阶段"]]), (["阶段"], [[""]]),
                                         (["证书编号"], [["CERT-12345"]]), (["说明"], [["报价为2300元"]])])
def test_proposed_table_rejects_invalid_shape_and_guessed_facts(columns, rows):
    with pytest.raises(ValidationError):
        ProposalContent.model_validate({"paragraphs": ["设备到场后记录交接状态。"],
                                        "proposed_tables": [{"title": "拟定计划", "columns": columns, "rows": rows}]})


def test_attachment_captions_stay_with_images_on_first_and_continuation_pages(tmp_path):
    package = proof_package(tmp_path, [("B", "原件证明图", 2, True)], image_size=(60, 180))
    output = render_package(package, tmp_path / "output")
    document = Document(Path(output["bid_docx"]["path"]))
    captions = [p for p in document.paragraphs if p.text.startswith("原件证明图")]
    assert len(captions) == 2 and all(p.paragraph_format.keep_with_next is True for p in captions)
    images = [p for p in document.paragraphs if p._p.xpath(".//w:drawing")]
    assert len(images) == 2
    assert all(p.paragraph_format.space_before.pt == 4 and p.paragraph_format.space_after.pt == 6 for p in images)


def test_advisory_semantic_validation_error_degrades_safely_without_adopting_candidate(tmp_path):
    from company_bid.provider import ProviderFailure

    scope = inventory(tmp_path, [("lic", "business_license", "工商登记原件", "标签：工商登记", ["正本"])])
    requirement = proof_request("REQ", "请核验其他未列明资质证明。")
    report = material_candidate_report([requirement], [], **scope)

    class ParaphrasedTransport:
        config = ChatConfig(endpoint="https://offline.invalid/chat", model="synthetic", max_input_chars=24000)

        def generate_json(self, ctx, payload, *, unit_id, validate, **kwargs):
            first = payload["catalog"][0]
            return validate({
                "query_id": payload["query_id"], "catalog_sha256": payload["catalog_sha256"],
                "candidates": [{"group_id": first["group_id"], "item_sha256": first["item_sha256"],
                                "reason": "改写引用测试",
                                "evidence": [{"evidence_id": "title", "quote": "不在目录里的改写短语"}]}],
                "unresolved_conditions": [],
            })

    strict_runner = Executor(tmp_path / "strict", [NodeSpec(
        "N3", "strict-v1", lambda ctx, data: semantic_probe(ctx, data, ParaphrasedTransport(), matching_report=report)
    )], {"debug_capture": True})
    strict_run = strict_runner.create_run({"manifest": scope, "requirements": [requirement]})
    assert strict_runner.execute(strict_run)["status"] == "failed"

    degraded_runner = Executor(tmp_path / "degraded", [NodeSpec(
        "N3", "degraded-v1", lambda ctx, data: semantic_probe(
            ctx, data, ParaphrasedTransport(), matching_report=report, degrade_validation_errors=True
        )
    )], {"debug_capture": True})
    degraded_run = degraded_runner.create_run({"manifest": scope, "requirements": [requirement]})
    assert degraded_runner.execute(degraded_run)["status"] == "succeeded"
    out = degraded_runner.output(degraded_run)["queries"][0]
    assert out["candidates"] == []
    assert out["degraded_validation_errors"] == ["SEMANTIC_QUOTE_NOT_IN_CATALOG"]
    assert out["qualification_result"] == "not_determined"
