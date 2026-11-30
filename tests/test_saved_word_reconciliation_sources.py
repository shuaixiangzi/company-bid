"""Source-bound original-table cases from the third review."""

import hashlib

from docx import Document

from company_bid.models import DocumentPackage
from company_bid.rendering import _reconcile_section_content_issues
from test_review_document import review_package

TARGET = "原生响应附录核对表"
OTHER = "另一章节同类核对表"
ROWS = [["项目代码", "固定A"], ["交付期限", "固定B"], ["质量等级", "固定C"]]


def freeze_source(path, chapters):
    document = Document()
    locators = {}
    for chapter_id, heading, rows in chapters:
        document.add_paragraph(heading, "Heading 1")
        locators[f"{chapter_id}-HEADING"] = len(document.element.body) - 2
        table = document.add_table(rows=0, cols=len(rows[0]))
        locators[f"{chapter_id}-TABLE"] = len(document.element.body) - 2
        for row in rows:
            for cell, text in zip(table.add_row().cells, row):
                cell.text = text
    document.save(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {ref: {"source_id": ref, "title": path.stem, "path": str(path), "sha256": digest,
                  "locator": f"word/document.xml/body/block[{position}]", "kind": "tender",
                  "provenance": "original"} for ref, position in locators.items()}


def package(tmp_path, table_source):
    data = review_package(tmp_path).model_dump(mode="json")
    data["synthetic"] = False
    data["sources"].extend(freeze_source(tmp_path / "a.docx", [
        ("A-TARGET", TARGET, ROWS), ("A-OTHER", OTHER, ROWS)]).values())
    data["sources"].extend(freeze_source(tmp_path / "b.docx", [("B-OTHER", TARGET, ROWS)]).values())
    data["requirements"].append({"requirement_id": "R-TARGET", "category": "fixed_table", "response_mode": "table",
                                 "text": TARGET, "source_refs": ["A-TARGET-HEADING"]})
    data["sections"].append({
        "section_id": "S-TARGET", "title": TARGET, "requirement_refs": ["R-TARGET"],
        "document_role": "response", "render_body": True,
        "blocks": [{"kind": "table", "source_refs": [table_source], "table": {
            "table_id": "S-TARGET-GRID", "section_id": "S-TARGET", "title": TARGET,
            "columns": ["C1", "C2"], "rows": [[{"text": cell} for cell in row] for row in ROWS],
            "requirement_refs": ["R-TARGET"], "source_refs": [table_source],
            "header_from_columns": False, "repeat_header_rows": 1}},
            {"kind": "issue", "issue_id": "M-900", "requirement_refs": ["R-TARGET"],
             "source_refs": ["A-TARGET-HEADING"]}]})
    data["issues"].append({"issue_id": "M-900", "section_id": "S-TARGET", "requirement_refs": ["R-TARGET"],
                           "title": "指定章节内容待补", "reason": "合成。", "severity": "missing",
                           "action": "补充该章节原始格式与资料后重新读取。", "source_requirement": TARGET})
    return DocumentPackage.model_validate(data)


def saved(path, rows):
    document = Document()
    document.add_paragraph(TARGET, "Heading 1")
    table = document.add_table(rows=0, cols=len(rows[0]))
    for row in rows:
        for cell, text in zip(table.add_row().cells, row):
            cell.text = text
    document.save(path)
    return path


def closed(package, rows):
    path = saved(package.sources[-1].path.parent / "saved.docx", rows)
    updated, records = _reconcile_section_content_issues(package, Document(path), path)
    return "M-900" not in {issue.issue_id for issue in updated.issues}, records


def test_the_target_source_table_closes(tmp_path):
    ok, records = closed(package(tmp_path, "A-TARGET-TABLE"), ROWS)
    assert ok and records and records[0]["fixed_cells_checked"] == 6


def test_a_same_cell_table_from_another_file_keeps_the_issue(tmp_path):
    ok, records = closed(package(tmp_path, "B-OTHER-TABLE"), ROWS)
    assert not ok and records == []


def test_a_same_file_table_under_another_chapter_keeps_the_issue(tmp_path):
    ok, records = closed(package(tmp_path, "A-OTHER-TABLE"), ROWS)
    assert not ok and records == []


def test_swapped_fixed_columns_keep_the_issue(tmp_path):
    ok, records = closed(package(tmp_path, "A-TARGET-TABLE"), [[value, label] for label, value in ROWS])
    assert not ok and records == []
