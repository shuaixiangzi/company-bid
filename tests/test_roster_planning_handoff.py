"""The preserved roster form and its proof obligation have distinct N3 outputs."""
from company_bid.extraction import extract_requirements
from company_bid.models import PreparedBid, file_sha256
from company_bid.planning import plan_bid
from test_n3_source_roles import line
from test_source_selected_citations import Context, block, fixture, no_call


def test_prescribed_roster_keeps_grid_and_remark_and_registers_attachment_issue(tmp_path):
    manifest, parsed = fixture(tmp_path)
    document = parsed["documents"][0]
    document["format"] = "pdf"
    title = "7. 项目人员明细表及资质证书"
    remark = "备注：需列明项目组全部成员信息，后附人员证书（无需重复）。"
    roster_rows = [["序号", "姓名", "岗位"], ["1", "", ""], ["2", "", ""]]
    line(parsed, "REGION", "第六章 响应文件格式", bbox=[50, 55, 480, 70])
    line(parsed, "ROSTER", title, bbox=[50, 92, 400, 112])
    table = block(parsed, "GRID", "", kind="table", origin="native", bbox=[50, 130, 480, 240],
                  rows=roster_rows, merges=[], header_rows=[0], column_widths=[1, 2, 3])
    table["locator"] = "pdf/page[1]/table[0]"
    line(parsed, "REMARK", remark, bbox=[50, 250, 480, 270])
    line(parsed, "OTHER", "8. 合成响应说明", bbox=[50, 299, 400, 317])
    line(parsed, "OTHER-BODY", "本节保留独立的合成响应说明。", bbox=[50, 325, 400, 342])
    path = tmp_path / "source.txt"
    frozen_lines = ["\n".join("\t".join(row) for row in source["rows"]) if source["kind"] == "table" else source["text"]
                    for source in document["units"][0]["blocks"]]
    path.write_text("\n".join(frozen_lines), encoding="utf-8")
    document["sha256"] = manifest["sources"][0]["sha256"] = file_sha256(path)
    document["expected_units"] = 1
    document["units"][0]["coverage"].update(origin="native", image_count=0, unread_objects=[], unmapped_glyphs=[])

    def extract_candidate(ctx, task, unit, payload, validate):
        assert task == "extract_requirements"
        return validate({
            "window_id": payload["window"]["window_id"],
            "processing_declaration": "processed_not_semantically_accepted",
            "unresolved_block_ids": [],
            "requirements": [
                {"citation": {"block_ids": ["ROSTER"]}, "category": "fixed_table", "response_mode": "table",
                 "format_status": "prescribed", "format_title": title},
                {"citation": {"block_ids": ["REMARK"]}, "category": "fixed_table", "response_mode": "table",
                 "format_status": "prescribed", "format_title": title, "attachment_keywords": ["人员证书"]},
            ],
            "format_chapters": [
                {"title": title, "level": 1, "citation": {"block_ids": ["ROSTER"]},
                 "content_block_ids": ["GRID", "REMARK"], "requirement_indices": [0, 1]},
                {"title": "8. 合成响应说明", "level": 1, "citation": {"block_ids": ["OTHER"]},
                 "content_block_ids": ["OTHER-BODY"], "requirement_indices": []},
            ],
            "format_status": "specified",
        })

    ctx = Context()
    extracted = extract_requirements(ctx, parsed, manifest, extract_candidate, {})
    source_item, = extracted["source_item_review"]["items"]
    assert source_item["kind"] == "qualification_note"
    assert source_item["source_status"] == "other_use_only" and source_item["context_status"] == "covered"
    prepared = PreparedBid.model_validate(plan_bid(ctx, extracted, parsed, manifest, no_call, {"map_table_fields": False}))
    report = ctx.captures["n3-planning-report"]
    assert report == ctx.units["plan-assemble"][1]["report"]
    roster = next(section for section in prepared.sections if section.title == title)
    grid, note = roster.fixed_content
    assert [grid.kind, note.kind] == ["table_ref", "paragraph"]
    assert note.text == remark
    roster_table, = prepared.tables
    assert grid.table_ref == roster_table.table_id and roster_table.section_id == roster.section_id
    assert roster_table.column_widths == table["column_widths"] and roster_table.repeat_header_rows == 1
    assert [[cell.text for cell in row] for row in roster_table.rows] == roster_rows
    assert all(not row[1].fact_refs for row in roster_table.rows[1:])

    route, = report["personnel_proof_routes"]
    assert route["kind"] == "personnel_roster" and route["status"] == "pending"
    assert route["item_id"] == source_item["item_id"]
    assert route["candidate_attachment_ids"] == [] and prepared.attachments == []
    assert route["source_text"] == remark.removeprefix("备注：")
    assert set(route["source_refs"]) <= {source.source_id for source in prepared.sources}
    assert route["source_refs"]
    route_location, = route["issue_locations"]
    issue = next(item for item in prepared.issues if item.issue_id == route_location["issue_id"])
    assert issue.title == route["title"] and issue.severity == "missing"
    assert issue.section_id == route_location["section_id"] == roster.section_id
    assert issue.requirement_refs == route_location["requirement_ids"] == route["requirement_ids"]
    assert issue.source_requirement == remark
    assert route["source_text"] in issue.reason and "请先确认本次项目组全体成员" in issue.action
    assert "只附一次" in issue.action
    assert [entry for entry in prepared.issues if entry.title == route["title"]] == [issue]
