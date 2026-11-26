import copy
import json
from urllib.error import URLError

import pytest

from company_bid.document_map import (
    DocumentMapError,
    build_document_map,
    build_skeleton_digest,
    deterministic_document_map,
    document_map_preflight_stats,
    validate_document_map,
    verify_document_map,
)
from company_bid.runtime import Executor, NodeSpec
from company_bid.structured import JsonTaskGateway


def paragraph(block_id, text, **extras):
    return {"block_id": block_id, "kind": "paragraph", "text": text, **extras}


def source(source_id, pages, *, docx=False, role="tender"):
    units = []
    for page, lines in enumerate(pages, 1):
        locator = f"docx/p[{page - 1}]" if docx else f"pdf/page[{page}]"
        units.append({"unit_id": f"{source_id}-{page}", "source_id": source_id,
                      "locator": locator, "page": None if docx else page, "coverage": {"status": "read"},
                      "blocks": [dict(line, source_id=source_id, locator=f"{locator}/{line['kind']}[{i}]")
                                 for i, line in enumerate(lines)]})
    return {"source_id": source_id, "role": role, "sha256": "a" * 64, "units": units, "expected_units": len(pages)}


def parsed(*docs):
    return {"documents": list(docs), "coverage": {"required_complete": True}}


def response_source():
    return source("T", [
        [paragraph("cover", "采购文件"), paragraph("footer", "1")],
        [paragraph("toc", "目 录"), paragraph("toc-1", "第一章 资格要求 …… 3")],
        [paragraph("risk", "第一章 资格要求"), paragraph("risk-line", "应提供法定所要求的证件。")],
        [paragraph("formats", "第二章 响应文件格式"), paragraph("form", "1. 报价表"),
         paragraph("caption", "表 1 报价明细"),
         {"block_id": "table", "kind": "table", "rows": [["价格" * 70, "数量"], ["", ""]]},
         paragraph("note", "备注：所报金额以元填写。"), paragraph("unmapped", "2. 其他项目"),
         paragraph("commitment", "3. 承诺书"), paragraph("wording", "承诺书格式自拟。"),
         paragraph("seal", "供应商盖章："), paragraph("technical", "4. 技术部分"),
         paragraph("solution", "4.1. 实施方案"), paragraph("long", "保留原件" * 25),
         paragraph("figure", "5. 查询示意图"),
         {"block_id": "image", "kind": "image", "image_ref": {"width_px": 600, "height_px": 400}},
         paragraph("end", "第三章 合同条款")],
    ])


def wire(*, zones=(), formats=(), toc=(), notes=(), images=()):
    return {"schema_version": "document-map-v1", "document_zones": list(zones), "format_sections": list(formats),
            "toc_entries": list(toc), "table_note_bindings": list(notes), "illustration_blocks": list(images)}


def zone(start, end, *, identity="z", role="response_format_section", title=None):
    return {"zone_id": identity, "zone_role": role, "title": title, "start_block_id": start, "end_block_id": end,
            "is_high_risk_audit_scope": False}


def section(start, end, *, identity="f", parent=None, role="prescribed_form_table"):
    return {"section_key": identity, "title_block_id": start, "start_block_id": start, "end_block_id": end,
            "format_role": role, "parent_section_key": parent, "allows_free_technical_writing": False,
            "requires_manual_signing_or_seal": False}


def test_digest_preserves_physical_page_docx_neighbors_and_frozen_paragraph_caps():
    data = parsed(response_source(),
                  source("W", [[paragraph("before", "流程图")], [{"block_id": "diagram", "kind": "image"}],
                               [paragraph("after", "流程说明")]], docx=True),
                  source("M", [[paragraph("material", "公司资料不得进入地图")]], role="material"))
    skeleton = build_skeleton_digest(data, footer_block_ids=["footer"])
    assert skeleton == build_skeleton_digest(copy.deepcopy(data), footer_block_ids=["footer"])
    assert [doc.source_id for doc in skeleton.documents] == ["T", "W"]
    assert [unit.page for unit in skeleton.documents[0].units] == [1, 2, 3, 4]
    assert skeleton.footer_block_ids == ["footer"]
    lines = {line.block_id: line for doc in skeleton.documents for unit in doc.units for line in unit.lines}
    assert len(lines["long"].text) == 50 and lines["long"].character_count == 100
    assert len(lines["table"].text) == 120 and (lines["table"].row_count, lines["table"].column_count) == (2, 2)
    assert (lines["image"].width_px, lines["image"].height_px) == (600, 400)
    assert (lines["diagram"].preceding_line, lines["diagram"].following_line) == ("流程图", "流程说明")


def test_fallback_finds_formats_and_keeps_unknown_headings_for_manual_review():
    result = deterministic_document_map(build_skeleton_digest(parsed(response_source()), footer_block_ids=["footer"]))
    assert [item.zone_role for item in result.document_zones] == [
        "cover", "toc", "qualification", "response_format_section", "contract_terms",
    ]
    assert result.toc_entries[0].target_block_id == "risk"
    assert result.document_zones[2].is_high_risk_audit_scope is True
    formats = {item.title_block_id: item for item in result.format_sections}
    assert formats["form"].format_role == "prescribed_form_table"
    assert formats["commitment"].format_role == "self_authored_commitment"
    assert formats["commitment"].requires_manual_signing_or_seal is True
    assert formats["solution"].parent_section_key == formats["technical"].section_key
    assert formats["technical"].allows_free_technical_writing is True
    assert formats["figure"].format_role == "illustration_example"
    assert [item.binding_type for item in result.table_note_bindings] == ["caption", "trailing_note"]
    assert result.illustration_blocks[0].role == "query_example_screenshot"
    assert "unmapped" in {item.block_id for item in result.unmapped_format_blocks}
    assert "unmapped" not in {item.block_id for item in result.format_block_assignments}


@pytest.mark.parametrize(("candidate", "code"), [
    (wire(zones=[zone("formats", "alien")]), "DOCUMENT_MAP_BLOCK_UNKNOWN"),
    (wire(zones=[zone("formats", "end"), zone("formats", "end", identity="z-other")]), "DOCUMENT_MAP_ZONE_OVERLAP"),
    (wire(zones=[zone("end", "formats")]), "DOCUMENT_MAP_SPAN_INVALID"),
    (wire(zones=[zone("formats", "external")]), "DOCUMENT_MAP_SPAN_INVALID"),
    (wire(zones=[zone("formats", "end", title="改写的标题")]), "DOCUMENT_MAP_ZONE_TITLE_UNGROUNDED"),
    (wire(zones=[zone("formats", "end")], formats=[section("form", "note"), section("caption", "unmapped", identity="f-other",
                                                                                 parent="f")]), "DOCUMENT_MAP_FORMAT_OVERLAP_OR_PARENT_INVALID"),
    (wire(zones=[zone("formats", "end")], formats=[section("commitment", "seal")]), "DOCUMENT_MAP_FORMAT_TABLE_MISSING"),
    (wire(zones=[zone("formats", "end")], images=[{"block_id": "table", "role": "decorative",
                                                 "related_requirement_block_ids": []}]), "DOCUMENT_MAP_BLOCK_KIND_INVALID"),
    ({"schema_version": "document-map-v1", "garbage": 1}, "DOCUMENT_MAP_SCHEMA_INVALID"),
])
def test_validation_rejects_unknown_foreign_crossing_or_mistyped_sources(candidate, code):
    skeleton = build_skeleton_digest(parsed(response_source(), source("X", [[paragraph("external", "另一份原件")]])))
    with pytest.raises(DocumentMapError, match=code):
        validate_document_map(candidate, skeleton)


def test_mark_unread_scope_and_stop_before_model(tmp_path):
    document = response_source()
    document["units"][2]["coverage"]["status"] = "needs_ocr"
    data = parsed(document)
    skeleton = build_skeleton_digest(data)
    result = validate_document_map(wire(zones=[zone("cover", "formats")]), skeleton)
    assert result.required_reading_complete is False
    assert result.document_zones[0].reading_incomplete is True

    def fail_if_called(*args):
        pytest.fail("Unread source entered model routing")

    executor = Executor(tmp_path, [NodeSpec("N2", "v1", lambda ctx, value: build_document_map(ctx, value, call_json=fail_if_called))], {})
    state = executor.execute(executor.create_run(data))
    assert state["status"] == "failed"
    assert state["error_code"] == "TENDER_READING_INCOMPLETE"
    assert "document-map" in state["nodes"][0]["units"]


def test_adjacent_continuation_extends_a_section_and_preserves_unknown_new_heading():
    data = parsed(source("T", [[paragraph("top", "投标文件格式"), paragraph("letter", "声明书"),
                                paragraph("foot", "签章："), paragraph("cont", "（续上页）"), paragraph("unknown", "2. 其他事项")]]))
    candidate = wire(zones=[zone("top", "unknown")], formats=[section("letter", "foot", role="prescribed_letter")])
    result = validate_document_map(candidate, build_skeleton_digest(data))
    assert {item.block_id: item.status for item in result.format_block_assignments} == {
        "letter": "in_section", "foot": "in_section", "cont": "inferred_adjacent"}
    assert [item.block_id for item in result.unmapped_format_blocks] == ["top", "unknown"]


def test_model_structural_rejection_uses_verified_fallback_but_schema_failure_stops(tmp_path):
    original = parsed(response_source())
    replies = iter([True, False])

    def gateway(ctx, task, unit, payload, validate):
        candidate = wire(zones=[zone(payload["bounds"][0][1], "nonexistent")]) if next(replies) else {"malformed": True}
        return validate(candidate)

    executor = Executor(tmp_path, [NodeSpec("N2", "v1", lambda ctx, value: build_document_map(ctx, value, call_json=gateway))], {})
    first_id = executor.create_run(original)
    assert executor.execute(first_id)["status"] == "succeeded"
    result = executor.output(first_id)
    assert result["basis"] == "deterministic_fallback" and result["rejected_model_segment_count"] == 1
    assert result["structural_findings"][0]["block_ids"] == ["cover"]
    assert verify_document_map(result, original).model_dump(mode="json") == result
    tampered = copy.deepcopy(original)
    tampered["documents"][0]["units"][0]["blocks"][0]["text"] += "新增原文"
    with pytest.raises(DocumentMapError, match="DOCUMENT_MAP_CHECKPOINT_IDENTITY_INVALID"):
        verify_document_map(result, tampered)
    second_state = executor.execute(executor.create_run(original))
    assert second_state["status"] == "failed" and second_state["error_code"] == "DOCUMENT_MAP_SCHEMA_INVALID"


def visible_alias(payload, text):
    return next(line.split(":", 1)[0] for _, _, rows in payload["rows"] for line in rows.splitlines() if text in line)


def test_model_bad_zone_and_bad_section_do_not_discard_other_valid_structure(tmp_path):
    data = parsed(response_source())
    def gateway(ctx, task, unit, payload, validate):
        formats = visible_alias(payload, "第二章 响应文件格式")
        form = visible_alias(payload, "1. 报价表")
        note = visible_alias(payload, "备注：所报金额")
        signing = visible_alias(payload, "供应商盖章")
        return validate(wire(
            zones=[zone(formats, signing), zone("absent", form, identity="bad")],
            formats=[section(form, note), section(signing, signing, identity="bad-section")],
        ))

    executor = Executor(tmp_path, [NodeSpec("N2", "v1", lambda ctx, value: build_document_map(ctx, value, call_json=gateway))], {})
    run = executor.create_run(data)
    assert executor.execute(run)["status"] == "succeeded"
    result = executor.output(run)
    assert result["basis"] == "bounded_model" and result["rejected_model_segment_count"] == 1
    assert [row["code"] for row in result["structural_findings"]] == [
        "DOCUMENT_MAP_ALIAS_UNAVAILABLE", "DOCUMENT_MAP_FORMAT_TABLE_MISSING",
    ]
    assert result["structural_findings"][1]["block_ids"] == ["seal"]
    assert any(row["start_block_id"] == "formats" and row["end_block_id"] == "seal" for row in result["document_zones"])
    assert any(row["title_block_id"] == "form" and row["end_block_id"] == "note" for row in result["format_sections"])
    assert verify_document_map(result, data).model_dump(mode="json") == result


def test_folded_aliases_can_mark_bounds_but_cannot_be_used_as_evidence(tmp_path):
    body = "本段只是需要折叠保留位置的长正文。" * 8
    data = parsed(source("T", [[paragraph("formats", "第一章 响应文件格式"),
                                paragraph("p1", body), paragraph("p2", body),
                                paragraph("p3", body), paragraph("last", "3. 附件资料")]]))
    def gateway(ctx, task, unit, payload, validate):
        rows = payload["rows"][0][2].splitlines()
        assert "2~4#" in rows[1]
        return validate(wire(zones=[zone("1", "4")],
                             formats=[section("2", "4", role="prescribed_letter"),
                                      section("3", "4", role="prescribed_letter", identity="interior")]))

    executor = Executor(tmp_path, [NodeSpec("N2", "v1", lambda ctx, value: build_document_map(ctx, value, call_json=gateway))], {})
    run = executor.create_run(data)
    assert executor.execute(run)["status"] == "succeeded"
    result = executor.output(run)
    assert result["document_zones"][0]["end_block_id"] == "p3"
    assert len(result["structural_findings"]) == 2
    assert all(item["code"] == "DOCUMENT_MAP_ALIAS_UNAVAILABLE" for item in result["structural_findings"])
    assert all(row["title_block_id"] not in {"p1", "p2", "p3"} for row in result["format_sections"])


def test_preflight_accounts_for_all_pages_and_refuses_a_ceiling_that_would_drop_headings():
    pages = [[paragraph(f"heading-{i}", f"第{i}章 业务能力要求"), paragraph(f"body-{i}", "长原文段落内有多个条件。" * 90)]
             for i in range(1, 101)]
    data = parsed(source("T", pages))
    stats = document_map_preflight_stats(data, max_input_chars=12000)
    assert len(stats["segments"]) <= 2
    assert stats["tender_block_count"] == sum(part["block_count"] for part in stats["segments"]) == 200
    assert sum(part["visible_page_count"] for part in stats["segments"]) == 100
    assert stats["heading_count"] == 100
    assert all(part["input_chars"] <= 12000 for part in stats["segments"])
    assert sum(part["folded_block_count"] for part in stats["segments"]) == 100
    with pytest.raises(DocumentMapError, match="DOCUMENT_MAP_INPUT_BUDGET_EXCEEDED"):
        document_map_preflight_stats(data, max_input_chars=100)


def test_segment_budget_and_durable_resume_do_not_repeat_success(tmp_path, monkeypatch):
    pages = [[paragraph(f"frozen-id-{page}-{line}", f"第{line + 1}章 " + "SOURCE-CANARY" * 3)
              for line in range(25)] + [paragraph(f"body-{page}", "SOURCE-CANARY" * 10)] for page in range(12)]
    data = parsed(source("T", pages))
    monkeypatch.setenv("TEST_DOCUMENT_MAP_KEY", "offline-transport-key")
    options = {"mode": "chat_completions", "endpoint": "https://example.invalid/chat", "model": "synthetic",
               "auth_env": "TEST_DOCUMENT_MAP_KEY", "max_attempts": 2, "max_input_chars": 12000,
               "max_run_calls": 5, "max_run_usd": .5, "max_output_tokens": 1000}
    calls = []

    def transport(endpoint, payload, key, timeout):
        request = json.loads(payload["messages"][-1]["content"])
        calls.append(request["segment"])
        assert request["task_type"] == "build_document_map"
        assert len(json.dumps(request, ensure_ascii=False)) <= options["max_input_chars"]
        assert request["folded_block_count"] > 0
        assert "frozen-id" not in payload["messages"][-1]["content"]
        if calls == [1, 2]:
            raise URLError("offline transport interruption")
        response = wire(zones=[zone(request["bounds"][0][1], request["bounds"][0][2], role="other")])
        return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(response)}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12}}

    gateway = JsonTaskGateway(options, transport=transport)
    specs = [NodeSpec("N2", "v1", lambda ctx, value: build_document_map(ctx, value, call_json=gateway))]
    executor = Executor(tmp_path, specs, {"debug_capture": True})
    run = executor.create_run(data)
    first = executor.execute(run)
    assert first["status"] == "failed" and calls == [1, 2]
    reused = first["nodes"][0]["units"]["document-map-segment-01"]["output_ref"]
    restarted = Executor(tmp_path, specs, {"debug_capture": True})
    resumed = restarted.resume(run)
    assert resumed["status"] == "succeeded" and calls == [1, 2, 2]
    assert resumed["nodes"][0]["units"]["document-map-segment-01"]["output_ref"] == reused
    result = restarted.output(run)
    assert result["model_segment_count"] == result["projected_segment_count"] == 2
    assert len(result["document_zones"]) == 2
    ordinary = "\n".join(path.read_text(encoding="utf-8") for path in (tmp_path / "runs" / run).glob("*.jsonl"))
    assert "SOURCE-CANARY" not in ordinary and "offline-transport-key" not in ordinary
def test_planning_map_roles_keep_original_shape_and_table_note():
    from company_bid.document_map_usage import add_map_format_sections, window_map_context

    rows = [("A", "paragraph", "设备情况表"), ("B", "table", "名称\t数量"), ("C", "paragraph", "注：数量按实际填写。"),
            ("D", "paragraph", "服务方案"), ("E", "paragraph", "服务方案自行编制。")]
    blocks = {key: {"block_id": key, "source_id": "T", "kind": kind, "text": value, "ordinal": i,
                    "locator": f"docx/body[{i}]"} for i, (key, kind, value) in enumerate(rows)}
    mapped = {"format_sections": [
        {"section_key": "FS-1", "title_block_id": "A", "start_block_id": "A", "end_block_id": "C",
         "format_role": "prescribed_form_table", "parent_section_key": None,
         "reading_incomplete": False, "allows_free_technical_writing": False},
        {"section_key": "FS-2", "title_block_id": "D", "start_block_id": "D", "end_block_id": "E",
         "format_role": "self_drafted_technical", "parent_section_key": None,
         "reading_incomplete": False, "allows_free_technical_writing": True}],
        "format_block_assignments": [{"section_key": "FS-1" if i < 3 else "FS-2", "block_id": key}
                                     for i, key in enumerate(blocks)],
        "document_zones": [], "illustration_blocks": [],
        "table_note_bindings": [{"table_block_id": "B", "note_block_ids": ["C"], "binding_type": "trailing_note"}]}
    requirements = [{"requirement_id": "R", "response_mode": "writing", "citations": [{"block_id": "E"}]}]
    formats, ledger = [], []
    targets, _ = add_map_format_sections(mapped, formats, ledger, blocks, requirements,
                                         lambda block: {"block_id": block["block_id"]}, lambda _, ids: ids[0])
    assert targets == {"FS-1": "A", "FS-2": "D"}
    assert formats[0]["content_block_ids"] == ["A", "B", "C"] and formats[0]["status"] == "prescribed"
    assert formats[1]["requirement_refs"] == ["R"] and formats[1]["status"] == "not_prescribed"
    assert ledger[2]["document_map_note_for"] == "B"
    assert window_map_context({"blocks": [blocks["B"]], "source_id": "T"}, mapped, blocks)["table_note_bindings"]
