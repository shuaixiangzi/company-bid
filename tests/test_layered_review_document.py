from collections import Counter
from copy import deepcopy
import re
from zipfile import ZipFile

from docx import Document
from docx.enum.section import WD_SECTION_START
from docx.oxml.ns import qn
import pytest

from company_bid.high_risk_audit import SOURCE_REVIEW_PENDING
from company_bid.format_review import OCR_REVIEW
from company_bid.models import DocumentPackage
from company_bid.pipeline import build_executor
from company_bid.rendering import RenderingError, _render_bid, render_package
from company_bid.review_document import _layered_findings, render_layered_review
from test_review_document import review_package
from test_review_document_role import PROPOSAL, prepared_data


def visible(document):
    return "\n".join("".join(p.xpath(".//w:t/text()")) for p in document.element.body.xpath(".//w:p"))


def test_layered_checklist_retains_exact_bid_ids_source_actions_and_review_attachments(tmp_path):
    package = review_package(tmp_path)
    before = deepcopy(package.model_dump(mode="json"))
    constraints = ["专职人员不少于2人", "相关聘用期限须覆盖服务期"]
    risk_quote = "专职人员不少于2人。" + "请逐项核对相关证明原件。" * 15 + "此处为摘录尾句。"
    risk = {"finding_id": "G-001", "status": "critical_gap", "title": "专职人员不少于2人并核对资格与聘用期限" * 3,
            "quote": risk_quote, "action": "向人事经办人核对人数及证书。", "key_constraints": constraints,
            "source_block_ids": ["SYNTHETIC-RISK"], "source_locations": ["招标文件 第18页"],
            "requirement_refs": ["R-N2-WITHOUT-N3-PLACEMENT"]}
    form = {"finding_id": "F-001", "status": "needs_human_confirm", "title": "签章表式待核",
            "quote": "盖章处", "action": "对照原件核对表尾及盖章位置。", "source_block_ids": ["SYNTHETIC-FORM"],
            "locations": [{"block_id": "SYNTHETIC-FORM", "page": 19, "locator": "pdf/page[19]/table[0]"}]}
    covered = {**risk, "finding_id": "G-002", "status": "covered", "title": "已明确落位的合成项"}
    second_form = {**form, "finding_id": "F-002", "quote": "附件粘贴处", "action": "对照原件核对盖章位置及附件页。"}
    result = render_package(package, tmp_path / "layered", review_document_mode="layered",
                            high_risk_findings=[risk, covered], format_findings=[form, second_form])
    legacy = render_package(package, tmp_path / "prior", review_document_mode="task_list")
    with ZipFile(result["bid_docx"]["path"]) as a, ZipFile(legacy["bid_docx"]["path"]) as b:
        assert {name: a.read(name) for name in a.namelist()} == {name: b.read(name) for name in b.namelist()}
    bid = Document(result["bid_docx"]["path"])
    main = Document(result["issues_docx"]["path"])
    appendix = Document(result["review_appendix_docx"]["path"])
    index = result["review_document_index"]
    body_ids = set(re.findall(r"【待补 (M-\d+)", visible(bid)))
    details = "\n".join(cell.text for table in main.tables for row in table.rows for cell in row.cells)
    assert body_ids == set(result["issue_ids"]) == set(re.findall(r"M-\d+", details)) == {"M-001"}
    assert len(appendix.inline_shapes) == 1
    front_page, detail_page = main.sections
    assert front_page.top_margin < detail_page.top_margin and front_page.bottom_margin < detail_page.bottom_margin
    assert front_page.footer_distance == detail_page.footer_distance < front_page.bottom_margin
    assert detail_page.start_type == WD_SECTION_START.NEW_PAGE
    assert all("合成测试样本" in visible(document) for document in (main, appendix))
    assert "M-002" not in visible(main) and "M-002" not in visible(appendix)
    risk_table = next(table for table in main.tables if table.cell(0, 0).text == "编号及原文位置")
    assert risk_table.cell(1, 0).text == "□ G-001 高危 第18页"
    assert "不少于2人" in risk_table.cell(1, 1).text and "G-002" not in visible(main)
    assert "向人事经办人核对人数及证书" in risk_table.cell(1, 1).text
    finding_table = next(table for table in main.tables if table.cell(0, 0).text == "格式核对事项")
    finding_rows = [row.cells for row in finding_table.rows[1:]]
    assert [cells[1].text for cells in finding_rows] == ["第19页　F-001", "第19页　F-002"]
    for cells in finding_rows:
        assert "签章表式待核" in cells[0].text and "盖章位置" in cells[0].text
        assert all(run.font.size.pt == 10.5 for cell in cells for p in cell.paragraphs for run in p.runs)
    assert all(run.font.size.pt == 10.5 for cell in risk_table.rows[1].cells for p in cell.paragraphs for run in p.runs)
    front_labels = {"编号及原文位置", "办理事项及分工", "格式核对事项"}
    for table in main.tables:
        if table.cell(0, 0).text not in front_labels:
            continue
        margins = table._tbl.tblPr.find(qn("w:tblCellMar"))
        assert [margins.find(qn(f"w:{edge}")).get(qn("w:w")) for edge in ("top", "bottom")] == ["2", "2"]
        assert all(p.paragraph_format.line_spacing.pt == 10.75 for row in table.rows
                   for cell in row.cells for p in cell.paragraphs)
    assert "此处为摘录尾句" not in visible(main) and "附件粘贴处" not in visible(main)
    appendix_text = visible(appendix)
    risk_entry = appendix_text.split("G-001　", 1)[1].split("F-001　", 1)[0]
    assert "招标文件 第18页" in risk_entry and risk_quote in risk_entry
    assert all(constraint in risk_entry for constraint in constraints)
    assert "附件粘贴处" in appendix_text.split("F-002　", 1)[1]
    assert main.element.xpath(".//w:r[w:rPr/w:color[@w:val='A80000']]//w:t/text()")[0].startswith("□ G-001")
    assert {row["issue_id"] for row in index["appendix_issues"]} == {"M-002"}
    assert index["appendix_issues"][0]["display_id"].startswith("C-")
    assert {row["action_id"] for row in index["actions"]} == {action.action_id for action in package.review_actions}
    assert {row["display_id"] for row in index["findings"]} == {"G-001", "F-001", "F-002"}
    assert index["findings"][0]["requirement_refs"] == ["R-N2-WITHOUT-N3-PLACEMENT"]
    entries = {row["display_id"]: row for row in index["source_quotes"]}
    for issue in [*index["issues"], *index["appendix_issues"]]:
        entry = entries[issue["quote_ids"][0]]
        assert issue["source_quote"] in entry["text"]
        assert issue["requirement_refs"] and set(issue["source_refs"]) <= set(entry["source_refs"])
        assert issue["appendix_id"] in visible(appendix)
        assert entry["appendix_id"] in visible(appendix)
    assert package.model_dump(mode="json") == before


@pytest.mark.parametrize("executive", [False, True])
def test_mixed_source_review_lists_each_original_in_checklist_and_diagnostic_appendix(tmp_path, executive):
    package = review_package(tmp_path)
    first, second = [next(source for source in package.sources if source.source_id == key)
                     for key in ("RULE-SOURCE-INTERNAL", "S-TENDER")]
    action = "按本原件核对下列引文的适用范围及对应响应。"
    quote = "附件提交前核对原件。"
    findings = [{"finding_id": f"G-{index:03d}", "status": SOURCE_REVIEW_PENDING,
                 "risk_type": "qualification_requirement", "title": "引文待核", "quote": quote, "action": action,
                 "source_refs": [source.source_id], "source_block_ids": [f"B-{index}"],
                 "proposal_sha256": "b" * 64,
                 "locations": [{"source_id": source.source_id, "source_sha256": source.sha256, "block_id": f"B-{index}",
                                "locator": locator, "page": page}]}
                for index, (source, locator, page) in enumerate(((first, "pdf/page[12]/line[3]", 12),
                    (second, "word/document.xml/body/block[7]", None)), 1)]
    checklist, appendix, index = render_layered_review(package, _render_bid(package), high_risk_findings=findings,
        audit_scope_status="partial_scope", executive_front=executive)
    table = next(table for table in checklist.tables if table.cell(0, 0).text == "编号及原文位置")
    assert len(table.rows) == 3
    for offset, (source, location) in enumerate(((first, "第12页 原文行4"), (second, "正文块8")), 1):
        ident = f"G-{offset:03d}"
        label = table.cell(offset, 0).text
        assert ident in label and "待核" in label and source.title in label
        details = visible(appendix).split(ident + "　", 1)[1]
        assert source.title + " " + location in details and quote in details and action in details
        proof, = [row for row in index["findings"] if row["display_id"] == ident]
        assert proof["source_refs"] == [source.source_id] and proof["proposal_sha256"] == "b" * 64
        assert source.sha256 not in details


def test_layered_format_ranges_preserve_gaps_and_one_appendix_entry_per_finding(tmp_path):
    package = review_package(tmp_path)
    findings = []
    for index in range(1, 5):
        key = f"source-{index}"
        findings.append({"finding_id": f"F-{index:03d}", "reason": f"format_review_{index}",
                         "title": "格式范围待核", "quote": f"第{index}条原文",
                         "action": "核对此表签章区域。" if index == 3 else "对照原件核实归属。",
                         "source_block_ids": [key], "locations": [{"block_id": key, "page": index,
                             "locator": f"pdf/page[{index}]/line[0]"}]})
    main, appendix, index = render_layered_review(package, _render_bid(package), format_findings=findings)
    assert index["front_format_groups"] == [["F-001", "F-002", "F-004"], ["F-003"]]
    table = next(table for table in main.tables if table.cell(0, 0).text == "格式核对事项")
    assert len(table.rows) == 3
    assert "F-001 至 F-002、F-004" in table.cell(1, 1).text
    assert "3项" in table.cell(1, 0).text and "对照原件核实归属" in table.cell(1, 0).text
    assert "F-003" in table.cell(2, 1).text
    assert [item["reason"] for item in index["findings"]] == [item["reason"] for item in findings]
    appendix_text = visible(appendix)
    assert all(row["finding_id"] + "　" in appendix_text and row["quote"] in appendix_text for row in findings)


def test_repeated_slots_merge_without_losing_individual_identifiers_or_coordinates(tmp_path):
    original = review_package(tmp_path)
    data = original.model_dump(mode="json")
    issue = data["issues"][0]
    section = next(row for row in data["sections"] if row["section_id"] == issue["section_id"])
    table = next(block["table"] for block in section["blocks"] if block["kind"] == "table")
    slot = next(cell for row in table["rows"] for cell in row if issue["issue_id"] in cell["issue_refs"])
    slot["issue_refs"].append("M-003")
    data["issues"].append({**issue, "issue_id": "M-003"})
    package = DocumentPackage.model_validate(data)
    main, _, index = render_layered_review(package, _render_bid(package))
    assert len(index["detail_groups"]) == 1
    (group,) = index["detail_groups"]
    assert group["issue_ids"] == ["M-001", "M-003"] and len(group["appendix_ids"]) == 2
    assert len({(slot["row"], slot["column"]) for slot in group["slots"]}) == 1
    assert "本表共 1 处待填" in visible(main)
    starts = main.element.xpath(".//w:bookmarkStart/@w:id")
    ends = main.element.xpath(".//w:bookmarkEnd/@w:id")
    assert Counter(starts) == Counter(ends)


def test_marker_mismatch_and_unbound_findings_block_publication_as_integrity_errors(tmp_path, monkeypatch):
    from company_bid import rendering

    package = review_package(tmp_path)
    impl = rendering._render_bid

    def altered(package, **options):
        bid = impl(package, **options)
        bid.add_paragraph("【待补 M-002】")  # Exists only in the old review-only content.
        return bid

    monkeypatch.setattr(rendering, "_render_bid", altered)
    path = tmp_path / "mismatch"
    with pytest.raises(RenderingError, match="REVIEW_BODY_ISSUE_MARKER_MISMATCH"):
        render_package(package, path, review_document_mode="layered")
    assert not list(path.glob("*.docx"))
    monkeypatch.setattr(rendering, "_render_bid", impl)
    with pytest.raises(RenderingError, match="REVIEW_FINDING_SOURCE_UNAVAILABLE"):
        render_package(package, tmp_path / "unbound", review_document_mode="layered", high_risk_findings=[
            {"status": "critical_gap", "title": "无来源的合成高危项", "quote": "人数不少于2人", "action": "复核人数"}])


def test_layered_ocr_finding_keeps_original_id_and_reserves_implicit_and_later_explicit_ids(tmp_path):
    package = review_package(tmp_path)
    source = next(item for item in package.sources if item.kind == "tender")
    catalog = {"sources": {source.source_id: source}, "requirements": {}}
    position = {"source_id": source.source_id, "page": 15, "unit_id": "unit-15",
                "locator": "pdf/page[15]/image[0]", "warning": "LOCAL_IMAGE_OCR_UNCONFIRMED"}
    ordinary = {"title": "资格表待核", "quote": "原件表尾", "action": "核对表式",
                "source_refs": [source.source_id]}
    ocr = {"finding_id": "F-002", "reason": OCR_REVIEW, "status": "needs_human_confirm",
           "title": "原件图像内容待核", "action": "请人工对照原件核对。",
           "source_refs": [source.source_id], "locations": [position],
           "ocr_review": {"source_id": source.source_id, "page": 15}}
    inputs = [{**ordinary, "finding_id": "F-004"}, ordinary, ocr,
              {**ordinary, "display_id": "F-007"}]
    rows = _layered_findings(inputs, "format", "F", catalog, {})
    assert [row["display_id"] for row in rows] == ["F-004", "F-002", "F-008", "F-007"]
    assert rows[2]["finding_id"] == "F-002" and rows[2]["source_positions"] == [position]
    assert ocr["locations"] == [position]

    for invalid in ({"finding_id": "F-004", **ordinary},
                    {**ocr, "finding_id": "F-011"},
                    {**ordinary, "finding_id": "invalid-id"}):
        with pytest.raises(RenderingError, match="REVIEW_FINDING_SOURCE_UNAVAILABLE"):
            _layered_findings([*inputs, invalid], "format", "F", catalog, {})
    with pytest.raises(RenderingError, match="REVIEW_FINDING_SOURCE_UNAVAILABLE"):
        _layered_findings([ordinary, ordinary, {**ocr, "locations": [{**position, "unit_id": ""}]}],
                          "format", "F", catalog, {})


def test_n6_publishes_three_artifacts_and_indexes_layered_output_without_debug_capture(tmp_path):
    data = prepared_data(tmp_path)
    root = tmp_path / "runtime"
    executor = build_executor(root, {"provider": {"mode": "prepared"}, "review_document_mode": "layered",
                                     "debug_capture": False})
    run_id = executor.create_run({"prepared": data, "proposals": {"S2": PROPOSAL}})
    state = executor.execute(run_id)
    assert state["status"] == "succeeded"
    output = executor.output(run_id)
    assert set(output["files"]) == {"bid_docx", "issues_docx", "review_appendix_docx"}
    assert output["review_document_mode"] == "layered"
    ref = output["review_document_index"]["ref"]
    assert ref not in list(output["files"].values())
    index = executor.store.read_json(ref)
    assert output["issue_ids"] == index["body_issue_ids"] == ["M-001"]


def test_bid_proof_review_stays_in_l1_if_heading_mentions_contract(tmp_path):
    data = review_package(tmp_path).model_dump(mode="json")
    section = next(item for item in data["sections"] if item["section_id"] == "S-REVIEW")
    section["title"] = "1.10.1 技术标准和要求和合同条款及格式中的关键条款均以星号标记"
    issue = next(item for item in data["issues"] if item["issue_id"] == "M-002")
    issue["title"] = "关键条款逐项响应及证据待核"
    package = DocumentPackage.model_validate(data)
    main, _, index = render_layered_review(package, _render_bid(package))
    row = next(item for item in index["appendix_issues"] if item["issue_id"] == "M-002")
    assert row["display_id"].startswith("D-")
    assert row["display_id"] in visible(main)
