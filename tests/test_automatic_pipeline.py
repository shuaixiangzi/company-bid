"""Real parser -> extraction gateway -> plan -> writing -> DOCX, offline HTTP."""
import json
from pathlib import Path

from docx import Document
from PIL import Image

from company_bid.diagnostics import inspect_diagnostics
from company_bid.models import file_sha256
from company_bid.pipeline import build_executor
from company_bid.provider import DEEPSEEK_DIRECT_ENDPOINT, DEEPSEEK_DIRECT_MODEL


def test_complete_chain_preserves_original_grid_and_trace_and_rerenders_without_calls(tmp_path, monkeypatch):
    _exercise_automatic_chain(tmp_path, monkeypatch, "https://example.invalid/chat", "test", 2500)


def test_default_deepseek_uses_32000_for_map_and_audit_but_keeps_writer_cap(tmp_path, monkeypatch):
    _exercise_automatic_chain(tmp_path, monkeypatch, DEEPSEEK_DIRECT_ENDPOINT, DEEPSEEK_DIRECT_MODEL, 32_000)


def test_business_draft_reuses_frozen_plan_and_marks_unwritten_technical_body(tmp_path, monkeypatch):
    _exercise_automatic_chain(tmp_path, monkeypatch, "https://example.invalid/chat", "test", 2500, business_first=True)


def _exercise_automatic_chain(tmp_path, monkeypatch, endpoint, model, structured_tokens, *, business_first=False):
    tender = tmp_path / "tender.docx"
    document = Document()
    document.add_paragraph("一 公司基本情况表", "Heading 1")
    table = document.add_table(rows=2, cols=4)
    table.cell(0, 0).text = "响应人名称"
    table.cell(0, 1).merge(table.cell(0, 3))
    table.cell(1, 0).text = "注册地址"
    table.cell(1, 2).text = "邮政编码"
    document.add_paragraph("第二章 技术与递交要求", "Heading 1")
    mixed_clause = "应编制检查、异常复测和记录移交方法，作业许可须核对原件。"
    document.add_paragraph(mixed_clause if business_first else "应编制检查、异常复测和记录移交方法。")
    document.add_paragraph("应提供营业执照复印件。")
    document.add_paragraph("响应文件须在截止时间前上传。")
    document.save(tender)
    library = tmp_path / "facts.json"
    library.write_text(json.dumps({"name": "虚构测试公司", "address": "虚构测试路1号"}, ensure_ascii=False), encoding="utf-8")
    license_path = tmp_path / "license.png"
    Image.new("RGB", (120, 80), "white").save(license_path)

    def source(source_id, path, kind):
        return {"source_id": source_id, "title": "合成资料", "path": str(path), "sha256": file_sha256(path),
                "locator": "document", "kind": kind, "provenance": "synthetic", "synthetic": True}
    manifest = {"project": {"project_id": "P", "name": "合成巡检", "source_refs": ["T"]},
                "company": {"company_id": "C", "name": "虚构测试公司", "source_refs": ["F"]},
                "sources": [source("T", tender, "tender"), source("F", library, "manual_input"), source("A", license_path, "attachment")],
                "source_roles": {"T": "tender", "F": "provenance_only", "A": "provenance_only"},
                "facts": [{"fact_id": "NAME", "label": "响应人名称", "value": "虚构测试公司", "source_refs": ["F"]},
                          {"fact_id": "ADDRESS", "label": "注册地址", "value": "虚构测试路1号", "source_refs": ["F"]}],
                "attachments": [{"attachment_id": "LICENSE", "section_id": "unassigned", "title": "营业执照复印件", "description": "合成营业执照图像",
                                 "path": str(license_path), "sha256": file_sha256(license_path), "source_refs": ["A"],
                                 "requirement_refs": ["unassigned"], "synthetic": True}],
                "synthetic": True, "preparation_note": "合成整链测试，不可投标。"}
    monkeypatch.setenv("TEST_CHAIN_API_KEY", "test-credential-canary")
    calls = []
    output_caps = {}

    def transport(endpoint, payload, secret, timeout):
        data = json.loads(payload["messages"][1]["content"])
        task = data.get("task_type", "writing")
        calls.append(task)
        output_caps.setdefault(task, set()).add(payload["max_tokens"])
        if data.get("task_type") == "build_document_map":
            result = {"schema_version": "document-map-v1", "document_zones": [], "toc_entries": [],
                      "format_sections": [], "table_note_bindings": [], "illustration_blocks": []}
        elif data.get("task_type") == "extract_high_risk_checklist":
            assert "requirements" not in data and "plan" not in data
            result = {"items": []}
        elif data.get("task_type") == "resolve_format_ambiguity":
            result = {"decisions": []}
        elif data.get("task_type") == "extract_requirements":
            blocks = data["window"]["blocks"]
            def cite(block):
                return {key: block[key] for key in ("source_id", "block_id", "locator")}
            heading = next((b for b in blocks if b["text"] == "一 公司基本情况表"), None)
            grid = next((b for b in blocks if b["kind"] == "table"), None)
            requirements = []
            for block in blocks:
                text = block["text"]
                if text.startswith("应编制"):
                    requirements.append({"citation": cite(block), "category": "technical", "response_mode": "writing", "format_status": "not_prescribed"})
                elif text.startswith("应提供"):
                    requirements.append({"citation": cite(block), "category": "qualification", "response_mode": "attachment", "format_status": "not_prescribed", "attachment_keywords": ["营业执照"]})
                elif text.startswith("响应文件须"):
                    requirements.append({"citation": cite(block), "category": "procedure", "response_mode": "procedure", "format_status": "not_prescribed"})
            chapters = [{"title": heading["text"], "level": 1, "citation": cite(heading),
                         "content_block_ids": [heading["block_id"], grid["block_id"]], "requirement_indices": [], "status": "prescribed"}] if heading and grid else []
            result = {"window_id": data["window"]["window_id"], "processing_declaration": "processed_not_semantically_accepted", "unresolved_block_ids": [],
                      "requirements": requirements, "format_status": "specified" if chapters else "none_verified",
                      "format_chapters": chapters}
        elif data.get("task_type") == "map_form_fields":
            result = {"grid_sha256": data["grid_sha256"], "fills": [
                {"row": 1, "column": 1, "fact_id": "ADDRESS", "label_row": 1,
                 "label_column": 0, "label": "注册地址"}
            ]}
        else:
            assert "task_type" not in data
            result = {"paragraphs": ["拟按对象编号检查并保存记录，异常在授权范围内复测，复核后移交。"], "steps": [],
                      "coverage": [{"item_index": i, "paragraph_indices": [0], "step_indices": []}
                                   for i in range(len(data["section"]["writing_task"]["must_cover"]))]}
        return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}}

    import company_bid.provider as module
    original_init = module.ChatProposalProvider.__init__
    monkeypatch.setattr(module.ChatProposalProvider, "__init__", lambda self, config, **kwargs: original_init(self, config, transport=transport, sleep=lambda _: None))
    config = {"pipeline": "automatic", "debug_capture": True,
              "provider": {"mode": "chat_completions", "endpoint": endpoint, "model": model,
                           "auth_env": "TEST_CHAIN_API_KEY", "max_attempts": 1, "max_output_tokens": 2500,
                           "max_run_calls": 20, "max_run_usd": 1},
              "extraction": {"window_max_chars": 50000}, "planning": {"map_table_fields": True}}
    root = tmp_path / "runtime"
    executor = build_executor(root, config)
    rid = executor.create_run({"manifest": manifest})
    state = executor.execute(rid, stop_after="N3")
    assert state["status"] == "paused_debug", state.get("error_code")
    assert calls[0] == "build_document_map" and calls.count("map_form_fields") == 1
    assert "extract_requirements" in calls
    n3_call_count = len(calls)
    if business_first:
        parent = rid
        config["writing"] = {"response_scope": "business_first"}
        executor = build_executor(root, config)
        rid = executor.fork(parent, "N4")
        assert executor.inspect(rid)["nodes"][3]["output_ref"] == state["nodes"][3]["output_ref"]
    # New executor instance exercises persisted node/unit boundaries.
    executor = build_executor(root, config)
    state = executor.resume(rid)
    assert state["status"] == "succeeded", state.get("error_code")
    assert calls[n3_call_count:] == ([] if business_first else ["writing"])
    assert output_caps["build_document_map"] == {structured_tokens}
    assert output_caps["extract_high_risk_checklist"] == {structured_tokens}
    assert output_caps.get("writing") == (None if business_first else {2500})
    report = inspect_diagnostics(root, rid)
    assert report["evidence_status"] == "available"
    assert report["actual_call_attempts"] == (0 if business_first else len(calls))
    assert [n["node_key"] for n in report["nodes"]] == [f"N{i}" for i in range(7)]
    out = executor.output(rid)
    assert out["input_kind"] == "automatic"
    artifact = root / out["files"]["bid_docx"]["path"]
    original_hash = file_sha256(artifact)
    output_doc = Document(artifact)
    assert len(output_doc.tables) == 1 and len(output_doc.inline_shapes) == 1
    rendered_grid = output_doc.tables[0]
    assert len(rendered_grid.rows) == 2  # no invented extra header
    assert rendered_grid.cell(0, 1).text == "虚构测试公司"
    assert rendered_grid.cell(0, 1)._tc.grid_span == 3
    assert rendered_grid.cell(1, 1).text == "虚构测试路1号"
    assert "M-" in rendered_grid.cell(1, 3).text
    assert "响应文件须在截止时间前上传。" not in "\n".join(p.text for p in output_doc.paragraphs)
    if business_first:
        assert out["external_model_verified"] is False
        validation = out["validation"]
        stage = validation["business_writing"]
        assert stage["response_scope"] == "business_first"
        assert stage["whole_bid_submission_status"] == "mandatory_technical_content_pending"
        assert len(stage["deferred_mandatory_requirement_refs"]) == 1
        [issue_id] = stage["business_conditions_pending"].values()
        scoped = [row for row in validation["requirement_coverage"]
                  if row["requirement_id"] in stage["deferred_mandatory_requirement_refs"]]
        assert all(row["status"] == "pending_manual" and row["technical_writing_status"] == "deferred_for_business_stage"
                   for row in scoped)
        assert any(row["business_condition_status"] == "pending_review" for row in scoped
                   if "business_condition_status" in row)
        paragraphs = "\n".join(p.text for p in output_doc.paragraphs)
        assert "技术正文暂缓编写" in paragraphs
        assert issue_id in paragraphs and "拟按对象编号检查" not in paragraphs
        assert f"【采购条款待核 {issue_id}】" in paragraphs and mixed_clause in paragraphs
        assert "来源定位" in paragraphs and "投标或履约阶段" in paragraphs
        checklist = Document(root / out["files"]["issues_docx"]["path"])
        checklist_text = "\n".join(node.text or "" for node in checklist.element.xpath(".//w:t"))
        assert issue_id in checklist_text and "投标或履约阶段" in checklist_text and "来源" in checklist_text
        appendix = Document(root / out["files"]["review_appendix_docx"]["path"])
        assert mixed_clause in "".join(node.text or "" for node in appendix.element.xpath(".//w:t"))
    child = executor.fork(rid, "N6")
    assert executor.resume(child)["status"] == "succeeded"
    assert len(calls) == n3_call_count + (not business_first) and file_sha256(artifact) == original_hash
    assert inspect_diagnostics(root, child)["actual_call_attempts"] == 0


def test_explicit_structured_output_cap_remains_frozen(tmp_path):
    provider = {"mode": "chat_completions", "endpoint": DEEPSEEK_DIRECT_ENDPOINT, "model": DEEPSEEK_DIRECT_MODEL}
    config = {"pipeline": "automatic", "provider": provider,
              "structured_provider": {**provider, "max_output_tokens": 14_000}}
    executor = build_executor(tmp_path, config)
    run_id = executor.create_run({})
    frozen = executor.inspect(run_id)["execution_config"]
    assert frozen["structured_provider"] == config["structured_provider"]
    assert frozen["provider"]["max_output_tokens"] == 16_000
    assert build_executor(tmp_path, frozen, frozen_run_id=run_id).execution_config == frozen
